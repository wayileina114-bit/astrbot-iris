from __future__ import annotations

import ast
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
from starlette.requests import Request

from astrbot.dashboard.api.auth import require_dashboard_user, require_scope
from astrbot.dashboard.api.plugins import require_plugin_view_token
from astrbot.dashboard.plugin_page_auth import (
    PLUGIN_PAGE_ASSET_SECRET_DOMAIN,
    PLUGIN_PAGE_ASSET_TOKEN_TTL_SECONDS,
    PLUGIN_PAGE_BRIDGE_PATH,
    PLUGIN_PAGE_TOKEN_TYPE,
    PluginPageAuth,
)
from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.server import AstrBotDashboard
from astrbot.dashboard.services.auth_service import DASHBOARD_JWT_COOKIE_NAME
from astrbot.dashboard.services.plugin_page_service import PluginPageService

REPO_ROOT = Path(__file__).resolve().parents[1]
MAIN_SECRET = "super-secret-dashboard-signing-key-for-tests"


def _make_request(
    *,
    path: str = "/api/v1/system/status",
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    path_params: dict[str, str] | None = None,
    jwt_secret: str = MAIN_SECRET,
) -> Request:
    raw_headers: list[tuple[bytes, bytes]] = []
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))
    if cookies:
        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        raw_headers.append((b"cookie", cookie_header.encode("latin-1")))

    app_state = SimpleNamespace(
        jwt_secret=jwt_secret,
        db=SimpleNamespace(
            get_active_api_key_by_hash=AsyncMock(return_value=None),
            touch_api_key=AsyncMock(),
        ),
    )
    app = SimpleNamespace(state=app_state)
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": raw_headers,
        "path_params": path_params or {},
        "app": app,
    }
    return Request(scope)


def _issue_admin_jwt(
    *,
    username: str = "admin",
    secret: str = MAIN_SECRET,
    expired: bool = False,
) -> str:
    now = datetime.now(timezone.utc)
    delta = timedelta(minutes=-5) if expired else timedelta(hours=1)
    return jwt.encode(
        {"username": username, "iat": now - timedelta(hours=2), "exp": now + delta},
        secret,
        algorithm="HS256",
    )


def _issue_asset_token(
    *,
    username: str = "admin",
    plugin_name: str = "demo_plugin",
    view_name: str = "panel",
    secret: str = MAIN_SECRET,
) -> str:
    service = PluginPageService(plugin_manager=SimpleNamespace())
    token = service.issue_plugin_page_asset_token(
        plugin_name=plugin_name,
        view_name=view_name,
        jwt_secret=secret,
        username=username,
        locale="zh-CN",
    )
    assert isinstance(token, str) and token
    return token


def test_asset_token_uses_domain_separated_derived_key_and_short_ttl():
    derived = PluginPageAuth.derive_asset_secret(MAIN_SECRET)
    expected = hmac.new(
        MAIN_SECRET.encode("utf-8"),
        PLUGIN_PAGE_ASSET_SECRET_DOMAIN,
        hashlib.sha256,
    ).hexdigest()
    assert derived == expected
    assert derived != MAIN_SECRET

    assert 0 < PLUGIN_PAGE_ASSET_TOKEN_TTL_SECONDS <= 12 * 60 * 60

    token = _issue_asset_token()
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(token, MAIN_SECRET, algorithms=["HS256"])

    payload = PluginPageAuth.decode_asset_token(token, MAIN_SECRET)
    assert payload["token_type"] == PLUGIN_PAGE_TOKEN_TYPE
    assert payload["plugin_name"] == "demo_plugin"
    assert payload["page_name"] == "panel"
    assert payload["username"] == "admin"
    ttl = int(payload["exp"]) - int(payload["iat"])
    assert ttl == PLUGIN_PAGE_ASSET_TOKEN_TTL_SECONDS

    # Non-asset payload signed with derived key must also fail decode_asset_token.
    wrong_type = jwt.encode(
        {"username": "admin", "token_type": "session"},
        derived,
        algorithm="HS256",
    )
    with pytest.raises(jwt.InvalidTokenError):
        PluginPageAuth.decode_asset_token(wrong_type, MAIN_SECRET)

    # Admin token signed with main secret must fail decode_asset_token.
    admin_token = _issue_admin_jwt()
    with pytest.raises(jwt.InvalidSignatureError):
        PluginPageAuth.decode_asset_token(admin_token, MAIN_SECRET)


