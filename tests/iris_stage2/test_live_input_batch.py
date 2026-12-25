"""Cross the OneBot collector, native queue, journal and durable history boundaries."""

import asyncio
import json
import re
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from aiocqhttp import Event
from PIL import Image

from astrbot.core.astr_main_agent import MainAgentBuildConfig, collect_initial_request
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
    AiocqhttpAdapter,
)
from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot
from tests.iris_stage2.test_live_autonomy_recovery import owner_runtime
from tests.iris_stage2.test_qq_turn import OWNER_ID, PERSONA, SELF_ID


class LookupWire(OfflineOneBot):
    def __init__(self, path):
        super().__init__(path)
        self.history = {}
        self.lookups = []

    async def call_action(self, action, **kwargs):
        if action == "get_msg":
            self.lookups.append(kwargs["message_id"])
            return self.history[kwargs["message_id"]]
        return await super().call_action(action, **kwargs)


def _adapter(ctx, wire):
    adapter = AiocqhttpAdapter(
        {"id": "default", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 0},
        {},
        asyncio.Queue(),
    )
    adapter.bot = wire

    async def resolve_persona(*, conversation_persona_id, **kwargs):
        assert conversation_persona_id == PERSONA
        return conversation_persona_id, None, None, False

    ctx.persona_manager.resolve_selected_persona = resolve_persona
    ctx.get_config = lambda umo=None: {"timezone": "Asia/Shanghai"}
    ctx.platform_manager.platform_insts = [adapter]
    ctx.get_platform_inst = lambda platform_id: (
        adapter if platform_id == "default" else None
    )
    return adapter


def _raw(mid, text, stamp, *, reply=None, image=None):
    parts = []
    if reply:
        parts.append({"type": "reply", "data": {"id": str(reply)}})
    if text:
        parts.append({"type": "text", "data": {"text": text}})
    if image:
        parts.append(
            {"type": "image", "data": {"file": str(image), "url": image.as_uri()}}
        )
    return {
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "group_id": 300,
        "time": int(stamp),
        "self_id": int(SELF_ID),
        "user_id": int(OWNER_ID),
        "message_id": mid,
        "sender": {"user_id": int(OWNER_ID), "nickname": "owner", "role": "member"},
        "message": parts,
    }


async def _convert(adapter, payload):
    event = adapter.create_event(await adapter.convert_message(Event(payload)))
    event.set_extra("_trace_persona_id", PERSONA)
    return event


async def _admit(stack, ctx, event):
    await stack.enter_async_context(ctx.sources.bind(event))
    hooks = ctx.companion_hooks
    assert await hooks.admit_group(event)
    ticket = await hooks.input_journal.accept(event)
    assert ticket is not None
    hooks.group_coordinator.add(event)
    return ticket


@pytest.mark.asyncio
async def test_three_lines_then_image_referencing_middle_keep_all_sources(
    tmp_path, monkeypatch
):
    """#09 #77. Use native conversion and collection, including an actual get_msg lookup."""
    image = tmp_path / "last.png"
    Image.new("RGB", (4, 7), "red").save(image)
    words = ["猫猫今天好累", "倒是碰到一件好笑的事", "拍下来了"]
    async with (
        owner_runtime(tmp_path, monkeypatch, bot_class=LookupWire) as (
            planner,
            wire,
            now,
            _,
        ),
        AsyncExitStack() as stack,
    ):
        ctx = planner.context
        adapter = _adapter(ctx, wire)
        hooks = ctx.companion_hooks
        coordinator = hooks.group_coordinator
        batch = []
        for mid, body in enumerate(words, 501):
            wire.history[mid] = _raw(mid, body, now[0] + mid)
            current = await _convert(adapter, wire.history[mid])
            await _admit(stack, ctx, current)
            batch.append(current)
        head = batch[0]
        await ctx.conversation_manager.new_conversation(
            head.unified_msg_origin, "default", persona_id=PERSONA
        )
        assert hooks.start_group(head) == tuple(batch[1:])
        tail = await _convert(
            adapter, _raw(504, "", now[0] + 504, reply=502, image=image)
        )
        coordinator.mark_inflight(tail)
        waiter = asyncio.create_task(
            coordinator.wait_for_burst(
                head, started_at=asyncio.get_running_loop().time()
            )
        )
        try:
            await _admit(stack, ctx, tail)
            assert not waiter.done()
            assert coordinator.claim_more(head) == (tail,)
            await asyncio.wait_for(waiter, 8)
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        request, _ = await collect_initial_request(
            head, ctx, MainAgentBuildConfig(tool_call_timeout=30)
        )
        lines = [
            part.text.split("\n", 1)[1]
            for part in request.extra_user_content_parts
            if getattr(part, "text", "").startswith("[Additional group input]\n")
        ]
        assert len(lines) == 3
        for line in lines:
            assert line.startswith("- ")
            assert re.search(r"\b[0-9a-f]{64}\b", line) is None
        assert all(w in line for w, line in zip(words[1:], lines[:2], strict=True))
        assert "id=502" in lines[0] and "id=503" in lines[1] and "id=504" in lines[2]
        assert "回复:502" in lines[2]
        assert wire.lookups == [502]
        assert "附件:" in lines[2] and not any("附件:" in line for line in lines[:2])
        assert [Path(p).read_bytes() for p in request.image_urls] == [
            image.read_bytes()
        ]
        assert {mid for mid, _rev in request.context_source_ids} >= {
            "502",
            "503",
            "504",
        }
        assert all(
            len(rev) == 64
            for mid, rev in request.context_source_ids
            if mid in {"502", "503", "504"}
        )
        await hooks.prepare(head, request)
        assert {
            s.message_id for s in head.get_extra("_companion_prepared").sources
        } >= {"501", "502", "503", "504"}
        bound = hooks.input_journal.bind(head, object())
        assert [source.source_id for _, _, _, source in bound.inputs] == [
            "501",
            "502",
            "503",
            "504",
        ]
        # An observational turn must not collapse mixed wording into a stored profile.
        assert await hooks.input_journal.settle_passive_group(head)
        assert _states(tmp_path) == {str(mid): "observed" for mid in range(501, 505)}
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(tmp_path / "qq_stage2.db")) as db:
            assert (
                db.execute(
                    "SELECT kind FROM companion_heads WHERE kind IN ('memory','affect','companion_dossier','core_memory')"
                ).fetchall()
                == []
            )
        assert not wire.sends and not wire.generations


