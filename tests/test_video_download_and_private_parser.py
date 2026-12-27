"""Regression tests for video download reliability, QQ CDN proxy bypass,
local/same-source media reuse, private-chat auto-parser suppression, and
silent private-chat link-to-video recognition."""

import asyncio
import hashlib
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from astrbot.core import astr_main_agent as ama
from astrbot.core.agent.message import TextPart
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.db.po import SourceHead
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.external_parser.service import (
    SILENT_VIDEO_MAX_BYTES,
    HostParser,
)
from astrbot.core.message.components import Json, Plain, Reply, Share, Video
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_images import (
    DEFAULT_RESOURCE_TIMEOUT_SECONDS,
    DEFAULT_VIDEO_RESOURCE_TIMEOUT_SECONDS,
    ResourceSizeError,
    SourceImages,
    _same_source_media_key,
    _should_bypass_env_proxy,
    default_resource_timeout,
)
from astrbot.core.source_manager import SourceManager
from astrbot.core.source_visuals import SourceVisuals


def _make_event(
    *,
    message_id="m1",
    sender_id="10001",
    self_id="20002",
    group_id="",
    text="",
    components=None,
    platform_name="aiocqhttp",
    raw_message=None,
    persona_id="cat-persona",
):
    extras = {"_trace_persona_id": persona_id} if persona_id else {}
    msg_list = list(components if components is not None else ([Plain(text)] if text else []))
    msg_type = MessageType.GROUP_MESSAGE if group_id else MessageType.FRIEND_MESSAGE
    raw = (
        raw_message
        if raw_message is not None
        else {
            "post_type": "message",
            "message_type": "group" if group_id else "private",
            "sub_type": "normal" if group_id else "friend",
            "user_id": int(sender_id) if str(sender_id).isdigit() else sender_id,
            "self_id": int(self_id) if str(self_id).isdigit() else self_id,
            "message_id": int(message_id) if str(message_id).isdigit() else message_id,
            "time": 1700000000,
        }
    )
    msg_obj = SimpleNamespace(
        message_id=str(message_id),
        sender=SimpleNamespace(user_id=str(sender_id), nickname="Owner"),
        message=msg_list,
        timestamp=1700000000,
        raw_message=raw,
        group_id=str(group_id),
    )

    class _Ev:
        def __init__(self):
            self.message_obj = msg_obj
            self.message_str = text
            self.unified_msg_origin = (
                f"{platform_name}:{msg_type.value}:{group_id or sender_id}"
            )
            self.bot = SimpleNamespace()
            self._extras = extras
            self.call_llm_calls = []

        def get_platform_name(self):
            return platform_name

        def get_platform_id(self):
            return "default"

        def get_self_id(self):
            return str(self_id)

        def get_sender_id(self):
            return str(sender_id)

        def get_sender_name(self):
            return "Owner"

        def get_group_id(self):
            return str(group_id)

        def get_message_type(self):
            return msg_type

        def is_private_chat(self):
            return not bool(group_id)

        def get_messages(self):
            return self.message_obj.message

        def get_message_str(self):
            return self.message_str

        def get_extra(self, key=None, default=None):
            return dict(self._extras) if key is None else self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def should_call_llm(self, flag):
            self.call_llm_calls.append(flag)

    return _Ev()