@pytest.mark.asyncio
async def test_api_v1_auth_blocks_asset_tokens_and_allows_admin_jwt():
    asset_token = _issue_asset_token()
    forged_main_signed_asset = jwt.encode(
        {
            "username": "admin",
            "token_type": PLUGIN_PAGE_TOKEN_TYPE,
            "plugin_name": "demo_plugin",
            "page_name": "panel",
            "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        MAIN_SECRET,
        algorithm="HS256",
    )
    admin_token = _issue_admin_jwt()

    for bad_token in (asset_token, forged_main_signed_asset):
        for req in (
            _make_request(headers={"Authorization": f"Bearer {bad_token}"}),
            _make_request(cookies={DASHBOARD_JWT_COOKIE_NAME: bad_token}),
        ):
            with pytest.raises(ApiError) as exc_info:
                await require_dashboard_user(req)
            assert exc_info.value.status_code in (401, 403)

            with pytest.raises(ApiError) as scope_exc:
                await require_scope(req, "system")
            assert scope_exc.value.status_code in (401, 403)

    # Normal admin JWT continues to work identically.
    admin_bearer_req = _make_request(
        headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert await require_dashboard_user(admin_bearer_req) == "admin"
    ctx = await require_scope(admin_bearer_req, "system")
    assert ctx.username == "admin"
    assert ctx.via == "jwt"

    admin_cookie_req = _make_request(cookies={DASHBOARD_JWT_COOKIE_NAME: admin_token})
    assert await require_dashboard_user(admin_cookie_req) == "admin"
    ctx_cookie = await require_scope(admin_cookie_req, "plugin")
    assert ctx_cookie.username == "admin"


@pytest.mark.asyncio
async def test_plugin_view_token_dependency_enforces_derived_key_and_scope():
    asset_token = _issue_asset_token(plugin_name="demo_plugin", view_name="panel")
    ok_req = _make_request(
        path="/api/v1/plugins/demo_plugin/views/panel/_t/tok/",
        path_params={
            "plugin_id": "demo_plugin",
            "view_name": "panel",
            "token": asset_token,
        },
    )
    assert await require_plugin_view_token(ok_req) == "admin"

    # Admin JWT cannot be used as a view path token.
    admin_req = _make_request(
        path="/api/v1/plugins/demo_plugin/views/panel/_t/tok/",
        path_params={
            "plugin_id": "demo_plugin",
            "view_name": "panel",
            "token": _issue_admin_jwt(),
        },
    )
    with pytest.raises(ApiError) as exc_info:
        await require_plugin_view_token(admin_req)
    assert exc_info.value.status_code == 401

    # Mismatched plugin/view scope is rejected.
    wrong_scope_req = _make_request(
        path="/api/v1/plugins/other/views/panel/_t/tok/",
        path_params={
            "plugin_id": "other",
            "view_name": "panel",
            "token": asset_token,
        },
    )
    with pytest.raises(ApiError) as wrong_exc:
        await require_plugin_view_token(wrong_scope_req)
    assert wrong_exc.value.status_code == 401


def test_server_validate_dashboard_token_isolates_asset_tokens():
    dashboard = object.__new__(AstrBotDashboard)
    dashboard.config = {"dashboard": {"jwt_secret": MAIN_SECRET}}

    asset_token = _issue_asset_token()
    admin_token = _issue_admin_jwt()
    expired_admin_token = _issue_admin_jwt(expired=True)
    forged_main_signed_asset = jwt.encode(
        {
            "username": "admin",
            "token_type": PLUGIN_PAGE_TOKEN_TYPE,
            "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        MAIN_SECRET,
        algorithm="HS256",
    )

    payload, err = dashboard._validate_dashboard_token(
        asset_token, PLUGIN_PAGE_BRIDGE_PATH
    )
    assert payload is not None and err == ""

    payload, err = dashboard._validate_dashboard_token(asset_token, "/api/plugin/get")
    assert payload is None and err == "Token 无效"

    payload, err = dashboard._validate_dashboard_token(
        forged_main_signed_asset, PLUGIN_PAGE_BRIDGE_PATH
    )
    assert payload is None and err == "Token 无效"

    payload, err = dashboard._validate_dashboard_token(admin_token, "/api/plugin/get")
    assert payload is not None and err == ""

    payload, err = dashboard._validate_dashboard_token(
        expired_admin_token, PLUGIN_PAGE_BRIDGE_PATH
    )
    assert payload is None and err == "Token 过期"

    dashboard.config["dashboard"]["jwt_secret"] = MAIN_SECRET + "-rotated"
    for token, path in (
        (admin_token, "/api/plugin/get"),
        (asset_token, PLUGIN_PAGE_BRIDGE_PATH),
    ):
        payload, err = dashboard._validate_dashboard_token(token, path)
        assert payload is None and err == "Token 无效"


def test_security_headers_remove_wildcard_cors_and_keep_launcher_frame_ancestors(
    monkeypatch,
):
    monkeypatch.delenv("ASTRBOT_LAUNCHER", raising=False)
    monkeypatch.delenv("ASTRBOT_LAUNCHER_FRAME_ANCESTORS", raising=False)
    default_headers = PluginPageService.build_security_headers()
    assert "Access-Control-Allow-Origin" not in default_headers
    assert default_headers["X-Frame-Options"] == "SAMEORIGIN"
    assert default_headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert "frame-ancestors 'self'" in default_headers["Content-Security-Policy"]

    for value in ("1", "true"):
        monkeypatch.setenv("ASTRBOT_LAUNCHER", value)
        launcher_headers = PluginPageService.build_security_headers(
            request_url="http://localhost:18008/api/plugin/page/page.html"
        )
        assert "Access-Control-Allow-Origin" not in launcher_headers
        assert "X-Frame-Options" not in launcher_headers
        assert launcher_headers["Cross-Origin-Resource-Policy"] == "same-origin"
        asset_headers = PluginPageService.build_security_headers(asset=True)
        assert asset_headers["Access-Control-Allow-Origin"] == "null"
        assert asset_headers["Cross-Origin-Resource-Policy"] == "cross-origin"
        csp = launcher_headers["Content-Security-Policy"]
        assert "tauri://localhost" in csp
        assert "http://127.0.0.1:18008" in csp
        assert "http://localhost:18008" in csp
        assert ":*" not in csp
        assert "https://localhost:18008" not in csp

    monkeypatch.setenv(
        "ASTRBOT_LAUNCHER_FRAME_ANCESTORS",
        "http://192.168.1.10:8080, https://iris.example.com *;bad 'none'",
    )
    custom_headers = PluginPageService.build_security_headers()
    custom_csp = custom_headers["Content-Security-Policy"]
    frame_ancestors_dir = custom_csp.split(";", 1)[0]
    assert "http://192.168.1.10:8080" in frame_ancestors_dir
    assert "https://iris.example.com" in frame_ancestors_dir
    assert " *;bad" not in frame_ancestors_dir
    assert "'none'" not in frame_ancestors_dir
    assert "object-src 'none'" in custom_csp


def test_bridge_v2_and_routing_fallback_and_cat_companion_read_guards():
    bridge_js = (REPO_ROOT / "astrbot/dashboard/plugin_page_bridge.js").read_text(
        encoding="utf-8"
    )
    assert "forwardHostShortcut(shortcut)" in bridge_js
    assert "onHostCapabilities(cb)" in bridge_js

    bridge_ts = (REPO_ROOT / "companion-ui/src/shared/bridge.ts").read_text(
        encoding="utf-8"
    )
    assert ", '*'" not in bridge_ts
    assert "isAllowedHostOrigin(event.origin)" in bridge_ts

    routing_vue = (REPO_ROOT / "companion-ui/src/routing/RoutingApp.vue").read_text(
        encoding="utf-8"
    )
    assert "bridgeError" in routing_vue
    assert "connectBridge" in routing_vue
    assert 'role="alert"' in routing_vue

    plugin_main = (
        REPO_ROOT / "data/plugins/astrbot_plugin_cat_companion/main.py"
    ).read_text(encoding="utf-8")
    lines = plugin_main.splitlines()
    tree = ast.parse(plugin_main)
    target_handlers = {
        "memory_diaries",
        "memory_diary_detail",
        "meme_libraries",
        "meme_job_status",
    }
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name in target_handlers:
            found.add(node.name)
            src = "\n".join(lines[node.lineno - 1 : node.end_lineno])
            assert "if not request.username:" in src, node.name
            assert "Cache-Control" in src and "no-store" in src, node.name
    assert found == target_handlers
