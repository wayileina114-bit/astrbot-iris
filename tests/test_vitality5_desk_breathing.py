"""HTTP contracts for Desk polaroids, atmosphere, and private envelopes."""

import os
import re
import socket
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from astrbot.core.companion import life
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.dashboard.api.plugins import _call_plugin_extension
from data.plugins.astrbot_plugin_cat_companion import desk_capsules, desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

PLUGIN = "/astrbot_plugin_cat_companion"
DESK = f"{PLUGIN}/page/desk"
PERSONA = "breathing-cat"
NOW = datetime(2030, 1, 15, 4, tzinfo=UTC).timestamp()
REFLECTION = "窗边的这幅画，让今天慢了下来。"


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(desk_mri_api, "time", SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    monkeypatch.setattr(desk_capsules, "get_astrbot_data_path", lambda: str(tmp_path))
    store = SoulStateStore(tmp_path / "soul.sqlite3")
    hooks = SimpleNamespace(active=True)
    provider = SimpleNamespace(text_chat=AsyncMock(return_value=REFLECTION))
    companion = SimpleNamespace(persona_id=PERSONA, soul_store=store)
    routes = []
    context = SimpleNamespace(
        companion=companion,
        companion_hooks=hooks,
        get_using_provider_async=AsyncMock(return_value=provider),
        registered_web_apis=routes,
        register_web_api=lambda *api: routes.append(api),
    )
    plugin = SimpleNamespace(context=context, services=SimpleNamespace(hooks=hooks))
    api = plugin.page_api = CompanionPageApi(plugin)
    api.register_routes()
    api._life_overview = AsyncMock(return_value={"entries": []})

    async def dispatch(request):
        return await _call_plugin_extension(
            request.path_params["plugin_path"], request, request.headers.get("x-test-user")
        )

    app = Starlette(routes=[Route("/{plugin_path:path}", dispatch, methods=["GET", "POST"])])
    app.state.core_lifecycle = SimpleNamespace(star_context=context)
    try:
        yield SimpleNamespace(
            app=app, api=api, companion=companion, hooks=hooks, store=store, provider=provider,
        )
    finally:
        store.close()


def desk_client(desk):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=desk.app),
        base_url="http://desk.test",
        headers={"x-test-user": "dashboard-owner"},
    )


@pytest.mark.asyncio
async def test_polaroid_cards_normalize_relative_artifacts_and_omit_offsite_urls(desk):
    relative = "page/life/artifact?sha256=abc&entry_id=art-1&index=0"
    desk.api._life_overview.return_value = {"entries": [{
        "entry_id": "art-1", "kind": "create_art", "outcome": "completed",
        "occurred_at": "invalid", "summary": "窗边的速写",
        "artifacts": [{"preview_url": url} for url in (
            relative, f"https://outside.example{PLUGIN}/{relative}",
            f"//outside.example{PLUGIN}/{relative}",
        )],
    }]}
    async with desk_client(desk) as client:
        response = await client.get(f"{DESK}/state")
    assert response.status_code == 200
    state = response.json()
    expected = f"{PLUGIN}/{relative}"
    assert [row["image"] for row in state["polaroids"]] == [expected]
    (card,) = state["polaroid_cards_v1"]
    assert card["image_ref"] == expected
    assert card["date_bucket"] == "日期未记录"
    assert card["back"] == {
        "activity_kind": "create_art", "scene_note": "窗边的速写", "caption": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("summary", "phase", "sky", "weather"), [
    ("晴", "morning", "day", "clear"),
    ("阴", "afternoon", "day", "cloudy"),
    ("雷阵雨", "dusk", "dusk", "rain"),
    ("小雪", "midnight", "night", "snow"),
    ("仅缓存中的自定义描述", "unexpected", "unknown", "unknown"),
])
async def test_atmosphere_uses_only_coarse_enums_and_local_weather(
    desk, monkeypatch, summary, phase, sky, weather,
):
    city, latitude, longitude = "测试市", 12.345678, 98.765432
    snapshot = {
        "summary": f"{summary}，{city} {latitude}, {longitude}",
        "observed_at": datetime.fromtimestamp(NOW, UTC).isoformat(),
        "city": city, "latitude": latitude, "longitude": longitude,
    }
    monkeypatch.setattr(life, "read_life_state", AsyncMock(return_value={}))
    desk.companion.database = SimpleNamespace(
        get_preference=AsyncMock(return_value=SimpleNamespace(value=snapshot)),
    )
    presence = desk_mri_api._desk_presence

    def fixed_sky(*args):
        sky_state, posture = presence(*args)
        return {**sky_state, "phase": phase}, posture

    monkeypatch.setattr(desk_mri_api, "_desk_presence", fixed_sky)
    network = Mock(side_effect=AssertionError("unexpected network access"))
    monkeypatch.setattr(socket.socket, "connect", network)
    monkeypatch.setattr(socket.socket, "connect_ex", network)
    monkeypatch.setattr(socket, "getaddrinfo", network)
    async with desk_client(desk) as client:
        response = await client.get(f"{DESK}/state")
    network.assert_not_called()
    desk.companion.database.get_preference.assert_awaited_once_with(
        "global", "global", "companion_life_weather"
    )
    assert response.status_code == 200
    assert response.json()["atmosphere_v1"] == {"sky_phase": sky, "weather": weather}
    for private_value in (city, str(latitude), str(longitude), "latitude", "longitude"):
        assert private_value not in response.text


