"""Regression, equivalence, and non-blocking tests for narrowed Route A backend fixes."""

from __future__ import annotations

import asyncio
import json
import random
import sqlite3
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
from astrbot.core.companion import burst_history as burst
from astrbot.core.companion.participation import DirectAdmission
from astrbot.core.companion_reply import (
    PublicProseUnescaper,
    _scan_public_prose,
    unescape_public_prose,
)
from astrbot.core.db.po import ConversationV2
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.message.components import Plain, Reply
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import LLMResponse, ProviderRequest, TokenUsage
from astrbot.core.utils.turn_timing import begin_turn_timing, current_turn_timing

# ---------------------------------------------------------------------------
# Stage 2A: Follow-up handoff determinism & early intake close
# ---------------------------------------------------------------------------


class _DirectSendToolExecutor(BaseFunctionToolExecutor):
    @classmethod
    async def execute(cls, tool, run_context, **tool_args):
        yield None


class _NormalToolExecutor(BaseFunctionToolExecutor):
    @classmethod
    async def execute(cls, tool, run_context, **tool_args):
        yield "tool-ok"


class _DummyHooks(BaseAgentRunHooks):
    pass


class _ScriptedProvider:
    def __init__(self, responses: list[LLMResponse], *, delay_on_index: dict[int, asyncio.Event] | None = None):
        self._responses = list(responses)
        self._idx = 0
        self._delay_on_index = delay_on_index or {}
        self.provider_config = {"id": "scripted", "model": "test-model"}

    def get_model(self) -> str:
        return "test-model"

    async def text_chat(self, **kwargs) -> LLMResponse:
        idx = self._idx
        self._idx += 1
        if idx in self._delay_on_index:
            await self._delay_on_index[idx].wait()
        return self._responses[min(idx, len(self._responses) - 1)]


class _HashableRunnerEvent:
    def __init__(self, umo: str, sender: str):
        self.unified_msg_origin = umo
        self._sender = sender
        self._extras: dict = {}
        self.message_obj = SimpleNamespace(message_id="m1", raw_message={})

    def get_sender_id(self) -> str:
        return self._sender

    def get_extra(self, key=None, default=None):
        return self._extras if key is None else self._extras.get(key, default)

    def set_extra(self, key, value) -> None:
        self._extras[key] = value

    def is_stopped(self) -> bool:
        return False


def _make_runner_event(umo: str = "test:FriendMessage:route_a", sender: str = "u1"):
    return _HashableRunnerEvent(umo, sender)


@pytest.mark.asyncio
async def test_direct_send_none_tool_releases_follow_ups_without_consuming():
    """A tool returning None terminates the runner and must NOT eat pending follow-ups."""
    runner = ToolLoopAgentRunner()
    tool = FunctionTool(
        name="direct_send",
        description="sends directly",
        parameters={"type": "object", "properties": {}},
        handler=AsyncMock(),
    )
    req = ProviderRequest(
        prompt="hi",
        contexts=[{"role": "user", "content": "hi"}],
        func_tool=ToolSet([tool]),
    )
    provider = _ScriptedProvider(
        [
            LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["direct_send"],
                tools_call_args=[{}],
                tools_call_ids=["call_direct_1"],
                usage=TokenUsage(input_other=5, output=5),
            )
        ]
    )
    event = _make_runner_event()
    await runner.reset(
        provider=provider,
        request=req,
        run_context=ContextWrapper(context=SimpleNamespace(event=event, context=None)),
        tool_executor=_DirectSendToolExecutor(),
        agent_hooks=_DummyHooks(),
        streaming=False,
    )

    ticket = runner.follow_up(message_text="do not lose this message")
    assert ticket is not None

    async for _ in runner.step_until_done(max_step=3):
        pass

    assert runner.done()
    assert ticket.resolved.is_set() is True
    assert ticket.consumed is False
    # Intake must remain permanently closed after DONE.
    assert runner.follow_up(message_text="late follow up") is None


@pytest.mark.asyncio
async def test_max_step_tool_strip_releases_follow_up_before_final_llm_call():
    """When max_step removes tools, waiting follow-ups wake before the final forced LLM call."""
    release_final_llm = asyncio.Event()
    runner = ToolLoopAgentRunner()
    tool = FunctionTool(
        name="echo_tool",
        description="echo",
        parameters={"type": "object", "properties": {}},
        handler=AsyncMock(),
    )
    req = ProviderRequest(
        prompt="hi",
        contexts=[{"role": "user", "content": "hi"}],
        func_tool=ToolSet([tool]),
    )
    provider = _ScriptedProvider(
        [
            LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["echo_tool"],
                tools_call_args=[{}],
                tools_call_ids=["call_1"],
                usage=TokenUsage(input_other=5, output=5),
            ),
            LLMResponse(
                role="assistant",
                completion_text="forced final answer",
                usage=TokenUsage(input_other=5, output=5),
            ),
        ],
        delay_on_index={1: release_final_llm},
    )
    event = _make_runner_event()
    await runner.reset(
        provider=provider,
        request=req,
        run_context=ContextWrapper(context=SimpleNamespace(event=event, context=None)),
        tool_executor=_NormalToolExecutor(),
        agent_hooks=_DummyHooks(),
        streaming=False,
    )

    # First step calls echo_tool and finishes, hitting max_step=1.
    # Queue a follow-up right as step 1's tool completes (after _consume_follow_up_notice)
    # by wrapping on_tool_end.
    late_ticket_holder: list = []
    late_ticket_queued = asyncio.Event()

    class _QueueAfterToolHooks(BaseAgentRunHooks):
        async def on_tool_end(self, run_context, tool, tool_args, tool_result):
            late_ticket_holder.append(runner.follow_up(message_text="queued after tool"))
            late_ticket_queued.set()

    runner.agent_hooks = _QueueAfterToolHooks()

    async def _drive():
        async for _ in runner.step_until_done(max_step=1):
            pass

    task = asyncio.create_task(_drive())
    # Wait until the follow-up is released BEFORE release_final_llm is set!
    await asyncio.wait_for(late_ticket_queued.wait(), timeout=3.0)
    assert len(late_ticket_holder) == 1
    ticket = late_ticket_holder[0]
    assert ticket is not None

    await asyncio.wait_for(ticket.resolved.wait(), timeout=2.0)
    assert ticket.consumed is False
    # New follow-ups during the forced tool-less final step must be rejected immediately.
    assert runner.follow_up(message_text="during forced final") is None

    release_final_llm.set()
    await asyncio.wait_for(task, timeout=2.0)
    assert runner.done()


@pytest.mark.asyncio
async def test_follow_up_order_preserved_when_intake_closes_early():
    """Multiple unconsumed follow-ups released early must activate strictly in order ahead of uncaptured ev3."""
    from astrbot.core.pipeline.process_stage.follow_up import (
        finalize_follow_up_capture,
        prepare_follow_up_capture,
        register_active_runner,
        try_capture_follow_up,
        unregister_active_runner,
        wait_for_pending_follow_up_order,
    )
    from astrbot.core.utils.session_lock import session_lock_manager

    umo = "test:FriendMessage:route_a_order"
    runner = ToolLoopAgentRunner()
    req = ProviderRequest(prompt="hi", contexts=[{"role": "user", "content": "hi"}])
    event0 = _make_runner_event(umo=umo, sender="u1")
    await runner.reset(
        provider=_ScriptedProvider([]),
        request=req,
        run_context=ContextWrapper(context=SimpleNamespace(event=event0, context=None)),
        tool_executor=_NormalToolExecutor(),
        agent_hooks=_DummyHooks(),
        streaming=False,
    )
    register_active_runner(umo, runner)
    try:
        ev1 = _make_runner_event(umo=umo, sender="u1")
        ev1.get_message_str = lambda: "first"
        ev1.get_message_outline = lambda: "first"
        ev2 = _make_runner_event(umo=umo, sender="u1")
        ev2.get_message_str = lambda: "second"
        ev2.get_message_outline = lambda: "second"

        cap1 = try_capture_follow_up(ev1)
        cap2 = try_capture_follow_up(ev2)
        assert cap1 is not None and cap2 is not None
        assert cap1.order_seq < cap2.order_seq

        order: list[str] = []
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        second_entered = asyncio.Event()
        release_second = asyncio.Event()

        async def _worker(name: str, cap):
            consumed, activated = await prepare_follow_up_capture(cap)
            try:
                assert not consumed and activated
                async with session_lock_manager.acquire_lock(umo):
                    order.append(name)
                    if name == "first":
                        first_entered.set()
                        await release_first.wait()
                    elif name == "second":
                        second_entered.set()
                        await release_second.wait()
            finally:
                await finalize_follow_up_capture(
                    cap, activated=activated, consumed_marked=consumed
                )

        t1 = asyncio.create_task(_worker("first", cap1))
        t2 = asyncio.create_task(_worker("second", cap2))

        # Close intake early while runner is still registered.
        runner._close_follow_up_intake()
        await asyncio.wait_for(first_entered.wait(), timeout=2.0)
        # Second worker MUST still be blocked behind first.
        await asyncio.sleep(0.05)
        assert order == ["first"]

        # New message after intake closed is uncaptured, so it MUST wait on FIFO slot
        # before acquiring session_lock (cannot overtake released cap1/cap2).
        ev3 = _make_runner_event(umo=umo, sender="u1")
        ev3.get_message_str = lambda: "third"
        ev3.get_message_outline = lambda: "third"
        assert try_capture_follow_up(ev3) is None

        async def _uncaptured_third():
            await wait_for_pending_follow_up_order(umo)
            async with session_lock_manager.acquire_lock(umo):
                order.append("third")

        async def _cancelled_waiter():
            await wait_for_pending_follow_up_order(umo)

        t_cancel = asyncio.create_task(_cancelled_waiter())
        t3 = asyncio.create_task(_uncaptured_third())
        await asyncio.sleep(0.03)
        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(t_cancel, timeout=2.0)
        assert order == ["first"]

        release_first.set()
        await asyncio.wait_for(second_entered.wait(), timeout=2.0)
        assert order == ["first", "second"]

        release_second.set()
        await asyncio.wait_for(asyncio.gather(t1, t2, t3), timeout=2.0)
        assert order == ["first", "second", "third"]

        # Fast-path O(1) return when no active order slots remain.
        await asyncio.wait_for(wait_for_pending_follow_up_order(umo), timeout=1.0)
    finally:
        unregister_active_runner(umo, runner)


# ---------------------------------------------------------------------------
# Stage 2D: PublicProseUnescaper incremental equivalence & linear scaling
# ---------------------------------------------------------------------------


_UNESCAPER_CORPUS = [
    "",
    "plain text without escapes",
    r"hello\nworld\r\nagain\n\nparagraph",
    r"中文测试\n换行\r\n再换行，还有表情🐱\n\n结束",
    "```python\nprint('a\\nb')\n```\noutside\\nprose",
    "   ~~~bash\necho 'x\\ny'\n   ~~~\npost\\nline",
    "```py\nunclosed fence with\\nliteral",
    "inline `code\\nwith\\nescape` then prose\\nbreak and ``double `\\n` tick``",
    r"display math $$a \n b$$ and inline $x \n y$ and $10 price \n next",
    r"ams \nLeftarrow \nRightarrow \nLeftrightarrow \nVDash \nVdash and \nNext",
    r"win path C:\new\test\node and foo\bar\n_baz and real\nbreak",
    r"double backslash \\n and \\r\n and \\\n and trailing \\",
    r"mixed\n```js\nconst s = 'a\\nb';\n```\n$a+b$\n\n$$c\\nd$$\nend\\n",
    "line1\\n```code\nraw\\nline\n```\nline2\\n`inline\\n`\\nline3",
]


def _oracle_chunk_outputs(sample: str, chunks: list[str]) -> tuple[list[str], str]:
    raw = ""
    emitted = ""
    step_pieces: list[str] = []
    for delta in chunks:
        if not delta:
            step_pieces.append("")
            continue
        raw += delta
        cur = _scan_public_prose(raw, final=False)
        step_pieces.append(cur[len(emitted) :])
        emitted = cur
    final_cur = _scan_public_prose(raw, final=True)
    tail = final_cur[len(emitted) :]
    return step_pieces, tail


@pytest.mark.parametrize("sample", _UNESCAPER_CORPUS)
@pytest.mark.parametrize("step_size", [1, 2, 3, 7])
def test_public_prose_unescaper_exact_chunk_equivalence(sample: str, step_size: int):
    """Incremental unescaper must match full-rescan oracle on EVERY chunk boundary."""
    chunks = [sample[i : i + step_size] for i in range(0, len(sample), step_size)] or [""]
    expected_steps, expected_tail = _oracle_chunk_outputs(sample, chunks)

    u = PublicProseUnescaper()
    actual_steps = [u.feed(c) for c in chunks]
    actual_tail = u.finish()
    # Second finish() must be idempotent.
    assert u.finish() == ""

    assert actual_steps == expected_steps
    assert actual_tail == expected_tail
    assert "".join(actual_steps) + actual_tail == unescape_public_prose(sample)


def test_public_prose_unescaper_random_splits_and_linear_performance():
    rng = random.Random(20261229)
    combined = "\n".join(_UNESCAPER_CORPUS)
    for _ in range(15):
        chunks = []
        pos = 0
        while pos < len(combined):
            k = rng.randint(1, 9)
            chunks.append(combined[pos : pos + k])
            pos += k
        expected_steps, expected_tail = _oracle_chunk_outputs(combined, chunks)
        u = PublicProseUnescaper()
        actual_steps = [u.feed(c) for c in chunks]
        actual_tail = u.finish()
        assert actual_steps == expected_steps
        assert actual_tail == expected_tail

    # Linear-time scaling check: 4,000 chars fed 1 char at a time must stay fast.
    long_text = (
        "这是一段包含换行\\n和行内代码 `x\\ny` 与公式 $a+b$ 的流式回复。\\n" * 40
        + "```python\n"
        + "x = 'literal\\ninside_fence'\n" * 30
        + "```\n"
        + "收尾段落\\n结束。" * 30
    )
    t0 = time.perf_counter()
    u = PublicProseUnescaper()
    out = [u.feed(ch) for ch in long_text]
    out.append(u.finish())
    elapsed = time.perf_counter() - t0
    assert "".join(out) == unescape_public_prose(long_text)
    assert elapsed < 0.5, f"Incremental unescaper too slow ({elapsed:.3f}s)"


# ---------------------------------------------------------------------------
# Stage 2B: burst_history large payload (>256 KiB) & off-loop json.loads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_burst_history_preparses_large_conversation_off_loop(tmp_path):
    if sqlite3.sqlite_version_info < (3, 43):
        pytest.skip("SQLite lacks octet_length")
    db = SQLiteDatabase(str(tmp_path / "burst_large.db"))
    manager = SimpleNamespace(
        db=db, session_conversations={"umo": "cid"}, session_generation=lambda _: 1
    )
    hooks = SimpleNamespace(active=True)
    ctx = SimpleNamespace(
        companion_hooks=hooks,
        companion_configuration={
            "memory": {"retrieval_advanced": {"private_history_preparse": True}}
        },
        conversation_manager=manager,
        companion=SimpleNamespace(database=db),
        sources=SimpleNamespace(_scope=lambda _: "window"),
    )
    domain = json.dumps(
        ["aiocqhttp", "plat", "self", "persona", "FriendMessage", "owner"]
    )
    ctx.companion.journal = SimpleNamespace(
        is_diary_owner=lambda _: True,
        authority=SimpleNamespace(domain=lambda _: domain),
    )
    turn = SimpleNamespace(
        invalidated=False,
        context_id=id(ctx),
        viewer_kind="owner_private",
        owner_domain=domain,
        scope="window",
        scope_epoch=0,
        auth_generation=0,
        trace_persona_id="persona",
        persona_id="persona",
        conversation_id="cid",
    )
    extras = {
        "_companion_turn_ctx": turn,
        "_trace_persona_id": "persona",
        "_companion_direct_admission": DirectAdmission(
            hooks, "window", "umo", "msg", "rev", "owner", object()
        ),
    }
    event = SimpleNamespace(
        get_extra=extras.get,
        unified_msg_origin="umo",
        get_sender_id=lambda: "owner",
        message_obj=SimpleNamespace(
            message_id="msg",
            raw_message={
                "user_id": "owner",
                "self_id": "self",
                "sub_type": "friend",
                "message_type": "private",
                "post_type": "message",
            },
        ),
        get_group_id=lambda: "",
        get_self_id=lambda: "self",
        get_message_type=lambda: MessageType.FRIEND_MESSAGE,
        get_platform_id=lambda: "plat",
        is_stopped=lambda: False,
    )
    main_thread = threading.get_ident()
    parse_threads: list[int] = []
    real_loads = json.loads

    def _spy_loads(s, *args, **kwargs):
        if isinstance(s, str) and len(s) > 262144:
            parse_threads.append(threading.get_ident())
        return real_loads(s, *args, **kwargs)

    try:
        # > 300 KiB payload (previously skipped by the 256 KiB cap).
        big_payload = [{"role": "user", "content": "a" * 320_000}]
        async with db.get_db() as session:
            session.add(
                ConversationV2(
                    conversation_id="cid",
                    platform_id="plat",
                    user_id="umo",
                    persona_id="persona",
                    content=big_payload,
                )
            )
            await session.commit()
        _, raw = await db.get_conversation_with_history_json("cid")
        assert len(raw.encode("utf-8")) > 262144

        with patch.object(burst.json, "loads", side_effect=_spy_loads):
            preview = await burst._prepare(event, ctx)

        assert preview is not None
        assert preview.parsed == big_payload
        assert parse_threads and parse_threads[0] != main_thread
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Stage 3: append_conversation_messages off-loop Phase 1 & provider_stats index
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_append_conversation_messages_large_payload_offloads_and_preserves_idempotency(
    tmp_path,
):
    db = SQLiteDatabase(str(tmp_path / "conv_large.db"))
    try:
        # Seed a conversation > 64 KiB to trigger off-loop Phase 1.
        seed_msgs = [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"msg-{i}-" + ("z" * 1000),
                "_turn_segment_id": f"seg-{i}",
            }
            for i in range(80)
        ]
        cid = "conv-route-a-large"
        async with db.get_db() as session:
            session.add(
                ConversationV2(
                    conversation_id=cid,
                    user_id="u1",
                    platform_id="plat",
                    content=seed_msgs,
                    persona_id="p1",
                )
            )
            await session.commit()

        new_msg = {
            "role": "user",
            "content": "fresh-appended-message",
            "_turn_segment_id": "seg-new-1",
        }
        main_thread = threading.get_ident()
        worker_threads: list[int] = []
        real_to_thread = asyncio.to_thread

        async def _spy_to_thread(func, *args, **kwargs):
            def _wrapped():
                worker_threads.append(threading.get_ident())
                return func(*args, **kwargs)

            return await real_to_thread(_wrapped)

        with patch("astrbot.core.db.sqlite.asyncio.to_thread", side_effect=_spy_to_thread):
            ok = await db.append_conversation_messages(
                cid, [new_msg], token_usage=512, expected_user_id="u1"
            )
            assert ok is True
            # Idempotent re-append of the same _turn_segment_id must not duplicate.
            ok2 = await db.append_conversation_messages(
                cid, [new_msg], token_usage=512, expected_user_id="u1"
            )
            assert ok2 is True

        assert worker_threads and all(t != main_thread for t in worker_threads)
        loaded, raw = await db.get_conversation_with_history_json(cid)
        assert loaded is not None
        assert loaded.token_usage == 512
        parsed = json.loads(raw)
        assert len(parsed) == 81
        assert parsed[-1]["content"] == "fresh-appended-message"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_provider_stats_composite_index_used_by_query_planner(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "stats_idx.db"))
    try:
        async with db.get_db() as session:
            plan_rows = (
                await session.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT created_at, status FROM provider_stats "
                        "WHERE agent_type = 'internal' AND created_at >= '2026-01-01 00:00:00' "
                        "ORDER BY created_at ASC"
                    )
                )
            ).fetchall()
        plan_text = " | ".join(str(r[-1]) for r in plan_rows)
        assert "ix_provider_stats_agent_type_created_at" in plan_text, plan_text
        assert "USE TEMP B-TREE FOR ORDER BY" not in plan_text, plan_text
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Stage 1: Minimal adapter convert timing span
# ---------------------------------------------------------------------------


def test_turn_timing_records_adapter_convert_span_without_altering_t_in_precision():
    extras = {"_adapter_convert_ms": 42.5}
    event = SimpleNamespace(
        created_at=time.time() - 0.1,
        get_extra=extras.get,
        set_extra=extras.__setitem__,
    )
    timing, token = begin_turn_timing(event, enabled=True)
    try:
        assert timing.t_in_precision == "event_created_at"
        convert_spans = [s for s in timing.spans if s.name == "adapter_convert"]
        assert len(convert_spans) == 1
        assert convert_spans[0].duration_ms == pytest.approx(42.5, abs=1.0)
    finally:
        current_turn_timing.reset(token)

    # Invalid values must be safely ignored.
    bad_extras = {"_adapter_convert_ms": float("nan")}
    bad_event = SimpleNamespace(
        created_at=time.time(),
        get_extra=bad_extras.get,
        set_extra=bad_extras.__setitem__,
    )
    timing2, token2 = begin_turn_timing(bad_event, enabled=True)
    try:
        assert not [s for s in timing2.spans if s.name == "adapter_convert"]
    finally:
        current_turn_timing.reset(token2)


