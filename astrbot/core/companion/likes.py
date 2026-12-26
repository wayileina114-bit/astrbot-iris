"""Profile likes use original sources, physical accounts and shared action claims."""

import copy
import json
from collections.abc import Mapping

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

LIKE_TOOL_DEFINITIONS = (
    {
        "name": "like_qq_profile",
        "handler": "like_profile",
        "description": "Like QQ profile (default 'self'/'me'/'我'=current speaker, or numeric QQ ID); report confirmed count, never assume unknowns.",
        "parameters": {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "additionalProperties": False,
        },
    },
)


class HostLikes:
    """Retain five ten-like operations without another loop or protocol client."""

    def __init__(self, context):
        if getattr(context, "companion_likes", None) is not None:
            raise ValueError("Another profile-like owner is still attached")
        self.context, self.actions = context, context.companion_actions
        self.hooks = context.companion_hooks
        self._closed = False
        context.companion_likes = self

    async def _allowed(self, event, request):
        """Check current source and retained whitelist before each external effect.

        Args:
            event: Source-bound actual OneBot event, never model-selected scope.
            request: Physical bot, exact target and operation ordinal.

        Returns:
            Whether the current host and configuration still own this operation.
        """
        prepared = event.get_extra("_companion_prepared")
        if (
            self._closed
            or self.actions._closed
            or getattr(self.context, "companion_likes", None) is not self
            or getattr(self.context, "companion_actions", None) is not self.actions
            or getattr(self.context, "companion_hooks", None) is not self.hooks
            or not self.hooks.active
            or not isinstance(event, AiocqhttpMessageEvent)
            or not isinstance(prepared, PreparedCompanionInput)
            or event.get_extra("_companion_hook_owner") is not self.hooks
            or str(event.get_self_id()) != request["bot_id"]
        ):
            return False
        configuration = getattr(self.context, "companion_configuration", {})
        settings = configuration.get("likes")
        if not isinstance(settings, Mapping) or not capability_enabled(
            configuration, "likes"
        ):
            return False
        whitelist = settings.get("white_list_groups", [])
        configured = event.get_extra("_companion_configured_action")
        if configured is not None and (
            not isinstance(configured, ConfiguredActionInput)
            or not configured.owner.is_current(event, configured)
            or configured.namespace != "likes.daily"
            or configured.target_id != request.get("target_id")
            or configured.target_id
            not in {
                str(item).lstrip("0") for item in settings.get("subscribed_users", [])
            }
        ):
            return False
        if not isinstance(whitelist, list):
            raise ValueError("Original profile-like whitelist is invalid")
        if (
            event.get_group_id()
            and whitelist
            and str(event.get_group_id()) not in {str(group) for group in whitelist}
        ):
            return False
        try:
            async with self.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
        except ValueError:
            return False
        current = self.context.companion_configuration
        whitelist = current.get("likes", {}).get("white_list_groups", [])
        return (
            not self._closed
            and self.hooks.active
            and self.context.companion_likes is self
            and self.context.companion_actions is self.actions
            and self.context.companion_hooks is self.hooks
            and capability_enabled(current, "likes")
            and (configured is None or configured.owner.is_current(event, configured))
            and (
                not event.get_group_id()
                or not whitelist
                or str(event.get_group_id()) in {str(group) for group in whitelist}
            )
            and str(event.get_self_id()) == request["bot_id"]
        )

    async def admit(self, session, _event, _prepared, job):
        """Block a target with any unresolved ordinal in the shared transaction.

        Args:
            session: Original action admission transaction; no network work.
            _event: Already validated host event.
            _prepared: Current immutable input sources.
            job: Exact ten-like operation about to be committed.

        Returns:
            Known non-submission for an unresolved same-account target, or None.
        """
        request = json.loads(job.request)
        unresolved = (
            await session.execute(
                select(ExternalActionJob.job_id)
                .where(
                    ExternalActionJob.account == job.account,
                    ExternalActionJob.namespace == "like",
                    ExternalActionJob.state.in_(["requested", "unknown"]),
                    func.json_extract(ExternalActionJob.request, "$.target_id")
                    == request["target_id"],
                )
                .limit(1)
            )
        ).first()
        if unresolved is not None:
            return {
                "state": "not_submitted",
                "reason": "unresolved_like",
                "retry_allowed": False,
            }
        return None

    async def settle(self, _session, _job, _receipt):
        """Retain the shared durable receipt without another progress store."""

    async def send(self, event, target):
        """Execute the original five ten-like attempts for one explicit intention.

        Args:
            event: Actual admitted tool or command event and its existing client.
            target: Whole numeric QQ account; no nickname-based identity inference.

        Returns:
            Confirmed count and per-operation actual receipts. Missing ACKs stop
            subsequent ordinals and never become reported full success.
        """
        target = str(target or "self").strip()
        if target.lower() in {"", "self", "me", "我", "自己", "我自己"}:
            prepared = event.get_extra("_companion_prepared")
            if not isinstance(prepared, PreparedCompanionInput):
                return {"state": "permission_denied"}
            current = next(
                (
                    source
                    for source in prepared.sources
                    if source.message_id == prepared.current_id
                ),
                None,
            )
            if current is None:
                return {"state": "invalid_arguments"}
            target = current.sender_id
        if not target.isascii() or not target.isdigit() or int(target) <= 0:
            return {"state": "invalid_arguments"}
        target = str(int(target))
        prepared = event.get_extra("_companion_prepared")
        likes_config = getattr(self.context, "companion_configuration", {}).get("likes", {})
        if not isinstance(likes_config, Mapping):
            likes_config = {}
        svip = likes_config.get("svip_enabled", likes_config.get("svip", False)) is True
        requested = likes_config.get("daily_target_likes", 50 if svip else 10)
        if type(requested) is not int or requested <= 0:
            requested = 50 if svip else 10
        result = {
            "state": "acknowledged",
            "requested": requested,
            "daily_target_likes": requested,
            "confirmed": 0,
            "operations": [],
            "recipient_delivery_confirmed": False,
        }
        total_batches = (requested + 9) // 10
        for ordinal in range(total_batches):
            batch_times = min(10, requested - ordinal * 10)
            request = {
                "bot_id": str(event.get_self_id()),
                "target_id": target,
                "ordinal": ordinal,
            }
            if not await self._allowed(event, request):
                return {"state": "permission_denied"}

            async def perform(batch_times=batch_times, request=request):
                guard = event.get_extra("_platform_send_guard")
                if callable(guard):
                    try:
                        await guard()
                    except PlatformSendBlocked:
                        return {
                            "state": "not_submitted",
                            "reason": "platform_send_blocked",
                        }
                    except ValueError:
                        return {
                            "state": "not_submitted",
                            "reason": "permission_changed",
                        }
                if not await self._allowed(event, request):
                    return {"state": "not_submitted", "reason": "permission_changed"}
                try:
                    await event.bot.send_like(
                        user_id=int(target), times=batch_times, self_id=request["bot_id"]
                    )
                except ActionFailed as exc:
                    info = getattr(exc, "result", None)
                    if not isinstance(info, Mapping):
                        info = getattr(exc, "info", None)
                    info = info if isinstance(info, Mapping) else {}
                    quota = any(
                        isinstance(info.get(field), str)
                        and "点赞" in info[field]
                        and "上限" in info[field]
                        for field in ("message", "wording", "msg")
                    )
                    code = info.get("retcode")
                    reason = "profile_like_quota" if quota else "protocol_rejected"
                    logger.warning(
                        "HostLikes send_like failed (ActionFailed, retcode=%s, reason=%s)",
                        code if type(code) is int else "unknown",
                        reason,
                    )
                    return {
                        "state": "rejected",
                        "reason": reason,
                        "retcode": code if type(code) is int else None,
                    }
                return {
                    "state": "acknowledged",
                    "protocol_accepted": True,
                    "recipient_delivery_confirmed": False,
                }

            receipt = await self.actions.run(
                event,
                prepared,
                "like",
                request,
                perform,
                authorize=self._allowed,
                accounting=self,
            )
            if receipt["state"] == "permission_denied":
                return {"state": "permission_denied"}
            result["operations"].append(receipt)
            if receipt["state"] != "acknowledged":
                result["state"] = (
                    "unknown"
                    if receipt["state"] in {"unknown", "requested"}
                    else "partial"
                    if result["confirmed"]
                    else receipt["state"]
                )
                result["retry_allowed"] = False
                break
            result["confirmed"] += batch_times
        return result

    async def close(self):
        """Revoke this wrapper; shared actions drain actual protocol submissions."""
        self._closed = True
        if getattr(self.context, "companion_likes", None) is self:
            self.context.companion_likes = None

    async def subscription(self, event, operation):
        """Read or atomically change the actual speaker's retained subscription.

        Args:
            event: Original explicit command after source/persona admission.
            operation: Program-selected subscribe, unsubscribe or list command.

        Returns:
            Confirmed configuration outcome. Disk conflicts never mutate memory
            or silently replace a later external edit. No network work occurs.
        """
        configuration = getattr(self.context, "companion_configuration", None)
        prepared = event.get_extra("_companion_prepared")
        if (
            self._closed
            or self.context.companion_likes is not self
            or not self.hooks.active
            or self.context.companion_hooks is not self.hooks
            or event.get_extra("_companion_hook_owner") is not self.hooks
            or not isinstance(prepared, PreparedCompanionInput)
            or not isinstance(configuration, Mapping)
            or not capability_enabled(configuration, "likes")
        ):
            return {"state": "permission_denied"}
        try:
            async with self.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
        except ValueError:
            return {"state": "permission_denied"}
        current = next(
            (
                source
                for source in prepared.sources
                if source.message_id == prepared.current_id
            ),
            None,
        )
        if (
            current is None
            or event.get_extra("_companion_configured_action") is not None
        ):
            return {"state": "permission_denied"}
        original = copy.deepcopy(configuration["likes"])
        members = original.get("subscribed_users", [])
        if not isinstance(members, list) or any(
            not isinstance(item, str) for item in members
        ):
            raise ValueError("Original subscription settings are invalid")
        if operation == "list":
            return {"state": "available", "subscribed_users": list(members)}
        if operation not in {"subscribe", "unsubscribe"}:
            return {"state": "invalid_arguments"}
        identity = current.sender_id
        if not identity.isascii() or not identity.isdigit() or int(identity) <= 0:
            return {"state": "invalid_arguments"}
        if operation == "subscribe" and identity in members:
            return {"state": "already_subscribed"}
        if operation == "unsubscribe" and identity not in members:
            return {"state": "not_subscribed"}
        candidate = copy.deepcopy(original)
        candidate["subscribed_users"] = (
            [*members, identity]
            if operation == "subscribe"
            else [item for item in members if item != identity]
        )
        edit = getattr(configuration, "compare_update_fields_async", None)
        if not callable(edit):
            return {"state": "configuration_unavailable"}
        committed = await edit(
            {"likes": candidate},
            expected={"likes": original},
            guard=lambda: (
                not self._closed
                and self.hooks.active
                and self.context.companion_configuration is configuration
                and self.context.companion_likes is self
                and capability_enabled(configuration, "likes")
            ),
        )
        return {
            "state": ("subscribed" if operation == "subscribe" else "unsubscribed")
            if committed
            else "configuration_conflict"
        }