@pytest.mark.asyncio
async def test_overlapping_assistant_and_user_sources_survive_new_manager(tmp_path):
    """#11. Verify partial source overlap across separate SQLite connections."""
    path = str(tmp_path / "role.db")
    umo = "default:GroupMessage:300"
    scope = '["aiocqhttp","default","100","GroupMessage","300"]'

    def row(role, body, *ids):
        return {
            "role": role,
            "content": body,
            "_source_binding": {
                "version": 1,
                "scope": scope,
                "persona_id": PERSONA,
                "source_refs": [[i, "r-" + i] for i in ids],
                "complete": True,
            },
        }

    expected = [
        row("user", "第一条", "1", "2"),
        row("assistant", "第一回", "2", "3"),
        row("user", "补充", "3", "4"),
        row("assistant", "第二回", "2", "4"),
    ]
    for phase in range(3):
        db = SQLiteDatabase(path)
        try:
            await db.initialize()
            m = ConversationManager(db)
            if phase == 0:
                cid = await m.new_conversation(umo, persona_id=PERSONA)
            if phase:
                assert (
                    json.loads((await m.get_conversation(umo, cid)).history)
                    == expected[: 2 * phase]
                )
            if phase < 2:
                assert await m.append_conversation_messages(
                    umo,
                    cid,
                    expected[phase * 2 : phase * 2 + 2],
                    expected_persona_id=PERSONA,
                )
        finally:
            await db.engine.dispose()


