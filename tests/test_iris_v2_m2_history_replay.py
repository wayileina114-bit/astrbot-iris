"""Iris V.2 M2 regression suite: concurrent history writes, replay dedup, and target guards."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from astrbot.core.agent.message import Message, TextPart
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
    InternalAgentSubStage,
)
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.utils.history_saver import persist_agent_history


def _make_event(umo: str, msg_id: str):
    extras: dict[str, object] = {}
    return SimpleNamespace(
        unified_msg_origin=umo,
        message_obj=SimpleNamespace(message_id=msg_id),
        get_extra=lambda k, d=None: extras.get(k, d),
        set_extra=lambda k, v: extras.__setitem__(k, v),
        get_group_id=lambda: "",
        get_platform_name=lambda: "aiocqhttp",
    )


def _make_stage(cm: ConversationManager) -> InternalAgentSubStage:
    stage = InternalAgentSubStage.__new__(InternalAgentSubStage)
    stage.conv_manager = cm
    stage.ctx = SimpleNamespace(astrbot_config={})
    return stage


@pytest.mark.asyncio
async def test_m2_normal_turn_and_tool_replay_idempotent_while_same_text_distinct_turns_preserved(
    tmp_path,
):
    db_file = str(tmp_path / "m2_replay.db")
    db = SQLiteDatabase(db_file)
    cm = ConversationManager(db)
    umo = "aiocqhttp:FriendMessage:100000001"
    cid = await cm.new_conversation(umo, persona_id="Gemini")
    stage = _make_stage(cm)
    try:
        ev1 = _make_event(umo, "msg-turn-1")
        req1 = ProviderRequest(
            prompt="查一下天气",
            conversation=SimpleNamespace(
                cid=cid, history="[]", persona_id="Gemini", token_usage=0
            ),
        )
        all_msgs = [
            Message(role="user", content=[TextPart(text="查一下天气")]),
            Message(
                role="assistant",
                content=[TextPart(text="我来看看")],
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "weather", "arguments": "{}"},
                    }
                ],
            ),
            Message(role="tool", tool_call_id="call-1", content="晴 12度"),
            Message(role="assistant", content=[TextPart(text="今天晴 12 度喵")]),
        ]
        resp1 = LLMResponse(role="assistant", completion_text="今天晴 12 度喵")
        stats = SimpleNamespace()
        resp1.usage = SimpleNamespace(total=420)

        # Replay the exact same turn twice (simulating retry / duplicate checkpoint).
        await stage._save_to_history(
            ev1,
            req1,
            resp1,
            all_messages=all_msgs,
            canonical_prefix_length=0,
            runner_stats=stats,
        )
        assert ev1.get_extra("_history_archive_state") == "archived"
        await stage._save_to_history(
            ev1,
            req1,
            resp1,
            all_messages=all_msgs,
            canonical_prefix_length=0,
            runner_stats=stats,
        )

        # A distinct second turn with identical text MUST be preserved (never dedup by text).
        ev2 = _make_event(umo, "msg-turn-2")
        cur_conv = await cm.get_conversation(umo, cid)
        assert cur_conv is not None
        req2 = ProviderRequest(
            prompt="查一下天气",
            conversation=SimpleNamespace(
                cid=cid, history=cur_conv.history, persona_id="Gemini", token_usage=420
            ),
        )
        resp2 = LLMResponse(role="assistant", completion_text="今天晴 12 度喵")
        resp2.usage = SimpleNamespace(total=680)
        await stage._save_to_history(
            ev2,
            req2,
            resp2,
            all_messages=[
                *all_msgs,
                Message(role="user", content=[TextPart(text="查一下天气")]),
                Message(role="assistant", content=[TextPart(text="今天晴 12 度喵")]),
            ],
            canonical_prefix_length=len(all_msgs),
            runner_stats=stats,
        )

        # Simulate process restart by reopening a brand new SQLiteDatabase handle.
        await db.engine.dispose()
        db2 = SQLiteDatabase(db_file)
        cm2 = ConversationManager(db2)
        try:
            reloaded = await cm2.get_conversation(umo, cid)
            assert reloaded is not None
            hist = json.loads(reloaded.history)
            assert len(hist) == 6
            roles = [m["role"] for m in hist]
            assert roles == ["user", "assistant", "tool", "assistant", "user", "assistant"]
            assert hist[2]["tool_call_id"] == "call-1"
            assert reloaded.token_usage == 680

            # Stale replay of ev1 with older token_usage=420 must not duplicate or regress usage.
            stage2 = _make_stage(cm2)
            await stage2._save_to_history(
                ev1,
                req1,
                resp1,
                all_messages=all_msgs,
                canonical_prefix_length=0,
                runner_stats=stats,
            )
            after_stale = await cm2.get_conversation(umo, cid)
            assert len(json.loads(after_stale.history)) == 6
            assert after_stale.token_usage == 680
        finally:
            await db2.engine.dispose()
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_m2_persona_switch_deleted_cid_and_mismatched_prefix_never_corrupt(
    tmp_path,
):
    db = SQLiteDatabase(str(tmp_path / "m2_guards.db"))
    cm = ConversationManager(db)
    umo = "aiocqhttp:FriendMessage:100000001"
    cid = await cm.new_conversation(umo, persona_id="Gemini")
    stage = _make_stage(cm)
    try:
        # 1. Persona switched mid-turn -> write rejected, marked target_invalid, no new cid created.
        await cm.update_conversation(umo, cid, persona_id="OtherPersona")
        ev = _make_event(umo, "msg-persona-mismatch")
        req = ProviderRequest(
            prompt="hello",
            conversation=SimpleNamespace(
                cid=cid, history="[]", persona_id="Gemini", token_usage=0
            ),
        )
        await stage._save_to_history(
            ev,
            req,
            LLMResponse(role="assistant", completion_text="reply"),
            all_messages=[
                Message(role="user", content=[TextPart(text="hello")]),
                Message(role="assistant", content=[TextPart(text="reply")]),
            ],
            canonical_prefix_length=0,
            runner_stats=None,
        )
        assert ev.get_extra("_history_archive_state") == "target_invalid"
        convs = await cm.get_conversations(umo)
        assert len(convs) == 1
        assert json.loads((await cm.get_conversation(umo, cid)).history) == []

        # 2. Switch back to Gemini; test persist_agent_history also honors persona guard.
        await cm.update_conversation(umo, cid, persona_id="Gemini")
        ok = await persist_agent_history(cm, event=ev, req=req, summary_note="agent-note")
        assert ok is True
        # Replaying persist_agent_history with same event does not duplicate.
        ok2 = await persist_agent_history(cm, event=ev, req=req, summary_note="agent-note")
        assert ok2 is True
        hist_after_agent = json.loads((await cm.get_conversation(umo, cid)).history)
        assert len(hist_after_agent) == 2

        # 3. Missing canonical_prefix_length when baseline was externally modified must NOT replay whole old window.
        ev_edit = _make_event(umo, "msg-after-edit")
        req_stale = ProviderRequest(
            prompt="新问题",
            conversation=SimpleNamespace(
                cid=cid,
                history=json.dumps(
                    [
                        {"role": "user", "content": "被编辑前的旧问题"},
                        {"role": "assistant", "content": "被编辑前的旧回答"},
                    ],
                    ensure_ascii=False,
                ),
                persona_id="Gemini",
                token_usage=100,
            ),
        )
        await stage._save_to_history(
            ev_edit,
            req_stale,
            LLMResponse(role="assistant", completion_text="新回答"),
            all_messages=[
                Message(role="user", content=[TextPart(text="旧问题-格式不同")]),
                Message(role="assistant", content=[TextPart(text="旧回答-格式不同")]),
                Message(role="user", content=[TextPart(text="新问题")]),
                Message(role="assistant", content=[TextPart(text="新回答")]),
            ],
            canonical_prefix_length=None,
            runner_stats=None,
        )
        hist_after_edit = json.loads((await cm.get_conversation(umo, cid)).history)
        # Only the 2 new messages (新问题/新回答) appended, NOT the 2 stale old ones.
        assert len(hist_after_edit) == 4
        assert [m["content"] for m in hist_after_edit[-2:]] == [
            [{"type": "text", "text": "新问题"}],
            [{"type": "text", "text": "新回答"}],
        ]

        # 4. Deleted conversation -> rejected cleanly, zero recreated rows.
        await cm.delete_conversation(umo, cid)
        ev_del = _make_event(umo, "msg-deleted")
        await stage._save_to_history(
            ev_del,
            req,
            LLMResponse(role="assistant", completion_text="late"),
            all_messages=[
                Message(role="user", content=[TextPart(text="late-u")]),
                Message(role="assistant", content=[TextPart(text="late-a")]),
            ],
            canonical_prefix_length=0,
            runner_stats=None,
        )
        assert ev_del.get_extra("_history_archive_state") == "target_invalid"
        assert await cm.get_conversation(umo, cid) is None
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_m2_two_db_connections_barrier_interleaved_normal_and_share(tmp_path):
    db_file = str(tmp_path / "m2_barrier.db")
    db_a = SQLiteDatabase(db_file)
    db_b = SQLiteDatabase(db_file)
    cm_a = ConversationManager(db_a)
    cm_b = ConversationManager(db_b)
    umo = "aiocqhttp:FriendMessage:100000001"
    cid = await cm_a.new_conversation(umo, persona_id="Gemini")
    try:
        # Both connections take snapshots before barrier, then interleave writes concurrently.
        snap_a = await cm_a.get_conversation(umo, cid)
        snap_b = await cm_b.get_conversation(umo, cid)
        assert snap_a is not None and snap_b is not None
        barrier = asyncio.Barrier(2)

        async def write_normal():
            await barrier.wait()
            stage_a = _make_stage(cm_a)
            ev = _make_event(umo, "msg-concurrent-normal")
            req = ProviderRequest(
                prompt="正常提问",
                conversation=SimpleNamespace(
                    cid=cid, history=snap_a.history, persona_id="Gemini", token_usage=0
                ),
            )
            resp = LLMResponse(role="assistant", completion_text="正常回复")
            resp.usage = SimpleNamespace(total=300)
            await stage_a._save_to_history(
                ev,
                req,
                resp,
                all_messages=[
                    Message(role="user", content=[TextPart(text="正常提问")]),
                    Message(role="assistant", content=[TextPart(text="正常回复")]),
                ],
                canonical_prefix_length=0,
                runner_stats=SimpleNamespace(),
            )

        async def write_share():
            await barrier.wait()
            ok = await cm_b.append_conversation_messages(
                umo,
                cid,
                [
                    {
                        "role": "assistant",
                        "content": "主动分享：刚画完一张湖畔素描~",
                        "_delivery_intent_id": "share-intent-001",
                    }
                ],
                expected_persona_id="Gemini",
                token_usage=150,
            )
            assert ok is True

        await asyncio.gather(write_normal(), write_share())
        final = await cm_a.get_conversation(umo, cid)
        assert final is not None
        hist = json.loads(final.history)
        assert len(hist) == 3
        serialized = json.dumps(hist, ensure_ascii=False)
        assert "正常提问" in serialized
        assert "正常回复" in serialized
        assert "主动分享：刚画完一张湖畔素描~" in serialized
        assert final.token_usage == 300
    finally:
        await db_a.engine.dispose()
        await db_b.engine.dispose()


@pytest.mark.asyncio
async def test_m2_production_source_binding_never_swallows_assistant_turns(tmp_path):
    """Reproduce live bug where assistant _source_binding includes the turn's user ref + prior refs.

    Previously, appending [user(ref=M_i), assistant(refs=[M_i, M_0..M_{i-1}])] added M_i to
    seen_sources when writing user, then skipped assistant because its refs were a subset of
    seen_sources, leaving 38 consecutive user messages with 0 assistant replies.
    """
    db = SQLiteDatabase(str(tmp_path / "m2_source_binding_bug.db"))
    cm = ConversationManager(db)
    umo = "default:FriendMessage:100000001"
    scope = '["aiocqhttp","default","100000002","FriendMessage","100000001"]'
    cid = await cm.new_conversation(umo, persona_id="Gemini")
    try:
        accumulated_refs: list[list[str]] = [
            ["hist-old-1", "rev-old-1"],
            ["hist-old-2", "rev-old-2"],
        ]
        for turn in range(10):
            mid = f"msg-{turn}"
            mrev = f"rev-{turn}"
            accumulated_refs.append([mid, mrev])
            user_msg = {
                "role": "user",
                "content": f"主人第{turn}句话",
                "_source_binding": {
                    "version": 1,
                    "scope": scope,
                    "persona_id": "Gemini",
                    "source_refs": [[mid, mrev]],
                    "complete": True,
                },
            }
            asst_msg = {
                "role": "assistant",
                "content": f"猫猫第{turn}句回复",
                "_source_binding": {
                    "version": 1,
                    "scope": scope,
                    "persona_id": "Gemini",
                    "source_refs": list(accumulated_refs),
                    "complete": True,
                },
            }
            ok = await cm.append_conversation_messages(
                umo, cid, [user_msg, asst_msg], expected_persona_id="Gemini"
            )
            assert ok is True

        conv = await cm.get_conversation(umo, cid)
        assert conv is not None
        hist = json.loads(conv.history)
        assert len(hist) == 20
        assert [m["role"] for m in hist] == ["user", "assistant"] * 10
        assert hist[-1]["content"] == "猫猫第9句回复"
    finally:
        await db.engine.dispose()