# ---------------------------------------------------------------------------
# Stage 4: Non-blocking peripherals & AngelEye enrichment deduplication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whatif_simulate_reads_sqlite_on_worker_thread(tmp_path):
    from astrbot.core.companion.soul.service import SoulService
    from astrbot.core.companion.soul.store import SoulStateStore

    store = SoulStateStore(tmp_path / "soul.db")
    service = SoulService(context=None, store=store)

    main_thread = threading.get_ident()
    conn_threads: list[int] = []
    real_ro = store.readonly_connection

    def _spy_ro():
        conn_threads.append(threading.get_ident())
        return real_ro()

    with patch.object(store, "readonly_connection", side_effect=_spy_ro):
        res = await service.whatif_simulate(
            persona_id="cat", scope="owner_private", message="hello"
        )
    assert res["allowed"] is True
    assert res["read_only"] is True
    assert conn_threads and conn_threads[0] != main_thread


@pytest.mark.asyncio
async def test_qzone_self_review_runs_image_decode_off_event_loop():
    from astrbot.core.external_qzone import self_review as sr

    main_thread = threading.get_ident()
    decode_threads: list[int] = []

    def _spy_prepare(media_bytes, **kwargs):
        decode_threads.append(threading.get_ident())
        return ("data:image/jpeg;base64,AAAA",), ({"ref": "r1"},), ("media_invalid:r1:Test",)

    owner = SimpleNamespace(
        publication=SimpleNamespace(),
        service=SimpleNamespace(
            context=SimpleNamespace(companion_configuration={"qzone": {"self_review": {"enabled": True}}})
        ),
    )
    reviewer = sr.HostQzoneSelfReview(owner)
    req = sr.SelfReviewRequest(
        route="chat_tool",
        draft_text="今天天气真好，散步回来喝了杯热茶。",
        media=("r1",),
        media_bytes=(("r1", b"fake-bytes", "image/png"),),
        review_mode="auto",
    )
    with patch.object(sr, "prepare_review_images_with_provenance", side_effect=_spy_prepare):
        result = await reviewer.review(SimpleNamespace(), req)

    assert result.verdict == "abort"
    assert decode_threads and decode_threads[0] != main_thread


@pytest.mark.asyncio
async def test_backup_service_list_backups_async_runs_zip_scan_off_loop(tmp_path):
    from astrbot.dashboard.services.backup_service import (
        BackupService,
        BackupServiceError,
    )

    service = BackupService.__new__(BackupService)
    service.backup_dir = str(tmp_path)
    service.ensure_cleanup_task_started = MagicMock()

    zip_path = tmp_path / "backup_test.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "origin": "exported",
                    "astrbot_version": "4.29.4",
                    "exported_at": "2026-12-29T00:00:00Z",
                }
            ),
        )

    main_thread = threading.get_ident()
    scan_threads: list[int] = []
    real_scan = service._scan_backups

    def _spy_scan(*, page: int, page_size: int):
        scan_threads.append(threading.get_ident())
        return real_scan(page=page, page_size=page_size)

    with patch.object(service, "_scan_backups", side_effect=_spy_scan):
        res = await service.list_backups_async(page=1, page_size=10)

    assert res["total"] == 1
    assert res["items"][0]["filename"] == "backup_test.zip"
    assert scan_threads and scan_threads[0] != main_thread

    with pytest.raises(BackupServiceError):
        await service.list_backups_async(page=0, page_size=10)


@pytest.mark.asyncio
async def test_listen_music_download_uses_single_handle_and_cleans_part_on_cancel(tmp_path):
    media_mod = pytest.importorskip("data.plugins.astrbot_plugin_listen_music.core.media")
    pipeline = media_mod.MediaStore(
        session=MagicMock(),
        media_dir=tmp_path,
    )
    limits = media_mod.MediaLimits(
        max_bytes=1024 * 1024,
        max_duration_ms=600_000,
        download_timeout_seconds=30,
    )

    class _FakeContent:
        def __init__(self, chunks, *, cancel_on_second=False):
            self._chunks = chunks
            self._cancel_on_second = cancel_on_second

        async def iter_chunked(self, size):
            for idx, chunk in enumerate(self._chunks):
                if self._cancel_on_second and idx == 1:
                    raise asyncio.CancelledError()
                yield chunk

    class _FakeResp:
        def __init__(self, chunks, *, cancel_on_second=False):
            self.status = 200
            self.headers = {"Content-Type": "audio/mp4"}
            self.content = _FakeContent(chunks, cancel_on_second=cancel_on_second)

    @asynccontextmanager
    async def _fake_get_ok(*args, **kwargs):
        yield _FakeResp([b"chunk-1-", b"chunk-2-", b"chunk-3"])

    open_calls = 0
    orig_open = Path.open

    def _counting_open(self, *args, **kwargs):
        nonlocal open_calls
        if str(self).endswith(".part"):
            open_calls += 1
        return orig_open(self, *args, **kwargs)

    with (
        patch.object(media_mod, "is_safe_bilibili_url", return_value=True),
        patch.object(media_mod, "safe_bilibili_get", side_effect=_fake_get_ok),
        patch.object(Path, "open", _counting_open),
    ):
        downloaded = await pipeline._download_one(
            "https://upos-sz-mirror.bilivideo.com/test.m4s",
            headers={},
            fallback_mime="audio/mp4",
            token="song1",
            limits=limits,
        )
    assert open_calls == 1
    assert downloaded.path.read_bytes() == b"chunk-1-chunk-2-chunk-3"
    assert not (tmp_path / ".song1.part").exists()

    @asynccontextmanager
    async def _fake_get_cancel(*args, **kwargs):
        yield _FakeResp([b"partial-data", b"never-reached"], cancel_on_second=True)

    with (
        patch.object(media_mod, "is_safe_bilibili_url", return_value=True),
        patch.object(media_mod, "safe_bilibili_get", side_effect=_fake_get_cancel),
    ):
        with pytest.raises(asyncio.CancelledError):
            await pipeline._download_one(
                "https://upos-sz-mirror.bilivideo.com/test2.m4s",
                headers={},
                fallback_mime="audio/mp4",
                token="song2",
                limits=limits,
            )
    assert not (tmp_path / ".song2.part").exists()


@pytest.mark.asyncio
async def test_angel_eye_enrich_event_deduplicates_and_invalidates_on_upgrade_or_mutation():
    ee = pytest.importorskip("data.plugins.astrbot_plugin_angel_eye.core.event_enrichment")

    resolver = SimpleNamespace(
        enrich_chain=AsyncMock(side_effect=lambda bot, chain, scope, budget: chain)
    )
    reply_inner = [Plain(text="quoted")]
    reply_comp = Reply(id="100", chain=reply_inner, message_str="quoted")
    msg_chain = [reply_comp, Plain(text="hello")]
    extras: dict = {}
    msg_obj = SimpleNamespace(
        message=msg_chain,
        message_str="hello",
        raw_message={"message": [{"type": "text", "data": {"text": "hello"}}]},
    )
    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:1",
        bot=object(),
        message_obj=msg_obj,
        message_str="hello",
        get_platform_name=lambda: "aiocqhttp",
        get_messages=lambda: event.message_obj.message,
        get_group_id=lambda: "1",
        get_extra=extras.get,
        set_extra=extras.__setitem__,
    )

    # 1. Local-only pass (resolve_remote=False) does not call resolver.
    await ee.enrich_event(event, resolver, resolve_remote=False)
    assert resolver.enrich_chain.await_count == 0

    # 2. Upgrading to resolve_remote=True MUST NOT hit the local-only cache.
    await ee.enrich_event(event, resolver, resolve_remote=True)
    first_remote_calls = resolver.enrich_chain.await_count
    assert first_remote_calls >= 1

    # 3. Repeating resolve_remote=True on unchanged event MUST hit cache (0 new calls).
    await ee.enrich_event(event, resolver, resolve_remote=True)
    assert resolver.enrich_chain.await_count == first_remote_calls

    # 4. In-place mutation of Reply.chain (e.g. native quoted STT) MUST invalidate cache!
    for comp in event.get_messages():
        if isinstance(comp, Reply):
            comp.chain.append(Plain(text="transcribed speech"))
    await ee.enrich_event(event, resolver, resolve_remote=True)
    assert resolver.enrich_chain.await_count > first_remote_calls


@pytest.mark.asyncio
async def test_angel_eye_transient_remote_failure_is_not_cached_and_recovers():
    """Transient remote forward failures must not poison per-event dedup cache."""
    ee = pytest.importorskip("data.plugins.astrbot_plugin_angel_eye.core.event_enrichment")
    rcs = pytest.importorskip(
        "data.plugins.astrbot_plugin_angel_eye.services.rich_content_service"
    )

    attempts = 0

    class _FlakyApi:
        async def call_action(self, action, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient network failure")
            return {
                "messages": [
                    {
                        "message": [
                            {"type": "text", "data": {"text": "recovered forward body"}}
                        ]
                    }
                ]
            }

    resolver = rcs.RichContentResolver()
    extras: dict = {}
    msg_obj = SimpleNamespace(
        message=[Plain(text="check forward")],
        message_str="check forward",
        raw_message={"message": [{"type": "forward", "data": {"id": "fwd-retry-1"}}]},
    )
    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:42",
        bot=SimpleNamespace(api=_FlakyApi()),
        message_obj=msg_obj,
        message_str="check forward",
        get_platform_name=lambda: "aiocqhttp",
        get_messages=lambda: event.message_obj.message,
        get_group_id=lambda: "42",
        get_extra=extras.get,
        set_extra=extras.__setitem__,
    )

    first = await ee.enrich_event(event, resolver, resolve_remote=True)
    assert attempts == 1
    assert any("读取失败" in s for s in first)

    # Second call MUST retry because the first remote resolution failed transiently.
    second = await ee.enrich_event(event, resolver, resolve_remote=True)
    assert attempts == 2
    assert any("recovered forward body" in s for s in second)

    # Third call after successful resolution MUST hit cache without extra RPCs.
    third = await ee.enrich_event(event, resolver, resolve_remote=True)
    assert attempts == 2
    assert third == second


@pytest.mark.asyncio
async def test_angel_eye_invalidates_on_raw_message_reply_metadata_and_umo_change():
    """Replacing raw_message, mutating Reply fields, or changing UMO must invalidate cache."""
    ee = pytest.importorskip("data.plugins.astrbot_plugin_angel_eye.core.event_enrichment")

    resolver = SimpleNamespace(
        enrich_chain=AsyncMock(side_effect=lambda bot, chain, scope, budget: chain)
    )
    reply_comp = Reply(id="10", chain=[Plain(text="quoted")], message_str="quoted")
    extras: dict = {}
    msg_obj = SimpleNamespace(
        message=[reply_comp, Plain(text="yo")],
        message_str="yo",
        raw_message={"message": [{"type": "text", "data": {"text": "yo"}}]},
    )
    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:1",
        bot=object(),
        message_obj=msg_obj,
        message_str="yo",
        get_platform_name=lambda: "aiocqhttp",
        get_messages=lambda: event.message_obj.message,
        get_group_id=lambda: "1",
        get_extra=extras.get,
        set_extra=extras.__setitem__,
    )

    await ee.enrich_event(event, resolver, resolve_remote=True)
    c1 = resolver.enrich_chain.await_count

    # 1. Mutating raw_message must invalidate.
    event.message_obj.raw_message = {
        "message": [{"type": "forward", "data": {"id": "fwd-new"}}]
    }
    await ee.enrich_event(event, resolver, resolve_remote=True)
    c2 = resolver.enrich_chain.await_count
    assert c2 > c1

    # 2. Changing unified_msg_origin (scope) must invalidate.
    event.unified_msg_origin = "qq:GroupMessage:2"
    await ee.enrich_event(event, resolver, resolve_remote=True)
    c3 = resolver.enrich_chain.await_count
    assert c3 > c2

    # 3. Mutating Reply metadata must invalidate.
    for comp in event.get_messages():
        if isinstance(comp, Reply):
            comp.sender_nickname = "updated-nick"
    await ee.enrich_event(event, resolver, resolve_remote=True)
    assert resolver.enrich_chain.await_count > c3


def test_turn_timing_adapter_convert_synthetic_clock_and_recv_ns():
    """Small synthetic clocks must not clip adapter_convert duration, and recv_ns is honored."""
    extras = {"_adapter_convert_ms": 42.5}
    event = SimpleNamespace(
        created_at=None,
        get_extra=extras.get,
        set_extra=extras.__setitem__,
    )
    timing, token = begin_turn_timing(event, enabled=True, clock_ns=lambda: 500_000)
    try:
        spans = [s for s in timing.spans if s.name == "adapter_convert"]
        assert len(spans) == 1
        assert spans[0].duration_ms == pytest.approx(42.5, abs=0.05)
    finally:
        current_turn_timing.reset(token)

    # With real monotonic clock and _adapter_recv_ns, span preserves exact start/end.
    recv_ns = time.monotonic_ns() - 25_000_000
    extras2 = {"_adapter_recv_ns": recv_ns, "_adapter_convert_ms": 20.0}
    event2 = SimpleNamespace(
        created_at=time.time(),
        get_extra=extras2.get,
        set_extra=extras2.__setitem__,
    )
    timing2, token2 = begin_turn_timing(event2, enabled=True)
    try:
        spans2 = [s for s in timing2.spans if s.name == "adapter_convert"]
        assert len(spans2) == 1
        assert spans2[0].start_ns == recv_ns
        assert spans2[0].duration_ms == pytest.approx(20.0, abs=0.05)
    finally:
        current_turn_timing.reset(token2)

    # Booleans and absurd values (> 24h) must be ignored.
    for bad in (True, -1.0, float("inf"), 90_000_000.0):
        bad_extras = {"_adapter_convert_ms": bad}
        bad_ev = SimpleNamespace(
            created_at=time.time(),
            get_extra=bad_extras.get,
            set_extra=bad_extras.__setitem__,
        )
        t_bad, tok_bad = begin_turn_timing(bad_ev, enabled=True)
        try:
            assert not [s for s in t_bad.spans if s.name == "adapter_convert"]
        finally:
            current_turn_timing.reset(tok_bad)


def test_aiocqhttp_create_event_rejects_bool_and_non_finite_timing_extras():
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.bot = SimpleNamespace()
    adapter.meta = lambda: SimpleNamespace(id="qq", name="aiocqhttp")
    adapter._ensure_transport_available = lambda *a, **kw: True

    def _make_abm():
        abm = AstrBotMessage()
        abm.message_str = "hi"
        abm.session_id = "123"
        abm.self_id = "999"
        abm.message_id = "m1"
        abm.type = MessageType.FRIEND_MESSAGE
        abm.sender = MessageMember(user_id="123", nickname="u")
        abm.message = []
        return abm

    bad = _make_abm()
    bad._adapter_recv_ns = True
    bad._adapter_convert_ms = float("inf")
    ev_bad = adapter.create_event(bad)
    assert ev_bad.get_extra("_adapter_recv_ns") is None
    assert ev_bad.get_extra("_adapter_convert_ms") is None

    bad2 = _make_abm()
    bad2._adapter_convert_ms = True
    ev_bad2 = adapter.create_event(bad2)
    assert ev_bad2.get_extra("_adapter_convert_ms") is None

    good = _make_abm()
    good._adapter_recv_ns = 123456789
    good._adapter_convert_ms = 12.75
    ev_good = adapter.create_event(good)
    assert ev_good.get_extra("_adapter_recv_ns") == 123456789
    assert ev_good.get_extra("_adapter_convert_ms") == 12.75


@pytest.mark.asyncio
async def test_listen_music_close_oserror_still_unlinks_part_and_raises_media_download_error(
    tmp_path,
):
    """If both write() and close() raise OSError, .part must be unlinked and MediaDownloadError raised."""
    media_mod = pytest.importorskip("data.plugins.astrbot_plugin_listen_music.core.media")
    pipeline = media_mod.MediaStore(session=MagicMock(), media_dir=tmp_path)
    limits = media_mod.MediaLimits(
        max_bytes=1024 * 1024,
        max_duration_ms=600_000,
        download_timeout_seconds=30,
    )

    class _BrokenFile:
        def __init__(self, real_f):
            self._f = real_f

        def write(self, data):
            self._f.write(data)
            raise OSError("disk full on write")

        def close(self):
            self._f.close()
            raise OSError("disk full on flush/close")

    class _FakeResp:
        status = 200
        headers = {"Content-Type": "audio/mp4"}

        class content:
            @staticmethod
            async def iter_chunked(size):
                yield b"chunk"

    @asynccontextmanager
    async def _fake_get(*args, **kwargs):
        yield _FakeResp()

    orig_open = Path.open

    def _broken_open(self, mode="r", *args, **kwargs):
        fh = orig_open(self, mode, *args, **kwargs)
        if str(self).endswith(".part"):
            return _BrokenFile(fh)
        return fh

    with (
        patch.object(media_mod, "is_safe_bilibili_url", return_value=True),
        patch.object(media_mod, "safe_bilibili_get", side_effect=_fake_get),
        patch.object(Path, "open", _broken_open),
    ):
        with pytest.raises(media_mod.MediaDownloadError):
            await pipeline._download_one(
                "https://upos-sz-mirror.bilivideo.com/broken.m4s",
                headers={},
                fallback_mime="audio/mp4",
                token="broken_close",
                limits=limits,
            )
    assert not (tmp_path / ".broken_close.part").exists()


@pytest.mark.asyncio
async def test_append_conversation_messages_over_1mib_concurrent_cas_with_digest_udf(
    tmp_path,
):
    """Concurrent CAS conflict retries on >1.1 MiB payload using iris_blake2b UDF must not lose messages."""
    db = SQLiteDatabase(str(tmp_path / "conv_cas_1mib.db"))
    try:
        seed = [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"m{i}-" + ("x" * 12_000),
                "_turn_segment_id": f"seed-{i}",
            }
            for i in range(100)
        ]
        cid = "conv-route-a-cas-1mib"
        async with db.get_db() as session:
            session.add(
                ConversationV2(
                    conversation_id=cid,
                    user_id="u1",
                    platform_id="plat",
                    content=seed,
                    persona_id="p1",
                )
            )
            await session.commit()
        _, raw_before = await db.get_conversation_with_history_json(cid)
        assert len(raw_before) > 1_048_576

        async def _append_one(idx: int) -> bool:
            return await db.append_conversation_messages(
                cid,
                [
                    {
                        "role": "user",
                        "content": f"concurrent-{idx}",
                        "_turn_segment_id": f"conc-{idx}",
                    }
                ],
                token_usage=200 + idx,
                expected_user_id="u1",
            )

        results = await asyncio.gather(*(_append_one(i) for i in range(4)))
        assert all(results)
        _, raw_after = await db.get_conversation_with_history_json(cid)
        parsed = json.loads(raw_after)
        assert len(parsed) == 104
        assert {m["content"] for m in parsed[-4:]} == {
            f"concurrent-{i}" for i in range(4)
        }
    finally:
        await db.close()


def test_public_prose_unescaper_adversarial_fences_unc_and_ams_boundaries():
    """Adversarial streaming boundaries (nested fences, UNC paths, AMS, backslashes) stay invariant."""
    cases = [
        "~~~~md\n```py\na\\nb\n```\n~~~~\nc\\nd",
        "````md\n~~~py\na\\nb\n~~~\n````\nc\\nd",
        "\\\\server\\share\\new\\npath\\n\\nnext",
        "\\```py\nx\\ny\n```\\nend",
        "a\\n\\n   \\nLeftarrow \\nLeftarrowX \\r\\nVDash \\nVdash",
        "a\\n   ```python\nx\\ny\n   ```\\nb",
        "$a\\nb$ and $a\\n\\nb$ and \\$a\\nb$ and $$a\\nb\\$$c\\nd$$",
    ]
    for sample in cases:
        expected = unescape_public_prose(sample)
        for cut in range(len(sample) + 1):
            u = PublicProseUnescaper()
            out = u.feed(sample[:cut]) + u.feed(sample[cut:]) + u.finish()
            assert out == expected, f"2-split mismatch at {cut} for {sample!r}"
        u1 = PublicProseUnescaper()
        out1 = "".join(u1.feed(ch) for ch in sample) + u1.finish()
        assert out1 == expected, f"1-char mismatch for {sample!r}"


# ===========================================================================
# Round 2: Defect Fixes + Stage 2B / 2C / 2D / 4 Rectification Tests
# ===========================================================================


