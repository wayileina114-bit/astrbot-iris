"""Registered desk ritual and owner share preview contracts."""

import asyncio
import json
import os
import re
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.requests import Request

from astrbot.core.companion.soul.mood_physics import MoodVector
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.dashboard.api.plugins import _call_plugin_extension
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

PREFIX = "/astrbot_plugin_cat_companion/page/"
PERSONA = "ritual-cat"
NOW = datetime(2030, 1, 14, 16, tzinfo=UTC).timestamp()
UNAVAILABLE = "已留下；猫猫未能回复"
NO_STORE = "private, no-store"


@pytest.fixture
def desk(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr(desk_mri_api, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    store = SoulStateStore(tmp_path / "soul.sqlite3")
    hooks = SimpleNamespace(active=True)
    provider = SimpleNamespace(text_chat=AsyncMock(return_value="这杯暖暖的，我想靠近你一点。"))
    resolve_provider = AsyncMock(return_value=provider)
    routes = []
    context = SimpleNamespace(
        companion=SimpleNamespace(persona_id=PERSONA, soul_store=store),
        companion_configuration={"identity": {"owner_ids": ["12345"]}},
        companion_hooks=hooks,
        get_using_provider_async=resolve_provider,
        persona_manager=SimpleNamespace(get_persona=AsyncMock(
            return_value=SimpleNamespace(system_prompt="我是猫猫。"),
        )),
        registered_web_apis=routes,
        register_web_api=lambda *api: routes.append(api),
    )
    plugin = SimpleNamespace(context=context, services=SimpleNamespace(hooks=hooks))
    plugin.page_api = CompanionPageApi(plugin)
    plugin.page_api.register_routes()
    methods = {route[0]: route[2] for route in routes}
    assert methods[PREFIX + "desk/ritual"] == ["POST"]
    assert methods[PREFIX + "vitality/share-preview"] == ["GET"]
    app = SimpleNamespace(state=SimpleNamespace(
        core_lifecycle=SimpleNamespace(star_context=context),
    ))

    async def call(path, *, body=None, username="dashboard-operator"):
        route = PREFIX + path

        async def receive():
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            return {"type": "http.request", "body": raw, "more_body": False}

        req = Request({
            "type": "http", "method": methods[route][0], "path": route,
            "query_string": b"", "headers": [(b"content-type", b"application/json")],
            "app": app,
        }, receive)
        response = await _call_plugin_extension(route.lstrip("/"), req, username)
        assert response.headers["Cache-Control"] == NO_STORE
        return response.status_code, json.loads(response.body)

    async def leave(action_id="one", kind="warm_drink", **kwargs):
        return await call("desk/ritual", body={"kind": kind, "client_action_id": action_id}, **kwargs)

    try:
        yield SimpleNamespace(
            call=call, leave=leave, clock=clock, store=store, hooks=hooks,
            provider=provider, resolve_provider=resolve_provider, api=plugin.page_api,
            hub_file=tmp_path / "desk" / "desk_hub.json",
        )
    finally:
        store.close()


def effects(store):
    with closing(store.readonly_connection()) as conn:
        facts = [tuple(row) for row in conn.execute(
            "SELECT kind, source_ref, safe_label FROM life_facts ORDER BY occurred_at_utc",
        )]
        (history,) = conn.execute("SELECT count(*) FROM mood_history").fetchone()
        (impulses,) = conn.execute("SELECT count(*) FROM vitality_impulses").fetchone()
    return facts, history, impulses


@pytest.mark.asyncio
async def test_share_preview_is_versioned_private_and_read_only(desk, monkeypatch):
    def seed(conn):
        with conn:
            conn.execute(
                """INSERT INTO vitality_impulses
                   (impulse_id, persona_id, kind, safe_label, created_at, state, lease_token)
                   VALUES ('pending', ?, 'desk_note', 'private-label', ?, 'pending', '')""",
                (PERSONA, NOW),
            )

    VitalityEventStore(desk.store.db_path).record_fact(
        LifeFact("seed", PERSONA, NOW, "desk_note", "seed", "便签"),
    )
    await desk.store.run(seed)
    with closing(desk.store.readonly_connection()) as observer:
        baseline = list(observer.iterdump())
        version = tuple(observer.execute("PRAGMA data_version").fetchone())
        connect = Mock(wraps=desk_mri_api.sqlite3.connect)
        monkeypatch.setattr(desk_mri_api.sqlite3, "connect", connect)
        status, payload = await desk.call("vitality/share-preview")
        assert status == 200
        assert payload["v"] == 1 and payload["candidate"]["kind"] == "desk_note"
        assert payload["eligible"] is False
        assert "private-label" not in json.dumps(payload)
        connect.assert_called_once_with(desk.store.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        assert tuple(observer.execute("PRAGMA data_version").fetchone()) == version
        assert list(observer.iterdump()) == baseline
    desk.resolve_provider.assert_not_awaited()
    assert not desk.hub_file.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(("username", "active", "status"), [(None, True, 401), ("operator", False, 409)])
async def test_owner_guard_denies_ritual_and_share_preview(desk, username, active, status):
    desk.hooks.active = active
    assert (await desk.leave(username=username))[0] == status
    assert (await desk.call("vitality/share-preview", username=username))[0] == status
    assert not desk.hub_file.exists()
    assert not desk.store.db_path.exists()
    desk.resolve_provider.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {}, [], {"kind": [], "client_action_id": "one"}, {"kind": "nap", "client_action_id": "one"},
    {"kind": "pat", "client_action_id": " "}, {"kind": "pat", "client_action_id": "x" * 129},
    {"kind": "pat", "client_action_id": 1}, {"kind": "pat", "client_action_id": "one", "persona_id": "other"},
    {"kind": "pat", "client_action_id": "one", "prompt": "custom"},
    b'{"kind":"pat","kind":"snack","client_action_id":"one"}',
])
async def test_ritual_rejects_invalid_payloads(desk, body):
    assert (await desk.call("desk/ritual", body=body))[0] == 400
    assert not desk.hub_file.exists()


@pytest.mark.asyncio
async def test_ritual_replay_is_identical_and_conflict_does_not_apply_effects(desk):
    first, replay = await asyncio.gather(desk.leave(), desk.leave())
    assert replay == first
    status, payload = first
    assert status == 200
    assert payload["item"]["kind"] == "ritual_card"
    assert payload["reaction_status"] == "ready" and payload["reaction_source"] == "llm"
    assert payload["reaction_text"] == desk.provider.text_chat.return_value
    assert "主人留下一杯热饮" in desk.provider.text_chat.call_args.kwargs["prompt"]
    assert (await desk.leave(kind="pat"))[0] == 409
    assert effects(desk.store) == ([("desk_ritual", payload["item"]["id"], "主人留下一杯热饮")], 1, 0)
    mood = await desk.store.get_mood_state(PERSONA)
    assert mood["warmth"] == pytest.approx(MoodVector().warmth + 0.03)
    desk.provider.text_chat.assert_awaited_once()
    with closing(desk.store.readonly_connection()) as conn:
        [(kind, outcome)] = conn.execute(
            "SELECT kind, outcome FROM desk_ritual_actions WHERE persona_id=? AND client_action_id=?",
            (PERSONA, "one"),
        ).fetchall()
    assert kind == "warm_drink"
    assert json.loads(outcome) == payload
    desk.api._desk_hub_state = desk_mri_api._HubState(desk.hub_file.parent)
    assert await desk.leave() == first


@pytest.mark.asyncio
async def test_ritual_action_ids_are_isolated_by_authenticated_owner_scope(desk):
    first = await desk.leave(username="dashboard-operator")
    second = await desk.leave(kind="pat", username="another-operator")
    assert first[0] == second[0] == 200
    assert first[1]["item"]["id"] != second[1]["item"]["id"]
    assert await desk.leave(username="dashboard-operator") == first
    assert await desk.leave(kind="pat", username="another-operator") == second

    with closing(desk.store.readonly_connection()) as conn:
        [(pat_scope, pat_kind, pat_outcome), (drink_scope, drink_kind, drink_outcome)] = conn.execute(
            """SELECT owner_scope, kind, outcome FROM desk_ritual_actions
               WHERE persona_id=? AND client_action_id=? ORDER BY kind""",
            (PERSONA, "one"),
        ).fetchall()
    assert pat_scope != drink_scope
    assert (pat_kind, json.loads(pat_outcome)) == ("pat", second[1])
    assert (drink_kind, json.loads(drink_outcome)) == ("warm_drink", first[1])
    assert effects(desk.store)[1:] == (2, 0)
    assert desk.provider.text_chat.await_count == 2


@pytest.mark.asyncio
async def test_cooldown_and_shanghai_daily_cap(desk):
    assert (await desk.leave("first"))[0] == 200
    conflict = (409, {"error": "client_action_id already used for a different ritual"})
    assert await desk.leave("first", kind="pat") == conflict
    status, payload = await desk.leave("second", kind="pat")
    assert (status, payload["reason"], payload["retry_after_s"]) == (429, "cooldown", 1800)
    desk.clock.now += 1800
    assert (await desk.leave("second"))[0] == 200
    desk.clock.now += 1800
    assert (await desk.leave("third"))[0] == 200
    desk.clock.now += 1800
    assert await desk.leave("first", kind="pat") == conflict
    status, payload = await desk.leave("fourth", kind="pat")
    assert (status, payload["reason"], payload["retry_after_s"]) == (429, "daily_cap", 86400 - 5400)
    assert payload["rituals_today"] == payload["ritual_daily_cap"] == 3
    desk.clock.now = NOW + 86400
    assert (await desk.leave("fourth"))[0] == 200
    assert effects(desk.store)[1:] == (4, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "missing-provider", "exception"])
