"""R4 / A02 + #13, #41, #44, #65, #73, #99:
Partial delivery receipts, user-side affect preservation on outbound send failure,
real production atomic write WinError 5 injection, and cross-session non-blocking latency."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core import companion_hooks as ch_mod
from astrbot.core.companion.turn_view import reconcile_effect_receipt
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
async def test_partial_delivery_history_and_user_affect(tmp_path: Path, monkeypatch):
    """Check mirror arguments and standalone receipt classification in isolation."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        now = time.time()
        mirrored_batches: list[list] = []

        async def _capture_mirror(event, signals):
            mirrored_batches.append(list(signals))

        monkeypatch.setattr(hooks, "_mirror_chat_affect_to_soul", _capture_mirror)
        monkeypatch.setattr(
            ch_mod, "sync_life_from_chat", AsyncMock(return_value={"ok": True})
        )

        # Case A: Outbound QQ delivery FAILED (`failed_sends=1`)
        ev_fail = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_fail_deliv",
            sender_id=OWNER_ID,
            text="今天有点累",
        )
        await seed_real_source(
            db,
            sources,
            ev_fail,
            "m_fail_deliv",
            sender_id=OWNER_ID,
            text="今天有点累",
            occurred_at=now,
        )
        prep_fail = await companion.prepare(ev_fail)
        ev_fail.set_extra("_companion_prepared", prep_fail)
        done_fail = asyncio.get_running_loop().create_future()
        done_fail.set_result(True)
        ev_fail.set_extra("_host_delivery_done", done_fail)
        ev_fail.set_extra("_host_conversation_reply_accepted", False)
        ev_fail.set_extra(
            "_host_response_send_receipt",
            SimpleNamespace(failed_sends=1, accepted_sends=0),
        )

        await hooks._commit(
            ev_fail,
            {
                "affect": [{"mood": "tired_empathy", "intensity": 0.6}],
                "life": {"mood": "ASSISTANT_ONLY_SHOULD_NOT_MIRROR"},
            },
            reply_text="抱抱主人",
            has_feedback=True,
        )
        assert len(mirrored_batches) == 1
        assert "ASSISTANT_ONLY_SHOULD_NOT_MIRROR" not in mirrored_batches[0]
        assert any(
            isinstance(x, dict) and x.get("mood") == "tired_empathy"
            for x in mirrored_batches[0]
        )

        # Case B: Outbound QQ delivery CONFIRMED -> BOTH assistant life mood and user affect mirror!
        ev_ok = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_ok_deliv",
            sender_id=OWNER_ID,
            text="好开心",
        )
        await seed_real_source(
            db,
            sources,
            ev_ok,
            "m_ok_deliv",
            sender_id=OWNER_ID,
            text="好开心",
            occurred_at=now + 1,
        )
        prep_ok = await companion.prepare(ev_ok)
        ev_ok.set_extra("_companion_prepared", prep_ok)
        done_ok = asyncio.get_running_loop().create_future()
        done_ok.set_result(True)
        ev_ok.set_extra("_host_delivery_done", done_ok)
        ev_ok.set_extra("_host_conversation_reply_accepted", True)
        ev_ok.set_extra(
            "_host_response_send_receipt",
            SimpleNamespace(failed_sends=0, accepted_sends=1),
        )

        await hooks._commit(
            ev_ok,
            {
                "affect": [{"mood": "warm_joy", "intensity": 0.8}],
                "life": {"mood": "ASSISTANT_CONFIRMED_JOY"},
            },
            reply_text="我也开心喵",
            has_feedback=True,
        )
        assert len(mirrored_batches) == 2
        assert "ASSISTANT_CONFIRMED_JOY" in mirrored_batches[1]
        assert any(
            isinstance(x, dict) and x.get("mood") == "warm_joy"
            for x in mirrored_batches[1]
        )

        # Three-segment receipt truth (#13 + #44): acknowledged vs unknown vs not_submitted
        r0 = reconcile_effect_receipt(
            operation_key="op-3seg",
            attempt_id="a1",
            target_scope=OWNER_DM,
            origin_turn="t1",
            part_id="seg-0",
            raw_state="delivered",
            platform_ref="mid-101",
        )
        r1 = reconcile_effect_receipt(
            operation_key="op-3seg",
            attempt_id="a1",
            target_scope=OWNER_DM,
            origin_turn="t1",
            part_id="seg-1",
            raw_state="timeout",
        )
        r2 = reconcile_effect_receipt(
            operation_key="op-3seg",
            attempt_id="a1",
            target_scope=OWNER_DM,
            origin_turn="t1",
            part_id="seg-2",
            raw_state="cancelled_before_submit",
        )
        assert (
            r0.submission_state == "acknowledged"
            and r0.is_confirmed is True
            and r0.can_blind_retry is False
        )
        assert (
            r1.submission_state == "unknown"
            and r1.is_confirmed is False
            and r1.can_blind_retry is False
        )
        assert (
            r2.submission_state == "not_submitted"
            and r2.is_confirmed is False
            and r2.can_blind_retry is True
        )
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_qq_segment_acknowledgements_reach_persisted_history(
    tmp_path, monkeypatch, timeout
):
    """Observe the actual group responder, wire submissions, history and source ledger.

    A timeout represents a lost response after the second submission. A separate
    transport guard then cancels the tail before submission. The positive control
    must deliver all three parts. No test code writes a receipt or a history row.
    """
    from aiocqhttp import Event

    from astrbot.core.message.components import Plain
    from astrbot.core.message.message_event_result import (
        MessageEventResult,
        ResultContentType,
    )
    from astrbot.core.pipeline.respond.stage import RespondStage
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )
    from astrbot.core.platform_message_history_mgr import PlatformMessageHistoryManager
    from astrbot.core.platform_state import PlatformSendBlocked
    from tests.iris_stage2.test_qq_turn import SELF_ID

    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    from copy import copy

    from astrbot.core.star.star_handler import star_handlers_registry
    from data.plugins.astrbot_plugin_cat_companion.main import CatCompanionPlugin

    plugin = CatCompanionPlugin(ctx, config=ctx.companion_configuration)
    plugin.services.hooks = hooks
    bound = []
    for original in star_handlers_registry._handlers:
        handler = copy(original)
        if handler.handler_module_path == type(plugin).__module__:
            handler.handler = getattr(plugin, handler.handler_name)
        bound.append(handler)
    assert any(h.handler == plugin.finish_meme_reply for h in bound)
    monkeypatch.setattr(star_handlers_registry, "_handlers", bound)
    ctx.message_history_manager = PlatformMessageHistoryManager(db)
    parts = ["今天在画猫", "我会发给你看", "明天再画一张"]
    wire = []
    blocked = asyncio.Event()

    async def send_group_msg(*, group_id, message, self_id):
        wire.append((group_id, self_id, message))
        if timeout and len(wire) == 2:
            blocked.set()
            raise TimeoutError("Lost acknowledgement")
        return {"message_id": 2100 + len(wire)}

    async def guard():
        if blocked.is_set():
            raise PlatformSendBlocked("Account disconnected before next submission")

    try:
        adapter = AiocqhttpAdapter(
            {"id": "default", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 0},
            {},
            asyncio.Queue(),
        )
        adapter.bot = SimpleNamespace(send_group_msg=send_group_msg)
        incoming = Event(
            {
                "post_type": "message",
                "message_type": "group",
                "sub_type": "normal",
                "time": int(time.time()),
                "self_id": int(SELF_ID),
                "user_id": int(OWNER_ID),
                "group_id": 300,
                "message_id": 177,
                "sender": {"user_id": int(OWNER_ID), "nickname": "member"},
                "message": [{"type": "text", "data": {"text": "今天在做什么？"}}],
            }
        )
        event = adapter.create_event(await adapter.convert_message(incoming))
        event.set_extra("_trace_persona_id", PERSONA)
        event.set_extra("_platform_send_guard", guard)
        stage = RespondStage()
        await stage.initialize(
            SimpleNamespace(
                plugin_manager=SimpleNamespace(context=ctx),
                astrbot_config={
                    "provider_ltm_settings": {"group_message_history_enable": True},
                    "platform_settings": {
                        "reply_with_mention": False,
                        "reply_with_quote": False,
                        "segmented_reply": {
                            "enable": True,
                            "only_llm_result": True,
                            "interval_method": "random",
                            "interval": "0,0",
                            "log_base": 2,
                        },
                    },
                },
            )
        )
        async with sources.bind(event):
            event.set_result(
                MessageEventResult(
                    chain=[Plain(part) for part in parts]
                ).set_result_content_type(ResultContentType.LLM_RESULT)
            )
            await stage.process(event)
        expected = parts[:1] if timeout else parts
        submitted = parts[:2] if timeout else parts
        assert wire == [
            (300, int(SELF_ID), [{"type": "text", "data": {"text": part}}])
            for part in submitted
        ]
        saved = await ctx.message_history_manager.get(
            event.get_platform_id(), event.unified_msg_origin
        )
        assert len(saved) == 1 and saved[0].sender_id == SELF_ID
        assert [part["text"] for part in saved[0].content["message"]] == expected
        receipt = event.get_extra("_host_response_send_receipt")
        assert receipt.accepted_sends == len(expected)
        assert receipt.failed_sends == len(parts) - len(expected)
        for index in range(3):
            record = await sources.read(event, str(2101 + index))
            if index < len(expected):
                assert record["state"] == "available"
                assert record["text"] == expected[index]
            else:
                assert record["state"] != "available"

        from astrbot.core.provider.entities import ProviderRequest
        from tests.iris_stage2.test_qq_turn import GROUP_WIN, _request_evidence_text

        follow_up = _make_qq_event(
            ctx, GROUP_WIN, message_id="again", sender_id=OWNER_ID, text="你上次说了什么？"
        )
        await seed_real_source(
            db, sources, follow_up, "again", sender_id=OWNER_ID,
            text="你上次说了什么？", occurred_at=time.time(),
        )
        receipts = []
        for i in range(3):
            mid = str(2101+i)
            candidate = await sources.read(follow_up, mid)
            if candidate.get("state") == "available":
                receipts.append((mid, candidate["revision"]))
        follow_req = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA),
            context_source_ids=tuple(receipts),
        )
        await hooks.prepare(follow_up, follow_req)
        resolution = follow_up.get_extra("_companion_reference_resolution")
        assert resolution["resolved_target"]["text"] == expected[-1]
        assert [r["text"] for r in resolution["confirmed_assistant_candidates"]] == expected
        actual = _request_evidence_text(follow_req)
        assert expected[-1] in actual
        for unconfirmed in parts[len(expected):]:
            assert unconfirmed not in actual
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


