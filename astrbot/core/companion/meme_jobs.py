"""Original-host global library job authority without borrowed human dialogue."""

import asyncio
import hashlib
import json
import re
import weakref
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import func, select

from astrbot.core.companion.configured_actions import (
    ConfiguredActionInput,
    ConfiguredActions,
)
from astrbot.core.companion.meme_catalog import _PACK_ID, MemeCatalogEntry
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.utils.active_event_registry import active_event_registry


@dataclass(frozen=True)
class MemeManagementGrant:
    """A current program-issued pack view, never a model or browser dictionary."""

    owner: object = field(repr=False)
    event_ref: object = field(repr=False)
    configured: ConfiguredActionInput = field(repr=False)
    configured_owner: ConfiguredActions = field(repr=False)
    pack_id: str
    operator: str = field(repr=False)


class MemeLibraryJobs:
    """Bind actual operator work to the original bot configuration/source owner."""

    def __init__(self, owner):
        self.owner = owner
        self.context = owner.context
        self._grants = weakref.WeakKeyDictionary()
        self._registrations = {}
        self._closed = False
        self._starts, self._runs = {}, {}
        self._producers = set()
        self._closing = None

    def _current(self):
        """Check exact current lifecycle owners for all management entry points.

        Returns:
            Whether this original library/action owner is still active.
        """
        return (
            not self._closed
            and not self.owner._closed
            and self.owner.jobs is self
            and getattr(self.context, "companion_memes", None) is self.owner
            and getattr(self.context, "companion_actions", None) is self.owner.actions
            and not self.owner.actions._closed
        )

    def configuration(self, pack_id):
        """Snapshot the actual managed pack and original functional configuration.

        Args:
            pack_id: Explicit original PC selection, validated as an installed pack.

        Returns:
            Detached source policy input, never a copy of human conversation data.

        Raises:
            ValueError: This exact owner or installed original pack is unavailable.
        """
        if not self._current():
            raise ValueError("Original library management owner is unavailable")
        catalog = self.owner.catalog
        if (
            not isinstance(pack_id, str)
            or not _PACK_ID.fullmatch(pack_id)
            or pack_id.endswith(".")
        ):
            raise ValueError("Managed pack identity is invalid")
        directory = catalog.root / "packs" / pack_id
        if not catalog._owned(directory) or not directory.is_dir():
            raise ValueError("Managed pack is not actually installed")
        registry = catalog._read_json(catalog.root / "registry.json")
        installed = registry.get("installed_packs", [])
        registered = (
            next(
                (
                    row
                    for row in installed
                    if isinstance(row, dict) and row.get("id") == pack_id
                ),
                None,
            )
            if isinstance(installed, list)
            else None
        )
        return {
            "pack_id": pack_id,
            "settings": catalog._settings(),
            "registered_pack": registered,
            "manifest": catalog._read_json(
                catalog.root / "packs" / pack_id / "manifest.json"
            ),
            "categories": catalog._read_json(
                catalog.root / "packs" / pack_id / "memes_data.json"
            ),
        }

    async def prepare(self, pack_id, *, operator):
        """Prepare one actual operator intention in the bot's own service target.

        Args:
            pack_id: Actual installed pack selected by trusted original PC code.
            operator: Original authenticated local username, never a QQ sender ID
                or a model tool argument. HTTP entry points supply their principal.

        Returns:
            Original internal event with an exact installed-pack management grant.
            Preparing it sends no chat message and makes no model request.

        Raises:
            ValueError: Current operator, account, configuration or lifecycle differs.
        """
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("An original authenticated operator is required")
        self.configuration(pack_id)
        configured = getattr(self.context, "companion_configured_actions", None)
        if not isinstance(configured, ConfiguredActions) or configured._closed:
            raise ValueError("Original configured intention owner is unavailable")
        key = (configured, pack_id)
        registration = self._registrations.get(key)
        if registration is None:
            namespace = (
                "meme.index." + hashlib.sha256(pack_id.encode()).hexdigest()[:32]
            )

            def policy():
                return self.configuration(pack_id)

            configured.register(namespace, policy)
            registration = (namespace, policy)
            self._registrations[key] = registration
        platform, account = await configured.resolve_account()
        self.configuration(pack_id)
        if (
            getattr(self.context, "companion_configured_actions", None)
            is not configured
        ):
            raise ValueError("Original configured owner changed before preparation")
        event = await configured.prepare(
            registration[0],
            occurrence_id="pc-library:" + uuid4().hex,
            scheduled_for=datetime.now(UTC),
            platform_id=platform.meta().id,
            bot_id=account,
            group_id="",
            target_id=account,
        )
        if (
            not self._current()
            or getattr(self.context, "companion_configured_actions", None)
            is not configured
        ):
            raise ValueError("Original library management owner changed")
        grant = MemeManagementGrant(
            self,
            weakref.ref(event),
            event.get_extra("_companion_configured_action"),
            configured,
            pack_id,
            operator.strip(),
        )
        self._grants[event] = grant
        event.set_extra("_host_meme_management", grant)
        if self.pack(event) != pack_id:
            raise ValueError("Installed pack management authority changed")
        return event

    def pack(self, event):
        """Read only a current issued grant bound to this exact actual event.

        Args:
            event: Original host event, never a decoded operation dictionary.

        Returns:
            Explicit installed-pack view, or None for ordinary chat selection.

        Raises:
            ValueError: A claimed management grant is copied, closed or no longer current.
        """
        grant = event.get_extra("_host_meme_management")
        if grant is None:
            return None
        raw_message = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if (
            not self._current()
            or not isinstance(grant, MemeManagementGrant)
            or grant.owner is not self
            or self.owner.jobs is not self
            or self._grants.get(event) is not grant
            or grant.event_ref() is not event
            or grant.configured is not event.get_extra("_companion_configured_action")
            or getattr(self.context, "companion_configured_actions", None)
            is not grant.configured_owner
            or not grant.configured_owner.is_current(event, grant.configured)
            or event.get_sender_id() != event.get_self_id()
            or event.get_session_id() != event.get_self_id()
            or not isinstance(raw_message, dict)
            or raw_message.get("post_type") != "internal"
        ):
            raise ValueError("Installed pack management grant is unavailable")
        return grant.pack_id

    async def libraries(self):
        """List installed libraries and local handles without opening image pixels.

        Returns:
            Safe installed-pack metadata, including disabled chat packs and the
            latest actual workflow handle. This performs no external operation.
        """
        if not self._current():
            return {"state": "unavailable"}

        def installed():
            root = self.owner.catalog.root / "packs"
            rows = []
            for directory in sorted(root.iterdir()) if root.is_dir() else ():
                if (
                    not directory.is_dir()
                    or not _PACK_ID.fullmatch(directory.name)
                    or directory.name.endswith(".")
                    or not self.owner.catalog._owned(directory)
                ):
                    continue
                configuration = self.configuration(directory.name)
                registered = configuration["registered_pack"] or {}
                manifest = configuration["manifest"]
                semantic = configuration["settings"].get("semantic", {})
                rows.append(
                    {
                        "pack_id": directory.name,
                        "name": str(manifest.get("name") or directory.name),
                        "enabled_for_chat": registered.get("enabled", True)
                        is not False,
                        "embedding_provider_id": str(
                            semantic.get("embedding_provider_id") or ""
                        ),
                        "mode_unavailable": self.owner.semantic.job_unavailability(
                            directory.name, configuration["settings"]
                        ),
                    }
                )
            return rows

        rows = await self.owner.images._disk(installed)
        async with self.owner.actions.database.get_db() as session:
            jobs = (
                (
                    await session.execute(
                        select(ExternalActionJob)
                        .where(ExternalActionJob.namespace == "meme_index_workflow")
                        .order_by(ExternalActionJob.created_at.desc())
                    )
                )
                .scalars()
                .all()
            )
            latest = {}
            for job in jobs:
                request = json.loads(job.request)
                if request.get("kind") == "meme_index_workflow_v1":
                    latest.setdefault(request["pack_id"], job.job_id)
            for row in rows:
                row["job_id"] = latest.get(row["pack_id"])
        return (
            {"state": "available", "items": rows}
            if self._current()
            else {"state": "unavailable"}
        )

    async def entries(self, pack_id, *, offset=0, limit=30, category=None, query=None):
        """Inspect installed entries and their exact local edit revisions.

        Args:
            pack_id: Installed library selected by the authenticated operator.
            offset: Zero-based offset into the ordered inventory.

        Returns:
            Current local descriptions and category options without paths.
        """

        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid library entry offset")
        if type(limit) is not int or not 1 <= limit <= 200: raise ValueError("Invalid library entry limit")
        if category is not None and not isinstance(category, str): raise ValueError("Invalid library entry category")
        if query is not None and not isinstance(query, str): raise ValueError("Invalid library entry query")
        self.configuration(pack_id)
        result = await self.owner.images._disk(
            lambda: self.owner.semantic.indexer.manage_entries(pack_id, offset=offset, limit=limit, category=category, query=query)
        )
        return result if self._current() else {"state": "unavailable"}
    async def correct_entry(
        self, pack_id, entry_id, revision, *, operation, operator, **changes
    ):
        """Apply one exact installed-entry correction under the pack index lock.

        Args:
            pack_id: Installed library selected by the authenticated operator.
            entry_id: Exact catalog metadata identity.
            revision: Previously observed original bytes and metadata revision.
            operation: Edit, confirm, move or restore_auto.
            operator: Principal supplied by the original authenticated route.
            **changes: Operation-specific caption, tags, visible text or category.

        Returns:
            Actual committed or stale outcome without generating media or text.
        """
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("Original library operator is unavailable")
        self.configuration(pack_id)
        indexer = self.owner.semantic.indexer
        async with indexer._locks.setdefault(pack_id, asyncio.Lock()):
            return await self.owner.images._disk(
                lambda: indexer.manage_entries(
                    pack_id, edit=(entry_id, revision, operation, changes)
                )
            )

    async def entry_image(self, pack_id, entry_id, revision):
        """Read only the complete validated original for the displayed entry."""
        self.configuration(pack_id)
        result = await self.owner.images._disk(
            lambda: self.owner.semantic.indexer.manage_entries(
                pack_id, edit=(entry_id, revision, "image", {})
            )
        )
        return result if self._current() else {"state": "unavailable"}

    def operation(self, event):
        """Read options only from this owner's actual committed library parent.

        Args:
            event: Exact original prepared event, never a decoded option dictionary.

        Returns:
            Force/retry flags and a stable actual parent origin. Ordinary chat or
            standalone preparation has no explicit paid-refresh permission.
        """
        pack_id = self.pack(event)
        run = self._runs.get(pack_id)
        if run is None or run["event"] is not event or not run["job_id"]:
            return False, False, None
        return (
            run["force"],
            run["mode"] == "retry_failed",
            run["force_origin"] or run["job_id"],
        )

    def admission(self, event):
        """Read the committed exact queue and concurrency for this issued event.

        Args:
            event: Original management event bound to the actual parent producer.

        Returns:
            Immutable inventory and effective concurrency, or None for a caller
            without a committed original library workflow. This grants no source
            access; builders must still revalidate each admitted file.
        """
        pack_id = self.pack(event)
        run = self._runs.get(pack_id)
        if run is None or run["event"] is not event or not run["job_id"]:
            return None
        return run["inventory"], run["concurrency"]

    async def start(
        self,
        pack_id,
        *,
        operator,
        request_id=None,
        mode="full",
        force=False,
        concurrency=None,
        _resume_from=None,
        _recovery_revision=None,
    ):
        """Start one original durable workflow and return its committed handle.

        Args:
            pack_id: Explicit actual installed-pack selection from original PC code.
            operator: Original authenticated local username supplied by the route.
            request_id: Stable browser intention identity. Repeating a lost
                response returns its durable handle, including after reload.
            mode: Full indexing or descriptions only, preserving the current
                configured concurrency. An active mode cannot be changed in place.
            force: Explicit operator request to refresh automatic entries.
            concurrency: Explicit 1..16 worker limit, or the original configured
                limit for a new job and the admitted limit for a resumed job.
            _resume_from: Trusted actual paused parent issued by resume, never an
                HTTP or model parameter. It preserves the original refresh origin.
            _recovery_revision: Actual reviewed unknown workflow version, if any.

        Returns:
            Actual local job status after the original action claim commits. A
            duplicate start joins the same running pack workflow; losing this
            browser waiter does not cancel already admitted work.

        Raises:
            ValueError: The original pack/operator/account or current owner changed.
        """
        self.configuration(pack_id)
        if not isinstance(mode, str) or mode.strip().lower() not in {
            "full",
            "caption_only",
            "retry_failed",
            "index_only",
        }:
            raise ValueError("Library workflow mode is unavailable")
        mode = mode.strip().lower()
        if type(force) is not bool:
            raise ValueError("Library force option must be a boolean")
        if concurrency is not None and (
            type(concurrency) is not int or not 1 <= concurrency <= 16
        ):
            raise ValueError("Library concurrency must be an integer from 1 to 16")
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("An original authenticated operator is required")
        operator = operator.strip()
        request_id = uuid4().hex if request_id is None else request_id
        if not isinstance(request_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", request_id
        ):
            raise ValueError("Library request identity is invalid")
        async with self._starts.setdefault(pack_id, asyncio.Lock()):
            await self.owner.actions.recover()
            async with self.owner.actions.database.get_db() as session:
                if _recovery_revision is not None:
                    recovered = await session.scalar(
                        select(ExternalActionJob.job_id)
                        .where(
                            ExternalActionJob.namespace == "meme_index_workflow",
                            func.json_extract(
                                ExternalActionJob.request, "$.recovery_from"
                            )
                            == _resume_from,
                            func.json_extract(
                                ExternalActionJob.request, "$.recovery_revision"
                            )
                            == _recovery_revision,
                            ExternalActionJob.state != "not_submitted",
                        )
                        .order_by(ExternalActionJob.created_at)
                        .limit(1)
                    )
                    if recovered is not None:
                        return await self.status(recovered)
                stored = (
                    (
                        await session.execute(
                            select(ExternalActionJob.job_id).where(
                                ExternalActionJob.namespace == "meme_index_workflow",
                                func.json_extract(ExternalActionJob.request, "$.kind")
                                == "meme_index_workflow_v1",
                                func.json_extract(
                                    ExternalActionJob.request, "$.client_request_id"
                                )
                                == request_id,
                                func.json_extract(
                                    ExternalActionJob.request, "$.pack_id"
                                )
                                == pack_id,
                                func.json_extract(
                                    ExternalActionJob.request, "$.operator"
                                )
                                == operator,
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
            if stored is not None:
                state = await self.status(stored)
                if (
                    state.get("mode", mode) != mode
                    or state.get("force", False) != force
                    or concurrency is not None
                    and state.get("concurrency") != concurrency
                ):
                    raise ValueError("Original request options differ")
                return state
            async with self.owner.actions.database.get_db() as session:
                latest = (
                    await session.execute(
                        select(
                            ExternalActionJob.job_id,
                            ExternalActionJob.state,
                            func.json_extract(
                                ExternalActionJob.receipt, "$.workflow_state"
                            ),
                        )
                        .where(
                            ExternalActionJob.namespace == "meme_index_workflow",
                            func.json_extract(ExternalActionJob.request, "$.pack_id")
                            == pack_id,
                        )
                        .order_by(ExternalActionJob.created_at.desc())
                        .limit(1)
                    )
                ).first()
            if latest is not None:
                identity, state, workflow = latest
                if state == "unknown" and (
                    _resume_from != identity or _recovery_revision is None
                ):
                    raise ValueError(
                        "The latest unknown library workflow requires review"
                    )
                if (
                    mode == "index_only"
                    and _resume_from is None
                    and workflow == "paused"
                ):
                    raise ValueError("An original library queue is paused")
            self.configuration(pack_id)
            previous = self._runs.get(pack_id)
            if (
                previous is not None
                and not previous["task"].done()
                and previous["job_id"]
            ):
                state = await self.status(previous["job_id"])
                if state.get("state") not in {"requested", "running"}:
                    # The durable outcome can precede the outer waiter's last
                    # source checks. Drain that tail before admitting a new mode.
                    await asyncio.shield(previous["task"])
                    self.configuration(pack_id)
            if previous is not None and not previous["task"].done():
                if (
                    previous["mode"] != mode
                    or previous["force"] != force
                    or concurrency is not None
                    and previous["concurrency"] != concurrency
                ):
                    raise ValueError("A different library mode is already running")
                completed, _pending = await asyncio.wait(
                    (previous["ready"], previous["task"]),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if previous["ready"] in completed:
                    return await self.status(previous["ready"].result())
                return previous["task"].result()
            settings = self.owner.catalog._settings()
            unavailable = await self.owner.images._disk(
                self.owner.semantic.job_unavailability, pack_id, settings
            )
            if reason := unavailable.get(mode):
                return {"state": "unavailable", "reason": reason}
            event = await self.prepare(pack_id, operator=operator)
            prepared = event.get_extra("_companion_prepared")
            grant = self._grants[event]
            force_origin = None
            queue = None
            if _resume_from is not None:
                async with self.owner.actions.database.get_db() as session:
                    original = await session.get(ExternalActionJob, _resume_from)
                    if original is None or original.namespace != "meme_index_workflow":
                        raise ValueError("Original paused workflow is unavailable")
                    original_request = json.loads(original.request)
                    original_receipt = (
                        json.loads(original.receipt) if original.receipt else {}
                    )
                    if (
                        (
                            original.state != "unknown"
                            or self._unknown_revision(original) != _recovery_revision
                            if _recovery_revision is not None
                            else original.state != "acknowledged"
                            or original_receipt.get("workflow_state") != "paused"
                        )
                        or original_request.get("kind") != "meme_index_workflow_v1"
                        or original_request.get("pack_id") != pack_id
                        or original_request.get("mode") != mode
                        or original_request.get("force", False) != force
                        or original.domain != prepared.domain
                        or original_request.get("configuration_hash")
                        != grant.configured.configuration_hash
                    ):
                        raise ValueError(
                            "Original paused workflow configuration or domain changed"
                        )
                    force_origin = (
                        original_request.get("force_origin") or original.job_id
                    )
                    queue = original_request.get("queue")
                    if not isinstance(queue, dict):
                        raise ValueError(
                            "Original admitted library queue is unavailable"
                        )
                    if concurrency is None:
                        concurrency = original_request.get("concurrency")
            else:
                inventory = await self.owner.images._disk(
                    self.owner.semantic.indexer.inventory, event, pack_id
                )
                queue = {
                    "entries": [
                        {
                            "identifier": entry.identifier,
                            "pack_id": entry.pack_id,
                            "category": entry.category,
                            "sha256": entry.sha256,
                            "_filename": entry._filename,
                        }
                        for entry in inventory[0]
                    ],
                    "categories": [list(row) for row in inventory[1]],
                }
            if concurrency is None:
                configured = self.owner.catalog._settings().get("semantic", {})
                try:
                    concurrency = max(
                        1, min(16, int(configured.get("concurrency") or 1))
                    )
                except (TypeError, ValueError):
                    concurrency = 1
            if type(concurrency) is not int or not 1 <= concurrency <= 16:
                raise ValueError("Original admitted library concurrency is unavailable")
            inventory = (
                tuple(MemeCatalogEntry(**row) for row in queue["entries"]),
                tuple(tuple(row) for row in queue["categories"]),
            )
            ready = asyncio.get_running_loop().create_future()
            run = {
                "event": event,
                "ready": ready,
                "job_id": None,
                "pause_requested": False,
                "mode": mode,
                "force": force,
                "force_origin": force_origin,
                "inventory": inventory,
                "concurrency": concurrency,
            }
            request = {
                "kind": "meme_index_workflow_v1",
                "pack_id": pack_id,
                "mode": mode,
                "force": force,
                "force_origin": force_origin,
                "occurrence_id": grant.configured.occurrence_id,
                "configuration_hash": grant.configured.configuration_hash,
                "operator": grant.operator,
                "client_request_id": request_id,
                "queue": queue,
                "concurrency": concurrency,
            }
            if _recovery_revision is not None:
                request.update(
                    recovery_from=_resume_from, recovery_revision=_recovery_revision
                )

            async def permitted(actual, _request):
                try:
                    return actual is event and self.pack(actual) == pack_id
                except (ValueError, RuntimeError):
                    return False

            async def perform():
                producer = asyncio.current_task()
                self._producers.add(producer)
                producer.add_done_callback(self._producers.discard)
                active_event_registry.register_background_task(event, producer)
                identity = self.owner.actions.current_job_id
                run["job_id"] = identity
                if not ready.done():
                    ready.set_result(identity)
                builder = asyncio.create_task(
                    self.owner.semantic.rebuild_index(event, pack_id, index_only=True)
                    if mode == "index_only"
                    else self.owner.semantic.rebuild_index(event, pack_id)
                    if mode != "caption_only"
                    else self.owner.semantic.describe_library(event, pack_id)
                )
                run["builder"] = builder
                try:
                    generation = await builder
                except asyncio.CancelledError:
                    if run["pause_requested"] and self._current():
                        return {"state": "acknowledged", "workflow_state": "paused"}
                    raise
                except (OSError, ValueError, RuntimeError):
                    return {"state": "rejected", "reason": "generation_unavailable"}
                return {
                    "state": "acknowledged",
                    "generation": {
                        key: generation[key]
                        for key in (
                            "item_count",
                            "embedding_provider_id",
                            "embedding_model",
                            "review_required",
                        )
                        if key in generation
                    },
                }

            task = asyncio.create_task(
                self.owner.actions.run(
                    event,
                    prepared,
                    "meme_index_workflow",
                    request,
                    perform,
                    authorize=permitted,
                )
            )
            run["task"] = task
            self._runs[pack_id] = run

            def settled(done):
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(settled)
            completed, _pending = await asyncio.wait(
                (ready, task), return_when=asyncio.FIRST_COMPLETED
            )
            if ready in completed:
                return await self.status(ready.result())
            return task.result()

    async def pause(self, identity):
        """Stop waiting work while already submitted entry requests settle.

        Args:
            identity: Current original workflow handle selected by the operator.

        Returns:
            Its actual settled or paused status. Cancelling this HTTP waiter
            does not cancel settlement or erase uncertain entry outcomes.
        """
        state = await self.status(identity)
        if state.get("state") != "running":
            return state
        for run in tuple(self._runs.values()):
            if run["job_id"] == identity and not run["task"].done():
                run["pause_requested"] = True
                builder = run.get("builder")
                if builder is not None and not builder.done():
                    builder.cancel()
                await asyncio.shield(run["task"])
                break
        return await self.status(identity)

    async def resume(self, identity, *, operator, request_id, concurrency=None):
        """Explicitly orchestrate a paused library using existing entry receipts.

        Args:
            identity: Actual paused parent workflow, never an unknown paid entry.
            operator: Original authenticated local username.
            request_id: Stable identity for this explicit resume intention.
            concurrency: Explicit new 1..16 limit, or the original admitted limit.

        Returns:
            A new durable parent handle. Known entries are reused and unknown
            billed outcomes remain blocked by their original exact identities.

        Raises:
            ValueError: This workflow is unavailable or has not been paused.
        """
        state = await self.status(identity)
        if state.get("state") != "paused":
            raise ValueError("Only an actual paused library workflow can resume")
        return await self.start(
            state["pack_id"],
            operator=operator,
            request_id=request_id,
            mode=state["mode"],
            force=state.get("force", False),
            concurrency=concurrency,
            _resume_from=identity,
        )

    @staticmethod
    def _unknown_revision(job):
        return hashlib.sha256(
            json.dumps(
                [job.job_id, job.state, job.updated_at, job.fingerprint]
            ).encode()
        ).hexdigest()

    async def recover_unknown(
        self, identity, *, operator, request_id, expected_revision
    ):
        """Resume the same admitted queue after an operator reviews uncertainty.

        Args:
            identity: Actual unknown parent workflow.
            operator: Original authenticated local username.
            request_id: Stable explicit recovery request identity.
            expected_revision: Previously inspected unknown workflow revision.

        Returns:
            A new orchestration handle. Original child receipts stay authoritative
            and the original force origin is reused for any charged intent.
        """
        state = await self.status(identity)
        if (
            state.get("state") != "unknown"
            or state.get("review_revision") != expected_revision
        ):
            raise ValueError("Unknown workflow review is stale")
        return await self.start(
            state["pack_id"],
            operator=operator,
            request_id=request_id,
            mode=state["mode"],
            force=state.get("force", False),
            _resume_from=identity,
            _recovery_revision=expected_revision,
        )

    async def status(self, identity):
        """Read only actual workflow metadata for the original local operator.

        Args:
            identity: Actual durable workflow handle returned after admission.

        Returns:
            Current technical state and complete generation counts/model route,
            without private requests, source text, file paths or operator names.
            This makes no model, account lookup, HTTP, download or QQ call.
        """
        if not self._current() or not isinstance(identity, str):
            return {"state": "unavailable"}
        await self.owner.actions.recover()
        if not self._current():
            return {"state": "unavailable"}
        async with self.owner.actions.database.get_db() as session:
            job = await session.get(ExternalActionJob, identity)
            if job is None or job.namespace != "meme_index_workflow":
                return {"state": "unavailable"}
            request = json.loads(job.request)
            if request.get("kind") != "meme_index_workflow_v1":
                return {"state": "unavailable"}
            receipt = json.loads(job.receipt) if job.receipt else {}
            running = any(
                run["job_id"] == identity and not run["task"].done()
                for run in self._runs.values()
            )
            result = {
                "job_id": job.job_id,
                "pack_id": request["pack_id"],
                "mode": request["mode"],
                "force": request.get("force", False),
                "concurrency": request.get("concurrency"),
                "queue_count": len(request.get("queue", {}).get("entries", [])),
                "state": "running"
                if running and job.state == "requested"
                else job.state,
            }
            if receipt.get("generation"):
                result["generation"] = {
                    key: receipt["generation"][key]
                    for key in (
                        "item_count",
                        "embedding_provider_id",
                        "embedding_model",
                        "review_required",
                    )
                    if key in receipt["generation"]
                }
            if receipt.get("reason"):
                result["reason"] = receipt["reason"]
            if (
                job.state == "acknowledged"
                and receipt.get("workflow_state") == "paused"
            ):
                result["state"] = "paused"
            if job.state == "unknown":
                result["retry_allowed"] = False
                result["review_revision"] = self._unknown_revision(job)
                counts = await session.execute(
                    select(ExternalActionJob.state, func.count())
                    .where(ExternalActionJob.parent_job_id == job.job_id)
                    .group_by(ExternalActionJob.state)
                )
                result["child_action_states"] = dict(counts.all())
        return result if self._current() else {"state": "unavailable"}

    async def close(self):
        """Drain owned orchestration and release only exact original callbacks.

        Shared model/resource owners retain and settle their actual requests under
        the original companion lifecycle; this owner never closes shared clients.

        Raises:
            CancelledError: Close was cancelled after owned tasks drained.
        """
        self._closed = True
        if self._closing is None:
            for producer in tuple(self._producers):
                producer.cancel()
            self._closing = asyncio.gather(
                *(run["task"] for run in self._runs.values()), return_exceptions=True
            )
        cancelled = False
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                cancelled = True
        self._closing.result()
        for (configured, _pack), (namespace, policy) in self._registrations.items():
            configured.unregister(namespace, policy)
        self._registrations.clear()
        self._grants.clear()
        self._runs.clear()
        if cancelled:
            raise asyncio.CancelledError
