"""Account readiness restores accepted originals to the existing EventBus queue."""

import asyncio
import json
import time

from sqlalchemy import func, literal_column, select

from astrbot import logger
from astrbot.core.db.po import CompanionHead, CompanionRevision, SourceHead

from .prepared_requests import PreparedRequestSchemaError

REPLAY_TTL_SECONDS = 60.0


def replay_expired(admission_kind, submitted_at, *, now=None, ttl=REPLAY_TTL_SECONDS):
    """Expire only passive replay grants, never direct DMs or direct wake turns."""
    if admission_kind not in {"group", "poke"}:
        return False
    if hasattr(submitted_at, "timestamp"):
        submitted_at = submitted_at.timestamp()
    if type(submitted_at) not in (int, float):
        return False
    now = time.time() if now is None else now
    return now - submitted_at > ttl


class NativeInputDispatch:
    """Own only free discovery tasks, never a model loop or another event queue."""

    def __init__(self, journal):
        self.journal, self.hooks = journal, journal.hooks
        self.context = journal.context
        self._manager = None
        self._queue = None
        self._ready_handler = self.ready
        self._tasks = {}
        self._dirty = set()
        self._pending = {}
        self._recheck = {}
        self._closed = False
        self._closing = None

    def _current(self, platform, account):
        """Check actual lifecycle, adapter and account around discovery awaits.

        Args:
            platform: Original current adapter instance.
            account: Actual connected bot account, not a human source actor.

        Returns:
            Whether this exact discovery owner can enqueue original input.
        """
        return (
            not self._closed
            and self.hooks.active
            and getattr(self.context, "companion_hooks", None) is self.hooks
            and self.context.sources is self.journal.sources
            and getattr(self.context, "platform_manager", None) is self._manager
            and self.context.get_event_queue() is self._queue
            and self.context.get_platform_inst(platform.meta().id) is platform
            and platform.meta().name == "aiocqhttp"
            and isinstance(account, str)
            and account.isascii()
            and account.isdigit()
            and int(account) > 0
            and account
            in getattr(getattr(platform, "bot", None), "_wsr_api_clients", {})
        )

    async def start(self):
        """Subscribe after plugin initialization and inspect already-ready accounts.

        Raises:
            ValueError: This discovery owner has already closed.
        """
        if self._closed:
            raise ValueError("Native input dispatch is closed")
        if self._manager is not None:
            return
        manager = getattr(self.context, "platform_manager", None)
        if not callable(getattr(manager, "register_account_ready_handler", None)):
            return
        self._manager = manager
        self._queue = self.context.get_event_queue()
        manager.register_account_ready_handler(self._ready_handler)
        for platform in tuple(manager.platform_insts):
            if platform.meta().name != "aiocqhttp":
                continue
            for account in tuple(
                getattr(getattr(platform, "bot", None), "_wsr_api_clients", {})
            ):
                await self.ready(platform, str(account))

    async def ready(self, platform, account):
        """Coalesce one connected-account discovery without blocking socket reads.

        Args:
            platform: Original authenticated ready adapter.
            account: Actual connected account ID.
        """
        if not self._current(platform, account):
            return
        key = platform, account
        for identity, pending in self._pending.items():
            previous, previous_account = pending[3]
            if (
                previous_account == account
                and previous.meta().name == platform.meta().name
                and previous.meta().id == platform.meta().id
            ):
                self._recheck[identity] = key
        self._schedule(platform, account)

    def _schedule(self, platform, account):
        """Preserve coalesced hints while an older discovery or execution settles.

        Args:
            platform: Exact adapter whose original account is currently connected.
            account: Authenticated bot account whose durable inputs may be read.
        """
        if not self._current(platform, account):
            return
        key = platform, account
        self._dirty.add(key)
        if key in self._tasks and not self._tasks[key].done():
            return

        async def discover():
            while self._current(platform, account):
                self._dirty.discard(key)
                await self._dispatch(platform, account)
                if key not in self._dirty:
                    break

        task = asyncio.create_task(discover())
        self._tasks[key] = task

        def finished(completed):
            if self._tasks.get(key) is completed:
                self._tasks.pop(key, None)
            if (
                not completed.cancelled()
                and (error := completed.exception()) is not None
            ):
                logger.warning(
                    "Native input discovery failed (%s)", type(error).__name__
                )

        task.add_done_callback(finished)

    async def _dispatch(self, platform, account):
        """Read durable unstarted intents and enqueue exact original native events.

        Args:
            platform: Actual current adapter owning the account connection.
            account: Exact connected bot account.

        Raises:
            Exception: Original database or queue is unavailable; inputs stay durable.
        """
        await self.journal.recover()
        if not self._current(platform, account):
            return
        platform_meta = platform.meta()
        account_scope = [platform_meta.name, platform_meta.id, account]
        scope = func.json_extract(CompanionRevision.payload, "$.scope")
        async with self.journal.database.get_db() as session:
            # SQLite clocks may tie across successive commits. The revision
            # table is a regular rowid table; a hashed ID is not arrival order.
            order = [CompanionRevision.created_at]
            if session.get_bind().dialect.name == "sqlite":
                order.append(literal_column("companion_revisions.rowid"))
            candidates = (
                await session.execute(
                    select(
                        CompanionHead.entry_id,
                        scope,
                        CompanionRevision.created_at,
                    )
                    .join(
                        CompanionRevision,
                        (CompanionRevision.domain == CompanionHead.domain)
                        & (CompanionRevision.kind == CompanionHead.kind)
                        & (CompanionRevision.entry_id == CompanionHead.entry_id)
                        & (CompanionRevision.revision == CompanionHead.revision),
                    )
                    # Reconstruct only current candidates. The reconstruction
                    # still rechecks the source and its dependencies before enqueue.
                    .join(
                        SourceHead,
                        (SourceHead.scope == scope)
                        & (
                            SourceHead.source_id
                            == func.json_extract(
                                CompanionRevision.payload, "$.source_id"
                            )
                        )
                        & (
                            SourceHead.revision
                            == func.json_extract(
                                CompanionRevision.payload, "$.source_revision"
                            )
                        ),
                    )
                    .where(
                        CompanionHead.kind == "accepted_input",
                        CompanionHead.allowed,
                        SourceHead.allowed,
                        ~SourceHead.conflicted,
                        func.json_extract(CompanionRevision.payload, "$.state")
                        == "accepted",
                    )
                    .order_by(*order, CompanionHead.entry_id)
                )
            ).all()
        for identity, serialized_scope, submitted_at in candidates:
            if not self._current(platform, account):
                return
            if json.loads(serialized_scope)[:3] != account_scope:
                continue
            try:
                event = await self.journal.reconstruct(identity, platform)
            except PreparedRequestSchemaError:
                await self.journal.settle_incompatible_recovery(identity)
                continue
            except (ValueError, TypeError, KeyError):
                # Missing or changed original authority is never a plain-text fallback.
                continue
            completion = None
            enqueued = False
            try:
                if not self._current(platform, account):
                    return
                grant = event.get_extra("_host_input_recovery")
                if not grant.current(event, self.journal.sources):
                    continue
                if replay_expired(grant.admission_kind, submitted_at):
                    await self.journal.settle_expired_recovery(
                        event, accepted_at=submitted_at
                    )
                    continue
                existing = event.get_extra("_host_execution_completion")
                if isinstance(existing, asyncio.Future) and not existing.done():
                    completion = existing
                else:
                    completion = asyncio.get_running_loop().create_future()
                    event.set_extra("_host_execution_completion", completion)

                def finished(done, identity=identity, event=event, completion=completion):
                    if done is not completion:
                        return
                    target = self._release(identity, event, completion)
                    if target is not None and self._current(*target):
                        self._schedule(*target)

                self._pending[identity] = (event, completion, finished, (platform, account))
                completion.add_done_callback(finished)
                self._queue.put_nowait(event)
                enqueued = True
            finally:
                if not enqueued:
                    self._release(identity, event, completion, unavailable=True)

    def _release(self, identity, event, completion, *, unavailable=False):
        """Release one exact recovery attempt and return its deferred ready hint.

        Args:
            identity: Durable accepted input identity.
            event: Original reconstructed event owned by this attempt.
            completion: Its registered future, or None before registration.
            unavailable: Resolve a still-live future during rollback or close.

        Returns:
            The released attempt's deferred platform and account, if any.
        """
        target = None
        if completion is not None:
            pending = self._pending.get(identity)
            if pending is None or pending[0] is not event or pending[1] is not completion:
                return None
            self._pending.pop(identity)
            target = self._recheck.pop(identity, None)
            completion.remove_done_callback(pending[2])
        if self.journal._reconstructed.get(identity) is event:
            self.journal._reconstructed.pop(identity)
        if unavailable and completion is not None and not completion.done():
            completion.set_result({"state": "unavailable"})
        return target

    async def close(self):
        """Unsubscribe and drain only this discovery owner's exact tasks.

        Raises:
            CancelledError: The caller stopped waiting, after discovery drains.
        """
        self._closed = True
        if self._closing is None:
            if self._manager is not None:
                self._manager.unregister_account_ready_handler(self._ready_handler)
            tasks = tuple(self._tasks.values())
            for task in tasks:
                task.cancel()
            self._closing = asyncio.gather(*tasks, return_exceptions=True)
        cancelled = False
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                cancelled = True
        self._closing.result()
        self._tasks.clear()
        self._dirty.clear()
        for identity, (event, completion, _, _) in tuple(self._pending.items()):
            self._release(identity, event, completion, unavailable=True)
        if cancelled:
            raise asyncio.CancelledError