def test_video_timeout_aligned_with_video_prepare_budget():
    assert DEFAULT_RESOURCE_TIMEOUT_SECONDS == 35
    assert DEFAULT_VIDEO_RESOURCE_TIMEOUT_SECONDS == 120
    assert ama.DEFAULT_VIDEO_PREPARE_TIMEOUT_SECONDS == float(
        DEFAULT_VIDEO_RESOURCE_TIMEOUT_SECONDS
    )
    assert default_resource_timeout("video") == DEFAULT_VIDEO_RESOURCE_TIMEOUT_SECONDS
    assert default_resource_timeout("image") == DEFAULT_RESOURCE_TIMEOUT_SECONDS
    assert default_resource_timeout("record") == DEFAULT_RESOURCE_TIMEOUT_SECONDS
    assert default_resource_timeout("file") == DEFAULT_RESOURCE_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_qq_cdn_bypasses_env_proxy_while_generic_hosts_keep_env_proxy(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.invalid:8080")
    monkeypatch.setenv("HTTP_PROXY", "http://env-proxy.invalid:8080")
    sources = SimpleNamespace(
        database=SimpleNamespace(get_db=lambda: nullcontext(SimpleNamespace(get=AsyncMock(return_value=None)))),
        _scope=lambda _event: "scope",
    )
    images = SourceImages(sources, root=tmp_path)
    try:
        assert images.client.trust_env is True
        assert images._direct_client.trust_env is False
        assert images._direct_client is not images.client
        assert not images._direct_client._mounts

        # Domestic QQ media CDN hosts bypass ambient proxy
        for qq_url in (
            "https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=EH123&rkey=abc",
            "https://multimedia.nt.qq.com/download?appid=1413&fileid=EH123&rkey=abc",
            "https://gchat.qpic.cn/gchatpic_new/1/2/0",
            "https://c2cpicdw.qpic.cn/offpic_new/1/2/0",
            "https://sz.ftn.qq.com/ftn_handler/abc",
            "https://r.photo.store.qq.com/psc/abc",
        ):
            assert _should_bypass_env_proxy(qq_url) is True
            assert images._client_for_url(qq_url) is images._direct_client

        # Non-QQ hosts and spoofed suffix hosts must NOT bypass proxy
        for other_url in (
            "https://example.com/video.mp4",
            "https://multimedia.nt.qq.com.cn.evil.example/video.mp4",
            "https://notqq.com.cn/video.mp4",
            "ftp://multimedia.nt.qq.com.cn/file",
            "",
        ):
            assert _should_bypass_env_proxy(other_url) is False
            assert images._client_for_url(other_url) is images.client
    finally:
        await images.close()
    assert images.client.is_closed
    assert images._direct_client.is_closed


def test_same_source_media_key_ignores_qq_rkey_but_keeps_spec():
    u1 = "https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=EHxyz&rkey=TOKEN_A&spec=0"
    u2 = "https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=EHxyz&rkey=TOKEN_B&spec=0"
    u3 = "https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=EHxyz&rkey=TOKEN_B&spec=720"
    u4 = "https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=OTHER&rkey=TOKEN_A&spec=0"
    assert _same_source_media_key(u1) == _same_source_media_key(u2)
    assert _same_source_media_key(u1) != _same_source_media_key(u3)
    assert _same_source_media_key(u1) != _same_source_media_key(u4)


@pytest.mark.asyncio
async def test_source_images_video_default_timeout_and_local_absolute_path(tmp_path):
    local_mp4 = tmp_path / "incoming.mp4"
    payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"A" * 128
    local_mp4.write_bytes(payload)

    db = SQLiteDatabase(str(tmp_path / "db.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    images = SourceImages(sources, root=tmp_path / "media")
    try:
        ev = _make_event(
            message_id="101",
            components=[Video(file=str(local_mp4))],
        )
        obs = SourceManager.freeze(ev)
        assert obs is not None
        await sources.record(obs)

        # Bare absolute local path for kind="video" should copy directly without HTTP/OneBot
        res = await images.resource(ev, "101", obs.revision, 0, kind="video")
        assert res.sha256 == hashlib.sha256(payload).hexdigest()
        assert res.path.read_bytes() == payload
    finally:
        await images.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_source_images_reuses_frozen_local_path_before_http(tmp_path):
    local_mp4 = tmp_path / "napcat_cached.mp4"
    payload = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"B" * 256
    local_mp4.write_bytes(payload)

    http_calls = []

    async def fail_if_called(request):
        http_calls.append(str(request.url))
        return httpx.Response(500)

    db = SQLiteDatabase(str(tmp_path / "db.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    images = SourceImages(
        sources,
        root=tmp_path / "media",
        transport=httpx.MockTransport(fail_if_called),
    )
    try:
        # Component carries BOTH QQ CDN url AND NapCat local path
        ev = _make_event(
            message_id="201",
            components=[
                Video(
                    file="napcat_cached.mp4",
                    url="https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=LOCAL_HIT&rkey=r1",
                    path=str(local_mp4),
                )
            ],
        )
        obs = SourceManager.freeze(ev)
        assert obs is not None
        await sources.record(obs)

        res = await images.resource(ev, "201", obs.revision, 0, kind="video")
        assert http_calls == []
        assert res.sha256 == hashlib.sha256(payload).hexdigest()

        # If frozen local path is missing on disk, gracefully falls back to HTTP
        ev_missing = _make_event(
            message_id="202",
            components=[
                Video(
                    file="gone.mp4",
                    url="https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=GONE_LOCAL&rkey=r2",
                    path=str(tmp_path / "does_not_exist.mp4"),
                )
            ],
        )
        obs2 = SourceManager.freeze(ev_missing)
        await sources.record(obs2)
        with pytest.raises(ValueError, match="rejected"):
            await images.resource(ev_missing, "202", obs2.revision, 0, kind="video")
        assert len(http_calls) == 1
    finally:
        await images.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_source_images_reuses_same_scope_qq_fileid_and_isolates_scopes(tmp_path):
    video_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"V" * 512
    http_calls = []

    async def serve(request):
        http_calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(video_bytes))},
            content=video_bytes,
        )

    db = SQLiteDatabase(str(tmp_path / "db.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    images = SourceImages(
        sources,
        root=tmp_path / "media",
        transport=httpx.MockTransport(serve),
    )
    try:
        # Message 1 downloads from QQ CDN
        ev1 = _make_event(
            message_id="301",
            sender_id="10001",
            components=[
                Video(
                    file="v.mp4",
                    url="https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=SAME_FID&rkey=RKEY_1",
                )
            ],
        )
        obs1 = SourceManager.freeze(ev1)
        await sources.record(obs1)
        res1 = await images.resource(ev1, "301", obs1.revision, 0, kind="video")
        assert len(http_calls) == 1
        assert res1.size == len(video_bytes)

        # Message 2 in SAME scope with rotated rkey reuses local owned media (0 HTTP calls)
        ev2 = _make_event(
            message_id="302",
            sender_id="10001",
            components=[
                Video(
                    file="v.mp4",
                    url="https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=SAME_FID&rkey=RKEY_2",
                )
            ],
        )
        obs2 = SourceManager.freeze(ev2)
        await sources.record(obs2)
        res2 = await images.resource(ev2, "302", obs2.revision, 0, kind="video")
        assert len(http_calls) == 1
        assert res2.sha256 == res1.sha256

        # Message 3 in a DIFFERENT scope MUST NOT reuse scope 1's media
        ev3 = _make_event(
            message_id="303",
            sender_id="99999",
            components=[
                Video(
                    file="v.mp4",
                    url="https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=SAME_FID&rkey=RKEY_3",
                )
            ],
        )
        obs3 = SourceManager.freeze(ev3)
        await sources.record(obs3)
        res3 = await images.resource(ev3, "303", obs3.revision, 0, kind="video")
        assert len(http_calls) == 2
        assert res3.sha256 == res1.sha256

        # Recalled sources in same scope must NOT be reused
        async with db.get_db() as session:
            for sid in ("301", "302"):
                head = await session.get(SourceHead, (sources._scope(ev1), sid))
                head.allowed = False
            await session.commit()
        ev4 = _make_event(
            message_id="304",
            sender_id="10001",
            components=[
                Video(
                    file="v.mp4",
                    url="https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=SAME_FID&rkey=RKEY_4",
                )
            ],
        )
        obs4 = SourceManager.freeze(ev4)
        await sources.record(obs4)
        res4 = await images.resource(ev4, "304", obs4.revision, 0, kind="video")
        assert len(http_calls) == 3
        assert res4.sha256 == res1.sha256

        # max_bytes is still strictly enforced when reusing
        with pytest.raises(ResourceSizeError):
            await images.resource(
                ev4, "304", obs4.revision, 0, kind="video", max_bytes=10
            )
    finally:
        await images.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_parser_observe_disables_private_auto_parse_by_default_and_keeps_group(
    monkeypatch,
):
    parser = object.__new__(HostParser)
    parser_settings = {
        "enable_reply_parse": False,
        "arbiter": False,
        "parsers_template": [{"__template_key": "bilibili", "enable": True}],
    }
    parser._settings = lambda _event: dict(parser_settings)
    parser.context = object()
    parser._background = set()
    parser._debounce = {}
    parser.sources = SimpleNamespace(_scope=lambda e: f"scope:{e.get_group_id() or e.get_sender_id()}")
    parser.parse_and_send = AsyncMock(return_value={"state": "acknowledged"})
    parser.quoted_links = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "astrbot.core.external_parser.service.prepare_command_input",
        AsyncMock(return_value=object()),
    )
    monkeypatch.setattr(
        "astrbot.core.external_parser.service.active_event_registry",
        SimpleNamespace(register_background_task=lambda *_: None),
    )

    # 1. Private chat Bilibili URL -> suppressed by default, LLM NOT blocked
    priv_url = _make_event(
        group_id="",
        text="https://www.bilibili.com/video/BV19jkXz8EL7",
    )
    assert await parser.observe(priv_url) is False
    assert priv_url.get_extra("parser_auto_job") is None
    assert priv_url.call_llm_calls == []
    parser.parse_and_send.assert_not_awaited()

    # 2. Private chat Bilibili mini-program Json card -> suppressed by default
    bili_card = Json(
        data={
            "app": "com.tencent.miniapp_01",
            "meta": {
                "detail_1": {
                    "qqdocurl": "https://b23.tv/abc1234",
                    "desc": "测试视频",
                }
            },
        }
    )
    priv_card = _make_event(group_id="", text="", components=[bili_card])
    assert await parser.observe(priv_card) is False
    assert priv_card.get_extra("parser_auto_job") is None
    assert priv_card.call_llm_calls == []
    parser.parse_and_send.assert_not_awaited()

    # 3. Private chat explicit reply download -> still allowed
    reply = Reply(id="99", chain=[bili_card], sender_id="10001", message_str="")
    priv_explicit = _make_event(
        group_id="",
        text="下载这个视频",
        components=[reply, Plain("下载这个视频")],
    )
    parser.quoted_links = AsyncMock(
        return_value=parser.embedded_links([bili_card])
    )
    assert await parser.observe(priv_explicit) is True
    assert await priv_explicit.get_extra("parser_auto_job")["task"] == {
        "state": "acknowledged"
    }
    assert parser.parse_and_send.await_count == 1
    parser.parse_and_send.reset_mock()

    # 4. Group chat Bilibili URL -> auto-parse stays enabled
    grp_url = _make_event(
        group_id="777888",
        text="https://www.bilibili.com/video/BV19jkXz8EL7",
    )
    assert await parser.observe(grp_url) is True
    assert await grp_url.get_extra("parser_auto_job")["task"] == {
        "state": "acknowledged"
    }
    assert parser.parse_and_send.await_count == 1
    parser.parse_and_send.reset_mock()

    # 5. Private chat with explicit opt-in enable_private_auto_parse=True -> allowed
    parser_settings["enable_private_auto_parse"] = True
    priv_opt_in = _make_event(
        group_id="",
        text="https://www.bilibili.com/video/BV19jkXz8EL7",
    )
    assert await parser.observe(priv_opt_in) is True
    assert await priv_opt_in.get_extra("parser_auto_job")["task"] == {
        "state": "acknowledged"
    }
    assert parser.parse_and_send.await_count == 1


@pytest.mark.asyncio
async def test_private_video_links_detection_and_exclusions():
    parser = object.__new__(HostParser)
    parser._settings = lambda _event: {
        "parsers_template": [
            {"__template_key": "bilibili", "enable": True},
            {"__template_key": "douyin", "enable": False},
        ]
    }
    parser.quoted_links = AsyncMock(return_value=[])

    bili_card = Json(
        data={"meta": {"detail_1": {"qqdocurl": "https://b23.tv/abc1234"}}}
    )
    # Private chat bare card -> detected
    ev_card = _make_event(group_id="", text="", components=[bili_card])
    links = await parser.private_video_links(ev_card)
    assert len(links) == 1
    assert links[0].site == "bilibili"

    # Group chat -> never silently bound
    ev_group = _make_event(group_id="900", text="", components=[bili_card])
    assert await parser.private_video_links(ev_group) == []

    # Explicit /下载链接 -> excluded
    ev_cmd = _make_event(
        group_id="",
        text="/下载链接 https://www.bilibili.com/video/BV19jkXz8EL7",
    )
    assert await parser.private_video_links(ev_cmd) == []

    # Pure download request -> excluded (let parse_media_url handle it)
    ev_dl = _make_event(
        group_id="",
        text="帮我下载这个视频 https://www.bilibili.com/video/BV19jkXz8EL7",
    )
    assert await parser.private_video_links(ev_dl) == []

    # Watch + download request -> still detected for video understanding
    ev_watch_dl = _make_event(
        group_id="",
        text="帮我看看这个视频讲啥顺便下载 https://www.bilibili.com/video/BV19jkXz8EL7",
    )
    assert len(await parser.private_video_links(ev_watch_dl)) == 1

    # Disabled site -> excluded
    ev_disabled = _make_event(
        group_id="",
        text="https://www.douyin.com/video/1234567890123456789",
    )
    assert await parser.private_video_links(ev_disabled) == []

    # Audio-only bmBV -> excluded
    ev_audio = _make_event(group_id="", text="bmBV19jkXz8EL7")
    assert await parser.private_video_links(ev_audio) == []


@pytest.mark.asyncio
async def test_prepare_bound_media_routes_private_link_to_native_video_pipeline(
    monkeypatch,
):
    budget = ama._MediaPreparationBudget(None)
    marker = TextPart(text="[Video source: content awaiting source-bound preparation]")
    req = ProviderRequest(prompt="<attachment>", extra_user_content_parts=[marker])
    ev = _make_event(group_id="", text="")
    ev.set_extra(
        "_source_link_video_bindings",
        (("https://b23.tv/abc1234", marker),),
    )

    prepared_calls = []

    async def fake_prepare_silent_video(event, url):
        prepared_calls.append(url)
        return {
            "state": "available",
            "namespace": "parser",
            "source_id": "bilibili:BV19jkXz8EL7:p1:assembled:rev0",
            "revision": "rev-assembled",
            "position": 0,
            "post_ref": {
                "namespace": "parser",
                "source_id": "bilibili:BV19jkXz8EL7:p1",
                "revision": "rev-post",
            },
            "metadata": {
                "site": "bilibili",
                "site_name": "B站",
                "title": "猫猫测试视频",
                "author": "测试UP主",
                "text": "视频简介",
                "url": "https://www.bilibili.com/video/BV19jkXz8EL7",
            },
        }

    parser = SimpleNamespace(prepare_silent_video=fake_prepare_silent_video)
    visual = object.__new__(SourceVisuals)
    seen_bindings = []

    async def fake_prepare_videos(event, request, provider, *, skip_markers=()):
        seen_bindings.extend(event.get_extra("_source_video_bindings") or ())
        idx = request.extra_user_content_parts.index(marker)
        request.extra_user_content_parts[idx] = TextPart(
            text='[Video source evidence] {"namespace":"parser"}'
        )

    visual.prepare_videos = fake_prepare_videos
    ctx = SimpleNamespace(
        companion_parser=parser,
        companion_visual=visual,
        companion_audio=None,
        sources=SimpleNamespace(_scope=lambda _e: "scope:dm"),
    )
    provider = SimpleNamespace(
        get_model=lambda: "mock",
        provider_config={"modalities": ["text", "image"]},
    )
    monkeypatch.setattr(
        "astrbot.core.source_native_media.prepare_native_chat_media",
        AsyncMock(return_value=frozenset()),
    )

    await ama._prepare_bound_media(ev, req, provider, ctx, budget)

    assert budget.total == ama.DEFAULT_VIDEO_PREPARE_TIMEOUT_SECONDS
    assert prepared_calls == ["https://b23.tv/abc1234"]
    assert len(seen_bindings) == 1
    assert seen_bindings[0][:4] == (
        "parser",
        "bilibili:BV19jkXz8EL7:p1:assembled:rev0",
        "rev-assembled",
        0,
    )
    assert len(req.extra_user_content_parts) == 2
    assert "[External video link source]" in req.extra_user_content_parts[0].text
    assert "attached_below_do_not_fetch_web_player" in req.extra_user_content_parts[0].text
    assert "猫猫测试视频" in req.extra_user_content_parts[0].text
    assert "[Video source evidence]" in req.extra_user_content_parts[1].text


@pytest.mark.asyncio
async def test_prepare_bound_media_handles_no_video_and_unavailable_private_links(
    monkeypatch,
):
    monkeypatch.setattr(
        "astrbot.core.source_native_media.prepare_native_chat_media",
        AsyncMock(return_value=frozenset()),
    )
    visual = object.__new__(SourceVisuals)
    visual.prepare_videos = AsyncMock()
    provider = SimpleNamespace(
        get_model=lambda: "mock",
        provider_config={"modalities": ["text", "image"]},
    )

    # 1. Non-video post (e.g. Bilibili dynamic) -> clean metadata text, no video binding
    marker1 = TextPart(text="[Video source: content awaiting source-bound preparation]")
    req1 = ProviderRequest(prompt="<attachment>", extra_user_content_parts=[marker1])
    ev1 = _make_event(group_id="")
    ev1.set_extra("_source_link_video_bindings", (("https://www.bilibili.com/opus/12345", marker1),))
    ctx1 = SimpleNamespace(
        companion_parser=SimpleNamespace(
            prepare_silent_video=AsyncMock(
                return_value={
                    "state": "no_video",
                    "metadata": {"site": "bilibili", "title": "图文动态", "url": "https://www.bilibili.com/opus/12345"},
                }
            )
        ),
        companion_visual=visual,
        companion_audio=None,
        sources=SimpleNamespace(_scope=lambda _e: "scope:dm"),
    )
    await ama._prepare_bound_media(ev1, req1, provider, ctx1, ama._MediaPreparationBudget(None))
    assert marker1.text.startswith("[External link source] ")
    assert "图文动态" in marker1.text
    assert not ev1.get_extra("_source_video_bindings")

    # 2. Failed link -> unavailable marker with anti-web-fetch note
    marker2 = TextPart(text="[Video source: content awaiting source-bound preparation]")
    req2 = ProviderRequest(prompt="<attachment>", extra_user_content_parts=[marker2])
    ev2 = _make_event(group_id="")
    ev2.set_extra("_source_link_video_bindings", (("https://b23.tv/broken", marker2),))
    ctx2 = SimpleNamespace(
        companion_parser=SimpleNamespace(
            prepare_silent_video=AsyncMock(
                return_value={
                    "state": "unavailable",
                    "reason": "media_unavailable",
                    "error_code": "bilibili_http_403",
                    "metadata": {"site": "bilibili", "title": "失效视频"},
                }
            )
        ),
        companion_visual=visual,
        companion_audio=None,
        sources=SimpleNamespace(_scope=lambda _e: "scope:dm"),
    )
    await ama._prepare_bound_media(ev2, req2, provider, ctx2, ama._MediaPreparationBudget(None))
    assert marker2.text.startswith("[External video link source unavailable] ")
    assert "Do not fetch web player pages" in marker2.text
    assert "bilibili_http_403" in marker2.text


@pytest.mark.asyncio
async def test_prepare_silent_video_bilibili_end_to_end_without_qq_send(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "bili.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    images = SourceImages(sources, root=tmp_path / "media")
    hooks = SimpleNamespace(active=True)

    @asynccontextmanager
    async def feedback_tx(_event, _prepared, _extra):
        async with db.get_db() as session:
            yield session, {}

    ctx = SimpleNamespace(
        sources=sources,
        companion_actions=SimpleNamespace(_closed=False),
        companion_images=images,
        companion_hooks=hooks,
        companion=SimpleNamespace(_feedback_transaction=feedback_tx),
        companion_configuration={
            "capability_activation": {"parser": True},
            "parser": {
                "source_max_size": 300,
                "parsers_template": [
                    {"__template_key": "bilibili", "enable": True, "use_proxy": False}
                ],
            },
        },
        get_data_dir=lambda: str(tmp_path),
    )
    parser = HostParser(ctx)
    parser.initialize()
    try:
        ev = _make_event(
            message_id="501",
            group_id="",
            text="https://www.bilibili.com/video/BV19jkXz8EL7",
        )
        obs = SourceManager.freeze(ev)
        await sources.record(obs)
        ev.set_extra("_companion_hook_owner", hooks)
        ev.set_extra(
            "_companion_prepared",
            PreparedCompanionInput(
                domain="dm:domain",
                current_id="501",
                sources=(SimpleNamespace(message_id="501", revision=obs.revision, sender_id="10001"),),
            ),
        )

        # Mock protocol metadata read and bilibili_media.prepare (real owned media artifact!)
        mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"Z" * 256
        mp4_tmp = tmp_path / "muxed.mp4"
        mp4_tmp.write_bytes(mp4_bytes)

        fake_protocol = SimpleNamespace(
            credentials=SimpleNamespace(fingerprint="anon", header=lambda _u: None),
            video=AsyncMock(
                return_value={
                    "source_id": "bilibili:BV19jkXz8EL7:p1",
                    "payload": {
                        "site": "bilibili",
                        "title": "B站测试标题",
                        "author": {"name": "UP主A", "user_id": "123"},
                        "text": "视频说明",
                        "url": "https://www.bilibili.com/video/BV19jkXz8EL7",
                        "page": 1,
                        "duration": 42,
                        "assets": [],
                        "original": {
                            "bvid": "BV19jkXz8EL7",
                            "aid": 999,
                            "pages": [{"cid": 888, "page": 1}],
                        },
                    },
                }
            ),
        )
        fake_client = SimpleNamespace()
        parser._route = AsyncMock(
            return_value=(
                {"__template_key": "bilibili", "enable": True},
                fake_protocol,
                fake_client,
                {"User-Agent": "Mozilla/5.0"},
            )
        )

        captured_max_bytes = []

        async def fake_bili_prepare(
            event, ref, post, settings, *, route=None, audio_only=False, files=None, max_bytes=None
        ):
            assert files is None
            assert parser._settings(event) == settings
            captured_max_bytes.append(max_bytes)
            job_id = ref["source_id"]
            rev = "assembledrev1"
            owned = await images.action_resource(
                event,
                "parser_mux",
                job_id,
                rev,
                AsyncMock(return_value=mp4_tmp),
                authorize=AsyncMock(return_value=True),
                consume=False,
            )
            derived_id = f"{job_id}:assembled:{rev}"
            observed = await sources.observe_external_source(
                event,
                "parser",
                derived_id,
                {
                    "source_kind": "parser_assembled_media",
                    "site": "bilibili",
                    "author": post["author"],
                    "text": post["text"],
                    "url": post["url"],
                    "dependencies": [ref],
                    "assets": [{"kind": "video", "uri": f"owned://{owned.sha256}"}],
                    "artifact": {
                        "namespace": "parser_mux",
                        "job_id": job_id,
                        "revision": rev,
                    },
                },
            )
            return owned, {
                "namespace": "parser",
                "source_id": derived_id,
                "revision": observed["revision"],
            }

        parser.bilibili_media.prepare = fake_bili_prepare
        parser._send_chain = AsyncMock(side_effect=AssertionError("Must never send QQ messages"))

        res = await parser.prepare_silent_video(
            ev, "https://www.bilibili.com/video/BV19jkXz8EL7"
        )
        assert res["state"] == "available"
        assert res["namespace"] == "parser"
        assert res["position"] == 0
        assert res["metadata"]["title"] == "B站测试标题"
        assert res["metadata"]["author"] == "UP主A"
        assert captured_max_bytes == [SILENT_VIDEO_MAX_BYTES]
        parser._send_chain.assert_not_awaited()

        # Verify SourceImages can read the resulting parser video artifact directly
        owned_read = await images.resource(
            ev,
            res["source_id"],
            res["revision"],
            res["position"],
            kind="video",
            namespace="parser",
        )
        assert owned_read.sha256 == hashlib.sha256(mp4_bytes).hexdigest()
        assert owned_read.path.read_bytes() == mp4_bytes
    finally:
        await parser.close()
        await images.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_source_images_logs_120s_budget_for_video_and_35s_for_image(
    tmp_path, caplog, monkeypatch
):
    from astrbot.core.source_images import logger as si_logger

    monkeypatch.setattr(si_logger, "propagate", True)

    async def fail_transport(_request):
        raise httpx.ConnectError("simulated")

    db = SQLiteDatabase(str(tmp_path / "budget.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    images = SourceImages(
        sources,
        root=tmp_path / "media",
        transport=httpx.MockTransport(fail_transport),
    )
    try:
        ev_v = _make_event(
            message_id="601",
            components=[Video(file="v.mp4", url="https://cdn.example.com/v.mp4")],
        )
        obs_v = SourceManager.freeze(ev_v)
        await sources.record(obs_v)
        caplog.clear()
        with pytest.raises(ValueError, match="did not complete"):
            await images.resource(ev_v, "601", obs_v.revision, 0, kind="video", attempts=1)
        assert any("budget=120.000s" in msg for msg in caplog.messages)

        from astrbot.core.message.components import Image as ImgComp

        ev_i = _make_event(
            message_id="602",
            components=[ImgComp(file="a.jpg", url="https://cdn.example.com/a.jpg")],
        )
        obs_i = SourceManager.freeze(ev_i)
        await sources.record(obs_i)
        caplog.clear()
        with pytest.raises(ValueError, match="did not complete"):
            await images.resource(ev_i, "602", obs_i.revision, 0, kind="image", attempts=1)
        assert any("budget=35.000s" in msg for msg in caplog.messages)
    finally:
        await images.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_collect_private_link_videos_handles_bare_card_and_deferral():
    visual = object.__new__(SourceVisuals)
    visual._video_enabled = lambda: True

    bili_link = SimpleNamespace(site="bilibili", url="https://b23.tv/abc1234", mode="video")
    parser = SimpleNamespace(private_video_links=AsyncMock(return_value=[bili_link]))
    ctx = SimpleNamespace(companion_parser=parser, companion_visual=visual)

    # 1. Bare card -> adds pending marker so prompt becomes "<attachment>"
    req1 = ProviderRequest(prompt="")
    ev1 = _make_event(group_id="", text="")
    await ama._collect_private_link_videos(ev1, req1, ctx)
    assert len(req1.extra_user_content_parts) == 1
    assert req1.extra_user_content_parts[0].text == "[Video source: content awaiting source-bound preparation]"
    bindings = ev1.get_extra("_source_link_video_bindings")
    assert len(bindings) == 1
    assert bindings[0][0] == "https://b23.tv/abc1234"
    assert bindings[0][1] is req1.extra_user_content_parts[0]

    # 2. Explicit deferral ("先别看视频") -> skipped
    req2 = ProviderRequest(prompt="先别看视频")
    ev2 = _make_event(group_id="", text="先别看视频")
    await ama._collect_private_link_videos(ev2, req2, ctx)
    assert req2.extra_user_content_parts == []
    assert not ev2.get_extra("_source_link_video_bindings")

    # 3. Already has native video binding -> skipped
    req3 = ProviderRequest(prompt="")
    ev3 = _make_event(group_id="", text="")
    ev3.set_extra("_source_video_bindings", (("m", "r", 0, TextPart(text="existing")),))
    await ama._collect_private_link_videos(ev3, req3, ctx)
    assert req3.extra_user_content_parts == []


@pytest.mark.asyncio
async def test_prepare_bound_media_timeout_in_parser_video_sets_timeout_marker(
    monkeypatch,
):
    monkeypatch.setattr(
        "astrbot.core.source_native_media.prepare_native_chat_media",
        AsyncMock(return_value=frozenset()),
    )
    visual = object.__new__(SourceVisuals)
    visual.prepare_videos = AsyncMock()

    async def slow_prepare(_ev, _url):
        await asyncio.sleep(5.0)
        return {"state": "unavailable"}

    marker = TextPart(text="[Video source: content awaiting source-bound preparation]")
    req = ProviderRequest(prompt="<attachment>", extra_user_content_parts=[marker])
    ev = _make_event(group_id="")
    ev.set_extra("_source_link_video_bindings", (("https://b23.tv/slow", marker),))
    ctx = SimpleNamespace(
        companion_parser=SimpleNamespace(prepare_silent_video=slow_prepare),
        companion_visual=visual,
        companion_audio=None,
        sources=SimpleNamespace(_scope=lambda _e: "scope:dm"),
    )
    provider = SimpleNamespace(
        get_model=lambda: "mock",
        provider_config={"modalities": ["text", "image"]},
    )

    await ama._prepare_bound_media(
        ev, req, provider, ctx, ama._MediaPreparationBudget(0.05)
    )
    assert (
        marker.text
        == "[Video source: preparation timed out; video content has not been interpreted yet]"
    )


@pytest.mark.asyncio
async def test_source_visuals_prepare_videos_supports_parser_namespace():
    visual = object.__new__(SourceVisuals)
    seen = {}

    async def fake_source(event, namespace, source_id, revision):
        seen["source_ns"] = namespace
        return {"assets": [{"kind": "video", "uri": "owned://" + "0" * 64}]}

    async def fake_probe(event, source_id, revision, position, *, kind, namespace="platform"):
        seen["probe_ns"] = namespace
        return {"duration_ms": 5000, "has_audio": False}

    async def fake_describe(
        event, namespace, source_id, revision, *, video=None, position=None, question=None, allow_reuse=False
    ):
        seen["describe_ns"] = namespace
        return {
            "state": "available",
            "interpretation": "model_description",
            "text": "一只橘猫在跳",
            "namespace": namespace,
            "source_id": source_id,
            "source_revision": revision,
            "provider_id": "vcap",
            "provider_model": "qwen-vl",
            "positions": [position],
        }

    cap_provider = SimpleNamespace(
        get_model=lambda: "qwen-vl",
        provider_config={"video_transport": "qwen", "modalities": ["text", "image", "video"]},
    )
    visual.sources = SimpleNamespace(_scope=lambda _e: "scope:dm")
    visual.images = SimpleNamespace(probe=fake_probe)
    visual.context = SimpleNamespace(
        companion=SimpleNamespace(domain=lambda _e: "domain:dm"),
        companion_configuration={
            "capability_activation": {"video": True},
            "video": {"enabled": True, "mode": "auto", "video_caption_provider_id": "vcap"},
        },
        companion_audio=None,
        get_provider_by_id=lambda pid: cap_provider if pid == "vcap" else None,
    )
    visual._source = fake_source
    visual.describe = fake_describe

    marker = TextPart(text="[Video source: content awaiting source-bound preparation]")
    req = ProviderRequest(prompt="看看", extra_user_content_parts=[marker])
    ev = _make_event(group_id="")
    ev.set_extra(
        "_source_video_bindings",
        (("parser", "bilibili:BV19jkXz8EL7:p1:assembled:r1", "a" * 64, 0, marker),),
    )
    main_provider = SimpleNamespace(
        get_model=lambda: "deepseek",
        provider_config={"modalities": ["text"]},
    )

    await visual.prepare_videos(ev, req, main_provider)
    assert seen == {"source_ns": "parser", "probe_ns": "parser", "describe_ns": "parser"}
    assert any('"namespace":"parser"' in p.text for p in req.extra_user_content_parts)
    assert any("一只橘猫在跳" in p.text for p in req.extra_user_content_parts)


@pytest.mark.asyncio
async def test_cat_companion_read_video_and_read_audio_fallback_to_parser_namespace():
    from data.plugins.astrbot_plugin_cat_companion.main import CatCompanionPlugin

    plugin = object.__new__(CatCompanionPlugin)
    rev = "b" * 64
    ext_id = "bilibili:BV19jkXz8EL7:p1:assembled:rev0"
    video_calls = []
    audio_calls = []

    async def fake_video_result(event, ns, sid, r, pos, sel, prov):
        video_calls.append((ns, sid, r, pos))
        return "video-ok"

    async def fake_audio_result(event, ns, sid, r, pos, *, kind):
        audio_calls.append((ns, sid, r, pos, kind))
        return "audio-ok"

    visual = SimpleNamespace(video_result=fake_video_result)
    audio = SimpleNamespace(result=fake_audio_result)
    plugin.services = SimpleNamespace(visual=visual, audio=audio)
    plugin.memory = SimpleNamespace(
        source=AsyncMock(return_value={"state": "unavailable"}),
        _prepared=AsyncMock(return_value=object()),
    )
    plugin.context = SimpleNamespace(
        companion_visual=visual,
        companion_audio=audio,
        sources=SimpleNamespace(
            read_external_source=AsyncMock(
                return_value={"state": "available", "revision": rev}
            )
        ),
    )
    ev = _make_event(group_id="")
    ev.set_extra("_companion_chat_provider", SimpleNamespace())

    assert await plugin.read_video(ev, ext_id, rev, 0) == "video-ok"
    assert video_calls == [("parser", ext_id, rev, 0)]

    assert await plugin.read_audio(ev, ext_id, rev, 0, "video") == "audio-ok"
    assert audio_calls == [("parser", ext_id, rev, 0, "video")]

    # Mismatched revision must still fail closed
    with pytest.raises(ValueError, match="unavailable"):
        await plugin.read_video(ev, ext_id, "c" * 64, 0)
    with pytest.raises(ValueError, match="unavailable"):
        await plugin.read_audio(ev, ext_id, "c" * 64, 0, "video")


@pytest.mark.asyncio
async def test_prepare_silent_video_bootstraps_action_preparation_before_llm_hook(
    tmp_path,
):
    """Production calls _prepare_bound_media inside build_main_agent BEFORE OnLLMRequestEvent."""
    db = SQLiteDatabase(str(tmp_path / "bootstrap.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    images = SourceImages(sources, root=tmp_path / "media")

    class _HooksStub:
        def __init__(self):
            self.active = True
            self.prepare_action_calls = 0

        async def prepare_action(self, event):
            self.prepare_action_calls += 1
            cur_id = str(event.message_obj.message_id)
            src = await sources.read(event, cur_id)
            assert src.get("state") == "available"
            prepared = PreparedCompanionInput(
                domain="dm:domain",
                current_id=cur_id,
                sources=(
                    SimpleNamespace(
                        message_id=cur_id,
                        revision=src["revision"],
                        sender_id=event.get_sender_id(),
                    ),
                ),
            )
            event.set_extra("_companion_prepared", prepared)
            event.set_extra("_companion_hook_owner", self)
            return prepared

    hooks = _HooksStub()

    @asynccontextmanager
    async def feedback_tx(_event, _prepared, _extra):
        async with db.get_db() as session:
            yield session, {}

    ctx = SimpleNamespace(
        sources=sources,
        companion_actions=SimpleNamespace(_closed=False),
        companion_images=images,
        companion_hooks=hooks,
        companion=SimpleNamespace(_feedback_transaction=feedback_tx),
        companion_configuration={
            "capability_activation": {"parser": True},
            "parser": {
                "source_max_size": 300,
                "parsers_template": [
                    {"__template_key": "bilibili", "enable": True, "use_proxy": False}
                ],
            },
        },
        get_data_dir=lambda: str(tmp_path),
    )
    parser = HostParser(ctx)
    parser.initialize()
    try:
        # Event has NO _companion_prepared and NO _companion_hook_owner yet (real build_main_agent state)
        ev = _make_event(
            message_id="701",
            group_id="",
            text="https://www.bilibili.com/video/BV19jkXz8EL7",
        )
        obs = SourceManager.freeze(ev)
        await sources.record(obs)
        assert ev.get_extra("_companion_prepared") is None
        assert ev.get_extra("_companion_hook_owner") is None

        mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"Q" * 128
        mp4_tmp = tmp_path / "boot.mp4"
        mp4_tmp.write_bytes(mp4_bytes)
        fake_protocol = SimpleNamespace(
            credentials=SimpleNamespace(fingerprint="anon", header=lambda _u: None),
            video=AsyncMock(
                return_value={
                    "source_id": "bilibili:BV19jkXz8EL7:p1",
                    "payload": {
                        "site": "bilibili",
                        "title": "实测视频",
                        "author": {"name": "UP主B", "user_id": "456"},
                        "text": "简介",
                        "url": "https://www.bilibili.com/video/BV19jkXz8EL7",
                        "page": 1,
                        "duration": 10,
                        "assets": [],
                        "original": {
                            "bvid": "BV19jkXz8EL7",
                            "aid": 111,
                            "pages": [{"cid": 222, "page": 1}],
                        },
                    },
                }
            ),
        )
        parser._route = AsyncMock(
            return_value=(
                {"__template_key": "bilibili", "enable": True},
                fake_protocol,
                SimpleNamespace(),
                {"User-Agent": "Mozilla/5.0"},
            )
        )

        async def fake_bili_prepare(
            event, ref, post, settings, *, route=None, audio_only=False, files=None, max_bytes=None
        ):
            job_id = ref["source_id"]
            rev = "bootrev1"
            owned = await images.action_resource(
                event,
                "parser_mux",
                job_id,
                rev,
                AsyncMock(return_value=mp4_tmp),
                authorize=AsyncMock(return_value=True),
                consume=False,
            )
            derived_id = f"{job_id}:assembled:{rev}"
            observed = await sources.observe_external_source(
                event,
                "parser",
                derived_id,
                {
                    "source_kind": "parser_assembled_media",
                    "site": "bilibili",
                    "author": post["author"],
                    "text": post["text"],
                    "url": post["url"],
                    "dependencies": [ref],
                    "assets": [{"kind": "video", "uri": f"owned://{owned.sha256}"}],
                    "artifact": {"namespace": "parser_mux", "job_id": job_id, "revision": rev},
                },
            )
            return owned, {
                "namespace": "parser",
                "source_id": derived_id,
                "revision": observed["revision"],
            }

        parser.bilibili_media.prepare = fake_bili_prepare

        res = await parser.prepare_silent_video(
            ev, "https://www.bilibili.com/video/BV19jkXz8EL7"
        )
        assert hooks.prepare_action_calls == 1
        assert res["state"] == "available"
        assert ev.get_extra("_companion_hook_owner") is hooks
        # Must NOT set _companion_filter_factory so OnLLMRequestEvent hooks._prepare still runs in full
        assert ev.get_extra("_companion_filter_factory") is None
    finally:
        await parser.close()
        await images.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_internal_stage_allows_bare_private_video_link_card_and_skips_unrelated_json(
    monkeypatch,
):
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages import (
        internal as internal_mod,
    )

    stage = object.__new__(internal_mod.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_reasoning = False

    parser = object.__new__(HostParser)
    parser._settings = lambda _ev: {
        "parsers_template": [{"__template_key": "bilibili", "enable": True}]
    }
    parser.quoted_links = AsyncMock(return_value=[])
    visual = object.__new__(SourceVisuals)
    visual._video_enabled = lambda: True

    stage.ctx = SimpleNamespace(
        plugin_manager=SimpleNamespace(
            context=SimpleNamespace(
                companion_parser=parser,
                companion_visual=visual,
                companion_hooks=None,
            )
        )
    )

    entered_llm_path = []

    class _ReachedLlm(BaseException):
        pass

    async def fake_stop_runs(_ctx, *, umo=None):
        entered_llm_path.append(umo)
        raise _ReachedLlm("reached_llm_path")

    monkeypatch.setattr(internal_mod, "stop_changed_model_runs", fake_stop_runs)

    # 1. Bare private Bilibili mini-program Json card -> MUST pass empty-message gate
    bili_card = Json(
        data={"meta": {"detail_1": {"qqdocurl": "https://b23.tv/abc1234"}}}
    )
    ev_bili = _make_event(group_id="", text="", components=[bili_card])
    ev_bili.created_at = 1700000000.0
    with pytest.raises(_ReachedLlm):
        async for _ in stage.process(ev_bili, ""):
            pass
    assert len(entered_llm_path) == 1

    # 2. Bare private Share card with Bilibili URL -> MUST pass empty-message gate
    ev_share = _make_event(
        group_id="",
        text="",
        components=[Share(url="https://www.bilibili.com/video/BV19jkXz8EL7", title="v")],
    )
    ev_share.created_at = 1700000000.0
    with pytest.raises(_ReachedLlm):
        async for _ in stage.process(ev_share, ""):
            pass
    assert len(entered_llm_path) == 2

    # 3. Unrelated QQ Json card (e.g. weather/red-packet) -> MUST still be skipped
    ev_other = _make_event(
        group_id="",
        text="",
        components=[Json(data={"app": "com.tencent.weather", "desc": "晴天"})],
    )
    ev_other.created_at = 1700000000.0
    async for _ in stage.process(ev_other, ""):
        pass
    assert len(entered_llm_path) == 2


@pytest.mark.asyncio
async def test_source_visuals_reused_parser_caption_does_not_pollute_context_source_ids():
    visual = object.__new__(SourceVisuals)

    async def fake_source(event, namespace, source_id, revision):
        return {"assets": [{"kind": "video", "uri": "owned://" + "0" * 64}]}

    async def fake_probe(event, source_id, revision, position, *, kind, namespace="platform"):
        return {"duration_ms": 5000, "has_audio": False}

    async def fake_describe(
        event, namespace, source_id, revision, *, video=None, position=None, question=None, allow_reuse=False
    ):
        return {
            "state": "available",
            "interpretation": "model_description",
            "text": "复用的B站视频描述",
            "namespace": namespace,
            "source_id": source_id,
            "source_revision": revision,
            "provider_id": "vcap",
            "provider_model": "qwen-vl",
            "positions": [position],
            "reused_from": {
                "source_id": "bilibili:BV19jkXz8EL7:p1:assembled:older",
                "source_revision": "d" * 64,
            },
        }

    cap_provider = SimpleNamespace(
        get_model=lambda: "qwen-vl",
        provider_config={"video_transport": "qwen", "modalities": ["text", "image", "video"]},
    )
    visual.sources = SimpleNamespace(_scope=lambda _e: "scope:dm")
    visual.images = SimpleNamespace(probe=fake_probe)
    visual.context = SimpleNamespace(
        companion=SimpleNamespace(domain=lambda _e: "domain:dm"),
        companion_configuration={
            "capability_activation": {"video": True},
            "video": {"enabled": True, "mode": "auto", "video_caption_provider_id": "vcap"},
        },
        companion_audio=None,
        get_provider_by_id=lambda pid: cap_provider if pid == "vcap" else None,
    )
    visual._source = fake_source
    visual.describe = fake_describe

    marker = TextPart(text="[Video source: content awaiting source-bound preparation]")
    req = ProviderRequest(prompt="看看", extra_user_content_parts=[marker])
    ev = _make_event(group_id="")
    ev.set_extra(
        "_source_video_bindings",
        (("parser", "bilibili:BV19jkXz8EL7:p1:assembled:newer", "a" * 64, 0, marker),),
    )
    main_provider = SimpleNamespace(
        get_model=lambda: "deepseek",
        provider_config={"modalities": ["text"]},
    )

    await visual.prepare_videos(ev, req, main_provider)
    # Parser external source_ids must NEVER enter platform context_source_ids
    assert req.context_source_ids == ()
    assert any("复用的B站视频描述" in p.text for p in req.extra_user_content_parts)


@pytest.mark.asyncio
async def test_source_native_media_handles_parser_namespace_5_tuple(tmp_path):
    from astrbot.core.source_native_media import (
        NATIVE_VIDEO_REFERENCE_PREFIX,
        prepare_native_chat_media,
    )

    db = SQLiteDatabase(str(tmp_path / "native.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    sources.external_source_policies["parser"] = lambda _e, _s, _g: True
    images = SourceImages(sources, root=tmp_path / "media")
    try:
        ev = _make_event(message_id="801", group_id="", text="看看")
        obs = SourceManager.freeze(ev)
        await sources.record(obs)

        mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"N" * 256
        mp4_tmp = tmp_path / "native.mp4"
        mp4_tmp.write_bytes(mp4_bytes)
        job_id = "bilibili:BV19jkXz8EL7:p1"
        base_obs = await sources.observe_external_source(
            ev,
            "parser",
            job_id,
            {
                "site": "bilibili",
                "title": "测试",
                "author": {"name": "UP"},
                "text": "desc",
                "url": "https://www.bilibili.com/video/BV19jkXz8EL7",
                "assets": [],
            },
        )
        rev = "nativerev1"
        owned = await images.action_resource(
            ev,
            "parser_mux",
            job_id,
            rev,
            AsyncMock(return_value=mp4_tmp),
            authorize=AsyncMock(return_value=True),
            consume=False,
        )
        derived_id = f"{job_id}:assembled:{rev}"
        observed = await sources.observe_external_source(
            ev,
            "parser",
            derived_id,
            {
                "source_kind": "parser_assembled_media",
                "site": "bilibili",
                "author": {"name": "UP"},
                "text": "desc",
                "url": "https://www.bilibili.com/video/BV19jkXz8EL7",
                "dependencies": [
                    {
                        "namespace": "parser",
                        "source_id": job_id,
                        "revision": base_obs["revision"],
                    }
                ],
                "assets": [{"kind": "video", "uri": f"owned://{owned.sha256}"}],
                "artifact": {"namespace": "parser_mux", "job_id": job_id, "revision": rev},
            },
        )
        visual = object.__new__(SourceVisuals)
        visual.sources = sources
        visual.images = images
        visual.context = SimpleNamespace(
            companion_configuration={
                "capability_activation": {"video": True},
                "video": {"enabled": True, "mode": "auto", "max_base64_mb": 20},
            }
        )

        marker = TextPart(text="[Video source: content awaiting source-bound preparation]")
        req = ProviderRequest(prompt="看看", extra_user_content_parts=[marker])
        ev.set_extra(
            "_source_video_bindings",
            (("parser", derived_id, observed["revision"], 0, marker),),
        )
        native_provider = SimpleNamespace(
            get_model=lambda: "gemini-2.5-pro",
            provider_config={"modalities": ["text", "image", "video"]},
        )

        skipped = await prepare_native_chat_media(
            ev, req, native_provider, video=visual, audio=None
        )
        assert id(marker) in skipped
        assert req.native_chat_media is not None
        assert len(req.native_chat_media.entries) == 1
        assert marker.text.startswith(NATIVE_VIDEO_REFERENCE_PREFIX)
        assert '"namespace":"parser"' in marker.text
        assert marker.source_refs[0].namespace == "parser"
        assert marker.source_refs[0].source_id == derived_id
    finally:
        await images.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_prepare_silent_video_direct_and_hls_enforce_silent_max_bytes(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "direct_hls.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"D" * 256
    m3u8_bytes = b"#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:5.0,\nseg0.ts\n#EXT-X-ENDLIST\n"

    async def serve(request):
        if str(request.url).endswith(".m3u8"):
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(m3u8_bytes))},
                content=m3u8_bytes,
            )
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(mp4_bytes))},
            content=mp4_bytes,
        )

    transport = httpx.MockTransport(serve)
    images = SourceImages(sources, root=tmp_path / "media", transport=transport)
    hooks = SimpleNamespace(active=True)

    @asynccontextmanager
    async def feedback_tx(_event, _prepared, _extra):
        async with db.get_db() as session:
            yield session, {}

    ctx = SimpleNamespace(
        sources=sources,
        companion_actions=SimpleNamespace(_closed=False),
        companion_images=images,
        companion_hooks=hooks,
        companion=SimpleNamespace(_feedback_transaction=feedback_tx),
        companion_configuration={
            "capability_activation": {"parser": True},
            "parser": {
                "source_max_size": 300,
                "parsers_template": [
                    {"__template_key": "douyin", "enable": True, "use_proxy": False},
                    {"__template_key": "weibo", "enable": True, "use_proxy": False},
                ],
            },
        },
        get_data_dir=lambda: str(tmp_path),
    )
    parser = HostParser(ctx, transport=transport)
    parser.initialize()
    try:
        ev = _make_event(
            message_id="901",
            group_id="",
            text="https://www.douyin.com/video/1234567890123456789",
        )
        obs = SourceManager.freeze(ev)
        await sources.record(obs)
        ev.set_extra("_companion_hook_owner", hooks)
        ev.set_extra(
            "_companion_prepared",
            PreparedCompanionInput(
                domain="dm:domain",
                current_id="901",
                sources=(SimpleNamespace(message_id="901", revision=obs.revision, sender_id="10001"),),
            ),
        )

        # 1. Direct MP4 video (Douyin)
        fake_dy_client = httpx.AsyncClient(transport=transport)
        try:
            fake_dy_proto = SimpleNamespace(
                credentials=SimpleNamespace(fingerprint="anon", header=lambda _u: None),
                headers={"User-Agent": "Mozilla/5.0"},
                posts=AsyncMock(
                    return_value=[
                        {
                            "source_id": "douyin:1234567890123456789",
                            "repost_id": None,
                            "payload": {
                                "site": "douyin",
                                "title": "抖音直链视频",
                                "author": {"name": "作者D"},
                                "text": "直链简介",
                                "url": "https://www.douyin.com/video/1234567890123456789",
                                "assets": [
                                    {"kind": "video", "uri": "https://cdn.example.com/dy.mp4"}
                                ],
                            },
                        }
                    ]
                ),
            )
            parser._route = AsyncMock(
                return_value=(
                    {"__template_key": "douyin", "enable": True},
                    fake_dy_proto,
                    fake_dy_client,
                    {"User-Agent": "Mozilla/5.0"},
                )
            )
            res = await parser.prepare_silent_video(
                ev, "https://www.douyin.com/video/1234567890123456789"
            )
            assert res["state"] == "available"
            assert res["namespace"] == "parser"
            assert res["source_id"] == "douyin:1234567890123456789"
            assert res["position"] == 0
            cached = await images.resource(
                ev, res["source_id"], res["revision"], 0, kind="video", namespace="parser"
            )
            assert cached.sha256 == hashlib.sha256(mp4_bytes).hexdigest()

            # 2. HLS video (Weibo) -> hls_media.prepare receives SILENT_VIDEO_MAX_BYTES
            fake_wb_proto = SimpleNamespace(
                credentials=SimpleNamespace(fingerprint="anon", header=lambda _u: None),
                headers={"User-Agent": "Mozilla/5.0"},
                posts=AsyncMock(
                    return_value=[
                        {
                            "source_id": "weibo:5000123456789012",
                            "repost_id": None,
                            "payload": {
                                "site": "weibo",
                                "title": "微博HLS视频",
                                "author": {"name": "作者W"},
                                "text": "HLS简介",
                                "url": "https://weibo.com/123/AbCdEfGhI",
                                "assets": [
                                    {"kind": "video", "uri": "https://cdn.example.com/live.m3u8"}
                                ],
                            },
                        }
                    ]
                ),
            )
            parser._route = AsyncMock(
                return_value=(
                    {"__template_key": "weibo", "enable": True},
                    fake_wb_proto,
                    fake_dy_client,
                    {"User-Agent": "Mozilla/5.0"},
                )
            )
            hls_max_bytes_seen = []

            async def fake_hls_prepare(
                event, ref, post, pos, settings, original, *, files=None, max_bytes=None
            ):
                hls_max_bytes_seen.append(max_bytes)
                assert files is None
                return original, {
                    "namespace": "parser",
                    "source_id": ref["source_id"] + ":assembled:hlsrev",
                    "revision": "e" * 64,
                }

            parser.hls_media.prepare = fake_hls_prepare
            res_hls = await parser.prepare_silent_video(
                ev, "https://weibo.com/123/AbCdEfGhI"
            )
            assert res_hls["state"] == "available"
            assert res_hls["source_id"] == "weibo:5000123456789012:assembled:hlsrev"
            assert hls_max_bytes_seen == [SILENT_VIDEO_MAX_BYTES]
        finally:
            await fake_dy_client.aclose()
    finally:
        await parser.close()
        await images.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_reuse_same_scope_media_prefers_newest_rows_beyond_128_limit(tmp_path):
    """After >128 media items accumulate in one chat, recent videos must still be reused."""
    video_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"R" * 128
    http_calls = []

    async def serve(request):
        http_calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(video_bytes))},
            content=video_bytes,
        )

    db = SQLiteDatabase(str(tmp_path / "many.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    images = SourceImages(
        sources, root=tmp_path / "media", transport=httpx.MockTransport(serve)
    )
    try:
        # Insert 135 older distinct media records in the same scope
        for idx in range(135):
            ev_old = _make_event(
                message_id=str(1000 + idx),
                sender_id="10001",
                components=[
                    Video(
                        file=f"old_{idx}.mp4",
                        url=f"https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=OLD_{idx}&rkey=r0",
                    )
                ],
            )
            obs_old = SourceManager.freeze(ev_old)
            await sources.record(obs_old)
            await images.resource(ev_old, str(1000 + idx), obs_old.revision, 0, kind="video")

        before_recent = len(http_calls)
        assert before_recent == 135

        # Record a 136th video (outside oldest-128 window!)
        ev_recent_1 = _make_event(
            message_id="2001",
            sender_id="10001",
            components=[
                Video(
                    file="recent.mp4",
                    url="https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=RECENT_FID&rkey=NEW_A",
                )
            ],
        )
        obs_r1 = SourceManager.freeze(ev_recent_1)
        await sources.record(obs_r1)
        res_r1 = await images.resource(ev_recent_1, "2001", obs_r1.revision, 0, kind="video")
        assert len(http_calls) == before_recent + 1

        # Re-send same fileid with rotated rkey -> MUST reuse newest row (0 extra HTTP calls)
        ev_recent_2 = _make_event(
            message_id="2002",
            sender_id="10001",
            components=[
                Video(
                    file="recent.mp4",
                    url="https://multimedia.nt.qq.com.cn/download?appid=1413&fileid=RECENT_FID&rkey=NEW_B",
                )
            ],
        )
        obs_r2 = SourceManager.freeze(ev_recent_2)
        await sources.record(obs_r2)
        res_r2 = await images.resource(ev_recent_2, "2002", obs_r2.revision, 0, kind="video")
        assert len(http_calls) == before_recent + 1
        assert res_r2.sha256 == res_r1.sha256
    finally:
        await images.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_silent_video_prepare_action_to_direct_overview_and_companion_hooks_prepare_seam(
    tmp_path, monkeypatch
):
    """End-to-end seam: prepare_silent_video -> real CompanionHooks.prepare_action ->
    SourceVisuals.prepare_videos (direct_overview with parser ImageURLPart frames) ->
    real CompanionHooks.prepare / _prepare runs in full and validates platform context_source_ids.
    """
    from astrbot.core import companion_hooks as ch_mod
    from astrbot.core.agent.message import ImageURLPart
    from astrbot.core.companion.consolidation_schedule import build_domain_event
    from astrbot.core.companion.manager import CompanionManager
    from astrbot.core.companion.memory_references import MemoryReferences
    from astrbot.core.companion.soul.service import SoulService
    from astrbot.core.companion.soul.store import SoulStateStore
    from astrbot.core.companion_hooks import CompanionHooks
    from astrbot.core.message.components import Image as MsgImage
    from astrbot.core.utils.source_video import PreparedVideo
    from astrbot.core.utils.source_visual import VisualFrame

    owner_id = "200"
    self_id = "100"
    persona = "Gemini"
    owner_dm = (
        f'["aiocqhttp","default","{self_id}","{persona}","FriendMessage","{owner_id}"]'
    )

    db = SQLiteDatabase(str(tmp_path / "seam_e2e.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    images = SourceImages(sources, root=tmp_path / "media")
    soul = SoulService(store=SoulStateStore(tmp_path / "soul_seam.db"))

    async def read_source(message_id, *, event, revision=None):
        return await sources.read(event, message_id, revision=revision)

    main_provider = SimpleNamespace(
        get_model=lambda: "vision-chat",
        provider_config={"modalities": ["text", "image"]},
    )

    ctx = SimpleNamespace(
        instance_id="seam-inst",
        sources=sources,
        read_source=read_source,
        companion_soul=soul,
        companion_images=images,
        companion_actions=SimpleNamespace(_closed=False),
        companion_configuration={
            "identity": {"owner_ids": [owner_id]},
            "memory": {
                "enabled": True,
                "memory_injection": {"enabled": True},
            },
            "capability_activation": {"parser": True, "video": True},
            "video": {
                "enabled": True,
                "mode": "auto",
                "video_caption_provider_id": "main_vision",
            },
            "parser": {
                "source_max_size": 300,
                "parsers_template": [
                    {"__template_key": "bilibili", "enable": True, "use_proxy": False}
                ],
            },
        },
        get_config=lambda _origin=None: {"timezone": "Asia/Shanghai"},
        get_data_dir=lambda: str(tmp_path),
        get_provider_by_id=lambda pid: main_provider if pid == "main_vision" else None,
    )
    companion = CompanionManager(ctx)
    ctx.companion = companion
    refs = MemoryReferences(ctx)
    refs.initialize()
    ctx.memory_references = refs
    hooks = CompanionHooks(ctx)
    ctx.companion_hooks = hooks
    visual = SourceVisuals(ctx, images)
    ctx.companion_visual = visual
    parser = HostParser(ctx)
    parser.initialize()
    ctx.companion_parser = parser

    monkeypatch.setattr(
        ch_mod.HostSpeech, "configured_for", AsyncMock(return_value=None)
    )

    prepare_action_calls = []
    real_prepare_action = hooks.prepare_action

    async def tracked_prepare_action(event):
        prepare_action_calls.append(str(event.message_obj.message_id))
        return await real_prepare_action(event)

    hooks.prepare_action = tracked_prepare_action

    # Valid 1x1 PNG frame on disk (real PIL-encoded CRC-valid PNG for direct_overview + video_result)
    import io as _io

    from PIL import Image as _PilImage

    _png_buf = _io.BytesIO()
    _PilImage.new("RGB", (1, 1), (255, 0, 0)).save(_png_buf, format="PNG")
    png_bytes = _png_buf.getvalue()
    frame_file = tmp_path / "overview_frame_0.png"
    frame_file.write_bytes(png_bytes)
    frame_sha = hashlib.sha256(png_bytes).hexdigest()

    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"S" * 128
    mp4_tmp = tmp_path / "seam.mp4"
    mp4_tmp.write_bytes(mp4_bytes)

    fake_protocol = SimpleNamespace(
        credentials=SimpleNamespace(fingerprint="anon", header=lambda _u: None),
        video=AsyncMock(
            return_value={
                "source_id": "bilibili:BV19jkXz8EL7:p1",
                "payload": {
                    "site": "bilibili",
                    "title": "端到端联调视频",
                    "author": {"name": "UP主S", "user_id": "789"},
                    "text": "简介",
                    "url": "https://www.bilibili.com/video/BV19jkXz8EL7",
                    "page": 1,
                    "duration": 12,
                    "assets": [],
                    "original": {
                        "bvid": "BV19jkXz8EL7",
                        "aid": 333,
                        "pages": [{"cid": 444, "page": 1}],
                    },
                },
            }
        ),
    )
    parser._route = AsyncMock(
        return_value=(
            {"__template_key": "bilibili", "enable": True},
            fake_protocol,
            SimpleNamespace(),
            {"User-Agent": "Mozilla/5.0"},
        )
    )

    derived_ids = []

    async def fake_bili_prepare(
        event,
        ref,
        post,
        settings,
        *,
        route=None,
        audio_only=False,
        files=None,
        max_bytes=None,
    ):
        job_id = ref["source_id"]
        rev = "seamrev1"
        owned = await images.action_resource(
            event,
            "parser_mux",
            job_id,
            rev,
            AsyncMock(return_value=mp4_tmp),
            authorize=AsyncMock(return_value=True),
            consume=False,
        )
        derived_id = f"{job_id}:assembled:{rev}"
        observed = await sources.observe_external_source(
            event,
            "parser",
            derived_id,
            {
                "source_kind": "parser_assembled_media",
                "site": "bilibili",
                "author": post["author"],
                "text": post["text"],
                "url": post["url"],
                "dependencies": [ref],
                "assets": [{"kind": "video", "uri": f"owned://{owned.sha256}"}],
                "artifact": {
                    "namespace": "parser_mux",
                    "job_id": job_id,
                    "revision": rev,
                },
            },
        )
        derived_ids.append(derived_id)
        return owned, {
            "namespace": "parser",
            "source_id": derived_id,
            "revision": observed["revision"],
        }

    parser.bilibili_media.prepare = fake_bili_prepare

    probe_calls = []
    video_frame_calls = []

    async def fake_probe(
        event, source_id, revision, position, *, kind, namespace="platform"
    ):
        probe_calls.append((namespace, source_id, revision, position, kind))
        return {"duration_ms": 12000, "has_audio": False}

    async def fake_video_frames(
        event,
        source_id,
        revision,
        position,
        *,
        namespace="platform",
        start_ms=0,
        end_ms=None,
        sample_count=None,
        **_kwargs,
    ):
        video_frame_calls.append((namespace, source_id, revision, position, sample_count))
        # Verify real SourceImages.resource lookup works under the parser namespace.
        owned_res = await images.resource(
            event,
            source_id,
            revision,
            position,
            kind="video",
            namespace=namespace,
        )
        return PreparedVideo(
            original_path=owned_res.path,
            original_sha256=owned_res.sha256,
            frames=(
                VisualFrame(
                    path=frame_file,
                    sha256=frame_sha,
                    media_type="image/png",
                    width=1,
                    height=1,
                    index=0,
                    start_ms=0.0,
                    duration_ms=1000.0,
                ),
            ),
            source_frame_count=1,
            has_audio=False,
            origin_ms=0.0,
            start_ms=float(start_ms or 0),
            end_ms=end_ms,
            coverage="sampled_overview",
        )

    images.probe = fake_probe
    images.video_frames = fake_video_frames

    def _build_dm_event(message_id: str, text: str, *, components=None):
        ev = build_domain_event(ctx, owner_dm)
        ev.message_obj.message_id = message_id
        ev.message_obj.sender.user_id = owner_id
        ev.message_obj.sender.nickname = "Owner"
        ev.message_obj.timestamp = 1700000000
        ev.message_obj.message = (
            list(components) if components is not None else [Plain(text)]
        )
        ev.message_obj.raw_message = {
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "user_id": owner_id,
            "self_id": self_id,
            "message_id": message_id,
        }
        ev.message_str = text
        ev.get_message_str = lambda: text
        ev.get_sender_id = lambda: owner_id
        ev.get_sender_name = lambda: "Owner"
        ev.get_self_id = lambda: self_id
        ev.is_private_chat = lambda: True
        ev.set_extra("_trace_persona_id", persona)
        return ev

    try:
        # Scenario 1: Bare private-chat Bilibili link -> direct_overview -> CompanionHooks.prepare
        url = "https://www.bilibili.com/video/BV19jkXz8EL7"
        ev1 = _build_dm_event("901", url)
        obs1 = SourceManager.freeze(ev1)
        await sources.record(obs1)
        req1 = ProviderRequest(prompt=url, extra_user_content_parts=[])

        await ama._collect_private_link_videos(ev1, req1, ctx)
        await ama._prepare_bound_media(
            ev1,
            req1,
            main_provider,
            ctx,
            ama._MediaPreparationBudget(10.0),
        )

        # prepare_silent_video bootstrapped prepare_action, setting owner but NOT filter factory
        assert prepare_action_calls == ["901"]
        assert ev1.get_extra("_companion_hook_owner") is hooks
        assert ev1.get_extra("_companion_prepared") is not None
        assert ev1.get_extra("_companion_filter_factory") is None
        assert ev1.get_extra("_source_image_owner") is images
        assert probe_calls[-1][0] == "parser"
        assert video_frame_calls[-1][0] == "parser"

        frame_parts_1 = [
            p for p in req1.extra_user_content_parts if isinstance(p, ImageURLPart)
        ]
        assert len(frame_parts_1) == 1
        assert frame_parts_1[0].image_url.url == str(frame_file)
        assert len(frame_parts_1[0].source_images) == 1
        assert frame_parts_1[0].source_images[0].namespace == "parser"
        assert frame_parts_1[0].source_images[0].source_id == derived_ids[-1]
        from astrbot.core.source_visuals import VIDEO_FOLLOWUP_GUIDANCE

        overview_texts_1 = [
            p.text for p in req1.extra_user_content_parts if isinstance(p, TextPart)
        ]
        assert any(
            '"namespace":"parser"' in t
            and '"duration_ms":12000' in t
            and VIDEO_FOLLOWUP_GUIDANCE in t
            for t in overview_texts_1
        )

        # OnLLMRequestEvent runs real CompanionHooks.prepare -> _prepare in full
        parts_before_prepare = len(req1.extra_user_content_parts)
        await hooks.prepare(ev1, req1)

        assert not ev1.is_stopped()
        assert callable(ev1.get_extra("_companion_filter_factory"))
        assert ev1.get_extra("llm_response_filter_enabled") is True
        assert ev1.get_extra("_companion_evidence_part") is not None
        assert req1.system_prompt
        assert len(req1.extra_user_content_parts) > parts_before_prepare
        assert req1.context_source_ids == ()
        assert any(
            isinstance(p, ImageURLPart)
            and p.source_images
            and p.source_images[0].namespace == "parser"
            for p in req1.extra_user_content_parts
        )

        # Subsequent hooks.prepare after _companion_filter_factory is set must short-circuit idempotently
        parts_after_prepare = len(req1.extra_user_content_parts)
        await hooks.prepare(ev1, req1)
        assert len(req1.extra_user_content_parts) == parts_after_prepare

        # Post-LLM follow-up tool seam: real CatCompanionPlugin.read_video -> real CompanionMemoryTools
        # -> real SourceManager.read_external_source("parser") -> real SourceVisuals.video_result("parser")
        from mcp.types import ImageContent

        from astrbot.core.agent.tool_result import HostToolResult
        from astrbot.core.companion.memory_tools import CompanionMemoryTools
        from data.plugins.astrbot_plugin_cat_companion.main import CatCompanionPlugin

        ev1.set_extra("_companion_chat_provider", main_provider)
        plugin = object.__new__(CatCompanionPlugin)
        plugin.context = ctx
        plugin.memory = CompanionMemoryTools(ctx)
        plugin.services = SimpleNamespace(visual=visual, audio=None)

        derived_ref = frame_parts_1[0].source_images[0]
        followup_result = await plugin.read_video(
            ev1,
            derived_ref.source_id,
            derived_ref.revision,
            0,
            start_ms=1000,
            end_ms=5000,
            sample_count=2,
        )
        assert isinstance(followup_result, HostToolResult)
        assert any(isinstance(item, ImageContent) for item in followup_result.content)
        assert followup_result.content_sources[0][0].namespace == "parser"
        assert followup_result.content_sources[1][0].namespace == "parser"
        assert followup_result.content_sources[1][0].source_id == derived_ref.source_id
        assert followup_result.image_resources[1].path == frame_file

        # Duplicate follow-up window read must fail closed via _video_followup_reads
        with pytest.raises(ValueError, match="already read"):
            await plugin.read_video(
                ev1,
                derived_ref.source_id,
                derived_ref.revision,
                0,
                start_ms=1000,
                end_ms=5000,
                sample_count=2,
            )
        # Wrong revision must still fail closed
        with pytest.raises(ValueError, match="unavailable"):
            await plugin.read_video(ev1, derived_ref.source_id, "0" * 64, 0)

        # Scenario 2: Co-existing platform image binding + parser direct_overview ImageURLPart frames
        # Forces SourceImages.request_references() to inspect BOTH platform image URLs and
        # parser video frame paths; only the platform source may enter context_source_ids.
        plat_img_file = tmp_path / "platform_photo.png"
        plat_img_file.write_bytes(png_bytes)
        ev2 = _build_dm_event(
            "902",
            url,
            components=[MsgImage(file=str(plat_img_file)), Plain(url)],
        )
        obs2 = SourceManager.freeze(ev2)
        await sources.record(obs2)
        req2 = ProviderRequest(
            prompt=url,
            image_urls=[str(plat_img_file)],
            extra_user_content_parts=[],
        )
        ev2.set_extra("_source_image_owner", images)
        ev2.set_extra(
            "_source_image_bindings",
            ((str(plat_img_file), "902", obs2.revision, 0),),
        )

        await ama._collect_private_link_videos(ev2, req2, ctx)
        await ama._prepare_bound_media(
            ev2,
            req2,
            main_provider,
            ctx,
            ama._MediaPreparationBudget(10.0),
        )
        assert prepare_action_calls == ["901", "902"]
        assert ev2.get_extra("_companion_hook_owner") is hooks
        assert ev2.get_extra("_companion_filter_factory") is None

        await hooks.prepare(ev2, req2)

        assert not ev2.is_stopped()
        assert callable(ev2.get_extra("_companion_filter_factory"))
        assert ev2.get_extra("_companion_evidence_part") is not None
        # Only platform message 902 enters context_source_ids; parser video frames do not.
        assert req2.context_source_ids == (("902", obs2.revision),)
        assert all(
            not sid.startswith("bilibili:") for sid, _ in req2.context_source_ids
        )
    finally:
        await parser.close()
        await visual.close()
        await images.close()
        await db.engine.dispose()


def test_enable_private_auto_parse_schema_synced():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    core_schema = json.loads(
        (root / "astrbot/core/resources/companion_schema.json").read_text(
            encoding="utf-8"
        )
    )
    plugin_schema = json.loads(
        (
            root / "data/plugins/astrbot_plugin_cat_companion/_conf_schema.json"
        ).read_text(encoding="utf-8")
    )
    core_items = core_schema["parser"]["items"]
    plugin_items = plugin_schema["parser"]["items"]
    assert "enable_private_auto_parse" in core_items
    assert "enable_private_auto_parse" in plugin_items
    assert plugin_items["enable_private_auto_parse"] == core_items["enable_private_auto_parse"]
    assert plugin_items["enable_private_auto_parse"]["type"] == "bool"
    assert plugin_items["enable_private_auto_parse"]["default"] is False
    plugin_keys = list(plugin_items.keys())
    assert (
        plugin_keys.index("enable_private_auto_parse")
        == plugin_keys.index("enable_reply_parse") + 1
    )


@pytest.mark.asyncio
async def test_source_images_reuses_frozen_local_path_for_opaque_video_filename(tmp_path):
    """Opaque NapCat/OneBot video filenames (empty url, relative file, absolute path)
    must reuse the frozen local file rather than failing as unresolvable opaque media.
    """
    from astrbot.core.source_images import ResourceSizeError

    db = SQLiteDatabase(str(tmp_path / "opaque_local_video.sqlite"))
    await db.initialize()
    sources = SourceManager(db)
    images = SourceImages(sources, root=tmp_path / "media")

    local_video = tmp_path / "napcat_opaque_clip.mp4"
    payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"Q" * 1024
    local_video.write_bytes(payload)

    ev = _make_event(
        message_id="801",
        group_id="",
        components=[Video(file="opaque_clip.mp4", url="", path=str(local_video))],
    )
    obs = SourceManager.freeze(ev)
    await sources.record(obs)

    try:
        # Must respect max_bytes (fail closed) even on local candidate reuse
        with pytest.raises(ResourceSizeError):
            await images.resource(
                ev, "801", obs.revision, 0, kind="video", max_bytes=64
            )

        res = await images.resource(
            ev, "801", obs.revision, 0, kind="video", max_bytes=10 * 1024 * 1024
        )
        assert res.size == len(payload)
        assert res.sha256 == hashlib.sha256(payload).hexdigest()

        # If the frozen local file is missing, opaque video still fails closed cleanly
        missing_video = tmp_path / "does_not_exist.mp4"
        ev_missing = _make_event(
            message_id="802",
            group_id="",
            components=[
                Video(file="missing_clip.mp4", url="", path=str(missing_video))
            ],
        )
        ev_missing.bot = SimpleNamespace(call_action=AsyncMock())
        obs_missing = SourceManager.freeze(ev_missing)
        await sources.record(obs_missing)
        with pytest.raises(
            ValueError, match="Opaque media has no configured platform resolver"
        ):
            await images.resource(
                ev_missing, "802", obs_missing.revision, 0, kind="video"
            )
    finally:
        await images.close()
        await db.engine.dispose()