@pytest.mark.asyncio
async def test_sqlite_append_cancelled_during_phase1_and_caller_mutation_isolated(
    tmp_path,
):
    """Cancelling append_conversation_messages mid-to_thread isolates caller mutation and leaves DB intact."""
    import threading

    from astrbot.core.db import sqlite as sqlite_mod

    db = SQLiteDatabase(str(tmp_path / "conv_cancel.db"))
    try:
        seed = [
            {
                "role": "user",
                "content": f"seed-{i}-" + ("a" * 8000),
                "_turn_segment_id": f"s-{i}",
            }
            for i in range(12)
        ]
        cid = "conv-cancel-isolation"
        async with db.get_db() as session:
            session.add(
                ConversationV2(
                    conversation_id=cid,
                    user_id="u1",
                    platform_id="plat",
                    content=seed,
                    persona_id="p1",
                )
            )
            await session.commit()

        loop = asyncio.get_running_loop()
        entered_async = asyncio.Event()
        release = threading.Event()
        finished = threading.Event()
        observed_contents: list[str] = []
        orig_prepare = sqlite_mod._prepare_append_phase1

        def _slow_prepare(prev_raw, messages, **kwargs):
            loop.call_soon_threadsafe(entered_async.set)
            release.wait(timeout=2.0)
            observed_contents.append(messages[0]["content"])
            try:
                return orig_prepare(prev_raw, messages, **kwargs)
            finally:
                finished.set()

        caller_msgs = [
            {
                "role": "user",
                "content": "original-payload",
                "_turn_segment_id": "new-1",
            }
        ]
        with patch.object(sqlite_mod, "_prepare_append_phase1", side_effect=_slow_prepare):
            task = asyncio.create_task(
                db.append_conversation_messages(cid, caller_msgs, expected_user_id="u1")
            )
            await entered_async.wait()
            task.cancel()
            # Caller mutates its list right after cancel while thread still runs.
            caller_msgs[0]["content"] = "MUTATED-BY-CALLER"
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert finished.wait(timeout=2.0)

        # Worker thread saw ONLY the immutable snapshot taken before to_thread.
        assert observed_contents == ["original-payload"]
        _, raw_after = await db.get_conversation_with_history_json(cid)
        assert len(json.loads(raw_after)) == 12
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sqlite_pragma_optimize_runs_after_provider_stats_index(tmp_path):
    """CREATE INDEX ix_provider_stats_agent_type_created_at strictly precedes PRAGMA optimize and populates sqlite_stat1."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import Engine, event

    from astrbot.core.db.po import ProviderStat

    db_file = tmp_path / "opt_order.db"
    db_file_resolved = str(db_file.resolve())
    recorded_sql: list[str] = []

    def _capture_sql(conn, cursor, statement, parameters, context, executemany):
        url_db = getattr(getattr(conn, "engine", None), "url", None)
        target = getattr(url_db, "database", None)
        if target and str(Path(target).resolve()) == db_file_resolved:
            recorded_sql.append(str(statement).strip())

    event.listen(Engine, "before_cursor_execute", _capture_sql)
    db = SQLiteDatabase(str(db_file))
    try:
        await db.initialize()
        idx_pos = next(
            (
                i
                for i, sql in enumerate(recorded_sql)
                if "CREATE INDEX IF NOT EXISTS ix_provider_stats_agent_type_created_at"
                in sql
            ),
            None,
        )
        opt_pos = next(
            (i for i, sql in enumerate(recorded_sql) if sql.upper().startswith("PRAGMA OPTIMIZE")),
            None,
        )
        assert idx_pos is not None, f"index creation SQL missing: {recorded_sql}"
        assert opt_pos is not None, f"PRAGMA optimize SQL missing: {recorded_sql}"
        assert idx_pos < opt_pos, f"expected index ({idx_pos}) < optimize ({opt_pos})"

        now_utc = datetime.now(timezone.utc)
        async with db.get_db() as session:
            session.add_all(
                [
                    ProviderStat(
                        agent_type="internal" if i % 2 == 0 else "subagent",
                        provider_id="p1",
                        provider_model="m1",
                        umo=f"u{i}",
                        status="completed",
                        token_input_other=10 + i,
                        token_output=5,
                        created_at=now_utc - timedelta(hours=i),
                    )
                    for i in range(60)
                ]
            )
            await session.commit()

        async with db.get_db() as session:
            await session.execute(
                text(
                    "SELECT id FROM provider_stats "
                    "WHERE agent_type = 'internal' AND created_at >= '2026-01-01'"
                )
            )
            await session.execute(text("ANALYZE provider_stats"))
            stat_rows = (
                await session.execute(
                    text(
                        "SELECT tbl, idx, stat FROM sqlite_stat1 "
                        "WHERE tbl = 'provider_stats' "
                        "AND idx = 'ix_provider_stats_agent_type_created_at'"
                    )
                )
            ).all()
            plan_rows = (
                await session.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT id FROM provider_stats "
                        "WHERE agent_type = 'internal' AND created_at >= '2026-01-01' "
                        "ORDER BY created_at ASC"
                    )
                )
            ).all()
        assert len(stat_rows) == 1
        assert stat_rows[0][0] == "provider_stats"
        assert stat_rows[0][1] == "ix_provider_stats_agent_type_created_at"
        assert len(str(stat_rows[0][2]).split()) == 3
        plan_text = " ".join(str(r) for r in plan_rows)
        assert "ix_provider_stats_agent_type_created_at" in plan_text
        assert "USE TEMP B-TREE FOR ORDER BY" not in plan_text
    finally:
        event.remove(Engine, "before_cursor_execute", _capture_sql)
        await db.close()


@pytest.mark.asyncio
async def test_burst_history_cap_4mib_and_nonblocking_cancel(monkeypatch):
    """_MAX_PREPARSE_BYTES is capped at 4 MiB and cancel does not stall on blocked json.loads."""
    import threading

    assert burst._MAX_PREPARSE_BYTES == 4 * 1024 * 1024

    loop = asyncio.get_running_loop()
    started_async = asyncio.Event()
    release = threading.Event()

    def _slow_loads(raw):
        loop.call_soon_threadsafe(started_async.set)
        release.wait(timeout=3.0)
        return []

    async def _fake_prepare(event, context):
        return await burst._cancellable_to_thread(_slow_loads, "[]")

    monkeypatch.setattr(burst, "_prepare", _fake_prepare)
    ctx = SimpleNamespace(
        companion_configuration={
            "memory": {"retrieval_advanced": {"private_history_preparse": True}}
        }
    )

    async def _fast_wait():
        await started_async.wait()

    t0 = time.monotonic()
    res = await burst.wait_with_private_history(None, ctx, _fast_wait())
    elapsed = time.monotonic() - t0
    release.set()
    assert res is None
    # Must return promptly (< 0.5s), NOT block for the 3.0s worker thread.
    assert elapsed < 0.5


def test_follow_up_unregister_does_not_misfire_on_magicmock():
    """Generic MagicMock runner must fall back to _resolve_unconsumed_follow_ups instead of misfiring."""
    from astrbot.core.pipeline.process_stage.follow_up import (
        _ACTIVE_AGENT_RUNNERS,
        unregister_active_runner,
    )

    resolved_called = []
    runner = MagicMock()
    runner.run_context = SimpleNamespace(context=SimpleNamespace(event=None))
    runner._resolve_unconsumed_follow_ups = lambda: resolved_called.append(True)
    _ACTIVE_AGENT_RUNNERS["umo-mock-test"] = runner
    try:
        unregister_active_runner("umo-mock-test", runner)
        assert resolved_called == [True]
    finally:
        _ACTIVE_AGENT_RUNNERS.pop("umo-mock-test", None)


def test_public_prose_unescaper_round2_edge_cases():
    """Cover fence header splits, closing fence without trailing NL, inline code/$ + fence, and C:\\\\n."""
    cases = [
        "```py\nx\\ny\n```",
        "```python\nline1\\nline2\n```",
        "`inline`\n```\nx\\ny\n```",
        "`inline`\\n```\nx\\ny\n```",
        "$a+b$\n```\nx\\ny\n```",
        "$a+b$\\n```\nx\\ny\n```",
        "C:\\n",
        "C:\\\\n",
        "path C:\\new\\nline and C:\\\\new\\nnext",
    ]
    for sample in cases:
        expected = unescape_public_prose(sample)
        # 1-char streaming
        u1 = PublicProseUnescaper()
        out1 = "".join(u1.feed(ch) for ch in sample) + u1.finish()
        assert out1 == expected, f"1-char mismatch for {sample!r}: {out1!r} != {expected!r}"
        # All 2-way splits
        for cut in range(len(sample) + 1):
            u2 = PublicProseUnescaper()
            out2 = u2.feed(sample[:cut]) + u2.feed(sample[cut:]) + u2.finish()
            assert out2 == expected, f"cut={cut} mismatch for {sample!r}"


@pytest.mark.asyncio
async def test_angel_eye_clean_passthrough_computes_fingerprint_once():
    """Clean pass-through enrich_event skips redundant exit _enrichment_fingerprint recomputation."""
    mod = pytest.importorskip("data.plugins.astrbot_plugin_angel_eye.core.event_enrichment")
    from astrbot.api.message_components import Plain

    extras: dict[str, object] = {}
    plain = Plain(text="hello world")
    ev = SimpleNamespace(
        get_platform_name=lambda: "aiocqhttp",
        get_messages=lambda: [plain],
        get_group_id=lambda: "",
        get_extra=extras.get,
        set_extra=extras.__setitem__,
        unified_msg_origin="qq:FriendMessage:1",
        message_str="hello world",
        message_obj=SimpleNamespace(message=[plain], message_str="hello world", raw_message=None),
        bot=None,
    )
    calls = 0
    orig_fp = mod._enrichment_fingerprint

    def _counting_fp(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_fp(*args, **kwargs)

    with patch.object(mod, "_enrichment_fingerprint", side_effect=_counting_fp):
        res1 = await mod.enrich_event(ev, SimpleNamespace(), resolve_remote=False)
        assert res1 == []
        assert calls == 1
        # Second call hits cached state with only 1 entry fingerprint check.
        res2 = await mod.enrich_event(ev, SimpleNamespace(), resolve_remote=False)
        assert res2 == []
        assert calls == 2


@pytest.mark.asyncio
async def test_backup_service_manifest_cache_and_toctou_safety(tmp_path):
    """BackupService caches manifests by (filename, mtime_ns, size) and tolerates TOCTOU vanish."""
    import os
    import zipfile

    from astrbot.dashboard.services.backup_service import BackupService

    svc = BackupService.__new__(BackupService)
    svc.backup_dir = str(tmp_path)
    svc.chunked_uploads = SimpleNamespace(ensure_cleanup_task_started=lambda: None)
    svc._manifest_cache = {}
    svc._manifest_cache_dir = svc.backup_dir
    svc._manifest_cache_lock = __import__("threading").Lock()

    zpath = tmp_path / "b1.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps({"origin": "exported", "astrbot_version": "4.0"}),
        )

    open_calls = 0
    orig_get = BackupService.get_backup_manifest

    def _counted_manifest(self_arg, path):
        nonlocal open_calls
        open_calls += 1
        return orig_get(self_arg, path)

    with patch.object(BackupService, "get_backup_manifest", _counted_manifest):
        r1 = await svc.list_backups_async(page=1, page_size=10)
        r2 = await svc.list_backups_async(page=1, page_size=10)
    assert r1["total"] == 1
    assert r2["total"] == 1
    assert open_calls == 1  # Second call hit cache!

    # TOCTOU: file vanishes between os.listdir and os.stat.
    orig_stat = os.stat

    def _vanishing_stat(path, *args, **kwargs):
        if str(path).endswith("ghost.zip"):
            raise FileNotFoundError(path)
        return orig_stat(path, *args, **kwargs)

    with (
        patch("os.listdir", return_value=["ghost.zip", "b1.zip"]),
        patch("os.stat", side_effect=_vanishing_stat),
    ):
        r3 = await svc.list_backups_async(page=1, page_size=10)
    assert r3["total"] == 1


@pytest.mark.asyncio
async def test_history_exact_preflight_reuse_skips_lineage_inputs():
    """Exact _PreflightHistorySnapshot reuse skips _lineage_inputs completely."""
    from astrbot.core.agent.message import HistorySourceBinding, Message, TextPart
    from astrbot.core.companion import vector_index as vi_mod
    from astrbot.core.companion.history import (
        HistorySources,
        _PreflightHistorySnapshot,
    )
    from astrbot.core.companion.soul.service import ensure_companion_turn_context

    rev1 = "a" * 64
    b1 = HistorySourceBinding("scope-1", "p1", (("m1", rev1),), True)
    msg1 = Message(role="user", content=[TextPart(text="hi")])
    msg1._source_binding = b1
    messages = [msg1]
    prepared = SimpleNamespace(sources=(), current_id="m1")

    snap = _PreflightHistorySnapshot(
        sqlite_stamp=("stamp", 1),
        scope="scope-1",
        persona="p1",
        conversation_id="cid-1",
        scope_epoch=0,
        prepared=prepared,
        replacement=None,
        msg_ids=(id(msg1),),
        binding_ids=(id(b1),),
        injected=frozenset(),
        core=frozenset(),
        journal=frozenset(),
        adjacent=frozenset(),
        group_word_refs=None,
        desk_hub_version=None,
        references=frozenset({("m1", rev1)}),
        external=frozenset(),
        live_external=frozenset(),
        result=[msg1],
        checked={("m1", rev1): True},
        live_allowed={},
        external_allowed={},
        native_authorized=True,
        timeline_verified=None,
        binding_permissions={id(b1): (b1, True)},
    )
    sources_stub = SimpleNamespace(
        _scope=lambda _e: "scope-1",
        external_source_policies={},
    )
    ctx = SimpleNamespace(
        companion_soul=None,
        companion_auth_generation=0,
        companion_configuration={},
        sources=sources_stub,
    )
    extras: dict[str, object] = {
        "_companion_prepared": prepared,
        "_trace_persona_id": "p1",
        "_companion_conversation_id": "cid-1",
    }
    ev = SimpleNamespace(
        get_extra=extras.get,
        set_extra=extras.__setitem__,
        get_message_type=lambda: "FriendMessage",
        get_group_id=lambda: "",
        get_sender_id=lambda: "u1",
    )
    turn_ctx = ensure_companion_turn_context(ctx, ev)
    assert turn_ctx is not None
    turn_ctx.preflight_history = snap

    h = HistorySources.__new__(HistorySources)
    h.database = object()
    h.authority = SimpleNamespace(context=ctx)
    h.sources = sources_stub
    h._authority_epochs = __import__("collections").OrderedDict()
    h._boot_nonce = "n"
    h._read_cache = SimpleNamespace(
        scope_epoch=lambda _s: 0, invalidate_scope=lambda _s: None
    )

    def _boom(*_a, **_kw):
        raise AssertionError("_lineage_inputs should be skipped on exact preflight hit!")

    h._lineage_inputs = _boom
    with (
        patch.object(vi_mod, "_authority_commit_stamp", return_value=("stamp", 1)),
        patch.object(vi_mod, "_authority_stamp_matches", return_value=True),
    ):
        out = await h._provider_view_uncached(ev, messages, record_exposure=True)
    assert out == [msg1]


def test_source_manager_component_to_json_dict_matches_pydantic_json():
    """Direct component dict conversion matches json.loads(component.json()) exactly."""
    from astrbot.core.message.components import At, Image, Plain, Reply
    from astrbot.core.source_manager import _component_to_json_dict

    comps = [
        Plain(text="hello"),
        At(qq=42, name="alice"),
        Image(file="a.png", url="https://example.com/a.png"),
        Reply(id="7", chain=[Plain(text="quoted")], sender_id=1, sender_nickname="bob"),
    ]
    for c in comps:
        assert _component_to_json_dict(c) == json.loads(c.json())


def test_modalities_cow_and_toolset_schema_cache_and_prefix_measure():
    """CoW modalities never mutate caller payloads; ToolSet caches schemas; prefix measurement is non-zero."""
    from astrbot.core.agent.message import Message, TextPart
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from astrbot.core.companion.prompt_cache import (
        compute_wire_prefix_fingerprint,
        measure_canonical_prefix,
    )
    from astrbot.core.provider.modalities import sanitize_contexts_by_modalities
    from astrbot.core.provider.sources.openai_source import _cow_detach_contexts

    img_part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    orig_msg = {"role": "user", "content": [{"type": "text", "text": "hi"}, img_part]}
    sanitized, stats = sanitize_contexts_by_modalities([orig_msg], ["text", "image", "audio", "tool_use"])
    assert not stats.changed
    assert sanitized[0]["content"][1] is img_part  # Zero deep-copy of image payload!

    # Modality strip must not mutate caller dict/list.
    sanitized2, stats2 = sanitize_contexts_by_modalities([orig_msg], ["text"])
    assert stats2.fixed_image_blocks == 1
    assert orig_msg["content"][1] is img_part
    assert sanitized2[0]["content"][1] == {"type": "text", "text": "[Image]"}

    # CoW detach isolates local flag stripping without copying nested image parts.
    flag_msg = {
        "role": "user",
        "_no_save": True,
        "content": [{"type": "text", "text": "t", "_no_save": True}, img_part],
    }
    detached = _cow_detach_contexts([flag_msg])
    assert detached[0]["content"][1] is img_part
    detached[0].pop("_no_save")
    detached[0]["content"][0].pop("_no_save")
    assert flag_msg["_no_save"] is True
    assert flag_msg["content"][0]["_no_save"] is True

    # ToolSet schema cache + invalidation (Wave 1 preserves business property names under properties)
    t1 = FunctionTool(
        name="b_tool",
        parameters={
            "type": "object",
            "_no_save": True,
            "properties": {"z": {"type": "string", "_no_save": True}},
        },
        description="desc",
    )
    ts = ToolSet([t1])
    s1 = ts.openai_schema(strip_local_flags=True)
    s2 = ts.openai_schema(strip_local_flags=True)
    assert s1 == s2
    assert "_no_save" not in s1[0]["function"]["parameters"]
    assert "_no_save" not in s1[0]["function"]["parameters"]["properties"]["z"]
    ts.add_tool(FunctionTool(name="a_tool", parameters={"type": "object", "properties": {}}, description="a"))
    s3 = ts.openai_schema(omit_empty_parameter_field=True, strip_local_flags=True)
    assert [t["function"]["name"] for t in s3] == ["a_tool", "b_tool"]
    assert "parameters" not in s3[0]["function"]

    # Runner payload (contexts + func_tool) produces non-zero canonical prefix length & content-free hash.
    runner_payload = {
        "contexts": [
            Message(role="system", content=[TextPart(text="You are Iris.")]),
            Message(role="user", content=[TextPart(text="hello")]),
        ],
        "func_tool": ts,
        "model": "gpt-4o",
    }
    plen = measure_canonical_prefix(runner_payload)
    assert plen > 50
    whash, wchars = compute_wire_prefix_fingerprint(runner_payload)
    assert len(whash) == 16
    assert wchars == plen
    assert "Iris" not in whash


def test_skill_manager_list_skills_cache_invalidates_on_skill_md_edit(tmp_path):
    """SkillManager.list_skills caches across instances and detects subdirectory SKILL.md edits."""
    from astrbot.core.skills.skill_manager import SkillManager

    skills_root = tmp_path / "skills"
    sdir = skills_root / "alpha"
    sdir.mkdir(parents=True)
    md = sdir / "SKILL.md"
    md.write_text("---\nname: alpha\ndescription: v1\n---\nbody", encoding="utf-8")

    with (
        patch("astrbot.core.skills.skill_manager.get_astrbot_skills_path", return_value=str(skills_root)),
        patch("astrbot.core.skills.skill_manager.get_astrbot_data_path", return_value=str(tmp_path)),
        patch.object(SkillManager, "_iter_plugin_skill_dirs", return_value=[]),
    ):
        sm1 = SkillManager()
        r1 = sm1.list_skills()
        assert [s.description for s in r1] == ["v1"]
        # Second fresh instance hits cache
        sm2 = SkillManager()
        r2 = sm2.list_skills()
        assert [s.description for s in r2] == ["v1"]
        # Modify subdirectory SKILL.md -> size & mtime change -> cache invalidates!
        md.write_text("---\nname: alpha\ndescription: v2-updated\n---\nbody", encoding="utf-8")
        r3 = SkillManager().list_skills()
        assert [s.description for s in r3] == ["v2-updated"]


@pytest.mark.asyncio
async def test_aiocqhttp_dead_ws_fast_fail_and_singleflight_friend_list():
    """Dead WS fast-fails immediately; concurrent get_friend_list deduplicates via singleflight."""
    from aiocqhttp import Event

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )
    from astrbot.core.platform_state import PlatformSendBlocked

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.shutdown_event = asyncio.Event()
    bot = SimpleNamespace(_wsr_api_clients={})
    adapter.bot = bot

    with pytest.raises(PlatformSendBlocked):
        adapter._ensure_transport_available(bot, self_id="100")

    bot._wsr_api_clients = {"100": SimpleNamespace(closed=True)}
    with pytest.raises(PlatformSendBlocked):
        adapter._ensure_transport_available(bot, self_id="100")

    bot._wsr_api_clients = {"100": SimpleNamespace(closed=False)}
    adapter._ensure_transport_available(bot, self_id="100")
    with pytest.raises(PlatformSendBlocked):
        adapter._ensure_transport_available(bot, self_id="200")

    # Singleflight get_friend_list
    calls = 0

    async def _slow_friends(action, **kw):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return [{"user_id": 111}]

    adapter.bot = SimpleNamespace(call_action=_slow_friends)
    adapter._friend_ids_cache = {}
    adapter._friend_list_inflight = {}
    ev = Event({"self_id": 100})
    res = await asyncio.gather(
        adapter._is_confirmed_non_friend(ev, "100", "222"),
        adapter._is_confirmed_non_friend(ev, "100", "111"),
        adapter._is_confirmed_non_friend(ev, "100", "333"),
    )
    assert res == [True, False, True]
    assert calls == 1


def test_stage4_peripheral_fixes_unit_contracts(tmp_path, monkeypatch):
    """Verify CommandGroup cache, LogBroker short-circuit, TraceSpan no-op, DrawingCatalog index, and desk_mri_hooks."""
    from astrbot.core.companion import desk_mri_hooks
    from astrbot.core.drawing_catalog import DrawingCatalog
    from astrbot.core.log import LogBroker
    from astrbot.core.star.filter.command_group import CommandGroupFilter
    from astrbot.core.utils import trace as trace_mod
    from astrbot.dashboard.services.plugin_service import PluginService

    # 1. CommandGroupFilter caches root names
    grp = CommandGroupFilter("root", alias={"r"})
    n1 = grp.get_complete_command_names()
    n2 = grp.get_complete_command_names()
    assert n1 is n2
    assert set(n1) == {"root", "r"}

    # 2. LogBroker short-circuits with no subscribers while keeping log_cache
    broker = LogBroker()
    broker.publish({"type": "log", "data": "hello"})
    assert len(broker.log_cache) == 1

    # 3. TraceSpan short-circuits when trace_enable=False
    monkeypatch.setitem(trace_mod.astrbot_config, "trace_enable", False)
    span = trace_mod.TraceSpan("msg", "u", "s", "body")
    assert span._root is None
    with trace_mod.trace_execution(span):
        span.record("event_received")
        span.record("agent_start")
    assert span._finished is True

    # 4. PluginService single-read cache hit
    pjson = tmp_path / "plugins.json"
    PluginService.save_plugin_cache(str(pjson), [{"name": "p1"}], md5="abc123")
    with patch("json.load", side_effect=AssertionError("should hit mtime/size cache")):
        assert PluginService.load_cached_md5(str(pjson)) == "abc123"
        assert PluginService.load_plugin_cache(str(pjson)) == [{"name": "p1"}]

    # 5. DrawingCatalog 1-stat per path + O(1) resolve
    bundled = tmp_path / "bundled.json"
    bundled.write_text(
        json.dumps(
            {
                "artists": [{"id": "a1", "name": "Foo Artist", "tag": "foo_art"}],
                "combos": [],
            }
        ),
        encoding="utf-8",
    )
    cat = DrawingCatalog(tmp_path / "empty_dir", bundled=bundled)
    resolved = cat.resolve("artist:a1")
    assert resolved["prompt"] == "artist:foo_art"
    assert cat.resolve("Foo Artist")["id"] == "artist:a1"

    # 6. desk_mri_hooks injectable registry
    events: list[str] = []
    desk_mri_hooks.register_desk_mri_hooks(
        desk_directory=lambda: tmp_path / "custom_desk",
        live_bus_publish=events.append,
    )
    try:
        assert desk_mri_hooks.resolve_desk_directory() == tmp_path / "custom_desk"
        assert desk_mri_hooks.publish_desk_mri_events("mri", "desk") is True
        assert events == ["mri", "desk"]
    finally:
        desk_mri_hooks.clear_desk_mri_hooks()


@pytest.mark.asyncio
async def test_button_interaction_offloads_sqlite_writes_in_async_context(tmp_path):
    """_ButtonCallbackRegistry offloads SQLite writes off the running asyncio loop and preserves reload."""
    from astrbot.core.platform.button_interaction import _ButtonCallbackRegistry

    db_file = tmp_path / "btn_async.db"
    reg = _ButtonCallbackRegistry(max_cache_size=2)
    reg.configure(db_file)
    tokens = [reg.register(f"a{i}", {"idx": i}) for i in range(4)]
    # Even before flush, evicted tokens remain resolvable from pending writes / DB.
    act0, data0 = await reg.resolve_async(tokens[0])
    assert act0 == "a0" and data0 == {"idx": 0}
    reg.flush()

    # Fresh registry reloads persisted token from SQLite.
    reg2 = _ButtonCallbackRegistry(max_cache_size=2)
    reg2.configure(db_file)
    act0_b, data0_b = await reg2.resolve_async(tokens[0])
    assert act0_b == "a0" and data0_b == {"idx": 0}


def test_audit_legacy_self_utterance_buckets_reads_tuple_scope_self_id(tmp_path):
    """audit_legacy_self_utterance_buckets uses tuple scope_parts[2] as self_id."""
    import sqlite3

    from astrbot.core.companion.memory import audit_legacy_self_utterance_buckets

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE source_heads ("
            "scope TEXT, source_id TEXT, revision TEXT, allowed INTEGER, conflicted INTEGER)"
        )
        conn.execute(
            "CREATE TABLE source_revisions ("
            "scope TEXT, source_id TEXT, revision TEXT, content TEXT)"
        )
        scope = json.dumps(["v1", "aiocqhttp", "BOT_SELF_999", "group", "G1"])
        payload = json.dumps(
            {
                "source_kind": "protocol_accepted",
                "text": "这是一条用于审计的测试发言内容",
                "sender_id": "DIFFERENT_SENDER_111",
                "occurred_at": "2026-01-02T03:04:05+00:00",
                "persona_id": "cat",
            },
            ensure_ascii=False,
        )
        conn.execute(
            "INSERT INTO source_heads VALUES (?, ?, ?, 1, 0)",
            (scope, "m1", "r1"),
        )
        conn.execute(
            "INSERT INTO source_revisions VALUES (?, ?, ?, ?)",
            (scope, "m1", "r1", payload),
        )
        conn.commit()
        with patch(
            "astrbot.core.companion.memory.classify_self_utterance_attribution",
            return_value=("A", True, "ok"),
        ) as mock_classify:
            report = audit_legacy_self_utterance_buckets(conn)
    finally:
        conn.close()
    assert report["counts"]["total_protocol_accepted"] == 1
    assert mock_classify.call_count == 1
    assert mock_classify.call_args.kwargs["self_id"] == "BOT_SELF_999"


def test_toolset_openai_schema_cache_mutation_and_inplace_param_safety():
    """ToolSet.openai_schema isolates callers from cache poisoning and detects in-place parameter edits."""
    from astrbot.core.agent.tool import FunctionTool, ToolSet

    params = {
        "type": "object",
        "properties": {"q": {"type": "string", "_no_save": True}},
    }
    tool = FunctionTool(name="search", description="desc", parameters=params)
    ts = ToolSet([tool])

    first = ts.openai_schema(strip_local_flags=True)
    assert "_no_save" not in first[0]["function"]["parameters"]["properties"]["q"]

    # Mutate returned schema deeply; subsequent calls must NOT observe caller mutation.
    first[0]["function"]["strict"] = True
    first[0]["function"]["parameters"]["properties"]["injected"] = {"type": "integer"}
    second = ts.openai_schema(strip_local_flags=True)
    assert "strict" not in second[0]["function"]
    assert "injected" not in second[0]["function"]["parameters"]["properties"]

    # Mutate tool.parameters in place without reassigning tool.parameters; cache must invalidate.
    params["properties"]["limit"] = {"type": "integer"}
    third = ts.openai_schema(strip_local_flags=True)
    assert "limit" in third[0]["function"]["parameters"]["properties"]


def test_measure_canonical_prefix_keeps_leading_system_msgs_and_avoids_frozen_double_count():
    """measure_canonical_prefix preserves leading system messages and avoids double-counting frozen prefix."""
    from astrbot.core.companion.prompt_cache import (
        FrozenPrefixBundle,
        measure_canonical_prefix,
    )

    both_payload = {
        "system_prompt": "base system",
        "contexts": [
            {"role": "system", "content": "extra companion system"},
            {"role": "user", "content": "hello"},
        ],
    }
    only_base = {
        "system_prompt": "base system",
        "contexts": [{"role": "user", "content": "hello"}],
    }
    assert measure_canonical_prefix(both_payload) > measure_canonical_prefix(only_base)

    frozen = FrozenPrefixBundle(
        system_prompt="base system",
        canonical_tools=(),
    )
    wire_payload = {
        "messages": [
            {"role": "system", "content": "base system"},
            {"role": "user", "content": "hello"},
        ]
    }
    assert measure_canonical_prefix(wire_payload, frozen) == measure_canonical_prefix(
        wire_payload, None
    )


@pytest.mark.asyncio
async def test_companion_hooks_parallel_quote_reads_propagate_cancellation_and_overlap():
    """Parallel quoted read_source_fn overlaps concurrently, keeps order, and never swallows CancelledError."""
    from astrbot.core.agent.message import TextPart
    from astrbot.core.companion.evidence import COMPANION_EVIDENCE_HEADER
    from astrbot.core.companion.temporal import TemporalContextEntry
    from astrbot.core.companion_hooks import CompanionHooks

    hooks = object.__new__(CompanionHooks)
    hooks.active = True

    active_calls = 0
    max_concurrent = 0
    both_entered = asyncio.Event()

    async def slow_read_source(mid, *, event):
        nonlocal active_calls, max_concurrent
        active_calls += 1
        max_concurrent = max(max_concurrent, active_calls)
        if active_calls >= 2:
            both_entered.set()
        try:
            await asyncio.wait_for(both_entered.wait(), timeout=0.5)
        finally:
            active_calls -= 1
        return {"state": "available", "text": f"body-{mid}"}

    async def cancelling_read_source(mid, *, event):
        if mid == "q2":
            raise asyncio.CancelledError("cancelled quote lookup")
        return {"state": "available", "text": f"body-{mid}"}

    saved_entries = (
        TemporalContextEntry(
            text="t1", occurred_at="2026-01-01T00:00:00+00:00", source_kind="quote", message_id="q1"
        ),
        TemporalContextEntry(
            text="t2", occurred_at="2026-01-01T00:01:00+00:00", source_kind="quote", message_id="q2"
        ),
    )

    def _make_event(read_fn):
        ev = MagicMock()
        part = TextPart(text=COMPANION_EVIDENCE_HEADER + json.dumps({"memory": []}))
        part._no_save = True
        prep = SimpleNamespace(sources=(), current_id="cur", revision="r1")
        extras = {
            "_companion_prepared": prep,
            "_companion_hook_owner": hooks,
            "_companion_evidence_part": (hooks, prep, part),
            "_companion_evidence_data": {"memory": []},
            "_companion_injection_sources": (hooks, prep, ()),
            "_companion_memory_injection_sources": (hooks, prep, ()),
            "_companion_recall_spec": (hooks, prep, "query", saved_entries, "query", None),
        }
        ev.get_extra.side_effect = lambda k, default=None: extras.get(k, default)
        ev.set_extra.side_effect = lambda k, v: extras.__setitem__(k, v)
        ev.get_message_str.return_value = "query"
        hooks.context = SimpleNamespace(
            read_source=read_fn,
            companion=SimpleNamespace(
                memory=SimpleNamespace(recall=AsyncMock(return_value=[])),
            ),
            companion_memory_references=SimpleNamespace(issue=AsyncMock(return_value=())),
        )
        hooks._build_recall_kwargs = lambda **kw: kw
        hooks._format_evidence = lambda data: json.dumps(data)
        return ev

    # 1. Parallel overlap verified
    with patch("astrbot.core.companion_hooks.extends_preparation", return_value=True):
        ev_ok = _make_event(slow_read_source)
        await hooks.refresh_context(ev_ok, kind="memory")
    assert max_concurrent == 2

    # 2. CancelledError must propagate instead of being swallowed
    with patch("astrbot.core.companion_hooks.extends_preparation", return_value=True):
        ev_cancel = _make_event(cancelling_read_source)
        with pytest.raises(asyncio.CancelledError):
            await hooks.refresh_context(ev_cancel, kind="memory")


@pytest.mark.asyncio
async def test_stat_service_sqlite_sql_group_parity_and_non_sqlite_fallback(tmp_path):
    """SQLite SQL GROUP BY matches legacy Python aggregation and falls back cleanly on non-SQLite dialects."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy.ext.asyncio import AsyncSession

    from astrbot.core.db.po import ProviderStat
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.dashboard.services.stat_service import StatService

    db_file = tmp_path / "stats_parity.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        now_utc = datetime.now(timezone.utc).replace(minute=15, second=0, microsecond=0)
        rows = [
            ProviderStat(
                agent_type="internal",
                provider_id="p1",
                provider_model="m1",
                umo="u1",
                status="completed",
                token_input_other=100,
                token_input_cached=20,
                token_output=30,
                start_time=10.0,
                end_time=11.5,
                time_to_first_token=0.25,
                created_at=now_utc - timedelta(hours=1),
            ),
            ProviderStat(
                agent_type="internal",
                provider_id="p1",
                provider_model="m1",
                umo="u1",
                status="failed",
                token_input_other=50,
                token_input_cached=0,
                token_output=10,
                start_time=20.0,
                end_time=20.0,
                time_to_first_token=0.0,
                created_at=now_utc - timedelta(hours=1, minutes=5),
            ),
            ProviderStat(
                agent_type="internal",
                provider_id="p2",
                provider_model="m2",
                umo="u2",
                status="completed",
                token_input_other=200,
                token_input_cached=50,
                token_output=75,
                start_time=30.0,
                end_time=32.0,
                time_to_first_token=0.5,
                created_at=now_utc - timedelta(hours=25),
            ),
        ]
        async with db.get_db() as session:
            session.add_all(rows)
            await session.commit()

        svc_sql = StatService(db_helper=db, core_lifecycle=MagicMock(), config=MagicMock())
        sql_res = await svc_sql.get_provider_token_stats(days=3)

        # Force fallback path by simulating a non-SQLite dialect on AsyncSession.get_bind()
        svc_py = StatService(db_helper=db, core_lifecycle=MagicMock(), config=MagicMock())
        fake_pg_bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        with patch.object(AsyncSession, "get_bind", return_value=fake_pg_bind):
            py_res = await svc_py.get_provider_token_stats(days=3)

        assert sql_res == py_res
        assert sql_res["range_total_calls"] == 3
        assert sql_res["range_total_tokens"] == (150 + 60 + 325)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_aiocqhttp_http_api_fallback_and_terminate_cancels_inflight_friend_list():
    """HTTP-API configured CQHttp bots pass transport guard, and terminate() cancels inflight friend-list tasks."""
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = object.__new__(AiocqhttpAdapter)
    adapter.shutdown_event = asyncio.Event()
    adapter._conn_epoch = 0
    adapter._account_conn_epochs = {"12345": 1}
    adapter._friend_ids_cache = {}
    adapter._friend_list_inflight = {}

    http_bot = SimpleNamespace(
        _wsr_api_clients={},
        _api=SimpleNamespace(_http_api=SimpleNamespace(_api_root="http://127.0.0.1:5700")),
    )
    adapter.bot = http_bot
    # Should NOT raise PlatformSendBlocked when HTTP API is available
    adapter._ensure_transport_available(http_bot, self_id="12345")

    # Hanging get_friend_list task should be cancelled by terminate()
    started = asyncio.Event()

    async def hanging_fetch():
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(hanging_fetch())
    await started.wait()
    adapter._friend_list_inflight["12345"] = task
    adapter._close_reverse_ws_connections = AsyncMock()
    await adapter.terminate()
    await asyncio.sleep(0)
    assert task.cancelled()
    assert adapter._friend_list_inflight == {}
    assert adapter._account_conn_epochs == {}


