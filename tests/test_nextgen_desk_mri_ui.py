"""Security and integration contracts for the additive companion desk/MRI hub."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import io
import inspect
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from PIL import Image
from starlette.requests import Request

from astrbot.api.web import PluginRequest, bind_request_context
from astrbot.dashboard.asgi_runtime import _call_view

from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import (
    DeskMriApiMixin,
    MAX_MEDIA_BYTES,
    _resolve_soul_persona_id,
    _safe_link,
)

BRIDGE_PATH = Path(r"C:\Users\demo\AppData\Local\AstrBot-maintenance\ambient-bridge\ambient_bridge.py")
_CORE_ROOT = Path(__file__).resolve().parents[1]
_STAGE_ENV = os.environ.get("COMPANION_UI_STAGE_DIR", "").strip()
VIEWS = (
    (_CORE_ROOT / _STAGE_ENV / "companion").resolve()
    if _STAGE_ENV
    else _CORE_ROOT / "data/plugins/astrbot_plugin_cat_companion/views/companion"
)
UI = Path(__file__).resolve().parents[1] / "companion-ui/src"
CONSOLE = UI / "console"
BASE = "/astrbot_plugin_cat_companion/page"


def photo(fmt="PNG"):
    output = io.BytesIO()
    Image.new("RGB", (32, 24), (20, 80, 160)).save(output, format=fmt)
    return output.getvalue()


def request(method="GET", body=None, *, token="", client="127.0.0.1", host="127.0.0.1:6185", query="", authorization="", forwarded_for="", forwarded=""):
    raw = json.dumps(body).encode() if body is not None else b""
    headers = [(b"host", host.encode())]
    if forwarded_for:
        headers.append((b"x-forwarded-for", forwarded_for.encode()))
    if forwarded:
        headers.append((b"forwarded", forwarded.encode()))
    if token:
        headers.append((b"x-ambient-token", token.encode()))
    if authorization:
        headers.append((b"authorization", authorization.encode()))
    if body is not None:
        headers.append((b"content-type", b"application/json"))
    raw_request = Request({
        "type": "http", "method": method, "path": BASE,
        "query_string": query.encode(), "headers": headers,
        "scheme": "http", "server": (host.split(":")[0], 6185),
        "client": (client, 50000), "root_path": "",
    }, receive=AsyncMock(return_value={"type": "http.request", "body": raw, "more_body": False}))
    return PluginRequest(raw_request, username="owner", plugin_name="cat_companion")


async def call_view(page, handler, req=None, **path_params):
    """Exercise the real dashboard dispatcher: no positional request argument."""
    target = getattr(page, handler)
    params = {**(req.path_params if req else {}), **path_params}
    if req is None:
        return await _call_view(target, params)
    with bind_request_context(req):
        return await _call_view(target, params)


async def data(response):
    return json.loads(response.body)


@pytest_asyncio.fixture
async def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

    companion = SimpleNamespace(
        telemetry=SimpleNamespace(snapshot=lambda: {
            "prefix_cache_hit": 87.5,
            "avg_assembly_ms": 42,
            "burst_turns_saved": 19,
            "latency_history": [10, 20, 30],
            "cache_history": [70, 80, 90],
            "mood_history": [0.3, 0.5, 0.7],
            "mood_vector": {"valence": 0.6, "arousal": 0.4, "attachment": 0.8},
            "private_secret": "must-not-cross-the-api",
        }),
        companion_configuration={"life": {"life_enabled": True}},
    )
    companion.persona_id = "companion-luna"
    # Real runtime shape: only context owns the companion; plugin has no .companion.
    plugin = SimpleNamespace(
        context=SimpleNamespace(companion=companion),
        services=SimpleNamespace(),
    )
    page = CompanionPageApi(plugin)
    hooks = SimpleNamespace(active=True)
    plugin.services.hooks = hooks
    plugin.context.companion_hooks = hooks
    plugin.page_api = page
    # Desk projection must never depend on the optional life overview succeeding.
    monkeypatch.setattr(page, "_life_overview", AsyncMock(side_effect=RuntimeError("life offline")))
    # Every endpoint invocation binds a real PluginRequest through call_view().
    assert not hasattr(plugin, "companion")
    yield SimpleNamespace(page=page, plugin=plugin, companion=companion, root=tmp_path)
    store = getattr(companion, "soul_store", None)
    connection = getattr(store, "_conn", None)
    if connection is not None:
        connection.close()


async def drop(hub, body):
    return await call_view(hub.page, "page_desk_drop", request("POST", body))


def registered_routes(hub, monkeypatch):
    routes = []
    context = hub.plugin.context
    monkeypatch.setattr(context, "registered_web_apis", routes, raising=False)
    monkeypatch.setattr(context, "register_web_api", lambda *api: routes.append(api), raising=False)
    hub.page.register_routes()
    return routes


@pytest.mark.asyncio
async def test_registered_handler_stops_reading_at_body_limit(hub, monkeypatch):
    from astrbot.dashboard.api.plugins import _call_plugin_extension

    routes = registered_routes(hub, monkeypatch)
    receive = AsyncMock(side_effect=[
        {"type": "http.request", "body": b" " * 4096, "more_body": True},
        {"type": "http.request", "body": b" ", "more_body": True},
        AssertionError("handler read past the size limit"),
    ])
    scope = request("POST", {"enabled": True})._request.scope
    scope["app"] = SimpleNamespace(state=SimpleNamespace(
        core_lifecycle=SimpleNamespace(star_context=hub.plugin.context),
        dashboard_app_adapter=object(),
    ))
    assert routes
    response = await _call_plugin_extension(
        f"{BASE}/ambient/toggle", Request(scope, receive=receive), "owner"
    )
    assert response.status_code == 413
    assert receive.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_read_json_supports_direct_request_mocks(hub, streamed):
    async def stream():
        yield b'{"enabled":'
        yield b'true}'

    raw = b'{"enabled":true}'
    req = SimpleNamespace(stream=stream) if streamed else SimpleNamespace(body=AsyncMock(return_value=raw))
    body, error = await hub.page._read_json(req, limit=len(raw))
    assert error is None and body == {"enabled": True}
    _, error = await hub.page._read_json(req, limit=len(raw) - 1)
    assert error.status_code == 413


@pytest.mark.asyncio
async def test_desk_move_and_drop_share_state_lock(hub, monkeypatch):
    original = (await data(await drop(hub, {"kind": "note", "text": "original"})))["item"]
    cache = hub.page._hub_paths()[2]
    started = asyncio.Event()
    release = asyncio.Event()
    project = hub.page._maybe_store

    async def pause_move(method, *args, **kwargs):
        if method == "update_desk_object":
            started.set()
            await release.wait()
        return await project(method, *args, **kwargs)

    monkeypatch.setattr(hub.page, "_maybe_store", pause_move)
    move = asyncio.create_task(call_view(hub.page, "page_desk_item_action", request("POST", {
        "id": original["id"], "action": "move", "x": 0.25, "y": 0.75,
    })))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert cache.write_lock.locked()
        results = [asyncio.create_task(drop(hub, {"kind": "note", "text": str(i)})) for i in range(8)]
    finally:
        release.set()
        assert (await move).status_code == 200
    assert [response.status_code for response in await asyncio.gather(*results)] == [201] * 8
    cards = cache.load()["items"]
    assert len(cards) == 9
    assert (cards[0]["x"], cards[0]["y"]) == (0.25, 0.75)


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation,status", [("switch", 409), ("token", 401)])
async def test_ambient_signal_rechecks_credentials_after_body_read(hub, monkeypatch, revocation, status):
    toggle = lambda enabled: call_view(hub.page, "page_ambient_toggle", request("POST", {"enabled": enabled}))
    token = (await data(await toggle(True)))["token"]
    req = request("POST", {"type": "idle", "value": {"seconds": 2}}, token=token)
    receive = req._request.receive
    reading = asyncio.Event()
    resume = asyncio.Event()

    async def pause_body():
        reading.set()
        await resume.wait()
        return await receive()

    monkeypatch.setattr(req._request, "_receive", pause_body)
    signal = asyncio.create_task(call_view(hub.page, "page_ambient_signal", req))
    cache = hub.page._hub_paths()[2]
    try:
        await asyncio.wait_for(reading.wait(), timeout=2)
        if revocation == "switch":
            assert (await toggle(False)).status_code == 200
        else:
            async with cache.write_lock:
                state = cache.load()
                state["ambient"]["token"] = "rotated"
                cache.save(state)
    finally:
        resume.set()
    assert (await signal).status_code == status
    assert cache.load()["ambient"]["signals"] == {}


@pytest.mark.asyncio
async def test_photo_receipts_and_shared_media_cleanup(hub, monkeypatch):
    from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

    monkeypatch.setattr(desk_mri_api, "MAX_ITEMS", 2)
    monkeypatch.setattr(desk_mri_api, "MAX_RECEIPTS", 2)
    write_media = hub.page._write_media
    writes = []

    def track_write(target, raw):
        writes.append(target)
        write_media(target, raw)

    monkeypatch.setattr(hub.page, "_write_media", track_write)
    raw = photo()
    body = {"kind": "photo", "data_base64": base64.b64encode(raw).decode(), "client_receipt_id": "first"}
    repeated = await asyncio.gather(drop(hub, body), drop(hub, body))
    assert sorted(response.status_code for response in repeated) == [200, 201]
    assert len(writes) == 1
    media_file = writes[0]

    second = await data(await drop(hub, {**body, "client_receipt_id": "second"}))
    cache = hub.page._hub_paths()[2]
    state = cache.load()
    state["receipts"]["first"]["created_at"] -= desk_mri_api.RECEIPT_TTL + 1
    cache.save(state)
    await drop(hub, {"kind": "note", "text": "evict first", "client_receipt_id": "third"})
    assert media_file.is_file()
    assert list(cache.load()["receipts"]) == ["second", "third"]
    assert len(await hub.companion.soul_store.list_desk_objects("companion-luna")) == 2

    response = await call_view(hub.page, "page_desk_item_action", request("POST", {
        "id": second["item"]["id"], "action": "dismiss",
    }))
    assert response.status_code == 200
    assert not media_file.exists()
    assert (await drop(hub, body)).status_code == 201
    assert list(cache.load()["receipts"]) == ["third", "first"]
    await drop(hub, {"kind": "note", "text": "new note"})
    await drop(hub, {"kind": "note", "text": "evict last photo"})
    assert not media_file.exists()


@pytest.mark.asyncio
async def test_same_digest_writes_use_unique_temps_and_clean_up(tmp_path, monkeypatch):
    from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

    target = tmp_path / "digest.png"
    replace = desk_mri_api.os.replace
    barrier = threading.Barrier(2, timeout=2)

    def synchronized_replace(source, destination):
        barrier.wait()
        replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(desk_mri_api.os, "replace", synchronized_replace)
        await asyncio.gather(*(asyncio.to_thread(DeskMriApiMixin._write_media, target, b"image") for _ in range(2)))
    assert target.read_bytes() == b"image"
    assert list(tmp_path.iterdir()) == [target]

    def failed_replace(*args):
        raise OSError("replace failed")

    with monkeypatch.context() as patch:
        patch.setattr(desk_mri_api.os, "replace", failed_replace)
        with pytest.raises(OSError, match="replace failed"):
            DeskMriApiMixin._write_media(target, b"new image")
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"image"


@pytest.mark.asyncio
async def test_standalone_desk_state_has_complete_baseline(hub):
    response = await call_view(hub.page, "page_desk_state", request())
    assert response.status_code == 200
    assert response.headers["cache-control"] in {"no-store", "private, no-store"}
    state = await data(response)
    assert state["ok"] is True
    assert state["clock"]["tod"] in {"dawn", "day", "dusk", "night"}
    assert state["items"] == []
    assert state["mood"] is None
    assert state["cat_posture"] is None
    assert state["state_meta"]["status"] == "unavailable"
    assert state["limits"]["media_bytes"] == MAX_MEDIA_BYTES
    assert "token" not in state["ambient"]
    assert hub.companion.soul_store is not None
    assert not hasattr(hub.plugin, "companion")
    assert hub.page._persona_id() == "companion-luna"


@pytest.mark.asyncio
async def test_note_link_roundtrip_and_xss_payload_is_plain_data(hub):
    note = await drop(hub, {"kind": "note", "text": "<img src=x onerror=alert(1)>"})
    assert note.status_code == 201
    note_item = (await data(note))["item"]
    link = await drop(hub, {"kind": "link", "url": "https://example.com/p?q=1", "title": "reference"})
    assert link.status_code == 201
    state = await data(await call_view(hub.page, "page_desk_state", request()))
    assert len(state["items"]) == 2
    assert state["unread_inbox"] == 2
    assert state["items"][0]["payload"]["text"] == "<img src=x onerror=alert(1)>"
    assert state["items"][1]["payload"]["url"] == "https://example.com/p?q=1"
    assert note_item["id"] != (await data(link))["item"]["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"kind": "note", "text": "   "},
    {"kind": "link", "url": "javascript:alert(1)"},
    {"kind": "link", "url": "data:text/html,<script>alert(1)</script>"},
    {"kind": "link", "url": "file:///etc/passwd"},
    {"kind": "unknown"},
])
async def test_drop_rejects_invalid_kinds_and_unsafe_urls(hub, body):
    response = await drop(hub, body)
    assert response.status_code == 400


@pytest.mark.parametrize("url,expected", [
    ("https://example.com/x", "https://example.com/x"),
    ("javascript:alert(1)", ""),
    ("data:image/png;base64,AA", ""),
    ("//evil.example/x", ""),
    ("ftp://example.com/x", ""),
    ("https://user:pass@example.com", "https://user:pass@example.com"),
])
def test_safe_link_contract(url, expected):
    assert _safe_link(url) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt,suffix,mime", [
    ("PNG", "png", "image/png"),
    ("JPEG", "jpg", "image/jpeg"),
])
async def test_photo_sha256_storage_and_delivery(hub, fmt, suffix, mime):
    raw = photo(fmt)
    digest = hashlib.sha256(raw).hexdigest()
    response = await drop(hub, {"kind": "photo", "data_base64": base64.b64encode(raw).decode()})
    assert response.status_code == 201
    item = (await data(response))["item"]
    assert item["payload"]["sha256"] == digest
    path = hub.root / "data/companion_soul/desk_media" / f"{digest}.{suffix}"
    if not path.exists():
        path = hub.root / "companion_soul/desk_media" / f"{digest}.{suffix}"
    assert path.read_bytes() == raw
    delivery = await call_view(hub.page, "page_desk_media", request(query=f"sha256={digest}"))
    assert delivery.status_code == 200
    assert delivery.body == raw
    assert delivery.headers["content-type"] == mime
    assert delivery.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in delivery.headers["content-security-policy"]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,status", [
    (b"<script>alert(1)</script>", 415),
    (b"RIFF\x00\x00\x00\x00NOPE", 415),
    (b"RIFF", 415),
    (b"", 400),
])
async def test_photo_rejects_forged_content_and_empty_data(hub, raw, status):
    response = await drop(hub, {"kind": "photo", "data_base64": base64.b64encode(raw).decode()})
    assert response.status_code == status


@pytest.mark.asyncio
async def test_photo_size_and_malformed_base64_guards(hub):
    oversized = photo() + b"x" * (MAX_MEDIA_BYTES + 1)
    assert (await drop(hub, {"kind": "photo", "data_base64": base64.b64encode(oversized).decode()})).status_code == 413
    assert (await drop(hub, {"kind": "photo", "data_base64": "%%%"})).status_code == 400
    assert (await drop(hub, {"kind": "photo"})).status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("digest", ["../../etc/passwd", "A" * 63, "g" * 64, ""])
async def test_media_rejects_bad_sha256_without_io(hub, digest):
    response = await call_view(hub.page, "page_desk_media", request(query=f"sha256={digest}"))
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_media_accepts_uppercase_sha256(hub):
    digest = hashlib.sha256(b"missing uppercase").hexdigest().upper()
    response = await call_view(hub.page, "page_desk_media", request(query=f"sha256={digest}"))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_media_rejects_missing_and_tampered_files(hub):
    missing = hashlib.sha256(b"missing").hexdigest()
    assert (await call_view(hub.page, "page_desk_media", request(query=f"sha256={missing}"))).status_code == 404
    raw = photo()
    digest = hashlib.sha256(raw).hexdigest()
    assert (await drop(hub, {"kind": "photo", "data_base64": base64.b64encode(raw).decode()})).status_code == 201
    path = hub.root / "data/companion_soul/desk_media" / f"{digest}.png"
    if not path.exists():
        path = hub.root / "companion_soul/desk_media" / f"{digest}.png"
    path.write_bytes(b"tampered")
    assert (await call_view(hub.page, "page_desk_media", request(query=f"sha256={digest}"))).status_code == 404


@pytest.mark.asyncio
async def test_media_rejects_symlink_escape(hub, require_symlink):
    raw = photo()
    digest = hashlib.sha256(raw).hexdigest()
    outside = hub.root / f"{digest}.png"
    outside.write_bytes(raw)
    media = hub.root / "data/companion_soul/desk_media"
    media.mkdir(parents=True, exist_ok=True)
    link = media / f"{digest}.png"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation unavailable")
    response = await call_view(hub.page, "page_desk_media", request(query=f"sha256={digest}"))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_item_pin_unpin_move_dismiss_and_bounds(hub):
    item = (await data(await drop(hub, {"kind": "note", "text": "move me"})))["item"]
    endpoint = lambda body: call_view(hub.page, "page_desk_item_action", request("POST", body))
    assert (await endpoint({"id": item["id"], "action": "pin"})) .status_code == 200
    assert (await data(await endpoint({"id": item["id"], "action": "unpin"})))["item"]["pinned"] is False
    moved = await data(await endpoint({"id": item["id"], "action": "move", "x": 0.2, "y": 0.8, "tilt": 99}))
    assert moved["item"]["x"] == 0.2 and moved["item"]["y"] == 0.8
    assert moved["item"]["tilt"] == 18
    assert (await endpoint({"id": item["id"], "action": "move", "x": 2, "y": 0})).status_code == 400
    assert (await endpoint({"id": "not-an-id", "action": "pin"})).status_code == 400
    assert (await endpoint({"id": "0" * 24, "action": "pin"})).status_code == 404
    assert (await endpoint({"id": item["id"], "action": "dismiss"})).status_code == 200
    assert (await data(await call_view(hub.page, "page_desk_state", request())))["items"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [b"[]", b"null", b"{broken", b"x" * (3 * 1024 * 1024 + 1)])
async def test_json_shape_syntax_and_body_size_guards(hub, raw):
    req = Request({
        "type": "http", "method": "POST", "path": BASE, "query_string": b"",
        "headers": [(b"host", b"127.0.0.1:6185")], "scheme": "http",
        "server": ("127.0.0.1", 6185), "client": ("127.0.0.1", 1), "root_path": "",
    }, receive=AsyncMock(return_value={"type": "http.request", "body": raw, "more_body": False}))
    response = await call_view(hub.page, "page_desk_drop", PluginRequest(req, username="owner", plugin_name="cat_companion"))
    assert response.status_code in {400, 413}


@pytest.mark.asyncio
async def test_recent_artwork_projection_is_confined(hub):
    hub.page._life_overview = AsyncMock(return_value={"entries": [
        {"entry_id": "e1", "kind": "create_art", "outcome": "completed", "title": "NAI", "artifacts": [
            {"preview_url": "/astrbot_plugin_cat_companion/page/life/artifact?sha256=abc&entry_id=e1&index=0"},
            {"preview_url": "https://evil.example/x.png"},
            {"preview_url": "/astrbot_plugin_cat_companion/page/life/artifactx?bad"},
        ]},
    ]})
    state = await data(await call_view(hub.page, "page_desk_state", request()))
    assert len(state["polaroids"]) == 1
    assert state["polaroids"][0]["title"] == "NAI"
    assert state["polaroids"][0]["image"].startswith("/astrbot_plugin_cat_companion/page/life/artifact?")


@pytest.mark.asyncio
async def test_mri_snapshot_contract_telemetry_and_secret_redaction(hub, monkeypatch):
    async def projected(name, *args, **kwargs):
        return {
            "list_mood_state": [{"warmth": 0.7, "energy": 0.4, "curiosity": 0.6}],
            "list_aesthetic_genes": [{"tag": "neon", "category": "lighting", "weight": 0.8, "hit_count": 3}],
            "list_active_obsessions": [{"arc_id": "a1", "topic": "stars", "intensity": 0.9}],
            "list_dream_cards": [{"dream_id": "d1", "title": "Moon", "narrative": "A dream"}],
        }.get(name, [])
    monkeypatch.setattr(hub.page, "_maybe_store", projected)
    response = await call_view(hub.page, "page_mri_snapshot", request())
    assert response.status_code == 200
    snapshot = await data(response)
    assert snapshot["source"] == "live"
    assert snapshot["stats"]["prefix_cache_hit"] == 87.5
    assert snapshot["stats"]["avg_assembly_ms"] == 42
    assert snapshot["stats"]["burst_turns_saved"] == 19
    assert snapshot["latency"] == [10, 20, 30]
    assert snapshot["cache_hit"] == [70, 80, 90]
    assert snapshot["mood_curve"] == [0.3, 0.5, 0.7]
    assert snapshot["nodes"] and snapshot["edges"]
    assert {"memory", "aesthetic", "obsession", "dream", "mood"} <= {node["kind"] for node in snapshot["nodes"]}
    assert snapshot["mood_vector"]["attachment"] == 0.8
    assert "private_secret" not in response.body.decode()
    assert response.headers["cache-control"] in {"no-store", "private, no-store"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["snapshot", "get_snapshot", "metrics_snapshot", "get_metrics", "summary_stats"])
async def test_telemetry_projection_always_enriches_recent_and_normalizes_aliases(hub, method):
    recent = AsyncMock(return_value=[
        {"assembly_ms": 10, "prefix_cache_hit": True, "coalesced_count": 0},
        {"assembly_ms": 20, "prefix_cache_hit": False, "coalesced_count": 1},
        {"assembly_ms": 30, "prefix_cache_hit": True, "coalesced_count": 2},
    ])
    projection = {
        "prefix_cache_hit_rate": 0.75,
        "coalesced_messages_saved": 99,
        "avg_assembly_ms": 12,
    }
    hub.companion.telemetry = SimpleNamespace(**{method: lambda: projection}, recent=recent)
    values = await hub.page._telemetry_values(hub.companion.telemetry)
    recent.assert_awaited_once_with(60)
    assert values["latency_history"] == [10, 20, 30]
    assert values["cache_history"] == [100, 0, 100]
    assert values["prefix_cache_hit"] == 75
    assert values["burst_turns_saved"] == 1
    assert values["avg_assembly_ms"] == 12


@pytest.mark.asyncio
async def test_telemetry_saved_messages_alias_is_normalized_without_recent(hub):
    hub.companion.telemetry = SimpleNamespace(summary_stats=lambda: {"coalesced_messages_saved": 7})
    values = await hub.page._telemetry_values(hub.companion.telemetry)
    assert values["burst_turns_saved"] == 7


@pytest.mark.parametrize("raw_node,expected", [
    ({"id": "legacy", "type": "dream"}, "dream"),
    ({"id": "kind", "kind": "aesthetic"}, "aesthetic"),
    ({"id": "domain", "domain": "mood"}, "mood"),
    ({"id": "unknown", "type": "new-domain"}, "memory"),
])
def test_constellation_nodes_always_expose_kind_and_domain(raw_node, expected):
    node = DeskMriApiMixin._normalize_constellation_nodes([raw_node, raw_node, None])[0]
    assert node["kind"] == node["domain"] == node["type"] == expected
    assert node["label"] and node["color"]
    assert 0 <= node["x"] <= 1 and 0 <= node["y"] <= 1
    assert len(DeskMriApiMixin._normalize_constellation_nodes([raw_node, raw_node])) == 1


@pytest.mark.asyncio
async def test_mri_normalizes_live_soul_constellation_nodes(hub):
    async def constellation(*, persona_id, include_owner_private):
        return {"nodes": [{"id": "soul-dream", "type": "dream", "label": "REM", "x": 0.2, "y": 0.3}], "edges": []}
    hub.companion.soul = SimpleNamespace(constellation_snapshot=AsyncMock(side_effect=constellation))
    snapshot = await data(await call_view(hub.page, "page_mri_snapshot", request()))
    node = next(item for item in snapshot["nodes"] if item["id"] == "soul-dream")
    assert node["kind"] == node["domain"] == node["type"] == "dream"
    assert node["color"]


@pytest.mark.asyncio
async def test_mri_fallback_and_nan_are_stable(hub):
    hub.companion.telemetry = SimpleNamespace(snapshot=lambda: {"avg_assembly_ms": float("nan")})
    snapshot = await data(await call_view(hub.page, "page_mri_snapshot", request()))
    assert snapshot["source"] == "live"
    assert snapshot["stats"]["avg_assembly_ms"] == 0


@pytest.mark.asyncio
async def test_whatif_is_repeatable_and_never_mutates_disk(hub):
    assert (await drop(hub, {"kind": "note", "text": "before"})).status_code == 201
    await call_view(hub.page, "page_ambient_toggle", request("POST", {"enabled": True}))
    state_path = hub.page._hub_paths()[2].path
    before = state_path.read_bytes()
    endpoint = lambda body: call_view(hub.page, "page_mri_whatif", request("POST", body))
    body = {"nodes": ["memory-self", "mood-now", "gene-test"], "parameters": {"curiosity": 0.7, "warmth": 0.6, "strength": 1}}
    first, second = await data(await endpoint(body)), await data(await endpoint(body))
    assert first["read_only"] is True and first["persisted"] is False
    assert first["activated_ids"] == second["activated_ids"]
    assert first["after"]["curiosity"] >= first["before"]["curiosity"]
    assert first["after"]["warmth"] >= first["before"]["warmth"]
    assert first["estimated_cache_delta"] >= 0
    assert state_path.read_bytes() == before
    assert len((await data(await call_view(hub.page, "page_desk_state", request())))["items"]) == 1
    assert (await endpoint({"nodes": "not-array"})).status_code == 400
    bounded = await data(await endpoint({"nodes": ["x"] * 1000, "parameters": {"strength": 99}}))
    assert len(bounded["activated_ids"]) <= 80


async def enabled_hub(hub):
    state = await data(await call_view(hub.page, "page_ambient_toggle", request("POST", {"enabled": True})))
    return state


@pytest.mark.asyncio
async def test_ambient_state_toggle_and_token_command(hub):
    initial = await data(await call_view(hub.page, "page_ambient_state", request()))
    assert initial["enabled"] is False
    assert initial["bridge"] == {"transport": "localhost JSON", "version": 1, "screenshots": False, "keylogging": False}
    assert initial["header"] == "X-Ambient-Token"
    assert len(initial["token"]) >= 32
    enabled = await enabled_hub(hub)
    assert enabled["enabled"] is True and enabled["token"] == initial["token"]
    assert "127.0.0.1:6185" in enabled["copy_command"]
    assert enabled["token"] in enabled["copy_command"]
    desk = await data(await call_view(hub.page, "page_desk_state", request()))
    assert "token" not in desk["ambient"]
    assert (await call_view(hub.page, "page_ambient_toggle", request("POST", {"enabled": 1}))).status_code == 400


@pytest.mark.asyncio
async def test_ambient_signal_master_switch_and_token_checks(hub):
    body = {"type": "media", "value": {"title": "Song"}, "ttl": 120}
    assert (await call_view(hub.page, "page_ambient_signal", request("POST", body))).status_code == 409
    enabled = await enabled_hub(hub)
    assert (await call_view(hub.page, "page_ambient_signal", request("POST", body))).status_code == 401
    assert (await call_view(hub.page, "page_ambient_signal", request("POST", body, token="wrong"))).status_code == 401
    accepted = await call_view(hub.page, "page_ambient_signal", request("POST", body, token=enabled["token"]))
    assert accepted.status_code == 202
    assert (await data(accepted))["signal"] == "media"
    assert (await call_view(hub.page, "page_ambient_signal", request("POST", {"type": "screenshot", "value": {}}, token=enabled["token"]))).status_code == 400
    assert (await call_view(hub.page, "page_ambient_signal", request("POST", {"type": "idle", "value": {}, "ttl": 999999}, token=enabled["token"]))).status_code == 202


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["page_ambient_state", "page_ambient_toggle", "page_ambient_signal"])
@pytest.mark.parametrize("client,host", [
    ("203.0.113.5", "127.0.0.1:6185"),
    ("127.0.0.1", "evil.example:6185"),
    ("127.0.0.1", "localhost.evil.example:6185"),
])
async def test_ambient_routes_are_strictly_localhost_only(hub, handler, client, host):
    req = request("POST" if handler != "page_ambient_state" else "GET", {"enabled": True}, client=client, host=host)
    response = await call_view(hub.page, handler, req)
    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
    {"forwarded_for": "127.0.0.1"},
    {"forwarded": "for=127.0.0.1;host=localhost:6185;proto=http"},
    {"host": "evil@127.0.0.1:6185"},
    {"host": "//evil@127.0.0.1:6185"},
    {"host": "127.0.0.1:6185/evil"},
    {"host": "127.0.0.1:6185\r\n"},
    {"host": "127.0.0.1:6185\t"},
])
async def test_ambient_routes_reject_proxy_headers_and_malformed_hosts(hub, headers):
    response = await call_view(hub.page, "page_ambient_state", request(**headers))
    assert response.status_code == 403


@pytest.mark.parametrize("host,client,expected", [
    ("localhost:6185", "127.0.0.1", True),
    ("[::1]:6185", "::1", True),
    ("127.0.0.1:6185", "127.0.0.1", True),
    ("2130706433:6185", "127.0.0.1", False),
    ("127.0.0.1:6185", "::ffff:127.0.0.1", True),
    ("127.0.0.1:6185", "", False),
])
def test_loopback_peer_and_host_contract(host, client, expected):
    assert DeskMriApiMixin._is_localhost_request(request(client=client, host=host)) is expected


@pytest.mark.asyncio
async def test_additive_routes_are_registered(hub, monkeypatch):
    module = sys.modules[type(hub.page).__module__]
    captured = []
    monkeypatch.setattr(hub.plugin.context, "registered_web_apis", {}, raising=False)
    monkeypatch.setattr(hub.plugin.context, "register_web_api", lambda *args: captured.append(args), raising=False)
    hub.page.register_routes()
    routes = {entry[0] for entry in captured}
    expected = {
        "/astrbot_plugin_cat_companion/page/desk/state",
        "/astrbot_plugin_cat_companion/page/desk/drop",
        "/astrbot_plugin_cat_companion/page/desk/media",
        "/astrbot_plugin_cat_companion/page/desk/item_action",
        "/astrbot_plugin_cat_companion/page/mri/snapshot",
        "/astrbot_plugin_cat_companion/page/mri/whatif",
        "/astrbot_plugin_cat_companion/page/ambient/state",
        "/astrbot_plugin_cat_companion/page/ambient/toggle",
        "/astrbot_plugin_cat_companion/page/ambient/signal",
    }
    assert expected <= routes
    assert {entry[2][0] for entry in captured if entry[0] in expected} == {"GET", "POST"}
    assert len(module.__file__) > 0


@pytest.mark.parametrize("directory", ["console", "routing", "shared"])
def test_frontend_never_injects_untrusted_html(directory):
    sources = [
        path
        for path in (UI / directory).rglob("*")
        if path.suffix in {".ts", ".vue", ".html", ".css", ".js"}
    ]
    assert sources
    for path in sources:
        source = path.read_text(encoding="utf-8")
        assert not source.startswith("\ufeff"), path
        assert not re.search(
            r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|"
            r"setHTMLUnsafe|parseHTMLUnsafe|v-html\b",
            source,
        ), path
        assert not re.search(r"from\s+['\"]https?://", source), path


def test_frontend_navigation_and_canvas_are_additive():
    html = (VIEWS / "index.html").read_text(encoding="utf-8")
    assert html.count('id="app"') == 1
    for asset in re.findall(r'(?:href|src)="\./(assets/[^"]+)"', html):
        assert (VIEWS / asset).is_file()
    assert 'type="module"' in html and 'rel="stylesheet"' in html
    app = (CONSOLE / "App.vue").read_text(encoding="utf-8")
    for screen, label, view in [
        ("desk", "共享书桌", "SharedDesk"),
        ("mri", "潜意识 MRI", "Mri"),
    ]:
        assert f"id: '{screen}', label: '{label}'" in app
        assert f"import('./views/{view}View.vue')" in app
        assert app.count(f"<{view}View") == 1
    mri = (CONSOLE / "views/MriView.vue").read_text(encoding="utf-8")
    desk = (CONSOLE / "views/SharedDeskView.vue").read_text(encoding="utf-8")
    assert "devicePixelRatio" in mri and "requestAnimationFrame" in mri
    assert "document.hidden || !mriInView || mriReducedMotion" in mri
    assert "clipboardData" in desk and "dataTransfer" in desk
    assert '@paste="takePhoto"' in desk and '@drop.prevent="takePhoto"' in desk
    assert "data_base64: await readPhoto" in desk
    assert ':src="lightboxUrl || mediaUrls' in desk


@pytest.fixture(scope="module")
def bridge():
    spec = importlib.util.spec_from_file_location("ambient_bridge_under_test", BRIDGE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:6185", "https://localhost:443", "http://[::1]:6185/",
])
def test_bridge_accepts_literal_loopback_origins(bridge, url):
    assert bridge.validate_local_url(url).startswith(("http://127.0.0.1", "https://localhost", "http://[::1]"))


@pytest.mark.parametrize("url", [
    "https://evil.example", "http://2130706433:6185", "http://127.0.0.1.evil.example",
    "ftp://127.0.0.1", "file:///etc/passwd", "http://user:pass@127.0.0.1",
    "http://127.0.0.1:6185/path", "http://127.0.0.1:6185/?x=1",
    "http://127.0.0.1:6185/#x", "http://127.0.0.1:99999", "", None,
])
def test_bridge_rejects_remote_ambiguous_and_non_origin_urls(bridge, url):
    with pytest.raises(ValueError):
        bridge.validate_local_url(url)


def test_bridge_disables_redirects_and_proxy_use(bridge):
    handler = bridge._NoRedirect()
    assert handler.redirect_request(None, None, 302, None, None, "https://evil.example") is None
    opener = bridge.urllib.request.build_opener(bridge.urllib.request.ProxyHandler({}), handler)
    assert opener.handlers


def test_bridge_signal_header_and_payload_guards(bridge, monkeypatch):
    captured = {}

    class Response:
        status = 202
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, limit):
            return b""

    class Opener:
        def open(self, req, timeout):
            captured.update(url=req.full_url, headers=req.headers, body=req.data, timeout=timeout)
            return Response()

    monkeypatch.setattr(bridge.urllib.request, "build_opener", lambda *args: Opener())
    assert bridge.send_signal("http://127.0.0.1:6185", "token", "dashboard", {"type": "idle", "value": {}}) == 202
    assert captured["url"].endswith("/astrbot_plugin_cat_companion/page/ambient/signal")
    assert captured["headers"]["X-ambient-token"] == "token"
    assert captured["headers"]["Authorization"] == "Bearer dashboard"
    assert captured["timeout"] == 8
    with pytest.raises(ValueError):
        bridge.send_signal("http://evil.example", "token", None, {})
    with pytest.raises(ValueError):
        bridge.send_signal("http://127.0.0.1", "token\r\nX-Evil: 1", None, {})
    with pytest.raises(ValueError):
        bridge.send_signal("http://127.0.0.1", "token", None, {"large": "x" * 40000})


def test_bridge_builds_bounded_privacy_safe_signals(bridge, monkeypatch):
    monkeypatch.setattr(bridge, "get_now_playing", lambda: {"title": "Song", "artist": "Artist", "playback_status": "Playing", "source": "smtc"})
    monkeypatch.setattr(bridge, "get_coarse_idle_seconds", lambda: 45)
    monkeypatch.setattr(bridge, "get_foreground_process", lambda: "editor")
    signals = bridge.build_signals(15)
    assert [signal["type"] for signal in signals] == ["media", "idle", "foreground"]
    assert signals[1]["value"] == {"bucket_seconds": 15, "idle_seconds": 45}
    assert signals[2]["value"] == {"process_family": "editor"}
    assert all(signal["ttl"] == 45 for signal in signals)
    assert "window_title" not in json.dumps(signals)


def test_bridge_idle_is_coarse_on_this_platform(bridge):
    value = bridge.get_coarse_idle_seconds()
    assert isinstance(value, int) and value >= 0
    if sys.platform == "win32":
        assert value % 15 == 0


def test_bridge_once_mode_and_clean_keyboard_interrupt(bridge, monkeypatch, capsys):
    monkeypatch.setenv("ASTRBOT_AMBIENT_TOKEN", "token")
    sent = []
    monkeypatch.setattr(bridge, "build_signals", lambda interval: [{"type": "idle", "value": {}}])
    monkeypatch.setattr(bridge, "send_signal", lambda *args: sent.append(args) or 202)
    assert bridge.main(["--once"]) == 0
    assert len(sent) == 1
    monkeypatch.setattr(bridge, "build_signals", lambda interval: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert bridge.main([]) == 0
    assert "stopped cleanly" in capsys.readouterr().out


def test_bridge_launcher_and_privacy_invariants():
    source = BRIDGE_PATH.read_text(encoding="utf-8")
    launcher = BRIDGE_PATH.with_name("start_ambient_bridge.ps1").read_text(encoding="utf-8-sig")
    assert "GetLastInputInfo" in source and "POWERSHELL_SMTC" in source
    assert "GetTickCount" in source and "// 15" in source
    assert "KeyboardInterrupt" in source and "backoff" in source
    assert "ambient_bridge.py" in launcher and "ASTRBOT_AMBIENT_TOKEN" in launcher
    assert "no screenshots" in source and "no keylogging" in source
    assert "pyautogui" not in source.lower() and "pynput" not in source.lower()
    assert "ImageGrab" not in source and "mss" not in source


@pytest.mark.parametrize("raw,expected", [
    ("luna", "luna"), ("owner", "default"), ("OWNER", "default"),
    ("", "default"), ("line\nbreak", "default"), ("x" * 65, "default"),
])
def test_canonical_persona_resolution_rejects_legacy_and_unsafe_ids(raw, expected):
    context = SimpleNamespace(companion=SimpleNamespace(persona_id=raw))
    assert _resolve_soul_persona_id(context) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,payload", [
    ("note", {"text": "persist this note", "title": "Inbox note"}),
    ("link", {"url": "https://example.com/desk", "title": "Inbox link"}),
    ("photo", {"title": "Inbox photo", "data_base64": base64.b64encode(photo()).decode()}),
])
async def test_desk_drop_projects_real_soul_store_and_cold_reads(hub, kind, payload):
    response = await drop(hub, {"kind": kind, **payload})
    assert response.status_code == 201
    item = (await data(response))["item"]
    persona_id = "companion-luna"
    store = hub.companion.soul_store
    objects = await store.list_desk_objects(persona_id)
    inbox = await store.list_desk_inbox(persona_id)
    assert objects and all(row["persona_id"] != "owner" for row in objects)
    assert {row["object_id"] for row in objects} == {item["id"]}
    assert all(row["persona_id"] == persona_id for row in inbox)
    mirrored = next(row for row in inbox if row["item_id"] == item["id"])
    assert mirrored["sender_role"] == "owner"
    assert mirrored["kind"] == kind
    assert isinstance(mirrored["content"], dict) and mirrored["content"]
    assert await store.list_desk_objects("owner") == []
    # A cold JSON cache must still recover the real persisted SoulStateStore row.
    hub.page._hub_paths()[2].save({"items": []})
    state = await data(await call_view(hub.page, "page_desk_state", request()))
    assert item["id"] in {entry["id"] for entry in state["items"]}


@pytest.mark.asyncio
async def test_all_nine_handlers_use_real_dispatcher_without_positional_request(hub, monkeypatch, caplog):
    toggled = await data(await call_view(hub.page, "page_ambient_toggle", request("POST", {"enabled": True})))
    token = toggled["token"]
    invocations = [
        ("page_desk_state", request(), {}, 200),
        ("page_desk_drop", request("POST", {"kind": "note", "text": "dispatcher"}), {}, 201),
        ("page_desk_media", request(query=f"sha256={'z' * 64}"), {}, 400),
        ("page_desk_item_action", request("POST", {"id": "000000000000000000000001", "action": "pin"}), {}, 404),
        ("page_mri_snapshot", request(), {}, 200),
        ("page_mri_whatif", request("POST", {"nodes": [], "parameters": {"warmth": 5}}), {}, 200),
        ("page_ambient_state", request(), {}, 200),
        ("page_ambient_signal", request("POST", {"type": "idle", "value": {"seconds": 2}}, token=token), {}, 202),
        ("page_ambient_toggle", request("POST", {"enabled": False}), {}, 200),
    ]
    real_dispatcher = _call_view
    calls = []

    def tracked(view_func, path_params):
        calls.append((view_func, path_params))
        return real_dispatcher(view_func, path_params)

    monkeypatch.setattr(sys.modules[__name__], "_call_view", tracked)
    for name, req, path_params, status in invocations:
        handler = getattr(hub.page, name)
        assert list(inspect.signature(handler).parameters) == []
        response = await call_view(hub.page, name, req, **path_params)
        assert response.status_code == status, (name, response.status_code)
    assert len(calls) == 9
    assert len({view_func.__name__ for view_func, _ in calls}) == 9
    assert hub.page._persona_id() == "companion-luna"
    assert not hasattr(hub.plugin, "companion")
    assert "Desk/MRI soul projection list_desk_inbox failed" not in caplog.text
    assert "TypeError" not in caplog.text


def test_console_navigation_precedes_stage_and_notices_are_shared():
    app = (CONSOLE / "App.vue").read_text(encoding="utf-8")
    assert app.index('class="nso-topbar"') < app.index('class="nso-stage"')
    assert (
        app.index("<SharedDeskView") < app.index("<MriView") < app.index("<CodexView")
    )
    assert app.count('class="nso-toast"') == 1
    assert ":aria-live=" in app and app.index("</main>") < app.index(
        'class="nso-toast"'
    )
    codex = (CONSOLE / "views/CodexView.vue").read_text(encoding="utf-8")
    assert codex.count("<LifeView") == 1 and codex.count("<DiariesView") == 1
    assert '@return-reading="returnToReading"' in app and "readingOrigin" in app


@pytest.mark.parametrize(
    "name,css_class,label",
    [
        ("SharedDesk", "dk-card-title", "放到书桌"),
        ("Mri", "mri-star-title", "运行一次干跑推演"),
    ],
)
def test_vue_renders_string_and_numeric_children_as_text(name, css_class, label):
    source = (CONSOLE / f"views/{name}View.vue").read_text(encoding="utf-8")
    assert label in source
    heading = re.search(rf'<h[23] class="{css_class}">.*?</h[23]>', source)
    assert heading
    script = """
