import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from curl_cffi import CurlOpt

from astrbot.core.external_parser.failures import failure_message, media_error_code
from astrbot.core.external_parser.service import HostParser
from astrbot.core.source_images import SourceImages, logger


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["bilibili", "xiaoheihe"])
async def test_parser_routes_isolate_environment_proxy_policy(monkeypatch, site):
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.invalid:8080")
    site_options = {"__template_key": site, "use_proxy": True}
    settings = {"parsers_template": [site_options]}
    context = SimpleNamespace(
        sources=SimpleNamespace(external_source_policies={}),
        companion_actions=SimpleNamespace(),
        companion_images=SimpleNamespace(release_client=AsyncMock()),
        companion_hooks=SimpleNamespace(),
    )
    parser = HostParser(context)
    try:
        options, env_protocol, env_client, env_headers = await parser._route(
            settings, site
        )
        assert options is site_options
        site_options["use_proxy"] = False
        settings["proxy"] = "http://configured-proxy.invalid:8080"
        options, direct_protocol, direct_client, direct_headers = await parser._route(
            settings, site
        )
        assert options is site_options
        assert env_client.trust_env is True
        assert direct_client.trust_env is False
        assert not direct_client._mounts
        assert direct_client is not env_client
        assert direct_protocol is not env_protocol
        assert await parser._route(settings, site) == (
            site_options,
            direct_protocol,
            direct_client,
            direct_headers,
        )
        if site == "xiaoheihe":
            session = direct_client._transport._session
            assert not session.proxies
            assert session.curl_options[CurlOpt.PROXY] == ""
        site_options["use_proxy"] = True
        _, _, explicit_client, _ = await parser._route(settings, site)
        assert explicit_client.trust_env is True
        assert explicit_client is not env_client
        del settings["proxy"]
        assert await parser._route(settings, site) == (
            site_options,
            env_protocol,
            env_client,
            env_headers,
        )
    finally:
        await parser.close()


class MediaStream(httpx.AsyncByteStream):
    def __init__(self, finish):
        self.finish = finish

    async def __aiter__(self):
        yield b"data"
        await self.finish()


@pytest_asyncio.fixture
async def media_source(tmp_path, monkeypatch):
    source = {
        "state": "available",
        "revision": "rev",
        "payload": {
            "assets": [
                {
                    "kind": "video",
                    "uri": "https://primary.invalid/video?token=private-query",
                    "backup_uris": ["https://backup.invalid/video"],
                },
            ],
        },
    }
    session = SimpleNamespace(get=AsyncMock(return_value=None))
    sources = SimpleNamespace(
        database=SimpleNamespace(get_db=lambda: nullcontext(session)),
        _scope=lambda event: "scope",
        read_external_source=AsyncMock(return_value=source),
    )
    monkeypatch.setattr(logger, "propagate", True)
    images = SourceImages(sources, root=tmp_path)
    try:
        yield images
    finally:
        await images.close()


def _dummy_event():
    extras = {}
    return SimpleNamespace(
        unified_msg_origin="test",
        get_extra=lambda k, default=None: extras.get(k, default),
        set_extra=lambda k, v: extras.__setitem__(k, v),
    )