@pytest.mark.asyncio
async def test_button_interaction_configure_flushes_and_isolates_previous_db(tmp_path):
    """Switching _ButtonCallbackRegistry.configure() flushes old DB writes and clears stale pending entries."""
    from astrbot.core.platform.button_interaction import _ButtonCallbackRegistry

    db1 = tmp_path / "btn_one.db"
    db2 = tmp_path / "btn_two.db"
    reg = _ButtonCallbackRegistry(max_cache_size=1)
    reg.configure(db1)
    tok1 = reg.register("act1", {"v": 1})
    tok2 = reg.register("act2", {"v": 2})

    # Reconfigure to a fresh DB; db1 must have flushed tok1/tok2 and pending writes must be cleared.
    reg.configure(db2)
    assert reg._pending_writes == {}

    reg_check = _ButtonCallbackRegistry(max_cache_size=4)
    reg_check.configure(db1)
    try:
        assert await reg_check.resolve_async(tok1) == ("act1", {"v": 1})
        assert await reg_check.resolve_async(tok2) == ("act2", {"v": 2})
    finally:
        reg.close()
        reg_check.close()


# ---------------------------------------------------------------------------
# Final Red-Team Hardening Round (8 concurrency/caching/boundary fixes)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_companion_hooks_policy_cache_verified_inside_begin_snapshot(tmp_path):
    """admit_direct and _admit_observation verify policy stamp INSIDE BEGIN on the same transaction."""
    from astrbot.core.companion.soul.service import ensure_companion_turn_context
    from astrbot.core.companion_hooks import CompanionHooks
    from astrbot.core.db.po import Preference
    from astrbot.core.star.star_handler import star_handlers_registry

    db = SQLiteDatabase(str(tmp_path / "policy_toctou.db"))
    await db.initialize()
    try:
        umo = "aiocqhttp:FriendMessage:owner_policy"
        hooks = object.__new__(CompanionHooks)
        hooks.active = True
        hooks.events = set()
        hooks.input_journal = object()

        call_log: list[tuple[str, int]] = []
        pinned_source_revs: list[str] = []

        class _FakeSources:
            database = db

            async def wait_for_source(self, event, identity):
                return True

            def _scope(self, event):
                return "scope-1"

            async def read_in_session(self, session, event, identity, *, revision=None):
                call_log.append(("read_in_session", id(session)))
                row = (
                    await session.execute(
                        text(
                            "SELECT value FROM preferences "
                            "WHERE scope='umo' AND scope_id=:umo AND key='session_service_config'"
                        ),
                        {"umo": umo},
                    )
                ).one_or_none()
                rev = "disabled" if (row and '"llm_enabled": false' in str(row[0]).lower()) else "enabled"
                pinned_source_revs.append(rev)
                return {
                    "state": "available",
                    "source_kind": "platform_message",
                    "sender_id": "owner_1",
                    "revision": rev,
                }

        ctx = SimpleNamespace(
            companion_hooks=hooks,
            companion_auth_generation=1,
            companion_configuration={},
            sources=_FakeSources(),
            get_config=lambda umo=None: {
                "provider_settings": {"enable": True},
                "plugin_set": ["*"],
            },
        )
        hooks.context = ctx

        class _FakeEvent:
            def __init__(self, *, private=True):
                self.unified_msg_origin = umo
                self.is_at_or_wake_command = False
                self._has_send_oper = False
                self.call_llm = False
                self._private = private
                self._extras: dict = {}
                self.message_obj = SimpleNamespace(
                    message_id="m_policy_1",
                    raw_message={"post_type": "message"},
                )

            def get_extra(self, key=None, default=None):
                return self._extras if key is None else self._extras.get(key, default)

            def set_extra(self, key, value):
                self._extras[key] = value

            def is_stopped(self):
                return False

            def is_private_chat(self):
                return self._private

            def get_sender_id(self):
                return "owner_1"

            def get_self_id(self):
                return "bot_1"

            def get_group_id(self):
                return "" if self._private else "grp_1"

            def get_message_type(self):
                return "FriendMessage" if self._private else "GroupMessage"

        fake_handler = SimpleNamespace(
            bound_instance=SimpleNamespace(services=SimpleNamespace(hooks=hooks))
        )

        # Seed enabled preferences
        async with db.get_db() as s:
            s.add(
                Preference(
                    scope="umo",
                    scope_id=umo,
                    key="session_service_config",
                    value={"val": {"llm_enabled": True}},
                )
            )
            s.add(
                Preference(
                    scope="global",
                    scope_id="global",
                    key="companion_autonomy_enabled",
                    value={"val": True},
                )
            )
            await s.commit()

        # Spy _read_session_policy_authority_version to verify it runs inside BEGIN on same session
        orig_read_ver = CompanionHooks._read_session_policy_authority_version
        mutate_before_snap = False
        mutate_after_snap = False

        async def _spy_read_ver(session):
            assert session.in_transaction(), "version check must run INSIDE BEGIN!"
            if mutate_before_snap:
                async with db.get_db() as w:
                    await w.execute(
                        text(
                            "UPDATE preferences SET value = :v "
                            "WHERE scope='umo' AND scope_id=:umo AND key='session_service_config'"
                        ),
                        {"v": json.dumps({"val": {"llm_enabled": False}}), "umo": umo},
                    )
                    await w.commit()
            ver = await orig_read_ver(session)
            call_log.append(("version_check", id(session)))
            if mutate_after_snap:
                async with db.get_db() as w:
                    await w.execute(
                        text(
                            "UPDATE preferences SET value = :v "
                            "WHERE scope='umo' AND scope_id=:umo AND key='session_service_config'"
                        ),
                        {"v": json.dumps({"val": {"llm_enabled": False}}), "umo": umo},
                    )
                    await w.commit()
            return ver

        ev = _FakeEvent(private=True)
        turn_ctx = ensure_companion_turn_context(ctx, ev)
        assert turn_ctx is not None

        with (
            patch.object(
                star_handlers_registry,
                "get_handlers_by_event_type",
                return_value=[fake_handler],
            ),
            patch.object(
                CompanionHooks,
                "_read_session_policy_authority_version",
                staticmethod(_spy_read_ver),
            ),
        ):
            # 1. Warm cache
            adm1 = await hooks.admit_direct(ev)
            assert adm1 is not None
            assert call_log[-2][0] == "version_check"
            assert call_log[-1][0] == "read_in_session"
            assert call_log[-2][1] == call_log[-1][1]

            # 2. Writer commits AFTER version_check pinned the snapshot:
            #    read_in_session MUST see the SAME pinned snapshot ("enabled"), never "disabled"!
            ev._extras.pop("_companion_direct_admission", None)
            mutate_after_snap = True
            adm2 = await hooks.admit_direct(ev)
            mutate_after_snap = False
            assert adm2 is not None
            assert adm2.revision == "enabled"

            # 3. Subsequent call sees the new snapshot version inside BEGIN -> rejects (None)!
            ev._extras.pop("_companion_direct_admission", None)
            adm3 = await hooks.admit_direct(ev)
            assert adm3 is None

            # 4. Re-enable and test writer committing AFTER BEGIN but BEFORE snapshot pin
            async with db.get_db() as w:
                await w.execute(
                    text(
                        "UPDATE preferences SET value = :v "
                        "WHERE scope='umo' AND scope_id=:umo AND key='session_service_config'"
                    ),
                    {"v": json.dumps({"val": {"llm_enabled": True}}), "umo": umo},
                )
                await w.commit()
            ev._extras.pop("_companion_direct_admission", None)
            assert await hooks.admit_direct(ev) is not None

            ev._extras.pop("_companion_direct_admission", None)
            mutate_before_snap = True
            adm_race = await hooks.admit_direct(ev)
            mutate_before_snap = False
            assert adm_race is None

            # 5. Also verify _admit_observation invalidates inside BEGIN snapshot
            ev_grp = _FakeEvent(private=False)
            turn_ctx_grp = ensure_companion_turn_context(ctx, ev_grp)
            assert turn_ctx_grp is not None
            assert await hooks._admit_observation(ev_grp, action=False) is True
            assert ("admit_observation_policies", umo) in turn_ctx_grp.preferences

            async with db.get_db() as w:
                await w.execute(
                    text(
                        "UPDATE preferences SET value = :v "
                        "WHERE scope='global' AND scope_id='global' AND key='companion_autonomy_enabled'"
                    ),
                    {"v": json.dumps({"val": False})},
                )
                await w.commit()

            ev_grp._extras.pop("_companion_group_admission", None)
            assert await hooks._admit_observation(ev_grp, action=False) is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_aiocqhttp_friend_cache_epoch_and_cancel_semantics():
    """friend_add prevents stale get_friend_list overwrite; terminate fails open; caller cancel propagates."""
    from aiocqhttp import Event

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = object.__new__(AiocqhttpAdapter)
    adapter.shutdown_event = asyncio.Event()
    adapter._conn_epoch = 0
    adapter._account_conn_epochs = {}
    adapter._friend_ids_cache = {}
    adapter._friend_list_inflight = {}
    adapter._friend_cache_epoch = {}
    adapter._close_reverse_ws_connections = AsyncMock()

    # Case 1: friend_add cancels inflight get_friend_list, bumps epoch, prevents stale cache write,
    # and caller receives False (not CancelledError).
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_fetch(action, **kw):
        started.set()
        await release.wait()
        return [{"user_id": 111}]

    adapter.bot = SimpleNamespace(call_action=_slow_fetch)
    ev = Event({"self_id": 100})
    check_task = asyncio.create_task(adapter._is_confirmed_non_friend(ev, "100", "222"))
    await started.wait()

    notice_ev = Event(
        {
            "post_type": "notice",
            "notice_type": "friend_add",
            "self_id": 100,
            "user_id": 222,
        }
    )
    await adapter.convert_message(notice_ev)
    assert adapter._friend_cache_epoch["100"] == 1
    assert await check_task is False
    assert "100" not in adapter._friend_ids_cache

    # Case 2: Uncancellable / already-returning stale fetch cannot overwrite cache after epoch bump
    started2 = asyncio.Event()
    release2 = asyncio.Event()

    async def _shielded_stale_fetch(action, **kw):
        started2.set()
        try:
            await release2.wait()
        except asyncio.CancelledError:
            # Simulate fetch having returned just before cancel took effect
            return [{"user_id": 111}]
        return [{"user_id": 111}]

    adapter.bot = SimpleNamespace(call_action=_shielded_stale_fetch)
    check_task2 = asyncio.create_task(adapter._is_confirmed_non_friend(ev, "100", "222"))
    await started2.wait()
    await adapter.convert_message(notice_ev)
    release2.set()
    assert await check_task2 is False
    assert "100" not in adapter._friend_ids_cache

    # Case 3: terminate() cancels shared inflight task cleanly without raising CancelledError to caller
    started3 = asyncio.Event()

    async def _hanging_fetch(action, **kw):
        started3.set()
        await asyncio.sleep(60)
        return [{"user_id": 111}]

    adapter.bot = SimpleNamespace(call_action=_hanging_fetch)
    check_task3 = asyncio.create_task(adapter._is_confirmed_non_friend(ev, "100", "222"))
    await started3.wait()
    await adapter.terminate()
    assert await check_task3 is False

    # Case 3b: Post-terminate calls fail open immediately without spawning get_friend_list
    post_term_calls = 0

    async def _post_term_fetch(action, **kw):
        nonlocal post_term_calls
        post_term_calls += 1
        return [{"user_id": 111}]

    adapter.bot = SimpleNamespace(call_action=_post_term_fetch)
    assert await adapter._is_confirmed_non_friend(ev, "100", "222") is False
    assert post_term_calls == 0

    # Reset shutdown_event to simulate a fresh adapter lifecycle for Cases 4 and 5
    adapter.shutdown_event = asyncio.Event()

    # Case 4: Caller's own cancellation MUST propagate CancelledError while shared task serves other callers
    started4 = asyncio.Event()
    release4 = asyncio.Event()

    async def _shared_fetch(action, **kw):
        started4.set()
        await release4.wait()
        return [{"user_id": 111}]

    adapter.bot = SimpleNamespace(call_action=_shared_fetch)
    caller_a = asyncio.create_task(adapter._is_confirmed_non_friend(ev, "100", "222"))
    caller_b = asyncio.create_task(adapter._is_confirmed_non_friend(ev, "100", "333"))
    await started4.wait()
    caller_a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller_a
    release4.set()
    assert await caller_b is True

    # Case 5: Two queued waiters + friend_add + immediate third caller starts a fresh epoch fetch
    adapter._friend_ids_cache.clear()
    fetch_calls = 0
    first_started = asyncio.Event()
    first_release = asyncio.Event()
    second_started = asyncio.Event()

    async def _epoch_fetch(action, **kw):
        nonlocal fetch_calls
        fetch_calls += 1
        if fetch_calls == 1:
            first_started.set()
            await first_release.wait()
            return [{"user_id": 111}]
        second_started.set()
        return [{"user_id": 111}, {"user_id": 222}]

    adapter.bot = SimpleNamespace(call_action=_epoch_fetch)
    waiter_1 = asyncio.create_task(adapter._is_confirmed_non_friend(ev, "100", "222"))
    waiter_2 = asyncio.create_task(adapter._is_confirmed_non_friend(ev, "100", "333"))
    await first_started.wait()
    await adapter.convert_message(notice_ev)
    # Immediately start a third caller after friend_add before old waiters resume
    waiter_3_friend = asyncio.create_task(
        adapter._is_confirmed_non_friend(ev, "100", "222")
    )
    waiter_3_stranger = asyncio.create_task(
        adapter._is_confirmed_non_friend(ev, "100", "444")
    )
    await second_started.wait()
    first_release.set()
    assert await waiter_1 is False
    assert await waiter_2 is False
    assert await waiter_3_friend is False
    assert await waiter_3_stranger is True
    assert fetch_calls == 2


