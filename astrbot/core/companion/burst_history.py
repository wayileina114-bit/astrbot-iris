"""One-use local JSON preparation during an already admitted private wait."""

import asyncio
import json
import sqlite3
from dataclasses import dataclass

from sqlalchemy import Text, cast, func, select

from astrbot.core.db.po import ConversationV2
from astrbot.core.utils.turn_timing import get_turn_timing

from .participation import DirectAdmission


def _selection(event, context):
    """Return only a current, resident private selection without loading preferences."""
    from .soul.service import _turn_scope_epoch, verified_owner_turn_domain

    admission = event.get_extra("_companion_direct_admission")
    turn = event.get_extra("_companion_turn_ctx")
    if (
        not isinstance(admission, DirectAdmission)
        or turn is None
        or turn.invalidated
        or turn.context_id != id(context)
        or turn.viewer_kind != "owner_private"
        or not turn.owner_domain
        or turn.scope != admission.scope
        or turn.scope_epoch != _turn_scope_epoch(context, turn.scope)
        or verified_owner_turn_domain(context, persona_id=turn.persona_id, event=event)
        != turn.owner_domain
        or admission.owner is not context.companion_hooks
        or not admission.owner.active
        or admission.origin != event.unified_msg_origin
        or admission.actor_id != event.get_sender_id()
        or admission.source_id != str(event.message_obj.message_id)
        or admission.scope != context.sources._scope(event)
        or turn.auth_generation != getattr(context, "companion_auth_generation", 0)
        or event.get_extra("_trace_persona_id") != turn.trace_persona_id
        or event.get_extra("provider_request") is not None
        or event.get_extra("_companion_group_pending_inputs")
        or event.get_group_id()
        or event.is_stopped()
    ):
        return None
    manager = context.conversation_manager
    cid = manager.session_conversations.get(admission.origin)
    if not cid or (turn.conversation_id and turn.conversation_id != cid):
        return None
    return (
        id(turn),
        id(admission),
        admission.revision,
        id(manager),
        id(manager.db),
        manager.session_generation(admission.origin),
        turn.owner_domain,
        admission.scope,
        admission.origin,
        cid,
        event.get_platform_id(),
        turn.persona_id,
    )


@dataclass(slots=True, repr=False)
class _HistoryPreview:
    selection: tuple
    raw: str
    parsed: list | None

    def consume(self, event, context, conversation):
        """Transfer the parse once, only for the identical freshly read bytes."""
        parsed, self.parsed = self.parsed, None
        try:
            if (
                parsed is not None
                and _selection(event, context) == self.selection
                and self.selection[-4:]
                == (
                    conversation.user_id,
                    conversation.cid,
                    conversation.platform_id,
                    conversation.persona_id,
                )
                and type(conversation.history) is str
                and conversation.history == self.raw
            ):
                return parsed
        except Exception:
            pass
        return None


async def _prepare(event, context):
    from astrbot.core.db.sqlite import SQLiteDatabase

    selection = _selection(event, context)
    if selection is None or sqlite3.sqlite_version_info < (3, 43):
        return None
    db = context.conversation_manager.db
    if type(db) is not SQLiteDatabase or db is not context.companion.database:
        return None
    origin, cid, platform, persona = selection[-4:]
    # Skip oversized and small histories. Never create a session selection,
    # fetch a URL, project a message, or warm an authorization decision.
    async with db.get_db() as session:
        raw = await session.scalar(
            select(cast(ConversationV2.content, Text)).where(
                ConversationV2.user_id == origin,
                ConversationV2.conversation_id == cid,
                ConversationV2.platform_id == platform,
                ConversationV2.persona_id == persona,
                func.octet_length(ConversationV2.content).between(16384, 262144),
            )
        )
    if type(raw) is not str or _selection(event, context) != selection:
        return None
    parsed = json.loads(raw)
    if isinstance(parsed, list):
        return _HistoryPreview(selection, raw, parsed)
    return None


async def wait_with_private_history(event, context, wait):
    """Run optional local preparation within the original debounce wait.

    Args:
        event: An already admitted event under its session lock.
        context: The original host context.
        wait: The coordinator's unchanged burst coroutine.

    Returns:
        A disposable parse if it completed before the wait, otherwise None.
    """
    # Require an explicit experiment. The extra SELECT costs more than the
    # parse on short histories, and there is no speculative network fallback.
    try:
        enabled = (
            context.companion_configuration["memory"]["retrieval_advanced"].get(
                "private_history_preparse"
            )
            is True
        )
    except (AttributeError, KeyError, TypeError):
        enabled = False
    if not enabled:
        await wait
        return None
    task = asyncio.create_task(_prepare(event, context))
    try:
        await wait
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if task.cancelled() or task.exception() is not None:
        return None
    return task.result()


def current_history(event, context, conversation, preview):
    """Always consume the freshly selected history, with identical parser semantics."""
    if isinstance(preview, _HistoryPreview):
        parsed = preview.consume(event, context, conversation)
        try:
            timing = get_turn_timing(event)
            if timing is not None:
                timing.record_counter(
                    "history_parse_hit" if parsed is not None else "history_parse_drop"
                )
        except Exception:
            pass
        if parsed is not None:
            return parsed
    return json.loads(conversation.history)
