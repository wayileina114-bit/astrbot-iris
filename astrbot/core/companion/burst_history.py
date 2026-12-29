"""One-use local JSON preparation during an already admitted private wait."""

import asyncio
import atexit
import json
import sqlite3
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass

from sqlalchemy import Text, cast, func, select

from astrbot.core.db.po import ConversationV2
from astrbot.core.utils.turn_timing import get_turn_timing

from .participation import DirectAdmission

_MIN_PREPARSE_BYTES = 16384
_MAX_PREPARSE_BYTES = 4 * 1024 * 1024
_MAX_INFLIGHT_PARSES = 2
_PARSE_EXECUTOR_LOCK = threading.Lock()
_PARSE_EXECUTOR: ThreadPoolExecutor | None = None
_INFLIGHT_PARSE_COUNT = 0


def _submit_parse_task(func, *args):
    global _PARSE_EXECUTOR, _INFLIGHT_PARSE_COUNT
    # Cancel the caller's future immediately, but keep the physical queue slot
    # until the worker actually discards its arguments.
    result = Future()

    def _run():
        if result.set_running_or_notify_cancel():
            return func(*args)
        return None

    with _PARSE_EXECUTOR_LOCK:
        if _INFLIGHT_PARSE_COUNT >= _MAX_INFLIGHT_PARSES:
            return None
        if _PARSE_EXECUTOR is None:
            _PARSE_EXECUTOR = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="burst-history-parse",
            )
        _INFLIGHT_PARSE_COUNT += 1
        try:
            cf_fut = _PARSE_EXECUTOR.submit(_run)
        except BaseException:
            _INFLIGHT_PARSE_COUNT = max(0, _INFLIGHT_PARSE_COUNT - 1)
            raise

    def _release(task) -> None:
        global _INFLIGHT_PARSE_COUNT
        with _PARSE_EXECUTOR_LOCK:
            _INFLIGHT_PARSE_COUNT = max(0, _INFLIGHT_PARSE_COUNT - 1)

        if task.cancelled():
            result.cancel()
        elif not result.cancelled():
            if (error := task.exception()) is not None:
                result.set_exception(error)
            else:
                result.set_result(task.result())

    cf_fut.add_done_callback(_release)
    return result


def _shutdown_parse_executor() -> None:
    global _PARSE_EXECUTOR
    with _PARSE_EXECUTOR_LOCK:
        executor = _PARSE_EXECUTOR
        _PARSE_EXECUTOR = None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


atexit.register(_shutdown_parse_executor)


async def _cancellable_to_thread(func, *args):
    """Run a pure function in a dedicated single-worker executor with immediate cancel wakeup.

    Python threads cannot be interrupted mid-call, so awaiting ``to_thread``
    directly can stall debounce completion when cancelled during a large parse.
    Using a dedicated single-worker executor prevents repeated cancelled burst
    parses from saturating the default thread pool, and queued cancelled tasks
    are skipped before running while bridging through an asyncio Future lets
    cancellation return immediately.
    """
    loop = asyncio.get_running_loop()
    cf_fut = _submit_parse_task(func, *args)
    if cf_fut is None:
        return None
    waiter = loop.create_future()

    def _deliver() -> None:
        if waiter.done():
            return
        if cf_fut.cancelled():
            waiter.cancel()
            return
        exc = cf_fut.exception()
        if exc is not None:
            waiter.set_exception(exc)
        else:
            waiter.set_result(cf_fut.result())

    def _on_done(_fut) -> None:
        if waiter.done() or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(_deliver)
        except RuntimeError:
            pass

    cf_fut.add_done_callback(_on_done)
    try:
        return await waiter
    except asyncio.CancelledError:
        cf_fut.cancel()
        if waiter.done() and not waiter.cancelled():
            waiter.exception()
        elif not waiter.done():
            waiter.cancel()
        raise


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
    # Skip tiny and pathological histories. Never create a session selection,
    # fetch a URL, project a message, or warm an authorization decision.
    async with db.get_db() as session:
        raw = await session.scalar(
            select(cast(ConversationV2.content, Text)).where(
                ConversationV2.user_id == origin,
                ConversationV2.conversation_id == cid,
                ConversationV2.platform_id == platform,
                ConversationV2.persona_id == persona,
                func.octet_length(ConversationV2.content).between(
                    _MIN_PREPARSE_BYTES, _MAX_PREPARSE_BYTES
                ),
            )
        )
    if type(raw) is not str or _selection(event, context) != selection:
        return None
    parsed = await _cancellable_to_thread(json.loads, raw)
    if _selection(event, context) != selection:
        return None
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