async def test_ritual_unavailable_preserves_fact_with_no_fake_dialogue_or_impulse(desk, monkeypatch, failure):
    async def never_reply(**kwargs):
        await asyncio.Event().wait()

    if failure == "timeout":
        monkeypatch.setattr(desk_mri_api, "RITUAL_REPLY_TIMEOUT", 0.05)
        desk.provider.text_chat.side_effect = never_reply
    elif failure == "missing-provider":
        desk.resolve_provider.return_value = None
    else:
        desk.provider.text_chat.side_effect = RuntimeError("provider failed")

    status, outcome = await desk.leave(kind="pat")
    assert status == 200
    assert outcome["reaction_status"] == outcome["reaction_source"] == "unavailable"
    assert outcome["reaction_note"] == UNAVAILABLE
    assert outcome["reaction_text"] is None
    assert outcome["item"]["payload"]["text"] == "主人轻轻摸了摸头"
    assert await desk.leave(kind="pat") == (status, outcome)
    assert effects(desk.store) == ([("desk_ritual", outcome["item"]["id"], "主人轻轻摸了摸头")], 1, 0)
    assert desk.provider.text_chat.await_count == (failure != "missing-provider")


@pytest.mark.asyncio
async def test_presence_projects_real_mood_activity_sky_and_limits(desk, monkeypatch):
    status, data = await desk.call("desk/state")
    assert status == 200
    presence = data["presence"]
    assert presence == {
        "revision": presence["revision"], "as_of": NOW, "status": "unavailable",
        "posture_enum": "unavailable", "activity_kind": None, "sky_phase": None,
        "rituals_today": 0, "ritual_daily_cap": 3, "ritual_cooldown_remaining_s": 0,
    }
    assert isinstance(presence["revision"], str)
    assert (await desk.leave())[0] == 200
    monkeypatch.setattr(desk.api, "_life_overview", AsyncMock(return_value={"entries": [
        {"kind": "create_art", "outcome": "running"},
    ]}))
    _, data = await desk.call("desk/state")
    live = data["presence"]
    assert live == {
        "revision": live["revision"], "as_of": NOW, "status": "live",
        "posture_enum": data["cat_posture"]["posture_id"], "activity_kind": "create_art",
        "sky_phase": data["sky_phase"]["phase"], "rituals_today": 1,
        "ritual_daily_cap": 3, "ritual_cooldown_remaining_s": 1800,
    }
    assert live["revision"] != presence["revision"]


def test_shared_desk_passes_node_check_and_uses_no_html_sinks():
    core = Path(__file__).resolve().parents[1]
    stage_env = os.environ.get("COMPANION_UI_STAGE_DIR", "").strip()
    assets = (
        (core / stage_env / "companion/assets").resolve()
        if stage_env
        else core / "data/plugins/astrbot_plugin_cat_companion/views/companion/assets"
    )
    chunks = list(assets.glob("SharedDeskView-*.js"))
    assert chunks
    for script in chunks:
        assert not re.search(
            r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|setHTMLUnsafe|parseHTMLUnsafe",
            script.read_text(encoding="utf-8"),
        )
        result = subprocess.run(
            ["node", "--check", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