const assert = require('node:assert/strict');
const {createSSRApp} = require('vue');
const {renderToString} = require('vue/server-renderer');
const template = process.argv[1];
(async () => {
  for (const value of ['hello', 0, 42, '<b>unsafe</b>', null]) {
    const app = createSSRApp({
      template,
      setup: () => ({
        item: {}, getCardMeta: () => ({title: value}), selectedNode: {label: value},
      }),
    });
    const html = await renderToString(app);
    const expected = value === '<b>unsafe</b>' ? '&lt;b&gt;unsafe&lt;/b&gt;' : String(value ?? '');
    assert.equal(html, template.replace(/{{.*?}}/, expected));
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    completed = subprocess.run(
        ["node", "-e", script, heading.group()],
        cwd=UI.parents[1] / "dashboard",
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_companion_light_console_contrast_invariants():
    css = (UI / "shared/tokens.css").read_text(encoding="utf-8")
    light = css.split('[data-theme="light"] {', 1)[1].split("}", 1)[0]

    def luminance(token):
        match = re.search(rf"--{token}:\s*#([a-fA-F0-9]{{6}});", light)
        assert match, token
        channels = [component / 255 for component in bytes.fromhex(match[1])]
        linear = [
            v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
            for v in channels
        ]
        return sum(c * k for c, k in zip(linear, (0.2126, 0.7152, 0.0722), strict=True))

    for bg in ("bg-input", "bg-surface"):
        for ink in ("text-primary", "text-muted", "text-secondary"):
            assert (luminance(bg) + 0.05) / (luminance(ink) + 0.05) >= 4.5
    note = css.split(".od-textarea {", 1)[1].split("}", 1)[0]
    assert (
        "background: var(--bg-input)" in note and "color: var(--text-primary)" in note
    )
    assert (
        ".od-textarea::placeholder" in css and "--desk-scrim: radial-gradient" in light
    )
    desk = (CONSOLE / "views/SharedDeskView.vue").read_text(encoding="utf-8")
    assert ':is([data-theme="light"]) .dk-card.mat-note' in desk
    assert "background: var(--desk-scrim)" in desk
    mri = (CONSOLE / "views/MriView.vue").read_text(encoding="utf-8")
    assert "background: #0B0E17" in mri.split(".mri-stage {", 1)[1].split("}", 1)[0]
    assert (
        "accent-color: var(--accent-indigo)"
        in mri.split(".mri-slider-row input {", 1)[1]
    )


def test_no_forbidden_api_key_literals_in_owned_python_tests():
    source = Path(__file__).read_text(encoding="utf-8")
    assert not re.search(r"sk-[A-Za-z0-9]{20,}", source)
