"""Group sign-in retains daily semantics on the original action/source ledger."""

import json
from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

from aiocqhttp.exceptions import ActionFailed
from sqlalchemy import func, select

from astrbot.core import logger
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform_state import PlatformSendBlocked

from .configured_actions import ConfiguredActionInput
from .evidence import PreparedCompanionInput
from .settings import capability_enabled


class HostGroupSignin:
    """Submit and count group sign-ins through the shared HostActions ledger."""

    def __init__(self, context):
        if getattr(context, "companion_group_signin", None) is not None:
            raise ValueError("Another group sign-in owner is attached")
        self.context = context
        self.hooks, self.actions = context.companion_hooks, context.companion_actions
        self._closed = False
        context.companion_group_signin = self

    def _today(self) -> str:
        tz_name = (
            self.context.get_config().get("timezone")
            if callable(getattr(self.context, "get_config", None))
            else None
        )
        zone = ZoneInfo(tz_name) if tz_name else datetime.now().astimezone().tzinfo
        return datetime.now(zone).date().isoformat()

    async def _allowed(self, event, request):
        """Check live configuration, actual administrator or configured authority.

        Args:
            event: Actual OneBot event.
            request: Exact bot, target group and local calendar day.

        Returns:
            Whether the current owner may read or submit this actual operation.
        """
        prepared = event.get_extra("_companion_prepared")
        configuration = getattr(self.context, "companion_configuration", {})
        if (
            self._closed
            or getattr(self.context, "companion_group_signin", None) is not self
            or self.actions._closed
            or getattr(self.context, "companion_hooks", None) is not self.hooks
            or not self.hooks.active
            or event.get_extra("_companion_hook_owner") is not self.hooks
            or not isinstance(prepared, PreparedCompanionInput)
            or not isinstance(event, AiocqhttpMessageEvent)
            or not isinstance(configuration.get("group_signin"), Mapping)
            or not capability_enabled(configuration, "group_signin")
            or str(event.get_self_id() or "") != str(request.get("bot_id", ""))
        ):
            return False
        grant = event.get_extra("_companion_configured_action")
        if grant is not None:
            if (
                not isinstance(grant, ConfiguredActionInput)
                or grant.namespace not in {"group.signin", "group.signin.report"}
                or not grant.owner.is_current(event, grant)
            ):
                return False
        elif not event.is_admin():
            return False
        try:
            async with self.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
        except ValueError:
            return False
        current = getattr(self.context, "companion_configuration", {})
        return (
            not self._closed
            and not self.actions._closed
            and self.context.companion_group_signin is self
            and self.context.companion_hooks is self.hooks
            and self.hooks.active
            and isinstance(current.get("group_signin"), Mapping)
            and capability_enabled(current, "group_signin")
            and (
                grant.owner.is_current(event, grant)
                if grant is not None
                else event.is_admin()
            )
        )

    async def admit(self, session, _event, _prepared, job):
        """Claim one actual account/group/day within the shared write transaction."""
        request = json.loads(job.request)
        existing = (
            await session.execute(
                select(ExternalActionJob.state).where(
                    ExternalActionJob.account == job.account,
                    ExternalActionJob.namespace == "group_signin",
                    func.json_extract(ExternalActionJob.request, "$.group_id")
                    == request["group_id"],
                    func.json_extract(ExternalActionJob.request, "$.day")
                    == request["day"],
                    ExternalActionJob.state.in_(
                        ["acknowledged", "requested", "unknown"]
                    ),
                )
            )
        ).first()
        if existing is None:
            return None
        return {
            "state": "not_submitted",
            "reason": "already_signed"
            if existing[0] == "acknowledged"
            else "unresolved_signin",
            "retry_allowed": False,
        }

    async def settle(self, _session, _job, _receipt):
        """Use the actual shared receipt as statistics, without duplicate counters."""

    async def send(self, event, group_id):
        """Submit one explicit group sign-in through the original bot connection.

        Args:
            event: Actual administrator command or current configured occurrence.
            group_id: Whole numeric QQ group selected by that explicit authority.

        Returns:
            Acknowledged, already_signed, rejected or unknown technical outcome.
        """
        target = str(group_id).strip() if isinstance(group_id, (str, int)) else ""
        if (
            isinstance(group_id, bool)
            or not target
            or not target.isascii()
            or not target.isdigit()
            or int(target) <= 0
        ):
            return {"state": "invalid_arguments"}
        request = {
            "bot_id": str(event.get_self_id() or "").strip(),
            "group_id": target,
            "day": self._today(),
        }
        if not await self._allowed(event, request):
            return {"state": "permission_denied"}

        async def perform():
            if not await self._allowed(event, request):
                return {"state": "not_submitted", "reason": "permission_changed"}
            guard = event.get_extra("_platform_send_guard")
            try:
                if callable(guard):
                    await guard()
            except (PlatformSendBlocked, ValueError):
                return {"state": "not_submitted", "reason": "permission_changed"}
            try:
                await event.bot.call_action(
                    "send_group_sign",
                    group_id=int(target),
                    self_id=request["bot_id"],
                )
            except ActionFailed as exc:
                info = getattr(exc, "result", None)
                if not isinstance(info, Mapping):
                    info = getattr(exc, "info", None)
                code = info.get("retcode") if isinstance(info, Mapping) else None
                retcode = code if type(code) is int else None
                logger.warning(
                    "HostGroupSignin send_group_sign failed (ActionFailed, retcode=%s)",
                    retcode if retcode is not None else "unknown",
                )
                return {
                    "state": "rejected",
                    "reason": "protocol_rejected",
                    "retcode": retcode,
                }
            except Exception as exc:
                logger.warning(
                    "HostGroupSignin send_group_sign failed (%s)",
                    type(exc).__name__,
                )
                return {"state": "unknown", "retry_allowed": False}
            return {
                "state": "acknowledged",
                "protocol_accepted": True,
                "recipient_delivery_confirmed": False,
            }

        result = await self.actions.run(
            event,
            event.get_extra("_companion_prepared"),
            "group_signin",
            request,
            perform,
            authorize=self._allowed,
            accounting=self,
        )
        if result.get("state") == "not_submitted" and result.get("reason") == "already_signed":
            return {"state": "already_signed", "group_id": target, "day": request["day"]}
        if result.get("state") == "requested":
            result["state"] = "unknown"
        return result

    async def stats(self, event):
        """Read exact account outcomes, excluding skips and never counting unknown as failure.

        Args:
            event: Current original administrator event with source authority.

        Returns:
            Total/today counts of actual acknowledged, rejected and unknown jobs.
        """
        bot_id = str(event.get_self_id() or "").strip()
        if not await self._allowed(event, {"bot_id": bot_id}):
            return {"state": "permission_denied"}
        account = json.dumps(
            ["aiocqhttp", event.get_platform_id(), bot_id],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        today = self._today()
        counts = {"acknowledged": 0, "rejected": 0, "unknown": 0}
        today_counts = {"acknowledged": 0, "rejected": 0, "unknown": 0}
        async with self.actions.database.get_db() as session:
            rows = (
                await session.execute(
                    select(
                        ExternalActionJob.state,
                        func.json_extract(ExternalActionJob.request, "$.day"),
                        func.count(),
                    )
                    .where(
                        ExternalActionJob.account == account,
                        ExternalActionJob.namespace == "group_signin",
                        ExternalActionJob.state.in_([*counts, "requested"]),
                    )
                    .group_by(
                        ExternalActionJob.state,
                        func.json_extract(ExternalActionJob.request, "$.day"),
                    )
                )
            ).all()
        for state, day, count in rows:
            state = "unknown" if state == "requested" else state
            if state in counts:
                counts[state] += int(count)
                if day == today:
                    today_counts[state] += int(count)
        if not await self._allowed(event, {"bot_id": bot_id}):
            return {"state": "permission_denied"}
        return {"state": "available", "total": counts, "today": today_counts}

    async def close(self):
        """Revoke this consumer; the original shared action owner settles effects."""
        self._closed = True
        if getattr(self.context, "companion_group_signin", None) is self:
            self.context.companion_group_signin = None
