"""Regression tests for Wave 2.2: rate-limit registry, routing, tz alignment, monotonic mood cache, and schemas."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from astrbot.core.agent.message import Message
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.companion import participation
from astrbot.core.companion.model_routes import read_model_routes
from astrbot.core.companion.proactive_schedule import (
    HostProactiveSchedule,
    _is_auth_error,
    _order_plan_routes,
)
from astrbot.core.companion.soul.living_snapshot import LivingSnapshot, OwnerScope
from astrbot.core.companion.soul.mood_physics import (
    MoodPhysicsEngine,
    MoodVector,
    describe_cat_posture,
    get_sky_phase,
)
from astrbot.core.companion.soul.sleep_memory import SleepMemoryEngine, day_key
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.provider.decision import DecisionService
from astrbot.core.provider.entities import DecisionError, LLMResponse, ProviderType
from astrbot.core.provider.provider import DecisionProvider
from astrbot.core.provider.rate_limit_registry import (
    ProviderRateLimitRegistry,
    extract_retry_after_seconds,
    get_rate_limit_registry,
    is_rate_limit_exception,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    get_rate_limit_registry().clear()
    participation._WARNED_NO_CLASSIFIER_KEYS.clear()
    yield
    get_rate_limit_registry().clear()
    participation._WARNED_NO_CLASSIFIER_KEYS.clear()


# ---------------------------------------------------------------------------
# 1. ProviderRateLimitRegistry
# ---------------------------------------------------------------------------


def test_registry_detects_nested_429_and_resource_exhausted():
    inner = RuntimeError("RESOURCE_EXHAUSTED: quota exceeded, Retry-After: 45s")
    outer = RuntimeError("upstream wrapper")
    outer.__cause__ = inner

    assert is_rate_limit_exception(outer) is True
    assert extract_retry_after_seconds(outer) == pytest.approx(45.0)
    assert is_rate_limit_exception(ValueError("normal failure")) is False
    assert is_rate_limit_exception(None) is False
    # Arbitrary number 429 without HTTP/error context must not false-positive
    assert is_rate_limit_exception(RuntimeError("message 429 saved")) is False


def test_registry_cooldown_and_earliest_ready_ordering():
    reg = ProviderRateLimitRegistry(default_cooldown_s=300.0, min_cooldown_s=30.0, max_cooldown_s=600.0)
    assert reg.mark_rate_limited("p1", retry_after_s=120.0, now=100.0) == 120.0
    assert reg.mark_rate_limited("p2", retry_after_s=45.0, now=100.0) == 45.0
    assert reg.is_cooling_down("p1", now=110.0) is True
    assert reg.cooldown_remaining("p1", now=110.0) == pytest.approx(110.0)
    assert reg.cooldown_until("p2", now=110.0) == pytest.approx(145.0)
    # All cooling -> pick earliest until (p2)
    assert reg.earliest_ready_provider(["p1", "p2"], now=110.0) == "p2"
    # When p3 is ready -> pick p3 immediately
    assert reg.earliest_ready_provider(["p1", "p2", "p3"], now=110.0) == "p3"
    # After p2 expires -> p2 is ready
    assert reg.is_cooling_down("p2", now=146.0) is False
    assert reg.earliest_ready_provider(["p1", "p2"], now=146.0) == "p2"
    # Short retry_after does not shorten active longer cooldown
    reg.mark_rate_limited("p1", retry_after_s=30.0, now=110.0)
    assert reg.cooldown_until("p1", now=110.0) == pytest.approx(220.0)
    reg.clear("p1")
    assert reg.is_cooling_down("p1", now=110.0) is False


# ---------------------------------------------------------------------------
# 2. ToolLoopAgentRunner shared registry, LLMResponse(role="err") 429, all-cooled sort
# ---------------------------------------------------------------------------


def _make_provider(pid: str, model: str, handler=None):
    provider = MagicMock()
    provider.provider_config = {"id": pid, "modalities": []}
    provider.get_model.return_value = model
    provider.meta.return_value = SimpleNamespace(id=pid, model=model, type="openai")
    provider._ensure_message_to_dicts = lambda msgs: msgs
    provider.text_chat = AsyncMock(side_effect=handler) if handler else AsyncMock(
        return_value=LLMResponse(role="assistant", completion_text=f"ok:{pid}")
    )
    return provider


@pytest.mark.asyncio
async def test_runner_marks_429_from_err_response_and_sorts_all_cooled(monkeypatch):
    clock = [500.0]
    monkeypatch.setattr(
        "astrbot.core.agent.runners.tool_loop_agent_runner.time.monotonic",
        lambda: clock[0],
    )
    p1 = _make_provider(
        "prov_a",
        "model-a",
        handler=lambda **_: LLMResponse(
            role="err",
            completion_text="HTTP 429 RESOURCE_EXHAUSTED Retry-After: 90",
        ),
    )
    p2 = _make_provider("prov_b", "model-b")

    runner = object.__new__(ToolLoopAgentRunner)
    runner.provider = p1
    runner.fallback_providers = [p2]
    runner.streaming = False
    runner.req = None
    runner.run_context = SimpleNamespace(context=SimpleNamespace(event=None))
    runner._provider_context = lambda: [Message(role="user", content="hi")]
    runner._is_stop_requested = lambda: False
    runner._sanitize_malformed_tool_calls = lambda resp: None
    runner._request_replay_enabled = False
    runner.EMPTY_OUTPUT_RETRY_ATTEMPTS = 1
    runner.EMPTY_OUTPUT_RETRY_WAIT_MIN_S = 0
    runner.EMPTY_OUTPUT_RETRY_WAIT_MAX_S = 0

    async def fake_iter(**kwargs):
        resp = await runner.provider.text_chat(**kwargs)
        yield resp

    runner._iter_llm_responses = fake_iter

    out = [r async for r in runner._iter_llm_responses_with_fallback()]
    assert out[0].completion_text == "ok:prov_b"
    assert ToolLoopAgentRunner._rate_limit_registry.cooldown_remaining("prov_a", now=500.0) == pytest.approx(90.0)

    # All cooled: sort by earliest expiry ascending
    ToolLoopAgentRunner._rate_limit_registry.mark_rate_limited("prov_b", retry_after_s=40.0, now=500.0)
    ordered, _ = ToolLoopAgentRunner._order_candidates_for_rate_limit([p1, p2])
    assert [p.provider_config["id"] for p in ordered] == ["prov_b", "prov_a"]


# ---------------------------------------------------------------------------
# 3. model_routes exposes read-only cooldown_remaining_s
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_model_routes_exposes_cooldown_remaining():
    reg = get_rate_limit_registry()
    reg.mark_rate_limited("chat_fast", retry_after_s=120.0)
    p = _make_provider("chat_fast", "gemini-2.5-flash")
    manager = SimpleNamespace(
        providers_config=[{"id": "chat_cold", "model": "gpt-4o-mini", "type": "openai", "enable": True}],
        inst_map={"chat_fast": p},
        get_using_provider_async=AsyncMock(return_value=None),
    )
    ctx = SimpleNamespace(provider_manager=manager, get_all_stars=lambda: [])
    routes = await read_model_routes(ctx, {})
    by_id = {row["id"]: row for row in routes["providers"]}
    assert by_id["chat_fast"]["cooldown_remaining_s"] > 0.0
    assert by_id["chat_cold"]["cooldown_remaining_s"] == 0.0


# ---------------------------------------------------------------------------
# 4. participation: cross-provider 429 fallback, dynamic aliases, reasoning & warning
# ---------------------------------------------------------------------------


class _FakeRecall:
    def is_set(self) -> bool:
        return False


class _FakeDecision(DecisionProvider):
    def __init__(self, pid: str, error: Exception | None = None, choice: str = "JOIN"):
        super().__init__({"id": pid, "model": "generic-dec"}, {})
        self.set_model("generic-dec")
        self._error = error
        self._choice = choice
        self.calls = 0

    async def ask(self, questions, state=None, *, request_max_retries=0):
        self.calls += 1
        if self._error is not None:
            raise self._error
        raise AssertionError("not expected in this test")


class _FakeSources:
    def __init__(self, rows, entries):
        self._rows = rows
        self._entries = entries
        self.database = self

    def _scope(self, _event):
        return "group:99"

    @asynccontextmanager
    async def get_db(self):
        rows = self._rows

        class _Sess:
            async def execute(self, _stmt):
                class _Res:
                    def all(self):
                        return rows

                return _Res()

        yield _Sess()

    async def read_many_in_session(self, _sess, _event, keys, states_only=False):
        if states_only:
            return {k: {"state": self._entries[k]["state"]} for k in keys if k in self._entries}
        return {k: self._entries[k] for k in keys if k in self._entries}

    @contextmanager
    def watch_recalls(self, _watched):
        yield _FakeRecall()


class _FakeEvent:
    def __init__(self, message_id="m2", text="hello"):
        self.unified_msg_origin = "default:GroupMessage:99"
        self._extras = {}
        self.message_obj = SimpleNamespace(message_id=message_id, group_id="99")
        self._text = text
        self.is_at_or_wake_command = False

    def get_self_id(self):
        return "bot-1"

    def get_sender_id(self):
        return "u-1"

    def get_group_id(self):
        return "99"

    def get_platform_name(self):
        return "aiocqhttp"

    def is_private_chat(self):
        return False

    def is_stopped(self):
        return False

    def get_message_str(self):
        return self._text

    def get_messages(self):
        return []

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, val):
        self._extras[key] = val


@pytest.mark.asyncio
async def test_participation_429_cross_provider_fallback_and_warning(monkeypatch, caplog):
    monkeypatch.setattr(
        participation,
        "_resolve_local_now",
        lambda _ctx, _evt: datetime(2026, 12, 17, 14, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    dec_429 = _FakeDecision(
        "dec_primary",
        error=DecisionError("rate limited", status_code=429, category="rate_limited", retryable=True),
    )
    fb_chat = SimpleNamespace(
        get_model=lambda: "qwen3.8-flash",
        provider_config={"id": "chat_fallback"},
    )
    same_pid_chat = SimpleNamespace(
        get_model=lambda: "gemini-2.5-flash",
        provider_config={"id": "dec_primary"},
    )
    rows = [("m1", "r1"), ("m2", "r1")]
    entries = {
        ("m1", "r1"): {
            "state": "available",
            "source_kind": "platform_message",
            "delivery_kind": "text",
            "sender_id": "bot-1",
            "text": "hi",
            "occurred_at": 100.0,
            "mentions": (),
            "reply_to": (),
            "assets": (),
        },
        ("m2", "r1"): {
            "state": "available",
            "source_kind": "platform_message",
            "delivery_kind": "text",
            "sender_id": "u-1",
            "text": "有道理",
            "occurred_at": 110.0,
            "mentions": (),
            "reply_to": (),
            "assets": (),
        },
    }
    calls = []

    async def _llm_generate(**kwargs):
        calls.append(kwargs["chat_provider_id"])
        return SimpleNamespace(completion_text="JOIN", finish_reason="stop", role="assistant")

    manager = SimpleNamespace(
        providers_config=[],
        inst_map={},
        get_using_provider_async=AsyncMock(return_value=dec_429),
        get_provider_by_id=AsyncMock(return_value=None),
    )
    ctx = SimpleNamespace(
        sources=_FakeSources(rows, entries),
        companion_configuration={},
        decision=DecisionService(manager),
        provider_manager=manager,
        llm_generate=_llm_generate,
        get_all_providers=lambda: [same_pid_chat, fb_chat],
    )
    owner = SimpleNamespace(context=ctx, active=True)
    ctx.companion_hooks = owner
    ev = _FakeEvent(text="有道理")
    adm = participation.GroupAdmission(owner=owner, scope="group:99", origin=ev.unified_msg_origin, source_id="m2", revision="r1")
    ev.set_extra("_companion_group_admission", adm)

    joined = await participation.should_join_group(ev, adm)
    assert joined is True
    # dec_primary failed 429 -> cooled, skipped same_pid_chat, fell back to chat_fallback
    assert calls == ["chat_fallback"]
    assert get_rate_limit_registry().is_cooling_down("dec_primary") is True

    # When enabled but no decision or fallback model exists, warn ONCE
    empty_mgr = SimpleNamespace(
        providers_config=[],
        inst_map={},
        get_using_provider_async=AsyncMock(return_value=None),
        get_provider_by_id=AsyncMock(return_value=None),
    )
    ctx_empty = SimpleNamespace(
        sources=_FakeSources(rows, entries),
        companion_configuration={"proactive": {"group_participation": {"enabled": True}}},
        decision=DecisionService(empty_mgr),
        provider_manager=empty_mgr,
        llm_generate=_llm_generate,
        get_all_providers=lambda: [],
    )
    owner_empty = SimpleNamespace(context=ctx_empty, active=True)
    ctx_empty.companion_hooks = owner_empty
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            ev2 = _FakeEvent(text="有道理")
            adm2 = participation.GroupAdmission(owner=owner_empty, scope="group:99", origin=ev2.unified_msg_origin, source_id="m2", revision="r1")
            ev2.set_extra("_companion_group_admission", adm2)
            await participation.should_join_group(ev2, adm2)
    warns = [r for r in caplog.records if "no decision or lightweight fallback" in r.message]
    assert len(warns) == 1


def test_participation_dynamic_aliases_and_generic_lightweight_selection():
    assert participation.addresses_cat("猫猫在吗") is True
    assert participation.addresses_cat("小花在吗") is False
    assert participation.addresses_cat("小花在吗", aliases=("小花",)) is True
    assert participation.addresses_cat("抱抱小花", aliases=("小花",)) is True

    p_heavy = SimpleNamespace(get_model=lambda: "gpt-4.1", provider_config={"id": "p_heavy"})
    p_mini = SimpleNamespace(get_model=lambda: "gpt-4o-mini", provider_config={"id": "p_mini"})
    p_flash = SimpleNamespace(get_model=lambda: "gemini-2.5-flash", provider_config={"id": "p_flash"})
    chain = participation._select_group_join_fallback_chain([p_heavy, p_mini, p_flash])
    assert [p.get_model() for p in chain] == ["gemini-2.5-flash", "gpt-4o-mini"]

    p_reason = SimpleNamespace(get_model=lambda: "deepseek-r1-distill", provider_config={"id": "r1"})
    p_flag = SimpleNamespace(get_model=lambda: "custom-model", provider_config={"id": "cf", "reasoning": True})
    assert participation._uses_reasoning_classifier(p_reason) is True
    assert participation._uses_reasoning_classifier(p_flag) is True


# ---------------------------------------------------------------------------
# 5. proactive_schedule: 401/403 fast-stop and route ordering
# ---------------------------------------------------------------------------


def test_proactive_auth_error_and_route_order():
    class _AuthErr(Exception):
        status_code = 401

    assert _is_auth_error(_AuthErr("bad key")) is True
    assert _is_auth_error(PermissionError("denied")) is True
    assert _is_auth_error(RuntimeError("timeout")) is False

    get_rate_limit_registry().mark_rate_limited("p0", retry_after_s=120.0)
    ordered = _order_plan_routes(["p0", "p1", "p2"])
    assert ordered == [(1, "p1"), (2, "p2"), (0, "p0")]


@pytest.mark.asyncio
async def test_proactive_plan_fast_stops_on_401():
    class _Auth401(Exception):
        status_code = 401

    calls = []

    async def fake_llm(**kwargs):
        calls.append(kwargs["chat_provider_id"])
        raise _Auth401("invalid api key")

    @asynccontextmanager
    async def _empty_db():
        class _Sess:
            async def execute(self, _stmt):
                class _Res:
                    def all(self):
                        return []

                return _Res()

            async def scalars(self, _stmt):
                return []

        yield _Sess()

    fake_db = SimpleNamespace(
        insert_preference_or_update=AsyncMock(),
        get_preference=AsyncMock(return_value=None),
        get_db=_empty_db,
    )
    ctx = SimpleNamespace(
        companion=SimpleNamespace(database=fake_db),
        companion_configuration={
            "proactive": {"enabled": True, "provider_id": "p_auth", "life_enabled": False}
        },
        companion_configured_actions=SimpleNamespace(
            resolve_account=AsyncMock(return_value=(None, ""))
        ),
        get_config=lambda _umo=None: {
            "timezone": "Asia/Shanghai",
            "agent_runner": {"config": {"model": {"fallback_provider_ids": ["p_backup"]}}},
        },
        get_provider_by_id=lambda pid: SimpleNamespace(provider_config={"id": pid}),
        llm_generate=fake_llm,
    )
    sched = HostProactiveSchedule(ctx, llm_call=fake_llm)
    sched._permitted = AsyncMock(return_value=True)
    sched._candidates = AsyncMock(return_value={})
    config = sched._config()
    config["provider_timeout_seconds"] = 5
    now = datetime(2026, 12, 25, 14, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    with pytest.raises(_Auth401):
        await sched._plan(config, {"daily_count": 0, "history": []}, now)
    # 401 fast-stops without falling back to p_backup or retrying
    assert calls == ["p_auth"]


@pytest.mark.asyncio
async def test_proactive_plan_enforces_unified_total_budget(monkeypatch):
    calls = []

    async def slow_llm(**kwargs):
        calls.append(kwargs["chat_provider_id"])
        await asyncio.sleep(5)
        return SimpleNamespace(completion_text='{"action":"stay_silent"}', role="assistant")

    fake_db = SimpleNamespace(
        insert_preference_or_update=AsyncMock(),
        get_preference=AsyncMock(return_value=None),
    )
    ctx = SimpleNamespace(
        companion=SimpleNamespace(database=fake_db),
        companion_configuration={
            "proactive": {"enabled": True, "provider_id": "p_slow1", "life_enabled": False}
        },
        companion_configured_actions=SimpleNamespace(
            resolve_account=AsyncMock(return_value=(None, ""))
        ),
        get_config=lambda _umo=None: {
            "timezone": "Asia/Shanghai",
            "agent_runner": {"config": {"model": {"fallback_provider_ids": ["p_slow2"]}}},
        },
        get_provider_by_id=lambda pid: SimpleNamespace(provider_config={"id": pid}),
        llm_generate=slow_llm,
    )
    sched = HostProactiveSchedule(ctx, llm_call=slow_llm)
    sched._permitted = AsyncMock(return_value=True)
    sched._candidates = AsyncMock(return_value={})
    config = sched._config()
    config["provider_timeout_seconds"] = 0.2
    now = datetime(2026, 12, 25, 14, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    with pytest.raises(TimeoutError):
        await sched._plan(config, {"daily_count": 0, "history": []}, now)
    # First candidate exhausted total budget -> second candidate must NOT run
    assert calls == ["p_slow1"]


# ---------------------------------------------------------------------------
# 6. Timezone alignment: mood_physics & sleep_memory
# ---------------------------------------------------------------------------


def test_timezone_alignment_utc_vs_shanghai():
    # 2026-12-25 18:00 UTC == 2026-12-26 02:00 Asia/Shanghai (midnight + next day!)
    ts = datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc).timestamp()

    assert get_sky_phase(ts, tz="UTC")["phase"] == "dusk"
    assert get_sky_phase(ts, tz="Asia/Shanghai")["phase"] == "midnight"
    assert describe_cat_posture(MoodVector(), ts, tz="Asia/Shanghai")["sky_phase"]["phase"] == "midnight"
    assert day_key(ts, tz="UTC") == "2026-12-25"
    assert day_key(ts, tz="Asia/Shanghai") == "2026-12-26"

    engine = MoodPhysicsEngine(SimpleNamespace())
    utc_state = engine._owner_message_state(None, "hello", ts, tz="UTC")
    sh_state = engine._owner_message_state(None, "hello", ts, tz="Asia/Shanghai")
    assert sh_state["owner_fatigue_est"] > utc_state["owner_fatigue_est"]
    assert sh_state["warmth"] > utc_state["warmth"]


# ---------------------------------------------------------------------------
# 7. Monotonic OwnerLivingSnapshotCache.patch_mood
# ---------------------------------------------------------------------------


def test_owner_living_cache_patch_mood_rejects_stale_updates():
    ctx = SimpleNamespace(sources=SimpleNamespace(database=None))
    hooks = CompanionHooks(ctx)
    scope = OwnerScope("inst", "plat", "owner", 1, '["d"]')
    hooks.owner_living_cache.activate(scope)
    from astrbot.core.companion.soul.living_snapshot import _ScopeState

    hooks.owner_living_cache._states[scope] = _ScopeState(
        generation=1,
        snapshot=LivingSnapshot(
            scope=scope,
            generation=1,
            mood_mode="normal",
            private_mood=MoodVector(warmth=0.70, last_updated_ts=200.0),
            updated_at_ts=200.0,
        ),
    )

    # Stale timestamp must be rejected
    assert hooks.owner_living_cache.patch_mood(
        scope, {"warmth": 0.10, "restraint_mode": "pouting", "last_updated_ts": 150.0}
    ) is False
    snap = hooks.owner_living_cache._states[scope].snapshot
    assert snap.private_mood.warmth == pytest.approx(0.70)
    assert snap.mood_mode == "normal"

    # Newer timestamp updates cleanly and advances updated_at_ts
    assert hooks.owner_living_cache.patch_mood(
        scope, {"warmth": 0.82, "restraint_mode": "playful", "last_updated_ts": 250.0}
    ) is True
    snap2 = hooks.owner_living_cache._states[scope].snapshot
    assert snap2.private_mood.warmth == pytest.approx(0.82)
    assert snap2.mood_mode == "playful"
    assert snap2.updated_at_ts == pytest.approx(250.0)


# ---------------------------------------------------------------------------
# 8. Schema JSON validation & required declarations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "astrbot/core/resources/companion_schema.json",
        "data/plugins/astrbot_plugin_cat_companion/_conf_schema.json",
    ],
)
def test_schema_json_declarations_and_sanitization(rel_path: str):
    root = Path(__file__).resolve().parents[1]
    raw_text = (root / rel_path).read_text(encoding="utf-8")
    data = json.loads(raw_text)

    proactive_items = data["proactive"]["items"]
    assert "owner_share_enabled" in proactive_items
    assert "active_chat_defer_seconds" in proactive_items
    assert "owner_presence_max_hold_seconds" in proactive_items

    ds_base = data["expression"]["items"]["meme"]["items"]["decision_service"]["items"]["base_url"]
    assert ds_base["default"] == ""
    assert "https://system-one.dev/v1" in ds_base["hint"]

    assert "siliconflow_kev4b_decision" not in raw_text
    backfill_hint = data["memory"]["items"]["retrieval_advanced"]["items"]["embedding_backfill_enabled"]["hint"]
    assert "有限重试" in backfill_hint
