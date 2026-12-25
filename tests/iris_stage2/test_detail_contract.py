"""R1 / D01 + D02: Real production detail-contract tests (clicking n1 never returns n2; honest remote state)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from starlette.requests import Request

from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.dashboard.api.plugins import PluginRequest, bind_request_context
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

PERSONA = "iris-stage2-cat"
NOW = datetime(2026, 12, 16, 14, 0, 0, tzinfo=timezone.utc).timestamp()


def make_real_page_api(tmp_path: Path, monkeypatch, *, now_ts: float = NOW):
    """Assemble the real CompanionPageApi + SoulService backed by isolated tmp_path storage."""
    soul = SoulService(store=SoulStateStore(tmp_path / "soul_stage2.db"))
    monkeypatch.setattr(
        desk_mri_api,
        "_clock",
        lambda: {"tod": "day", "local_time": "22:00", "timezone": "Asia/Shanghai", "timestamp": now_ts},
    )
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    companion = SimpleNamespace(persona_id=PERSONA, telemetry=None)
    hooks = SimpleNamespace(active=True)
    plugin = SimpleNamespace(
        context=SimpleNamespace(
            companion=companion,
            companion_soul=soul,
            companion_hooks=hooks,
            companion_configuration={"identity": {"owner_ids": ["owner-1"]}},
        ),
        services=SimpleNamespace(hooks=hooks),
    )
    api = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(api, "_life_overview", AsyncMock(return_value={"entries": []}))
    return api, soul


async def call_real_page(
    handler,
    body: dict | None = None,
    *,
    query: dict[str, str] | None = None,
    username: str | None = "owner",
):
    """Invoke a real CompanionPageApi route handler via real Starlette Request + PluginRequest."""
    qs = urlencode(query or {}).encode("utf-8")
    scope = {
        "type": "http",
        "method": "GET" if body is None else "POST",
        "path": "/astrbot_plugin_cat_companion/page/experience/detail",
        "query_string": qs,
        "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
    }
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    receive = AsyncMock(return_value={"type": "http.request", "body": raw, "more_body": False})
    req = PluginRequest(Request(scope, receive), username=username, plugin_name="cat_companion")
    with bind_request_context(req):
        response = await handler()
    return response.status_code, json.loads(response.body)


@pytest.mark.asyncio
async def test_click_one_never_returns_two(tmp_path: Path, monkeypatch):
    """D01: Saving two unrelated notes n1, n2 and requesting n1 MUST NOT return n2 or leak n2's marker."""
    page, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        st1, r1 = await call_real_page(
            page.page_desk_drop,
            body={"kind": "note", "title": "Note One", "text": "MARKER_N1_ALPHA"},
        )
        assert st1 in (200, 201) and r1.get("ok") is True
        n1_id = r1["item"]["id"]

        st2, r2 = await call_real_page(
            page.page_desk_drop,
            body={"kind": "note", "title": "Note Two", "text": "MARKER_N2_SECRET_OTHER"},
        )
        assert st2 in (200, 201) and r2.get("ok") is True
        n2_id = r2["item"]["id"]
        assert n1_id != n2_id

        # 1. Legacy frontend query `{kind: "desk", id: n1_id}` MUST map unambiguously to n1, NEVER return n1+n2
        st_legacy, data_legacy = await call_real_page(
            page.page_experience_detail,
            query={"kind": "desk", "id": n1_id},
        )
        assert st_legacy == 200 and data_legacy["ok"] is True
        assert [v["id"] for v in data_legacy["versions"]] == [n1_id]
        assert "MARKER_N2_SECRET_OTHER" not in json.dumps(data_legacy, ensure_ascii=False)

        # 2. Canonical item_id query returns ONLY n1
        st_canon, data_canon = await call_real_page(
            page.page_experience_detail,
            query={"item_id": n1_id},
        )
        assert st_canon == 200 and data_canon["ok"] is True
        assert [v["id"] for v in data_canon["versions"]] == [n1_id]
        assert "MARKER_N2_SECRET_OTHER" not in json.dumps(data_canon, ensure_ascii=False)
        assert data_canon["match_state"] == "matched"

        # 3. Missing identifier MUST fail closed with 400 (never silently widen to full dump)
        st_empty, data_empty = await call_real_page(
            page.page_experience_detail,
            query={},
        )
        assert st_empty == 400
        assert data_empty.get("ok") is False
        assert data_empty.get("error") == "missing_identifier"
        assert "MARKER_N2_SECRET_OTHER" not in json.dumps(data_empty, ensure_ascii=False)

        # 4. Conflicting identifiers (`item_id` != `id`) MUST fail closed with 400
        st_conflict, data_conflict = await call_real_page(
            page.page_experience_detail,
            query={"item_id": n1_id, "id": n2_id},
        )
        assert st_conflict == 400
        assert data_conflict.get("ok") is False
        assert data_conflict.get("error") == "conflicting_identifiers"

        # 5. Unknown/unmatched item_id MUST NOT return n1 or n2 and MUST NOT report matched
        st_miss, data_miss = await call_real_page(
            page.page_experience_detail,
            query={"item_id": "nonexistent-id-9999"},
        )
        assert st_miss == 200
        assert data_miss["versions"] == []
        assert data_miss["match_state"] == "not_found"
        assert data_miss["detail"]["state"] == "not_found"
        assert "MARKER_N1_ALPHA" not in json.dumps(data_miss, ensure_ascii=False)
        assert "MARKER_N2_SECRET_OTHER" not in json.dumps(data_miss, ensure_ascii=False)
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_detail_reflects_backend_change_and_honest_badges(tmp_path: Path, monkeypatch):
    """D02: Remote second version B under same experience_key produces distinct origin/changes/current_state
    without fabricating selection badges."""
    page, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        exp_key = "exp-sketch-d02"
        st1, r1 = await call_real_page(
            page.page_desk_drop,
            body={"kind": "note", "title": "Sketch V1", "text": "PREVIEW_A_ORIGINAL", "experience_key": exp_key},
        )
        assert st1 in (200, 201)
        n1_id = r1["item"]["id"]

        # Advance clock slightly and drop V2 on backend with remote-only marker B
        monkeypatch.setattr(
            desk_mri_api,
            "_clock",
            lambda: {"tod": "day", "local_time": "22:05", "timezone": "Asia/Shanghai", "timestamp": NOW + 300},
        )
        st2, r2 = await call_real_page(
            page.page_desk_drop,
            body={"kind": "note", "title": "Sketch V2", "text": "REMOTE_B_UPDATED_CONTENT", "experience_key": exp_key},
        )
        assert st2 in (200, 201)
        n2_id = r2["item"]["id"]

        st_det, det = await call_real_page(
            page.page_experience_detail,
            query={"experience_key": exp_key},
        )
        assert st_det == 200 and det["ok"] is True
        assert det["match_state"] == "matched"
        assert [v["id"] for v in det["versions"]] == [n1_id, n2_id]
        assert det["detail"]["state"] == "matched"
        assert det["detail"]["then"]["text"] == "PREVIEW_A_ORIGINAL"
        assert det["detail"]["now"]["text"] == "REMOTE_B_UPDATED_CONTENT"
        assert len(det["timeline"]["changes"]) == 1
        # No selection badge should be fabricated when neither owner nor companion selected it
        for v in det["versions"]:
            assert v["badges"]["selected_by_owner"] is False
            assert v["badges"]["preferred_by_companion"] is False
    finally:
        await soul.close()
