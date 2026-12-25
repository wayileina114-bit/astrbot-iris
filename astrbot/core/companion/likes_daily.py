"""Daily profile-like subscription schedules using original CronJobManager."""

import asyncio
import copy
import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from astrbot.core.cron.manager import BasicJobOutcome, native_execution

from .settings import capability_enabled


def _utc_aware(value: datetime) -> datetime:
    """Interpret naive persisted datetimes as UTC before local timezone conversion."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class HostLikesDaily:
    """Own native schedules only, without polling or another protocol client."""

    def __init__(self, context, likes):
        self.context = context
        self.likes = likes
        self.cron = context.cron_manager
        self.grants = context.companion_configured_actions
        tz_name = (
            context.get_config().get("timezone")
            if callable(getattr(context, "get_config", None))
            else None
        )
        self.timezone = ZoneInfo(tz_name) if tz_name else datetime.now().astimezone().tzinfo
        self._policy, self._handler = self._configuration, self.dispatch
        self._account_manager = None
        self._ready_handler = self._account_ready
        self._closed, self._close_task = False, None
        self._lock = asyncio.Lock()
        self._jobs = set()

    def _configuration(self):
        configuration = getattr(self.context, "companion_configuration", {})
        likes = configuration.get("likes") if isinstance(configuration, Mapping) else {}
        return {
            "enabled": not self._closed and capability_enabled(configuration, "likes"),
            "likes": copy.deepcopy(dict(likes)) if isinstance(likes, Mapping) else {},
        }

    async def initialize(self):
        """Register with original cron and reconcile retained subscriptions."""
        if self._closed:
            raise ValueError("Subscription-like owner is closed")
        self.grants.register("likes.daily", self._policy)
        self.cron.register_native_handler("likes.daily", self._handler)
        manager = getattr(self.context, "platform_manager", None)
        if callable(getattr(manager, "register_account_ready_handler", None)):
            self._account_manager = manager
            manager.register_account_ready_handler(self._ready_handler)
        await self.reconcile(recover=True)

    async def _account_ready(self, platform, account):
        if (
            not self._closed
            and self._account_manager is self.context.platform_manager
            and platform.meta().name == "aiocqhttp"
            and account in getattr(platform.bot, "_wsr_api_clients", {})
        ):
            await self.reconcile()

    async def reconcile(self, *, recover=False):
        """Reconcile recurring daily subscription jobs and optional today catch-up.

        Only initialization recovers an unfinished run from a previous owner.
        """
        async with self._lock:
            if self._closed:
                raise ValueError("Subscription-like owner is closed")
            existing = {
                job.job_id: job
                for job in await self.cron.db.list_cron_jobs()
                if (job.payload or {}).get("_native_handler") == "likes.daily"
            }
            if recover:
                for job_id, job in existing.items():
                    if job.status == "running":
                        await self.cron.update_job(
                            job_id, enabled=False, status="unknown"
                        )
            cfg = self._configuration()
            raw_targets = cfg["likes"].get("subscribed_users", [])
            if not isinstance(raw_targets, list):
                raise ValueError("Subscribed users list is invalid")
            targets = []
            for item in raw_targets:
                text = str(item).strip()
                if text.isascii() and text.isdigit() and int(text) > 0:
                    targets.append(text)
            desired = {}
            now = datetime.now(UTC)
            today = now.astimezone(self.timezone).date().isoformat()
            route_ready = self._account_manager is None or any(
                getattr(platform.bot, "_wsr_api_clients", {})
                or getattr(
                    getattr(getattr(platform.bot, "_api", None), "_http_api", None),
                    "_api_root",
                    None,
                )
                for platform in self._account_manager.platform_insts
                if platform.meta().name == "aiocqhttp"
            )
            if cfg["enabled"]:
                for target in sorted(set(targets)):
                    base_id = (
                        "like-daily:"
                        + hashlib.sha256(target.encode()).hexdigest()[:32]
                    )
                    desired[base_id] = target
                    self._jobs.add(base_id)
                    recurring = existing.get(base_id)
                    tz = getattr(self, "timezone", None) or datetime.now().astimezone().tzinfo
                    recurring_payload = dict(recurring.payload or {}) if recurring is not None else {}
                    preserved_date = recurring_payload.get("last_completed_date")
                    if recurring is None:
                        await self.cron.add_recurring_native_job(
                            job_id=base_id,
                            name="Subscribed profile likes",
                            handler_name="likes.daily",
                            cron_expression="0 0 * * *",
                            timezone=getattr(tz, "key", None),
                            payload={"target_id": target},
                        )
                    elif recurring.status != "unknown":
                        updated_payload = {
                            "target_id": target,
                            "_native_handler": "likes.daily",
                        }
                        if isinstance(preserved_date, str) and preserved_date:
                            updated_payload["last_completed_date"] = preserved_date
                        await self.cron.update_job(
                            base_id,
                            enabled=True,
                            status="scheduled",
                            timezone=getattr(tz, "key", None),
                            payload=updated_payload,
                        )
                    today_id = f"{base_id}:{today}"
                    recurring_succeeded_today = bool(
                        recurring is not None
                        and recurring.last_error is None
                        and (
                            (
                                recurring.last_run_at is not None
                                and _utc_aware(recurring.last_run_at).astimezone(tz).date().isoformat()
                                == today
                            )
                            or preserved_date == today
                        )
                    )
                    existing_today = existing.get(today_id)
                    if route_ready and not recurring_succeeded_today:
                        if existing_today is None:
                            await self.cron.add_native_job(
                                job_id=today_id,
                                name="Subscribed profile likes (today)",
                                handler_name="likes.daily",
                                run_at=now,
                                payload={"target_id": target},
                            )
                            self._jobs.add(today_id)
                        elif existing_today.status == "paused" and not existing_today.enabled:
                            await self.cron.update_job(
                                today_id,
                                enabled=True,
                                status="scheduled",
                                payload={
                                    "target_id": target,
                                    "_native_handler": "likes.daily",
                                },
                            )
                            self._jobs.add(today_id)
            for job_id, job in existing.items():
                parts = job_id.split(":")
                base_id = ":".join(parts[:2])
                stale_catchup = False
                if len(parts) == 3 and parts[2].count("-") == 2:
                    try:
                        stale_catchup = (
                            now.astimezone(self.timezone).date()
                            - datetime.strptime(parts[2], "%Y-%m-%d").date()
                        ).days > 2
                    except ValueError:
                        stale_catchup = False
                if (base_id not in desired or stale_catchup) and job.status != "unknown":
                    await self.cron.delete_job(job_id, cancel_running=False)

    async def dispatch(self, *, target_id):
        """Execute one scheduled daily like via HostLikes."""
        execution = native_execution.get()
        base_id = (
            "like-daily:" + hashlib.sha256(str(target_id).encode()).hexdigest()[:32]
        )
        if (
            self._closed
            or execution is None
            or not (
                execution.job_id == base_id
                or execution.job_id.startswith(f"{base_id}:")
            )
            or self.cron._native_handlers.get("likes.daily") is not self._handler
        ):
            return BasicJobOutcome("failed")
        cfg = self._configuration()
        if not cfg["enabled"] or str(target_id) not in {
            str(item).strip() for item in cfg["likes"].get("subscribed_users", [])
        }:
            return BasicJobOutcome("failed")
        try:
            platform, account = await self.grants.resolve_account()
            event = await self.grants.prepare(
                "likes.daily",
                occurrence_id=execution.occurrence_id,
                scheduled_for=execution.started_at,
                platform_id=platform.meta().id,
                bot_id=account,
                group_id="",
                target_id=str(target_id),
            )
        except ValueError:
            return BasicJobOutcome("failed")
        async def _record_catchup_completion() -> None:
            if execution.job_id == base_id:
                return
            db = getattr(self.cron, "db", None)
            get_job = getattr(db, "get_cron_job", None)
            update_job = getattr(self.cron, "update_job", None)
            if not callable(get_job) or not callable(update_job):
                return
            recurring = await get_job(base_id)
            if recurring is None:
                return
            tz = getattr(self, "timezone", None) or datetime.now().astimezone().tzinfo
            completed_date = _utc_aware(execution.started_at).astimezone(tz).date().isoformat()
            payload = {
                **(recurring.payload or {}),
                "target_id": str(target_id),
                "_native_handler": "likes.daily",
                "last_completed_date": completed_date,
            }
            await update_job(base_id, payload=payload, last_error=None)

        result = await self.likes.send(event, str(target_id))
        if result["state"] in {"acknowledged", "already_liked"}:
            await _record_catchup_completion()
            return BasicJobOutcome("completed")
        if result["state"] in {"unknown", "requested"} or any(
            operation.get("state") in {"unknown", "requested"}
            for operation in result.get("operations", [])
        ):
            return BasicJobOutcome("unknown")
        if any(
            operation.get("reason") == "profile_like_quota"
            for operation in result.get("operations", [])
        ):
            # A confirmed daily cap is a successful, exhausted run, not a
            # transport failure. Do not schedule the five failed catch-ups.
            event.set_extra("_host_likes_quota_exhausted", True)
            await _record_catchup_completion()
            return BasicJobOutcome("completed")
        return BasicJobOutcome("failed")

    async def close(self):
        """Pause schedules and unregister from platform and cron owners."""
        self._closed = True
        if self._account_manager is not None:
            self._account_manager.unregister_account_ready_handler(self._ready_handler)
            self._account_manager = None
        self.grants.unregister("likes.daily", self._policy)
        self.cron.unregister_native_handler("likes.daily", self._handler)
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(self._close_task)

    async def _close(self):
        async with self._lock:
            for job_id in list(self._jobs):
                current = await self.cron.db.get_cron_job(job_id)
                if current and current.enabled and current.status != "unknown":
                    await self.cron.update_job(job_id, enabled=False, status="paused")
