"""Explicit intention dispatch through the original host scheduler and runtime."""

import asyncio
import json
import time
from datetime import datetime, timezone

from sqlalchemy import select

from astrbot.core import logger
from astrbot.core.cron.manager import BasicJobOutcome
from astrbot.core.db.po import CompanionHead, CompanionRevision, PlatformNotice
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.source_manager import SourceManager

from .wake_target import WakeTargetUnavailable, resolve_wake_target


class IntentionScheduler:
    """Bridge validated local definitions to original CronJobManager one-shot jobs."""

    def __init__(
        self, context, *, execute, resolve_target=resolve_wake_target, clock=time.time
    ):
        self.context, self.execute = context, execute
        self.resolve_target, self.clock = resolve_target, clock
        self.cron = context.cron_manager
        self.companion = context.companion
        self._arm_lock = asyncio.Lock()
        self._runs = set()
        self._closed = False
        self._close_task = None
        self._handler = self.dispatch
        self.cron.register_native_handler("companion.intent", self._handler)

    @property
    def active(self):
        """Report whether this exact original-host consumer still accepts work."""
        return (
            not self._closed
            and self.cron._native_handlers.get("companion.intent") is self._handler
        )

    async def restore(self):
        """Restore only locally paused pending definitions after plugin reload.

        Returns:
            Number of original jobs scheduled. Actual account, persona, source and
            platform permissions remain mandatory at dispatch before a model call.
        """
        restored = 0
        async with self._arm_lock:
            if not self.active:
                raise ValueError("Intention scheduler is closed or replaced")
            for job in await self.cron.db.list_cron_jobs():
                payload = job.payload or {}
                if (
                    job.job_type != "basic"
                    or payload.get("_native_handler") != "companion.intent"
                    or job.enabled
                    or job.status != "paused"
                ):
                    continue
                domain, identity = payload["domain"], payload["intent_id"]
                async with self.companion.database.get_db() as session:
                    head = await session.get(
                        CompanionHead, (domain, "intention", identity)
                    )
                    record = (
                        await session.get(
                            CompanionRevision,
                            (domain, "intention", identity, head.revision),
                        )
                        if head and head.allowed
                        else None
                    )
                definition = json.loads(record.payload) if record else {}
                if (
                    definition.get("due_at") is None
                    or definition.get("state") != "pending"
                    or definition.get("definition_revision")
                    != payload.get("definition_revision")
                ):
                    continue
                due = datetime.fromtimestamp(
                    max(definition["due_at"], self.clock()), timezone.utc
                )
                await self.cron.update_job(
                    job.job_id,
                    enabled=True,
                    status="scheduled",
                    payload={**payload, "run_at": due.isoformat()},
                )
                restored += 1
        return restored

    async def arm(self, event, identity):
        """Create or refresh one original persistent job for a current authorized intent.

        Args:
            event: Actual current target account/window/persona.
            identity: Stable intention ID already committed in the local ledger.

        Returns:
            Original CronJob, or None for no longer pending/authorized work.

        Raises:
            ValueError: This bridge is closed or an existing job has another owner.
        """
        async with self._arm_lock:
            if not self.active:
                raise ValueError("Intention scheduler is closed")
            item = next(
                (
                    row
                    for row in await self.companion.list_intents(event)
                    if row["intent_id"] == identity
                ),
                None,
            )
            domain = self.companion.domain(event)
            job_id = "companion:" + identity.removeprefix("intent_")
            existing = await self.cron.db.get_cron_job(job_id)
            old = (existing.payload or {}) if existing else {}
            if existing is not None and (
                existing.job_type != "basic"
                or old.get("_native_handler") != "companion.intent"
                or old.get("domain") != domain
                or old.get("intent_id") != identity
            ):
                raise ValueError("A different owner holds the native cron identity")
            if item is None or item["due_at"] is None:
                if existing is not None:
                    await self.cron.delete_job(job_id, cancel_running=False)
                return None
            if item["state"] != "pending":
                return None
            payload = {
                "domain": domain,
                "intent_id": identity,
                "definition_revision": item["definition_revision"],
            }
            due = datetime.fromtimestamp(
                max(item["due_at"], self.clock()), timezone.utc
            )
            if existing is None:
                return await self.cron.add_native_job(
                    job_id=job_id,
                    name="Companion intention",
                    handler_name="companion.intent",
                    run_at=due,
                    payload=payload,
                )
            return await self.cron.update_job(
                job_id,
                enabled=True,
                payload={
                    **payload,
                    "_native_handler": "companion.intent",
                    "run_at": due.isoformat(),
                },
                status="scheduled",
            )

    async def wake_on_message(self, event, prepared):
        """Reconcile chosen message wakes with original jobs before ordinary generation.

        Args:
            event: Actual incoming event, never a fabricated timer message.
            prepared: Current persona and exact incoming-source authority.

        Returns:
            Local wake receipts to include once in current temporary context.
        """
        if self._closed:
            raise ValueError("Intention scheduler is closed")
        receipts = await self.companion.wake_intents(event, prepared)
        for receipt in receipts:
            await self.arm(event, receipt["intent_id"])
        return receipts

    async def platform_changed(self, event):
        """Re-arm known blocked work after a committed same-account platform notice.

        Args:
            event: Original authenticated notice after PlatformState persistence.

        Returns:
            Original job IDs re-armed for normal pre-model permission checks. Unknown
            charged outcomes are never retried, and no generation starts here.
        """
        receipt = event.get_extra("platform_notice_receipt") or {}
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        scope = SourceManager._scope(event)
        if (
            self._closed
            or receipt.get("state") != "recorded"
            or not receipt.get("identity")
            or not isinstance(raw, dict)
            or raw.get("post_type") != "notice"
            or raw.get("notice_type") not in {"group_ban", "group_admin"}
            or not event.get_group_id()
            or scope is None
        ):
            return []
        async with self.companion.database.get_db() as session:
            actual = (
                await session.execute(
                    select(PlatformNotice).where(
                        PlatformNotice.identity == receipt["identity"],
                        PlatformNotice.scope == scope,
                        PlatformNotice.kind == raw["notice_type"],
                    )
                )
            ).scalar_one_or_none()
        if actual is None:
            return []
        physical, resumed = json.loads(scope), []
        for job in await self.cron.db.list_cron_jobs():
            payload = job.payload or {}
            if (
                job.job_type != "basic"
                or job.status != "blocked"
                or job.enabled
                or payload.get("_native_handler") != "companion.intent"
            ):
                continue
            try:
                domain = payload["domain"]
                parts = json.loads(domain)
                if parts[:3] + parts[4:] != physical:
                    continue
                identity = payload["intent_id"]
                async with self.companion.database.get_db() as session:
                    head = await session.get(
                        CompanionHead, (domain, "intention", identity)
                    )
                    record = (
                        await session.get(
                            CompanionRevision,
                            (domain, "intention", identity, head.revision),
                        )
                        if head and head.allowed
                        else None
                    )
                definition = json.loads(record.payload) if record else {}
                if definition.get("state") in {None, "cancelled", "message_woken"}:
                    await self.cron.delete_job(job.job_id, cancel_running=False)
                    continue
                if definition["state"] != "pending" or definition[
                    "definition_revision"
                ] != payload.get("definition_revision"):
                    continue
                target = await self.resolve_target(
                    self.context,
                    {**definition, "domain": domain, "intent_id": identity},
                )
                if self.companion.domain(target) != domain:
                    continue
                platform = getattr(self.context, "platform_state", None)
                if platform is not None:
                    await platform.before_send(target)
                armed = await self.arm(target, identity)
                if armed is not None:
                    resumed.append(armed.job_id)
            except (PlatformSendBlocked, WakeTargetUnavailable):
                continue
            except Exception as exc:
                logger.warning(
                    "Blocked intention re-arm skipped (%s)", type(exc).__name__
                )
        return resumed

    async def dispatch(self, *, domain, intent_id, definition_revision):
        """Dispatch one scheduled intention after live target and platform checks."""
        task = asyncio.current_task()
        if task is not None:
            self._runs.add(task)
        grant = None
        try:
            if not self.active:
                return BasicJobOutcome("blocked")
            async with self.companion.database.get_db() as session:
                head = await session.get(
                    CompanionHead, (domain, "intention", intent_id)
                )
                record = (
                    await session.get(
                        CompanionRevision,
                        (domain, "intention", intent_id, head.revision),
                    )
                    if head and head.allowed
                    else None
                )
            if record is None:
                return BasicJobOutcome("completed")
            definition = json.loads(record.payload)
            if definition.get("definition_revision") != definition_revision:
                return BasicJobOutcome("completed")
            if definition["state"] in {
                "completed",
                "failed",
                "cancelled",
                "message_woken",
            }:
                return BasicJobOutcome("completed")
            if definition["state"] in {"running", "unknown", "delivery_blocked"}:
                return BasicJobOutcome("unknown")
            if definition["state"] != "pending":
                return BasicJobOutcome("unknown")
            if definition["due_at"] is None:
                return BasicJobOutcome("completed")
            if definition["due_at"] > self.clock():
                return BasicJobOutcome(
                    "blocked",
                    retry_at=datetime.fromtimestamp(
                        definition["due_at"], timezone.utc
                    ),
                )
            try:
                event = await self.resolve_target(
                    self.context,
                    {**definition, "domain": domain, "intent_id": intent_id},
                )
            except WakeTargetUnavailable:
                return BasicJobOutcome("blocked")
            if self.companion.domain(event) != domain:
                return BasicJobOutcome("blocked")
            platform = self.context.platform_state
            if platform is not None:
                try:
                    await platform.before_send(event)
                except PlatformSendBlocked:
                    retry_at = None
                    try:
                        state = await platform.read(event)
                    except Exception:
                        state = None
                    if isinstance(state, dict):
                        mute = state.get("individual_mute") or {}
                        until = mute.get("until")
                        if (
                            mute.get("active")
                            and isinstance(until, (int, float))
                            and until > self.clock()
                        ):
                            retry_at = datetime.fromtimestamp(until, timezone.utc)
                    return BasicJobOutcome("blocked", retry_at=retry_at)
            grant = await self.companion.claim_intent(
                event,
                intent_id,
                now=self.clock(),
                definition_revision=definition_revision,
            )
            if grant is None:
                return BasicJobOutcome("completed")
            event.set_extra("companion_technical_wake", grant)
            result = await self.execute(event, grant)
            state = (
                result
                if result in {"completed", "failed", "unknown", "delivery_blocked"}
                else "unknown"
            )
            await self.companion.finish_intent(event, grant, state)
            return BasicJobOutcome(
                "completed" if state in {"completed", "failed"} else "unknown"
            )
        except asyncio.CancelledError:
            if grant is not None:
                try:
                    await asyncio.shield(
                        self.companion.finish_intent(event, grant, "unknown")
                    )
                except Exception:
                    pass
            raise
        except Exception as exc:
            if grant is not None:
                try:
                    await self.companion.finish_intent(event, grant, "unknown")
                except Exception as failure:
                    logger.warning(
                        "Native intention receipt unavailable (%s)",
                        type(failure).__name__,
                    )
                return BasicJobOutcome("unknown")
            return BasicJobOutcome("failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            if task is not None:
                self._runs.discard(task)

    async def close(self):
        """Pause scheduled intentions, drain active dispatches and unregister."""
        self._closed = True
        if self._close_task is None:
            caller = asyncio.current_task()
            self._close_task = asyncio.create_task(self._shutdown(caller))
        await asyncio.shield(self._close_task)

    async def _shutdown(self, caller):
        active = [task for task in list(self._runs) if task is not caller]
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        async with self._arm_lock:
            if self.cron._native_handlers.get("companion.intent") is self._handler:
                for job in await self.cron.db.list_cron_jobs():
                    if (
                        job.job_type == "basic"
                        and job.enabled
                        and job.status == "scheduled"
                        and (job.payload or {}).get("_native_handler")
                        == "companion.intent"
                    ):
                        await self.cron.update_job(
                            job.job_id,
                            enabled=False,
                            status="paused",
                        )
            self.cron.unregister_native_handler("companion.intent", self._handler)