@pytest.mark.asyncio
async def test_button_interaction_logs_errors_lockfree_configure_and_close(tmp_path):
    """_ButtonCallbackRegistry logs worker failures, avoids holding _lock on DDL, eliminates configure TOCTOU, and closes cleanly."""
    from astrbot.core.platform import button_interaction as bi

    db1 = tmp_path / "btn_h1.db"
    db2 = tmp_path / "btn_h2.db"
    reg = bi._ButtonCallbackRegistry(max_cache_size=4)
    try:
        reg.configure(db1)

        # 1. Worker exceptions must be logged rather than silently lost when _last_write_future is overwritten
        with (
            patch.object(
                reg,
                "_persist_token_sync",
                side_effect=[sqlite3.OperationalError("simulated disk error"), None],
            ),
            patch.object(bi.logger, "exception") as mock_log_exc,
        ):
            reg.register("fail_act", {"k": 1})
            reg.register("ok_act", {"k": 2})
            reg.flush(timeout=5.0)
            assert mock_log_exc.call_count == 1

        # 2. configure() must NOT hold _lock during sqlite3.connect / DDL
        in_connect = threading.Event()
        release_connect = threading.Event()
        real_connect = sqlite3.connect
        lock_acquired_during_connect = False

        def _slow_connect(path, *args, **kwargs):
            if Path(path) == db2:
                in_connect.set()
                release_connect.wait(timeout=3.0)
            return real_connect(path, *args, **kwargs)

        with patch.object(bi.sqlite3, "connect", side_effect=_slow_connect):
            cfg_thread = threading.Thread(target=reg.configure, args=(db2,))
            cfg_thread.start()
            assert in_connect.wait(timeout=2.0)
            acquired = reg._lock.acquire(blocking=False)
            if acquired:
                lock_acquired_during_connect = True
                reg._lock.release()
            release_connect.set()
            cfg_thread.join(timeout=5.0)
            assert not cfg_thread.is_alive()
        assert lock_acquired_during_connect is True

        # 3. Concurrent register() during configure() drain targets the NEW db, never the old db
        db3 = tmp_path / "btn_h3.db"
        worker_entered = threading.Event()
        release_worker = threading.Event()
        real_persist = bi._ButtonCallbackRegistry._persist_token_sync

        def _gated_persist(path, token, payload):
            if path == db2:
                worker_entered.set()
                release_worker.wait(timeout=3.0)
            return real_persist(path, token, payload)

        with patch.object(
            bi._ButtonCallbackRegistry, "_persist_token_sync", staticmethod(_gated_persist)
        ):
            tok_old = reg.register("old_db_act", {"db": 2})
            assert worker_entered.wait(timeout=2.0)
            cfg_thread2 = threading.Thread(target=reg.configure, args=(db3,))
            cfg_thread2.start()
            # Wait until configure() has atomically pivoted _db_path to db3
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with reg._lock:
                    if reg._db_path == db3:
                        break
                await asyncio.sleep(0.005)
            assert reg._db_path == db3
            tok_new = reg.register("new_db_act", {"db": 3})
            release_worker.set()
            cfg_thread2.join(timeout=5.0)
            assert not cfg_thread2.is_alive()
            reg.flush(timeout=5.0)

        check_old = bi._ButtonCallbackRegistry()
        check_new = bi._ButtonCallbackRegistry()
        try:
            check_old.configure(db2)
            check_new.configure(db3)
            assert await check_old.resolve_async(tok_old) == ("old_db_act", {"db": 2})
            with pytest.raises(ValueError):
                await check_old.resolve_async(tok_new)
            assert await check_new.resolve_async(tok_new) == ("new_db_act", {"db": 3})
        finally:
            check_old.close()
            check_new.close()
    finally:
        reg.close()
    assert reg._writer_executor is None


@pytest.mark.asyncio
async def test_listen_music_cancel_during_open_closes_handle_and_removes_part(tmp_path):
    """Cancelling during part_path.open('wb') shields the open, closes the handle, and deletes .part."""
    media_mod = pytest.importorskip("data.plugins.astrbot_plugin_listen_music.core.media")
    pipeline = media_mod.MediaStore(session=MagicMock(), media_dir=tmp_path)
    limits = media_mod.MediaLimits(
        max_bytes=1024 * 1024,
        max_duration_ms=600_000,
        download_timeout_seconds=30,
    )

    open_entered = threading.Event()
    release_open = threading.Event()
    opened_handles: list = []
    orig_open = Path.open

    def _slow_part_open(self, *args, **kwargs):
        if str(self).endswith(".part"):
            open_entered.set()
            release_open.wait(timeout=3.0)
            fh = orig_open(self, *args, **kwargs)
            opened_handles.append(fh)
            return fh
        return orig_open(self, *args, **kwargs)

    class _FakeResp:
        status = 200
        headers = {"Content-Type": "audio/mp4"}

        class _Content:
            async def iter_chunked(self, size):
                yield b"abc"

        content = _Content()

    @asynccontextmanager
    async def _fake_get(*args, **kwargs):
        yield _FakeResp()

    with (
        patch.object(media_mod, "is_safe_bilibili_url", return_value=True),
        patch.object(media_mod, "safe_bilibili_get", side_effect=_fake_get),
        patch.object(Path, "open", _slow_part_open),
    ):
        dl_task = asyncio.create_task(
            pipeline._download_one(
                "https://upos-sz-mirror.bilivideo.com/test.m4s",
                headers={},
                fallback_mime="audio/mp4",
                token="song_open_cancel",
                limits=limits,
            )
        )
        assert await asyncio.to_thread(open_entered.wait, 2.0)
        dl_task.cancel()
        # Let cancel propagate into shielded open, then release the worker thread
        await asyncio.sleep(0.02)
        release_open.set()
        with pytest.raises(asyncio.CancelledError):
            await dl_task

    assert len(opened_handles) == 1
    assert opened_handles[0].closed is True
    assert not (tmp_path / ".song_open_cancel.part").exists()


def test_plugin_service_atomic_write_stale_stat_guard_and_mutation_isolation(tmp_path):
    """PluginService uses atomic os.replace, prevents stale reader cache overwrite, and isolates mutations."""
    import os as _os

    from astrbot.dashboard.services.plugin_service import PluginService

    pjson = tmp_path / "plugins_hardened.json"
    orig_data = [{"name": "p1", "meta": {"stars": 10}}]

    # 1. Atomic write via os.replace
    replace_calls: list[tuple[str, str]] = []
    real_replace = _os.replace

    def _spy_replace(src, dst):
        replace_calls.append((str(src), str(dst)))
        return real_replace(src, dst)

    with patch("astrbot.dashboard.services.plugin_service.os.replace", side_effect=_spy_replace):
        PluginService.save_plugin_cache(str(pjson), orig_data, md5="m1")
    assert len(replace_calls) == 1
    assert Path(replace_calls[0][0]).parent == pjson.parent
    assert Path(replace_calls[0][1]) == pjson.resolve()

    # 2. Mutating caller's input after save_plugin_cache or output after load_plugin_cache cannot poison cache
    orig_data[0]["meta"]["stars"] = 999
    loaded1 = PluginService.load_plugin_cache(str(pjson))
    assert loaded1 == [{"name": "p1", "meta": {"stars": 10}}]
    loaded1[0]["meta"]["stars"] = -1
    loaded1.append({"name": "poison"})
    loaded2 = PluginService.load_plugin_cache(str(pjson))
    assert loaded2 == [{"name": "p1", "meta": {"stars": 10}}]

    # 3. Stale-stat guard: paused reader finishing after newer save_plugin_cache must NOT overwrite _PLUGIN_CACHE_MEM
    PluginService._PLUGIN_CACHE_MEM.pop(PluginService._cache_mem_key(str(pjson)), None)
    reader_in_load = threading.Event()
    release_reader = threading.Event()
    real_json_loads = json.loads

    def _slow_json_loads(s, *args, **kwargs):
        data = real_json_loads(s, *args, **kwargs)
        reader_in_load.set()
        release_reader.wait(timeout=3.0)
        return data

    reader_out: list = []

    def _run_reader():
        with patch("astrbot.dashboard.services.plugin_service.json.loads", side_effect=_slow_json_loads):
            reader_out.append(PluginService.load_plugin_cache(str(pjson)))

    t_reader = threading.Thread(target=_run_reader)
    t_reader.start()
    assert reader_in_load.wait(timeout=2.0)

    # Concurrent newer save while reader is still holding old JSON
    PluginService.save_plugin_cache(str(pjson), [{"name": "v2"}], md5="m2")
    release_reader.set()
    t_reader.join(timeout=5.0)
    assert not t_reader.is_alive()

    # Cache must serve v2 from memory (not clobbered by stale reader's v1 and without re-parsing)!
    with patch(
        "astrbot.dashboard.services.plugin_service.json.loads",
        side_effect=AssertionError("expected warm v2 cache hit"),
    ):
        assert PluginService.load_cached_md5(str(pjson)) == "m2"
        assert PluginService.load_plugin_cache(str(pjson)) == [{"name": "v2"}]


@pytest.mark.asyncio
async def test_desk_mri_hooks_avoids_eager_plugin_import_and_supports_loaded_fallback(monkeypatch):
    """invoke_auto_place_dream_on_desk returns False without eager import when plugin is unloaded."""
    import sys as _sys

    from astrbot.core.companion import desk_mri_hooks

    desk_mri_hooks.clear_desk_mri_hooks()
    monkeypatch.delitem(_sys.modules, desk_mri_hooks._LEGACY_PLUGIN_MODULE, raising=False)

    placed = await desk_mri_hooks.invoke_auto_place_dream_on_desk(
        object(), "cat", {"dream_id": "d1"}
    )
    assert placed is False
    assert desk_mri_hooks._LEGACY_PLUGIN_MODULE not in _sys.modules

    # Loaded module fallback works when already in sys.modules
    calls: list[tuple] = []

    async def _fake_auto_place(store, pid, dream, *, directory=None):
        calls.append((pid, dream["dream_id"], directory))

    monkeypatch.setitem(
        _sys.modules,
        desk_mri_hooks._LEGACY_PLUGIN_MODULE,
        SimpleNamespace(auto_place_dream_on_desk=_fake_auto_place),
    )
    placed2 = await desk_mri_hooks.invoke_auto_place_dream_on_desk(
        object(), "cat", {"dream_id": "d2"}
    )
    assert placed2 is True
    assert calls == [("cat", "d2", None)]


def test_toolset_openai_schema_distinguishes_bool_and_int_in_cache():
    """ToolSet.openai_schema cache comparison must not confuse False/0, True/1, or 1/1.0."""
    params = {
        "type": "object",
        "properties": {
            "flag": {"type": "boolean", "default": False},
            "count": {"type": "integer", "default": 1},
            "pair": {"type": "array", "default": [False, 1]},
        },
    }
    tool = FunctionTool(name="typed_tool", description="desc", parameters=params)
    ts = ToolSet([tool])

    out1 = ts.openai_schema()
    assert out1[0]["function"]["parameters"]["properties"]["flag"]["default"] is False
    assert out1[0]["function"]["parameters"]["properties"]["count"]["default"] == 1
    assert type(out1[0]["function"]["parameters"]["properties"]["count"]["default"]) is int

    # Mutate False -> 0, 1 -> True, and list elements [False, 1] -> [0, True]
    params["properties"]["flag"]["default"] = 0
    params["properties"]["count"]["default"] = True
    params["properties"]["pair"]["default"] = [0, True]

    out2 = ts.openai_schema()
    p2 = out2[0]["function"]["parameters"]["properties"]
    assert type(p2["flag"]["default"]) is int and p2["flag"]["default"] == 0
    assert type(p2["count"]["default"]) is bool and p2["count"]["default"] is True
    assert type(p2["pair"]["default"][0]) is int and type(p2["pair"]["default"][1]) is bool

    # Also distinguish int 1 vs float 1.0
    params["properties"]["flag"]["default"] = 1
    _ = ts.openai_schema()
    params["properties"]["flag"]["default"] = 1.0
    out3 = ts.openai_schema()
    assert type(out3[0]["function"]["parameters"]["properties"]["flag"]["default"]) is float


def test_drawing_catalog_atomic_load_snapshot_prevents_mixed_revisions(tmp_path):
    """DrawingCatalog._load returns (entries, by_id, by_exact) atomically so resolve never mixes revisions."""
    from astrbot.core.drawing_catalog import DrawingCatalog

    bundled = tmp_path / "bundled_atomic.json"
    bundled.write_text(
        json.dumps(
            {
                "artists": [{"id": "a1", "name": "Alpha", "tag": "alpha_tag"}],
                "combos": [],
            }
        ),
        encoding="utf-8",
    )
    cat = DrawingCatalog(tmp_path / "empty", bundled=bundled)
    entries, by_id, by_exact = cat._load()
    assert len(entries) == 1
    assert "artist:a1" in by_id
    assert "alpha" in by_exact

    # Even if self._by_id / self._by_exact are swapped right after _load returns,
    # resolve() uses the atomic tuple returned by _load().
    orig_load = cat._load

    def _load_and_mutate_attrs():
        snap = orig_load()
        cat._by_id = {}
        cat._by_exact = {}
        return snap

    with patch.object(cat, "_load", side_effect=_load_and_mutate_attrs):
        assert cat.resolve("artist:a1")["prompt"] == "artist:alpha_tag"
    # Reload fresh catalog and test exact-name lookup under same concurrent attribute mutation
    cat2 = DrawingCatalog(tmp_path / "empty", bundled=bundled)
    orig_load2 = cat2._load

    def _load2_and_mutate_attrs():
        snap = orig_load2()
        cat2._by_id = {}
        cat2._by_exact = {}
        return snap

    with patch.object(cat2, "_load", side_effect=_load2_and_mutate_attrs):
        assert cat2.resolve("Alpha")["id"] == "artist:a1"


