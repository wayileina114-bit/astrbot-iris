"""Resolve a technical wake through the original host account and session settings."""

import json
import math
import time
import uuid
from datetime import UTC, datetime

from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)


class WakeTargetUnavailable(ValueError):
    """No currently verified original-host route exists for this exact intention."""


async def resolve_wake_target(context, definition):
    """Resolve a stored native definition without inventing a human statement.

    Args:
        context: Original AstrBot Context, platform instances and persona selection.
        definition: Runtime-owned stored domain and original UMO/actor routing fields.

    Returns:
        An ordinary host transport event explicitly marked as an internal trigger.
        It has no message components, raw user source, user words or platform message ID.

    Raises:
        WakeTargetUnavailable: The route, actual login or current selected persona
            disagrees with the original intention before any model request is made.
    """
    configured_def = definition.get("_configured_action")
    if configured_def is not None:
        try:
            family, instance, bot, persona, kind, target = json.loads(
                definition["domain"]
            )
            configured = getattr(context, "companion_configured_actions", None)
            intent_id = definition.get("intent_id")
            revision = definition.get("definition_revision")
            due_at = definition.get("due_at")
            if (
                family != "aiocqhttp"
                or configured is None
                or not isinstance(configured_def, dict)
                or not isinstance(configured_def.get("namespace"), str)
                or not isinstance(intent_id, str)
                or not intent_id
                or type(revision) is not int
                or revision < 1
                or type(due_at) not in {int, float}
                or not math.isfinite(due_at)
                or kind
                not in {
                    MessageType.FRIEND_MESSAGE.value,
                    MessageType.GROUP_MESSAGE.value,
                }
            ):
                raise ValueError("Invalid configured wake definition")
            expected_group = target if kind == MessageType.GROUP_MESSAGE.value else ""
            if (
                configured_def.get("group_id", "") != expected_group
                or configured_def.get("target_id") != target
            ):
                raise ValueError("Configured wake route disagrees with domain")
            event = await configured.prepare(
                configured_def["namespace"],
                occurrence_id=f"{intent_id}:{revision}",
                scheduled_for=datetime.fromtimestamp(float(due_at), UTC),
                platform_id=instance,
                bot_id=bot,
                group_id=expected_group,
                target_id=target,
            )
            if (
                event.get_extra("_trace_persona_id") != persona
                or context.companion.domain(event) != definition["domain"]
            ):
                raise ValueError("Configured wake persona or domain changed")
            event.set_extra("companion_target_verified", True)
            return event
        except Exception as exc:
            raise WakeTargetUnavailable(
                "Configured host wake target is unavailable"
            ) from exc
    try:
        family, instance, bot, persona, kind, target = json.loads(definition["domain"])
        actor = definition["origin_actor_id"]
        session = MessageSession.from_str(definition["origin_umo"])
        if (
            family != "aiocqhttp"
            or not all(
                isinstance(item, str) and item
                for item in (instance, bot, persona, target, actor)
            )
            or not bot.isdecimal()
            or not target.isdecimal()
            or not actor.isdecimal()
            or session.platform_id != instance
            or session.message_type.value != kind
            or kind
            not in {MessageType.FRIEND_MESSAGE.value, MessageType.GROUP_MESSAGE.value}
        ):
            raise ValueError("Invalid exact native route")
        group = kind == MessageType.GROUP_MESSAGE.value
        allowed_sessions = {target, actor + "_" + target} if group else {target}
        if session.session_id not in allowed_sessions or (
            not group and actor != target
        ):
            raise ValueError(
                "The original routed session conflicts with the physical target"
            )
        platform = context.get_platform_inst(instance)
        if (
            platform is None
            or platform.meta().id != instance
            or platform.meta().name != family
        ):
            raise ValueError("Original platform instance is unavailable")
        login = await platform.bot.call_action("get_login_info", self_id=int(bot))
        if not isinstance(login, dict) or str(login.get("user_id")) != bot:
            raise ValueError("Actual platform account is unavailable")
        current_id = await context.conversation_manager.get_curr_conversation_id(
            str(session)
        )
        conversation = (
            await context.conversation_manager.get_conversation(
                str(session), current_id, include_history=False
            )
            if current_id
            else None
        )
        cfg = context.get_config(str(session))
        (
            selected,
            _value,
            _forced,
            _special,
        ) = await context.persona_manager.resolve_selected_persona(
            umo=str(session),
            conversation_persona_id=getattr(conversation, "persona_id", None),
            platform_name=family,
            provider_settings=cfg.get("provider_settings", {}),
        )
        if selected != persona:
            raise ValueError("Current host-selected persona differs from the intention")
    except Exception as exc:
        raise WakeTargetUnavailable("Original host wake target is unavailable") from exc
    message = AstrBotMessage()
    message.type = session.message_type
    message.self_id = bot
    message.sender = MessageMember(user_id=actor, nickname="")
    message.group_id = target if group else ""
    message.session_id = session.session_id
    message.message_id = "technical-wake:" + uuid.uuid4().hex
    message.message_str = ""
    message.message = []
    message.timestamp = time.time()
    message.raw_message = {
        "post_type": "internal",
        "trigger": "companion_intention",
        "self_id": bot,
        "group_id": message.group_id,
    }
    event = AiocqhttpMessageEvent.for_platform(platform, message)
    event.set_extra("_trace_persona_id", selected)
    event.set_extra("companion_target_verified", True)
    return event
