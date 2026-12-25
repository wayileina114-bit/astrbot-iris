"""Comprehensive R1-R7 production-boundary tests with positive & negative controls."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import httpx
import pytest

from astrbot.core.companion.owner_share_choice import (
    artwork_choice,
    is_structured_tool_incompatibility,
    private_copy,
    resolve_share_response,
)
from astrbot.core.provider.entities import LLMResponse
from tests.iris_stage2.test_owner_artwork_choice import (
    OWNER_ID,
    PERSONA,
    _painting,
)


def _http_err(status: int, payload: dict) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://provider.invalid/v1/chat/completions")
    resp = httpx.Response(status, request=req, json=payload)
    return httpx.HTTPStatusError(f"{status} error", request=req, response=resp)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expect_send"),
    [
        ("stable_c1", True),
        ("delete_c1", False),
        ("delete_and_recreate", False),
        ("switch_aba", False),
        ("empty_to_empty_first_contact", True),
        ("empty_to_new_c2", False),
        ("empty_new_delete_empty", False),
        ("initial_lookup_error", False),
    ],
)
async def test_r1_r2_session_lifecycle_matrix(tmp_path, monkeypatch, mode, expect_send):
    """Verify R1 (deleted/switched/ABA) and R2 (empty->empty vs empty->new vs unknown)."""
    async with _painting(tmp_path, monkeypatch, "private") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        cm = planner.context.conversation_manager
        umo = f"default:FriendMessage:{OWNER_ID}"

        async def new_cid():
            return await cm.new_conversation(umo, "default", persona_id=PERSONA)

        if mode.startswith("empty_"):
            await cm.delete_conversations_by_user_id(umo)
            assert await cm.get_curr_conversation_id(umo) is None
            c1 = None
        else:
            c1 = await new_cid()
            assert await cm.get_curr_conversation_id(umo) == c1

        if mode == "initial_lookup_error":

            async def boom(*_a, **_kw):
                raise RuntimeError("session store offline")

            monkeypatch.setattr(cm, "get_curr_conversation_id", boom)

        orig_chat = model.text_chat
        calls = []

        async def mutate_in_flight(**kw):
            if kw["prompt"].startswith("{"):
                return await orig_chat(**kw)
            calls.append(True)
            if mode == "delete_c1":
                await cm.delete_conversation(umo)
                assert await cm.get_curr_conversation_id(umo) is None
            elif mode == "delete_and_recreate":
                await cm.delete_conversation(umo)
                await new_cid()
            elif mode == "switch_aba":
                c2 = await new_cid()
                assert c2 != c1
                await cm.switch_conversation(umo, c1)
                assert await cm.get_curr_conversation_id(umo) == c1
            elif mode == "empty_to_new_c2":
                await new_cid()
            elif mode == "empty_new_delete_empty":
                await new_cid()
                await cm.delete_conversation(umo)
                assert await cm.get_curr_conversation_id(umo) is None
            return await orig_chat(**kw)

        monkeypatch.setattr(model, "text_chat", mutate_in_flight)
        await planner.run_once(force=True)
        assert len(model.wire.sends) == int(expect_send)
        if mode == "initial_lookup_error":
            assert calls == []
        else:
            assert calls == [True]
        if mode == "empty_to_empty_first_contact":
            created = await cm.get_curr_conversation_id(umo)
            assert created is not None
            conv = await cm.get_conversation(umo, created)
            assert conv is not None
            history = json.loads(conv.history)
            assert any("桥下的月亮" in str(item) for item in history)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("swap_kind", "expect_old", "expect_new"),
    [
        ("platform_swap", 0, 0),
        ("bot_swap", 0, 0),
        ("wsr_reconnect", 0, 0),
        ("pm_gen_bump_aba", 0, 0),
        ("list_reorder_same_object", 1, 0),
    ],
)
async def test_r3_adapter_and_connection_lifecycle(
    tmp_path, monkeypatch, swap_kind, expect_old, expect_new
):
    """Verify R3: platform/bot/wsr/generation replacement blocks stale send; reorder passes."""
    async with _painting(tmp_path, monkeypatch, "private") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        pm = planner.context.platform_manager
        pm._lifecycle_generation = 1
        old_inst = pm.platform_insts[0]
        new_calls = []

        orig_chat = model.text_chat
        calls = []

        async def swap_in_flight(**kw):
            if kw["prompt"].startswith("{"):
                return await orig_chat(**kw)
            calls.append(True)
            if swap_kind == "platform_swap":
                new_inst = copy.copy(old_inst)
                new_bot = copy.copy(old_inst.bot)

                async def record_new(action, **payload):
                    new_calls.append((action, payload))
                    return {"message_id": 9901}

                new_bot.call_action = record_new
                new_inst.bot = new_bot
                pm.platform_insts[0] = new_inst
            elif swap_kind == "bot_swap":
                new_bot = copy.copy(old_inst.bot)

                async def record_new(action, **payload):
                    new_calls.append((action, payload))
                    return {"message_id": 9902}

                new_bot.call_action = record_new
                old_inst.bot = new_bot
            elif swap_kind == "wsr_reconnect":
                old_inst.bot._wsr_api_clients["100"] = object()
            elif swap_kind == "pm_gen_bump_aba":
                pm._lifecycle_generation += 1
            elif swap_kind == "list_reorder_same_object":
                other = SimpleNamespace(
                    bot=SimpleNamespace(_wsr_api_clients={}),
                    meta=lambda: SimpleNamespace(id="secondary", name="other"),
                )
                pm.platform_insts = [other, old_inst]
            return await orig_chat(**kw)

        monkeypatch.setattr(model, "text_chat", swap_in_flight)
        await planner.run_once(force=True)
        assert calls == [True]
        assert len(model.wire.sends) == expect_old
        assert len(new_calls) == expect_new

        # Verify a subsequent fresh opportunity on the replaced adapter works cleanly.
        if swap_kind == "platform_swap":
            monkeypatch.setattr(model, "text_chat", orig_chat)
            now[0] += 900
            model.wire.plan = '{"action":"daily_moment","thought":"重新连上"}'
            await planner.run_once(force=True)
            assert len(model.wire.sends) == 0
            new_sends = [c for c in new_calls if c[0] == "send_private_msg"]
            assert len(new_sends) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_kind", "expect_calls", "expect_sends"),
    [
        ("timeout", [True], 0),
        ("permission", [True], 0),
        ("http_403_tools_trap", [True], 0),
        ("http_401", [True], 0),
        ("http_429", [True], 0),
        ("http_400_unrelated", [True], 0),
        ("http_400_tools_param", [True, False], 1),
        ("http_400_tools_second_fails", [True, False], 0),
        ("predeclared_no_tools", [False], 1),
    ],
)
async def test_r4_r5_error_classification_and_no_second_provider(
    tmp_path, monkeypatch, exc_kind, expect_calls, expect_sends
):
    """Verify R4 & R5 error boundaries, 403 trap, pre-declared capability, and 2nd provider block."""
    async with _painting(tmp_path, monkeypatch, "private") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        # Configure a second fallback provider to prove errors never jump to provider #2.
        backup_calls = []
        backup = SimpleNamespace(
            text_chat=lambda **kw: backup_calls.append(kw),
            provider_config={},
        )
        planner.context.companion_configuration["proactive"]["provider_id"] = "offline"
        orig_get = planner.context.get_provider_by_id
        planner.context.get_provider_by_id = (
            lambda pid: backup if pid == "backup" else orig_get(pid)
        )
        if exc_kind == "predeclared_no_tools":
            model.supports_tools = False

        orig_chat = model.text_chat
        calls = []

        async def simulated_provider(**kw):
            if kw["prompt"].startswith("{"):
                return await orig_chat(**kw)
            calls.append(kw.get("func_tool") is not None)
            if exc_kind == "predeclared_no_tools":
                return LLMResponse(role="assistant", completion_text="桥下月色真静。")
            if len(calls) == 1:
                if exc_kind == "timeout":
                    raise TimeoutError("upstream read timeout")
                if exc_kind == "permission":
                    raise PermissionError("access denied")
                if exc_kind == "http_403_tools_trap":
                    raise _http_err(
                        403,
                        {
                            "error": {
                                "type": "permission_error",
                                "code": "tools_not_supported",
                                "param": "tools",
                                "message": "tools unsupported for this account",
                            }
                        },
                    )
                if exc_kind == "http_401":
                    raise _http_err(401, {"error": {"message": "invalid api key"}})
                if exc_kind == "http_429":
                    raise _http_err(429, {"error": {"message": "rate limit exceeded"}})
                if exc_kind == "http_400_unrelated":
                    raise _http_err(
                        400,
                        {"error": {"type": "invalid_request_error", "message": "bad model"}},
                    )
                if exc_kind in {"http_400_tools_param", "http_400_tools_second_fails"}:
                    raise _http_err(
                        400,
                        {
                            "error": {
                                "type": "invalid_request_error",
                                "code": "unsupported_parameter",
                                "param": "tools",
                                "message": "tools not supported",
                            }
                        },
                    )
            if exc_kind == "http_400_tools_second_fails":
                raise TimeoutError("plain fallback timed out")
            return LLMResponse(role="assistant", completion_text="刚画完一张桥下夜景。")

        monkeypatch.setattr(model, "text_chat", simulated_provider)
        await planner.run_once(force=True)
        assert calls == expect_calls
        assert backup_calls == []
        assert len(model.wire.sends) == expect_sends


def test_r6_r7_atomic_control_and_conflict_matrix():
    """Verify R6 (full-text control scan before truncation) and R7 (atomic conflict & ID dedupe)."""
    # R6: Control at start, middle, tail, fenced, truncated, AND past 200-char display boundary!
    long_prose = "今天窗外的云一直慢慢飘过屋顶。" * 16  # > 240 chars
    assert len(long_prose) > 200
    assert private_copy(long_prose) == long_prose[:200]
    assert private_copy(long_prose + '\n{"action":"stay_silent"}') is None
    assert private_copy('好的。\n{"action":"stay_silent"}') is None
    assert private_copy('{"action":"stay_silent"}\n好的。') is None
    assert private_copy('先这样吧\n```json\n{"choice":"defer"}\n```') is None
    assert private_copy('好的 {"choice": "keep"') is None
    assert private_copy('\ufeff好的。\r\n{"action":"send_private_msg","user_id":"1"}') is None

    # R6 positive controls: ordinary prose, braces, numeric arrays, non-control JSON discussion.
    assert private_copy("我想先留着这幅画。") == "我想先留着这幅画。"
    assert private_copy("刚想给你看的那个 {小小的} 惊喜。") == "刚想给你看的那个 {小小的} 惊喜。"
    assert private_copy("[1, 2, 3]") == "[1, 2, 3]"
    assert (
        private_copy('刚才看到天气接口返回 {"city":"青岛","temp":23} 挺准的。')
        == '刚才看到天气接口返回 {"city":"青岛","temp":23} 挺准的。'
    )

    # R7: Mutually exclusive silence + private tool -> conflict (None), never sends!
    mixed_resp = LLMResponse(
        role="assistant",
        completion_text='{"action":"stay_silent"}',
        tools_call_name=["choose_artwork_destination"],
        tools_call_ids=["c1"],
        tools_call_args=[{"choice": "private", "text": "caption"}],
    )
    assert artwork_choice(mixed_resp) is None
    assert resolve_share_response(mixed_resp, allow_artwork_tool=True) == ("conflict", None)

    # R7: Control embedded in tool caption -> conflict!
    caption_ctrl = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["choose_artwork_destination"],
        tools_call_ids=["c2"],
        tools_call_args=[
            {"choice": "private", "text": '给你看\n{"action":"stay_silent"}'}
        ],
    )
    assert artwork_choice(caption_ctrl) is None

    # R7: Duplicate identical call ID -> deduped to 1 choice; same ID different args -> conflict!
    dup_same = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["choose_artwork_destination", "choose_artwork_destination"],
        tools_call_ids=["same-1", "same-1"],
        tools_call_args=[{"choice": "desk", "text": "月光"}, {"choice": "desk", "text": "月光"}],
    )
    kind, parsed = resolve_share_response(dup_same, allow_artwork_tool=True)
    assert kind == "artwork" and parsed.choice == "desk" and parsed.text == "月光"

    dup_diff_args = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["choose_artwork_destination", "choose_artwork_destination"],
        tools_call_ids=["same-1", "same-1"],
        tools_call_args=[{"choice": "desk", "text": "月光"}, {"choice": "private", "text": "月光"}],
    )
    assert resolve_share_response(dup_diff_args, allow_artwork_tool=True) == ("conflict", None)

    two_ids_same_dest = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["choose_artwork_destination", "choose_artwork_destination"],
        tools_call_ids=["id-1", "id-2"],
        tools_call_args=[{"choice": "private", "text": "月光"}, {"choice": "private", "text": "月光"}],
    )
    assert resolve_share_response(two_ids_same_dest, allow_artwork_tool=True) == ("conflict", None)

    # R7: Valid single tool + natural non-control prose -> allowed!
    natural_mixed = LLMResponse(
        role="assistant",
        completion_text="这幅想先放桌上。",
        tools_call_name=["choose_artwork_destination"],
        tools_call_ids=["ok-1"],
        tools_call_args=[{"choice": "desk", "text": "桥下月色"}],
    )
    kind2, parsed2 = resolve_share_response(natural_mixed, allow_artwork_tool=True)
    assert kind2 == "artwork" and parsed2.choice == "desk" and parsed2.text == "桥下月色"

    # R5 classifier unit check: 403 trap must be False even with param="tools".
    assert not is_structured_tool_incompatibility(
        _http_err(403, {"error": {"param": "tools", "code": "tools_not_supported"}})
    )
    assert is_structured_tool_incompatibility(
        _http_err(400, {"error": {"param": "tools", "code": "unsupported_parameter"}})
    )
