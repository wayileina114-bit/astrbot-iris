"""Wave 3 regression tests for truthful MRI empty state, auth guards, and Iris III dark-mode parity."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from astrbot.api.web import PluginRequest, bind_request_context
from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import DeskMriApiMixin
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

ROOT = Path(__file__).resolve().parents[1]
COMPANION_TOKENS_CSS = ROOT / "companion-ui" / "src" / "shared" / "tokens.css"
MRI_VIEW = ROOT / "companion-ui" / "src" / "console" / "views" / "MriView.vue"


def _anon_request(path: str, method: str = "GET") -> PluginRequest:
    return PluginRequest(
        Request({"type": "http", "method": method, "path": path, "query_string": b"", "headers": []}),
        username="",
    )


@pytest.mark.asyncio
async def test_mri_snapshot_without_telemetry_never_returns_fake_baseline(tmp_path, monkeypatch):
    from astrbot.core.companion import telemetry as telemetry_mod

    monkeypatch.setattr(telemetry_mod, "_default_telemetry", None)
    monkeypatch.setattr(telemetry_mod, "get_default_telemetry", lambda *a, **kw: None)

    class _Harness(DeskMriApiMixin):
        def __init__(self):
            self.plugin = SimpleNamespace(
                context=SimpleNamespace(
                    companion=SimpleNamespace(persona_id="cat", telemetry=None),
                    companion_configuration={"identity": {"owner_ids": ["10001"]}},
                    get_config=lambda *_a, **_kw: {},
                ),
                services=SimpleNamespace(),
            )

        def _life_page_guard(self):
            return None

    harness = _Harness()
    req = PluginRequest(
        Request({"type": "http", "method": "GET", "path": "/mri", "query_string": b"", "headers": []}),
        username="owner",
    )
    with bind_request_context(req):
        snap = json.loads((await harness.page_mri_snapshot()).body)

    assert snap["source"] == "unavailable"
    assert snap["latency"] == []
    assert snap["cache_hit"] == []
    assert snap["stats"]["prefix_cache_hit"] == 0
    assert snap["stats"]["avg_assembly_ms"] == 0
    assert snap["stats"]["burst_turns_saved"] == 0
    assert snap["stats"]["total_turns"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "path", "http_method"),
    [
        ("qzone_drafts", "/astrbot_plugin_cat_companion/page/qzone/drafts", "GET"),
        ("qzone_draft_control", "/astrbot_plugin_cat_companion/page/qzone/drafts", "POST"),
        ("qzone_draft_image", "/astrbot_plugin_cat_companion/page/qzone/draft-image", "GET"),
        ("status", "/astrbot_plugin_cat_companion/page/status", "GET"),
    ],
)
async def test_cat_companion_endpoints_reject_empty_username(method_name, path, http_method):
    plugin = SimpleNamespace(context=SimpleNamespace(), services=SimpleNamespace(), tools=())
    api = CompanionPageApi(plugin)
    plugin.page_api = api
    with bind_request_context(_anon_request(path, http_method)):
        resp = await getattr(api, method_name)()
    assert resp.status_code == 401
    assert json.loads(resp.body)["state"] == "unauthenticated"


def test_companion_ui_theme_tokens_and_mri_hud_backdrop_contract():
    tokens = COMPANION_TOKENS_CSS.read_text(encoding="utf-8")
    assert '[data-theme="dark"]' in tokens
    assert '[data-theme="light"]' in tokens
    reduced_transparency = tokens.split(
        "@media (prefers-reduced-transparency: reduce)", 1
    )[1]
    assert "backdrop-filter: none !important" in reduced_transparency
    assert "-webkit-backdrop-filter: none !important" in reduced_transparency

    mri = MRI_VIEW.read_text(encoding="utf-8")
    assert ".mri-stage {" in mri
    assert ".mri-hud {" in mri
    assert ".mri-controls {" in mri
    assert ".mri-zoom-dock {" in mri
    for selector in (".mri-hud {", ".mri-controls {", ".mri-zoom-dock {"):
        block = mri.split(selector, 1)[1].split("}", 1)[0]
        assert "backdrop-filter" not in block


def test_vue_navigation_retains_responsive_theme_parity():
    tokens = COMPANION_TOKENS_CSS.read_text(encoding="utf-8")
    for theme in ("dark", "light"):
        palette = tokens.split(f'[data-theme="{theme}"] {{', 1)[1].split("}", 1)[0]
        for name in ("--bg-rail:", "--text-primary:", "--bg-hover:", "--border-subtle:"):
            assert name in palette

    shell = (MRI_VIEW.parents[1] / "App.vue").read_text(encoding="utf-8")
    topbar = shell.split(".nso-topbar {", 1)[1].split("}", 1)[0]
    assert "var(--bg-rail)" in topbar and "var(--border-subtle)" in topbar
    assert "overflow-x: auto" in shell.split(".nso-nav {", 1)[1].split("}", 1)[0]
    assert "var(--text-primary)" in shell.split(".nso-nav-btn.is-active {", 1)[1].split("}", 1)[0]
    compact = shell.split("@media (max-width: 720px)", 1)[1].split("@media print", 1)[0]
    assert ".nso-nav-label { display: none;" in compact and ".nso-topbar {" in compact
    assert "@media (max-width: 900px)" in shell