@pytest.mark.asyncio
async def test_burst_history_cancellable_to_thread_is_bounded_and_isolates_default_pool():
    """Repeated cancelled _cancellable_to_thread calls stay bounded to 1 worker and leave default pool free."""
    gate_entered = threading.Event()
    release_gate = threading.Event()
    active = 0
    max_active = 0
    executed: list[int] = []
    lock = threading.Lock()

    def _work(idx: int):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            executed.append(idx)
        try:
            if idx == 0:
                gate_entered.set()
                release_gate.wait(timeout=3.0)
            return idx
        finally:
            with lock:
                active -= 1

    tasks = [asyncio.create_task(burst._cancellable_to_thread(_work, i)) for i in range(5)]
    assert await asyncio.to_thread(gate_entered.wait, 2.0)

    # Default thread pool must remain completely responsive while burst worker is blocked
    assert await asyncio.wait_for(asyncio.to_thread(lambda: "default_ok"), timeout=1.0) == "default_ok"

    # Under _MAX_INFLIGHT_PARSES == 2, tasks 0 and 1 are admitted (task 0 running, task 1 queued),
    # while tasks 2..4 are rejected immediately with None without filling the queue.
    assert await asyncio.gather(*tasks[2:]) == [None, None, None]

    # Cancel admitted tasks 0 and 1 while task 0 is running; queued task 1 skips before executing.
    for t in tasks[:2]:
        t.cancel()
    for t in tasks[:2]:
        with pytest.raises(asyncio.CancelledError):
            await t

    release_gate.set()
    await asyncio.wait_for(
        asyncio.wrap_future(burst._PARSE_EXECUTOR.submit(lambda: None)), timeout=2.0
    )
    # After admitted tasks finish/release, a fresh submission executes normally on the single worker.
    assert await asyncio.wait_for(burst._cancellable_to_thread(_work, 4), timeout=2.0) == 4
    assert max_active == 1
    assert executed == [0, 4]


def test_openai_source_skips_wire_prefix_drift_tracking_for_empty_conversation_id():
    """Stateless calls with conversation_id=None or empty string must not share key '' or emit false drift."""
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    provider = object.__new__(ProviderOpenAIOfficial)
    recorded: list[dict] = []

    class _FakeObs:
        enabled = True

        def record_transport_meta(self, **kwargs):
            recorded.append(kwargs)

    obs = _FakeObs()
    p1 = {"model": "gpt-test", "messages": [{"role": "system", "content": "prompt-A"}]}
    p2 = {"model": "gpt-test", "messages": [{"role": "system", "content": "prompt-B"}]}

    provider._record_wire_prefix_telemetry(p1, None, obs)
    provider._record_wire_prefix_telemetry(p2, None, obs)
    provider._record_wire_prefix_telemetry(p1, "", obs)
    provider._record_wire_prefix_telemetry(p2, "   ", obs)

    assert all(item["prefix_hash_drift"] is False for item in recorded)
    assert getattr(provider, "_last_wire_prefix_hashes", {}) == {}

    # Real conversation_id still tracks drift properly
    provider._record_wire_prefix_telemetry(p1, "conv-1", obs)
    provider._record_wire_prefix_telemetry(p2, "conv-1", obs)
    assert recorded[-2]["prefix_hash_drift"] is False
    assert recorded[-1]["prefix_hash_drift"] is True
    assert "conv-1" in provider._last_wire_prefix_hashes


@pytest.mark.asyncio
async def test_companion_hooks_shared_session_mutation_and_rollback_isolation(tmp_path):
    """Shared-session admit_direct invalidates on in-session Preference mutation and never poisons committed cache on rollback."""
    from astrbot.core.companion.soul.service import ensure_companion_turn_context
    from astrbot.core.companion_hooks import CompanionHooks
    from astrbot.core.db.po import Preference
    from astrbot.core.star.star_handler import star_handlers_registry

    db = SQLiteDatabase(str(tmp_path / "shared_session_policy.db"))
    await db.initialize()
    try:
        umo = "aiocqhttp:FriendMessage:owner_shared_sess"
        hooks = object.__new__(CompanionHooks)
        hooks.active = True
        hooks.events = set()
        hooks.input_journal = object()

        class _FakeSources:
            database = db

            async def wait_for_source(self, event, identity):
                return True

            def _scope(self, event):
                return "scope-shared"

            async def read_in_session(self, session, event, identity, *, revision=None):
                return {
                    "state": "available",
                    "source_kind": "platform_message",
                    "sender_id": "owner_1",
                    "revision": "rev-1",
                }

        ctx = SimpleNamespace(
            companion_hooks=hooks,
            companion_auth_generation=1,
            companion_configuration={},
            sources=_FakeSources(),
            get_config=lambda umo=None: {
                "provider_settings": {"enable": True},
                "plugin_set": ["*"],
            },
        )
        hooks.context = ctx

        class _FakeEvent:
            unified_msg_origin = umo
            is_at_or_wake_command = False
            _has_send_oper = False
            call_llm = False
            message_obj = SimpleNamespace(
                message_id="m_shared_1",
                raw_message={"post_type": "message"},
            )

            def __init__(self):
                self._extras: dict = {}

            def get_extra(self, key=None, default=None):
                return self._extras if key is None else self._extras.get(key, default)

            def set_extra(self, key, value):
                self._extras[key] = value

            def is_stopped(self):
                return False

            def is_private_chat(self):
                return True

            def get_sender_id(self):
                return "owner_1"

            def get_self_id(self):
                return "bot_1"

            def get_group_id(self):
                return ""

            def get_message_type(self):
                return "FriendMessage"

        fake_handler = SimpleNamespace(
            bound_instance=SimpleNamespace(services=SimpleNamespace(hooks=hooks))
        )

        async with db.get_db() as s:
            s.add(
                Preference(
                    scope="umo",
                    scope_id=umo,
                    key="session_service_config",
                    value={"val": {"llm_enabled": True}},
                )
            )
            await s.commit()

        ev = _FakeEvent()
        ensure_companion_turn_context(ctx, ev)

        with patch.object(
            star_handlers_registry,
            "get_handlers_by_event_type",
            return_value=[fake_handler],
        ):
            # 1. Warm committed session=None cache
            assert await hooks.admit_direct(ev) is not None

            # 2. Shared session reads enabled, then mutates Preference in-session -> MUST reject!
            async with db.get_db() as shared:
                await shared.execute(text("BEGIN"))
                ev._extras.pop("_companion_direct_admission", None)
                assert await hooks.admit_direct(ev, session=shared) is not None

                await shared.execute(
                    text(
                        "UPDATE preferences SET value = :v "
                        "WHERE scope='umo' AND scope_id=:umo AND key='session_service_config'"
                    ),
                    {"v": json.dumps({"val": {"llm_enabled": False}}), "umo": umo},
                )
                ev._extras.pop("_companion_direct_admission", None)
                assert await hooks.admit_direct(ev, session=shared) is None

                # 3. Roll back the shared session!
                await shared.rollback()

            # 4. Unrelated committed bump advances authority_stamp to the version shared saw before rollback;
            #    session=None MUST still see committed llm_enabled=True (never the rolled-back False)!
            async with db.get_db() as other:
                await other.execute(
                    text(
                        "UPDATE _companion_authority_stamp SET version = version + 1 WHERE id = 1"
                    )
                )
                await other.commit()
            ev._extras.pop("_companion_direct_admission", None)
            assert await hooks.admit_direct(ev) is not None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_button_interaction_submit_failure_sync_drain_and_close_ordering(tmp_path):
    """submit() failure never leaks _pending_writes, configure() drains in-flight sync writes, and close() orders cleanly."""
    from astrbot.core.platform import button_interaction as bi

    db1 = tmp_path / "btn_sync1.db"
    db2 = tmp_path / "btn_sync2.db"
    reg = bi._ButtonCallbackRegistry(max_cache_size=4)
    try:
        reg.configure(db1)

        # 1. If executor.submit raises, _pending_writes must not retain a leaked entry
        with patch.object(reg, "_get_writer") as mock_gw:
            mock_gw.return_value.submit.side_effect = RuntimeError("executor down")
            with pytest.raises(RuntimeError, match="executor down"):
                reg.register("leak_check", {"k": 1})
        assert reg._pending_writes == {}

        # 2. configure(db2) waits for an in-flight synchronous (no-event-loop) register() targeting db1
        sync_entered = threading.Event()
        release_sync = threading.Event()
        sync_finished = threading.Event()
        real_persist = bi._ButtonCallbackRegistry._persist_token_sync

        def _slow_sync(path, token, payload):
            if path == db1:
                sync_entered.set()
                release_sync.wait(timeout=3.0)
            res = real_persist(path, token, payload)
            if path == db1:
                sync_finished.set()
            return res

        def _sync_register():
            reg.register("sync_act", {"sync": True})

        with patch.object(
            bi._ButtonCallbackRegistry, "_persist_token_sync", staticmethod(_slow_sync)
        ):
            t_sync = threading.Thread(target=_sync_register)
            t_sync.start()
            assert await asyncio.to_thread(sync_entered.wait, 2.0)

            cfg_done = threading.Event()

            def _run_cfg():
                reg.configure(db2)
                cfg_done.set()

            t_cfg = threading.Thread(target=_run_cfg)
            t_cfg.start()
            # configure() must wait until sync write to db1 completes
            await asyncio.sleep(0.05)
            assert not cfg_done.is_set()
            release_sync.set()
            assert await asyncio.to_thread(cfg_done.wait, 3.0)
            assert sync_finished.is_set()
            t_sync.join(timeout=3.0)
            t_cfg.join(timeout=3.0)

        # 3. configure(db3) immediately followed by close() while draining async write finishes cleanly
        db3 = tmp_path / "btn_sync3.db"
        reg.register("before_close", {"ok": True})
        reg.configure(db3)
        reg.close(wait=True)
        assert reg._writer_executor is None
    finally:
        reg.close()


@pytest.mark.asyncio
async def test_listen_music_double_cancel_during_open_closes_unclaimed_handle(tmp_path):
    """Double cancellation returns before late open finishes; late worker closes handle and unlinks .part."""
    media_mod = pytest.importorskip("data.plugins.astrbot_plugin_listen_music.core.media")
    pipeline = media_mod.MediaStore(session=MagicMock(), media_dir=tmp_path)
    limits = media_mod.MediaLimits(
        max_bytes=1024 * 1024,
        max_duration_ms=600_000,
        download_timeout_seconds=30,
    )

    open_entered = threading.Event()
    release_open = threading.Event()
    worker_exited = threading.Event()
    cleaned = threading.Event()
    unlink = media_mod._unlink_with_retry

    def observe_cleanup(path, *args):
        result = unlink(path, *args)
        if worker_exited.is_set() and result and path.suffix == ".part":
            cleaned.set()
        return result

    opened_handles: list = []
    orig_open = Path.open

    def _slow_open(self, *args, **kwargs):
        if str(self).endswith(".part"):
            open_entered.set()
            release_open.wait(timeout=3.0)
            try:
                fh = orig_open(self, *args, **kwargs)
                opened_handles.append(fh)
                return fh
            finally:
                worker_exited.set()
        return orig_open(self, *args, **kwargs)

    class _FakeResp:
        status = 200
        headers = {"Content-Type": "audio/mp4"}

        class _Content:
            async def iter_chunked(self, size):
                yield b"abc"

        content = _Content()

    @asynccontextmanager
    async def _fake_get(*args, **kwargs):
        yield _FakeResp()

    with (
        patch.object(media_mod, "is_safe_bilibili_url", return_value=True),
        patch.object(media_mod, "safe_bilibili_get", side_effect=_fake_get),
        patch.object(Path, "open", _slow_open),
        patch.object(media_mod, "_unlink_with_retry", observe_cleanup),
    ):
        dl_task = asyncio.create_task(
            pipeline._download_one(
                "https://upos-sz-mirror.bilivideo.com/test2.m4s",
                headers={},
                fallback_mime="audio/mp4",
                token="song_double_cancel",
                limits=limits,
            )
        )
        assert await asyncio.to_thread(open_entered.wait, 2.0)
        # First cancel enters except CancelledError -> gather(open_task)
        dl_task.cancel()
        await asyncio.sleep(0.01)
        # Second cancel interrupts gather(open_task) and forces outer dl_task to return BEFORE open finishes!
        dl_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(dl_task, timeout=2.0)
        # Only now release the late background open worker and wait for it to finish.
        release_open.set()
        assert await asyncio.to_thread(worker_exited.wait, 2.0)
        assert await asyncio.to_thread(cleaned.wait, 2.0)

    assert len(opened_handles) == 1
    assert opened_handles[0].closed is True
    assert not (tmp_path / ".song_double_cancel.part").exists()


def test_plugin_service_lockfree_replace_case_normalization_and_delete_eviction(tmp_path):
    """save_plugin_cache does not hold _PLUGIN_CACHE_LOCK during os.replace, normalizes path case, and evicts on delete."""
    import os as _os

    from astrbot.dashboard.services.plugin_service import PluginService

    pjson = tmp_path / "MixedCasePlugins.json"
    PluginService.save_plugin_cache(str(pjson), [{"name": "v1"}], md5="m1")

    # 1. os.replace runs without holding _PLUGIN_CACHE_LOCK so readers never stall behind retry backoff
    lock_free_during_replace = False
    real_replace = _os.replace

    def _spy_replace(src, dst):
        nonlocal lock_free_during_replace
        acquired = PluginService._PLUGIN_CACHE_LOCK.acquire(blocking=False)
        if acquired:
            lock_free_during_replace = True
            PluginService._PLUGIN_CACHE_LOCK.release()
        return real_replace(src, dst)

    with patch("astrbot.dashboard.services.plugin_service.os.replace", side_effect=_spy_replace):
        PluginService.save_plugin_cache(str(pjson), [{"name": "v2"}], md5="m2")
    assert lock_free_during_replace is True

    # 2. Differently-cased path on Windows maps to the exact same cache key
    alt_case = str(pjson).lower() if str(pjson) != str(pjson).lower() else str(pjson).upper()
    if _os.path.normcase(str(pjson)) == _os.path.normcase(alt_case):
        assert PluginService._cache_mem_key(str(pjson)) == PluginService._cache_mem_key(alt_case)
        assert PluginService.load_plugin_cache(alt_case) == [{"name": "v2"}]

    # 3. Deleting the file evicts the stale entry from _PLUGIN_CACHE_MEM
    pjson.unlink()
    assert PluginService.load_plugin_cache(str(pjson)) is None
    assert PluginService._cache_mem_key(str(pjson)) not in PluginService._PLUGIN_CACHE_MEM


def test_toolset_openai_schema_isolates_sets_and_caches_ordered_dicts():
    """ToolSet._clone_schema_value isolates mutable sets (including 0/False) and preserves OrderedDict cache hits."""
    from collections import OrderedDict

    # 1. Set mutation & {False} vs {0}
    tags = {False}
    tool_set_param = FunctionTool(
        name="set_tool",
        description="d",
        parameters={"type": "object", "properties": {"x": {"default": tags}}},
    )
    ts = ToolSet([tool_set_param])
    _ = ts.openai_schema()
    saved_tags = ts._openai_schema_cache[(False, False)][1][0]["properties"]["x"]["default"]
    assert saved_tags is not tags
    assert ToolSet._schema_values_equal({False}, {0}) is False
    tags.clear()
    tags.add(0)
    out2 = ts.openai_schema()
    val = next(iter(out2[0]["function"]["parameters"]["properties"]["x"]["default"]))
    assert type(val) is int and val == 0

    # 2. OrderedDict parameters preserve exact type in saved_params and hit cache on second call
    od = OrderedDict([("type", "object"), ("properties", OrderedDict([("a", {"type": "string"})]))])
    tool_od = FunctionTool(name="od_tool", description="d", parameters=od)
    ts_od = ToolSet([tool_od])
    out_od1 = ts_od.openai_schema()
    with patch(
        "astrbot.core.agent.tool.canonicalize_tool_schemas",
        side_effect=AssertionError("expected OrderedDict schema cache hit"),
    ):
        out_od2 = ts_od.openai_schema()
    assert out_od2 == out_od1


def test_burst_history_and_button_atexit_clean_subprocess_and_loop_close(tmp_path):
    """Verify closed-loop burst cancellation emits zero callback errors and real subprocess atexit exits cleanly."""
    import gc
    import subprocess
    import sys

    # 1. Cancelled _cancellable_to_thread when loop closes before slow background thread finishes
    started = threading.Event()
    release = threading.Event()
    loop_errors: list = []

    def _slow_parse():
        started.set()
        release.wait(timeout=2.0)
        raise ValueError("late background failure")

    loop = asyncio.new_event_loop()
    loop.set_exception_handler(lambda _l, ctx: loop_errors.append(ctx))
    try:
        async def _run_and_cancel():
            t = asyncio.create_task(burst._cancellable_to_thread(_slow_parse))
            await asyncio.to_thread(started.wait, 2.0)
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t

        loop.run_until_complete(_run_and_cancel())
    finally:
        loop.close()
    release.set()
    time.sleep(0.05)
    gc.collect()
    assert loop_errors == []

    # 2. Real subprocess exit exercises atexit hooks for button_interaction and burst_history
    db_path = tmp_path / "atexit_subproc.db"
    code = (
        "import asyncio\n"
        "from astrbot.core.platform import button_interaction as bi\n"
        "from astrbot.core.companion import burst_history as bh\n"
        f"bi.configure_button_callback_registry({str(db_path)!r})\n"
        "async def main():\n"
        "    tok = bi.encode_button_callback('act', {'x': 1})\n"
        "    res = await bh._cancellable_to_thread(lambda v: v + 1, 41)\n"
        "    assert tok.startswith('astrbot:') and res == 42\n"
        "asyncio.run(main())\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"


# ===========================================================================
# Wave 2: Final Deterministic Negative & Barrier Regression Coverage
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("double_cancel", [False, True])
@pytest.mark.parametrize("renamed", [False, True])
async def test_listen_music_finalize_cancel_cleans_part_and_output(
    tmp_path, double_cancel, renamed
):
    """Single or double cancellation during finalize rename leaves neither .part nor output behind."""
    media_mod = pytest.importorskip("data.plugins.astrbot_plugin_listen_music.core.media")
    pipeline = media_mod.MediaStore(session=MagicMock(), media_dir=tmp_path)
    limits = media_mod.MediaLimits(
        max_bytes=1024 * 1024,
        max_duration_ms=600_000,
        download_timeout_seconds=30,
    )

    entered_replace = threading.Event()
    release_replace = threading.Event()
    replace_done = threading.Event()
    cleaned = threading.Event()
    unlink = media_mod._unlink_with_retry

    def observe_cleanup(path, *args):
        result = unlink(path, *args)
        if replace_done.is_set() and result and path == output_path:
            cleaned.set()
        return result

    orig_replace = media_mod._windows_atomic_replace

    def _slow_replace(src, dst):
        if renamed:
            orig_replace(src, dst)
        entered_replace.set()
        release_replace.wait(timeout=3.0)
        try:
            if not renamed:
                orig_replace(src, dst)
        except FileNotFoundError:
            # Cancellation may already have removed the source before rename.
            cleaned.set()
            raise
        finally:
            replace_done.set()

    class _FakeResp:
        status = 200
        headers = {"Content-Type": "audio/mp4"}

        class _Content:
            async def iter_chunked(self, size):
                yield b"audio-bytes"

        content = _Content()

    @asynccontextmanager
    async def _fake_get(*args, **kwargs):
        yield _FakeResp()

    token = f"fin_cancel_{int(double_cancel)}"
    part_path = tmp_path / f".{token}.part"
    output_path = tmp_path / f"{token}.m4a"
    with (
        patch.object(media_mod, "is_safe_bilibili_url", return_value=True),
        patch.object(media_mod, "safe_bilibili_get", side_effect=_fake_get),
        patch.object(media_mod, "_windows_atomic_replace", side_effect=_slow_replace),
        patch.object(media_mod, "_unlink_with_retry", observe_cleanup),
    ):
        dl_task = asyncio.create_task(
            pipeline._download_one(
                "https://upos-sz-mirror.bilivideo.com/fin.m4s",
                headers={},
                fallback_mime="audio/mp4",
                token=token,
                limits=limits,
            )
        )
        assert await asyncio.to_thread(entered_replace.wait, 2.0)
        assert output_path.is_file() is renamed
        assert part_path.is_file() is not renamed
        dl_task.cancel()
        if double_cancel:
            await asyncio.sleep(0.01)
            dl_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(dl_task, timeout=2.0)
            release_replace.set()
            assert await asyncio.to_thread(replace_done.wait, 2.0)
            assert await asyncio.to_thread(cleaned.wait, 2.0)
        else:
            await asyncio.sleep(0.01)
            release_replace.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(dl_task, timeout=2.0)
            assert replace_done.is_set()

    assert not part_path.exists()
    assert not output_path.exists()


@pytest.mark.asyncio
async def test_listen_music_finalize_preserves_primary_error_and_normal_output(tmp_path):
    """Normal finalize produces output cleanly; primary OSError is mapped without masking."""
    media_mod = pytest.importorskip("data.plugins.astrbot_plugin_listen_music.core.media")
    pipeline = media_mod.MediaStore(session=MagicMock(), media_dir=tmp_path)
    limits = media_mod.MediaLimits(
        max_bytes=1024 * 1024,
        max_duration_ms=600_000,
        download_timeout_seconds=30,
    )

    class _FakeResp:
        status = 200
        headers = {"Content-Type": "audio/mp4"}

        class _Content:
            async def iter_chunked(self, size):
                yield b"good-audio"

        content = _Content()

    @asynccontextmanager
    async def _fake_get(*args, **kwargs):
        yield _FakeResp()

    with (
        patch.object(media_mod, "is_safe_bilibili_url", return_value=True),
        patch.object(media_mod, "safe_bilibili_get", side_effect=_fake_get),
    ):
        ok = await pipeline._download_one(
            "https://upos-sz-mirror.bilivideo.com/ok.m4s",
            headers={},
            fallback_mime="audio/mp4",
            token="fin_ok",
            limits=limits,
        )
    assert ok.path == tmp_path / "fin_ok.m4a"
    assert ok.path.read_bytes() == b"good-audio"

    with (
        patch.object(media_mod, "is_safe_bilibili_url", return_value=True),
        patch.object(media_mod, "safe_bilibili_get", side_effect=_fake_get),
        patch.object(
            media_mod,
            "_windows_atomic_replace",
            side_effect=OSError("rename denied"),
        ),
    ):
        with pytest.raises(media_mod.MediaDownloadError):
            await pipeline._download_one(
                "https://upos-sz-mirror.bilivideo.com/fail.m4s",
                headers={},
                fallback_mime="audio/mp4",
                token="fin_fail",
                limits=limits,
            )
    assert not (tmp_path / ".fin_fail.part").exists()
    assert not (tmp_path / "fin_fail.m4a").exists()


@pytest.mark.asyncio
async def test_backup_service_does_not_negative_cache_transient_manifest_none(tmp_path):
    """A transient None manifest must not be negatively cached for an unchanged valid ZIP."""
    from astrbot.dashboard.services.backup_service import BackupService

    svc = BackupService.__new__(BackupService)
    svc.backup_dir = str(tmp_path)
    svc.chunked_uploads = SimpleNamespace(ensure_cleanup_task_started=lambda: None)
    svc._manifest_cache = {}
    svc._manifest_cache_dir = svc.backup_dir
    svc._manifest_cache_lock = threading.Lock()

    zpath = tmp_path / "transient.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps({"origin": "exported", "astrbot_version": "4.29.4"}),
        )

    real_manifest = BackupService.get_backup_manifest
    calls = 0

    def _flaky_manifest(self_arg, path):
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return real_manifest(self_arg, path)

    with patch.object(BackupService, "get_backup_manifest", _flaky_manifest):
        first = await svc.list_backups_async(page=1, page_size=10)
        assert first["total"] == 0
        # Same (filename, mtime_ns, size) must retry instead of hitting a cached None.
        second = await svc.list_backups_async(page=1, page_size=10)
        assert second["total"] == 1
        assert calls == 2
        # Third call hits the positive cache.
        third = await svc.list_backups_async(page=1, page_size=10)
        assert third["total"] == 1
        assert calls == 2

    # Deleting the archive skips it and purges its cache entry.
    zpath.unlink()
    after_del = await svc.list_backups_async(page=1, page_size=10)
    assert after_del["total"] == 0
    assert svc._manifest_cache == {}


