import json

from astrbot import logger
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.entities import ProviderRequest


async def persist_agent_history(
    conversation_manager: ConversationManager,
    *,
    event: AstrMessageEvent,
    req: ProviderRequest,
    summary_note: str,
) -> bool:
    """Persist agent interaction into conversation history."""
    if not req or not req.conversation:
        return False

    import uuid

    turn_key = event.get_extra("_history_turn_key") if hasattr(event, "get_extra") else None
    if not isinstance(turn_key, str) or not turn_key:
        msg_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        turn_key = f"agent:{msg_id}" if isinstance(msg_id, str) and msg_id else f"agent:{uuid.uuid4().hex}"
        if hasattr(event, "set_extra"):
            event.set_extra("_history_turn_key", turn_key)

    delta = [
        {
            "role": "user",
            "content": "Output your last task result below.",
            "_turn_segment_id": f"{turn_key}:0",
        },
        {
            "role": "assistant",
            "content": summary_note,
            "_turn_segment_id": f"{turn_key}:1",
        },
    ]
    expected_persona = getattr(req.conversation, "persona_id", None)
    expected_persona_id = (
        str(expected_persona)
        if isinstance(expected_persona, str) and expected_persona
        else None
    )
    has_atomic_append = (
        callable(getattr(type(conversation_manager), "append_conversation_messages", None))
        or (
            isinstance(getattr(conversation_manager, "__dict__", None), dict)
            and callable(conversation_manager.__dict__.get("append_conversation_messages"))
        )
    )
    if has_atomic_append:
        ok = await conversation_manager.append_conversation_messages(
            event.unified_msg_origin,
            req.conversation.cid,
            delta,
            expected_persona_id=expected_persona_id,
        )
        if not ok:
            logger.warning(
                "Skipped agent history append because conversation target no longer matches (cid=%s)",
                req.conversation.cid,
            )
        return bool(ok)
    history = []
    try:
        history = json.loads(req.conversation.history or "[]")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to parse conversation history: %s", exc)
    history.extend(delta)
    await conversation_manager.update_conversation(
        event.unified_msg_origin,
        req.conversation.cid,
        history=history,
    )
    return True
