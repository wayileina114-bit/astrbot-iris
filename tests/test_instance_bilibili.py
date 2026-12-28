"""End-to-end login and parser regressions with local fixtures and fake HTTP."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from astrbot.core import bilibili_account
from astrbot.core.external_parser import cookies, login
from astrbot.core.external_parser.bilibili import BilibiliError, BilibiliProtocol
from astrbot.core.external_parser.failures import failure_message, media_error_code
from astrbot.core.external_parser.service import HostParser
from astrbot.core.source_images import ResourceSizeError

try:
    from data.plugins.astrbot_plugin_listen_music.core import accounts, bilibili

    _HAS_LISTEN_MUSIC = True
except ModuleNotFoundError:
    accounts = None  # type: ignore[assignment]
    bilibili = None  # type: ignore[assignment]
    _HAS_LISTEN_MUSIC = False

_REQUIRE_LISTEN_MUSIC = pytest.mark.skipif(
    not _HAS_LISTEN_MUSIC,
    reason="requires optional plugin astrbot_plugin_listen_music",
)


@pytest.fixture
def instance(tmp_path, monkeypatch):
    monkeypatch.setattr(cookies, "get_astrbot_plugin_data_path", lambda: str(tmp_path))
    return SimpleNamespace(
        sources=SimpleNamespace(external_source_policies={}, _scope=lambda _: "scope"),
        companion_actions=SimpleNamespace(),
        companion_images=SimpleNamespace(release_client=AsyncMock()),
        companion_hooks=SimpleNamespace(active=True),
        companion_configuration={
            "parser": {
                "parsers_template": [{"__template_key": "bilibili", "use_proxy": False}]
            }
        },
    )


def music_service(context, poll=None):
    return accounts.AccountService(
        cookies.ParserCookies.for_context(context).account,
        accounts.BilibiliAuthenticator(
            start=AsyncMock(
                return_value=accounts.QrLoginStart(
                    "https://example.invalid/qr", object()
                )
            ),
            poll=poll
            or AsyncMock(
                return_value=accounts.QrLoginPoll(
                    "confirmed", cookies={"SESSDATA": "music"}
                )
            ),
        ),
    )


@_REQUIRE_LISTEN_MUSIC
@pytest.mark.asyncio
async def test_shared_account_both_directions_logout_and_reload(
    instance, tmp_path, monkeypatch
):
    path = tmp_path / "astrbot_plugin_listen_music" / "accounts.json"
    path.parent.mkdir()
    original = {
        "version": 1,
        "bilibili": {
            "cookies": {"SESSDATA": "old", "ac_time_value": "refresh"},
            "profile": {"display_name": "old name"},
            "saved_at": 1,
        },
    }
    path.write_text(json.dumps(original), encoding="utf-8")
    parser = HostParser(instance)
    music = music_service(instance)
    settings = instance.companion_configuration["parser"]
    seen = []

    async def api(req):
        seen.append(req.headers.get("cookie"))
        return httpx.Response(200, json={"code": 0})

    parser._transport = httpx.MockTransport(api)

    async def read():
        _, protocol, _, _ = await parser._route(settings, "bilibili")
        await protocol._json("/x/web-interface/nav", {})
        return protocol.credentials

    try:
        first = await read()
        assert seen == ["SESSDATA=old"]
        assert not first.header("https://example.invalid")
        assert not first.header("http://api.bilibili.com")
        assert "old" not in repr(first)
        assert json.loads(path.read_bytes()) == original

        await music.start_login("owner")
        await music._sessions[music._active_session_id].task
        second = await read()
        assert seen[-1] == "SESSDATA=music"
        assert first.fingerprint != second.fingerprint
        assert len(parser._protocols) == 1

        event = MagicMock()
        event.send = AsyncMock(return_value={"message_id": "1"})
        monkeypatch.setattr(parser.login, "_authorized", AsyncMock(return_value=True))
        monkeypatch.setattr(parser.login, "_current", lambda *_: True)
        monkeypatch.setattr(
            login,
            "asyncio",
            SimpleNamespace(sleep=AsyncMock(), to_thread=asyncio.to_thread),
        )
        monkeypatch.setattr(
            login,
            "login_request",
            AsyncMock(
                side_effect=[
                    login.LoginReply(
                        {
                            "qrcode_key": "key",
                            "url": "https://passport.bilibili.com/login",
                        },
                        (),
                    ),
                    login.LoginReply({"code": 0}, ("SESSDATA=parser; Secure",)),
                ]
            ),
        )
        assert await parser.login._run(event, object(), settings, {}) == {
            "state": "saved"
        }
        assert music.cookies() == {"SESSDATA": "parser"}
        assert (await music.status_payload())["account"] == {
            "state": "connected",
            "display_name": None,
        }
        assert "SESSDATA" not in str(event.send.await_args_list)
        assert "SESSDATA" not in json.dumps(await music.status_payload())
        assert not (
            tmp_path / "astrbot_plugin_parser/cookies/bilibili_credential.json"
        ).exists()

        other = music_service(SimpleNamespace())
        await other.restore_credentials()
        assert other.cookies() == music.cookies()
        expected = await parser.cookies.bilibili_version()
        await music.logout()
        assert not await parser.cookies.save_bilibili(
            {"SESSDATA": "stale"}, expected=expected, guard=lambda: True
        )
        assert not (await read()).entries
        assert seen[-1] is None
        assert not music.has_credentials()
        assert await other.request_cookies() == {}
        assert (await other.status_payload())["account"]["state"] == "anonymous"
        assert not list(tmp_path.rglob("*.tmp"))
    finally:
        await music.aclose()
        await parser.close()


@_REQUIRE_LISTEN_MUSIC
@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["json", "text", "config"])
async def test_legacy_session_never_returns_after_logout(instance, tmp_path, source):
    root = tmp_path / "astrbot_plugin_parser/cookies"
    root.mkdir(parents=True)
    if source == "json":
        (root / "bilibili_credential.json").write_text('{"sessdata":"legacy"}')
    elif source == "text":
        (root / "bilibili_cookies.txt").write_text("SESSDATA=legacy")
    else:
        instance.companion_configuration["parser"]["parsers_template"][0]["cookies"] = (
            "SESSDATA=legacy"
        )
    music = music_service(instance)
    await music.restore_credentials()
    assert music.cookies()["SESSDATA"] == "legacy"
    await music.logout()
    # Restart with both the old parser credential and original configuration still present.
    owner = cookies.ParserCookies.for_context(
        SimpleNamespace(companion_configuration=instance.companion_configuration)
    )
    assert not (await owner.snapshot("bilibili", "SESSDATA=legacy")).entries


@_REQUIRE_LISTEN_MUSIC
@pytest.mark.asyncio
async def test_music_qr_cannot_replace_a_more_recent_chat_login(instance):
    owner = cookies.ParserCookies.for_context(instance)
    resume = asyncio.Event()

    async def delayed_poll(_):
        await resume.wait()
        return accounts.QrLoginPoll("confirmed", cookies={"SESSDATA": "stale"})

    music = music_service(instance, delayed_poll)
    await music.start_login("admin")
    pending = music._sessions[music._active_session_id]
    assert await owner.save_bilibili(
        {"SESSDATA": "new"}, expected=None, guard=lambda: True
    )
    resume.set()
    await pending.task
    assert pending.state == "cancelled"
    assert music.cookies() == {"SESSDATA": "new"}


@_REQUIRE_LISTEN_MUSIC
@pytest.mark.asyncio
async def test_access_change_and_disk_failure_keep_the_previous_account(
    instance, tmp_path, monkeypatch
):
    owner = cookies.ParserCookies.for_context(instance)
    assert await owner.save_bilibili(
        {"SESSDATA": "kept"}, expected=None, guard=lambda: True
    )
    version = await owner.bilibili_version()
    guard = iter((True, False))
    assert not await owner.save_bilibili(
        {"SESSDATA": "drop"}, expected=version, guard=lambda: next(guard)
    )

    def denied(*args):
        raise PermissionError()

    monkeypatch.setattr(bilibili_account.os, "replace", denied)
    with pytest.raises(bilibili_account.CredentialStoreError):
        await owner.save_bilibili(
            {"SESSDATA": "drop"}, expected=version, guard=lambda: True
        )
    assert music_service(instance).cookies() == {"SESSDATA": "kept"}
    assert not list(tmp_path.rglob("*.tmp"))


@_REQUIRE_LISTEN_MUSIC
@pytest.mark.asyncio
async def test_corrupt_file_does_not_resurrect_parser_session(instance):
    owner = cookies.ParserCookies.for_context(instance)
    owner.account.path.parent.mkdir()
    owner.account.path.write_bytes(b"bad credential data")
    with pytest.raises(ValueError, match="bilibili_account_unavailable"):
        await owner.snapshot("bilibili", "SESSDATA=legacy")
    status = await music_service(instance).status_payload()
    assert status["storage"]["state"] == "error"
    assert status["account"]["state"] == "anonymous"


@_REQUIRE_LISTEN_MUSIC
@pytest.mark.asyncio
async def test_shared_cookie_scope_omits_cdn_and_refresh_token():
    session = MagicMock()
    response = MagicMock(status=200, cookies={})
    response.text = AsyncMock(return_value='{"code":0,"data":{}}')
    session.get.return_value.__aenter__.return_value = response
    client = bilibili.BilibiliClient(
        session,
        credentials_getter=lambda: {"SESSDATA": "login", "ac_time_value": "refresh"},
    )
    await client._request_json("https://api.bilibili.com/x/web-interface/nav")
    assert session.get.call_args.kwargs["headers"]["Cookie"] == "SESSDATA=login"
    async with bilibili.safe_bilibili_get(
        session,
        "https://audio.bilivideo.com/audio",
        headers={"Cookie": "SESSDATA=login"},
    ):
        assert "Cookie" not in session.get.call_args.kwargs["headers"]
    assert "Cookie" not in await client.stream_headers("BV1YJwWzyEM1")


def episode():
    return {
        "source_id": "bilibili:ep123:456",
        "payload": {
            "site": "bilibili",
            "author": {"name": "studio", "user_id": "42"},
            "url": "https://www.bilibili.com/bangumi/play/ep123",
            "text": "sample",
            "selection": {"episode_id": 123, "cid": 456},
            "duration": 1451.116,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "code", "hint"),
    [
        ({"code": -101}, "bilibili_api_code_-101", "登录"),
        ({"code": -1234}, "bilibili_api_code_-1234", "-1234"),
        (
            {"code": 0, "result": {"video_info": None}},
            "bilibili_episode_missing_playback",
            "播放信息",
        ),
        (
            {
                "code": 0,
                "result": {"video_info": {"is_preview": 1, "timelength": 1451241}},
            },
            "bilibili_preview_only",
            "试看",
        ),
        (
            {"code": 0, "result": {"video_info": {"is_drm": True}}},
            "bilibili_drm_protected",
            "DRM",
        ),
        ({"code": 0, "result": {"drm_tech_type": 2}}, "bilibili_drm_protected", "DRM"),
        (
            {"code": 0, "result": {"video_info": {}}},
            "bilibili_duration_unavailable",
            "时长",
        ),
        (
            {"code": 0, "result": {"video_info": {"timelength": 90000}}},
            "bilibili_episode_incomplete",
            "短于正片",
        ),
        (
            {"code": 0, "result": {"video_info": {"timelength": 1451241}}},
            "bilibili_streams_unavailable",
            "播放流",
        ),
    ],
)
async def test_bangumi_guards_and_public_reasons(reply, code, hint):
    protocol = BilibiliProtocol(None)
    protocol._json = AsyncMock(
        return_value={**reply, "message": "private upstream details"}
    )
    with pytest.raises(BilibiliError) as raised:
        await protocol.streams(
            episode(), quality=127, codecs=["AVC"], block_pcdn=True, max_duration=None
        )
    assert media_error_code(raised.value) == code
    message = failure_message("media_unavailable", code)
    assert hint in message and "private" not in message


@pytest.mark.asyncio
async def test_exact_member_preview_through_delivery_tool_and_auto_notice(instance):
    parser = HostParser(instance)
    event = MagicMock(unified_msg_origin="test:chat")
    event.get_extra.side_effect = {"_parser_automatic_owner": parser}.get
    prepared = SimpleNamespace(current_id="m1", domain="test", sources=[])
    parser._authorized = AsyncMock(return_value=prepared)
    settings = instance.companion_configuration["parser"]
    parser._settings = lambda _: settings
    video = episode()
    post = video["payload"]
    post["membership_required"] = True
    view = {"sources": [{"source_id": video["source_id"], "revision": 1}]}
    parser.bilibili_media.prepare = AsyncMock(
        side_effect=BilibiliError("bilibili_member_preview")
    )
    parser._send_chain = AsyncMock(return_value={"state": "acknowledged"})

    async def deliver(*_):
        return await parser._deliver_parts(
            event,
            view,
            [post],
            settings,
            "",
            [(video["source_id"], None, {"kind": "bilibili_video"})],
            0,
            None,
            None,
        )

    parser._deliver = deliver
    try:
        result = await parser.parse_and_send(event, post["url"])
        assert result["state"] == "unavailable"
        assert result["reason"] == "media_unavailable"
        assert result["error_code"] == "bilibili_member_preview"
        assert "会员" in result["message"] and "试看" in result["message"]
        parser._send_chain.assert_not_awaited()
        await parser._failure_notice(
            event, post["url"], reason=result["reason"], error_code=result["error_code"]
        )
        notice = parser._send_chain.await_args.args[2].chain[0].text
        assert notice == result["message"]
        # A cached metadata result must not be downloaded with another account.
        parser.bilibili_media.prepare.reset_mock()
        view["_credential_fingerprints"] = {"bilibili": "another-snapshot"}
        changed = await parser.parse_and_send(event, post["url"])
        assert changed["error_code"] == "bilibili_account_changed"
        assert "another-snapshot" not in json.dumps(changed)
        parser.bilibili_media.prepare.assert_not_awaited()
        settings["show_download_fail_tip"] = False
        assert (
            await parser._failure_notice(
                event,
                post["url"],
                reason=result["reason"],
                error_code=result["error_code"],
            )
            is None
        )
        parser._send_chain.assert_awaited_once()
    finally:
        await parser.close()


@pytest.mark.asyncio
async def test_member_badge_does_not_override_real_playback_rights():
    protocol = BilibiliProtocol(None)
    metadata = {
        "code": 0,
        "result": {
            "title": "test",
            "episodes": [{"id": 123, "cid": 456, "duration": 1451116, "badge": "会员"}],
        },
    }
    playback = {
        "code": 0,
        "timelength": 1451241,
        "is_preview": 0,
        "quality": 32,
        "durl": [{"url": "https://test.bilivideo.com/v.mp4", "size": 1}],
    }
    protocol._json = AsyncMock(
        side_effect=[
            metadata,
            {"code": 0, "result": {"video_info": {**playback, "is_preview": 1}}},
            {"code": 0, "result": {"video_info": playback}},
        ]
    )
    video = await protocol.bangumi("ep123")
    with pytest.raises(BilibiliError, match="bilibili_member_preview"):
        await protocol.streams(
            video, quality=127, codecs=["AVC"], block_pcdn=True, max_duration=None
        )
    result = await protocol.streams(
        video, quality=127, codecs=["AVC"], block_pcdn=True, max_duration=None
    )
    assert result.parts and result.quality == 32


@pytest.mark.asyncio
async def test_guest_and_account_preview_have_separate_explanations():
    protocol = BilibiliProtocol(None, credentials=cookies.CookieSnapshot("guest"))
    protocol._json = AsyncMock(
        return_value={"code": 0, "result": {"video_info": {"is_preview": 1}}}
    )
    video = episode()
    video["payload"]["membership_required"] = True
    with pytest.raises(BilibiliError) as exc:
        await protocol.streams(
            video, quality=127, codecs=["AVC"], block_pcdn=True, max_duration=None
        )
    code = media_error_code(exc.value)
    assert "未登录" in failure_message("media_unavailable", code)
    assert "未登录" not in failure_message(
        "media_unavailable", "bilibili_member_preview"
    )


@_REQUIRE_LISTEN_MUSIC
@pytest.mark.asyncio
async def test_windows_replace_race_accepts_only_identical_complete_payload(
    instance, monkeypatch
):
    owner = cookies.ParserCookies.for_context(instance)

    def already_committed(temp, dest):
        dest.write_bytes(temp.read_bytes())
        raise PermissionError()

    monkeypatch.setattr(bilibili_account.os, "replace", already_committed)
    assert await owner.save_bilibili(
        {"SESSDATA": "verified"}, expected=None, guard=lambda: True
    )
    assert music_service(instance).cookies() == {"SESSDATA": "verified"}
    assert not list(owner.account.path.parent.glob("*.tmp"))


@pytest.mark.parametrize(
    ("error", "hint"),
    [
        (ResourceSizeError("private"), "大小"),
        (ValueError("Original resource transfer deadline expired"), "超时"),
        (httpx.ReadTimeout("private"), "超时"),
        (ValueError("Local media decoder did not complete"), "合并"),
        (ValueError("Original parser video exceeds configured duration"), "时长"),
        (ValueError("https://example.invalid/?private"), "完整媒体"),
    ],
)
def test_public_failures_omit_upstream_details(error, hint):
    code = media_error_code(error)
    text = failure_message("media_unavailable", code)
    assert hint in text
    assert "private" not in code + text
