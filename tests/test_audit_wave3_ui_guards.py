"""Wave 3 regression tests for truthful MRI empty state, auth guards, and Iris III dark-mode parity."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from astrbot.api.web import PluginRequest, bind_request_context
from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import DeskMriApiMixin
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi


ROOT = Path(__file__).resolve().parents[1]
IRIS3_CSS = ROOT / "data" / "plugins" / "astrbot_plugin_cat_companion" / "views" / "companion" / "iris3.css"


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


def test_iris3_css_canvas_backdrop_and_dark_mode_dock_parity():
    css = IRIS3_CSS.read_text(encoding="utf-8")
    assert ".mri-camera-controls" in css
    cam_block = css.split(".mri-camera-controls {", 1)[1].split("}", 1)[0]
    assert "backdrop-filter: none" in cam_block
    assert "blur(" not in cam_block

    tooltip_block = css.split(".star-tooltip {", 1)[1].split("}", 1)[0]
    assert "backdrop-filter: none" in tooltip_block

    dock_match = re.search(
        r"@media\s*\(max-width:\s*1080px\)\s*and\s*\(min-width:\s*681px\)\s*\{([\s\S]*?)\n\}",
        css,
    )
    assert dock_match is not None
    dock_css = dock_match.group(1)
    assert ':root[data-theme="dark"] .workspace' in dock_css
    assert ':root[data-theme="dark"] .workspace-nav' in dock_css
    assert ':root[data-theme="dark"] .overview-heartbeat' in css