@pytest.mark.asyncio
async def test_source_images_read_timeout_cleans_part_and_retries_backup(
    media_source, caplog
):
    requests = []

    async def stall():
        assert list(media_source.root.glob(".part-*"))
        raise httpx.ReadTimeout("private-exception-detail")

    async def serve(request):
        requests.append(request)
        if request.url.host == "primary.invalid":
            return httpx.Response(
                200, headers={"Content-Length": "8"}, stream=MediaStream(stall)
            )
        assert len(list(media_source.root.glob(".part-*"))) == 1
        return httpx.Response(200, content=b"complete")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        async with media_source.temporary_resource(
            _dummy_event(),
            "video",
            "rev",
            0,
            kind="video",
            namespace="parser",
            client=client,
            timeout=280,
        ) as resource:
            assert resource.path.read_bytes() == b"complete"

    assert [request.url.host for request in requests] == [
        "primary.invalid",
        "backup.invalid",
    ]
    for request in requests:
        assert request.extensions["timeout"] == {
            "connect": 15.0,
            "read": 30.0,
            "write": 30.0,
            "pool": 15.0,
        }
    assert not list(media_source.root.glob(".part-*"))
    (retry,) = [
        message for message in caplog.messages if "transfer retrying" in message
    ]
    assert "host=https://primary.invalid attempt=1/2" in retry
    assert "elapsed=" in retry and "remaining=" in retry
    assert "received_bytes=0 content_length=8" in retry
    assert "error=ReadTimeout" in retry
    assert "private-" not in retry


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code", "hint"),
    [
        (httpx.ConnectTimeout, "media_connect_timeout", "连接媒体下载节点超时"),
        (httpx.ReadTimeout, "media_read_timeout", "返回媒体数据超时"),
        (httpx.PoolTimeout, "media_timeout", "获取媒体超时"),
    ],
)
async def test_exhausted_download_identifies_last_phase_without_credentials(
    media_source, caplog, error, code, hint
):
    hosts = []

    async def serve(request):
        hosts.append(request.url.host)
        if len(hosts) == 1:
            raise httpx.ConnectError("private-exception-detail")
        raise error("private-exception-detail")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        with pytest.raises(ValueError) as raised:
            async with media_source.temporary_resource(
                _dummy_event(),
                "video",
                "rev",
                0,
                kind="video",
                namespace="parser",
                client=client,
                timeout=280,
                attempts=3,
            ):
                pytest.fail("Unexpected media after transport failures")
    assert hosts == ["primary.invalid", "backup.invalid", "primary.invalid"]
    assert not list(media_source.root.glob(".part-*"))
    assert (
        media_error_code(raised.value)
        == media_error_code(error("private-detail"))
        == code
    )
    message = failure_message("media_unavailable", code)
    assert hint in message
    assert "private-" not in message + str(raised.value) + caplog.text


@pytest.mark.asyncio
async def test_source_images_deadline_stops_transfer_and_caps_each_phase(
    media_source, caplog
):
    requests = []
    budget = 0.5
    loop = asyncio.get_running_loop()

    async def stall():
        await asyncio.Event().wait()

    async def serve(request):
        requests.append(request)
        return httpx.Response(
            200, headers={"Content-Length": "8"}, stream=MediaStream(stall)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        started = loop.time()
        with pytest.raises(ValueError, match="transfer deadline expired"):
            async with media_source.temporary_resource(
                _dummy_event(),
                "video",
                "rev",
                0,
                kind="video",
                namespace="parser",
                client=client,
                timeout=budget,
            ):
                pytest.fail("Transfer completed after stalling")
        assert loop.time() - started >= budget

    (request,) = requests
    phases = request.extensions["timeout"]
    assert set(phases) == {"connect", "read", "write", "pool"}
    assert all(0 < value <= budget for value in phases.values())
    assert not list(media_source.root.glob(".part-*"))
    (failure,) = [
        message for message in caplog.messages if "transfer failed" in message
    ]
    assert "host=https://primary.invalid attempt=1/2" in failure
    assert "remaining=0.000s" in failure
    assert "received_bytes=0 content_length=8" in failure
    assert "error=TimeoutError" in failure
    assert all("transfer retrying" not in message for message in caplog.messages)


def test_kuaishou_nested_photo_and_failure_message():
    from astrbot.core.external_parser.kuaishou import KuaishouProtocol

    doc = {
        "defaultClient": {
            "VisionVideoDetailPhoto:3xabc": {
                "photo": {
                    "photoId": "3xabc",
                    "caption": "hello",
                    "userName": "author",
                    "userId": "42",
                    "mainMvUrls": [{"url": "https://cdn.invalid/v.mp4"}],
                }
            }
        }
    }
    posts = KuaishouProtocol._project(doc, "3xabc")
    assert len(posts) == 1
    assert posts[0]["source_id"] == "kuaishou:3xabc"
    assert posts[0]["payload"]["assets"][0]["uri"] == "https://cdn.invalid/v.mp4"
    msg = failure_message("site_read_failed", "kuaishou_photo_identity_unavailable")
    assert "快手" in msg