@pytest.mark.asyncio
async def test_capsule_routes_guard_and_expose_reflection_only_on_explicit_open(desk):
    event = LifeFact("drawing-1", PERSONA, NOW - 60, "drawing_done", "art-1", "画了窗边的速写")
    assert VitalityEventStore(desk.store.db_path).record_fact(event)
    seal_body = {"client_request_id": "seal-one"}
    async with desk_client(desk) as client:
        async def call(method, path, *, expected=200, **kwargs):
            response = await client.request(method, f"{DESK}/{path}", **kwargs)
            assert response.status_code == expected, response.text
            assert response.headers["Cache-Control"] == "private, no-store"
            return response.json()

        for method, path, kwargs in (
            ("GET", "capsules", {}),
            ("POST", "capsule/seal", {"json": seal_body}),
            ("POST", "capsule/open", {"json": {"capsule_id": "unknown"}}),
        ):
            await call(method, path, expected=401, headers={"x-test-user": ""}, **kwargs)
        desk.provider.text_chat.assert_not_awaited()
        desk.hooks.active = False
        await call("GET", "capsules", expected=409)
        await call("POST", "capsule/seal", expected=409, json=seal_body)
        desk.hooks.active = True

        assert await call("GET", "capsules") == {"capsules": []}
        sealed = await call("POST", "capsule/seal", json=seal_body)
        capsule_id = sealed["capsule_id"]
        date_bucket = "2030-01-15"
        assert sealed == {
            "ok": True, "state": "sealed", "capsule_id": capsule_id,
            "date_bucket": date_bucket,
        }
        assert await call("POST", "capsule/seal", json=seal_body) == sealed
        desk.provider.text_chat.assert_awaited_once()
        metadata = {"capsule_id": capsule_id, "state": "sealed", "date_bucket": date_bucket}
        assert await call("GET", "capsules") == {"capsules": [metadata]}

        open_body = {"capsule_id": capsule_id}
        desk.hooks.active = False
        await call("POST", "capsule/open", expected=409, json=open_body)
        desk.hooks.active = True
        assert await call("GET", "capsules") == {"capsules": [metadata]}
        assert await call("POST", "capsule/open", expected=404, json={"capsule_id": "unknown"}) == {
            "ok": False, "error": "not_found",
        }
        opened = {
            **metadata, "state": "opened", "reflection": REFLECTION,
            "provenance": [{
                "date_bucket": date_bucket, "fact_kind": event.kind, "label": event.safe_label,
            }],
        }
        assert await call("POST", "capsule/open", json=open_body) == opened
        assert await call("POST", "capsule/open", json=open_body) == opened
        assert await call("GET", "capsules") == {"capsules": [{**metadata, "state": "opened"}]}


def test_shared_desk_has_valid_javascript_and_zero_html_sinks():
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
