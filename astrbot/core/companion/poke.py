"""Source-bound poke operations use the original host's shared action ledger."""

import asyncio
import json
import math
from collections.abc import Mapping

from aiocqhttp.exceptions import ActionFailed
from sqlalchemy import func, select

from astrbot import logger
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .configured_actions import ConfiguredActionInput
from .evidence import PreparedCompanionInput
from .settings import capability_enabled, configured_flag

POKE_TOOL_DEFINITIONS = (
    {
        "name": "llm_poke_user",
        "handler": "poke_user",
        "description": "Poke QQ user_id here (times capped by config); report per-poke results, don't retry unknowns.",
        "parameters": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "times": {"type": "integer"},
            },
            "required": ["user_id"],
            "additionalProperties": False,
        },
    },
)


class HostPoke:
    """Send through the actual event client without a second queue or scheduler."""

    def __init__(self, context):
        self.context = context
        self.actions = context.companion_actions
        self.hooks = context.companion_hooks
        self._closed = False

    def _settings(self, event=None):
        """Read retained current operation bounds, independently of notice listening.

        Args:
            event: Optional actual configured execution. Its timer count retains
                the original timer setting rather than the manual-command bound.

        Returns:
            Configured maximum count and interval between actual operations.

        Raises:
            ValueError: Original functional settings are absent or malformed.
        """
        configuration = getattr(self.context, "companion_configuration", {})
        settings = configuration.get("poke")
        if not isinstance(settings, Mapping):
            raise ValueError("Original poke configuration is unavailable")
        try:
            maximum = max(1, int(settings.get("poke_max_times", 5)))
            grant = (
                event.get_extra("_companion_configured_action")
                if event is not None
                else None
            )
            if (
                isinstance(grant, ConfiguredActionInput)
                and grant.namespace == "poke.timer"
                and grant.owner.is_current(event, grant)
            ):
                maximum = max(1, int(settings.get("scheduler", {}).get("times", 1)))
            interval = float(settings.get("poke_interval", 0.5))
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("Original poke operation bounds are invalid") from exc
        if not math.isfinite(interval) or interval < 0:
            raise ValueError("Original poke interval is invalid")
        return maximum, interval

    async def _allowed(self, event, request):
        """Recheck actual source, owner, account and live functional settings.

        Args:
            event: Real source-bound original OneBot event.
            request: Program-selected physical scope and exact operation ordinal.

        Returns:
            Whether this operation remains authorized by current host state.
        """
        prepared = event.get_extra("_companion_prepared")
        if (
            self._closed
            or self.actions._closed
            or getattr(self.context, "companion_actions", None) is not self.actions
            or getattr(self.context, "companion_hooks", None) is not self.hooks
            or not self.hooks.active
            or event.get_extra("_companion_hook_owner") is not self.hooks
            or not isinstance(prepared, PreparedCompanionInput)
            or not isinstance(event, AiocqhttpMessageEvent)
            or not capability_enabled(
                getattr(self.context, "companion_configuration", {}), "poke"
            )
            or str(event.get_self_id()) != request["bot_id"]
            or str(event.get_group_id() or "") != request["group_id"]
        ):
            return False
        grant = event.get_extra("_companion_configured_action")
        if grant is not None and (
            not isinstance(grant, ConfiguredActionInput)
            or not grant.owner.is_current(event, grant)
            or grant.namespace != "poke.timer"
            or grant.target_id != request.get("target_id")
            or not configured_flag(
                self.context.companion_configuration["poke"],
                "scheduler",
                "enabled",
            )
        ):
            return False
        try:
            async with self.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
        except ValueError:
            return False
        try:
            maximum, _ = self._settings(event)
        except ValueError:
            return False
        return (
            not self._closed
            and not self.actions._closed
            and getattr(self.context, "companion_actions", None) is self.actions
            and getattr(self.context, "companion_hooks", None) is self.hooks
            and self.hooks.active
            and capability_enabled(
                getattr(self.context, "companion_configuration", {}), "poke"
            )
            and request["ordinal"] < maximum
            and str(event.get_self_id()) == request["bot_id"]
            and str(event.get_group_id() or "") == request["group_id"]
        )

    async def admit(self, session, _event, _prepared, job):
        """Block target uncertainty inside the existing atomic intent transaction.

        Args:
            session: Original ledger admission transaction, with no network calls.
            _event: Already source-validated actual event.
            _prepared: Already source-validated immutable input.
            job: New exact operation intent, not yet committed.

        Returns:
            A known not-submitted result when an earlier target operation is
            unresolved, or None. Changing count/ordinal cannot evade this check.
        """
        request = json.loads(job.request)
        existing = await session.scalar(
            select(ExternalActionJob.job_id)
            .where(
                ExternalActionJob.account == job.account,
                ExternalActionJob.namespace == "poke",
                ExternalActionJob.state.in_(["requested", "unknown"]),
                func.json_extract(ExternalActionJob.request, "$.group_id")
                == request["group_id"],
                func.json_extract(ExternalActionJob.request, "$.target_id")
                == request["target_id"],
            )
            .limit(1)
        )
        if existing is not None:
            return {
                "state": "not_submitted",
                "reason": "unresolved_poke",
                "retry_allowed": False,
            }
        return None

    async def settle(self, _session, _job, _receipt):
        """Leave actual outcomes to the shared ledger; poke has no charged quota."""

    async def send(self, event, user_id, *, times=1):
        """Execute each explicitly requested poke once and report actual outcomes.

        Args:
            event: Current native tool or explicitly prepared command event.
            user_id: Exact requested QQ ID, never a nickname-derived guess.
            times: Requested count bounded by the retained current configuration.

        Returns:
            Aggregate state and per-operation protocol receipts.
        """
        target = str(user_id).strip() if isinstance(user_id, (str, int)) else ""
        if (
            isinstance(user_id, bool)
            or not target
            or not target.isascii()
            or not target.isdigit()
            or int(target) <= 0
        ):
            return {"state": "invalid_arguments"}
        if type(times) is not int or times < 1:
            return {"state": "invalid_arguments"}
        try:
            maximum, _interval = self._settings(event)
        except ValueError:
            return {"state": "permission_denied"}
        count = min(times, maximum)
        prepared = event.get_extra("_companion_prepared")
        if not isinstance(prepared, PreparedCompanionInput):
            return {"state": "permission_denied"}
        bot_id = str(event.get_self_id() or "").strip()
        group_id = str(event.get_group_id() or "").strip()
        result = {
            "state": "acknowledged",
            "target_id": target,
            "requested": count,
            "confirmed": 0,
            "recipient_delivery_confirmed": False,
            "operations": [],
        }
        for ordinal in range(count):
            operation = {
                "bot_id": bot_id,
                "group_id": group_id,
                "target_id": target,
                "ordinal": ordinal,
            }
            if ordinal > 0:
                try:
                    _maximum, interval = self._settings(event)
                except ValueError:
                    return {
                        **result,
                        "state": "permission_denied",
                    }
                if interval > 0:
                    await asyncio.sleep(interval)
            if not await self._allowed(event, operation):
                return {
                    **result,
                    "state": "permission_denied"
                    if not result["operations"]
                    else "partial",
                }

            async def perform(op=operation):
                guard = event.get_extra("_platform_send_guard")
                platform = getattr(self.context, "platform_state", None)
                try:
                    if callable(guard):
                        await guard()
                    elif platform is not None:
                        await platform.before_send(event)
                except Exception:
                    return {
                        "state": "not_submitted",
                        "reason": "send_guard_unavailable",
                    }
                if not await self._allowed(event, op):
                    return {"state": "not_submitted", "reason": "permission_changed"}
                try:
                    if op["group_id"]:
                        await event.bot.group_poke(
                            group_id=int(op["group_id"]),
                            user_id=int(op["target_id"]),
                            self_id=op["bot_id"],
                        )
                    else:
                        await event.bot.friend_poke(
                            user_id=int(op["target_id"]),
                            self_id=op["bot_id"],
                        )
                except ActionFailed as exc:
                    return {
                        "state": "rejected",
                        "reason": "protocol_rejected",
                        "retcode": getattr(exc, "info", {}).get("retcode")
                        if isinstance(getattr(exc, "info", None), Mapping)
                        else None,
                    }
                except Exception:
                    return {"state": "unknown", "retry_allowed": False}
                return {
                    "state": "acknowledged",
                    "protocol_accepted": True,
                    "recipient_delivery_confirmed": False,
                }

            receipt = await self.actions.run(
                event,
                prepared,
                "poke",
                operation,
                perform,
                authorize=self._allowed,
                accounting=self,
            )
            if receipt["state"] == "permission_denied":
                return {
                    **result,
                    "state": "permission_denied"
                    if not result["operations"]
                    else "partial",
                }
            result["operations"].append(receipt)
            if receipt["state"] == "acknowledged":
                result["confirmed"] += 1
            else:
                result["state"] = (
                    "unknown"
                    if receipt["state"] in {"unknown", "requested"}
                    else "partial"
                    if result["confirmed"]
                    else receipt["state"]
                )
                break
        if result["confirmed"] > 0 and not event.get_group_id():
            try:
                soul = getattr(self.context, "companion_soul", None)
                if soul is not None:
                    from .soul import resolve_soul_persona_id
                    from .soul.service import verified_owner_turn_domain

                    pid = resolve_soul_persona_id(self.context, event=event)
                    if verified_owner_turn_domain(self.context, persona_id=pid, event=event) is not None:
                        msg_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or target)
                        await soul.apply_vitality_event(
                            pid,
                            f"poke:{msg_id}",
                            "poke",
                            {"warmth": 0.02, "pout_level": -0.02},
                        )
                        notify = getattr(self.hooks, "notify_owner_living_changed", None)
                        if callable(notify):
                            notify(pid, section="soul")
            except Exception as exc:
                logger.warning("Outgoing poke vitality update failed (%s)", type(exc).__name__)
        return result

    async def close(self):
        """Revoke this wrapper; the original shared action owner drains effects."""
        self._closed = True
