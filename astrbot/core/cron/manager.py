import asyncio
import inspect
import json
import re
import weakref
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from apscheduler.events import EVENT_JOB_MISSED, JobExecutionEvent
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from astrbot import logger
from astrbot.core.agent.runners.base import AgentState
from astrbot.core.agent.tool import ToolSet
from astrbot.core.config.agent_runner import resolve_context_compression_config
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.db import BaseDatabase
from astrbot.core.db.po import CronJob
from astrbot.core.log import log_context
from astrbot.core.platform.astr_message_event import event_context
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entites import ProviderRequest
from astrbot.core.utils.config_number import coerce_int_config
from astrbot.core.utils.history_saver import persist_agent_history
from astrbot.core.utils.trace import trace_execution

if TYPE_CHECKING:
    from astrbot.core.star.context import Context


_CRONTAB_WEEKDAY_NAMES = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_CRONTAB_WEEKDAY_PATTERN = re.compile(r"^(?:(\*)|(\d+)(?:-(\d+))?)(?:/(\d+))?$")


def _normalize_crontab_day_of_week(day_of_week: str) -> str:
    """Normalize standard crontab weekdays for APScheduler.

    APScheduler treats numeric weekdays as Monday=0, while standard crontab and
    AstrBot's WebUI use Sunday=0/7. Numeric weekday fields are expanded to
    weekday names so the scheduled day remains unambiguous.

    Args:
        day_of_week: The day-of-week field from a five-part crontab expression.

    Returns:
        A day-of-week field compatible with APScheduler.

    Raises:
        ValueError: If a numeric weekday value or step is outside the supported
            crontab range.
    """
    normalized_parts: list[str] = []
    for raw_part in day_of_week.split(","):
        part = raw_part.strip().lower()
        match = _CRONTAB_WEEKDAY_PATTERN.fullmatch(part)
        if not match:
            normalized_parts.append(part)
            continue

        wildcard, start_text, end_text, step_text = match.groups()
        step = int(step_text or "1")
        if step < 1:
            raise ValueError("day_of_week step must be greater than 0")

        if wildcard:
            if step == 1:
                normalized_parts.append("*")
                continue
            values = range(0, 7, step)
        else:
            start = int(start_text)
            end = int(end_text) if end_text is not None else None
            if start < 0 or start > 7 or (end is not None and (end < 0 or end > 7)):
                raise ValueError("day_of_week values must be between 0 and 7")
            if end is not None and start > end:
                raise ValueError("day_of_week range start must not exceed end")
            if end is None:
                end = 7 if step_text else start
            values = range(start, end + 1, step)

        weekdays: list[int] = []
        for value in values:
            weekday = 0 if value == 7 else value
            if weekday not in weekdays:
                weekdays.append(weekday)

        if len(weekdays) == 7:
            normalized_parts.append("*")
        else:
            normalized_parts.extend(_CRONTAB_WEEKDAY_NAMES[value] for value in weekdays)

    return ",".join(normalized_parts)


class CronJobSchedulingError(Exception):
    """Raised when a cron job fails to be scheduled."""

    pass


@dataclass(frozen=True)
class NativeExecution:
    """Actual original-scheduler execution, separate from a planned effect."""

    job_id: str
    occurrence_id: str
    started_at: datetime


native_execution: ContextVar[NativeExecution | None] = ContextVar(
    "astrbot_native_cron_execution", default=None
)


@dataclass(frozen=True)
class BasicJobOutcome:
    """A trusted native job result, distinct from arbitrary handler return data."""

    state: str
    retry_at: datetime | None = None
    error: str | None = None

    def __post_init__(self):
        if self.state not in {"completed", "blocked", "unknown", "failed"} or (
            self.retry_at is not None
            and (
                self.state != "blocked"
                or not isinstance(self.retry_at, datetime)
                or self.retry_at.tzinfo is None
                or self.retry_at.utcoffset() is None
            )
        ):
            raise ValueError("Invalid native basic job outcome")
        if self.error is not None and (
            self.state != "failed" or not isinstance(self.error, str) or not self.error
        ):
            raise ValueError("Only failed native jobs may include an error summary")


