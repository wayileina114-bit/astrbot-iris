"""Configured space interactions use original Cron, account grants and action claims."""

import asyncio
import copy
import hashlib
import inspect
import json
import re
import secrets
import time
import weakref
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from astrbot.core import logger
from astrbot.core.companion.configured_actions import ConfiguredActionInput
from astrbot.core.companion.diary import _owner_ids_from_config
from astrbot.core.companion.life import (
    life_qzone_direct,
    life_qzone_publication_claims,
    life_qzone_publication_denial,
    life_settings,
    read_life_publication_entry,
)
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.cron.manager import BasicJobOutcome, native_execution
from astrbot.core.db.po import (
    CronJob,
    ExternalActionJob,
    ExternalSourceHead,
    ExternalSourceRevision,
    SourceRevision,
)
from astrbot.core.utils.source_image import (
    ImageInputError,
    ImageIntegrityError,
    inspect_image,
)

from .generation import private_publication_records
from .participation import HostQzoneParticipation
from .patrol import (
    PatrolFailure,
    PatrolOutcome,
    PatrolSummary,
    classify_owner_visibility,
    patrol_audience,
    persist_patrol_receipt,
)
from .publication import HostQzonePublication
from .self_review import (
    SelfReviewRequest,
    check_publication_cooldown,
    review_qzone_post,
)

# Retain terminal delayed `:due:` child jobs long enough for self-healing
# diagnostics (24h window) while preventing unbounded cron table growth.
_DUE_JOB_RETENTION_SECONDS = 7 * 24 * 60 * 60
_MAX_CONSECUTIVE_EMPTY_PAGES = 2
_MAX_REVIEW_IMAGE_BYTES = 8 * 1024 * 1024
_SECRET_LIKE = re.compile(
    r"(?i)(?:bearer\s+\S+|sk-[A-Za-z0-9_-]+|https?://\S+|cookie|p_skey|skey|token|secret|password)"
)


def _sanitize_reason_code(value: object, default: str) -> str:
    """Return a controlled snake_case reason code safe for logs and CronJob.last_error."""
    if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,80}", value):
        return value
    return default


def _sanitize_parent_error(value: object, default: str) -> str:
    """Redact secrets/URLs/long text while preserving structured patrol summaries."""
    if not isinstance(value, str):
        return default
    cleaned = " ".join(value.split())
    if not cleaned:
        return default
    if re.fullmatch(r"[a-z0-9_]{1,80}", cleaned):
        return cleaned
    if _SECRET_LIKE.search(cleaned):
        return default
    # Strip long numeric tokens (such as QQ numbers) from diagnostic text.
    cleaned = re.sub(r"\b\d{6,}\b", "[id]", cleaned)
    return cleaned[:160]


def _read_bounded_image(path: Path, expected_sha256: str | None):
    """Read at most 8 MiB + 1 byte off the event loop and detect real pixel MIME."""
    with path.open("rb") as handle:
        raw = handle.read(_MAX_REVIEW_IMAGE_BYTES + 1)
    if not raw or len(raw) > _MAX_REVIEW_IMAGE_BYTES:
        raise ValueError("media_size_invalid")
    if expected_sha256 and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("media_digest_mismatch")
    media_type, _dimensions = inspect_image(raw)
    return raw, media_type


def _resolve_trusted_owner_id(config: object, *, bot_id: str, platform: str) -> tuple[str, str | None]:
    """Return (status, owner_id) using strictly the unique configured identity owner."""
    if platform != "aiocqhttp":
        return "unbound", None
    owners = _owner_ids_from_config(config)
    if not owners:
        return "unbound", None
    if len(owners) > 1:
        return "ambiguous", None
    owner_id = owners[0]
    if owner_id == str(bot_id):
        return "unbound", None
    return "resolved", owner_id


def _cron_timestamp(job) -> datetime | None:
    """Return a UTC-aware timestamp for a cron job's most recent activity."""
    for value in (
        getattr(job, "updated_at", None),
        getattr(job, "last_run_at", None),
        getattr(job, "created_at", None),
    ):
        if isinstance(value, datetime):
            return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    scheduled = (getattr(job, "payload", None) or {}).get("scheduled_for")
    if isinstance(scheduled, str):
        try:
            parsed = datetime.fromisoformat(scheduled)
            return (
                parsed.replace(tzinfo=UTC)
                if parsed.tzinfo is None
                else parsed.astimezone(UTC)
            )
        except ValueError:
            return None
    return None


def _scope_from_domain(domain: object) -> str | None:
    """Derive canonical 5-element scope JSON from a 6-element companion domain."""
    if not isinstance(domain, str) or not domain:
        return None
    try:
        parts = json.loads(domain)
    except (ValueError, TypeError):
        return None
    if (
        not isinstance(parts, list)
        or len(parts) != 6
        or not all(isinstance(part, str) for part in parts)
        or not all(parts[:5])
    ):
        return None
    return json.dumps(parts[:3] + parts[4:], ensure_ascii=False, separators=(",", ":"))


def _account_prefix(scope_or_account: object) -> list[str] | None:
    if not isinstance(scope_or_account, str) or not scope_or_account:
        return None
    try:
        parts = json.loads(scope_or_account)
    except (ValueError, TypeError):
        return None
    if (
        not isinstance(parts, list)
        or len(parts) < 3
        or not all(isinstance(part, str) and part for part in parts[:3])
    ):
        return None
    return parts[:3]


def _unique_configured_ref(raw_refs: object) -> tuple[str, str] | None:
    """Return the unique (source_id, revision) configured ref, or None."""
    if not isinstance(raw_refs, str) or not raw_refs:
        return None
    try:
        refs = json.loads(raw_refs)
    except (ValueError, TypeError):
        return None
    if not isinstance(refs, list):
        return None
    configured = []
    for item in refs:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not isinstance(item[0], str)
            or not isinstance(item[1], str)
        ):
            return None
        if item[0].startswith("configured:"):
            if not item[1]:
                return None
            configured.append((item[0], item[1]))
    if len(configured) != 1:
        return None
    return configured[0]


async def _verify_configured_source(
    session,
    scope: str,
    source_id: str,
    expected_revision: str,
    *,
    expected_namespace: str,
) -> dict | None:
    """Verify a configured_intention SourceRevision by PK and content sha256."""
    if not source_id.startswith("configured:") or not expected_revision:
        return None
    row = await session.get(SourceRevision, (scope, source_id, expected_revision))
    if row is None or not isinstance(row.content, str):
        return None
    if hashlib.sha256(row.content.encode()).hexdigest() != expected_revision:
        return None
    try:
        doc = json.loads(row.content)
    except (ValueError, TypeError):
        return None
    if not isinstance(doc, dict) or doc.get("source_kind") != "configured_intention":
        return None
    if doc.get("message_id") != source_id:
        return None
    cfg = doc.get("configuration")
    if not isinstance(cfg, dict):
        return None
    if cfg.get("namespace") != expected_namespace:
        return None
    occurrence_id = cfg.get("occurrence_id")
    if not isinstance(occurrence_id, str) or not occurrence_id.strip():
        return None
    return doc


@dataclass(frozen=True)
class _Run:
    """Runtime-owned original occurrence, never decoded from a model argument."""

    job_id: str
    payload: str
    configuration_hash: str
    occurrence_id: str
    scheduled_for: datetime
    kind: str = "comment"
    root_occurrence_id: str | None = None