def _states(path):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(path / "qq_stage2.db")) as conn:
        return {
            row[0]: row[1]
            for row in conn.execute("""
        SELECT json_extract(r.payload,'$.source_id'), json_extract(r.payload,'$.state')
        FROM companion_heads h JOIN companion_revisions r USING (domain,kind,entry_id,revision)
        WHERE h.kind='accepted_input'""")
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("current_first", [False, True])
async def test_live_message_and_same_text_authenticated_history(
    tmp_path, monkeypatch, current_first
):
    """#12. A get_msg fills old evidence alongside an independent same-text live turn."""
    async with (
        owner_runtime(tmp_path, monkeypatch, bot_class=LookupWire) as (
            planner,
            wire,
            now,
            _,
        ),
        AsyncExitStack() as stack,
    ):
        ctx = planner.context
        adapter = _adapter(ctx, wire)
        stamp = int(now[0] - 48 * 3600)
        words = "晚点再去"
        wire.history[600] = _raw(600, words, stamp)
        current = _raw(601, words, now[0])
        quoting = _raw(602, "这句是前天的", now[0] + 1, reply=600)
        events = []
        for raw in [current, quoting] if current_first else [quoting, current]:
            msg = await _convert(adapter, raw)
            await _admit(stack, ctx, msg)
            events.append(msg)
        old = await ctx.sources.read(events[0], "600")
        live = await ctx.sources.read(events[0], "601")
        assert old["text"] == live["text"] == words
        assert old["occurred_at"] == stamp and live["occurred_at"] != stamp
        assert wire.lookups == [600]
        assert _states(tmp_path) == {"601": "accepted", "602": "accepted"}
        assert ctx.companion_hooks.start_group(events[0]) == (events[1],)
        assert await ctx.companion_hooks.input_journal.settle_passive_group(events[0])
        assert _states(tmp_path) == {"601": "observed", "602": "observed"}
        assert not wire.generations and not wire.sends


@pytest.mark.asyncio
async def test_close_mid_wait_restart_reassemble_quote_and_consume_one_batch(
    tmp_path, monkeypatch
):
    """#15. Close an actual open burst with both claimed and still-queued siblings."""
    from types import SimpleNamespace

    packets = [(710, "明天要出门", None), (711, "说错了", None), (712, "是后天", 710)]
    tickets = []
    async with (
        owner_runtime(tmp_path, monkeypatch, bot_class=LookupWire) as (
            planner,
            wire,
            now,
            _,
        ),
        AsyncExitStack() as stack,
    ):
        ctx = planner.context
        hooks = ctx.companion_hooks
        adapter = _adapter(ctx, wire)
        events = []
        for mid, text, quote in packets:
            wire.history[mid] = _raw(mid, text, now[0], reply=quote)
            event = await _convert(adapter, wire.history[mid])
            tickets.append(await _admit(stack, ctx, event))
            events.append(event)
            if mid == 711:
                assert hooks.start_group(events[0]) == (event,)
        wait = asyncio.create_task(
            hooks.group_coordinator.wait_for_burst(
                events[0], started_at=asyncio.get_running_loop().time()
            )
        )
        await asyncio.sleep(0)
        assert not wait.done()
    await asyncio.wait_for(wait, 2)
    assert _states(tmp_path) == {str(mid): "accepted" for mid, _, _ in packets}

    async with (
        owner_runtime(tmp_path, monkeypatch, bot_class=LookupWire) as (
            planner,
            wire,
            now,
            _,
        ),
        AsyncExitStack() as stack,
    ):
        ctx = planner.context
        hooks = ctx.companion_hooks
        journal = hooks.input_journal
        adapter = _adapter(ctx, wire)
        restored = []
        for ticket in tickets:
            event = await journal.reconstruct(ticket, adapter)
            assert await _admit(stack, ctx, event) == ticket
            restored.append(event)
        head = restored[0]
        assert hooks.start_group(head) == tuple(restored[1:])
        assert [
            (item.message_obj.message_id, item.message_str) for item in restored
        ] == [(str(mid), body) for mid, body, _ in packets]
        await ctx.conversation_manager.new_conversation(
            head.unified_msg_origin, "default", persona_id=PERSONA
        )
        request, _ = await collect_initial_request(
            head, ctx, MainAgentBuildConfig(tool_call_timeout=30)
        )
        lines = [
            part.text.split("\n", 1)[1]
            for part in request.extra_user_content_parts
            if getattr(part, "text", "").startswith("[Additional group input]\n")
        ]
        assert len(lines) == 2
        assert "说错了" in lines[0] and "是后天" in lines[1]
        assert "回复:710" in lines[-1]
        assert all(re.search(r"\b[0-9a-f]{64}\b", line) is None for line in lines)
        await hooks.prepare(head, request)
        provider = SimpleNamespace(
            provider_config={"id": "isolated"}, get_model=lambda: "test"
        )
        ctx.get_provider_by_id = lambda pid: provider if pid == "isolated" else None
        runner = SimpleNamespace(
            provider=provider,
            req=request,
            run_context=SimpleNamespace(context=SimpleNamespace(event=head)),
            _is_stop_requested=lambda: False,
            done=lambda: True,
            get_final_llm_resp=lambda: SimpleNamespace(role="assistant"),
        )
        binding = journal.bind(head, runner)

        async def prepare():
            return request

        assert await binding.begin_transport(runner, prepare=prepare) is request
        assert _states(tmp_path) == {str(mid): "started" for mid, _, _ in packets}
        assert [
            source_id
            for _, source_id, _ in head.get_extra("_source_group_reply_inputs")
        ] == ["711", "712"]
        with pytest.raises(ValueError, match="already has a model owner"):
            await journal.bind(head, runner).begin_transport(runner, prepare=prepare)
        await binding.finish(runner)
        assert _states(tmp_path) == {str(mid): "completed" for mid, _, _ in packets}
        assert not wire.lookups and not wire.sends

    async with owner_runtime(tmp_path, monkeypatch, bot_class=LookupWire) as (
        planner,
        wire,
        now,
        _,
    ):
        ctx = planner.context
        adapter = _adapter(ctx, wire)
        for ticket in tickets:
            with pytest.raises(ValueError, match="cannot be replayed"):
                await ctx.companion_hooks.input_journal.reconstruct(ticket, adapter)
