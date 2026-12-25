"""Group sign-in definitions use original Cron and real configured intentions."""

import asyncio
import copy
import hashlib
import json
import re
from collections.abc import Mapping

from aiocqhttp.exceptions import ActionFailed

from astrbot.core import logger
from astrbot.core.cron.manager import BasicJobOutcome, native_execution
from astrbot.core.platform_state import PlatformSendBlocked

from .settings import capability_enabled, configured_flag

_CLOCK_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class HostGroupSigninSchedule:
    """Own recurring group sign-in and daily report schedules via CronJobManager."""

    def __init__(self, context, signin):
        self.context = context
        self.signin = signin
        self.cron = context.cron_manager
        self.grants = context.companion_configured_actions
        self._policy = self._configuration
        self._handler = self.dispatch
        self._report_handler = self.report
        self._lock = asyncio.Lock()
        self._jobs = set()
        self._closed = False
        self._close_task = None

    def _configuration(self):
        current = getattr(self.context, "companion_configuration", {})
        gs = current.get("group_signin") if isinstance(current, Mapping) else {}
        return {
            "enabled": not self._closed and capability_enabled(current, "group_signin"),
            "group_signin": copy.deepcopy(dict(gs)) if isinstance(gs, Mapping) else {},
        }

    async def initialize(self):
        """Register handlers and recover any interrupted recurring definitions."""
        async with self._lock:
            if self._closed:
                raise ValueError("Group sign-in schedule owner is closed")
            self.grants.register("group.signin", self._policy)
            self.grants.register("group.signin.notice", self._policy)
            self.grants.register("group.signin.report", self._policy)
            self.cron.register_native_handler("group.signin", self._handler)
            self.cron.register_native_handler(
                "group.signin.report", self._report_handler
            )
            for job in await self.cron.db.list_cron_jobs():
                if (job.payload or {}).get("_native_handler") not in {
                    "group.signin",
                    "group.signin.report",
                }:
                    continue
                if job.status == "running":
                    await self.cron.update_job(
                        job.job_id, enabled=False, status="unknown"
                    )
                elif job.enabled and job.status != "unknown":
                    self._jobs.add(job.job_id)
        await self.reconcile_reports()

    @staticmethod
    def _identity(platform_id, bot_id, group_id):
        key = json.dumps([platform_id, bot_id, group_id])
        return "group-sign:" + hashlib.sha256(key.encode()).hexdigest()[:48]

    @staticmethod
    def _report_identity(platform_id, bot_id, created_by):
        key = json.dumps([platform_id, bot_id, created_by])
        return "group-sign-report:" + hashlib.sha256(key.encode()).hexdigest()[:40]

    async def add(self, event, clock, groups):
        """Create or update recurring group sign-in schedules.

        Args:
            event: Actual source-bound administrator command.
            clock: Original local HH:MM schedule.
            groups: Complete numeric targets, with no nickname inference.
        """
        if self._closed or not event.is_admin():
            return {"state": "permission_denied"}
        prepared = event.get_extra("_companion_prepared")
        bot = str(event.get_self_id() or "").strip()
        platform = str(event.get_platform_id() or "").strip()
        creator = str(event.get_sender_id() or "").strip()
        if (
            prepared is None
            or not bot
            or not platform
            or not creator
            or not await self.signin._allowed(event, {"bot_id": bot})
        ):
            return {"state": "permission_denied"}
        match = _CLOCK_RE.fullmatch(str(clock or "").strip())
        if match is None or not groups:
            return {"state": "invalid_arguments"}
        hour, minute = int(match.group(1)), int(match.group(2))
        clean_groups = []
        for item in groups:
            text = str(item).strip()
            if not text.isascii() or not text.isdigit() or int(text) <= 0:
                return {"state": "invalid_arguments"}
            clean_groups.append(text)
        cron_expr = f"{minute} {hour} * * *"
        tz_name = (
            self.context.get_config().get("timezone")
            if callable(getattr(self.context, "get_config", None))
            else None
        )
        result = {"state": "available", "added": []}
        async with self._lock:
            for group in dict.fromkeys(clean_groups):
                if self._closed or not await self.signin._allowed(
                    event, {"bot_id": bot}
                ):
                    return {"state": "permission_denied"}
                identity = self._identity(platform, bot, group)
                existing = await self.cron.db.get_cron_job(identity)
                payload = {
                    "platform_id": platform,
                    "bot_id": bot,
                    "group_id": group,
                    "created_by": creator,
                    "time": f"{hour:02d}:{minute:02d}",
                }
                if existing is None:
                    await self.cron.add_recurring_native_job(
                        job_id=identity,
                        name="Group sign-in",
                        handler_name="group.signin",
                        cron_expression=cron_expr,
                        timezone=tz_name,
                        payload=payload,
                    )
                else:
                    await self.cron.update_job(
                        identity,
                        enabled=True,
                        status="scheduled",
                        cron_expression=cron_expr,
                        timezone=tz_name,
                        payload={**payload, "_native_handler": "group.signin"},
                    )
                self._jobs.add(identity)
                result["added"].append(group)
        await self.reconcile_reports()
        return result

    async def list(self, event):
        """Read only this actual account's original schedule definitions.

        Args:
            event: Current original administrator command with frozen sources.

        Returns:
            Current account's definition metadata, or an access denial.
        """
        bot = str(event.get_self_id() or "").strip()
        platform = str(event.get_platform_id() or "").strip()
        if self._closed or not await self.signin._allowed(event, {"bot_id": bot}):
            return {"state": "permission_denied"}
        items = []
        for job in await self.cron.db.list_cron_jobs():
            payload = job.payload or {}
            if (
                payload.get("_native_handler") == "group.signin"
                and payload.get("platform_id") == platform
                and payload.get("bot_id") == bot
            ):
                items.append(
                    {
                        "job_id": job.job_id,
                        "group_id": payload.get("group_id", ""),
                        "time": payload.get("time", ""),
                        "enabled": bool(job.enabled),
                        "status": job.status,
                    }
                )
        items.sort(key=lambda row: (row["time"], row["group_id"]))
        return {"state": "available", "schedules": items}

    async def remove(self, event, groups):
        """Remove recurring group sign-in schedules for the given groups."""
        bot = str(event.get_self_id() or "").strip()
        platform = str(event.get_platform_id() or "").strip()
        if self._closed or not await self.signin._allowed(event, {"bot_id": bot}):
            return {"state": "permission_denied"}
        if not groups:
            return {"state": "invalid_arguments"}
        removed = []
        async with self._lock:
            for item in dict.fromkeys(str(g).strip() for g in groups):
                if not item.isascii() or not item.isdigit():
                    continue
                if self._closed or not await self.signin._allowed(
                    event, {"bot_id": bot}
                ):
                    return {"state": "permission_denied"}
                identity = self._identity(platform, bot, item)
                existing = await self.cron.db.get_cron_job(identity)
                if existing is not None:
                    await self.cron.delete_job(identity, cancel_running=False)
                    self._jobs.discard(identity)
                    removed.append(item)
        await self.reconcile_reports()
        return {"state": "available", "removed": removed}

    async def batch(self, event):
        """Run sign-in across all scheduled groups for this account.

        Returns:
            Actual per-group outcomes; skips and unknowns are not new successes.
        """
        listed = await self.list(event)
        if listed.get("state") != "available":
            return listed
        interval = float(
            self._configuration()["group_signin"].get("batch_signin_interval", 2) or 0
        )
        summary = {
            "state": "available",
            "acknowledged": 0,
            "already_signed": 0,
            "rejected": 0,
            "unknown": 0,
            "results": [],
        }
        enabled_schedules = [
            item for item in listed["schedules"] if item.get("enabled", True) is not False
        ]
        for idx, item in enumerate(enabled_schedules):
            if idx > 0 and interval > 0:
                await asyncio.sleep(interval)
            outcome = await self.signin.send(event, item["group_id"])
            state = outcome.get("state", "unknown")
            if state in summary:
                summary[state] += 1
            summary["results"].append({"group_id": item["group_id"], **outcome})
        return summary

    async def dispatch(self, *, platform_id, bot_id, group_id, created_by, time):
        """Execute one scheduled group sign-in occurrence."""
        execution = native_execution.get()
        identity = self._identity(platform_id, bot_id, group_id)
        if (
            self._closed
            or execution is None
            or execution.job_id != identity
            or self.cron._native_handlers.get("group.signin") is not self._handler
        ):
            return BasicJobOutcome("failed")
        cfg = self._configuration()
        if not cfg["enabled"]:
            return BasicJobOutcome("failed")
        try:
            event = await self.grants.prepare(
                "group.signin",
                occurrence_id=execution.occurrence_id,
                scheduled_for=execution.started_at,
                platform_id=platform_id,
                bot_id=bot_id,
                group_id=group_id,
                target_id=group_id,
            )
        except ValueError:
            return BasicJobOutcome("failed")
        result = await self.signin.send(event, group_id)
        if result["state"] == "already_signed":
            return BasicJobOutcome("completed")
        payload = {
            "platform_id": platform_id,
            "bot_id": bot_id,
            "group_id": group_id,
            "created_by": created_by,
            "time": time,
        }
        if result["state"] in {"acknowledged", "rejected", "unknown"}:
            await self._notify(execution, identity, payload, result)
        return BasicJobOutcome(
            "completed"
            if result["state"] == "acknowledged"
            else "unknown"
            if result["state"] == "unknown"
            else "failed"
        )

    async def _notify(self, execution, identity, payload, result):
        """Deliver a truthful technical receipt to the actual retained creator."""
        cfg = self._configuration()
        if result["state"] == "acknowledged" and not configured_flag(
            cfg, "group_signin", "notify_on_success", True
        ):
            return {"state": "skipped"}
        try:
            notice = await self.grants.prepare(
                "group.signin.notice",
                occurrence_id=f"{execution.occurrence_id}:notice",
                scheduled_for=execution.started_at,
                platform_id=payload["platform_id"],
                bot_id=payload["bot_id"],
                group_id="",
                target_id=payload["created_by"],
            )
        except ValueError:
            return {"state": "not_submitted", "reason": "permission_changed"}
        header = {
            "acknowledged": "✅ 定时打卡成功",
            "rejected": "⚠️ 平台拒绝了定时打卡，未计为成功。",
            "unknown": "⚠️ 定时打卡回执不明，未计为成功，也未自动重试。",
        }.get(result["state"], "⚠️ 定时打卡未完成。")
        message = f"{header}\n群号: {payload['group_id']}"
        return await self._send_notice(notice, identity, payload, message)

    async def _send_notice(self, notice, identity, payload, message):
        """Send one private notice via HostActions and record outbound delivery."""
        request = {
            "job_id": identity,
            "target_id": payload["created_by"],
            "message": message,
        }

        async def allowed(actual, _request):
            grant = actual.get_extra("_companion_configured_action")
            return (
                not self._closed
                and grant is not None
                and grant.owner.is_current(actual, grant)
                and self._configuration()["enabled"]
            )

        async def perform():
            guard = notice.get_extra("_platform_send_guard")
            try:
                if callable(guard):
                    await guard()
            except PlatformSendBlocked:
                return {"state": "not_submitted", "reason": "platform_send_blocked"}
            except ValueError:
                return {"state": "not_submitted", "reason": "permission_changed"}
            if not await allowed(notice, request):
                return {"state": "not_submitted", "reason": "permission_changed"}
            try:
                receipt = await notice.bot.call_action(
                    "send_private_msg",
                    user_id=int(payload["created_by"]),
                    message=message,
                    self_id=payload["bot_id"],
                )
            except ActionFailed as exc:
                info = getattr(exc, "result", None)
                if not isinstance(info, Mapping):
                    info = getattr(exc, "info", None)
                code = info.get("retcode") if isinstance(info, Mapping) else None
                retcode = code if type(code) is int else None
                logger.warning(
                    "HostGroupSigninSchedule report send_private_msg failed (ActionFailed, retcode=%s)",
                    retcode if retcode is not None else "unknown",
                )
                return {
                    "state": "rejected",
                    "reason": "protocol_rejected",
                    "retcode": retcode,
                }
            except Exception as exc:
                logger.warning(
                    "HostGroupSigninSchedule report send_private_msg failed (%s)",
                    type(exc).__name__,
                )
                return {"state": "unknown", "retry_allowed": False}
            message_id = (
                receipt.get("message_id") if isinstance(receipt, dict) else None
            )
            if message_id in {None, ""}:
                return {"state": "unknown", "retry_allowed": False}
            prepared = notice.get_extra("_companion_prepared")
            notice_persona = notice.get_extra("_trace_persona_id")
            observation = self.context.sources.freeze_delivery(
                self.context.sources._scope(notice),
                str(message_id),
                [{"type": "text", "data": {"text": message}}],
                delivery_kind="group_signin_notice",
                origin_refs=tuple(
                    {"message_id": source.message_id, "revision": source.revision}
                    for source in prepared.sources
                ),
                persona_id=(
                    notice_persona.strip()
                    if isinstance(notice_persona, str) and notice_persona.strip()
                    else None
                ),
            )
            await self.context.sources.record(observation)
            return {
                "state": "acknowledged",
                "protocol_accepted": True,
                "message_id": str(message_id),
                "recipient_delivery_confirmed": False,
            }

        return await self.signin.actions.run(
            notice,
            notice.get_extra("_companion_prepared"),
            "group_signin_notice",
            request,
            perform,
            authorize=allowed,
        )

    async def reconcile_reports(self):
        """Sync optional daily report cron jobs with current configuration."""
        async with self._lock:
            if self._closed:
                return
            current = self._configuration()
            clock = str(current["group_signin"].get("daily_report_time", "") or "").strip()
            match = _CLOCK_RE.fullmatch(clock) if clock else None
            all_jobs = await self.cron.db.list_cron_jobs()
            owners = {}
            if current["enabled"] and match is not None:
                for row in all_jobs:
                    fields = row.payload or {}
                    if row.enabled and fields.get("_native_handler") == "group.signin":
                        key = (
                            fields.get("platform_id", ""),
                            fields.get("bot_id", ""),
                            fields.get("created_by", ""),
                        )
                        if all(key):
                            owners[self._report_identity(*key)] = {
                                "platform_id": key[0],
                                "bot_id": key[1],
                                "created_by": key[2],
                                "time": f"{int(match.group(1)):02d}:{int(match.group(2)):02d}",
                            }
            existing_reports = {
                row.job_id: row
                for row in all_jobs
                if (row.payload or {}).get("_native_handler") == "group.signin.report"
            }
            for job_id, row in existing_reports.items():
                if job_id not in owners and row.status != "unknown":
                    await self.cron.delete_job(job_id, cancel_running=False)
                    self._jobs.discard(job_id)
            if match is not None:
                cron_expr = f"{int(match.group(2))} {int(match.group(1))} * * *"
                tz_name = (
                    self.context.get_config().get("timezone")
                    if callable(getattr(self.context, "get_config", None))
                    else None
                )
                for job_id, payload in owners.items():
                    row = existing_reports.get(job_id)
                    if row is None:
                        await self.cron.add_recurring_native_job(
                            job_id=job_id,
                            name="Group sign-in daily report",
                            handler_name="group.signin.report",
                            cron_expression=cron_expr,
                            timezone=tz_name,
                            payload=payload,
                        )
                    elif row.status != "unknown":
                        await self.cron.update_job(
                            job_id,
                            enabled=True,
                            status="scheduled",
                            cron_expression=cron_expr,
                            timezone=tz_name,
                            payload={**payload, "_native_handler": "group.signin.report"},
                        )
                    self._jobs.add(job_id)

    async def report(self, *, platform_id, bot_id, created_by, time):
        """Deliver the daily group sign-in summary report."""
        execution = native_execution.get()
        identity = self._report_identity(platform_id, bot_id, created_by)
        if (
            self._closed
            or execution is None
            or execution.job_id != identity
            or self.cron._native_handlers.get("group.signin.report")
            is not self._report_handler
        ):
            return BasicJobOutcome("failed")
        try:
            notice = await self.grants.prepare(
                "group.signin.report",
                occurrence_id=execution.occurrence_id,
                scheduled_for=execution.started_at,
                platform_id=platform_id,
                bot_id=bot_id,
                group_id="",
                target_id=created_by,
            )
        except ValueError:
            return BasicJobOutcome("failed")
        stats = await self.signin.stats(notice)
        if stats.get("state") != "available":
            return BasicJobOutcome("failed")
        today = stats["today"]
        message = (
            f"今日群打卡日报\n"
            f"打卡成功：{today['acknowledged']}\n"
            f"平台拒绝：{today['rejected']}\n"
            f"回执不明：{today['unknown']}"
        )
        payload = {
            "platform_id": platform_id,
            "bot_id": bot_id,
            "created_by": created_by,
            "time": time,
        }
        receipt = await self._send_notice(notice, identity, payload, message)
        return BasicJobOutcome(
            "completed"
            if receipt["state"] == "acknowledged"
            else "unknown"
            if receipt["state"] in {"unknown", "requested"}
            else "failed"
        )

    async def close(self):
        """Drain this owner's runs without changing user-disabled definitions."""
        self._closed = True
        self.grants.unregister("group.signin", self._policy)
        self.grants.unregister("group.signin.notice", self._policy)
        self.grants.unregister("group.signin.report", self._policy)
        self.cron.unregister_native_handler("group.signin", self._handler)
        self.cron.unregister_native_handler(
            "group.signin.report", self._report_handler
        )
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(self._close_task)

    async def _close(self):
        """Remove only this owner's ephemeral schedules; retain durable choices."""
        async with self._lock:
            for job_id in list(self._jobs):
                row = await self.cron.db.get_cron_job(job_id)
                kind = (row.payload or {}).get("_native_handler") if row else None
                replacement = self.cron._native_handlers.get(kind)
                owner = (
                    self._handler
                    if kind == "group.signin"
                    else self._report_handler
                )
                if replacement is not None and replacement is not owner:
                    continue
                if (
                    row is not None
                    and kind == "group.signin.report"
                    and row.enabled
                    and row.status != "unknown"
                ):
                    await self.cron.update_job(job_id, enabled=False, status="paused")