class HostQzoneAutomation:
    """Own configured consumers without another scheduler, client or model loop."""

    parent_id = "qzone-comment:recurring"

    def __init__(self, actions):
        self.actions, self.service = actions, actions.service
        self.context = self.service.context
        self.cron = self.context.cron_manager
        self.grants = self.context.companion_configured_actions
        self._policy = self._configuration
        self.parents = {
            "comment": self.parent_id,
            "publish": "qzone-publish:recurring",
            "reply": "qzone-reply:recurring",
        }
        self._handlers = {
            "qzone.comment": self.dispatch,
            "qzone.comment.execute": self.execute,
            "qzone.publish": partial(self.dispatch, kind="publish"),
            "qzone.publish.execute": partial(self.execute, kind="publish"),
            "qzone.reply": partial(self.dispatch, kind="reply"),
            "qzone.reply.execute": partial(self.execute, kind="reply"),
        }
        self.publication = HostQzonePublication(self)
        self._closed, self._active, self._close_task = False, False, None
        self._runs, self._jobs = set(), set()
        self._events = weakref.WeakKeyDictionary()
        self._blocked_warn_state = {}
        self._lock = asyncio.Lock()

    def _configuration(self):
        """Read current original settings without mixing execution state into them."""
        current = self.context.companion_configuration
        return {
            "enabled": not self._closed and capability_enabled(current, "qzone"),
            "qzone": copy.deepcopy(dict(self.service.configuration)),
            "timezone": self.context.get_config().get("timezone"),
        }

    def _definition(self):
        """Return one live policy snapshot and its original configured grant hash."""
        definition = self._configuration()
        fingerprint = hashlib.sha256(
            json.dumps(
                definition,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()
        return definition, fingerprint

    async def initialize(self):
        """Register exact original owners, then reconcile known definitions.

        Raises:
            ValueError: Another owner is active, or retained settings are invalid.
        """
        if self._closed:
            raise ValueError("QQ-space automation owner is closed")
        if self._active:
            return
        if any(
            self.cron._native_handlers.get(name) not in (None, handler)
            for name, handler in self._handlers.items()
        ) or any(
            getattr(owner, "automation", None) not in (None, self)
            for owner in (self.actions, self.service)
        ):
            raise ValueError("QQ-space automation already has an owner")
        if any(
            self.grants._policies.get("qzone." + kind) not in (None, self._policy)
            for kind in (*self.parents, "life")
        ):
            raise ValueError("QQ-space configured namespace already has an owner")
        if self.service.sources.external_source_policies.get("qzone_life") not in (
            None,
            self,
        ):
            raise ValueError("QQ-space life publication already has an owner")
        for kind in (*self.parents, "life"):
            self.grants.register("qzone." + kind, self._policy)
        self.service.sources.external_source_policies["qzone_life"] = self
        for name, handler in self._handlers.items():
            self.cron.register_native_handler(name, handler)
        self.actions.automation = self.service.automation = self
        self._active = True
        try:
            self.publication.drafts.initialize()
            self.publication.notifications.initialize()
            await self.reconcile()
        except BaseException:
            await self.close()
            raise

    async def reconcile(self):
        """Preserve configured cron/offset and recover only known unstarted work.

        Raises:
            ValueError: Current settings or an existing definition are incompatible.
        """
        async with self._lock:
            if self._closed:
                raise ValueError("QQ-space automation owner is closed")
            definition, fingerprint = self._definition()
            for kind in self.parents:
                await self._reconcile_task(kind, definition, fingerprint)

    async def _reconcile_task(self, kind, definition, fingerprint):
        """Reconcile one original task without coupling independent cron routes.

        Args:
            kind: Program-owned comment or publication task.
            definition: Current original functional settings snapshot.
            fingerprint: Exact registered configuration digest.

        Raises:
            ValueError: Existing ownership or retained scheduling settings conflict.
        """
        if kind not in self.parents:
            raise ValueError("Unknown QQ-space configured task")
        parent_id, handler_name = self.parents[kind], "qzone." + kind
        label = {
            "comment": "QQ空间自动评论",
            "publish": "QQ空间自动发布",
            "reply": "QQ空间自动回评",
        }[kind]
        trigger = definition["qzone"].get("trigger", {})
        clock = trigger.get(kind + "_cron", "")
        if not isinstance(clock, str) or any(
            type(trigger.get(key, default)) is not int
            or trigger.get(key, default) < minimum
            for key, default, minimum in (
                (kind + "_offset", 0, 0),
                ("comment_latest_count", 1, 1),
            )
        ):
            raise ValueError("Configured QQ-space comment trigger is invalid")
        for key in ("like_when_comment", "send_admin"):
            if type(trigger.get(key, False)) is not bool:
                raise ValueError("Configured QQ-space trigger flag is invalid")
        existing = None
        for job in await self.cron.list_jobs():
            handler = (job.payload or {}).get("_native_handler")
            if job.job_id == parent_id and handler != handler_name:
                raise ValueError("QQ-space cron identity is owned by another producer")
            if handler not in {handler_name, handler_name + ".execute"}:
                continue
            self._jobs.add(job.job_id)
            if job.job_id == parent_id:
                existing = job
            owned_running = self.cron._native_handlers.get(handler) is self._handlers[
                handler
            ] and any(
                not task.done() for task in self.cron._running_tasks.get(job.job_id, ())
            )
            if (
                job.status == "running"
                and not owned_running
                or job.status == "unknown"
                and (job.run_once or not job.enabled)
            ):
                if job.enabled or job.status == "running":
                    await self.cron.update_job(
                        job.job_id, enabled=False, status="unknown"
                    )
            elif handler == handler_name + ".execute" and not owned_running:
                job_hash = (job.payload or {}).get("configuration_hash")
                if job.status == "paused":
                    if definition["enabled"] and job_hash == fingerprint:
                        await self.cron.update_job(
                            job.job_id, enabled=True, status="scheduled"
                        )
                    elif job_hash != fingerprint:
                        await self.cron.delete_job(job.job_id)
                        self._jobs.discard(job.job_id)
                elif job.status == "scheduled" and job.enabled:
                    if job_hash != fingerprint:
                        await self.cron.delete_job(job.job_id)
                        self._jobs.discard(job.job_id)
                    elif not definition["enabled"]:
                        await self.cron.update_job(
                            job.job_id, enabled=False, status="paused"
                        )
                elif (
                    job.run_once
                    and not job.enabled
                    and job.status in {"failed", "cancelled"}
                ):
                    stamp = _cron_timestamp(job)
                    if (
                        stamp is not None
                        and (datetime.now(UTC) - stamp).total_seconds()
                        >= _DUE_JOB_RETENTION_SECONDS
                    ):
                        await self.cron.delete_job(job.job_id)
                        self._jobs.discard(job.job_id)
        if not definition["enabled"] or not clock.strip():
            if existing and existing.enabled:
                await self.cron.update_job(
                    existing.job_id, enabled=False, status="paused"
                )
            return
        payload = {
            "configuration_hash": fingerprint,
            "_native_handler": handler_name,
        }
        if existing is not None:
            if existing.status in {"running", "blocked"} or (
                existing.status == "unknown" and not existing.enabled
            ):
                return
            await self.cron.update_job(
                parent_id,
                cron_expression=clock.strip(),
                timezone=definition["timezone"],
                payload=payload,
                enabled=existing.enabled or existing.status == "paused",
                status="unknown" if existing.status == "unknown" else "scheduled",
            )
        else:
            await self.cron.add_recurring_native_job(
                job_id=parent_id,
                name=label,
                handler_name=handler_name,
                cron_expression=clock.strip(),
                timezone=definition["timezone"],
                payload={"configuration_hash": fingerprint},
            )
        self._jobs.add(parent_id)

    def is_current(self, event):
        """Validate only actual registered service events in this bot-owned scope.

        Args:
            event: Original configured event, never a fabricated administrator.

        Returns:
            Whether this exact active execution still owns the event and policy.
        """
        run = self._events.get(event)
        grant = event.get_extra("_companion_configured_action")
        return (
            self._active
            and not self._closed
            and getattr(self.actions, "automation", None) is self
            and getattr(self.service, "automation", None) is self
            and isinstance(run, _Run)
            and (
                run.kind in self.parents or run.kind == "life" and self._life_enabled()
            )
            and event.get_extra("_qzone_automation_run") is run
            and isinstance(grant, ConfiguredActionInput)
            and grant.owner is self.grants
            and grant.namespace == "qzone." + run.kind
            and grant.policy is self._policy
            and self.grants.is_current(event, grant)
            and grant.configuration_hash == run.configuration_hash
            and grant.occurrence_id == run.occurrence_id
            and not event.get_group_id()
            and event.get_self_id() == event.get_sender_id() == grant.target_id
        )

    async def authorize(self, event, *, operation=None):
        """Recheck actual original job enablement and current selected persona.

        Args:
            event: Exact live service event retained by this execution.
            operation: Optional actual effect; read-only consumers leave it unset.

        Returns:
            Whether its original definition still permits new paid/external work.
        """
        if not self.is_current(event):
            return False
        kind = self._events[event].kind
        if operation is not None and (
            operation
            not in {
                "publish": ("publish", "upload"),
                "life": ("publish", "upload"),
                "comment": ("comment", "like"),
                "reply": ("reply_comment",),
            }[kind]
            or kind == "comment"
            and operation == "like"
            and self.service.configuration.get("trigger", {}).get("like_when_comment")
            is not True
        ):
            return False
        run = self._events[event]
        grant = event.get_extra("_companion_configured_action")
        try:
            if (
                await self.grants._persona(grant.origin, "aiocqhttp")
                != grant.persona_id
            ):
                return False
            if kind == "life":
                return self.is_current(event)
            job = await self.cron.db.get_cron_job(run.job_id)
            parent = (
                job
                if run.job_id == self.parents[kind]
                else await self.cron.db.get_cron_job(self.parents[kind])
            )
            handler = (job.payload or {}).get("_native_handler") if job else None
            return (
                self.is_current(event)
                and job is not None
                and job.enabled
                and job.status == "running"
                and json.dumps(job.payload, sort_keys=True, separators=(",", ":"))
                == run.payload
                and self.cron._native_handlers.get(handler)
                is self._handlers.get(handler)
                and parent is not None
                and parent.enabled
                and parent.payload.get("configuration_hash") == run.configuration_hash
                and parent.payload.get("_native_handler") == "qzone." + kind
                and self.cron._native_handlers.get("qzone." + kind)
                is self._handlers["qzone." + kind]
            )
        except (ValueError, TypeError, KeyError, AttributeError):
            return False

    def _life_enabled(self):
        configuration = self.context.companion_configuration
        settings = life_settings(configuration)
        return (
            capability_enabled(configuration, "qzone")
            and life_qzone_direct(configuration)
            and settings["life_enabled"]
            and settings["life_allow_qzone_draft"]
        )

    def __call__(self, event, source, grant):
        run = self._events.get(event)
        return (
            self.is_current(event)
            and run.kind == "life"
            and source.get("namespace") == "qzone_life"
            and source.get("source_id")
            == self._life_source_id(event, run.occurrence_id)
            and grant.get("origin_id") == str(event.message_obj.message_id)
            and grant.get("persona_id") == event.get_extra("_trace_persona_id")
        )

    async def in_session(self, session, event, source, grant):
        if not self(event, source, grant):
            return False
        identity = self._events[event].occurrence_id
        asset = await self.publication.drafts.life_media_asset(session, identity)
        return (
            asset is not None
            and source.get("payload") == {"entry_id": identity, "assets": [asset[0]]}
            and self(event, source, grant)
        )

    @staticmethod
    def _life_source_id(event, entry_id):
        return hashlib.sha256(
            f"{entry_id}:{event.message_obj.message_id}".encode()
        ).hexdigest()

    async def publish_for_life(
        self, content, *, source_entry_id, now, emit_soul_effects: bool = True
    ):
        """Publish the planner's public text and the exact permitted artwork."""
        if not self._active or not self._life_enabled():
            return {"state": "unavailable", "reason": "life_publication_disabled"}
        run = None
        event = None
        try:
            async with self.service.database.get_db() as session:
                await session.execute(text("BEGIN"))
                source = await read_life_publication_entry(session, source_entry_id)
                if not source:
                    return {"state": "unavailable", "reason": "life_source_unavailable"}
                has_image = source["kind"] == "create_art"
                media = (
                    await self.publication.drafts.life_media_asset(
                        session, source_entry_id
                    )
                    if has_image
                    else None
                )
            if has_image and media is None:
                return {"state": "unavailable", "reason": "life_artwork_unavailable"}

            platform, account = await asyncio.wait_for(
                self.grants.resolve_account(), timeout=15
            )
            account_key = json.dumps(
                [platform.meta().name, platform.meta().id, account],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            cooldown_hours = (
                self.service.configuration.get("life_publish", {}).get(
                    "publish_cooldown_hours", 6
                )
            )
            if type(cooldown_hours) is not int or cooldown_hours < 0:
                return {
                    "state": "not_submitted",
                    "reason": "life_configuration_unavailable",
                }
            async with self.service.database.get_db() as session:
                cooling = False
                if cooldown_hours > 0:
                    cooling, _ = await check_publication_cooldown(
                        session, account_key, cooldown_hours
                    )
                if cooling:
                    return {"state": "not_submitted", "reason": "recent_qzone_post_cooldown"}
                previous = await session.scalar(
                    life_qzone_publication_claims(source_entry_id, account=account_key)
                )
            if previous is not None:
                return {
                    **life_qzone_publication_denial(previous),
                    "state": "already_published"
                    if previous == "acknowledged"
                    else "unknown",
                }
            _, fingerprint = self._definition()
            event = await self.grants.prepare(
                "qzone.life",
                occurrence_id=source_entry_id,
                scheduled_for=now,
                platform_id=platform.meta().id,
                bot_id=account,
                group_id="",
                target_id=account,
            )
            run = _Run("", "", fingerprint, source_entry_id, now, "life")
            self._events[event] = run
            event.set_extra("_qzone_automation_run", run)

            async def authorized():
                # Recheck the review provider and context before uploading or posting.
                if not await self.publication.authorized(event):
                    return False
                async with self.service.database.get_db() as session:
                    available = await read_life_publication_entry(
                        session, source_entry_id
                    )
                return available == source and self.is_current(event)

            if not await authorized():
                return {"state": "not_submitted", "reason": "life_source_changed"}
            citations = []
            if media is not None:
                media_id = self._life_source_id(event, source_entry_id)
                observed = await self.service.sources.observe_external_source(
                    event,
                    "qzone_life",
                    media_id,
                    {"entry_id": source_entry_id, "assets": [media[0]]},
                    immutable=True,
                )
                citations.append(
                    {
                        "namespace": "qzone_life",
                        "source_id": media_id,
                        "revision": observed["revision"],
                        "position": 0,
                    }
                )
            refs = tuple(
                json.dumps(item, ensure_ascii=False, sort_keys=True) for item in citations
            )
            media_bytes = ()
            if media is not None:
                owned = Path(media[1].owned_path)
                expected_sha = getattr(media[1], "sha256", None) or None
                try:
                    raw, real_mime = await asyncio.to_thread(
                        _read_bounded_image, owned, expected_sha
                    )
                except (OSError, ValueError, ImageInputError, ImageIntegrityError):
                    return {"state": "not_submitted", "reason": "media_invalid"}
                media_bytes = ((refs[0], raw, real_mime),)
            recent = await self.service.list_local_own_posts(event, limit=10)
            private_records = await private_publication_records(self.context, event)
            reviewed = await review_qzone_post(
                self,
                event,
                SelfReviewRequest(
                    draft_text=content,
                    media=refs,
                    media_bytes=media_bytes,
                    route="autonomous_life",
                    review_mode="auto",
                    recent_own_posts=recent,
                    private_overlap_corpus=private_records,
                    grounding_snapshot={"source_entry": {"entry_id": source_entry_id}},
                    timeout_seconds=30,
                ),
            )
            if not reviewed.approved:
                return {"state": "not_submitted", "reason": reviewed.reason}
            kept = set(reviewed.final_media)
            citations = [
                item for item, ref in zip(citations, refs, strict=True) if ref in kept
            ]
            outcome = await self.actions.publish(
                event,
                event.get_extra("_companion_prepared"),
                text=reviewed.final_text,
                media=citations,
                authorize=authorized,
                intent_key="qzone-life:" + source_entry_id,
                review_mode="literal",
            )
            if outcome.get("reason") == "life_entry_already_published":
                return {**outcome, "state": "already_published"}
            if outcome.get("reason") == "life_publication_unresolved":
                return {**outcome, "state": "unknown"}
            if outcome.get("state") in {"acknowledged", "published"}:
                try:
                    soul = getattr(self.context, "companion_soul", None)
                    if soul is not None:
                        from astrbot.core.companion.soul import resolve_soul_persona_id

                        pid = resolve_soul_persona_id(self.context, event=event)
                        now_ts = datetime.now(UTC).timestamp()
                        if emit_soul_effects:
                            await soul.apply_vitality_event(
                                pid,
                                f"qzone_life_post:{source_entry_id}",
                                "publish_qzone",
                                {"warmth": 0.03, "curiosity": 0.02},
                                now_ts=now_ts,
                            )
                            await soul.obsessions.observe_life_action(
                                persona_id=pid,
                                action="publish_qzone",
                                evidence=[{"title": reviewed.final_text[:80]}],
                                now_ts=now_ts,
                                note=reviewed.final_text[:100],
                                action_id=f"qzone:{source_entry_id}",
                            )
                        if kept and media is not None:
                            top_genes = await soul.prompt_genes(
                                persona_id=pid, scope_tag="public_life", limit=3,
                            )
                            if top_genes:
                                await soul.aesthetics.evolve_genes(
                                    persona_id=pid,
                                    generated_sha256=getattr(media[1], "sha256", "") or source_entry_id,
                                    injected_tags=top_genes,
                                    verdict="boost",
                                    note="qzone_life_post",
                                    job_id=f"qzone-art:{source_entry_id}",
                                    now_ts=now_ts,
                                )
                        hooks = getattr(self.context, "companion_hooks", None)
                        notify = getattr(hooks, "notify_owner_living_changed", None)
                        if callable(notify):
                            notify(pid, section="soul")
                except Exception:
                    pass
            return outcome
        except (ValueError, OSError, TimeoutError) as error:
            return {
                "state": "unavailable",
                "reason": "life_publication_preparation_failed",
                "error_type": type(error).__name__,
            }
        finally:
            if run is not None:
                self._events.pop(event, None)

    async def dispatch(self, *, configuration_hash, kind="comment"):
        """Retain configured delay as a durable original one-shot occurrence.

        Args:
            configuration_hash: Exact current original recurring-definition policy.
            kind: Actual registered task route, never a model argument.

        Returns:
            Original cron outcome; scheduling a delay submits no model request.
        """
        execution = native_execution.get()
        definition, actual = self._definition()
        if (
            self._closed
            or execution is None
            or kind not in self.parents
            or execution.job_id != self.parents[kind]
            or actual != configuration_hash
        ):
            return BasicJobOutcome("failed")
        task = asyncio.current_task()
        self._runs.add(task)
        try:
            handler_name = "qzone." + kind
            parent = await self.cron.db.get_cron_job(self.parents[kind])
            if (
                not parent
                or not parent.enabled
                or parent.payload
                != {"_native_handler": handler_name, "configuration_hash": actual}
                or self.cron._native_handlers.get(handler_name)
                is not self._handlers[handler_name]
            ):
                return BasicJobOutcome("failed")
            maximum = definition["qzone"].get("trigger", {}).get(kind + "_offset", 0)
            offset = (
                int(hashlib.sha256(execution.occurrence_id.encode()).hexdigest(), 16)
                % (maximum + 1)
                if maximum
                else 0
            )
            if offset:
                identity = (
                    "qzone-"
                    + kind
                    + ":due:"
                    + hashlib.sha256(execution.occurrence_id.encode()).hexdigest()[:44]
                )
                # Shutdown must also own a child committed before add returns.
                self._jobs.add(identity)
                await self.cron.add_native_job(
                    job_id=identity,
                    name="QQ空间自动任务（延迟）",
                    handler_name=handler_name + ".execute",
                    run_at=execution.started_at + timedelta(seconds=offset),
                    payload={
                        "configuration_hash": actual,
                        "occurrence_id": execution.occurrence_id,
                        "scheduled_for": execution.started_at.isoformat(),
                    },
                )
                return BasicJobOutcome("completed")
            return await self.execute(
                kind=kind,
                configuration_hash=actual,
                occurrence_id=execution.occurrence_id,
                scheduled_for=execution.started_at.isoformat(),
            )
        finally:
            self._runs.discard(task)

    @asynccontextmanager
    async def selfie_attempt(self, origin, attempt):
        """Bind a permitted known-failure retry to the same active Cron occurrence.

        Args:
            origin: Actual native publication event owning the original attempt.
            attempt: Program-selected configured attempt ordinal.

        Yields:
            Original event for the first attempt or an exact owned retry event.
        """
        if not await self.authorize(origin, operation="publish"):
            raise ValueError("Original selfie occurrence is unavailable")
        if not attempt:
            yield origin
            return
        run = self._events[origin]
        scope = origin.get_extra("_companion_configured_action")
        occurrence = f"{run.occurrence_id}:selfie:{attempt}"
        retry = await self.grants.prepare(
            "qzone.publish",
            occurrence_id=occurrence,
            scheduled_for=run.scheduled_for,
            platform_id=scope.platform.meta().id,
            bot_id=origin.get_self_id(),
            group_id="",
            target_id=origin.get_self_id(),
        )
        retry_run = replace(
            run,
            occurrence_id=occurrence,
            root_occurrence_id=run.root_occurrence_id or run.occurrence_id,
        )
        self._events[retry] = retry_run
        retry.set_extra("_qzone_automation_run", retry_run)
        retry.set_extra("_qzone_root_occurrence_id", retry_run.root_occurrence_id)
        try:
            if not await self.authorize(
                origin, operation="publish"
            ) or not await self.authorize(retry, operation="publish"):
                raise ValueError("Original selfie retry authority changed")
            yield retry
        finally:
            self._events.pop(retry, None)

    async def execute(
        self, *, configuration_hash, occurrence_id, scheduled_for, kind="comment"
    ):
        """Run one actual occurrence in a real bot service domain.

        Args:
            configuration_hash: Configuration frozen by the original recurring job.
            occurrence_id: Original stable occurrence, also retained by delayed jobs.
            scheduled_for: Its original aware time, independent of restart time.
            kind: Actual registered task route, never an event extra dictionary.

        Returns:
            Actual original-cron completed/failed/unknown outcome.
        """
        execution = native_execution.get()
        definition, actual = self._definition()
        if (
            self._closed
            or execution is None
            or execution.job_id not in self._jobs
            or kind not in self.parents
            or actual != configuration_hash
        ):
            return BasicJobOutcome("failed", error="qzone_execute_rejected")
        task = asyncio.current_task()
        self._runs.add(task)
        event = None
        run = None
        stage = "schedule_parse"
        started = time.monotonic()
        started_wall = time.time()
        is_delayed = execution.job_id != self.parents[kind]
        try:
            scheduled = datetime.fromisoformat(scheduled_for)
            if scheduled.tzinfo is None:
                raise ValueError("Scheduled QQ-space occurrence has no timezone")
            stage = "job_verify"
            job = await self.cron.db.get_cron_job(execution.job_id)
            if (
                job is None
                or not job.enabled
                or job.status != "running"
                or (job.payload or {}).get("_native_handler")
                not in {"qzone." + kind, "qzone." + kind + ".execute"}
            ):
                return BasicJobOutcome("failed", error="qzone_job_unavailable")
            stage = "account_resolve"
            platform, account = await self.grants.resolve_account()
            stage = "grant_prepare"
            event = await self.grants.prepare(
                "qzone." + kind,
                occurrence_id=occurrence_id,
                scheduled_for=scheduled,
                platform_id=platform.meta().id,
                bot_id=account,
                group_id="",
                target_id=account,
            )
            run = _Run(
                execution.job_id,
                json.dumps(job.payload, sort_keys=True, separators=(",", ":")),
                actual,
                occurrence_id,
                scheduled,
                kind,
                root_occurrence_id=occurrence_id,
            )
            self._events[event] = run
            event.set_extra("_qzone_automation_run", run)
            event.set_extra("_qzone_root_occurrence_id", occurrence_id)
            stage = "authorize"
            if not await self.authorize(event):
                return BasicJobOutcome("failed", error="qzone_authorization_unavailable")
            if kind == "publish":
                stage = "cooldown_check"
                cooldown_hours = definition["qzone"].get("life_publish", {}).get(
                    "publish_cooldown_hours", 6
                )
                if type(cooldown_hours) is not int or cooldown_hours < 0:
                    reason = "qzone_publish_cooldown_invalid"
                    if is_delayed:
                        await self._record_delayed_patrol_failure(run, reason)
                    await self._record_publish_patrol_receipt(
                        event, started_wall, status="failed", failed=1
                    )
                    return BasicJobOutcome("failed", error=reason)
                database = getattr(self.service, "database", None)
                cooling = False
                if database is not None and cooldown_hours > 0:
                    async with database.get_db() as session:
                        cooling, _ = await check_publication_cooldown(
                            session,
                            self._account_key(self.service.sources._scope(event)),
                            cooldown_hours,
                        )
                if cooling:
                    logger.info(
                        "Qzone publish skipped (stage=cooldown_check, reason=recent_qzone_post_cooldown, elapsed_ms=%.1f, transmitted=False, confirmed=False)",
                        (time.monotonic() - started) * 1000,
                    )
                    await self._record_publish_patrol_receipt(
                        event,
                        started_wall,
                        status="cooldown",
                        entry="delayed" if is_delayed else "scheduled",
                        stage="cooldown",
                        reason="recent_qzone_post_cooldown",
                    )
                    return BasicJobOutcome("completed")
                stage = "publish_run"
                outcome = await self.publication.run(event, definition["qzone"])
                publish_entry = "delayed" if is_delayed else "scheduled"
                if isinstance(outcome, PatrolOutcome) and isinstance(
                    outcome.receipt, dict
                ):
                    rec = outcome.receipt
                    rec_status = _sanitize_reason_code(
                        rec.get("status"),
                        "confirmed"
                        if rec.get("confirmed")
                        else (
                            "failed"
                            if outcome.state == "failed"
                            else (
                                "unknown"
                                if outcome.state == "unknown"
                                else "no_action"
                            )
                        ),
                    )
                    rec_confirmed = int(rec.get("confirmed") or 0)
                    rec_published = int(rec.get("published") or 0)
                    rec_unknown = int(rec.get("unknown") or 0)
                    rec_failed = int(rec.get("failed") or 0)
                    rec_not_submitted = int(rec.get("not_submitted") or 0)
                    rec_reason = _sanitize_reason_code(rec.get("reason"), "")
                    rec_error = _sanitize_reason_code(
                        rec.get("error_code") or outcome.error, ""
                    )
                    # Optional read-only cross-check against the exact ExternalActionJob.
                    action_job_id = getattr(outcome, "action_job_id", None)
                    if (
                        rec_confirmed > 0
                        and isinstance(action_job_id, str)
                        and action_job_id
                        and database is not None
                    ):
                        try:
                            async with database.get_db() as session:
                                job_row = await session.get(
                                    ExternalActionJob, action_job_id
                                )
                            if (
                                job_row is not None
                                and job_row.namespace == "qzone"
                                and job_row.state != "acknowledged"
                            ):
                                rec_confirmed = 0
                                rec_published = 0
                                if job_row.state in {"unknown", "requested"}:
                                    rec_status = "unknown"
                                    rec_unknown = 1
                                elif job_row.state == "not_submitted":
                                    rec_status = "not_submitted"
                                    rec_not_submitted = 1
                                else:
                                    rec_status = "failed"
                                    rec_failed = 1
                        except (SQLAlchemyError, OSError, ValueError, TypeError) as exc:
                            logger.warning(
                                "Qzone publish receipt cross-check skipped (%s)",
                                type(exc).__name__,
                            )
                    await self._record_publish_patrol_receipt(
                        event,
                        started_wall,
                        status=rec_status,
                        confirmed=rec_confirmed,
                        unknown=rec_unknown,
                        failed=rec_failed,
                        entry=_sanitize_reason_code(rec.get("entry"), publish_entry),
                        stage=_sanitize_reason_code(rec.get("stage"), stage),
                        reason=rec_reason,
                        error_code=rec_error,
                        not_submitted=rec_not_submitted,
                        published=rec_published,
                        uploaded_count=rec.get("uploaded_count")
                        if type(rec.get("uploaded_count")) is int
                        and rec.get("uploaded_count") >= 0
                        else None,
                        publish_started=rec.get("publish_started")
                        if type(rec.get("publish_started")) is bool
                        else None,
                        is_draft=bool(rec.get("is_draft", False)),
                    )
                    if outcome.state == "failed" and is_delayed:
                        await self._record_delayed_patrol_failure(
                            run, outcome.error or rec_error or "qzone_publish_failed"
                        )
                elif outcome.state == "failed":
                    err_code = _sanitize_reason_code(
                        outcome.error, "qzone_publish_failed"
                    )
                    await self._record_publish_patrol_receipt(
                        event,
                        started_wall,
                        status="failed",
                        failed=1,
                        entry=publish_entry,
                        stage=stage,
                        reason=err_code,
                        error_code=err_code,
                    )
                    if is_delayed:
                        await self._record_delayed_patrol_failure(run, err_code)
                elif outcome.state == "unknown":
                    err_code = _sanitize_reason_code(outcome.error, "")
                    await self._record_publish_patrol_receipt(
                        event,
                        started_wall,
                        status="unknown",
                        unknown=1,
                        entry=publish_entry,
                        stage=stage,
                        reason=err_code,
                        error_code=err_code,
                    )
                else:
                    # Plain BasicJobOutcome("completed") without PatrolOutcome must
                    # never leave a previous run's success visible as current.
                    await self._record_publish_patrol_receipt(
                        event,
                        started_wall,
                        status="no_action",
                        entry=publish_entry,
                        stage=stage,
                    )
                return outcome
            if kind == "reply":
                stage = "reply_run"
                outcome, _ = await self.publication.run_replies(event)
                if outcome.state == "failed" and is_delayed:
                    await self._record_delayed_patrol_failure(
                        run, outcome.error or "qzone_reply_failed"
                    )
                return outcome
            stage = "comment_cycle"
            return await self._cycle(event, definition["qzone"])
        except PatrolFailure as error:
            summary = _sanitize_parent_error(str(error), f"qzone_{kind}_failed")
            if run is not None and is_delayed:
                await self._record_delayed_patrol_failure(run, summary)
            return BasicJobOutcome("failed", error=summary)
        except (ValueError, TypeError, KeyError) as error:
            reason = _sanitize_reason_code(
                f"qzone_{kind}_{stage}_{type(error).__name__.lower()}",
                f"qzone_{kind}_failed",
            )
            logger.warning(
                "Qzone automated task failed (kind=%s, stage=%s, error_type=%s, reason=%s, delayed=%s, elapsed_ms=%.1f, correlation=%s)",
                kind,
                stage,
                type(error).__name__,
                reason,
                is_delayed,
                (time.monotonic() - started) * 1000,
                hashlib.sha256(str(occurrence_id).encode()).hexdigest()[:12],
            )
            if kind == "publish" and event is not None:
                await self._record_publish_patrol_receipt(
                    event,
                    started_wall,
                    status="failed",
                    failed=1,
                    entry="delayed" if is_delayed else "scheduled",
                    stage=stage,
                    reason=reason,
                    error_code=reason,
                )
            if run is not None and is_delayed:
                await self._record_delayed_patrol_failure(run, reason)
            return BasicJobOutcome("failed", error=reason)
        finally:
            if event is not None:
                self._events.pop(event, None)
            self._runs.discard(task)

    async def _record_publish_patrol_receipt(
        self,
        event,
        started_at: float,
        *,
        status: str,
        confirmed: int = 0,
        unknown: int = 0,
        failed: int = 0,
        entry: str = "",
        stage: str = "",
        reason: str = "",
        error_code: str = "",
        not_submitted: int = 0,
        published: int = 0,
        uploaded_count: int | None = None,
        publish_started: bool | None = None,
        is_draft: bool = False,
    ):
        """Record a content-free publish outcome row and optional detail snapshot."""
        authority = getattr(getattr(self.service, "context", None), "companion", None)
        database = getattr(authority, "database", None)
        domain_fn = getattr(authority, "domain", None)
        if database is None or not callable(domain_fn):
            return
        try:
            audience = patrol_audience(domain_fn(event))
            finished_at = max(started_at, time.time())
            base_receipt = {
                "operation": "publish",
                "manual": False,
                "started_at": started_at,
                "finished_at": finished_at,
                "confirmed": confirmed,
                "unknown": unknown,
                "failed": failed,
                "skipped_unresolved": 0,
                "unreadable": 0,
                "status": status,
            }
            detail: dict = {
                "published": published,
                "not_submitted": not_submitted,
                "unique_posts": 1 if confirmed > 0 else 0,
                "confirmed_posts": 1 if confirmed > 0 else 0,
                "confirmed_posts_complete": True,
                "metric_version": 2,
                "has_samples": bool(
                    confirmed or unknown or failed or not_submitted or is_draft
                ),
            }
            if entry:
                detail["entry"] = entry
            if stage:
                detail["stage"] = stage
            if reason:
                detail["reason"] = reason
            if error_code:
                detail["error_code"] = error_code
            if type(uploaded_count) is int and uploaded_count >= 0:
                detail["uploaded_count"] = uploaded_count
            if type(publish_started) is bool:
                detail["publish_started"] = publish_started
            if is_draft:
                detail["is_draft"] = True
            await persist_patrol_receipt(database, audience, base_receipt, detail)
        except (SQLAlchemyError, OSError, ValueError, TypeError, AttributeError) as exc:
            # Receipt storage must never fail or resubmit publication.
            logger.warning(
                "Qzone publish patrol receipt unavailable (%s)", type(exc).__name__
            )

    async def _record_delayed_patrol_failure(self, run, error):
        # A successful dispatch is finalized before its delayed occurrence runs.
        # Reconciliation can restore it to scheduled before the delayed run.
        # Match the exact dispatch so an old child cannot overwrite a newer run.
        safe_error = _sanitize_parent_error(error, f"qzone_{run.kind}_failed")
        try:
            async with self.cron.db.get_db() as session, session.begin():
                await session.execute(
                    update(CronJob)
                    .where(
                        CronJob.job_id == self.parents[run.kind],
                        CronJob.enabled.is_(True),
                        CronJob.status.in_(("completed", "scheduled")),
                        CronJob.last_run_at
                        == run.scheduled_for.astimezone(UTC).replace(tzinfo=None),
                        func.json_extract(CronJob.payload, "$._native_handler")
                        == "qzone." + run.kind,
                        func.json_extract(CronJob.payload, "$.configuration_hash")
                        == run.configuration_hash,
                    )
                    .values(status="failed", last_error=safe_error)
                )
        except (SQLAlchemyError, OSError, ValueError, TypeError) as exc:
            # Parent diagnostics backfill must never trigger resubmission.
            logger.warning(
                "Qzone delayed failure backfill unavailable (kind=%s, error_type=%s)",
                run.kind,
                type(exc).__name__,
            )

    async def _cycle(self, event, settings):
        """Read only the required detail pages, then use existing configured roles.

        Args:
            event: Actual authorized service intention.
            settings: Current original functional configuration snapshot.

        Returns:
            Original cron outcome, preserving silence and effect uncertainty.
        """
        trigger = settings.get("trigger", {})
        target = trigger.get("comment_latest_count", 1)
        window = min(settings.get("max_feed_limit", 20), 20)
        commented, scanned, cursor = 0, 0, ""
        detail_unavailable_count = 0
        available_posts_seen = 0
        empty_pages = 0
        page_steps = 0
        max_page_steps = window + _MAX_CONSECUTIVE_EMPTY_PAGES + 2
        seen_cursors: set[str] = set()
        seen_versions: dict[tuple[str, str, str, str], str] = {}
        attempted_posts: set[tuple[str, str, str, str]] = set()
        unique_authors: set[str] = set()
        unknown_author_items = 0
        feed_failed = False
        stop_reason = ""
        last_has_more: bool | None = None
        last_pagination_state = ""
        tail_unprocessed = 0
        funnel_upstream = {
            "pages": 0,
            "raw_count": 0,
            "available_count": 0,
            "unique_authors_page_sum": 0,
            "unknown_author_count": 0,
            "invalid_identity_count": 0,
            "unsupported_application_count": 0,
        }
        funnel_detail = {
            "selected": 0,
            "duplicate_in_slice": 0,
            "unexpected_author": 0,
            "permission_denied": 0,
            "empty_detail": 0,
            "business_rejected": 0,
            "auth_failed": 0,
            "detail_unavailable": 0,
            "repost_context_count": 0,
        }
        funnel_candidate = {
            "self_skipped": 0,
            "already_commented": 0,
            "source_unavailable": 0,
            "blocked_unresolved_comment": 0,
            "blocked_unresolved_generation": 0,
            "duplicate_same_version": 0,
            "same_cycle_post_attempted": 0,
            "version_updated": 0,
            "selected_for_decision": 0,
        }
        funnel_decision = {
            "invoked": 0,
            "transmitted": 0,
            "unknown_transmission": 0,
            "pre_submit_source_changed": 0,
            "entered_llm_generate": 0,
            "adapter_guard_passed": 0,
            "entered_adapter": 0,
            "transport_attempted": 0,
            "response_received": 0,
            "valid_result": 0,
            "decision_adopted": 0,
            "reused_receipt": 0,
            "provider_attempts": 0,
            "skipped": 0,
            "commented": 0,
            "route_unavailable": 0,
            "provider_changed": 0,
            "generation_failed": 0,
            "generation_unknown": 0,
        }
        cycle_corr = secrets.token_hex(6)
        decision_unique_candidates: set[tuple[str, str, str, str]] = set()
        scope_str = None
        account_key = ""
        domain_key = ""
        try:
            scope_str = self.service.sources._scope(event)
            if scope_str:
                account_key = self._account_key(scope_str)
        except (ValueError, TypeError, AttributeError):
            account_key = ""
        try:
            companion_domain = getattr(getattr(self.context, "companion", None), "domain", None)
            if callable(companion_domain):
                domain_key = str(companion_domain(event) or "")
        except (ValueError, TypeError, AttributeError):
            domain_key = ""
        owner_status, owner_id = _resolve_trusted_owner_id(
            getattr(self.context, "companion_configuration", None),
            bot_id=str(event.get_self_id()),
            platform=str(event.get_platform_name())
            if callable(getattr(event, "get_platform_name", None))
            else "aiocqhttp",
        )
        # Per-post cycle-local records prevent permutation-dependent collapse (F2).
        # Destroyed when _cycle returns; only sanitized counts leave this function.
        owner_post_records: dict[str, dict] = {}
        last_remaining_owner_count = 0
        feeds_list_fn = self.service.feeds.list
        try:
            _feeds_sig = inspect.signature(feeds_list_fn)
            _feeds_supports_owner_ctx = "_owner_context" in _feeds_sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in _feeds_sig.parameters.values()
            )
        except (TypeError, ValueError):
            _feeds_supports_owner_ctx = False

        summary = PatrolSummary(self.service, event)
        await self._reconcile_retained_comments(event)
        while commented < target and scanned < window and page_steps < max_page_steps:
            if not await self.authorize(event):
                summary.record({"state": "permission_denied"})
                stop_reason = "auth_changed"
                break
            page_steps += 1
            owner_ctx: dict | None = (
                {"owner_status": owner_status, "owner_id": owner_id}
                if _feeds_supports_owner_ctx and not event.get_group_id()
                else None
            )
            feed_kwargs = {
                "scope": "active",
                "limit": min(target - commented, window - scanned),
                "cursor": cursor,
                "prepare_media": False,
            }
            if owner_ctx is not None:
                feed_kwargs["_owner_context"] = owner_ctx
            result = await feeds_list_fn(event, **feed_kwargs)
            body = json.loads(result.content[0].text)
            if body.get("state") not in {"available", "partial", "empty"}:
                feed_reason = body.get("reason")
                if not isinstance(feed_reason, str) or not feed_reason.strip():
                    feed_reason = "feed_unavailable"
                summary.record({"state": "failed", "reason": feed_reason})
                feed_failed = True
                stop_reason = "feed_unavailable"
                break
            if isinstance(owner_ctx, dict) and owner_ctx.get("attribution_available"):
                last_remaining_owner_count = int(
                    owner_ctx.get("remaining_owner_count") or 0
                )
                for rec in owner_ctx.get("selected_owner_positions") or ():
                    if not isinstance(rec, dict):
                        continue
                    dstate = rec.get("detail_state")
                    rec_sid = rec.get("source_id")
                    rec_key = (
                        rec_sid
                        if isinstance(rec_sid, str) and rec_sid
                        else f"unreadable:p{page_steps}:pos{rec.get('position')}"
                    )
                    if dstate in {"detail_unavailable", "permission_denied"}:
                        owner_post_records.setdefault(
                            rec_key,
                            {
                                "stage": "detail_unreadable",
                                "reason": _sanitize_reason_code(
                                    rec.get("reason"), str(dstate)
                                ),
                                "provider_received": False,
                                "transmitted": False,
                                "comment_state": None,
                                "like_state": None,
                                "model_skipped": False,
                            },
                        )
                    elif dstate == "unexpected_author":
                        owner_post_records.setdefault(
                            rec_key,
                            {
                                "stage": "blocked",
                                "reason": "unexpected_author",
                                "provider_received": False,
                                "transmitted": False,
                                "comment_state": None,
                                "like_state": None,
                                "model_skipped": False,
                            },
                        )
                    elif dstate == "available":
                        # If an earlier unreadable attempt shares the exact post key,
                        # allow the live readable processing step to replace it.
                        existing = owner_post_records.get(rec_key)
                        if (
                            existing is not None
                            and existing.get("stage") == "detail_unreadable"
                        ):
                            owner_post_records.pop(rec_key, None)
            else:
                last_remaining_owner_count = 0
            trace = body.get("trace")
            if isinstance(trace, dict):
                up = trace.get("upstream")
                if isinstance(up, dict):
                    funnel_upstream["pages"] += 1
                    funnel_upstream["raw_count"] += int(up.get("raw_count", 0) or 0)
                    funnel_upstream["available_count"] += int(
                        up.get("available_count", 0) or 0
                    )
                    funnel_upstream["unique_authors_page_sum"] += int(
                        up.get("unique_author_count", 0) or 0
                    )
                    funnel_upstream["unknown_author_count"] += int(
                        up.get("unknown_author_count", 0) or 0
                    )
                    funnel_upstream["invalid_identity_count"] += int(
                        up.get("invalid_identity_count", 0) or 0
                    )
                    funnel_upstream["unsupported_application_count"] += int(
                        up.get("unsupported_application_count", 0) or 0
                    )
                    unknown_author_items += int(up.get("unknown_author_count", 0) or 0)
                dt = trace.get("detail")
                if isinstance(dt, dict):
                    for key in funnel_detail:
                        funnel_detail[key] += int(dt.get(key, 0) or 0)
            primary = body.get("primary_source_ids", [])
            unavailable = body.get("unavailable_items", [])
            pagination = body.get("pagination", {}) if isinstance(body.get("pagination"), dict) else {}
            last_has_more = pagination.get("has_more")
            last_pagination_state = str(pagination.get("state") or "")
            available_posts_seen += len(primary)
            consumed_count = pagination.get("consumed_count")
            if type(consumed_count) is int and consumed_count >= 0:
                scanned += consumed_count
            else:
                scanned += len(primary) + len(unavailable)
            for item in unavailable:
                if item.get("state") == "detail_unavailable":
                    if item.get("reason") == "qzone_empty_detail":
                        summary.record(
                            {"state": "skipped", "reason": "qzone_empty_detail"}
                        )
                    else:
                        detail_unavailable_count += 1
                        logger.warning(
                            "Qzone comment patrol skipped unreadable post detail (reason=%s)",
                            _sanitize_reason_code(
                                item.get("reason"), "detail_unavailable"
                            ),
                        )
                        summary.record(
                            {"state": "skipped", "reason": "detail_unavailable"}
                        )
            for idx, identity in enumerate(primary):
                is_owner_id = (
                    owner_status == "resolved"
                    and owner_id is not None
                    and isinstance(identity, str)
                    and identity.startswith(owner_id + "/")
                )
                if commented >= target:
                    tail_unprocessed += len(primary) - idx
                    stop_reason = "target_reached"
                    for tail_id in primary[idx:]:
                        if (
                            owner_status == "resolved"
                            and owner_id is not None
                            and isinstance(tail_id, str)
                            and tail_id.startswith(owner_id + "/")
                        ):
                            owner_post_records.setdefault(
                                tail_id,
                                {
                                    "stage": "returned_unread_tail",
                                    "reason": "target_reached",
                                    "provider_received": False,
                                    "transmitted": False,
                                    "comment_state": None,
                                    "like_state": None,
                                    "model_skipped": False,
                                },
                            )
                    break
                if not await self.authorize(event):
                    summary.record({"state": "permission_denied"})
                    stop_reason = "auth_changed"
                    return await summary.finish(event, "comment")
                source = await self.service.sources.read_external_source(
                    event, "qzone", identity
                )
                if source.get("state") != "available":
                    funnel_candidate["source_unavailable"] += 1
                    if is_owner_id:
                        owner_post_records[identity] = {
                            "stage": "blocked",
                            "reason": "source_unavailable",
                            "provider_received": False,
                            "transmitted": False,
                            "comment_state": None,
                            "like_state": None,
                            "model_skipped": False,
                        }
                    summary.record({"state": "failed", "reason": "source_unavailable"})
                    continue
                post = source["payload"]
                author_val = post.get("sender_id")
                if isinstance(author_val, str) and author_val:
                    unique_authors.add(author_val)
                else:
                    unknown_author_items += 1
                is_owner_post = (
                    owner_status == "resolved"
                    and owner_id is not None
                    and author_val == owner_id
                )
                if author_val == event.get_self_id():
                    funnel_candidate["self_skipped"] += 1
                    continue
                origin_post_id = (
                    post.get("origin", {}).get("post_id")
                    if isinstance(post.get("origin"), dict)
                    else None
                )
                dedup_key = (
                    account_key,
                    domain_key,
                    str(author_val or ""),
                    str(origin_post_id or identity),
                )
                owner_rec_key = (
                    f"{author_val}/{origin_post_id}"
                    if isinstance(author_val, str) and isinstance(origin_post_id, str)
                    else identity
                )
                revision = str(source.get("revision") or "")
                prev_rev = seen_versions.get(dedup_key)
                if prev_rev is not None:
                    if prev_rev == revision:
                        funnel_candidate["duplicate_same_version"] += 1
                        continue
                    if dedup_key in attempted_posts:
                        funnel_candidate["same_cycle_post_attempted"] += 1
                        if is_owner_post:
                            owner_post_records.setdefault(
                                owner_rec_key,
                                {
                                    "stage": "blocked",
                                    "reason": "same_cycle_post_attempted",
                                    "provider_received": False,
                                    "transmitted": False,
                                    "comment_state": None,
                                    "like_state": None,
                                    "model_skipped": False,
                                },
                            )
                        continue
                    funnel_candidate["version_updated"] += 1
                seen_versions[dedup_key] = revision
                if any(
                    comment.get("author_id") == event.get_self_id()
                    for comment in post["origin"].get("comments", [])
                ):
                    funnel_candidate["already_commented"] += 1
                    if is_owner_post:
                        owner_post_records[owner_rec_key] = {
                            "stage": "blocked",
                            "reason": "already_commented",
                            "provider_received": False,
                            "transmitted": False,
                            "comment_state": None,
                            "like_state": None,
                            "model_skipped": False,
                        }
                    await self._reconcile_visible_comment(event, source)
                    continue
                blocked_reason = await self._precheck_comment_block(event, post)
                if blocked_reason is not None:
                    if blocked_reason == "unresolved_comment":
                        funnel_candidate["blocked_unresolved_comment"] += 1
                    elif blocked_reason == "unresolved_comment_generation":
                        funnel_candidate["blocked_unresolved_generation"] += 1
                    elif blocked_reason == "already_commented":
                        funnel_candidate["already_commented"] += 1
                    if is_owner_post:
                        owner_post_records[owner_rec_key] = {
                            "stage": "blocked",
                            "reason": _sanitize_reason_code(
                                blocked_reason, "blocked"
                            ),
                            "provider_received": False,
                            "transmitted": False,
                            "comment_state": None,
                            "like_state": None,
                            "model_skipped": False,
                        }
                    summary.record(
                        {
                            "state": "not_submitted",
                            "reason": blocked_reason,
                            "retry_allowed": False,
                        }
                    )
                    continue
                funnel_candidate["selected_for_decision"] += 1
                funnel_decision["invoked"] += 1
                decision_unique_candidates.add(dedup_key)
                cand_seq = len(decision_unique_candidates)
                decision_trace: dict = {
                    "correlation_id": f"{cycle_corr}:c{cand_seq}"
                }
                if isinstance(self.actions.participation, HostQzoneParticipation):
                    outcome = await self.actions.participation.run(
                        event,
                        event.get_extra("_companion_prepared"),
                        source_id=identity,
                        expected_revision=source["revision"],
                        like_after_comment=trigger.get("like_when_comment", False),
                        trace=decision_trace,
                    )
                else:
                    outcome = await self.actions.participation.run(
                        event,
                        event.get_extra("_companion_prepared"),
                        source_id=identity,
                        expected_revision=source["revision"],
                        like_after_comment=trigger.get("like_when_comment", False),
                    )
                has_tx = "transmitted_to_provider" in decision_trace
                tx = decision_trace.get("transmitted_to_provider") if has_tx else None
                if has_tx and tx is True:
                    funnel_decision["transmitted"] += 1
                elif has_tx and tx is None:
                    funnel_decision["unknown_transmission"] += 1
                if decision_trace.get("entered_llm_generate") is True:
                    funnel_decision["entered_llm_generate"] += 1
                if decision_trace.get("adapter_guard_passed") is True:
                    funnel_decision["adapter_guard_passed"] += 1
                if decision_trace.get("entered_adapter") is True:
                    funnel_decision["entered_adapter"] += 1
                if decision_trace.get("transport_attempted") is True:
                    funnel_decision["transport_attempted"] += 1
                if decision_trace.get("response_received") is True:
                    funnel_decision["response_received"] += 1
                if decision_trace.get("valid_result") is True:
                    funnel_decision["valid_result"] += 1
                if decision_trace.get("decision_adopted") is True:
                    funnel_decision["decision_adopted"] += 1
                funnel_decision["reused_receipt"] += int(
                    decision_trace.get("reused_receipt_count") or 0
                )
                funnel_decision["provider_attempts"] += int(
                    decision_trace.get("provider_attempts") or 0
                )
                okind = decision_trace.get("outcome_kind")
                if okind == "skip":
                    funnel_decision["skipped"] += 1
                elif okind == "comment":
                    funnel_decision["commented"] += 1
                elif okind == "pre_submit_source_changed":
                    funnel_decision["pre_submit_source_changed"] += 1
                elif okind in {
                    "route_unavailable",
                    "provider_changed",
                    "generation_failed",
                    "generation_unknown",
                }:
                    funnel_decision[okind] += 1
                comment = outcome.get("comment", outcome)
                summary.record(comment)
                summary.record_effect("comment", comment, post_key=dedup_key)
                if "like" in outcome:
                    summary.record(outcome["like"])
                    summary.record_effect("like", outcome["like"], post_key=dedup_key)
                if comment.get("state") in {"acknowledged", "unknown", "requested"}:
                    attempted_posts.add(dedup_key)
                if is_owner_post:
                    c_state = comment.get("state")
                    c_reason = comment.get("reason")
                    l_state = (
                        outcome["like"].get("state")
                        if "like" in outcome and isinstance(outcome["like"], dict)
                        else None
                    )
                    if c_state == "skipped":
                        owner_post_records[owner_rec_key] = {
                            "stage": "model_skipped",
                            "reason": "model_skipped",
                            "provider_received": tx,
                            "transmitted": tx,
                            "comment_state": "skipped",
                            "like_state": None,
                            "model_skipped": True,
                        }
                    elif okind == "pre_submit_source_changed" or (
                        c_reason == "comment_evidence_changed" and tx is False
                    ):
                        owner_post_records[owner_rec_key] = {
                            "stage": "pre_submit_source_changed",
                            "reason": "comment_evidence_changed",
                            "provider_received": False,
                            "transmitted": False,
                            "comment_state": "not_submitted",
                            "like_state": None,
                            "model_skipped": False,
                        }
                    elif tx is False and c_state in {
                        "not_submitted",
                        "permission_denied",
                    }:
                        owner_post_records[owner_rec_key] = {
                            "stage": "pre_submit_failed",
                            "reason": _sanitize_reason_code(
                                c_reason or okind, "not_submitted"
                            ),
                            "provider_received": False,
                            "transmitted": False,
                            "comment_state": c_state,
                            "like_state": None,
                            "model_skipped": False,
                        }
                    elif c_state == "acknowledged" or l_state is not None:
                        owner_post_records[owner_rec_key] = {
                            "stage": "action_outcome",
                            "reason": _sanitize_reason_code(c_reason, "")
                            if c_state != "acknowledged" and c_reason
                            else None,
                            "provider_received": tx,
                            "transmitted": tx,
                            "comment_state": c_state,
                            "like_state": l_state,
                            "model_skipped": False,
                        }
                    elif okind == "generation_unknown" or (
                        has_tx and tx is None
                    ):
                        owner_post_records[owner_rec_key] = {
                            "stage": "provider_unknown",
                            "reason": _sanitize_reason_code(
                                c_reason, "comment_model_response_unknown"
                            ),
                            "provider_received": None,
                            "transmitted": None,
                            "comment_state": c_state,
                            "like_state": None,
                            "model_skipped": False,
                        }
                    else:
                        owner_post_records[owner_rec_key] = {
                            "stage": "action_outcome",
                            "reason": _sanitize_reason_code(c_reason, "")
                            if c_state != "acknowledged" and c_reason
                            else None,
                            "provider_received": tx,
                            "transmitted": tx,
                            "comment_state": c_state,
                            "like_state": l_state,
                            "model_skipped": False,
                        }
                if comment.get("state") == "acknowledged":
                    commented += 1
                elif comment.get("state") == "permission_denied":
                    stop_reason = "auth_changed"
                    return await summary.finish(event, "comment")
            if commented >= target:
                stop_reason = stop_reason or "target_reached"
                break
            if scanned >= window:
                stop_reason = stop_reason or "window_exhausted"
                break
            following = pagination.get("cursor")
            if not following:
                stop_reason = last_pagination_state or "no_cursor"
                break
            if following in seen_cursors:
                stop_reason = "cyclic_cursor"
                break
            if not primary and not unavailable:
                empty_pages += 1
                if empty_pages > _MAX_CONSECUTIVE_EMPTY_PAGES:
                    stop_reason = "empty_page_limit"
                    break
            else:
                empty_pages = 0
            seen_cursors.add(following)
            cursor = following
        if not stop_reason:
            if page_steps >= max_page_steps:
                stop_reason = "page_step_limit"
            elif commented >= target:
                stop_reason = "target_reached"
            elif scanned >= window:
                stop_reason = "window_exhausted"
        if detail_unavailable_count > 0 and available_posts_seen == 0:
            summary.record({"state": "failed", "reason": "detail_unavailable"})
        if owner_status == "resolved" and last_remaining_owner_count > 0:
            for rem_idx in range(last_remaining_owner_count):
                owner_post_records.setdefault(
                    f"remaining:{rem_idx}",
                    {
                        "stage": "returned_unread_tail",
                        "reason": _sanitize_reason_code(
                            stop_reason, "remaining_slice"
                        ),
                        "provider_received": False,
                        "transmitted": False,
                        "comment_state": None,
                        "like_state": None,
                        "model_skipped": False,
                    },
                )
        owner_post_counts: dict | None = None
        owner_post_outcomes: list[dict] | None = None
        if owner_status == "resolved" and owner_post_records:
            recs = list(owner_post_records.values())
            owner_post_counts = {
                "total_seen": len(recs),
                "commented": sum(1 for r in recs if r["comment_state"] == "acknowledged"),
                "liked": sum(1 for r in recs if r["like_state"] == "acknowledged"),
                "like_failed": sum(
                    1
                    for r in recs
                    if r["like_state"] in {"failed", "rejected", "not_submitted"}
                ),
                "like_unknown": sum(
                    1 for r in recs if r["like_state"] in {"unknown", "requested"}
                ),
                "comment_unknown": sum(
                    1
                    for r in recs
                    if r["stage"] == "action_outcome"
                    and r["comment_state"] in {"unknown", "requested"}
                ),
                "comment_failed": sum(
                    1
                    for r in recs
                    if r["stage"] == "action_outcome"
                    and r["comment_state"] in {"failed", "rejected"}
                ),
                "comment_not_submitted": sum(
                    1
                    for r in recs
                    if r["stage"] == "action_outcome"
                    and r["comment_state"] == "not_submitted"
                ),
                "model_skipped": sum(1 for r in recs if r["model_skipped"]),
                "detail_unreadable": sum(
                    1 for r in recs if r["stage"] == "detail_unreadable"
                ),
                "blocked": sum(1 for r in recs if r["stage"] == "blocked"),
                "pre_submit_failed": sum(
                    1 for r in recs if r["stage"] == "pre_submit_failed"
                ),
                "pre_submit_source_changed": sum(
                    1 for r in recs if r["stage"] == "pre_submit_source_changed"
                ),
                "provider_unknown": sum(
                    1 for r in recs if r["stage"] == "provider_unknown"
                ),
                "returned_unread_tail": sum(
                    1 for r in recs if r["stage"] == "returned_unread_tail"
                ),
            }
            owner_post_outcomes = sorted(
                (
                    {
                        "stage": r["stage"],
                        **({"reason": r["reason"]} if r.get("reason") else {}),
                        **(
                            {"comment_state": r["comment_state"]}
                            if r.get("comment_state")
                            else {}
                        ),
                        **(
                            {"like_state": r["like_state"]}
                            if r.get("like_state")
                            else {}
                        ),
                    }
                    for r in recs
                ),
                key=lambda item: (
                    item.get("stage", ""),
                    item.get("reason", ""),
                    item.get("comment_state", ""),
                    item.get("like_state", ""),
                ),
            )
        funnel_candidate["unique_authors_seen"] = len(unique_authors)
        funnel_candidate["unknown_author_items"] = unknown_author_items
        funnel_candidate["tail_unprocessed"] = tail_unprocessed
        summary.stop_reason = stop_reason
        summary.funnel = {
            "upstream": funnel_upstream,
            "detail": funnel_detail,
            "candidate": funnel_candidate,
            "decision": funnel_decision,
            "outbound": {k: dict(v) for k, v in summary.outbound.items() if v},
        }
        summary.owner_visibility = classify_owner_visibility(
            run_executed=True,
            feed_failed=feed_failed,
            owner_identity_status=owner_status,
            seen_in_raw=bool(owner_post_records),
            reached=any(
                r["stage"] != "returned_unread_tail"
                for r in owner_post_records.values()
            ),
            has_more=last_has_more,
            tail_unprocessed=tail_unprocessed,
            pagination_state=last_pagination_state,
            post_counts=owner_post_counts,
            post_outcomes=owner_post_outcomes,
        )
        return await summary.finish(event, "comment")

    @staticmethod
    def _account_key(scope):
        return json.dumps(
            json.loads(scope)[:3], ensure_ascii=False, separators=(",", ":")
        )

    @staticmethod
    def _unknown_public_comments(account, domain=None):
        request = ExternalActionJob.request
        return select(ExternalActionJob).where(
            ExternalActionJob.account == account,
            ExternalActionJob.namespace == "qzone",
            ExternalActionJob.state == "unknown",
            func.json_extract(request, "$.operation") == "comment",
            func.coalesce(func.json_extract(request, "$.private"), 0) == 0,
        )

    async def _reconcile_retained_comments(self, event):
        """Check local newer details even after their posts leave the active feed."""
        scope = self.service.sources._scope(event)
        if scope is None or not await self.authorize(event):
            return
        prepared = event.get_extra("_companion_prepared")
        request = ExternalActionJob.request
        head = ExternalSourceHead
        candidates = (
            self._unknown_public_comments(self._account_key(scope), prepared.domain)
            .join(head, head.source_id == func.json_extract(request, "$.source_id"))
            .where(
                head.scope == scope,
                head.namespace == "qzone",
                head.allowed.is_(True),
                head.revision != func.json_extract(request, "$.source_revision"),
            )
            .with_only_columns(
                head.source_id, head.revision, maintain_column_froms=True
            )
            .distinct()
        )
        async with self.context.companion.database.get_db() as session:
            retained = (await session.execute(candidates)).all()
        for source_id, revision in retained:
            await self._reconcile_visible_comment(
                event, {"source_id": source_id, "revision": revision}
            )

    async def _reconcile_visible_comment(self, event, observed):
        """Settle a missing-ID patrol receipt from the exact later post read."""
        sources = self.service.sources
        authority = self.context.companion
        scope = sources._scope(event)
        actor = event.get_self_id()
        prepared = event.get_extra("_companion_prepared")
        if scope is None or not await self.authorize(event):
            return
        account = self._account_key(scope)
        source_id, revision = observed["source_id"], observed["revision"]
        request_field = ExternalActionJob.request
        receipt_field = ExternalActionJob.receipt
        pending = (
            self._unknown_public_comments(account, prepared.domain)
            .where(func.json_extract(request_field, "$.source_id") == source_id)
            .limit(2)
        )
        async with authority.database.get_db() as session:
            matching = (
                await session.scalars(
                    pending.with_only_columns(ExternalActionJob.job_id)
                )
            ).all()
        if len(matching) != 1:
            return
        try:
            async with authority._feedback_transaction(event, prepared, []) as (
                session,
                _,
            ):
                jobs = (await session.scalars(pending)).all()
                if len(jobs) != 1 or jobs[0].job_id != matching[0]:
                    return
                job = jobs[0]
                request = json.loads(job.request)
                original_revision = request.get("source_revision")
                if not original_revision or original_revision == revision:
                    return
                baseline = await session.get(
                    ExternalSourceRevision,
                    (scope, "qzone", source_id, original_revision),
                )
                if (
                    baseline is None
                    or hashlib.sha256(baseline.payload.encode()).hexdigest()
                    != original_revision
                ):
                    return
                before = json.loads(baseline.payload)["origin"]
                checks = []
                current = await sources._read_external_in_session(
                    session, event, "qzone", source_id, checks=checks
                )
                if current.get("revision") != revision:
                    return
                after = current["payload"]["origin"]
                if (after["author_id"], after["post_id"]) != (
                    request["target_author_id"],
                    request["target_post_id"],
                ):
                    return
                comment_id = self.actions._new_public_comment_id(
                    before, after, actor, request["text"]
                )
                if not comment_id:
                    return
                existing_id = await session.scalar(
                    select(ExternalActionJob.job_id)
                    .where(
                        ExternalActionJob.account == account,
                        ExternalActionJob.namespace == "qzone",
                        ExternalActionJob.state == "acknowledged",
                        func.json_extract(request_field, "$.operation") == "comment",
                        func.json_extract(request_field, "$.source_id") == source_id,
                        func.json_extract(receipt_field, "$.comment_id") == comment_id,
                    )
                    .limit(1)
                )
                if (
                    existing_id is not None
                    or not self.is_current(event)
                    or not sources._authority_current(event, checks)
                ):
                    return
                job.state = "acknowledged"
                job.updated_at = datetime.now(UTC).timestamp()
                job.receipt = json.dumps(
                    {
                        "state": "acknowledged",
                        "operation": "comment",
                        "author_id": after["author_id"],
                        "post_id": after["post_id"],
                        "source_id": source_id,
                        "source_revision": original_revision,
                        "comment_id": comment_id,
                        "acknowledgement": "qzone_later_readback_confirmed",
                        "readback_source_revision": revision,
                    }
                )
        except (ValueError, KeyError, TypeError):
            return

    async def _precheck_comment_block(self, event, post) -> str | None:
        """Short read-only precheck reusing _classify_comment_block with WARN dedup."""
        context = getattr(self, "context", None)
        companion = getattr(context, "companion", None)
        database = getattr(companion, "database", None)
        sources = getattr(self.service, "sources", None)
        scope_fn = getattr(sources, "_scope", None)
        origin = post.get("origin") if isinstance(post, dict) else None
        target_author_id = post.get("sender_id") if isinstance(post, dict) else None
        target_post_id = origin.get("post_id") if isinstance(origin, dict) else None
        if (
            database is None
            or not callable(scope_fn)
            or not isinstance(target_author_id, str)
            or not target_author_id
            or not isinstance(target_post_id, str)
            or not target_post_id
        ):
            return None
        scope = scope_fn(event)
        if scope is None:
            return None
        account = self._account_key(scope)
        prepared = event.get_extra("_companion_prepared")
        async with database.get_db() as session:
            reason = await self._classify_comment_block(
                session,
                event,
                prepared,
                account=account,
                target_author_id=target_author_id,
                target_post_id=target_post_id,
            )
        warn_state = getattr(self, "_blocked_warn_state", None)
        if warn_state is None:
            warn_state = {}
            self._blocked_warn_state = warn_state
        key = (account, target_author_id, target_post_id)
        if reason is None:
            warn_state.pop(key, None)
            return None
        if warn_state.get(key) != reason:
            warn_state[key] = reason
            logger.warning(
                "Qzone comment patrol target blocked by existing record (reason=%s)",
                reason,
            )
        return reason

    async def _classify_comment_block(
        self,
        session,
        event,
        prepared,
        *,
        account: str,
        target_author_id: object,
        target_post_id: object,
        exclude_job_id: str | None = None,
        job_fingerprint: str | None = None,
    ) -> str | None:
        """Classify whether a comment attempt is blocked by durable prior records.

        Shared by ``_cycle`` read-only precheck and ``admit`` atomic transactions.
        Real outbound ``qzone`` requested/unknown records strictly take precedence
        over acknowledged ones. Every ``qzone_generation`` requested/unknown row
        for the target is inspected (no ``LIMIT 1``); any row failing any of the
        six recovery requirements fails closed as ``unresolved_comment_generation``.
        """
        if (
            not isinstance(target_author_id, str)
            or not target_author_id
            or not isinstance(target_post_id, str)
            or not target_post_id
        ):
            return "unresolved_comment_generation"
        target = [
            ExternalActionJob.account == account,
            func.json_extract(ExternalActionJob.request, "$.target_author_id")
            == target_author_id,
            func.json_extract(ExternalActionJob.request, "$.target_post_id")
            == target_post_id,
        ]
        if exclude_job_id is not None:
            target.append(ExternalActionJob.job_id != exclude_job_id)
        earlier_states = set(
            (
                await session.scalars(
                    select(ExternalActionJob.state)
                    .where(
                        *target,
                        ExternalActionJob.namespace == "qzone",
                        func.json_extract(ExternalActionJob.request, "$.operation")
                        == "comment",
                        ExternalActionJob.state.in_(
                            ["acknowledged", "requested", "unknown"]
                        ),
                    )
                    .distinct()
                )
            ).all()
        )
        if earlier_states & {"requested", "unknown"}:
            return "unresolved_comment"
        if "acknowledged" in earlier_states:
            return "already_commented"
        uncertain_rows = (
            await session.scalars(
                select(ExternalActionJob).where(
                    *target,
                    ExternalActionJob.namespace == "qzone_generation",
                    ExternalActionJob.state.in_(["requested", "unknown"]),
                )
            )
        ).all()
        if not uncertain_rows:
            return None
        account_parts = _account_prefix(account)
        if account_parts is None:
            return "unresolved_comment_generation"
        # Check conditions 1, 2, 3 (and fingerprint independence) on EVERY row.
        for row in uncertain_rows:
            # 1. Exact namespace and unknown state (never requested).
            if row.namespace != "qzone_generation" or row.state != "unknown":
                return "unresolved_comment_generation"
            # 2. Valid request JSON: comment + judgment + exact target match.
            if not isinstance(row.request, str) or not row.request:
                return "unresolved_comment_generation"
            try:
                old_request = json.loads(row.request)
            except (ValueError, TypeError):
                return "unresolved_comment_generation"
            if (
                not isinstance(old_request, dict)
                or old_request.get("operation") != "comment"
                or old_request.get("stage") != "judgment"
                or old_request.get("target_author_id") != target_author_id
                or old_request.get("target_post_id") != target_post_id
            ):
                return "unresolved_comment_generation"
            # 3. Valid non-empty receipt JSON matching exact unretried judgment unknown.
            if not isinstance(row.receipt, str) or not row.receipt:
                return "unresolved_comment_generation"
            try:
                old_receipt = json.loads(row.receipt)
            except (ValueError, TypeError):
                return "unresolved_comment_generation"
            if (
                not isinstance(old_receipt, dict)
                or old_receipt.get("state") != "unknown"
                or old_receipt.get("reason") != "comment_model_response_unknown"
                or old_receipt.get("retry_allowed") is not False
            ):
                return "unresolved_comment_generation"
            # 6 (fingerprint part). Reject identical request fingerprint.
            if job_fingerprint is not None and job_fingerprint == row.fingerprint:
                return "unresolved_comment_generation"
        # 4. None of the rows may have any child jobs.
        child_id = await session.scalar(
            select(ExternalActionJob.job_id)
            .where(
                ExternalActionJob.parent_job_id.in_(
                    [row.job_id for row in uncertain_rows]
                )
            )
            .limit(1)
        )
        if child_id is not None:
            return "unresolved_comment_generation"
        # 6. Current opportunity must be active, comment kind, and verifiable in SourceRevision.
        if not self.is_current(event):
            return "unresolved_comment_generation"
        run = self._events.get(event)
        if not isinstance(run, _Run) or run.kind != "comment":
            return "unresolved_comment_generation"
        grant = event.get_extra("_companion_configured_action")
        if (
            not isinstance(grant, ConfiguredActionInput)
            or not isinstance(grant.occurrence_id, str)
            or not grant.occurrence_id.strip()
            or not isinstance(grant.source_id, str)
            or not grant.source_id.startswith("configured:")
            or prepared is None
        ):
            return "unresolved_comment_generation"
        grant_scope = grant.scope
        if (
            _account_prefix(grant_scope) != account_parts
            or _scope_from_domain(getattr(prepared, "domain", None)) != grant_scope
        ):
            return "unresolved_comment_generation"
        matching_sources = [
            src
            for src in getattr(prepared, "sources", ())
            if getattr(src, "message_id", None) == grant.source_id
        ]
        if len(matching_sources) != 1:
            return "unresolved_comment_generation"
        current_doc = await _verify_configured_source(
            session,
            grant_scope,
            grant.source_id,
            getattr(matching_sources[0], "revision", ""),
            expected_namespace="qzone.comment",
        )
        if (
            current_doc is None
            or current_doc["configuration"]["occurrence_id"] != grant.occurrence_id
            or current_doc["configuration"].get("revision") != grant.configuration_hash
        ):
            return "unresolved_comment_generation"
        # 5 & 6. Every old row's configured source must be verifiable and distinct.
        for row in uncertain_rows:
            old_ref = _unique_configured_ref(row.source_refs)
            old_scope = _scope_from_domain(row.domain)
            if (
                old_ref is None
                or old_scope is None
                or _account_prefix(old_scope) != account_parts
            ):
                return "unresolved_comment_generation"
            old_source_id, old_source_revision = old_ref
            old_doc = await _verify_configured_source(
                session,
                old_scope,
                old_source_id,
                old_source_revision,
                expected_namespace="qzone.comment",
            )
            if old_doc is None:
                return "unresolved_comment_generation"
            old_occurrence_id = old_doc["configuration"]["occurrence_id"]
            if (
                grant.occurrence_id == old_occurrence_id
                or grant.source_id == old_source_id
            ):
                return "unresolved_comment_generation"
        return None

    async def admit(self, session, event, _prepared, job):
        """Atomically prevent automatic repetition of actual known/unknown work.

        Args:
            session: Original HostActions admission transaction.
            event: Exact active service event.
            _prepared: Already checked original immutable evidence.
            job: Unsubmitted actual paid/effect intent.

        Returns:
            A no-submission receipt, or None when no earlier action blocks it.
        """
        if not self.is_current(event):
            return {"state": "not_submitted", "reason": "automation_changed"}
        request = json.loads(job.request)
        operation = request.get("operation")
        run = self._events[event]
        if operation == "publish" and run.kind == "life":
            previous = await session.scalar(
                life_qzone_publication_claims(
                    run.occurrence_id, account=job.account, exclude=job.job_id
                )
            )
            if previous is not None:
                return life_qzone_publication_denial(previous)
        if operation == "publish" and run.kind == "publish":
            grant = event.get_extra("_companion_configured_action")
            if isinstance(grant, ConfiguredActionInput) and grant.source_id:
                references = func.json_each(ExternalActionJob.source_refs).table_valued(
                    "value"
                )
                existing_publish = await session.scalar(
                    select(ExternalActionJob.state)
                    .where(
                        ExternalActionJob.account == job.account,
                        ExternalActionJob.namespace == "qzone",
                        ExternalActionJob.job_id != job.job_id,
                        func.json_extract(ExternalActionJob.request, "$.operation")
                        == "publish",
                        ExternalActionJob.state.in_(
                            ["requested", "unknown", "acknowledged"]
                        ),
                        select(1)
                        .select_from(references)
                        .where(
                            func.json_extract(references.c.value, "$[0]")
                            == grant.source_id
                        )
                        .exists(),
                    )
                    .limit(1)
                )
                if existing_publish is not None:
                    return {
                        "state": "not_submitted",
                        "reason": "publication_already_claimed",
                        "retry_allowed": False,
                    }
        if operation != "comment":
            return None
        reason = await self._classify_comment_block(
            session,
            event,
            _prepared,
            account=job.account,
            target_author_id=request.get("target_author_id"),
            target_post_id=request.get("target_post_id"),
            exclude_job_id=job.job_id,
            job_fingerprint=job.fingerprint,
        )
        if reason is not None:
            return {
                "state": "not_submitted",
                "reason": reason,
                "retry_allowed": False,
            }
        target = [
            ExternalActionJob.account == job.account,
            func.json_extract(ExternalActionJob.request, "$.target_author_id")
            == request.get("target_author_id"),
            func.json_extract(ExternalActionJob.request, "$.target_post_id")
            == request.get("target_post_id"),
            ExternalActionJob.job_id != job.job_id,
        ]
        if job.namespace == "qzone_generation":
            grant = event.get_extra("_companion_configured_action")
            references = func.json_each(ExternalActionJob.source_refs).table_valued(
                "value"
            )
            # The original configured source binds account, scope, occurrence,
            # due time and policy, independently of persona or draft contents.
            # Exact unchanged requests already reuse their HostActions receipt.
            completed = (
                await session.execute(
                    select(ExternalActionJob.job_id)
                    .where(
                        *target,
                        ExternalActionJob.namespace == "qzone_generation",
                        ExternalActionJob.state.in_(["acknowledged", "rejected"]),
                        func.json_extract(ExternalActionJob.request, "$.stage")
                        == request.get("stage"),
                        select(1)
                        .select_from(references)
                        .where(
                            func.json_extract(references.c.value, "$[0]")
                            == grant.source_id
                        )
                        .exists(),
                    )
                    .limit(1)
                )
            ).first()
            if completed is not None:
                return {
                    "state": "not_submitted",
                    "reason": "completed_generation_intent_changed",
                    "retry_allowed": False,
                }
        return None

    async def settle(self, _session, _job, _receipt):
        """Keep actual results in the existing HostActions record only."""

    async def close(self):
        """Invalidate service grants, drain current executions and pause owned jobs."""
        if self._close_task is None:
            self._closed = True
            self._active = False
            policy = self.service.sources.external_source_policies.get("qzone_draft")
            if getattr(policy, "publication", None) is self.publication:
                policy.close()
            self.publication.drafts.close()
            for kind in (*self.parents, "life"):
                self.grants.unregister("qzone." + kind, self._policy)
            if self.service.sources.external_source_policies.get("qzone_life") is self:
                self.service.sources.external_source_policies.pop("qzone_life")
            self._close_task = asyncio.create_task(self._close())
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._close_task)
            raise

    async def _close(self):
        """Drain owned work and retain original unstarted/unknown job identity."""
        pending = {task for task in self._runs if not task.done()}
        try:
            try:
                for job in await self.cron.list_jobs():
                    handler = (job.payload or {}).get("_native_handler")
                    if (
                        job.job_id in self._jobs
                        and handler in self._handlers
                        and self.cron._native_handlers.get(handler)
                        is self._handlers[handler]
                    ):
                        # Cron owns the task before entry and after handler return.
                        pending.update(
                            task
                            for task in self.cron._running_tasks.get(job.job_id, ())
                            if not task.done()
                        )
            finally:
                for name, handler in self._handlers.items():
                    self.cron.unregister_native_handler(name, handler)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                self._events.clear()
            async with self._lock:
                for identity in tuple(self._jobs):
                    current = await self.cron.db.get_cron_job(identity)
                    handler = (
                        (current.payload or {}).get("_native_handler")
                        if current
                        else None
                    )
                    registered = self.cron._native_handlers.get(handler)
                    if (
                        handler not in self._handlers
                        or registered is not None
                        and registered is not self._handlers[handler]
                    ):
                        continue
                    if current.status == "running" or (
                        current.status == "unknown"
                        and (current.run_once or not current.enabled)
                    ):
                        if current.enabled or current.status == "running":
                            await self.cron.update_job(
                                identity, enabled=False, status="unknown"
                            )
                    elif current.enabled:
                        await self.cron.update_job(
                            identity, enabled=False, status="paused"
                        )
                    elif (
                        current.run_once
                        and not current.enabled
                        and current.status in {"failed", "cancelled"}
                    ):
                        stamp = _cron_timestamp(current)
                        if (
                            stamp is not None
                            and (datetime.now(UTC) - stamp).total_seconds()
                            >= _DUE_JOB_RETENTION_SECONDS
                        ):
                            await self.cron.delete_job(identity)
                            self._jobs.discard(identity)
        finally:
            try:
                await self.publication.notifications.close()
            finally:
                for owner in (self.actions, self.service):
                    if getattr(owner, "automation", None) is self:
                        owner.automation = None