def parse_cron_session(value: str | MessageSession) -> MessageSession:
    try:
        session = (
            value
            if isinstance(value, MessageSession)
            else MessageSession.from_str(value)
        )
        if not session.platform_id.strip() or not session.session_id.strip():
            raise ValueError
    except (ValueError, AttributeError) as exc:
        raise ValueError("定时任务的会话须包含平台、消息类型和会话 ID") from exc
    return session


_MISFIRE_GRACE_SECONDS = 300


def _past_misfire_grace(run_at: datetime) -> bool:
    """Check the same lateness threshold as the scheduler executor."""
    return datetime.now(timezone.utc) - run_at > timedelta(
        seconds=_MISFIRE_GRACE_SECONDS
    )


def _missed_run_fields(run_at: datetime) -> dict[str, Any]:
    """Build the terminal fields for a one-shot that expired without dispatch."""
    return {
        "enabled": False,
        "status": "failed",
        "next_run_time": None,
        "last_error": (
            f"Scheduled window missed for {run_at.isoformat()} "
            f"({_MISFIRE_GRACE_SECONDS}s grace period). Job did not execute."
        ),
    }


class CronJobManager:
    """Central scheduler for BasicCronJob and ActiveAgentCronJob."""

    def __init__(self, db: BaseDatabase) -> None:
        self.db = db
        self.scheduler = AsyncIOScheduler()
        self.scheduler.add_listener(self._on_job_missed, EVENT_JOB_MISSED)
        self._missed_jobs: set[asyncio.Task] = set()
        self._bg_tasks: set[asyncio.Task] = set()
        self._basic_handlers: dict[str, Callable[..., Any]] = {}
        self._native_handlers: dict[str, Callable[..., Any]] = {}
        self._lock = asyncio.Lock()
        self._definition_locks = weakref.WeakValueDictionary()
        self._started = False
        self._shutting_down = False
        # The scheduler may start early via _schedule_job; track DB sync separately.
        self._db_synced = False
        self._running_tasks: dict[str, set[asyncio.Task]] = {}
        # Ref-counted deletion markers. A run must not register after deletion
        # has started, and nested/concurrent deletes must not clear the marker
        # before the last deletion finishes.
        self._deleting_jobs: dict[str, int] = {}

    async def start(self, ctx: "Context") -> None:
        self.ctx: Context = ctx  # star context
        async with self._lock:
            if self._db_synced:
                return
            self._shutting_down = False
            if not self._started:
                self.scheduler.start()
                self._started = True
            await self.sync_from_db()
            self._db_synced = True

    async def shutdown(self) -> None:
        async with self._lock:
            self._shutting_down = True
            if self._started:
                self.scheduler.shutdown(wait=False)
                await asyncio.sleep(0)
            self._started = False
            self._db_synced = False
            pending = {
                task
                for tasks in self._running_tasks.values()
                for task in tasks
                if task is not asyncio.current_task() and not task.done()
            }
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await asyncio.gather(*self._missed_jobs, return_exceptions=True)
            await asyncio.gather(*list(getattr(self, "_bg_tasks", ())), return_exceptions=True)

    async def sync_from_db(self) -> None:
        jobs = await self.db.list_cron_jobs()
        for job in jobs:
            native = (
                (job.payload or {}).get("_native_handler")
                if job.job_type == "basic"
                else None
            )
            if native is not None:
                if job.status == "running":
                    if not job.run_once:
                        await self.db.update_cron_job(job.job_id, status="unknown")
                    else:
                        await self.db.update_cron_job(
                            job.job_id, status="unknown", enabled=False, next_run_time=None
                        )
                        continue
                if job.status == "blocked" or (job.run_once and job.status == "unknown"):
                    continue
            if not job.enabled or not job.persistent:
                continue
            if job.run_once:
                try:
                    run_at = self._build_trigger(job).run_date
                except CronJobSchedulingError:
                    continue
                if _past_misfire_grace(run_at):
                    await self._record_missed_run_once(job.job_id, run_at)
                    continue
            if (
                job.job_type == "basic"
                and job.job_id not in self._basic_handlers
                and native not in self._native_handlers
            ):
                logger.warning(
                    "Skip scheduling basic cron job %s due to missing handler.",
                    job.job_id,
                )
                continue
            try:
                self._schedule_job(job)
            except CronJobSchedulingError:
                continue  # Error already logged in _schedule_job

    async def add_basic_job(
        self,
        *,
        name: str,
        cron_expression: str,
        handler: Callable[..., Any | Awaitable[Any]],
        description: str | None = None,
        timezone: str | None = None,
        payload: dict | None = None,
        enabled: bool = True,
        persistent: bool = False,
    ) -> CronJob:
        job = await self.db.create_cron_job(
            name=name,
            job_type="basic",
            cron_expression=cron_expression,
            timezone=timezone,
            payload=payload or {},
            description=description,
            enabled=enabled,
            persistent=persistent,
        )
        self._basic_handlers[job.job_id] = handler
        if enabled:
            self._schedule_job(job)
        return job

    def register_native_handler(self, name, handler):
        """Bind a persistent local job type to its current host service owner.

        Args:
            name: Stable native capability name, never a Python import path.
            handler: Current callable owned by an initialized host service/plugin.

        Raises:
            ValueError: Name or callable is invalid.
        """
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,95}", name)
            or not callable(handler)
        ):
            raise ValueError("Invalid native cron handler")
        self._native_handlers[name] = handler

    def unregister_native_handler(self, name, handler):
        """Release only the exact owner, preserving a later reloaded replacement.

        Args:
            name: Previously registered native capability name.
            handler: Exact callable owned by the closing service/plugin.
        """
        if self._native_handlers.get(name) is handler:
            self._native_handlers.pop(name, None)

    async def add_native_job(self, *, job_id, name, handler_name, run_at, payload):
        """Schedule a persistent one-shot native job in the original UI/job store.

        Args:
            job_id: Stable service-owned identity, independent of model tool IDs.
            name: Existing dashboard display label.
            handler_name: Registered service handler name.
            run_at: Timezone-aware absolute due time.
            payload: Original-host routing/claim identifiers, without caller objects.

        Returns:
            Original CronJob definition, owned by the original scheduler.

        Raises:
            ValueError: Identity, handler, date or reserved payload fields are invalid.
        """
        if (
            not isinstance(job_id, str)
            or not job_id.strip()
            or not isinstance(name, str)
            or not name.strip()
            or handler_name not in self._native_handlers
            or not isinstance(run_at, datetime)
            or run_at.tzinfo is None
            or not isinstance(payload, dict)
            or {"_native_handler", "run_at"}.intersection(payload)
        ):
            raise ValueError("Invalid native one-shot job definition")
        values = {
            "job_id": job_id,
            "name": name,
            "job_type": "basic",
            "cron_expression": None,
            "run_once": True,
            "enabled": True,
            "persistent": True,
            "payload": {
                **payload,
                "_native_handler": handler_name,
                "run_at": run_at.isoformat(),
            },
        }
        self._build_trigger(CronJob(**values))
        job = await self.db.create_cron_job(**values)
        self._schedule_job(job)
        return job

    async def add_recurring_native_job(
        self,
        *,
        job_id,
        name,
        handler_name,
        cron_expression,
        timezone=None,
        payload,
    ):
        """Create a persistent recurring definition using the original scheduler.

        Args:
            job_id: Stable service-owned identity.
            name: Existing dashboard display label.
            handler_name: Registered native capability, not an import path.
            cron_expression: Standard cron schedule expression.
            timezone: Original schedule's IANA timezone, or system default.
            payload: JSON routing data without reserved native scheduling fields.

        Returns:
            Validated persistent job in the original database and scheduler.

        Raises:
            ValueError: Identity, handler, cron expression or payload is invalid.
            CronJobSchedulingError: Timing is invalid before any durable write.
        """
        if (
            not isinstance(job_id, str)
            or not job_id.strip()
            or not isinstance(name, str)
            or not name.strip()
            or handler_name not in self._native_handlers
            or not isinstance(cron_expression, str)
            or not cron_expression.strip()
            or not isinstance(payload, dict)
            or {"_native_handler", "run_at"}.intersection(payload)
        ):
            raise ValueError("Invalid native recurring job definition")
        values = {
            "job_id": job_id,
            "name": name,
            "job_type": "basic",
            "cron_expression": cron_expression.strip(),
            "timezone": timezone,
            "run_once": False,
            "enabled": True,
            "persistent": True,
            "payload": {**payload, "_native_handler": handler_name},
        }
        self._build_trigger(CronJob(**values))
        job = await self.db.create_cron_job(**values)
        self._schedule_job(job)
        return job

    async def add_active_job(
        self,
        *,
        name: str,
        cron_expression: str | None,
        payload: dict,
        description: str | None = None,
        timezone: str | None = None,
        enabled: bool = True,
        persistent: bool = True,
        run_once: bool = False,
        run_at: datetime | None = None,
    ) -> CronJob:
        # If run_once with run_at, store run_at in payload for later reference.
        if run_once and run_at:
            payload = {**payload, "run_at": run_at.isoformat()}
        job = await self.db.create_cron_job(
            name=name,
            job_type="active_agent",
            cron_expression=cron_expression,
            timezone=timezone,
            payload=payload,
            description=description,
            enabled=enabled,
            persistent=persistent,
            run_once=run_once,
        )
        if enabled:
            if job.persistent and job.run_once:
                run_at = self._build_trigger(job).run_date
                if _past_misfire_grace(run_at):
                    return await self._record_missed_run_once(job.job_id, run_at) or job
            self._schedule_job(job)
        return job

    async def update_job(self, job_id: str, **kwargs) -> CronJob | None:
        lock = self._definition_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            current_job = await self.db.get_cron_job(job_id)
            if not current_job:
                return None
            candidate = current_job.model_copy(update=kwargs)
            if candidate.enabled:
                # Invalid edits must not overwrite the durable job or remove its
                # working schedule. Disabled legacy jobs can still be corrected.
                self._build_trigger(candidate)
            job = await self.db.update_cron_job(job_id, **kwargs)
            if not job:
                return None
            self._remove_scheduled(job_id)
            if job.enabled:
                if job.persistent and job.run_once:
                    run_at = self._build_trigger(job).run_date
                    if _past_misfire_grace(run_at):
                        return (
                            await self._record_missed_run_once(job.job_id, run_at)
                            or job
                        )
                self._schedule_job(job)
            return job

    async def delete_job(self, job_id: str, *, cancel_running: bool = True) -> None:
        """Remove a schedule and drain its active runs before deleting its row.

        Runs that have already started are cancelled and drained. Runs that
        start after deletion begins return without executing.

        Args:
            job_id: Job to delete, including any currently executing run.
            cancel_running: Cancel and drain existing executions by default. An
                independently fenced native consumer may remove only the schedule
                to avoid cancelling an ancestor waiting for its own local commit.
        """
        self._deleting_jobs[job_id] = self._deleting_jobs.get(job_id, 0) + 1
        try:
            self._remove_scheduled(job_id)
            self._basic_handlers.pop(job_id, None)
            tasks = [
                task
                for task in self._running_tasks.get(job_id, set())
                if task is not asyncio.current_task() and not task.done()
            ]
            if cancel_running:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            await self.db.delete_cron_job(job_id)
        finally:
            remaining = self._deleting_jobs.get(job_id, 0) - 1
            if remaining > 0:
                self._deleting_jobs[job_id] = remaining
            else:
                self._deleting_jobs.pop(job_id, None)

    async def list_jobs(self, job_type: str | None = None) -> list[CronJob]:
        return await self.db.list_cron_jobs(job_type)

    def _remove_scheduled(self, job_id: str) -> None:
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)

    def _build_trigger(self, job: CronJob) -> CronTrigger | DateTrigger:
        """Validate a job's timing without modifying stored or scheduled jobs.

        Args:
            job: Candidate job definition, including one-shot payload fields.

        Returns:
            A trigger using the same timezone and weekday rules as scheduling.

        Raises:
            CronJobSchedulingError: If the schedule cannot be parsed.
        """
        try:
            tzinfo = None
            if job.timezone:
                try:
                    tzinfo = ZoneInfo(job.timezone)
                except Exception:
                    logger.warning(
                        "Invalid timezone %s for cron job %s, fallback to system.",
                        job.timezone,
                        job.job_id,
                    )
            if job.run_once:
                run_at_str = None
                if isinstance(job.payload, dict):
                    run_at_str = job.payload.get("run_at")
                run_at_str = run_at_str or job.cron_expression
                if not run_at_str:
                    raise ValueError("run_once job missing run_at timestamp")
                run_at = datetime.fromisoformat(run_at_str)
                if run_at.tzinfo is None and tzinfo is not None:
                    run_at = run_at.replace(tzinfo=tzinfo)
                trigger = DateTrigger(run_date=run_at, timezone=tzinfo)
            else:
                if not job.cron_expression:
                    raise ValueError("recurring job missing cron_expression")
                minute, hour, day, month, day_of_week = job.cron_expression.split()
                normalized_cron_expression = " ".join(
                    [
                        minute,
                        hour,
                        day,
                        month,
                        _normalize_crontab_day_of_week(day_of_week),
                    ]
                )
                trigger = CronTrigger.from_crontab(
                    normalized_cron_expression, timezone=tzinfo
                )
            return trigger
        except (ValueError, TypeError) as e:
            logger.exception("Failed to build trigger for cron job %s", job.job_id)
            raise CronJobSchedulingError(str(e)) from e

    def _schedule_job(self, job: CronJob) -> None:
        if not self._started:
            self.scheduler.start()
            self._started = True
        try:
            trigger = self._build_trigger(job)
            self.scheduler.add_job(
                self._run_job,
                id=job.job_id,
                trigger=trigger,
                args=[job.job_id],
                replace_existing=True,
                misfire_grace_time=300,
            )
            update_task = asyncio.create_task(
                self.db.update_cron_job(
                    job.job_id, next_run_time=self._get_next_run_time(job.job_id)
                )
            )
            self._bg_tasks.add(update_task)

            def _on_update_done(task: asyncio.Task, jid: str = job.job_id) -> None:
                self._bg_tasks.discard(task)
                if not task.cancelled() and (err := task.exception()) is not None:
                    logger.warning("Failed to persist next_run_time for %s: %s", jid, err)

            update_task.add_done_callback(_on_update_done)
        except (ValueError, TypeError) as e:
            logger.exception("Failed to schedule cron job %s", job.job_id)
            raise CronJobSchedulingError(str(e)) from e

    def _on_job_missed(self, event: JobExecutionEvent) -> None:
        """Record a one-shot dropped by APScheduler after its grace period."""
        task = asyncio.create_task(
            self._record_missed_run_once(event.job_id, event.scheduled_run_time)
        )
        self._missed_jobs.add(task)

        def finished(result):
            self._missed_jobs.discard(result)
            if not result.cancelled() and (error := result.exception()) is not None:
                logger.error(
                    "Failed to record missed cron job %s: %s", event.job_id, error
                )

        task.add_done_callback(finished)

    async def _record_missed_run_once(
        self, job_id: str, run_at: datetime
    ) -> CronJob | None:
        """Terminalize only the still-current one-shot definition."""
        lock = self._definition_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            job = await self.db.get_cron_job(job_id)
            if (
                job is None
                or not (job.enabled and job.persistent and job.run_once)
                or job.status in {"running", "unknown", "blocked"}
                or job_id in self._deleting_jobs
                or self.scheduler.get_job(job_id) is not None
            ):
                return None
            try:
                trigger = self._build_trigger(job)
            except CronJobSchedulingError:
                return None
            if trigger.run_date != run_at:
                return None
            return await self.db.update_cron_job(job_id, **_missed_run_fields(run_at))

    def _get_next_run_time(self, job_id: str):
        aps_job = self.scheduler.get_job(job_id)
        if not aps_job or aps_job.next_run_time is None:
            return None
        return aps_job.next_run_time.astimezone(timezone.utc)

    def get_next_run_time(self, job_id: str) -> datetime | None:
        """Read the live next-run time straight from the scheduler.

        The DB copy of ``next_run_time`` is written via a fire-and-forget
        task in ``_schedule_job``, so it can still be stale/None right after
        ``add_active_job``/``update_job`` return. The scheduler itself is
        updated synchronously, so callers that need an immediate answer
        should use this instead of the job row's ``next_run_time`` field.

        Args:
            job_id: The scheduled job's ID.

        Returns:
            The job's next scheduled run time in UTC, or None if the job
            is not currently scheduled.
        """
        return self._get_next_run_time(job_id)

    async def run_job_now(self, job_id: str) -> None:
        await self._run_job(job_id, ignore_enabled=True, delete_run_once=False)

    async def _run_job(
        self,
        job_id: str,
        *,
        ignore_enabled: bool = False,
        delete_run_once: bool = True,
    ) -> None:
        task = asyncio.current_task()
        if task is None or self._shutting_down or job_id in self._deleting_jobs:
            return
        # Register before the first await so delete_job always snapshots a run
        # that has passed the deletion-marker check.
        already_running = bool(self._running_tasks.get(job_id))
        self._running_tasks.setdefault(job_id, set()).add(task)
        execution_token = None
        try:
            job = await self.db.get_cron_job(job_id)
            if not job or (not job.enabled and not ignore_enabled):
                return
            native_signature = (
                json.dumps(job.payload, sort_keys=True)
                if (job.payload or {}).get("_native_handler")
                else None
            )
            if already_running:
                return
            start_time = datetime.now(timezone.utc)
            await self.db.update_cron_job(
                job_id, status="running", last_run_at=start_time, last_error=None
            )
            if native_signature is not None:
                execution_token = native_execution.set(
                    NativeExecution(job_id, uuid4().hex, start_time)
                )
            status = "completed"
            last_error = None
            outcome = None
            native_cancelled = False
            try:
                if job.job_type == "basic":
                    outcome = await self._run_basic_job(job)
                    if (
                        isinstance(outcome, BasicJobOutcome)
                        and outcome.retry_at is not None
                        and not job.run_once
                    ):
                        raise ValueError("Native retry time requires a one-shot job")
                    if (
                        isinstance(outcome, BasicJobOutcome)
                        and outcome.state == "failed"
                    ):
                        status = "failed"
                        last_error = outcome.error
                        if last_error:
                            logger.warning("Cron job %s failed: %s", job_id, last_error)
                elif job.job_type == "active_agent":
                    await self._run_active_agent_job(job, start_time=start_time)
                else:
                    raise ValueError(f"Unknown cron job type: {job.job_type}")
            except asyncio.CancelledError:
                status = "cancelled"
                if job.job_type == "basic" and (job.payload or {}).get(
                    "_native_handler"
                ):
                    native_cancelled = True
                    status = "unknown"
                    outcome = BasicJobOutcome("unknown")
                raise
            except Exception as e:  # noqa: BLE001
                status = "failed"
                last_error = str(e)
                logger.error(f"Cron job {job_id} failed: {e!s}", exc_info=True)
            finally:
                lock = self._definition_locks.setdefault(job_id, asyncio.Lock())
                async with lock if native_signature is not None else nullcontext():
                    current = (
                        await self.db.get_cron_job(job_id)
                        if native_signature is not None
                        else job
                    )
                    owns_definition = current is not None and (
                        native_signature is None
                        or json.dumps(current.payload, sort_keys=True)
                        == native_signature
                    )
                    if owns_definition:
                        next_run = self._get_next_run_time(job_id)
                        retained = (
                            isinstance(outcome, BasicJobOutcome)
                            and outcome.state in {"blocked", "unknown"}
                            and (status == "completed" or native_cancelled)
                        )
                        adjustments = {}
                        retry = None
                        if retained and outcome.state == "unknown" and not job.run_once:
                            # The action receipt belongs to this occurrence only.
                            status = "unknown"
                        elif retained:
                            # A defer result cannot undo a manual disable.
                            retry = (
                                outcome.retry_at
                                if outcome.state == "blocked" and current.enabled
                                else None
                            )
                            if retry is not None and retry <= start_time:
                                retry = None
                            status = "scheduled" if retry is not None else outcome.state
                            adjustments["enabled"] = retry is not None
                            next_run = (
                                retry.astimezone(timezone.utc)
                                if retry is not None
                                else None
                            )
                            if retry is not None:
                                job.payload = {
                                    **(job.payload or {}),
                                    "run_at": retry.isoformat(),
                                }
                                job.enabled = True
                                job.status = status
                                adjustments["payload"] = job.payload
                            elif self.scheduler.get_job(job_id) is not None:
                                self.scheduler.remove_job(job_id)
                        if status == "failed" and job.run_once and delete_run_once:
                            adjustments["enabled"] = False
                            next_run = None
                        await self.db.update_cron_job(
                            job_id,
                            status=status,
                            last_run_at=start_time,
                            last_error=last_error,
                            next_run_time=next_run,
                            **adjustments,
                        )
                        if retry is not None:
                            self._schedule_job(job)
                        if (
                            job.run_once
                            and delete_run_once
                            and status not in {"cancelled", "failed"}
                            and not retained
                        ):
                            # One-shot runs remove themselves, excluding their own task.
                            await self.delete_job(job_id)
        finally:
            if execution_token is not None:
                native_execution.reset(execution_token)
            running = self._running_tasks.get(job_id)
            if running is not None:
                running.discard(task)
                if not running:
                    del self._running_tasks[job_id]

    async def _run_basic_job(self, job: CronJob) -> Any:
        handler = self._basic_handlers.get(job.job_id)
        payload = job.payload or {}
        if handler is None and isinstance(payload.get("_native_handler"), str):
            handler = self._native_handlers.get(payload["_native_handler"])
            payload = {
                key: value
                for key, value in payload.items()
                if key not in {"_native_handler", "run_at"}
            }
        if not handler:
            raise RuntimeError(f"Basic cron job handler not found for {job.job_id}")
        result = handler(**payload) if payload else handler()
        if inspect.isawaitable(result):
            return await result
        return result

    async def _run_active_agent_job(self, job: CronJob, start_time: datetime) -> None:
        payload = job.payload or {}
        delivery_session_str = str(payload.get("session") or "").strip()
        session_str = delivery_session_str or str(
            MessageSession(
                platform_name="cron",
                message_type=MessageType.OTHER_MESSAGE,
                session_id=job.job_id,
            )
        )
        note = payload.get("note") or job.description or job.name

        extras = {
            "cron_job": {
                "id": job.job_id,
                "name": job.name,
                "type": job.job_type,
                "run_once": job.run_once,
                "description": job.description,
                "note": note,
                "run_started_at": start_time.isoformat(),
                "run_at": (
                    job.payload.get("run_at") if isinstance(job.payload, dict) else None
                ),
                "session": delivery_session_str,
            },
            "cron_payload": payload,
        }

        await self._woke_main_agent(
            message=note,
            session_str=session_str,
            extras=extras,
            delivery_session_str=delivery_session_str,
        )

    async def _woke_main_agent(
        self,
        *,
        message: str,
        session_str: str,
        extras: dict,
        delivery_session_str: str = "",
    ) -> None:
        """Woke the main agent to handle the cron job message."""
        from astrbot.core.astr_main_agent import (
            MainAgentBuildConfig,
            _get_session_conv,
            build_main_agent,
        )
        from astrbot.core.astr_main_agent_resources import (
            PROACTIVE_AGENT_CRON_WOKE_SYSTEM_PROMPT,
            PROACTIVE_AGENT_CRON_WOKE_USER_PROMPT,
        )
        from astrbot.core.tools.message_tools import SendMessageToUserTool

        session = parse_cron_session(session_str)

        cron_event = CronMessageEvent(
            context=self.ctx,
            session=session,
            message=message,
            extras=extras or {},
            message_type=session.message_type,
        )

        with (
            log_context(cron_event.get_platform_id(), cron_event.get_platform_name()),
            event_context(cron_event),
            trace_execution(cron_event.trace),
        ):
            # judge user's role
            umo = cron_event.unified_msg_origin
            cfg = self.ctx.get_config(umo=umo)
            enabled_plugins_name = cfg.get("plugin_set", ["*"])
            cron_event.plugins_name = (
                None if enabled_plugins_name == ["*"] else enabled_plugins_name
            )
            cron_payload = extras.get("cron_payload", {}) if extras else {}
            sender_id = cron_payload.get("sender_id")
            admin_ids = cfg.get("admins_id", [])
            if admin_ids:
                cron_event.role = "admin" if sender_id in admin_ids else "member"
            if cron_payload.get("origin", "tool") == "api":
                cron_event.role = "admin"

            provider_settings = cfg.get("provider_settings", {}) or {}
            persona_config = (
                cfg.get("agent_runner", {}).get("config", {}).get("persona", {})
            )
            tool_call_timeout = (
                cfg.get("agent_runner", {})
                .get("config", {})
                .get("misc", {})
                .get("tool_call_timeout", 120)
            )
            agent_max_step = coerce_int_config(
                cfg.get("agent_runner", {})
                .get("config", {})
                .get("misc", {})
                .get("max_steps", 128),
                default=128,
                min_value=1,
                field_name="agent_runner.config.misc.max_steps",
            )
            config = MainAgentBuildConfig(
                tool_call_timeout=tool_call_timeout,
                fallback_provider_ids=cfg.get("agent_runner", {})
                .get("config", {})
                .get("model", {})
                .get("fallback_provider_ids", []),
                **resolve_context_compression_config(
                    cfg.get("agent_runner", {}).get("config", {}).get("compression", {})
                ),
                llm_safety_mode=persona_config.get("safety_mode", True),
                safety_mode_strategy=persona_config.get(
                    "safety_mode_strategy", "system_prompt"
                ),
                streaming_response=False,
                computer_use_runtime=provider_settings.get(
                    "computer_use_runtime", "none"
                ),
                sandbox_cfg=provider_settings.get("sandbox", {}),
                provider_settings=provider_settings,
            )
            req = ProviderRequest()
            conv = await _get_session_conv(event=cron_event, plugin_context=self.ctx)
            req.conversation = conv
            req.contexts = json.loads(conv.history)
            cron_job_str = json.dumps(extras.get("cron_job", {}), ensure_ascii=False)
            req.system_prompt += PROACTIVE_AGENT_CRON_WOKE_SYSTEM_PROMPT
            # Keep per-run metadata after history so it does not invalidate its cache.
            req.prompt = PROACTIVE_AGENT_CRON_WOKE_USER_PROMPT.format(
                cron_job=cron_job_str
            )
            if delivery_session_str:
                if not req.func_tool:
                    req.func_tool = ToolSet()
                req.func_tool.add_tool(
                    self.ctx.get_llm_tool_manager().get_builtin_tool(
                        SendMessageToUserTool
                    )
                )

            result = await build_main_agent(
                event=cron_event, plugin_context=self.ctx, config=config, req=req
            )
            if not result:
                raise RuntimeError("Failed to build main agent for cron job.")

            runner = result.agent_runner
            async for _ in runner.step_until_done(agent_max_step):
                # agent will send message to user via using tools
                pass
            llm_resp = runner.get_final_llm_resp()
            if runner.state == AgentState.ERROR:
                # The run failed (e.g. malformed function call at max steps) but
                # no exception escapes the runner; without this the job was
                # recorded as completed with last_error=NULL and the user saw
                # only intermediate messages (#9980).
                detail = (
                    f": {llm_resp.completion_text}"
                    if llm_resp and llm_resp.completion_text
                    else ""
                )
                raise RuntimeError(f"Cron agent run ended in ERROR state{detail}")
            delivery_error = cron_event.get_extra("_cron_delivery_error")
            if delivery_error:
                raise RuntimeError(f"Cron delivery failed: {delivery_error}")
            cron_meta = extras.get("cron_job", {}) if extras else {}
            summary_note = (
                f"[CronJob] {cron_meta.get('name') or cron_meta.get('id', 'unknown')}: {cron_meta.get('description', '')} "
                f" triggered at {cron_meta.get('run_started_at', 'unknown time')}, "
            )
            if llm_resp and llm_resp.role == "assistant":
                summary_note += f"I finished this job, here is the result: {llm_resp.completion_text}"

            await persist_agent_history(
                self.ctx.conversation_manager,
                event=cron_event,
                req=req,
                summary_note=summary_note,
            )
            if not llm_resp:
                logger.warning("Cron job agent got no response")
                return


__all__ = ["CronJobManager"]