@pytest.mark.asyncio
async def test_aiocqhttp_ws_ownership_guard_routing_keys_and_perf_timing():
    """Late-exiting old WS cannot evict new WS; explicit self_id enforces exact str key; convert_ms is sub-ms float."""
    import aiocqhttp as aiocqhttp_mod
    from aiocqhttp import Event

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )
    from astrbot.core.platform_state import PlatformSendBlocked

    adapter = AiocqhttpAdapter(
        platform_config={"id": "qq-test", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 0},
        platform_settings={},
        event_queue=asyncio.Queue(),
    )
    adapter.shutdown_event = asyncio.Event()

    ws_a = SimpleNamespace(closed=False)
    ws_b = SimpleNamespace(closed=False)

    class _FakeWSProxy:
        def __init__(self, self_id: str, obj):
            self.headers = {"X-Self-ID": self_id}
            self._obj = obj

        def _get_current_object(self):
            return self._obj

    # 1. Ownership guard: old ws_a exiting after ws_b replaced it must NOT delete ws_b.
    adapter.bot._wsr_api_clients["10001"] = ws_b
    with patch.object(aiocqhttp_mod, "websocket", _FakeWSProxy("10001", ws_a)):
        adapter.bot._remove_wsr_api_client()
    assert adapter.bot._wsr_api_clients.get("10001") is ws_b

    # Active ws_b exiting cleans itself up normally.
    with patch.object(aiocqhttp_mod, "websocket", _FakeWSProxy("10001", ws_b)):
        adapter.bot._remove_wsr_api_client()
    assert "10001" not in adapter.bot._wsr_api_clients

    # 2. Real CQHttp(use_ws_reverse=True) defaults HttpApi(_api_root=None): guard must be LIVE.
    assert getattr(getattr(adapter.bot, "_api", None), "_http_api", None) is not None
    assert not getattr(adapter.bot._api._http_api, "_api_root", None)

    for bad_clients in ({}, {"*": ws_a}, {10001: ws_a}):
        adapter.bot._wsr_api_clients = dict(bad_clients)
        with pytest.raises(PlatformSendBlocked):
            adapter._ensure_transport_available(adapter.bot, self_id="10001")

    adapter.bot._wsr_api_clients = {"10001": ws_b}
    adapter._ensure_transport_available(adapter.bot, self_id="10001")
    # Wildcard client still works when no explicit self_id is given.
    adapter.bot._wsr_api_clients = {"*": ws_a}
    adapter._ensure_transport_available(adapter.bot, self_id=None)

    # 3. _dispatch_incoming attaches monotonic recv_ns and positive sub-ms perf_counter convert_ms.
    dispatched: list = []

    async def _fast_convert(_ev):
        return SimpleNamespace()

    async def _record_msg(abm):
        dispatched.append(abm)

    adapter.convert_message = _fast_convert
    adapter.handle_msg = _record_msg
    await adapter._dispatch_incoming("private", Event({"post_type": "message"}))
    assert len(dispatched) == 1
    assert isinstance(dispatched[0]._adapter_recv_ns, int)
    assert dispatched[0]._adapter_recv_ns > 0
    assert isinstance(dispatched[0]._adapter_convert_ms, float)
    assert dispatched[0]._adapter_convert_ms > 0.0


@pytest.mark.asyncio
async def test_angel_eye_timeout_retry_replaces_block_and_depth3_reply_invalidates():
    """Timeout->recovery keeps exactly 1 new supplement block in chain & message_str; depth-3 Reply edits invalidate."""
    ee = pytest.importorskip("data.plugins.astrbot_plugin_angel_eye.core.event_enrichment")
    rcs = pytest.importorskip(
        "data.plugins.astrbot_plugin_angel_eye.services.rich_content_service"
    )

    attempts = 0

    class _TimeoutThenOkApi:
        async def call_action(self, action, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise asyncio.TimeoutError("simulated timeout")
            return {
                "messages": [
                    {
                        "message": [
                            {"type": "text", "data": {"text": "resolved-body"}}
                        ]
                    }
                ]
            }

    resolver = rcs.RichContentResolver()
    extras: dict = {}
    msg_obj = SimpleNamespace(
        message=[Plain(text="看下这个")],
        message_str="看下这个",
        raw_message={"message": [{"type": "forward", "data": {"id": "fwd-to-ok"}}]},
    )
    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:77",
        bot=SimpleNamespace(api=_TimeoutThenOkApi()),
        message_obj=msg_obj,
        message_str="看下这个",
        get_platform_name=lambda: "aiocqhttp",
        get_messages=lambda: event.message_obj.message,
        get_group_id=lambda: "77",
        get_extra=extras.get,
        set_extra=extras.__setitem__,
    )

    first = await ee.enrich_event(event, resolver, resolve_remote=True)
    assert attempts == 1
    assert sum(1 for s in first if s.startswith("[消息自带内容补充]\n")) == 1
    assert "读取超时" in event.message_str or "读取失败" in event.message_str

    # Expire RichContentResolver's 15s timeout cooldown so the second call retries the remote API.
    resolver._cache.clear()
    second = await ee.enrich_event(event, resolver, resolve_remote=True)
    assert attempts == 2
    chain_supps = [
        c.text
        for c in event.get_messages()
        if isinstance(c, Plain) and c.text.startswith("[消息自带内容补充]\n")
    ]
    assert len(chain_supps) == 1
    assert "resolved-body" in chain_supps[0]
    assert event.message_str.count("[消息自带内容补充]\n") == 1
    assert "resolved-body" in event.message_str
    assert "读取超时" not in event.message_str
    assert "读取失败" not in event.message_str
    assert sum(1 for s in second if s.startswith("[消息自带内容补充]\n")) == 1

    # Third call hits cache.
    await ee.enrich_event(event, resolver, resolve_remote=True)
    assert attempts == 2

    # Depth-3 nested Reply in-place mutation invalidates _component_fingerprint.
    leaf_plain = Plain(text="leaf-v1")
    r3 = Reply(id="3", chain=[leaf_plain], message_str="leaf-v1")
    r2 = Reply(id="2", chain=[r3], message_str="r2")
    r1 = Reply(id="1", chain=[r2], message_str="r1")
    r_extras: dict = {}
    r_resolver = SimpleNamespace(
        enrich_chain=AsyncMock(side_effect=lambda bot, chain, scope, budget: chain)
    )
    r_event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:88",
        bot=object(),
        message_obj=SimpleNamespace(
            message=[r1, Plain(text="top")],
            message_str="top",
            raw_message={"message": [{"type": "text", "data": {"text": "top"}}]},
        ),
        message_str="top",
        get_platform_name=lambda: "aiocqhttp",
        get_messages=lambda: r_event.message_obj.message,
        get_group_id=lambda: "88",
        get_extra=r_extras.get,
        set_extra=r_extras.__setitem__,
    )
    await ee.enrich_event(r_event, r_resolver, resolve_remote=True)
    c1 = r_resolver.enrich_chain.await_count
    leaf_plain.text = "leaf-v2-mutated"
    await ee.enrich_event(r_event, r_resolver, resolve_remote=True)
    assert r_resolver.enrich_chain.await_count > c1


@pytest.mark.asyncio
async def test_plugin_service_install_sources_lock_prevents_lost_updates():
    """Concurrent persist/refresh/remove on PluginService serialize read-modify-write without lost updates."""
    from astrbot.dashboard.services.plugin_service import PluginService

    svc = PluginService.__new__(PluginService)
    svc._install_sources_lock = asyncio.Lock()
    store: dict[str, dict] = {
        "p_keep": {"root_dir_name": "p_keep", "repo": "https://example.com/keep"},
        "p_del": {"root_dir_name": "p_del", "repo": "https://example.com/del"},
    }

    async def _get_sources():
        snap = {k: dict(v) for k, v in store.items()}
        await asyncio.sleep(0)
        return snap

    async def _save_sources(records):
        await asyncio.sleep(0)
        store.clear()
        store.update({k: dict(v) for k, v in records.items()})

    svc.get_plugin_install_sources = _get_sources
    svc.save_plugin_install_sources = _save_sources
    svc.resolve_registry_name = AsyncMock(return_value="official")
    svc.build_install_source_record = lambda plugin, payload, **kw: {
        "root_dir_name": plugin.root_dir_name,
        "repo": kw.get("repo_url") or "",
    }
    plugins = {
        "p_new": SimpleNamespace(root_dir_name="p_new", name="p_new"),
        "p_upd": SimpleNamespace(root_dir_name="p_upd", name="p_upd"),
    }
    svc.find_plugin_by_name = lambda name: plugins.get(name)

    await asyncio.gather(
        svc.persist_plugin_install_source(
            {"name": "p_new"},
            {"repo": "https://example.com/new"},
            fallback_method="repository",
            repo_url="https://example.com/new",
            download_url="",
        ),
        svc.refresh_plugin_install_source_after_update(
            "p_upd",
            {
                "record": {"root_dir_name": "p_upd", "repo": "https://example.com/upd"},
                "market_plugin": {"id": "m_upd"},
            },
        ),
        svc.remove_plugin_install_source("p_del"),
    )

    assert "p_del" not in store
    assert set(store.keys()) == {"p_keep", "p_new", "p_upd"}


@pytest.mark.asyncio
async def test_button_interaction_clears_cache_guards_stale_read_and_warns_drain_timeout(
    tmp_path,
):
    """configure(db2) clears _cache, blocks stale old-DB reads from polluting _cache, and logs drain timeout."""
    from astrbot.core.platform import button_interaction as bi

    db1 = tmp_path / "btn_iso1.db"
    db2 = tmp_path / "btn_iso2.db"
    reg = bi._ButtonCallbackRegistry(max_cache_size=4)
    try:
        reg.configure(db1)
        tok = reg.register("old_act", {"v": 1})
        reg.flush(timeout=5.0)
        assert reg.resolve(tok) == ("old_act", {"v": 1})

        # 1. configure(db2) clears memory cache and isolates old token.
        reg.configure(db2)
        assert len(reg._cache) == 0
        with pytest.raises(ValueError):
            reg.resolve(tok)

        # 2. Late _load_from_db from db1 completing after configure(db1->db2) must not pollute db2 _cache.
        reg.configure(db1)
        reg._cache.clear()
        orig_loads = json.loads
        in_loads = threading.Event()
        release_loads = threading.Event()

        def _paused_loads(s, *args, **kwargs):
            in_loads.set()
            release_loads.wait(timeout=3.0)
            return orig_loads(s, *args, **kwargs)

        with patch.object(bi.json, "loads", side_effect=_paused_loads):
            t_read = threading.Thread(target=lambda: reg._load_from_db(tok))
            t_read.start()
            assert await asyncio.to_thread(in_loads.wait, 2.0)
            reg.configure(db2)
            release_loads.set()
            t_read.join(timeout=3.0)
            assert not t_read.is_alive()

        assert tok not in reg._cache

        # 3. Drain timeout logs logger.warning instead of swallowing silently.
        db3 = tmp_path / "btn_iso3.db"
        fake_fut = MagicMock()
        fake_fut.result.side_effect = TimeoutError("stuck writer")
        with reg._lock:
            reg._last_write_future = fake_fut
        with patch.object(bi.logger, "warning") as mock_warn:
            reg.configure(db3)
        assert mock_warn.call_count >= 1
    finally:
        reg.close()


@pytest.mark.asyncio
async def test_tool_loop_runner_isolates_non_json_prefix_measurement():
    """Non-JSON payload fields (e.g. bytes) never crash _iter_llm_responses; prefix len is recorded as None."""
    runner = ToolLoopAgentRunner()
    req = ProviderRequest(
        prompt="hi",
        contexts=[{"role": "user", "content": "hi"}],
    )
    provider = _ScriptedProvider(
        [
            LLMResponse(
                role="assistant",
                completion_text="ok",
                usage=TokenUsage(input_other=1, output=1),
            )
        ]
    )
    event = _make_runner_event()
    await runner.reset(
        provider=provider,
        request=req,
        run_context=ContextWrapper(context=SimpleNamespace(event=event, context=None)),
        tool_executor=_NormalToolExecutor(),
        agent_hooks=_DummyHooks(),
        streaming=False,
    )
    with patch(
        "astrbot.core.companion.prompt_cache.measure_canonical_prefix",
        side_effect=TypeError("Object of type bytes is not JSON serializable"),
    ):
        async for _ in runner.step_until_done(max_step=2):
            pass

    assert runner.done()
    assert event.get_extra("_companion_canonical_prefix_length") is None


def test_toolset_openai_schema_preserves_business_property_names():
    """strip_local_flags=True preserves cache_control/_no_save under properties/$defs/anyOf while stripping schema flags."""
    tool = FunctionTool(
        name="biz_tool",
        description="desc",
        parameters={
            "type": "object",
            "cache_control": {"type": "ephemeral"},
            "_no_save": True,
            "properties": {
                "cache_control": {"type": "string", "_no_save": True},
                "_no_save": {"type": "boolean"},
                "choice": {
                    "anyOf": [
                        {
                            "type": "object",
                            "cache_control": {"type": "ephemeral"},
                            "properties": {
                                "cache_control": {"type": "string"},
                                "keep": {"type": "integer"},
                            },
                        }
                    ]
                },
            },
            "$defs": {
                "Sub": {
                    "type": "object",
                    "_no_save": True,
                    "properties": {
                        "_no_save": {"type": "string"},
                        "cache_control": {"type": "string"},
                    },
                }
            },
        },
    )
    ts = ToolSet([tool])
    schema = ts.openai_schema(strip_local_flags=True)[0]["function"]["parameters"]

    # Schema-layer flags are stripped.
    assert "cache_control" not in schema
    assert "_no_save" not in schema
    assert "_no_save" not in schema["properties"]["cache_control"]
    assert "cache_control" not in schema["properties"]["choice"]["anyOf"][0]
    assert "_no_save" not in schema["$defs"]["Sub"]

    # Business parameter names inside properties / anyOf / $defs are preserved.
    assert "cache_control" in schema["properties"]
    assert "_no_save" in schema["properties"]
    assert "cache_control" in schema["properties"]["choice"]["anyOf"][0]["properties"]
    assert "keep" in schema["properties"]["choice"]["anyOf"][0]["properties"]
    assert "_no_save" in schema["$defs"]["Sub"]["properties"]
    assert "cache_control" in schema["$defs"]["Sub"]["properties"]


@pytest.mark.asyncio
async def test_desk_mri_hooks_clues_and_artwork_lifecycle(tmp_path, monkeypatch):
    """Verify register/fallback/clear for read_recent_desk_clue_records & append_desk_artwork, plus sleep/share seams."""
    import sys as _sys

    from astrbot.core.companion import desk_mri_hooks
    from astrbot.core.companion.owner_share_choice import place_artwork

    desk_mri_hooks.clear_desk_mri_hooks()
    monkeypatch.delitem(_sys.modules, desk_mri_hooks._LEGACY_PLUGIN_MODULE, raising=False)

    # Empty state: safe defaults without eager plugin import.
    assert desk_mri_hooks.read_recent_desk_clue_records(tmp_path / "hub.json") == []
    assert await desk_mri_hooks.append_desk_artwork(object()) is False
    assert desk_mri_hooks._LEGACY_PLUGIN_MODULE not in _sys.modules

    # Explicit registration wins.
    recorded_art: list[dict] = []

    async def _fake_append(ctx, **kw):
        recorded_art.append(kw)
        return True

    desk_mri_hooks.register_desk_mri_hooks(
        read_recent_desk_clue_records=lambda path, **kw: [("note", "clue-1")],
        append_desk_artwork=_fake_append,
    )
    try:
        assert desk_mri_hooks.read_recent_desk_clue_records(tmp_path / "hub.json") == [
            ("note", "clue-1")
        ]
        # Verify owner_share_choice.place_artwork routes via desk_mri_hooks.
        store = SimpleNamespace(choose_local_artwork=MagicMock(return_value=True))
        art = SimpleNamespace(original=AsyncMock(return_value=b"png-bytes"))
        impulse = SimpleNamespace(persona_id="cat")
        choice = SimpleNamespace(text="look at this")
        assert await place_artwork(object(), store, impulse, art, choice, None) is True
        assert len(recorded_art) == 1
        assert recorded_art[0]["persona_id"] == "cat"
    finally:
        desk_mri_hooks.clear_desk_mri_hooks()

    assert desk_mri_hooks.read_recent_desk_clue_records(tmp_path / "hub.json") == []
    assert await desk_mri_hooks.append_desk_artwork(object()) is False

    # Lazy sys.modules fallback works when plugin module is already loaded.
    monkeypatch.setitem(
        _sys.modules,
        desk_mri_hooks._LEGACY_PLUGIN_MODULE,
        SimpleNamespace(
            read_recent_desk_clue_records=lambda path, **kw: [("music", "fallback")],
            append_desk_artwork=AsyncMock(return_value=True),
        ),
    )
    assert desk_mri_hooks.read_recent_desk_clue_records(tmp_path / "hub.json") == [
        ("music", "fallback")
    ]
    assert await desk_mri_hooks.append_desk_artwork(object()) is True