def test_real_atomic_write_winerror5_same_and_different_bytes(
    tmp_path: Path, monkeypatch
):
    """#73 (real production file writer, NOT a self-written test helper):
    Inject WinError 5 on `os.replace` inside real `desk_mri_api._HubState.save`!
    - Identical bytes at target -> treated as completed & temp file cleaned up.
    - Different bytes at target -> raises PermissionError (NEVER false success!) & temp file cleaned up."""
    hub_dir = tmp_path / "hub_dir"
    hub = desk_mri_api._HubState(hub_dir)
    monkeypatch.setattr(desk_mri_api.time, "time", lambda: 1797430000.0)
    state_v1 = {
        "items": [{"id": "a" * 24, "kind": "note", "payload": {"text": "V1_BYTES"}}]
    }
    hub.save(state_v1)
    assert hub.path.is_file()

    def _raise_winerror5(src, dst):
        err = PermissionError(13, "Access is denied", str(src), 5, str(dst))
        err.winerror = 5
        raise err

    monkeypatch.setattr(os, "replace", _raise_winerror5)

    # 1. Target ALREADY has identical bytes -> succeeds cleanly & zero leftover .tmp files!
    hub.save(dict(state_v1))
    leftover_same = list(hub_dir.glob("*.tmp"))
    assert leftover_same == []

    # 2. Target has DIFFERENT bytes -> MUST raise PermissionError & still clean up .tmp file!
    state_v2 = {
        "items": [
            {"id": "a" * 24, "kind": "note", "payload": {"text": "V2_DIFFERENT_BYTES"}}
        ]
    }
    with pytest.raises(PermissionError):
        hub.save(state_v2)
    leftover_diff = list(hub_dir.glob("*.tmp"))
    assert leftover_diff == []
    # Original file remains uncorrupted with V1_BYTES
    assert "V1_BYTES" in hub.path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_slow_optional_step_never_blocks_peer_session(
    tmp_path: Path, monkeypatch
):
    """#65 + #99: While Session A awaits a slow optional recall/media step, Session B on another
    window completes independently within milliseconds without head-of-line lock starvation."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        now = time.time()
        ev_a = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_slow_a",
            sender_id=OWNER_ID,
            text="慢视频A",
        )
        await seed_real_source(
            db,
            sources,
            ev_a,
            "m_slow_a",
            sender_id=OWNER_ID,
            text="慢视频A",
            occurred_at=now,
        )
        ev_b = _make_qq_event(
            companion.context,
            '["aiocqhttp","default","100","Gemini","GroupMessage","300"]',
            message_id="m_fast_b",
            sender_id="505",
            text="快消息B",
        )
        await seed_real_source(
            db,
            sources,
            ev_b,
            "m_fast_b",
            sender_id="505",
            text="快消息B",
            occurred_at=now,
        )

        orig_recall = companion.recall
        slow_entered = asyncio.Event()
        release_slow = asyncio.Event()

        async def _gated_recall(event, *args, **kwargs):
            if event.message_obj.message_id == "m_slow_a":
                slow_entered.set()
                await release_slow.wait()
            return await orig_recall(event, *args, **kwargs)

        monkeypatch.setattr(companion, "recall", _gated_recall)

        from astrbot.core.provider.entities import ProviderRequest

        task_a = asyncio.create_task(
            hooks.prepare(
                ev_a,
                ProviderRequest(
                    conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
                ),
            )
        )
        await asyncio.wait_for(slow_entered.wait(), timeout=2.0)

        t0 = time.perf_counter()
        req_b = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
        )
        await asyncio.wait_for(hooks.prepare(ev_b, req_b), timeout=2.0)
        elapsed_b = time.perf_counter() - t0
        assert elapsed_b < 1.5, (
            f"Peer session B blocked by slow session A: {elapsed_b:.3f}s"
        )

        release_slow.set()
        await asyncio.wait_for(task_a, timeout=2.0)
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
