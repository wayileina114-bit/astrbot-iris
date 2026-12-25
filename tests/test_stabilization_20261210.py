"""Wave 1B regression checks for companion and music panel reliability."""

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import DeskMriApiMixin, _HubState

PLUGINS = Path(__file__).resolve().parents[1] / "data/plugins"
VIEWS = PLUGINS / "astrbot_plugin_cat_companion/views"
COMPANION = VIEWS / "companion"
MUSIC = PLUGINS / "astrbot_plugin_listen_music/pages/accounts/app.js"
BOOTSTRAPS = (COMPANION / "app.js", VIEWS / "模型分工/app.js")
SCRIPTS = (*BOOTSTRAPS, COMPANION / "shared-desk.js", COMPANION / "subconscious-mri.js", MUSIC)


@pytest.mark.asyncio
async def test_cat_reply_processes_each_note_version_once(tmp_path, monkeypatch):
    page = DeskMriApiMixin()
    cache = _HubState(tmp_path)
    note = {
        "id": "owner-note",
        "persona_id": "cat",
        "kind": "note",
        "payload": {"title": "Desk note", "text": "Original note"},
    }
    state = cache.load()
    state["items"] = [note]
    cache.save(state)
    hook_started = asyncio.Event()
    release_hook = asyncio.Event()

    async def owner_message(*, persona_id, message_text):
        if not hook_started.is_set():
            hook_started.set()
            await release_hook.wait()
        return {}

    hook = AsyncMock(side_effect=owner_message)
    monkeypatch.setattr(page, "_desk_guard", lambda: None)
    monkeypatch.setattr(page, "_read_json", AsyncMock(return_value=({}, None)), raising=False)
    monkeypatch.setattr(page, "_hub_paths", lambda: (None, None, cache))
    monkeypatch.setattr(page, "_persona_id", lambda: "cat")
    monkeypatch.setattr(page, "_desk_owner_scope", lambda: "owner")
    fake_provider = SimpleNamespace(text_chat=AsyncMock())
    fake_context = SimpleNamespace(
        get_using_provider_async=AsyncMock(return_value=fake_provider)
    )
    handles = {"soul": SimpleNamespace(on_owner_message=hook), "context": fake_context}
    monkeypatch.setattr(page, "_resolve_runtime_handles", lambda: handles)
    monkeypatch.setattr(page, "_maybe_store", AsyncMock(return_value=None))
    monkeypatch.setattr(page, "_write_desk_reply", AsyncMock(return_value="收到主人的便签啦"))

    first = asyncio.create_task(page.page_desk_cat_reply())
    try:
        await asyncio.wait_for(hook_started.wait(), timeout=5)
        second = asyncio.create_task(page.page_desk_cat_reply())
        await asyncio.sleep(0)
        release_hook.set()
        first_res, second_res = await asyncio.wait_for(
            asyncio.gather(first, second), timeout=5
        )
        assert first_res.status_code == 201
        assert second_res.status_code == 201
        assert json.loads(second_res.body)["reply_source"] == "llm"
        hook.assert_awaited_once_with(persona_id="cat", message_text="Original note")
    finally:
        release_hook.set()
        if not first.done():
            await first

    assert (await page.page_desk_cat_reply()).status_code == 201
    hook.assert_awaited_once()

    state = cache.load()
    state["items"][0]["payload"]["text"] = "Edited note"
    cache.save(state)
    assert (await page.page_desk_cat_reply()).status_code == 201
    assert (await page.page_desk_cat_reply()).status_code == 201
    assert hook.await_count == 2
    hook.assert_awaited_with(persona_id="cat", message_text="Edited note")


def test_desk_reply_toast_depends_on_reply_source():
    source = (COMPANION / "shared-desk.js").read_text(encoding="utf-8")
    reply = source.split("async function callCatToDesk(", 1)[1].split("async function pinDreamCard", 1)[0]
    assert 'bridge.apiPost("page/desk/cat-reply"' in reply
    assert "desk_reply_unavailable" in reply
    assert "便签已保存，猫猫回条暂未生成" in reply


def test_mri_desk_warning_and_snapshot_are_independent():
    source = (COMPANION / "subconscious-mri.js").read_text(encoding="utf-8")
    desk = source.split("async function loadDeskProjection", 1)[1].split("async function loadSnapshot", 1)[0]
    snapshot = source.split("async function loadSnapshot", 1)[1].split("async function load()", 1)[0]
    assert 'await bridge.apiGet("page/desk/state")' in desk
    success, failure = desk.split("} catch {", 1)
    assert success.index("if (!value?.ok)") < success.index("deskWarning.hidden = true")
    assert "deskWarning.textContent = desk" in failure
    assert "deskWarning.hidden = false" in failure
    assert source.count("deskWarning.hidden = true") == 1
    assert "snapshotError" not in desk
    assert "deskWarning" not in snapshot
    assert 'await bridge.apiGet("page/mri/snapshot")' in snapshot
    assert "snapshot = value" in snapshot and "renderLegend()" in snapshot
    assert "Promise.all([loadDeskProjection(token), loadSnapshot(token)])" in source


@pytest.mark.parametrize("script", BOOTSTRAPS, ids=("companion", "model-routes"))
def test_bridge_ready_failure_renders_a_visible_status(script):
    source = script.read_text(encoding="utf-8")
    bootstrap = source.split("bridge.ready().then(", 1)[1].split(".catch((err) => {", 1)[1]
    assert 'dataset.state = "error"' in bootstrap
    assert ".textContent =" in bootstrap and "初始化失败" in bootstrap
    if script.parent == COMPANION:
        assert "notice.hidden = false" in bootstrap


def test_music_sse_error_reconciles_without_creating_a_session():
    source = MUSIC.read_text(encoding="utf-8")
    recovery = source.split("async function reconcileLogin", 1)[1].split("async function startLogin", 1)[0]
    assert "onError: recover" in recovery
    assert "reconcileLogin(sessionId, generation)" in recovery
    assert 'await bridge.apiGet("accounts/status")' in recovery
    assert 'state: "confirmed"' in recovery
    assert "generation === loginGeneration" in recovery
    assert "重新扫码" in recovery
    assert 'apiPost("accounts/login"' not in recovery
    assert source.count('apiPost("accounts/login"') == 1


@pytest.mark.parametrize("script", SCRIPTS, ids=("companion", "model-routes", "desk", "mri", "music"))
def test_wave_1b_scripts_use_no_html_injection_sinks(script):
    source = script.read_text(encoding="utf-8")
    assert not re.search(
        r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|srcdoc|createContextualFragment|setHTMLUnsafe|parseHTMLUnsafe)\b"
        r"|\bdocument\s*\.\s*write(?:ln)?\s*\(",
        source,
    )