@pytest.mark.asyncio
async def test_companion_hooks_unbegun_session_and_concurrent_reads_cancel(tmp_path):
    """Unbegun shared session skips policy cache; _read_sources_concurrently isolates Exception and cancels siblings on CancelledError."""
    from astrbot.core.companion.soul.service import ensure_companion_turn_context
    from astrbot.core.companion_hooks import CompanionHooks
    from astrbot.core.db.po import Preference
    from astrbot.core.star.star_handler import star_handlers_registry

    # 1. _read_sources_concurrently exception isolation & cancel propagation
    async def _mixed_read(sid, *, event):
        if sid == "bad":
            raise ValueError("single bad source")
        return {"ok": sid}

    res = await CompanionHooks._read_sources_concurrently(
        _mixed_read, ["bad", "good"], event=None
    )
    assert res == {"bad": None, "good": {"ok": "good"}}

    sibling_cancelled = asyncio.Event()

    async def _child_cancel(sid, *, event):
        if sid == "boom":
            await asyncio.sleep(0.01)
            raise asyncio.CancelledError()
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            sibling_cancelled.set()
            raise

    t0 = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        await CompanionHooks._read_sources_concurrently(
            _child_cancel, ["boom", "slow"], event=None
        )
    assert sibling_cancelled.is_set()
    assert time.monotonic() - t0 < 0.5

    outer_cancelled: set[str] = set()

    async def _all_slow(sid, *, event):
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            outer_cancelled.add(sid)
            raise

    outer_task = asyncio.create_task(
        CompanionHooks._read_sources_concurrently(_all_slow, ["s1", "s2"], event=None)
    )
    await asyncio.sleep(0.02)
    outer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer_task
    assert outer_cancelled == {"s1", "s2"}

    # 2. Unbegun shared session skips policy cache read/write and queries Preference directly
    db = SQLiteDatabase(str(tmp_path / "unbegun_policy.db"))
    await db.initialize()
    try:
        umo = "aiocqhttp:FriendMessage:owner_unbegun"
        hooks = object.__new__(CompanionHooks)
        hooks.active = True
        hooks.events = set()
        hooks.input_journal = object()

        class _FakeSources:
            database = db

            async def wait_for_source(self, event, identity):
                return True

            def _scope(self, event):
                return "scope-u"

            async def read_in_session(self, session, event, identity, *, revision=None):
                return {
                    "state": "available",
                    "source_kind": "platform_message",
                    "sender_id": "owner_1",
                    "revision": "rev-1",
                }

        ctx = SimpleNamespace(
            companion_hooks=hooks,
            companion_auth_generation=1,
            companion_configuration={},
            sources=_FakeSources(),
            get_config=lambda umo=None: {
                "provider_settings": {"enable": True},
                "plugin_set": ["*"],
            },
        )
        hooks.context = ctx
        class _HashableEvent:
            unified_msg_origin = umo
            is_at_or_wake_command = False
            _has_send_oper = False
            call_llm = False
            message_obj = SimpleNamespace(message_id="m_u1", raw_message={"post_type": "message"})

            def __init__(self):
                self._extras: dict = {}

            def get_extra(self, k=None, d=None):
                return self._extras if k is None else self._extras.get(k, d)

            def set_extra(self, k, v):
                self._extras[k] = v

            def is_stopped(self):
                return False

            def is_private_chat(self):
                return True

            def get_sender_id(self):
                return "owner_1"

            def get_self_id(self):
                return "bot_1"

            def get_group_id(self):
                return ""

            def get_message_type(self):
                return "FriendMessage"

        ev = _HashableEvent()
        fake_handler = SimpleNamespace(
            bound_instance=SimpleNamespace(services=SimpleNamespace(hooks=hooks))
        )
        async with db.get_db() as s:
            s.add(
                Preference(
                    scope="umo",
                    scope_id=umo,
                    key="session_service_config",
                    value={"val": {"llm_enabled": True}},
                )
            )
            await s.commit()

        turn_ctx = ensure_companion_turn_context(ctx, ev)
        assert turn_ctx is not None
        ver_calls = 0
        orig_ver = CompanionHooks._read_session_policy_authority_version

        async def _count_ver(session):
            nonlocal ver_calls
            ver_calls += 1
            return await orig_ver(session)

        with (
            patch.object(
                star_handlers_registry,
                "get_handlers_by_event_type",
                return_value=[fake_handler],
            ),
            patch.object(
                CompanionHooks,
                "_read_session_policy_authority_version",
                staticmethod(_count_ver),
            ),
        ):
            async with db.get_db() as unbegun:
                assert not unbegun.in_transaction()
                assert await hooks.admit_direct(ev, session=unbegun) is not None
                assert ver_calls == 0
                key = ("admit_direct_policies_shared", umo)
                assert key not in turn_ctx.preferences

            async with db.get_db() as shared, shared.begin() as tx:
                await shared.execute(text("BEGIN"))
                assert await hooks.admit_direct(ev, session=shared) is not None
                cached = turn_ctx.preferences[key]
                assert cached[0]() is shared and cached[1]() is tx
                assert await hooks.admit_direct(ev, session=shared) is not None
                assert ver_calls == 2
                assert turn_ctx.preferences[key] is cached
    finally:
        await db.close()


def test_source_manager_bounded_memo_and_set_normalization():
    """_session_ro_json_memo caps at 512 entries and _normalize_component_json_value handles set/frozenset."""
    from astrbot.core.source_manager import (
        _SESSION_RO_JSON_MEMO_MAX_ENTRIES,
        _normalize_component_json_value,
        _session_ro_json_memo,
    )

    tx = object()
    session = SimpleNamespace(
        info={},
        sync_session=SimpleNamespace(get_transaction=lambda: tx),
    )
    memo = _session_ro_json_memo(session)
    assert memo is not None
    assert _SESSION_RO_JSON_MEMO_MAX_ENTRIES == 512
    for i in range(600):
        memo[f"k{i}"] = i
    assert len(memo) == 512
    # Existing key can still be updated.
    memo["k0"] = 999
    assert memo["k0"] == 999
    assert "k599" not in memo

    norm = _normalize_component_json_value(
        {"s": {1}, "fs": frozenset(["a"])}, lambda v: v
    )
    assert norm == {"s": [1], "fs": ["a"]}


def test_burst_history_inflight_parse_cap_and_release():
    """_submit_parse_task enforces _MAX_INFLIGHT_PARSES == 2 and releases count back to 0."""
    entered = threading.Event()
    release = threading.Event()

    def _block():
        entered.set()
        release.wait(timeout=3.0)
        return "done"

    f1 = burst._submit_parse_task(_block)
    assert f1 is not None
    assert entered.wait(timeout=2.0)
    f2 = burst._submit_parse_task(lambda: "queued")
    assert f2 is not None
    f3 = burst._submit_parse_task(lambda: "rejected")
    assert f3 is None

    release.set()
    assert f1.result(timeout=3.0) == "done"
    assert f2.result(timeout=3.0) == "queued"
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with burst._PARSE_EXECUTOR_LOCK:
            if burst._INFLIGHT_PARSE_COUNT == 0:
                break
        time.sleep(0.01)
    with burst._PARSE_EXECUTOR_LOCK:
        assert burst._INFLIGHT_PARSE_COUNT == 0


@pytest.mark.asyncio
async def test_history_preflight_reuse_negatives_transform_and_exposure():
    """Verify negative controls for preflight reuse: same-text-different-binding, visual transform elif, stamp change, and exposure accumulation."""
    from collections import OrderedDict

    from astrbot.core.agent.message import HistorySourceBinding, Message, TextPart
    from astrbot.core.companion import vector_index as vi_mod
    from astrbot.core.companion.history import (
        HistorySources,
        _PreflightHistorySnapshot,
    )
    from astrbot.core.companion.soul.service import ensure_companion_turn_context

    rev1 = "a" * 64
    rev2 = "b" * 64
    b1 = HistorySourceBinding("scope-1", "p1", (("m1", rev1),), True)
    b2 = HistorySourceBinding("scope-1", "p1", (("m2", rev2),), True)
    msg1 = Message(role="user", content=[TextPart(text="same text")])
    msg1._source_binding = b1
    msg1_diff_binding = Message(role="user", content=[TextPart(text="same text")])
    msg1_diff_binding._source_binding = b2
    msg1_visual_copy = Message(role="user", content=[TextPart(text="same text [visual]")])
    msg1_visual_copy._source_binding = b1
    prepared = SimpleNamespace(sources=(), current_id="m1")

    def _make_harness():
        snap = _PreflightHistorySnapshot(
            sqlite_stamp=("stamp", 1),
            scope="scope-1",
            persona="p1",
            conversation_id="cid-1",
            scope_epoch=0,
            prepared=prepared,
            replacement=None,
            msg_ids=(id(msg1),),
            binding_ids=(id(b1),),
            injected=frozenset(),
            core=frozenset(),
            journal=frozenset(),
            adjacent=frozenset(),
            group_word_refs=None,
            desk_hub_version=None,
            references=frozenset({("m1", rev1)}),
            external=frozenset(),
            live_external=frozenset(),
            result=[msg1],
            checked={("m1", rev1): True},
            live_allowed={},
            external_allowed={},
            native_authorized=True,
            timeline_verified=None,
            binding_permissions={id(b1): (b1, True)},
        )
        sources_stub = SimpleNamespace(_scope=lambda _e: "scope-1", external_source_policies={})
        ctx = SimpleNamespace(
            companion_soul=None,
            companion_auth_generation=0,
            companion_configuration={},
            sources=sources_stub,
        )
        extras: dict[str, object] = {
            "_companion_prepared": prepared,
            "_trace_persona_id": "p1",
            "_companion_conversation_id": "cid-1",
        }
        ev = SimpleNamespace(
            get_extra=extras.get,
            set_extra=extras.__setitem__,
            get_message_type=lambda: "FriendMessage",
            get_group_id=lambda: "",
            get_sender_id=lambda: "u1",
        )
        turn_ctx = ensure_companion_turn_context(ctx, ev)
        turn_ctx.preflight_history = snap
        h = HistorySources.__new__(HistorySources)
        h.database = object()
        h.authority = SimpleNamespace(context=ctx)
        h.sources = sources_stub
        h._authority_epochs = OrderedDict()
        h._boot_nonce = "n"
        h._read_cache = SimpleNamespace(
            scope_epoch=lambda _s: 0, invalidate_scope=lambda _s: None
        )
        return h, ev

    # 1. Transformed message copy (same binding identity) hits elif branch and accumulates exposure.
    h1, ev1 = _make_harness()
    h1._lineage_inputs = lambda *_a, **_kw: (_ for _ in ()).throw(
        AssertionError("elif transform reuse should skip _lineage_inputs")
    )
    with (
        patch.object(vi_mod, "_authority_commit_stamp", return_value=("stamp", 1)),
        patch.object(vi_mod, "_authority_stamp_matches", return_value=True),
    ):
        out_t = await h1._provider_view_uncached(ev1, [msg1_visual_copy], record_exposure=True)
    assert out_t == [msg1_visual_copy]
    assert ("m1", rev1) in h1._authority_epochs["cid-1"].exposed_native

    # 2. Same text with different binding MUST invalidate preflight and fall back to _lineage_inputs.
    h2, ev2 = _make_harness()
    fallback_hit = False

    def _fallback_sentinel(*_a, **_kw):
        nonlocal fallback_hit
        fallback_hit = True
        raise RuntimeError("FALLBACK_REACHED")

    h2._lineage_inputs = _fallback_sentinel
    with (
        patch.object(vi_mod, "_authority_commit_stamp", return_value=("stamp", 1)),
        patch.object(vi_mod, "_authority_stamp_matches", return_value=True),
        pytest.raises(RuntimeError, match="FALLBACK_REACHED"),
    ):
        await h2._provider_view_uncached(ev2, [msg1_diff_binding], record_exposure=True)
    assert fallback_hit is True

    # 3. sqlite_stamp mismatch MUST invalidate preflight and fall back to _lineage_inputs.
    h3, ev3 = _make_harness()
    fallback_hit3 = False

    def _fallback_sentinel3(*_a, **_kw):
        nonlocal fallback_hit3
        fallback_hit3 = True
        raise RuntimeError("STAMP_FALLBACK")

    h3._lineage_inputs = _fallback_sentinel3
    with (
        patch.object(vi_mod, "_authority_commit_stamp", return_value=("stamp", 2)),
        patch.object(vi_mod, "_authority_stamp_matches", return_value=False),
        pytest.raises(RuntimeError, match="STAMP_FALLBACK"),
    ):
        await h3._provider_view_uncached(ev3, [msg1], record_exposure=True)
    assert fallback_hit3 is True


def test_public_prose_unescaper_consecutive_backslash_and_backtick_frozen_equivalence():
    """Frozen expected equivalence for consecutive backslashes and backticks across streaming boundaries."""
    frozen_cases = [
        (r"\\`a\nb`", r"\\`a\nb`"),
        (r"\\\`\n`", "\\\\\\`\n`"),
        (r"``\n``\n", "``\\n``\n"),
        (r"\\\\\n", r"\\\\\n"),
        ("```\\`\\`\nx\\ny\n```\\nend", "```\\`\\`\nx\\ny\n```\\nend"),
        ("```\\`\\`\nx\\ny\n```\n\\nend", "```\\`\\`\nx\\ny\n```\n\\nend"),
        ("```py\nx\\ny\n```\n\\nend", "```py\nx\\ny\n```\n\\nend"),
        ("```py\nx\\ny\n```\n\\n。", "```py\nx\\ny\n```\n\n。"),
    ]
    for sample, expected_frozen in frozen_cases:
        assert unescape_public_prose(sample) == expected_frozen, (
            f"frozen mismatch for {sample!r}: {unescape_public_prose(sample)!r} != {expected_frozen!r}"
        )
        u1 = PublicProseUnescaper()
        assert "".join(u1.feed(ch) for ch in sample) + u1.finish() == expected_frozen
        for cut in range(len(sample) + 1):
            u2 = PublicProseUnescaper()
            assert u2.feed(sample[:cut]) + u2.feed(sample[cut:]) + u2.finish() == expected_frozen


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["[]", "true", "42", '"text"', "null", "{"])
async def test_backup_listing_ignores_non_object_manifests(tmp_path, invalid):
    import os

    from astrbot.dashboard.services.backup_service import BackupService

    svc = BackupService.__new__(BackupService)
    svc.backup_dir = str(tmp_path)
    svc.chunked_uploads = SimpleNamespace(ensure_cleanup_task_started=lambda: None)
    for index, (name, content) in enumerate(
        [("old", "{}"), ("broken", invalid), ("new", '{"origin": "uploaded"}')]
    ):
        path = tmp_path / f"{name}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("manifest.json", content)
        os.utime(path, (1700000000 + index, 1700000000 + index))
    for page, expected in enumerate(["new.zip", "old.zip"], 1):
        result = await svc.list_backups_async(page=page, page_size=1)
        assert result["total"] == 2
        assert [item["filename"] for item in result["items"]] == [expected]
        assert {key[0] for key in svc._manifest_cache} == {"old.zip", "new.zip"}
    assert svc.get_backup_manifest(str(tmp_path / "broken.zip")) is None


def test_schema_preserves_data_and_dependency_names_on_both_paths():
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    value = {"cache_control": {"_no_save": "literal"}}
    params = {
        "type": "object",
        "properties": {"_no_save": {"type": "string", "cache_control": True}},
        "dependentSchemas": {"cache_control": {"_no_save": True, "type": "object"}},
        "dependentRequired": {"cache_control": ["_no_save"]},
        "anyOf": [{"_no_save": True, "default": value}],
        "examples": [value],
        "const": value,
        "enum": [value],
    }
    tools = ToolSet([FunctionTool(name="check", description="test", parameters=params)])
    from astrbot.core.provider.func_tool_manager import FunctionToolManager

    legacy = FunctionToolManager()
    legacy.func_list = list(tools.tools)
    for source in (tools, legacy):
        schema = ProviderOpenAIOfficial._canonical_openai_tools(
            None, source, omit_empty_param_field=False
        )[0]["function"]["parameters"]
        assert schema["properties"] == {"_no_save": {"type": "string"}}
        assert schema["dependentSchemas"] == {"cache_control": {"type": "object"}}
        assert schema["dependentRequired"] == {"cache_control": ["_no_save"]}
        assert schema["anyOf"] == [{"default": value}]
        assert schema["const"] == value
        assert schema["examples"] == schema["enum"] == [value]
    assert params["properties"]["_no_save"]["cache_control"] is True


def test_cancelled_parse_keeps_slot_until_worker_consumes_it():
    started = threading.Event()
    release = threading.Event()
    ran = threading.Event()

    def hold():
        started.set()
        assert release.wait(5)

    first = burst._submit_parse_task(hold)
    assert first is not None
    try:
        assert started.wait(3)
        queued = burst._submit_parse_task(ran.set)
        assert queued is not None and queued.cancel()
        for _ in range(20):
            assert burst._submit_parse_task(ran.set) is None
    finally:
        release.set()
        first.result(timeout=5)
        burst._PARSE_EXECUTOR.submit(lambda: None).result(timeout=5)
    assert not ran.is_set()
    assert burst._INFLIGHT_PARSE_COUNT == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("inherit_prompt", [False, True])
async def test_rich_recovery_preserves_authored_blocks_and_other_replies(
    inherit_prompt,
):
    from astrbot.core.message.components import Forward
    from data.plugins.astrbot_plugin_angel_eye.core.event_enrichment import (
        REPLY_RICH_PREFIX,
        enrich_event,
        enrich_request,
    )
    from data.plugins.astrbot_plugin_angel_eye.services.rich_content_service import (
        RichContentResolver,
    )

    calls = []

    async def lookup(action, *, id, message_id):
        assert action == "get_forward_msg" and message_id == id
        calls.append(id)
        if id != "stable" and calls.count(id) == 1:
            raise TimeoutError
        text = {"type": "text", "data": {"text": f"body-{id}"}}
        return {"messages": [{"message": [text]}]}

    authored = "[消息自带内容补充]\n原文\n\n保留尾部  "
    quote = REPLY_RICH_PREFIX + "作者写的标记\n\n  "
    compatible = "旧字段独有的正文\n" + quote
    first = Reply(
        id="1",
        chain=[Plain(quote), Forward(id="quoted")],
        message_str=quote,
        text=compatible,
    )
    other = Reply(id="2", chain=[Forward(id="stable")])
    extras = {}
    event = SimpleNamespace(
        bot=SimpleNamespace(api=SimpleNamespace(call_action=lookup)),
        message_obj=SimpleNamespace(
            message=[Plain(authored), first, other],
            raw_message={
                "message": [
                    {"type": "text", "data": {"text": authored}},
                    {"type": "forward", "data": {"id": "direct"}},
                ]
            },
            message_str=authored,
        ),
        message_str=authored,
        unified_msg_origin="qq:GroupMessage:3",
        get_platform_name=lambda: "aiocqhttp",
        get_messages=lambda: event.message_obj.message,
        get_group_id=lambda: "3",
        get_extra=extras.get,
        set_extra=extras.__setitem__,
    )
    resolver = RichContentResolver()
    await enrich_event(event, resolver)
    prefix = event.message_str if inherit_prompt else "  request\n\n  "
    req = ProviderRequest(prompt=prefix)
    await enrich_request(event, req, resolver)
    assert "读取超时" in req.prompt
    assert "读取超时" in event.get_messages()[1].message_str
    if not inherit_prompt:
        req.prompt += "\n\nother-hook"
    for key, entry in list(resolver._cache.items()):
        if entry[1] is None:
            resolver._cache.pop(key)
    await enrich_request(event, req, resolver)
    snapshot = req.prompt
    await enrich_request(event, req, resolver)
    assert req.prompt == snapshot
    assert req.prompt.startswith(authored if inherit_prompt else prefix)
    if not inherit_prompt:
        assert req.prompt.count("\n\nother-hook") == 1
    assert event.message_str.startswith(authored)
    assert event.message_str == event.message_obj.message_str
    assert event.get_messages()[0].text == authored
    assert first.message_str == quote and len(first.chain) == 2
    updated = event.get_messages()[1]
    assert updated.chain[0].text == quote
    assert updated.message_str.startswith(quote)
    assert updated.text.startswith(compatible)
    assert updated.text.count("body-quoted") == 1
    for text_value in (
        updated.message_str,
        updated.text,
        req.prompt,
        event.message_str,
    ):
        assert "读取超时" not in text_value
    assert updated.message_str.count("body-quoted") == 1
    assert event.get_messages()[2].message_str.count("body-stable") == 1
    assert (
        sum("body-quoted" in c.text for c in updated.chain if isinstance(c, Plain)) == 1
    )
    for key in ("quoted", "direct", "stable"):
        assert req.prompt.count(f"body-{key}") == 1
        assert calls.count(key) == (1 if key == "stable" else 2)


def test_upload_cleanup_starts_once_only_with_running_loop(tmp_path):
    from astrbot.dashboard.services.chunked_upload_service import ChunkedUploadService

    service = ChunkedUploadService(tmp_path)
    with patch.object(service, "_cleanup_expired_sessions") as cleanup:
        service.ensure_cleanup_task_started()
        cleanup.assert_not_called()
        assert service._cleanup_task is None

    async def exercise():
        service.ensure_cleanup_task_started()
        task = service._cleanup_task
        assert task is not None and not task.done()
        service.ensure_cleanup_task_started()
        assert service._cleanup_task is task
        await asyncio.sleep(0)
        task.cancel()
        await task

    asyncio.run(exercise())
