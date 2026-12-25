"""Project IRIS V Batch B: Decision Provider Routing, Error Policy & Monotonic Deadlines (D01-D03).

Uses real DecisionService, SystemOneDecisionProvider (httpx.MockTransport),
participation.should_join_group, and PipelineScheduler with asyncio.Event
synchronization at real await boundaries (zero flaky sleeps, zero prompt edits).
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from astrbot.core.companion import participation
from astrbot.core.provider.decision import DecisionService
from astrbot.core.provider.entities import DecisionError
from astrbot.core.provider.sources.system_one_decision_source import (
    SystemOneDecisionProvider,
)
from tests.iris_stage2.test_companion_scenarios_iii import (
    _GROUP_A,
    _TZ,
    _drain_hooks,
    _make_group_event,
    scheduled_dialogue,
)
from tests.test_participation_decision_provider import (
    _FakeChatProvider,
    _FakeDecisionProvider,
    _FakeProviderManager,
    _build_harness,
)


@pytest.mark.asyncio
async def test_d01_single_resolution_no_swap_and_aba_generation(monkeypatch):
    """D01: Provider is resolved once; mid-flight swap or A->B->A generation bump blocks JOIN."""
    a = _FakeDecisionProvider(choice="JOIN")
    b = _FakeDecisionProvider(choice="JOIN")
    event, adm, chat = _build_harness(monkeypatch, decision_provider=a, chat_reply="JOIN")
    ctx = adm.owner.context
    cfg = {"enabled": True, "decision_provider_id": "chosen", "fallback_provider_id": ""}
    ctx.companion_configuration = {"proactive": {"group_participation": cfg}}
    ctx.provider_manager._registration_generation = 1
    ctx.provider_manager.inst_map = {"chosen": a}

    lookups: list[str] = []

    async def lookup(pid: str):
        lookups.append(pid)
        return a if len(lookups) == 1 else b

    ctx.provider_manager.get_provider_by_id = lookup
    entered = asyncio.Event()
    release = asyncio.Event()
    orig_ask = a.ask

    async def gated_ask(*args, **kwargs):
        entered.set()
        await release.wait()
        return await orig_ask(*args, **kwargs)

    a.ask = gated_ask

    task = asyncio.create_task(participation.should_join_group(event, adm))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    # Simulate A -> B -> A replacement: same object A restored, but generation bumped.
    ctx.provider_manager.inst_map["chosen"] = b
    ctx.provider_manager._registration_generation = 2
    ctx.provider_manager.inst_map["chosen"] = a
    ctx.provider_manager._registration_generation = 3
    release.set()

    joined = await asyncio.wait_for(task, timeout=2.0)
    assert joined is False
    assert lookups == ["chosen"]
    assert len(a.calls) == 1
    assert len(b.calls) == 0
    assert len(chat) == 0
    diag = event.get_extra("_companion_participation_diag")
    assert diag["reason"] == "revoked_or_disabled"
    assert diag["decision_calls"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    ["disable", "config_id_change", "owner_inactive", "event_stopped", "admission_changed"],
)
async def test_d01_midflight_authorization_mutations_reject_late_join(
    monkeypatch, mutation: str
):
    """D01: Disabling, changing config, stopping event, or revoking admission mid-ask blocks JOIN."""
    dp = _FakeDecisionProvider(choice="JOIN")
    event, adm, chat = _build_harness(monkeypatch, decision_provider=dp, chat_reply="JOIN")
    ctx = adm.owner.context
    cfg = {"enabled": True, "decision_provider_id": "chosen", "fallback_provider_id": ""}
    ctx.companion_configuration = {"proactive": {"group_participation": cfg}}
    ctx.provider_manager._by_id["chosen"] = dp
    ctx.provider_manager.inst_map = {"chosen": dp}

    entered = asyncio.Event()
    release = asyncio.Event()
    orig_ask = dp.ask

    async def gated_ask(*args, **kwargs):
        entered.set()
        await release.wait()
        return await orig_ask(*args, **kwargs)

    dp.ask = gated_ask

    task = asyncio.create_task(participation.should_join_group(event, adm))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    if mutation == "disable":
        cfg["enabled"] = False
    elif mutation == "config_id_change":
        cfg["decision_provider_id"] = "other_provider"
    elif mutation == "owner_inactive":
        adm.owner.active = False
    elif mutation == "event_stopped":
        event.is_stopped = lambda: True
    elif mutation == "admission_changed":
        event.set_extra("_companion_group_admission", None)
    release.set()

    joined = await asyncio.wait_for(task, timeout=2.0)
    assert joined is False
    assert len(dp.calls) == 1
    assert len(chat) == 0


@pytest.mark.asyncio
async def test_d01_explicit_missing_provider_never_inherits_or_escalates(monkeypatch):
    """D01/D02: Explicit missing decision_provider_id neither inherits global default nor escalates to unconfigured chat."""
    default_dp = _FakeDecisionProvider(choice="JOIN")
    event, adm, chat = _build_harness(
        monkeypatch, decision_provider=default_dp, chat_reply="JOIN"
    )
    ctx = adm.owner.context
    ctx.companion_configuration = {
        "proactive": {
            "group_participation": {
                "enabled": True,
                "decision_provider_id": "nonexistent_dp",
                "fallback_provider_id": "",
            }
        }
    }

    joined = await participation.should_join_group(event, adm)
    assert joined is False
    assert default_dp.calls == []
    assert chat == []
    diag = event.get_extra("_companion_participation_diag")
    assert diag["reason"] == "provider_missing"
    assert diag["error_category"] == "provider_missing"


@pytest.mark.asyncio
async def test_d01_removed_fallback_candidate_blocked(monkeypatch):
    """D01: Removing fallback provider from provider_manager.provider_insts blocks fallback execution."""
    dp = _FakeDecisionProvider(
        error=DecisionError("503", category="upstream_unavailable", status_code=503, retryable=True)
    )
    event, adm, chat = _build_harness(monkeypatch, decision_provider=dp, chat_reply="JOIN")
    chat_prov = _FakeChatProvider()
    adm.owner.context.get_all_providers = lambda: [chat_prov]
    adm.owner.context.provider_manager.provider_insts = [chat_prov]

    orig_ask = dp.ask

    async def ask_and_remove(*args, **kwargs):
        adm.owner.context.provider_manager.provider_insts.clear()
        return await orig_ask(*args, **kwargs)

    dp.ask = ask_and_remove
    joined = await participation.should_join_group(event, adm)
    assert joined is False
    assert len(dp.calls) == 1
    assert len(chat) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected_chat", "expected_join", "expected_cat"),
    [
        (
            200,
            {"model": "Kev-4B", "answers": {"answer": {"type": "choice", "choice": "o2", "confidence": 0.9, "probabilities": {"o1": 0.1, "o2": 0.9}}}},
            0,
            False,
            None,
        ),
        (
            200,
            {"model": "Kev-4B", "answers": {"answer": {"type": "choice", "choice": "o1", "confidence": 0.9, "probabilities": {"o1": 0.9, "o2": 0.1}}}},
            0,
            True,
            None,
        ),
        (401, {"error": "unauthorized"}, 0, False, "auth_denied"),
        (403, {"error": "forbidden"}, 0, False, "auth_denied"),
        (429, {"error": "rate_limited"}, 0, False, "rate_limited"),
        (400, {"error": "bad_request"}, 0, False, "client_rejected"),
        (200, {"answers": {"answer": {"type": "choice", "choice": "INVALID"}}}, 0, False, "contract_violation"),
        (503, {"error": "unavailable"}, 1, True, "upstream_unavailable"),
    ],
)
async def test_d02_structured_error_policy_matrix(
    monkeypatch, status: int, body: dict, expected_chat: int, expected_join: bool, expected_cat: str | None
):
    """D02: Real SystemOneDecisionProvider enforces strict non-escalation for 401/403/429/400/contract, allows 503 authorized fallback."""
    submitted: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        submitted.append(json.loads(request.content))
        headers = {"Retry-After": "10"} if status == 429 else {}
        return httpx.Response(status, json=body, headers=headers)

    provider = SystemOneDecisionProvider(
        {
            "id": "chosen",
            "api_base": "https://offline.invalid/v1/systemone",
            "model": "Kev-4B",
            "key": "synthetic-secret-token",
            "timeout": 2,
            "total_timeout": 4,
        },
        {},
        transport=httpx.MockTransport(handler),
    )
    try:
        event, adm, chat = _build_harness(
            monkeypatch,
            decision_provider=provider,
            chat_reply="JOIN",
            text="群聊正常测试消息M8821",
        )
        joined = await participation.should_join_group(event, adm)
        assert len(submitted) == 1
        assert len(chat) == expected_chat
        assert joined is expected_join
        diag = event.get_extra("_companion_participation_diag")
        assert diag["error_category"] == expected_cat
        assert "synthetic-secret-token" not in json.dumps(diag)
        assert "M8821" not in json.dumps(diag)
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_d02_permission_error_never_falls_back(monkeypatch):
    """D02: PermissionError raised by decision provider never forwards payload to fallback."""
    dp = _FakeDecisionProvider(error=PermissionError("policy denied"))
    event, adm, chat = _build_harness(monkeypatch, decision_provider=dp, chat_reply="JOIN")
    joined = await participation.should_join_group(event, adm)
    assert joined is False
    assert len(dp.calls) == 1
    assert len(chat) == 0
    assert event.get_extra("_companion_participation_diag")["error_category"] == "permission_denied"


@pytest.mark.asyncio
async def test_d02_decision_request_private_db_differential(tmp_path: Path, monkeypatch):
    """D02/M07: Two identical group events with completely different owner private state yield byte-identical decision requests."""
    captured_states: list[dict] = []

    for variant in ("private_alpha", "private_beta"):
        sub_dir = tmp_path / variant
        sub_dir.mkdir(parents=True, exist_ok=True)
        async with scheduled_dialogue(sub_dir, monkeypatch, stream=False) as (h, s, p, _):
            monkeypatch.setattr(
                participation,
                "_resolve_local_now",
                lambda *_: datetime(2026, 12, 17, 14, 0, tzinfo=_TZ),
            )
            # Seed completely different owner-private state in each isolated DB
            soul = h.ctx.companion_soul
            if variant == "private_alpha":
                await soul.record_private_note(
                    persona_id="Gemini",
                    title="主人绝密日记Alpha",
                    content="主人偷偷准备了白瓷灯塔和三份秘密礼物Alpha9999",
                ) if hasattr(soul, "record_private_note") else None
                h.ctx.companion_configuration.setdefault("memory", {})
            else:
                await h.ctx.companion.memory.remember(
                    await _make_group_event(h, _GROUP_A, 91000, 501, "云", "占位", ts=1765950000),
                    content="公开群聊无关条目Beta",
                    subject_id="501",
                ) if False else None
            # Also seed an owner-private DM memory directly in private_alpha ONLY
            if variant == "private_alpha":
                from tests.iris_stage2.test_companion_scenarios_iii import _run_private_turn

                await _run_private_turn(
                    h,
                    s,
                    p,
                    mid=91101,
                    text="这是主人独享绝密暗号SECRET_ALPHA_XYZ，只有私聊知道",
                    ts=1765950100,
                    reply="好呀，我记住这个绝密暗号SECRET_ALPHA_XYZ啦",
                )

            dp = _FakeDecisionProvider(choice="LISTEN")
            h.ctx.decision = DecisionService(_FakeProviderManager(dp))
            h.ctx.companion_configuration.setdefault("proactive", {})[
                "group_participation"
            ] = {"enabled": True}
            from astrbot.core.star.filter.event_message_type import (
                EventMessageType,
                EventMessageTypeFilter,
            )
            from astrbot.core.star.star_handler import (
                EventType,
                StarHandlerMetadata,
                star_handlers_registry,
            )

            plugin = star_handlers_registry._handlers[0].handler.__self__
            module = type(plugin).__module__
            obs = StarHandlerMetadata(
                EventType.AdapterMessageEvent,
                module + "_observe_group",
                "observe_group",
                module,
                plugin.observe_group,
                [EventMessageTypeFilter(EventMessageType.ALL)],
            )
            monkeypatch.setattr(
                star_handlers_registry, "_handlers", [obs, *star_handlers_registry._handlers]
            )
            h.ctx.get_all_providers = lambda: []
            ev = await _make_group_event(
                h, _GROUP_A, 91201, 501, "云", "今天下午阳光真不错呀", ts=1765951200, at_self=False
            )
            await asyncio.wait_for(s.execute(ev), 20)
            await _drain_hooks(h, ev)
            assert len(dp.calls) == 1
            captured_states.append(dp.calls[0]["state"])

    s_alpha = json.dumps(captured_states[0], ensure_ascii=False, sort_keys=True)
    s_beta = json.dumps(captured_states[1], ensure_ascii=False, sort_keys=True)
    assert "SECRET_ALPHA_XYZ" not in s_alpha
    assert s_alpha == s_beta


@pytest.mark.asyncio
@pytest.mark.parametrize("delay_ms,deadline_ms,expect_join", [(0, 80, True), (25, 220, True), (230, 80, False)])
async def test_d03_monotonic_deadline_never_extended(
    monkeypatch, delay_ms: int, deadline_ms: int, expect_join: bool
):
    """D03: Explicit caller deadline is strictly honored and never extended to 4s."""
    dp = _FakeDecisionProvider(choice="JOIN")
    event, adm, chat = _build_harness(monkeypatch, decision_provider=dp, chat_reply="JOIN")
    orig_ask = dp.ask

    async def slow_ask(*args, **kwargs):
        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000.0)
        return await orig_ask(*args, **kwargs)

    dp.ask = slow_ask
    loop = asyncio.get_running_loop()
    t0 = time.monotonic()
    joined = await participation.should_join_group(
        event, adm, deadline=loop.time() + (deadline_ms / 1000.0)
    )
    elapsed = time.monotonic() - t0
    assert joined is expect_join
    if not expect_join:
        assert elapsed < 0.18
    assert len(chat) == 0


@pytest.mark.asyncio
async def test_d03_expired_deadline_makes_zero_external_calls(monkeypatch):
    """D03: Already-expired caller deadline (remaining <= 0) makes 0 provider calls."""
    dp = _FakeDecisionProvider(choice="JOIN")
    event, adm, chat = _build_harness(monkeypatch, decision_provider=dp, chat_reply="JOIN")
    loop = asyncio.get_running_loop()
    joined = await participation.should_join_group(event, adm, deadline=loop.time() - 0.01)
    assert joined is False
    assert dp.calls == []
    assert chat == []


@pytest.mark.asyncio
async def test_d03_cancelled_error_propagates_cleanly(monkeypatch):
    """D03: asyncio.CancelledError propagates without swallowing or fallback escalation."""
    dp = _FakeDecisionProvider(choice="JOIN")
    event, adm, chat = _build_harness(monkeypatch, decision_provider=dp, chat_reply="JOIN")
    entered = asyncio.Event()

    async def hang_ask(*args, **kwargs):
        entered.set()
        await asyncio.sleep(10)

    dp.ask = hang_ask
    task = asyncio.create_task(participation.should_join_group(event, adm))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert chat == []
