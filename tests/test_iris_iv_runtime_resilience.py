"""Regression tests for Iris IV Wave 4 runtime resilience and resource cleanup."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

CORE_ROOT = Path(__file__).resolve().parents[1]
COMPANION_DIR = CORE_ROOT / "data" / "plugins" / "astrbot_plugin_cat_companion"
LISTEN_DIR = CORE_ROOT / "data" / "plugins" / "astrbot_plugin_listen_music"
for _p in (str(COMPANION_DIR), str(LISTEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def test_hub_state_load_does_not_overwrite_on_permission_error(tmp_path: Path, monkeypatch):
    import desk_mri_api

    hub = desk_mri_api._HubState(tmp_path)
    original = {
        "version": 1,
        "items": [{"id": "keep-me", "kind": "note", "pinned": True, "payload": {"text": "precious"}}],
        "ambient": {"enabled": True, "token": "keep-token-123", "signals": {}, "command": "ambient.bat"},
    }
    hub.save(original)
    original_bytes = hub.path.read_bytes()

    def raise_perm(*args, **kwargs):
        raise PermissionError("transient AV lock")

    monkeypatch.setattr(Path, "read_text", raise_perm)
    monkeypatch.setattr(desk_mri_api.time, "sleep", lambda _s: None)

    with pytest.raises(PermissionError):
        hub.load()

    # Existing desk_hub.json and ambient token must remain untouched.
    assert hub.path.read_bytes() == original_bytes


def test_hub_state_load_archives_corrupt_json(tmp_path: Path):
    import desk_mri_api

    hub = desk_mri_api._HubState(tmp_path)
    hub.path.write_text("{corrupt json", encoding="utf-8")

    recovered = hub.load()
    assert recovered["version"] == 1
    assert recovered["items"] == []
    corrupt_backups = list(tmp_path.glob("desk_hub.*.corrupt"))
    assert len(corrupt_backups) == 1
    assert corrupt_backups[0].read_text(encoding="utf-8") == "{corrupt json"


@pytest.mark.asyncio
async def test_append_desk_music_card_protects_pinned_and_survives_delete_error(tmp_path: Path, monkeypatch):
    import desk_mri_api

    hub = desk_mri_api._HubState(tmp_path)
    monkeypatch.setattr(desk_mri_api, "_shared_hub", lambda _dir: hub)
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path)
    monkeypatch.setattr(desk_mri_api, "_resolve_soul_persona_id", lambda *_a, **_kw: "cat")

    pinned_card = {
        "id": "pinned-song-1",
        "kind": "music_card",
        "persona_id": "cat",
        "pinned": True,
        "x": 0.3,
        "y": 0.3,
        "tilt": 0,
        "payload": {"title": "Pinned Favorite", "track": "Pinned Favorite", "author": "Artist"},
    }
    unpinned_cards = [
        {
            "id": f"old-song-{i}",
            "kind": "music_card",
            "persona_id": "cat",
            "pinned": False,
            "x": 0.4 + i * 0.05,
            "y": 0.4,
            "tilt": 0,
            "payload": {"title": f"Old {i}", "track": f"Old {i}", "author": "Artist"},
        }
        for i in range(desk_mri_api.MUSIC_CARD_LIMIT)
    ]
    state = hub.load()
    state["items"] = [pinned_card, *unpinned_cards]
    hub.save(state)

    store = types.SimpleNamespace(
        delete_desk_object=AsyncMock(side_effect=RuntimeError("transient sqlite lock")),
        upsert_desk_object=AsyncMock(),
        db_path=tmp_path / "soul.db",
    )
    soul = types.SimpleNamespace(
        store=store,
        apply_vitality_event=AsyncMock(),
    )
    context = types.SimpleNamespace(
        companion=types.SimpleNamespace(soul=soul, soul_store=store),
        companion_soul=soul,
        companion_soul_store=store,
        companion_hooks=None,
    )

    await desk_mri_api.append_desk_music_card(
        context,
        track="Brand New Track",
        uploader="Iris",
        song_id="bvid:BV1newtrack",
    )

    after = hub.load()
    ids = [item["id"] for item in after["items"]]
    assert "pinned-song-1" in ids
    assert "old-song-0" not in ids
    # Even though delete_desk_object failed, upsert and vitality still completed.
    assert store.upsert_desk_object.await_count == 1
    assert soul.apply_vitality_event.await_count == 1


@pytest.mark.asyncio
async def test_shutdown_desk_mri_runtime_cancels_tasks_and_closes_sse(tmp_path: Path):
    import desk_mri_api

    hub = desk_mri_api._shared_hub(tmp_path)
    started = asyncio.Event()
    cancelled = False

    async def slow_ritual():
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled = True
            raise

    task = asyncio.create_task(slow_ritual())
    hub.ritual_reactions["ritual-1"] = task
    await started.wait()

    entry = desk_mri_api._LIVE_BUS.subscribe()
    assert entry is not None
    _, queue = entry

    await desk_mri_api.shutdown_desk_mri_runtime()

    assert cancelled is True
    assert task.done()
    assert hub.ritual_reactions == {}
    sentinel = await asyncio.wait_for(queue.get(), timeout=1.0)
    assert sentinel is None


def test_cat_companion_cleanup_releases_routes_and_meme_caches():
    from data.plugins.astrbot_plugin_cat_companion import main as companion_main

    plugin = object.__new__(companion_main.CatCompanionPlugin)
    plugin.page_api = types.SimpleNamespace(
        _meme_thumb_cache={"k": b"img"},
        _meme_snapshot_cache={"p": {"items": []}},
    )

    def own_handler():
        return None

    own_handler.__module__ = companion_main.CatCompanionPlugin.__module__

    def other_handler():
        return None

    other_handler.__module__ = "other_plugin"

    routes = [
        ("/astrbot_plugin_cat_companion/page/status", own_handler, ["GET"], "status"),
        ("/other_plugin/status", other_handler, ["GET"], "other"),
    ]
    plugin.context = types.SimpleNamespace(registered_web_apis=routes)

    page_api_ref = plugin.page_api
    plugin._cleanup_page_api_and_routes()

    assert plugin.page_api is None
    assert page_api_ref._meme_thumb_cache == {}
    assert page_api_ref._meme_snapshot_cache == {}
    assert len(routes) == 1
    assert routes[0][0] == "/other_plugin/status"


@pytest.mark.asyncio
async def test_listen_music_account_service_aclose_awaits_polling_task(tmp_path: Path):
    from core.accounts import (
        AccountService,
        BilibiliAuthenticator,
        QrLoginPoll,
        QrLoginStart,
    )

    from astrbot.core.bilibili_account import CredentialStore

    poll_started = asyncio.Event()
    poll_finished = False

    async def start():
        return QrLoginStart(
            poll_context="tok-1",
            qr_url="https://example.invalid/qr",
            expires_at=9_999_999_999.0,
        )

    async def poll(_ctx):
        nonlocal poll_finished
        poll_started.set()
        try:
            await asyncio.sleep(30)
            return QrLoginPoll(state="waiting")
        except asyncio.CancelledError:
            poll_finished = True
            raise

    store = CredentialStore(tmp_path / "creds.json")
    service = AccountService(
        store=store,
        authenticator=BilibiliAuthenticator(start=start, poll=poll),
        poll_interval=0.05,
    )
    await service.start_login("admin")
    await asyncio.wait_for(poll_started.wait(), timeout=2.0)

    await service.aclose()
    assert poll_finished is True
