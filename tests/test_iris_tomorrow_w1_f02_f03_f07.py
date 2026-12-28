"""Project Iris W1 tests for F02 (planning JSON/failover), F03 (QZone patrol/reconciliation), and F07 (log redaction/attempts)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from astrbot.core.companion import proactive_schedule as schedule_module
from astrbot.core.companion.life import (
    LIFE_ACTIONS,
    LifeProviderError,
    parse_life_decision,
    read_life_state,
)
from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.db.po import (
    ExternalActionJob,
    ExternalSourceHead,
    ExternalSourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.drawing_settings import ImageRoute
from astrbot.core.external_qzone.actions import HostQzoneActions
from astrbot.core.external_qzone.automation import HostQzoneAutomation
from astrbot.core.external_qzone.patrol import PatrolFailure, PatrolSummary
from astrbot.core.external_qzone.publication import HostQzonePublication
from astrbot.core.image_protocol import (
    DrawingError,
    ImageProtocol,
    _upstream_error_detail,
)
from astrbot.core.provider.sources.qwen_audio_stt_api import ASRSubmissionRejected
from astrbot.core.provider.sources.request_retry import (
    PROVIDER_RATE_LIMIT_UNTIL,
    provider_rate_limit_remaining,
)
from astrbot.core.source_audio import SourceAudio, _SpeechUnavailable
from astrbot.core.source_images import SourceImages
from astrbot.core.utils.shared_reads import SharedReads

NOW = datetime(2030, 1, 15, 14, tzinfo=UTC)
OWNER_DOMAIN = '["onebot","bot","42","cat","FriendMessage","123"]'
GROUP_DOMAIN = '["onebot","bot","42","cat","GroupMessage","456"]'


@pytest_asyncio.fixture
async def life_context_factory(tmp_path, monkeypatch):
    databases = []
    for route in ("primary-provider", "backup-provider"):
        monkeypatch.setitem(PROVIDER_RATE_LIMIT_UNTIL, route, 0.0)
    monkeypatch.setattr(
        schedule_module, "load_life_persona", AsyncMock(return_value="Iris")
    )

    async def make(name: str, *, fallback_provider_ids=()):
        database = SQLiteDatabase(str(tmp_path / f"{name}.db"))
        databases.append(database)
        await database.initialize()
        companion = SimpleNamespace(
            database=database,
            domain=lambda _event: GROUP_DOMAIN,
            journal=SimpleNamespace(
                find_owner_diary_domains=AsyncMock(return_value=[OWNER_DOMAIN])
            ),
        )
        host_cfg = {
            "timezone": "UTC",
            "agent_runner": {
                "config": {
                    "model": {
                        "fallback_provider_ids": list(fallback_provider_ids),
                    }
                }
            },
        }
        providers = {
            "primary-provider": SimpleNamespace(
                provider_config={"id": "primary-provider"}
            ),
            **{
                fb: SimpleNamespace(provider_config={"id": fb})
                for fb in fallback_provider_ids
            },
        }
        context = SimpleNamespace(
            now=NOW,
            persona_id="cat",
            companion=companion,
            sources=SimpleNamespace(database=database),
            companion_configuration={
                "proactive": {
                    "enabled": True,
                    "life_enabled": True,
                    "life_provider_id": "primary-provider",
                    "quiet_hours_start": 23,
                    "quiet_hours_end": 8,
                    "provider_timeout_seconds": 15,
                    "error_retry_seconds": 120,
                },
                "qzone": {"admin_uins": ["123"]},
            },
            get_config=lambda *_a, **_kw: host_cfg,
            get_provider_by_id=lambda pid: providers.get(pid),
            llm_generate=AsyncMock(),
            companion_configured_actions=SimpleNamespace(
                resolve_account=AsyncMock(return_value=(object(), "42"))
            ),
            companion_soul=SimpleNamespace(
                maybe_run_sleep_cycle=AsyncMock(),
                store=SimpleNamespace(
                    list_active_obsessions=AsyncMock(return_value=[]),
                    get_mood_state=AsyncMock(return_value=None),
                ),
            ),
        )
        return context

    yield make
    for db in databases:
        await db.engine.dispose()


def _make_schedule(context, *, llm_call=None):
    schedule = HostProactiveSchedule(
        context, clock=context.now.timestamp, llm_call=llm_call
    )
    schedule._permitted = AsyncMock(return_value=True)
    schedule._candidates = AsyncMock(
        return_value={
            ("group", "456"): {"target_type": "group", "target_id": "456"},
        }
    )
    schedule._authorize_wake = AsyncMock(return_value=True)
    schedule._dispatch = AsyncMock(return_value="dispatched")
    schedule._run_owner_share_if_ready = AsyncMock()
    return schedule


# ===========================================================================
# F02 — Matrix #38: parse_life_decision top-level JSON scanning & validation
# ===========================================================================


def test_f02_m38_parse_life_decision_blocks_nested_example_and_truncated_dicts():
    nested_payload = json.dumps(
        {
            "thought": "先想想例子",
            "example": {"action": "speak", "target_type": "friend"},
        },
        ensure_ascii=False,
    )
    # require_action=True MUST NOT let nested {"action": "speak"} hijack the decision.
    with pytest.raises(LifeProviderError) as err:
        parse_life_decision(nested_payload, require_action=True)
    assert err.value.reason == "invalid_json"

    # require_action=False (used by _react) returns the outer object, NOT the nested one.
    reaction = parse_life_decision(nested_payload, require_action=False)
    assert reaction["thought"] == "先想想例子"
    assert "action" not in reaction

    # Truncated outer JSON with a valid nested object inside must also fail closed.
    truncated_nested = '{"thought": "half", "example": {"action": "speak"}'
    with pytest.raises(LifeProviderError) as trunc_err:
        parse_life_decision(truncated_nested, require_action=True)
    assert trunc_err.value.reason == "invalid_json"

    # Actionless fallback dict must be rejected when require_action=True.
    with pytest.raises(LifeProviderError) as actionless_err:
        parse_life_decision('{"thought": "half"}', require_action=True)
    assert actionless_err.value.reason == "invalid_json"

    # Reaction dicts without action still work when require_action=False.
    assert parse_life_decision('{"thought": "half"}') == {"thought": "half"}


def test_f02_m38_parse_life_decision_rejects_multiple_conflicting_actions_and_enforces_allowlist():
    conflicting = '{"action": "rest", "thought": "累了"} {"action": "stay_silent", "thought": "安静"}'
    with pytest.raises(LifeProviderError) as err:
        parse_life_decision(conflicting, require_action=True)
    assert err.value.reason == "invalid_json"

    duplicate = '{"action": "rest", "thought": "a"} {"action": "rest", "thought": "b"}'
    with pytest.raises(LifeProviderError) as dup_err:
        parse_life_decision(duplicate, require_action=True)
    assert dup_err.value.reason == "invalid_json"

    # Preamble metadata before a single valid action still parses cleanly.
    with_preamble = 'metadata {"confidence": 0.9}\n{"action": "stay_silent", "thought": "先发会儿呆"}'
    parsed = parse_life_decision(
        with_preamble, allowed_actions=LIFE_ACTIONS, require_action=True
    )
    assert parsed["action"] == "stay_silent"

    # accept_public_plan only allowed when permitted by allowed_actions.
    accept_payload = '{"action": "accept_public_plan"}'
    assert (
        parse_life_decision(
            accept_payload,
            allowed_actions=LIFE_ACTIONS | {"accept_public_plan"},
            require_action=True,
        )["action"]
        == "accept_public_plan"
    )
    with pytest.raises(LifeProviderError) as disallowed:
        parse_life_decision(
            accept_payload, allowed_actions=LIFE_ACTIONS, require_action=True
        )
    assert disallowed.value.reason == "invalid_json"

    # Provider error response raises LifeProviderError with finish_reason.
    err_resp = SimpleNamespace(
        role="err", finish_reason="rate_limit", completion_text="SECRET_BODY"
    )
    with pytest.raises(LifeProviderError) as prov_err:
        parse_life_decision(err_resp, require_action=True)
    assert prov_err.value.reason == "rate_limit"


# ===========================================================================
# F02 — Matrix #39: proactive_schedule._plan failover, bounded retry & react failover
# ===========================================================================


@pytest.mark.asyncio
async def test_f02_m39_plan_failover_on_invalid_json_and_role_err_with_redacted_logs(
    life_context_factory, caplog
):
    context = await life_context_factory(
        "f02-failover", fallback_provider_ids=("backup-provider",)
    )
    seen_providers = []

    async def fake_llm_generate(**kwargs):
        seen_providers.append(kwargs["chat_provider_id"])
        if kwargs["chat_provider_id"] == "primary-provider":
            return SimpleNamespace(
                role="assistant",
                finish_reason="length",
                completion_text='{"thought": "SENSITIVE_PROMPT_SECRET_999"}',
            )
        return SimpleNamespace(
            role="assistant",
            finish_reason="stop",
            completion_text=json.dumps(
                {
                    "action": "live_activity",
                    "action_params": {"activity": "泡红茶"},
                    "thought": "想喝热茶",
                    "next_think_delay": 600,
                },
                ensure_ascii=False,
            ),
        )

    context.llm_generate = AsyncMock(side_effect=fake_llm_generate)
    schedule = _make_schedule(context, llm_call=None)

    with caplog.at_level(logging.WARNING):
        outcome = await schedule.run_once(force=True)

    assert outcome == "live_activity"
    assert seen_providers == ["primary-provider", "backup-provider"]
    assert (await read_life_state(context.companion.database))[
        "current_activity"
    ] == "泡红茶"

    warn_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "category=invalid_json" in warn_text
    assert "candidate_index=0" in warn_text
    assert "length_bucket=1-64" in warn_text
    assert "elapsed_ms=" in warn_text
    assert "finish_reason=length" in warn_text
    assert "SENSITIVE_PROMPT_SECRET_999" not in warn_text


@pytest.mark.asyncio
async def test_f02_m39_plan_single_provider_bounded_invalid_json_retry_and_no_fake_activity(
    life_context_factory,
):
    # 1) Single candidate succeeds on bounded retry #1
    ctx_ok = await life_context_factory("f02-retry-ok")
    calls_ok = []

    async def retry_then_ok(**_kw):
        calls_ok.append(1)
        if len(calls_ok) == 1:
            return '{"thought": "truncated"}'
        return json.dumps({"action": "stay_silent", "thought": "安静听雨"})

    schedule_ok = _make_schedule(ctx_ok, llm_call=AsyncMock(side_effect=retry_then_ok))
    assert await schedule_ok.run_once(force=True) == "stay_silent"
    assert len(calls_ok) == 2

    # 2) Persistent invalid_json stops after 1 retry (2 calls), returns "error",
    # never writes fake activities, never advances share state, never records stay_silent.
    ctx_fail = await life_context_factory("f02-retry-fail")
    calls_fail = []

    async def always_bad(**_kw):
        calls_fail.append(1)
        return '{"thought": "half", "example": {"action": "live_activity"}}'

    schedule_fail = _make_schedule(
        ctx_fail, llm_call=AsyncMock(side_effect=always_bad)
    )
    outcome = await schedule_fail.run_once(force=True)
    assert outcome == "error"
    assert len(calls_fail) == 2
    assert (await schedule_fail._state())["last_outcome"] == "error"
    assert (await read_life_state(ctx_fail.companion.database)).get(
        "current_activity", ""
    ) == ""
    schedule_fail._run_owner_share_if_ready.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["429", "all_cooled", "ready", "invalid_json"])
async def test_planner_obeys_shared_chat_cooldown(life_context_factory, case):
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner

    context = await life_context_factory(
        case, fallback_provider_ids=("backup-provider",)
    )
    schedule = _make_schedule(context)
    primary, backup = "primary-provider", "backup-provider"
    request = httpx.Request("POST", "https://example.invalid/")
    response = httpx.Response(429, request=request, headers={"Retry-After": "120"})
    error = httpx.HTTPStatusError("rate limited", request=request, response=response)
    if case in ("all_cooled", "invalid_json"):
        ToolLoopAgentRunner._mark_provider_rate_limited(backup, error)
    if case == "all_cooled":
        ToolLoopAgentRunner._mark_provider_rate_limited(primary, error)

    calls = []

    async def generate(**kwargs):
        route = kwargs["chat_provider_id"]
        assert kwargs["request_max_retries"] == 1
        assert await kwargs["provider_guard"](context.get_provider_by_id(route))
        calls.append(route)
        if case == "429" and route == primary:
            raise error
        if case == "invalid_json" and len(calls) == 1:
            return "invalid"
        return '{"action":"stay_silent"}'

    context.llm_generate = generate
    outcome = await asyncio.wait_for(schedule.run_once(force=True), timeout=3)
    if case == "all_cooled":
        assert not calls and outcome == "error"
        assert (await schedule._state())["next_think_at"] == NOW.timestamp() + 120
        schedule._run_owner_share_if_ready.assert_not_awaited()
        return

    assert outcome == "stay_silent"
    assert (
        calls
        == {
            "429": [primary, backup],
            "ready": [primary],
            "invalid_json": [primary, primary],
        }[case]
    )
    if case == "429":
        assert 110 < provider_rate_limit_remaining(primary) <= 120
        assert primary in ToolLoopAgentRunner._provider_rate_limit_until
        calls.clear()
        assert await schedule.run_once(force=True) == "stay_silent"
        assert calls == [backup]


@pytest.mark.asyncio
async def test_planner_429_reaches_fallback_without_adapter_sleep(
    life_context_factory, monkeypatch
):
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.provider.sources import openai_source
    from astrbot.core.star.context import Context

    primary, backup = "primary-provider", "backup-provider"
    context = await life_context_factory("adapter", fallback_provider_ids=(backup,))
    routes = {
        pid: openai_source.ProviderOpenAIOfficial(
            {
                "id": pid,
                "type": "openai_chat_completion",
                "api_base": "https://example.invalid/v1",
                "key": ["offline"],
                "model": "offline",
            },
            {},
        )
        for pid in (primary, backup)
    }
    try:
        request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
        error = httpx.HTTPStatusError(
            "rate limited",
            request=request,
            response=httpx.Response(
                429, headers={"Retry-After": "120"}, request=request
            ),
        )
        routes[primary]._query = AsyncMock(side_effect=error)
        routes[backup]._query = AsyncMock(
            return_value=LLMResponse(
                role="assistant", completion_text='{"action":"stay_silent"}'
            )
        )
        wait = AsyncMock(side_effect=AssertionError("unexpected adapter retry"))
        monkeypatch.setattr(openai_source, "wait_for_provider_retry", wait)
        context.provider_manager = SimpleNamespace(
            get_provider_by_id=AsyncMock(side_effect=routes.get)
        )
        context.get_provider_by_id = routes.get
        context.llm_generate = Context.llm_generate.__get__(context)

        schedule = _make_schedule(context)
        assert await asyncio.wait_for(schedule.run_once(force=True), 3) == "stay_silent"
        wait.assert_not_awaited()
        for route in routes.values():
            route._query.assert_awaited_once()
        assert 110 < provider_rate_limit_remaining(primary) <= 120
    finally:
        for route in routes.values():
            await route.terminate()


@pytest.mark.asyncio
async def test_f02_m39_plan_does_not_multiply_rate_limit_retries(
    life_context_factory, caplog
):
    context = await life_context_factory(
        "f02-rate-limit", fallback_provider_ids=("backup-provider",)
    )
    seen_providers = []

    class RateLimitError(RuntimeError):
        pass

    async def rate_limited(**kwargs):
        seen_providers.append(kwargs["chat_provider_id"])
        if kwargs["chat_provider_id"] == "primary-provider":
            raise RateLimitError("429 SECRET_RATE_LIMIT_BODY")
        return SimpleNamespace(
            role="err", finish_reason="rate_limit", completion_text="SECRET_ERR_BODY"
        )

    context.llm_generate = AsyncMock(side_effect=rate_limited)
    schedule = _make_schedule(context, llm_call=None)

    with caplog.at_level(logging.WARNING):
        outcome = await schedule.run_once(force=True)

    assert outcome == "error"
    # Exactly 1 attempt per candidate — zero extra retries on rate limit / role="err".
    assert seen_providers == ["primary-provider", "backup-provider"]
    assert (await schedule._state())["last_outcome"] == "error"
    schedule._run_owner_share_if_ready.assert_not_awaited()
    warn_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SECRET_RATE_LIMIT_BODY" not in warn_text
    assert "SECRET_ERR_BODY" not in warn_text


@pytest.mark.asyncio
async def test_f02_m39_react_fails_over_across_candidate_providers(
    life_context_factory, monkeypatch, caplog
):
    context = await life_context_factory(
        "f02-react-failover", fallback_provider_ids=("backup-provider",)
    )
    react_providers = []

    class RateLimitError(RuntimeError):
        pass

    async def fake_llm_generate(**kwargs):
        pid = kwargs["chat_provider_id"]
        if "available_life_actions" in kwargs["prompt"]:
            return json.dumps(
                {
                    "action": "explore_web",
                    "action_params": {"query": "catnip"},
                    "thought": "查一下",
                },
                ensure_ascii=False,
            )
        react_providers.append(pid)
        if pid == "primary-provider":
            raise RateLimitError("429 REACT_SECRET_PAYLOAD")
        return json.dumps(
            {"thought": "原来如此，好有趣！", "next_think_delay": 300},
            ensure_ascii=False,
        )

    context.llm_generate = AsyncMock(side_effect=fake_llm_generate)
    schedule = _make_schedule(context, llm_call=None)

    captured_react = {}

    async def fake_execute_life_action(ctx, decision, *, react=None, **_kw):
        resp = await react(json.dumps({"action": "explore_web", "evidence": ["x"]}))
        captured_react["parsed"] = parse_life_decision(resp)
        return {"outcome": "completed", "entry": None, "state": {}}

    monkeypatch.setattr(
        schedule_module, "execute_life_action", fake_execute_life_action
    )

    with caplog.at_level(logging.WARNING):
        outcome = await schedule.run_once(force=True)

    assert outcome == "completed"
    assert react_providers == ["primary-provider", "backup-provider"]
    assert captured_react["parsed"]["thought"] == "原来如此，好有趣！"
    warn_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "REACT_SECRET_PAYLOAD" not in warn_text
    assert "candidate_index=0" in warn_text


# ===========================================================================
# F03 — Matrix #45, #46, #47, #48: PatrolSummary, patrol partial success,
# broadened readback reconciliation, and run_replies unavailable feed tracking
# ===========================================================================


def test_f03_m45_patrol_summary_structured_breakdown_and_backwards_compat():
    summary = PatrolSummary()
    summary.record({"state": "acknowledged"})
    summary.record({"state": "not_submitted", "reason": "unresolved_comment"})

    assert summary.current_run_failures == 0
    assert summary.preexisting_unresolved == 1
    assert summary.partial_success is True
    assert summary.only_preexisting_unresolved is False
    assert summary.current_run_error("comment") == ""
    # Backwards-compatible error() still includes skipped_unresolved.
    compat_err = summary.error("comment")
    assert "confirmed=1, unknown=0, failed=0, skipped_unresolved=1" in compat_err
    assert "unresolved_comment=1" in compat_err

    breakdown = summary.summary_dict()
    assert breakdown["confirmed"] == 1
    assert breakdown["current_run_failures"] == 0
    assert breakdown["preexisting_unresolved"] == 1
    assert breakdown["partial_success"] is True
    assert breakdown["reasons"] == {"unresolved_comment": 1}

    sticky_only = PatrolSummary()
    sticky_only.record({"state": "not_submitted", "reason": "reply_result_unknown"})
    assert sticky_only.partial_success is False
    assert sticky_only.only_preexisting_unresolved is True
    assert sticky_only.current_run_error("reply") == ""

    failed_summary = PatrolSummary()
    failed_summary.record({"state": "acknowledged"})
    failed_summary.record({"state": "unknown", "reason": "qzone_http_timeout"})
    assert failed_summary.current_run_failures == 1
    assert failed_summary.partial_success is False
    assert "unknown=1" in failed_summary.current_run_error("comment")


def _make_qzone_event(bot_id="10001", sender_id="10001"):
    extras = {"_companion_prepared": SimpleNamespace(domain=OWNER_DOMAIN)}
    return SimpleNamespace(
        get_self_id=lambda: bot_id,
        get_sender_id=lambda: sender_id,
        get_group_id=lambda: "",
        get_extra=lambda key, default=None: extras.get(key, default),
    )


@pytest.mark.asyncio
async def test_f03_m46_comment_patrol_partial_success_sticky_unresolved_and_honest_unknown(
    caplog,
):
    def build_auto(participation_outcomes):
        auto = HostQzoneAutomation.__new__(HostQzoneAutomation)
        auto.context = SimpleNamespace(companion_configuration=None)
        auto._active = True
        auto.authorize = AsyncMock(return_value=True)
        auto._reconcile_retained_comments = AsyncMock()
        auto._reconcile_visible_comment = AsyncMock()
        auto.service = SimpleNamespace(
            feeds=SimpleNamespace(
                list=AsyncMock(
                    return_value=SimpleNamespace(
                        content=[
                            SimpleNamespace(
                                text=json.dumps(
                                    {
                                        "state": "available",
                                        "primary_source_ids": [
                                            f"2000{i}/p{i}"
                                            for i in range(len(participation_outcomes))
                                        ],
                                        "unavailable_items": [],
                                        "pagination": {},
                                    }
                                )
                            )
                        ]
                    )
                )
            ),
            sources=SimpleNamespace(
                read_external_source=AsyncMock(
                    side_effect=lambda _ev, _ns, sid: {
                        "state": "available",
                        "revision": f"rev-{sid}",
                        "payload": {
                            "sender_id": "20001",
                            "origin": {"comments": []},
                        },
                    }
                )
            ),
        )
        auto.actions = SimpleNamespace(
            participation=SimpleNamespace(
                run=AsyncMock(side_effect=participation_outcomes)
            )
        )
        return auto

    event = _make_qzone_event()
    settings = {"trigger": {"comment_latest_count": 2}, "max_feed_limit": 20}

    # 1) confirmed=1 + skipped_unresolved=1 -> partial_success completes cleanly with structured warning.
    auto_partial = build_auto(
        [
            {"comment": {"state": "not_submitted", "reason": "unresolved_comment"}},
            {"comment": {"state": "acknowledged"}},
        ]
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        outcome = await auto_partial._cycle(event, settings)
    assert outcome.state == "completed"
    warn_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "status=partial_success" in warn_text
    assert "confirmed=1" in warn_text
    assert "skipped_unresolved=1" in warn_text

    # 2) confirmed=0 + skipped_unresolved=1 -> sticky_unresolved completes without fail-looping.
    auto_sticky = build_auto(
        [{"comment": {"state": "not_submitted", "reason": "unresolved_comment"}}]
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        outcome_sticky = await auto_sticky._cycle(event, settings)
    assert outcome_sticky.state == "completed"
    warn_sticky = "\n".join(r.getMessage() for r in caplog.records)
    assert "status=sticky_unresolved" in warn_sticky
    assert "skipped_unresolved=1" in warn_sticky

    # 3) New unknown outcome in current run still raises PatrolFailure honestly.
    auto_unknown = build_auto(
        [{"comment": {"state": "unknown", "reason": "qzone_timeout"}}]
    )
    with pytest.raises(PatrolFailure) as err:
        await auto_unknown._cycle(event, settings)
    assert "unknown=1" in str(err.value)


@pytest.mark.asyncio
async def test_f03_m46_reply_patrol_partial_success_and_manual_unknown_distinction(
    caplog,
):
    def build_pub(reply_outcomes):
        pub = HostQzonePublication.__new__(HostQzonePublication)
        pub._can_generate = AsyncMock(return_value=True)
        pub.service = SimpleNamespace(
            configuration={"max_feed_limit": 20},
            feeds=SimpleNamespace(
                list=AsyncMock(
                    side_effect=[
                        SimpleNamespace(
                            content=[
                                SimpleNamespace(
                                    text=json.dumps(
                                        {
                                            "state": "available",
                                            "primary_source_ids": ["10001/p1"],
                                            "unavailable_items": [],
                                        }
                                    )
                                )
                            ]
                        ),
                        SimpleNamespace(
                            content=[
                                SimpleNamespace(
                                    text=json.dumps(
                                        {
                                            "state": "empty",
                                            "primary_source_ids": [],
                                            "unavailable_items": [],
                                        }
                                    )
                                )
                            ]
                        ),
                    ]
                )
            ),
        )
        pub.context = SimpleNamespace(
            sources=SimpleNamespace(
                read_external_source=AsyncMock(
                    return_value={
                        "state": "available",
                        "revision": "rev1",
                        "payload": {
                            "origin": {
                                "comments": [
                                    {"id": f"c{i}", "text": f"hi {i}"}
                                    for i in range(len(reply_outcomes))
                                ]
                            }
                        },
                    }
                )
            )
        )
        pub._reply_to = AsyncMock(side_effect=reply_outcomes)
        return pub

    event = _make_qzone_event()

    # Partial success: 1 skipped_unresolved + 1 acknowledged -> cron completes cleanly.
    pub_partial = build_pub(
        [
            {"state": "not_submitted", "reason": "reply_result_unknown"},
            {"state": "acknowledged"},
        ]
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        outcome, replied = await pub_partial.run_replies(event, manual=False)
    assert outcome.state == "completed"
    assert replied == 1
    assert "status=partial_success" in "\n".join(r.getMessage() for r in caplog.records)

    # Sticky unresolved only: cron completes cleanly without fail-loop; manual still reports "unknown".
    pub_sticky_cron = build_pub(
        [{"state": "not_submitted", "reason": "reply_result_unknown"}]
    )
    outcome_cron, replied_cron = await pub_sticky_cron.run_replies(event, manual=False)
    assert outcome_cron.state == "completed"
    assert replied_cron == 0

    pub_sticky_manual = build_pub(
        [{"state": "not_submitted", "reason": "reply_result_unknown"}]
    )
    outcome_manual, _ = await pub_sticky_manual.run_replies(event, manual=True)
    assert outcome_manual.state == "unknown"


@pytest.mark.asyncio
async def test_f03_m47_reconcile_visible_comment_settles_any_unknown_public_comment(
    tmp_path,
):
    database = SQLiteDatabase(str(tmp_path / "f03_reconcile.db"))
    await database.initialize()
    try:
        scope = '["aiocqhttp","bot","10001"]'
        account = scope
        source_id = "20001/post-42"
        before_payload = json.dumps(
            {
                "sender_id": "20001",
                "origin": {
                    "author_id": "20001",
                    "post_id": "post-42",
                    "comments": [],
                },
            }
        )
        before_rev = hashlib.sha256(before_payload.encode()).hexdigest()

        after_payload = json.dumps(
            {
                "sender_id": "20001",
                "origin": {
                    "author_id": "20001",
                    "post_id": "post-42",
                    "comments": [
                        {
                            "id": "cmt-9001",
                            "parent_id": None,
                            "author_id": "10001",
                            "text": "晚风好舒服呀",
                            "visibility": "public",
                        }
                    ],
                },
            }
        )
        after_rev = hashlib.sha256(after_payload.encode()).hexdigest()

        # Unknown comment with a timeout reason (NOT qzone_action_identity_missing),
        # different domain, and without generation_binding!
        other_domain = '["aiocqhttp","bot","10001","cat","GroupMessage","999"]'
        async with database.get_db() as session:
            session.add(
                ExternalSourceRevision(
                    scope=scope,
                    namespace="qzone",
                    source_id=source_id,
                    revision=before_rev,
                    payload=before_payload,
                )
            )
            session.add(
                ExternalSourceHead(
                    scope=scope,
                    namespace="qzone",
                    source_id=source_id,
                    revision=after_rev,
                    allowed=True,
                )
            )
            session.add(
                ExternalActionJob(
                    job_id="job-timeout-1",
                    account=account,
                    domain=other_domain,
                    namespace="qzone",
                    fingerprint="fp-timeout-1",
                    source_refs="[]",
                    claim_token="claim-1",
                    state="unknown",
                    created_at=100.0,
                    updated_at=100.0,
                    request=json.dumps(
                        {
                            "operation": "comment",
                            "private": False,
                            "source_id": source_id,
                            "source_revision": before_rev,
                            "target_author_id": "20001",
                            "target_post_id": "post-42",
                            "text": "晚风好舒服呀",
                        },
                        ensure_ascii=False,
                    ),
                    receipt=json.dumps(
                        {"state": "unknown", "reason": "qzone_http_timeout"}
                    ),
                )
            )
            # Another post whose comment is NOT visible on readback must stay unknown.
            session.add(
                ExternalActionJob(
                    job_id="job-missing-2",
                    account=account,
                    domain=other_domain,
                    namespace="qzone",
                    fingerprint="fp-missing-2",
                    source_refs="[]",
                    claim_token="claim-2",
                    state="unknown",
                    created_at=100.0,
                    updated_at=100.0,
                    request=json.dumps(
                        {
                            "operation": "comment",
                            "private": False,
                            "source_id": "20001/post-99",
                            "source_revision": before_rev,
                            "target_author_id": "20001",
                            "target_post_id": "post-99",
                            "text": "没有发出成功",
                        },
                        ensure_ascii=False,
                    ),
                    receipt=json.dumps({"state": "unknown", "reason": "qzone_timeout"}),
                )
            )
            await session.commit()

        @asynccontextmanager
        async def feedback_tx(_event, _prepared, _refs):
            async with database.get_db() as session, session.begin():
                yield session, None

        async def read_in_session(_session, _event, _ns, sid, checks=None):
            assert sid == source_id
            return {"revision": after_rev, "payload": json.loads(after_payload)}

        auto = HostQzoneAutomation.__new__(HostQzoneAutomation)
        auto._active = True
        auto.authorize = AsyncMock(return_value=True)
        auto.is_current = lambda _ev: True
        auto.actions = SimpleNamespace(
            _new_public_comment_id=HostQzoneActions._new_public_comment_id
        )
        auto.service = SimpleNamespace(
            sources=SimpleNamespace(
                _scope=lambda _ev: scope,
                _read_external_in_session=read_in_session,
                _authority_current=lambda _ev, _checks: True,
            )
        )
        auto.context = SimpleNamespace(
            companion=SimpleNamespace(
                database=database,
                _feedback_transaction=feedback_tx,
            )
        )

        event = _make_qzone_event(bot_id="10001")
        await auto._reconcile_visible_comment(
            event, {"source_id": source_id, "revision": after_rev}
        )

        async with database.get_db() as session:
            settled = await session.get(ExternalActionJob, "job-timeout-1")
            untouched = await session.get(ExternalActionJob, "job-missing-2")
            assert settled is not None
            assert settled.state == "acknowledged"
            receipt = json.loads(settled.receipt)
            assert receipt["comment_id"] == "cmt-9001"
            assert receipt["acknowledgement"] == "qzone_later_readback_confirmed"
            assert untouched is not None
            assert untouched.state == "unknown"
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_f03_m48_run_replies_records_unavailable_feed_source_with_trace(caplog):
    pub = HostQzonePublication.__new__(HostQzonePublication)
    pub._can_generate = AsyncMock(return_value=True)
    pub.service = SimpleNamespace(
        configuration={"max_feed_limit": 20},
        feeds=SimpleNamespace(
            list=AsyncMock(
                side_effect=[
                    SimpleNamespace(
                        content=[
                            SimpleNamespace(
                                text=json.dumps(
                                    {
                                        "state": "available",
                                        "primary_source_ids": ["10001/p-missing"],
                                        "unavailable_items": [],
                                    }
                                )
                            )
                        ]
                    ),
                    SimpleNamespace(
                        content=[
                            SimpleNamespace(
                                text=json.dumps(
                                    {
                                        "state": "empty",
                                        "primary_source_ids": [],
                                        "unavailable_items": [],
                                    }
                                )
                            )
                        ]
                    ),
                ]
            )
        ),
    )
    pub.context = SimpleNamespace(
        sources=SimpleNamespace(
            read_external_source=AsyncMock(
                return_value={"state": "unavailable", "reason": "source_revoked"}
            )
        )
    )
    event = _make_qzone_event()

    with caplog.at_level(logging.WARNING), pytest.raises(PatrolFailure) as err:
        await pub.run_replies(event, manual=False)

    assert "failed=1" in str(err.value)
    assert "source_revoked=1" in str(err.value)
    warn_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "skipped unavailable feed source" in warn_text
    assert "source_revoked" in warn_text


# ===========================================================================
# F07 — Redacted logs (source_audio, image_protocol) & effective_attempts (source_images)
# ===========================================================================


@pytest.mark.asyncio
async def test_f07_source_audio_sanitizes_asr_submission_rejected_warning(
    tmp_path, caplog
):
    database = SQLiteDatabase(str(tmp_path / "f07_audio.db"))
    await database.initialize()
    try:
        provider_cfg = {"id": "stt-1", "model": "qwen-asr"}
        for idx, (raw_error, expected_code, forbidden) in enumerate(
            [
                ("InvalidParameter", "InvalidParameter", None),
                (
                    "Invalid https://oss.example.com/clip.wav?token=SECRET_TOK_42 Bearer sk-1234567890",
                    "rejected",
                    "SECRET_TOK_42",
                ),
            ]
        ):
            provider_cfg = {"id": "stt-1", "model": "qwen-asr-filetrans"}
            provider = SimpleNamespace(
                provider_config=provider_cfg,
                get_model=lambda: "qwen-asr-filetrans",
                native_file_formats=(),
                get_segments=AsyncMock(side_effect=ASRSubmissionRejected(raw_error)),
            )
            context = SimpleNamespace(
                companion=SimpleNamespace(
                    database=database, domain=lambda _ev: OWNER_DOMAIN
                ),
                get_config=lambda _umo=None: {"provider_stt_settings": {"enable": True}},
                get_using_stt_provider_async=AsyncMock(return_value=provider),
            )
            audio = SourceAudio.__new__(SourceAudio)
            audio.context = context
            audio.database = database
            audio.images = SimpleNamespace(
                audio=AsyncMock(
                    return_value=SimpleNamespace(
                        path=tmp_path / f"clip_{idx}.wav",
                        time_offset_ms=0,
                        stream_index=0,
                        sample_rate=16000,
                        channels=1,
                        duration_ms=1000,
                        representation="decoded_full_rate_wav",
                    )
                )
            )
            audio._authorized = AsyncMock(return_value=True)
            event = SimpleNamespace(unified_msg_origin="umo-1")
            caplog.clear()
            with (
                caplog.at_level(logging.WARNING),
                pytest.raises(_SpeechUnavailable),
            ):
                await audio._generate(
                    event,
                    "platform",
                    f"src-{idx}",
                    "rev-1",
                    0,
                    "record",
                    OWNER_DOMAIN,
                    f"ident-{idx}",
                    None,
                )

            warn_text = "\n".join(r.getMessage() for r in caplog.records)
            assert f"ASRSubmissionRejected: {expected_code}" in warn_text
            if forbidden:
                assert forbidden not in warn_text
                assert "sk-1234567890" not in warn_text
                assert "oss.example.com" not in warn_text
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_f07_image_protocol_redacts_signed_urls_in_detail_and_warning_logs(
    caplog,
):
    raw_body = json.dumps(
        {
            "error": {
                "message": (
                    "Failed downloading "
                    "https://user:PASS_SECRET@bucket.example.com/private/img.png"
                    "?X-Amz-Signature=DEAD_BEEF_999&token=TOK_123 "
                    "with Bearer SECRET_BEARER_XYZ and sk-abcd1234567890"
                )
            }
        }
    ).encode()
    scrubbed = _upstream_error_detail(raw_body)
    assert scrubbed is not None
    assert "https://bucket.example.com/[URL_REDACTED]" in scrubbed
    assert "PASS_SECRET" not in scrubbed
    assert "DEAD_BEEF_999" not in scrubbed
    assert "TOK_123" not in scrubbed
    assert "SECRET_BEARER_XYZ" not in scrubbed
    assert "sk-abcd1234567890" not in scrubbed

    # Exercise live exception handler path (image_protocol.py:328-339) with signed URL
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(500, content=raw_body)
        )
    )
    try:
        proto = ImageProtocol(SimpleNamespace(client=client, _closed=False))
        route = ImageRoute(
            node_id="node-1",
            api_type="openai_image",
            base_url="https://api.example.com/v1",
            model="img-model",
            size="1024x1024",
            timeout=5.0,
            credentials=("cred-1",),
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING), pytest.raises(DrawingError) as err:
            await proto.generate(route, "tea")
        assert err.value.detail is not None
        assert "DEAD_BEEF_999" not in err.value.detail
        warn_text = "\n".join(r.getMessage() for r in caplog.records)
        assert "https://bucket.example.com/[URL_REDACTED]" in warn_text
        assert "DEAD_BEEF_999" not in warn_text
        assert "PASS_SECRET" not in warn_text
        assert "SECRET_BEARER_XYZ" not in warn_text
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_f07_source_images_logs_effective_attempts_not_base_attempts(
    tmp_path, caplog
):
    database = SQLiteDatabase(str(tmp_path / "f07_images.db"))
    await database.initialize()
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(404))
    )
    try:
        images = SourceImages.__new__(SourceImages)
        images._closed = False
        images.root = tmp_path
        images.database = database
        images.client = client
        images._released_clients = set()
        images._borrowed_transfers = {}
        images.sources = SimpleNamespace(
            _scope=lambda _ev: '["aiocqhttp","bot","10001"]',
        )
        images._reference = AsyncMock(
            return_value=(
                "https://primary.example.com/a.jpg",
                "https://mirror.example.com/a.jpg",
            )
        )
        images.reads = SharedReads()
        images._disk = AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw))
        event = SimpleNamespace(
            get_platform_name=lambda: "aiocqhttp",
            get_self_id=lambda: "10001",
        )

        caplog.clear()
        with caplog.at_level(logging.WARNING), pytest.raises(
            ValueError, match="HTTP request was rejected"
        ):
            # attempts=1, len(equivalents)=2 -> effective_attempts=2
            await images.resource(
                event,
                "src-1",
                "rev-1",
                0,
                kind="image",
                attempts=1,
            )

        warn_text = "\n".join(r.getMessage() for r in caplog.records)
        assert "attempt=2/2" in warn_text
        assert "attempt=2/1" not in warn_text
    finally:
        await client.aclose()
        await database.engine.dispose()
