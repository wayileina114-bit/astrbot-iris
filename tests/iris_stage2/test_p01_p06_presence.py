"""Isolated verification for P01 lightweight presence endpoint and P06 trace/frontend contracts."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from starlette.requests import Request

from astrbot.core.companion.life import _PRIVATE_LIFE_DOMAIN, LIFE_DOMAIN
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.db.po import CompanionHead, CompanionRevision
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.dashboard.api.plugins import PluginRequest, bind_request_context
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion import main as companion_main
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

C_CORE_ROOT = Path(__file__).resolve().parents[2]
PERSONA = "iris-p01-cat"
NOW = datetime(2026, 12, 22, 14, 0, 0, tzinfo=timezone.utc).timestamp()

EXPECTED_PRESENCE_HEADERS = {
    "cache-control": "private, no-store",
    "x-content-type-options": "nosniff",
}

FORBIDDEN_LEAK_KEYS = {
    "warmth",
    "valence",
    "arousal",
    "curiosity",
    "pout_level",
    "owner_fatigue_est",
    "restraint",
    "restraint_mode",
    "ears",
    "tail",
    "mood_line",
    "sky_phase",
    "posture_id",
    "draft_scope",
    "owner_scope",
    "persona_id",
    "unread_inbox",
    "inbox_summary",
    "items",
    "dreams",
    "dream_cards",
    "active_obsessions",
    "genes",
    "polaroids",
    "polaroid_cards",
    "telemetry",
    "entries",
    "schedule",
    "source_refs",
}


def _assert_from_c_core() -> None:
    for mod in (desk_mri_api, companion_main):
        resolved = Path(mod.__file__).resolve()
        assert C_CORE_ROOT in resolved.parents, f"{mod.__name__} loaded from {resolved}"


@pytest_asyncio.fixture
async def presence_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _assert_from_c_core()
    db = SQLiteDatabase(str(tmp_path / "p01_life.db"))
    await db.initialize()
    soul = SoulService(store=SoulStateStore(tmp_path / "p01_soul.db"))
    monkeypatch.setattr(
        desk_mri_api,
        "_clock",
        lambda: {
            "tod": "day",
            "local_time": "22:00",
            "timezone": "Asia/Shanghai",
            "timestamp": NOW,
        },
    )
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")

    registered: list[tuple[str, object, list[str], str]] = []

    def register_web_api(route, handler, methods, description):
        registered.append((route, handler, list(methods), description))

    hooks = SimpleNamespace(active=True)
    companion = SimpleNamespace(
        persona_id=PERSONA,
        database=db,
        soul=soul,
        soul_store=soul.store,
        telemetry=None,
    )
    plugin = SimpleNamespace(
        context=SimpleNamespace(
            companion=companion,
            companion_soul=soul,
            companion_soul_store=soul.store,
            companion_hooks=hooks,
            companion_configuration={"identity": {"owner_ids": ["owner-1"]}},
            register_web_api=register_web_api,
            registered_web_apis={},
        ),
        services=SimpleNamespace(hooks=hooks),
    )
    api = plugin.page_api = CompanionPageApi(plugin)
    api.register_routes()
    try:
        yield api, db, soul, registered, tmp_path
    finally:
        await soul.close()
        await db.engine.dispose()


async def _call_presence(
    handler,
    *,
    query: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    username: str | None = "owner",
):
    qs = urlencode(query or {}).encode("utf-8")
    raw_headers = [(b"host", b"localhost")]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/astrbot_plugin_cat_companion/page/presence",
        "query_string": qs,
        "headers": raw_headers,
    }
    receive = AsyncMock(
        return_value={"type": "http.request", "body": b"", "more_body": False}
    )
    req = PluginRequest(
        Request(scope, receive), username=username, plugin_name="cat_companion"
    )
    with bind_request_context(req):
        response = await handler()
    hdrs = {k.lower(): v.lower() for k, v in response.headers.items()}
    return response.status_code, json.loads(response.body), hdrs


def _assert_presence_headers(headers: dict[str, str]) -> None:
    for key, expected in EXPECTED_PRESENCE_HEADERS.items():
        assert headers.get(key) == expected, (
            f"Expected {key}={expected}, got {headers.get(key)!r}"
        )


async def _seed_life_entry(
    db: SQLiteDatabase,
    entry_id: str,
    *,
    created_at: float,
    kind: str = "explore_web",
    outcome: str = "completed",
    domain: str = LIFE_DOMAIN,
    allowed: bool = True,
    desk_by_choice: bool = False,
) -> None:
    payload: dict[str, object] = {
        "entry_id": entry_id,
        "kind": kind,
        "outcome": outcome,
        "day": "2026-12-22",
        "occurred_at": "2026-12-22T22:00:00+08:00",
        "summary": "SECRET_TIMELINE_SUMMARY",
    }
    if desk_by_choice:
        payload["desk_by_choice"] = True
    async with db.get_db() as session:
        session.add(
            CompanionHead(
                domain=domain,
                kind="life_entry",
                entry_id=entry_id,
                revision=1,
                allowed=allowed,
            )
        )
        session.add(
            CompanionRevision(
                domain=domain,
                kind="life_entry",
                entry_id=entry_id,
                revision=1,
                payload=json.dumps(payload, ensure_ascii=False),
                created_at=created_at,
                source_refs="[]",
            )
        )
        await session.commit()


def _find_registered(registered, route: str):
    for r, handler, methods, _ in registered:
        if r == route and "GET" in methods:
            return handler
    raise AssertionError(f"Route {route} not registered")


@pytest.mark.asyncio
async def test_route_registered_and_auth_and_stale_guards(presence_env):
    api, _, _, registered, _ = presence_env
    handler = _find_registered(
        registered, "/astrbot_plugin_cat_companion/page/presence"
    )

    # 401 unauthenticated
    status, body, hdrs = await _call_presence(handler, username=None)
    assert status == 401
    assert body["state"] == "unauthenticated"
    _assert_presence_headers(hdrs)

    # 409 disabled
    api.plugin.context.companion_hooks.active = False
    status, body, hdrs = await _call_presence(handler, username="owner")
    assert status == 409
    assert body["state"] == "unavailable"
    _assert_presence_headers(hdrs)
    api.plugin.context.companion_hooks.active = True

    # 409 stale instance
    other_api = object()
    api.plugin.page_api = other_api
    status, body, hdrs = await _call_presence(handler, username="owner")
    assert status == 409
    assert body["state"] == "unavailable"
    _assert_presence_headers(hdrs)
    api.plugin.page_api = api

    # 400 forbidden selector params
    for param in (
        "persona",
        "persona_id",
        "qq",
        "user_id",
        "group_id",
        "session_id",
        "window",
        "domain",
    ):
        status, body, hdrs = await _call_presence(
            handler, query={param: "attacker-target"}
        )
        assert status == 400, f"{param} was not rejected"
        assert body == {"error": "invalid_request"}
        _assert_presence_headers(hdrs)


@pytest.mark.asyncio
async def test_cross_await_principal_change_returns_409(presence_env, monkeypatch):
    api, _, _, registered, _ = presence_env
    handler = _find_registered(
        registered, "/astrbot_plugin_cat_companion/page/presence"
    )

    async def mutating_activity_card(database, *, now, timestamps=False, context=None):
        # Swap persona mid-await to verify post-await subject check.
        api.plugin.context.companion.persona_id = "other-persona"
        return {}

    monkeypatch.setattr(
        desk_mri_api, "read_owner_activity_card", mutating_activity_card
    )
    status, body, hdrs = await _call_presence(handler, username="owner")
    assert status == 409
    assert body == {"state": "unavailable"}
    _assert_presence_headers(hdrs)


@pytest.mark.asyncio
async def test_zero_heavy_reads_zero_writes_and_minimal_schema(
    presence_env, monkeypatch
):
    api, _, soul, registered, tmp_path = presence_env
    handler = _find_registered(
        registered, "/astrbot_plugin_cat_companion/page/presence"
    )

    def boom(name: str):
        async def _async_boom(*args, **kwargs):
            raise AssertionError(f"Forbidden heavy call: {name}")

        def _sync_boom(*args, **kwargs):
            raise AssertionError(f"Forbidden heavy call: {name}")

        return _async_boom, _sync_boom

    for attr in (
        "_desk_state_data",
        "_desk_state_data_impl",
        "_life_overview",
        "_owner_presence",
        "_hub_paths",
        "page_mri_snapshot",
    ):
        if hasattr(api, attr):
            ab, _ = boom(f"api.{attr}")
            monkeypatch.setattr(api, attr, ab)

    for attr in (
        "read_owner_desk_snapshot",
        "list_dream_cards",
        "list_active_obsessions",
        "list_aesthetic_genes",
        "list_desk_objects",
        "list_desk_inbox",
    ):
        if hasattr(soul.store, attr):
            _, sb = boom(f"store.{attr}")
            monkeypatch.setattr(soul.store, attr, sb)

    ab_overview, _ = boom("life.read_life_overview")
    monkeypatch.setattr("astrbot.core.companion.life.read_life_overview", ab_overview)
    monkeypatch.setattr(
        soul.store,
        "get_mood_state",
        lambda pid: {
            "warmth": 0.88,
            "energy": 0.72,
            "pout_level": 0.05,
            "owner_fatigue_est": 0.1,
        },
    )
    monkeypatch.setattr(
        desk_mri_api,
        "read_owner_activity_card",
        AsyncMock(return_value={"current_activity": "在窗边看云"}),
    )

    status, body, hdrs = await _call_presence(handler)
    assert status == 200
    _assert_presence_headers(hdrs)
    assert set(body.keys()) == {"ok", "as_of", "presence", "cat_posture", "state"}
    assert body["ok"] is True
    assert isinstance(body["as_of"], int) and body["as_of"] == int(NOW)
    assert body["presence"] == {"status": "live"}
    assert set(body["cat_posture"].keys()) == {"label", "mood_tag"}
    assert body["cat_posture"]["label"]
    assert body["cat_posture"]["mood_tag"] == body["cat_posture"]["label"]
    assert body["state"] == {"current_activity": "在窗边看云"}

    # Ensure no sensitive/extra fields leaked anywhere in payload.
    def collect_keys(obj):
        found = set()
        if isinstance(obj, dict):
            for k, v in obj.items():
                found.add(k)
                found |= collect_keys(v)
        elif isinstance(obj, list):
            for item in obj:
                found |= collect_keys(item)
        return found

    assert not (collect_keys(body) & FORBIDDEN_LEAK_KEYS)
    assert PERSONA not in json.dumps(body, ensure_ascii=False)
    assert not (tmp_path / "desk").exists()


@pytest.mark.asyncio
async def test_top20_vs_21_running_entry_boundary_and_visibility(
    presence_env, monkeypatch
):
    api, db, soul, _, _ = presence_env
    # Empty mood and empty current_activity so running fallback determines presence.status.
    monkeypatch.setattr(soul.store, "get_mood_state", lambda pid: {})
    monkeypatch.setattr(
        desk_mri_api, "read_owner_activity_card", AsyncMock(return_value={})
    )

    # Seed 20 completed entries (timestamps 100..119) and 1 running entry at #21 (timestamp 99).
    for i in range(20):
        await _seed_life_entry(
            db, f"e-{i:02d}", created_at=100.0 + i, outcome="completed"
        )
    await _seed_life_entry(
        db, "e-21-running", created_at=99.0, kind="explore_web", outcome="running"
    )

    status, body, hdrs = await _call_presence(api.page_presence)
    assert status == 200
    _assert_presence_headers(hdrs)
    # Row #21 MUST NOT be pulled in by pushing outcome='running' into SQL WHERE!
    assert body["presence"] == {"status": "unavailable"}
    assert body["cat_posture"] is None
    assert body["state"] == {"current_activity": None}

    # Add a running entry that is desk_by_choice create_art (excluded by entries_only semantics).
    await _seed_life_entry(
        db,
        "e-desk-choice",
        created_at=200.0,
        kind="create_art",
        outcome="running",
        desk_by_choice=True,
    )
    status, body, _ = await _call_presence(api.page_presence)
    assert status == 200
    assert body["presence"] == {"status": "unavailable"}
    assert body["state"] == {"current_activity": None}

    # Add a disallowed or wrong-domain running entry (must be excluded).
    await _seed_life_entry(
        db,
        "e-disallowed",
        created_at=210.0,
        kind="live_activity",
        outcome="running",
        allowed=False,
    )
    await _seed_life_entry(
        db,
        "e-other-domain",
        created_at=220.0,
        kind="live_activity",
        outcome="running",
        domain="__other_domain__",
    )
    status, body, _ = await _call_presence(api.page_presence)
    assert status == 200
    assert body["presence"] == {"status": "unavailable"}
    assert body["state"] == {"current_activity": None}

    # Add a visible private-domain running entry inside top 20 -> live, but current_activity MUST remain None!
    await _seed_life_entry(
        db,
        "e-private-running",
        created_at=230.0,
        kind="explore_pixiv",
        outcome="running",
        domain=_PRIVATE_LIFE_DOMAIN,
    )
    status, body, _ = await _call_presence(api.page_presence)
    assert status == 200
    assert body["presence"] == {"status": "live"}
    assert body["cat_posture"] is None
    assert body["state"] == {"current_activity": None}


@pytest.mark.asyncio
async def test_mood_only_activity_only_and_life_energy_projection(
    presence_env, monkeypatch
):
    api, _, soul, _, _ = presence_env

    # Mood only -> live, posture present, activity None, running check skipped.
    monkeypatch.setattr(soul.store, "get_mood_state", lambda pid: {"energy": 0.2})
    monkeypatch.setattr(
        desk_mri_api, "read_owner_activity_card", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        api,
        "_has_running_life_entry",
        AsyncMock(
            side_effect=AssertionError(
                "Should skip top-20 check when mood is already live"
            )
        ),
    )
    status, body, _ = await _call_presence(api.page_presence)
    assert status == 200
    assert body["presence"] == {"status": "live"}
    assert body["cat_posture"] is not None
    assert body["state"] == {"current_activity": None}

    # Activity only (no mood, no life_energy) -> live, posture None, activity set.
    monkeypatch.setattr(soul.store, "get_mood_state", lambda pid: {})
    monkeypatch.setattr(
        desk_mri_api,
        "read_owner_activity_card",
        AsyncMock(return_value={"current_activity": "整理书签"}),
    )
    status, body, _ = await _call_presence(api.page_presence)
    assert status == 200
    assert body["presence"] == {"status": "live"}
    assert body["cat_posture"] is None
    assert body["state"] == {"current_activity": "整理书签"}

    # Empty mood + life_energy -> project_owner_mood yields live posture.
    monkeypatch.setattr(
        desk_mri_api,
        "read_owner_activity_card",
        AsyncMock(return_value={"life_energy": "40"}),
    )
    status, body, _ = await _call_presence(api.page_presence)
    assert status == 200
    assert body["presence"] == {"status": "live"}
    assert body["cat_posture"] is not None
    assert body["state"] == {"current_activity": None}


@pytest.mark.asyncio
async def test_trace_slow_projection_cancel_error_origin_and_compat(
    caplog, monkeypatch
):
    caplog.set_level(logging.INFO, logger=desk_mri_api.logger.name)

    # 1. Cancellation inside span emits outcome=cancelled even when < 1s and sanitizes origin.
    caplog.clear()
    with pytest.raises(asyncio.CancelledError):
        with desk_mri_api._trace_projection_span(
            "presence", origin="PRIVATE_USER_QQ_12345"
        ):
            raise asyncio.CancelledError()
    records = [
        r.getMessage()
        for r in caplog.records
        if "Slow presence snapshot" in r.getMessage()
    ]
    assert len(records) == 1
    msg = records[0]
    assert "outcome=cancelled" in msg
    assert "origin=unknown" in msg
    assert "PRIVATE_USER_QQ_12345" not in msg
    assert re.search(r"req_id=[0-9a-f]{8}", msg)

    # 2. Error inside span emits outcome=error + exc type only (no exception message body).
    caplog.clear()
    with pytest.raises(RuntimeError):
        with desk_mri_api._trace_projection_span("desk", origin="pulse_bar"):
            raise RuntimeError("SUPER_SECRET_CHAT_CONTENT")
    records = [
        r.getMessage() for r in caplog.records if "Slow desk snapshot" in r.getMessage()
    ]
    assert len(records) == 1
    msg = records[0]
    assert "outcome=error" in msg
    assert "exc=RuntimeError" in msg
    assert "origin=pulse_bar" in msg
    assert "SUPER_SECRET_CHAT_CONTENT" not in msg

    # 3. Fast ok span stays quiet.
    caplog.clear()
    with desk_mri_api._trace_projection_span("presence", origin="pulse_bar") as span:
        span.mark_loaded()
        span.mark_verified()
    assert not [r for r in caplog.records if "Slow presence snapshot" in r.getMessage()]

    # 4. Backwards-compatible 4-arg call logs slow ok span.
    caplog.clear()
    now_loop = asyncio.get_running_loop().time()
    desk_mri_api._trace_slow_projection(
        "desk", now_loop - 1.5, now_loop - 0.4, now_loop - 0.1
    )
    records = [
        r.getMessage() for r in caplog.records if "Slow desk snapshot" in r.getMessage()
    ]
    assert len(records) == 1
    assert "outcome=ok" in records[0]


@pytest.mark.asyncio
async def test_desk_state_data_cancellation_triggers_trace(
    presence_env, caplog, monkeypatch
):
    api, _, _, _, _ = presence_env
    caplog.set_level(logging.INFO, logger=desk_mri_api.logger.name)

    async def cancel_mid_read(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(api, "_desk_state_data_impl", cancel_mid_read)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/astrbot_plugin_cat_companion/page/desk/state",
        "query_string": b"",
        "headers": [(b"host", b"localhost"), (b"x-iris-origin", b"chat_drawer")],
    }
    receive = AsyncMock(
        return_value={"type": "http.request", "body": b"", "more_body": False}
    )
    req = PluginRequest(
        Request(scope, receive), username="owner", plugin_name="cat_companion"
    )
    with bind_request_context(req):
        with pytest.raises(asyncio.CancelledError):
            await api._desk_state_data()
    records = [
        r.getMessage() for r in caplog.records if "Slow desk snapshot" in r.getMessage()
    ]
    assert len(records) == 1
    assert "outcome=cancelled" in records[0]
    assert "origin=chat_drawer" in records[0]


def test_pulse_bar_drawer_source_contracts():
    vue_path = (
        C_CORE_ROOT
        / "dashboard"
        / "src"
        / "components"
        / "shared"
        / "PulseBarDrawer.vue"
    )
    text = vue_path.read_text(encoding="utf-8")
    assert (
        '"/api/v1/plugins/extensions/astrbot_plugin_cat_companion/page/presence"'
        in text
    )
    assert "const PRESENCE_TIMEOUT_MS = 5000;" in text
    assert "const PRESENCE_POLL_MS = 60_000;" in text
    assert "new AbortController()" in text
    assert "controller.abort()" in text
    assert "status === 401 || status === 403" in text
    assert "status === 409" in text
    assert "isMissingRouteEnvelope(reason.response?.data)" in text
    assert "status === 404" in text
    assert 'obj.message === "未找到该路由"' in text
    assert "() => route.path" in text
    assert "shellBus.clearPresence()" in text
    # Transition durations and easing must stay intact.
    assert "220ms cubic-bezier(0.2, 0, 0, 1)" in text
    assert "140ms cubic-bezier(0.2, 0, 0, 1)" in text


@pytest.mark.asyncio
async def test_full_desk_uses_one_activity_read_transaction(tmp_path, monkeypatch):
    """A cold empty desk still returns current activity without redundant checkouts."""
    from sqlalchemy import event as sql_event

    from tests.iris_stage2.test_autonomy_pipeline import dialogue_transport
    from tests.iris_stage2.test_detail_contract import call_real_page

    async with dialogue_transport(tmp_path, monkeypatch) as host:
        await _seed_life_entry(
            host.db, "running", created_at=200.0, kind="explore_web", outcome="running"
        )
        opens = []
        statements = []
        engine = host.db.engine.sync_engine

        def observe(*args):
            opens.append(1)

        def sql(conn, cursor, statement, *args):
            statements.append(statement.split()[0])

        sql_event.listen(engine, "checkout", observe)
        sql_event.listen(engine, "before_cursor_execute", sql)
        try:
            status, body = await call_real_page(host.page.page_desk_state)
        finally:
            sql_event.remove(engine, "checkout", observe)
            sql_event.remove(engine, "before_cursor_execute", sql)
        assert status == 200 and body["presence"]["activity_kind"] == "explore_web"
        print("ACTIVITY_SQL", len(opens), statements)
        assert len(opens) == 1
