"""Offline safety and compatibility contracts for the post-audit changes."""

from zipfile import ZIP_DEFLATED, ZipFile

import pytest


@pytest.mark.parametrize(
    "entries,expected",
    [
        (["repo/sub/only.py"], "repo"),
        (["repo/sub/a.py", "repo/sub/b.py"], "repo"),
        (["repo/", "repo/sub/", "repo/sub/a.py"], "repo"),
        (["repo/main.py", "README"], ""),
        (["one/a", "two/b"], ""),
    ],
)
def test_archive_keeps_inner_directories(entries, expected):
    from astrbot.core.zip_updater import _RepoZipUpdater

    assert _RepoZipUpdater._resolve_archive_root_dir(entries) == expected


@pytest.mark.parametrize(
    "entries",
    [
        ["repo/Pack/a.py", "repo/pack/a.py"],
        ["repo/file", "repo/file/sub"],
        ["repo/data/sub", "repo/data"],
        ["repo/file", "repo/./file"],
    ],
)
def test_zip_conflicts_fail_before_writing_any_member(entries, tmp_path):
    from astrbot.core.utils.archive import validate_archive

    with ZipFile(tmp_path / "demo.zip", "w") as z:
        for name in entries:
            z.writestr(name, "small")
    with ZipFile(tmp_path / "demo.zip") as z, pytest.raises(ValueError):
        validate_archive(z)


def test_zip_expansion_ratio_is_bounded(tmp_path):
    from astrbot.core.utils.archive import validate_archive

    with ZipFile(tmp_path / "demo.zip", "w", compression=ZIP_DEFLATED) as z:
        z.writestr("large.txt", b"0" * (2 * 1024 * 1024))
    with ZipFile(tmp_path / "demo.zip") as z, pytest.raises(ValueError, match="ratio"):
        validate_archive(z)


def test_windows_mcp_runtime_inheritance_does_not_forward_credentials(monkeypatch):
    from astrbot.core.agent.mcp_client import _merge_environment_variables

    for key in (
        "NO_PROXY",
        "PYTHONUTF8",
        "PROGRAMFILES(X86)",
        "COMMONPROGRAMFILES",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "PYTHONIOENCODING",
    ):
        monkeypatch.setenv(key, "runtime")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTP_PROXY", "http://user:secret@proxy.invalid")
    monkeypatch.setenv("SHIPYARD_ACCESS_TOKEN", "owner-only")
    result = {
        k.lower(): v
        for k, v in _merge_environment_variables({"No_proxy": "explicit"}).items()
    }
    assert result["no_proxy"] == "explicit"
    assert result["https_proxy"] == "http://127.0.0.1:7890"
    assert result["pythonutf8"] == result["programfiles(x86)"] == "runtime"
    assert "shipyard_access_token" not in result and "http_proxy" not in result


def test_invalid_moderation_regex_falls_back_to_literal():
    from astrbot.core.pipeline.content_safety_check.strategies.keywords import (
        KeywordsStrategy,
    )

    strategy = KeywordsStrategy(["[invalid", "valid[0-9]"])
    assert not strategy.check("x[invalid")[0]
    assert not strategy.check("valid2")[0]
    assert strategy.check("ordinary input")[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("responses", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["rate", "timeout", "usage"])
async def test_openai_global_request_budget(monkeypatch, responses, stream, failure):
    from types import SimpleNamespace

    import httpx

    from astrbot.core.provider.sources import request_retry
    from astrbot.core.provider.sources.openai_responses_source import (
        ProviderOpenAIResponses,
    )
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)
    cls = ProviderOpenAIResponses if responses else ProviderOpenAIOfficial
    provider = cls(
        provider_config={
            "key": ["one", "two"],
            "id": "offline",
            "type": "openai_chat_completion",
            "model": "test",
        },
        provider_settings={},
    )
    calls = []

    class RateLimitError(Exception):
        status_code = 429

    def client(key):
        async def create(**kwargs):
            calls.append((key, kwargs["stream"]))
            if failure == "timeout":
                raise httpx.ReadTimeout("test")
            exc = RateLimitError()
            if failure == "usage":
                exc.usage = SimpleNamespace(total=2)
            raise exc

        api = SimpleNamespace(create=create)
        return SimpleNamespace(chat=SimpleNamespace(completions=api), responses=api)

    try:
        provider.set_key("two")
        assert provider.get_keys() == ["one", "two"]
        monkeypatch.setattr(provider, "_client_for_key", client)
        with pytest.raises((RateLimitError, httpx.ReadTimeout)):
            if stream:
                async for _ in provider.text_chat_stream(
                    prompt="test", request_max_retries=3
                ):
                    pytest.fail("unexpected emitted response")
            else:
                await provider.text_chat(prompt="test", request_max_retries=3)
        assert len(calls) == (1 if failure == "usage" else 3)
        assert calls[0] == ("two", stream)
        if failure == "rate":
            assert calls[1] == ("one", stream)
        assert provider.get_keys() == ["one", "two"]
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_gemini_history_handles_non_inline_audio_and_dict_arguments():
    from astrbot.core.provider.sources.gemini_source import (
        ProviderGoogleGenAI,
        _GenerationAttempts,
    )

    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.api_keys = ["one", "two"]
    provider.set_key("two")
    assert _GenerationAttempts(provider, None, 3).keys == ["two", "one"]
    assert provider.get_keys() == ["one", "two"]
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "test"},
                {"type": "audio_url"},
                {
                    "type": "audio_url",
                    "audio_url": {"url": "https://audio.invalid/path"},
                },
                {
                    "type": "audio_url",
                    "audio_url": {"url": "data:audio/wav;base64,YQ=="},
                },
                {"type": "audio_url", "audio_url": {"url": "data:audio/wav;base64,!!"}},
                {"type": "missing"},
                None,
            ],
        },
        {
            "role": "assistant",
            "tool_calls": [
                {"function": {"name": "ok", "arguments": {"count": 1}}},
                {"function": {"name": "broken", "arguments": "{"}},
                None,
            ],
        },
        {"role": "tool", "name": "ok", "content": "done"},
    ]
    result = await provider._prepare_conversation({"messages": messages})
    assert result[0].parts[0].text == "test"
    assert result[0].parts[3].inline_data.data == b"a"
    assert len(result[1].parts) == 1
    assert result[1].parts[0].function_call.args == {"count": 1}
    assert result[2].parts[0].function_response.name == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_gemini_one_attempt_allows_a_single_capability_change(stream):
    from types import SimpleNamespace

    from google.genai.errors import APIError

    from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI

    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.model_name = "test"
    provider.safety_settings = []
    requests = []

    async def reject(config, **kwargs):
        requests.append(config.system_instruction)
        raise APIError(
            400, {"error": {"message": "Developer instruction is not enabled"}}
        )

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content=reject, generate_content_stream=reject)
    )
    options = dict(
        payloads={
            "model": "test",
            "messages": [
                {"role": "system", "content": "persona"},
                {"role": "user", "content": "hello"},
            ],
        },
        tools=None,
        request_max_retries=1,
    )
    with pytest.raises(APIError):
        if stream:
            async for _ in provider._query_stream(**options):
                pytest.fail("unexpected output")
        else:
            await provider._query(**options)
    assert requests == ["persona", None]


@pytest.mark.asyncio
async def test_error_dream_retries_after_digest_refresh(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from astrbot.core.companion.soul.service import SoulService
    from astrbot.core.companion.soul.store import SoulStateStore
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.provider.sources import request_retry

    monkeypatch.setattr(request_retry, "_BACKGROUND_FAILURES", {})
    context = SimpleNamespace(
        get_config=lambda: {"timezone": "UTC"},
        persona_manager=SimpleNamespace(
            get_persona_v3_by_id=lambda _: {"prompt": "cat"}
        ),
    )
    service = SoulService(context, store=SoulStateStore(":memory:"))
    provider = SimpleNamespace(
        provider_config={"id": "mock"},
        text_chat=AsyncMock(
            return_value=LLMResponse(role="err", completion_text="must-not-be-saved")
        ),
    )
    records = [{"memory_id": "m1", "summary": "rain", "scope_tag": "owner_private"}]
    monkeypatch.setattr(
        service, "_resolve_dream_provider", AsyncMock(return_value=provider)
    )
    monkeypatch.setattr(service, "_dream_records", AsyncMock(return_value=records))
    monkeypatch.setattr(service, "_notify_living_dream_update", Mock())
    monkeypatch.setattr(service.sleep, "_validate_dreams", None)
    now = 1800000000
    try:
        result = await service.maybe_run_sleep_cycle(
            persona_id="cat", domain="private-test", now_ts=now
        )
        assert (
            not result["dream"] and request_retry._BACKGROUND_FAILURES["mock"][0] == 1
        )
        assert request_retry.order_provider_ids_for_rate_limit(
            ["mock", "ok"], background=True
        ) == ["ok", "mock"]
        assert request_retry.order_provider_ids_for_rate_limit(["mock", "ok"]) == [
            "mock",
            "ok",
        ]
        records[0]["summary"] = "rain and flowers"
        updated = await service.sleep.refresh_frozen_digest(
            persona_id="cat",
            domain="private-test",
            records=records,
            scope_tag="owner_private",
            now_ts=now + 15,
        )
        assert updated["dream_failures"] == 1 and updated["dream_retry_at"] == now + 600
        assert service.sleep.cycle_cached(updated, now + 590)
        assert not service.sleep.cycle_cached(updated, now + 610)
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["private", "keep", "desk"])
async def test_silent_artwork_selection_never_transports(tmp_path, choice):
    from unittest.mock import AsyncMock

    from astrbot.core.companion.soul.share_seam import (
        ArtworkChoice,
        execute_owner_share_handoff,
    )
    from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore

    store = VitalityEventStore(tmp_path / "s.db")
    now = 1800000000
    fact = LifeFact(
        "life:art:drawing_done", "cat", now - 1, "drawing_done", "art", "label"
    )
    store.record_artwork_fact(fact, owner_domain_hash="domain", sha256="a" * 64)
    sender = AsyncMock()
    select = AsyncMock(return_value=ArtworkChoice(choice, "choice"))
    local = AsyncMock(return_value=True)
    result = await execute_owner_share_handoff(
        "cat",
        enabled=True,
        target_is_verified_owner_dm=True,
        adapter_supports_receipt=True,
        local_date="2027-01-15",
        now_ts=now,
        event_store=store,
        generate_fn=select,
        artwork_fn=local,
        transport_fn=sender,
        owner_domain_hash="domain",
        local_artwork_only=True,
    )
    select.assert_awaited_once()
    sender.assert_not_awaited()
    assert local.await_count == int(choice != "private")
    assert result["status"] == ("skipped" if choice == "private" else "local")
    assert store.get_share_receipt("cat", fact.event_id) is None


@pytest.mark.asyncio
async def test_kb_failed_commits_preserve_catalog_and_disk(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from astrbot.core.knowledge_base import kb_mgr

    monkeypatch.setattr(kb_mgr, "FILES_PATH", str(tmp_path))
    monkeypatch.setattr(kb_mgr, "DB_PATH", tmp_path / "kb.db")
    monkeypatch.setattr(kb_mgr.KBHelper, "initialize", AsyncMock())
    manager = kb_mgr.KnowledgeBaseManager(None)
    await manager._init_kb_database()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(
                AsyncSession,
                "commit",
                AsyncMock(side_effect=RuntimeError("commit failed")),
            )
            with pytest.raises(RuntimeError, match="commit failed"):
                await manager.create_kb("failed", embedding_provider_id="local")
        assert not [f for f in tmp_path.iterdir() if f.is_dir()]
        helper = await manager.create_kb("ok", embedding_provider_id="local")
        key = helper.kb.kb_id
        original = helper.kb_dir / "keep"
        original.write_bytes(b"data")
        with monkeypatch.context() as patch:
            patch.setattr(
                AsyncSession,
                "commit",
                AsyncMock(side_effect=RuntimeError("commit failed")),
            )
            with pytest.raises(RuntimeError, match="commit failed"):
                await manager.delete_kb(key)
            with pytest.raises(RuntimeError, match="commit failed"):
                await manager.update_kb(key, "renamed")
        assert (await manager.get_kb(key)) is helper
        assert original.read_bytes() == b"data"
        assert (
            (await manager.kb_db.get_kb_by_id(key)).kb_name == helper.kb.kb_name == "ok"
        )
        await asyncio.gather(
            manager.update_kb(key, "ok", description="new"),
            manager.update_kb(key, "ok", emoji="x"),
        )
        current = (await manager.get_kb(key)).kb
        record = await manager.kb_db.get_kb_by_id(key)
        assert record.description == current.description == "new"
        assert record.emoji == current.emoji == "x"
        assert record.updated_at == current.updated_at
        assert await manager.delete_kb(key)
        assert await manager.kb_db.get_kb_by_id(key) is None
        assert not original.exists()
    finally:
        await manager.kb_db.close()


@pytest.mark.asyncio
async def test_chunker_counts_utf8_and_document_store_has_wal(tmp_path):
    from sqlalchemy import text

    from astrbot.core.db.vec_db.faiss_impl.document_storage import DocumentStorage
    from astrbot.core.knowledge_base.chunking.recursive import RecursiveCharacterChunker

    def size(value):
        return len(value.encode("utf8"))

    chunker = RecursiveCharacterChunker(
        chunk_size=7, chunk_overlap=3, length_function=size
    )
    for value in ("汉字文本测试内容", "第一段。段落二。 abc", "a🙂b🙂"):
        chunks = await chunker.chunk(value)
        assert chunks and all(0 < size(chunk) <= 7 for chunk in chunks)
        assert "".join(await chunker.chunk(value, chunk_overlap=0)) == value
    with pytest.raises(ValueError, match="single character"):
        await chunker.chunk("🙂", chunk_size=2, chunk_overlap=0)
    store = DocumentStorage(str(tmp_path / "doc.db"))
    await store.connect()
    try:
        async with store.engine.connect() as conn:
            assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
            assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar() == 30000
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_bootstrap_expired_cookie_only(monkeypatch):
    import jwt
    from starlette.requests import Request

    from astrbot.dashboard.api import auth
    from astrbot.dashboard.responses import ApiError

    secret = "offline" * 6
    monkeypatch.setattr(auth, "current_jwt_secret", lambda _: secret)
    expired = jwt.encode({"username": "user", "exp": 1}, secret, algorithm="HS256")
    headers = [(b"cookie", f"{auth.DASHBOARD_JWT_COOKIE_NAME}={expired}".encode())]

    def request():
        return Request({"type": "http", "headers": headers, "query_string": b""})

    assert await auth.optional_system_auth(request()) is None
    headers.append((b"authorization", f"Bearer {expired}".encode()))
    with pytest.raises(ApiError) as caught:
        await auth.optional_system_auth(request())
    assert caught.value.status_code == 401


@pytest.mark.asyncio
async def test_bay_custom_port_requires_configured_credentials_and_no_redirect(
    monkeypatch,
):
    from unittest.mock import MagicMock

    import aiohttp

    from astrbot.dashboard.services import config_service

    opts = {
        "booter": "shipyard_neo",
        "shipyard_neo_endpoint": "http://127.0.0.1:9988",
        "shipyard_neo_access_token": "operator",
    }
    client = MagicMock()
    client.return_value.__aenter__.return_value = MagicMock()
    client.return_value.__aenter__.return_value.get.return_value.__aenter__.return_value.status = 200
    monkeypatch.setattr(aiohttp, "ClientSession", client)
    config = {"provider_settings": {"computer_use_runtime": "sandbox", "sandbox": opts}}
    assert await config_service._validate_neo_connectivity(config) is None
    args, kwargs = client.return_value.__aenter__.return_value.get.call_args
    assert args == ("http://127.0.0.1:9988/health",)
    assert kwargs["allow_redirects"] is False and "headers" not in kwargs
    opts["shipyard_neo_access_token"] = ""
    monkeypatch.setattr(
        config_service.computer_client, "_discover_bay_credentials", lambda _: ""
    )
    assert await config_service._validate_neo_connectivity(config)
    assert client.call_count == 1


def test_onebot_owner_event_requires_complete_identity(monkeypatch):
    from types import SimpleNamespace

    from astrbot.core.companion import life

    monkeypatch.setattr(life, "capability_enabled", lambda *_: True)
    config = {"identity": {"owner_ids": ["11"]}}
    raw = {
        "sub_type": "friend",
        "message_type": "private",
        "post_type": "message",
        "user_id": 11,
        "self_id": 22,
    }
    event = SimpleNamespace(
        is_private_chat=lambda: True,
        get_sender_id=lambda: "11",
        get_self_id=lambda: "22",
        get_platform_name=lambda: "aiocqhttp",
        message_obj=SimpleNamespace(raw_message=raw),
    )
    assert life._owner_private_event(config, event)
    for key in raw:
        event.message_obj.raw_message = {k: v for k, v in raw.items() if k != key}
        assert not life._owner_private_event(config, event)


@pytest.mark.asyncio
async def test_proxy_policy_checks_every_hop_and_respects_bypass(monkeypatch):
    import asyncio
    import socket
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from astrbot.core.utils import public_http

    requests = []
    redirect = None

    class Transport:
        def __init__(self, name):
            self.name = name

        @asynccontextmanager
        async def get(self, url, **kwargs):
            assert kwargs["allow_redirects"] is False
            requests.append((self.name, url, kwargs.get("proxy"), kwargs["headers"]))
            yield SimpleNamespace(
                status=302 if redirect else 200,
                headers={"Location": redirect} if redirect else {},
            )

    resolver = AsyncMock(
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]
    )
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    monkeypatch.setattr(
        public_http,
        "getproxies_environment",
        lambda: {
            "https": "http://user:password@127.0.0.1:7800",
            "no": "public.example",
        },
    )
    async with public_http.public_http_session(
        use_env_proxy=True, trusted_mirror="http://127.0.0.1:9000/simple/"
    ) as client:
        client.direct = Transport("direct")
        client.operator = Transport("operator")
        async with client.get(
            "https://registry.example/index",
            headers={"Authorization": "do-not-forward"},
        ):
            pass
        assert requests[-1][0] == "operator" and requests[-1][2].host == "127.0.0.1"
        assert not requests[-1][3]
        async with client.get("https://public.example/"):
            pass
        assert requests[-1][0] == "direct" and requests[-1][2] is None
        async with client.get("http://127.0.0.1:9000/simple/pip/"):
            pass
        assert requests[-1][0] == "operator" and requests[-1][2] is None
        for address in (
            "http://127.0.0.1:9001/simple/",
            "http://127.0.0.1:9000/admin",
            "http://user@registry.example/a",
            "http://127.0.0.1:9000/simple/%2e%2e/admin",
        ):
            with pytest.raises(ValueError):
                async with client.get(address):
                    pytest.fail("invalid target")
        redirect = "http://127.0.0.1:9000/simple/pip/"
        before = len(requests)
        with pytest.raises(ValueError):
            async with client.get("http://public.example/a"):
                pytest.fail("public redirect to private mirror")
        assert len(requests) == before + 1
        redirect = "https://127.0.0.1/private"
        with pytest.raises(ValueError):
            async with client.get("https://registry.example/a"):
                pytest.fail("unchecked redirect")
        redirect = None
        resolver.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", 0))
        ]
        with pytest.raises(ValueError):
            async with client.get("https://registry.example/a"):
                pytest.fail("unchecked DNS target")


@pytest.mark.parametrize(
    "value",
    [
        "user:secret@proxy.example:8080",
        "https://proxy.example:98765",
        "http://proxy.example:8080?token=secret",
        "https://proxy.example/secret",
    ],
)
def test_mcp_does_not_forward_implicit_proxy_secrets(monkeypatch, value):
    from astrbot.core.agent.mcp_client import _merge_environment_variables

    monkeypatch.setenv("ALL_PROXY", value)
    assert "all_proxy" not in {k.lower() for k in _merge_environment_variables({})}


@pytest.mark.parametrize(
    "host, port, expected",
    [
        (None, None, ("127.0.0.1", 6199)),
        ("127.0.0.1", 6301, ("127.0.0.1", 6301)),
        ("0.0.0.0", None, ("0.0.0.0", 6199)),
        ("", 7373, ("127.0.0.1", 7373)),
    ],
)
def test_onebot_start_preserves_log_handlers_and_config(host, port, expected):
    import logging
    from unittest.mock import MagicMock

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.host = host
    adapter.port = port
    adapter.bot = MagicMock()
    root_handlers = tuple(logging.root.handlers)
    onebot = logging.getLogger("aiocqhttp")
    level = onebot.level
    try:
        adapter.run()
        assert tuple(logging.root.handlers) == root_handlers
        kwargs = adapter.bot.run_task.call_args.kwargs
        assert (kwargs["host"], kwargs["port"]) == expected
    finally:
        onebot.setLevel(level)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_answer_card_transport_failure_finishes_as_undelivered(
    monkeypatch, blocked
):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from aiocqhttp.exceptions import ActionFailed

    from astrbot.core.companion.answer_card import AnswerCardDelivery
    from astrbot.core.pipeline.scheduler import PipelineScheduler
    from astrbot.core.platform_state import PlatformSendBlocked

    event = MagicMock()
    completion = asyncio.get_running_loop().create_future()
    extras = {"_host_execution_completion": completion}
    event.set_extra.side_effect = extras.__setitem__
    event.get_extra.side_effect = extras.get
    event.get_platform_name.return_value = "aiocqhttp"
    event._answer_card_hooks = None
    event.send = AsyncMock(
        side_effect=PlatformSendBlocked("closed")
        if blocked
        else ActionFailed({"retcode": 100})
    )
    delivery = AnswerCardDelivery(None, {})
    monkeypatch.setattr(delivery, "enabled", lambda: True)
    delivery.transform_chain = AsyncMock(return_value="formatted")
    await delivery.attach_delivery_renderer(event, SimpleNamespace(system_prompt=""))
    scheduler = PipelineScheduler.__new__(PipelineScheduler)

    async def direct_send(evt):
        await evt.send("raw")

    scheduler._process_stages = direct_send
    try:
        await scheduler.execute(event)
        delivery.transform_chain.assert_awaited_once_with("raw")
        assert completion.result() == {"state": "failed"}
        assert extras["_host_delivery_done"].result() is False
        assert extras["_host_conversation_reply_accepted"] is False
    finally:
        await delivery.close()


def test_private_telemetry_distinguishes_unverified_contacts():
    from astrbot.core.companion.telemetry import serialize_safe

    for realm in ("private", "other_private", "group", "system"):
        assert serialize_safe({"realm_kind": realm})["realm_kind"] == realm


def test_connection_diagnostics_hide_proxy_and_error_secrets(monkeypatch):
    from unittest.mock import MagicMock

    from astrbot.core.utils import network_utils

    log = MagicMock()
    monkeypatch.setattr(network_utils, "logger", log)
    proxy = "http://user:proxysecret@proxy.example:8080"
    network_utils.create_proxy_client("test", proxy, httpx_module=MagicMock())
    network_utils.log_connection_failure("test", TimeoutError("requestsecret"), proxy)
    messages = str(log.mock_calls)
    assert "TimeoutError" in messages and "True" in messages
    assert "proxysecret" not in messages and "requestsecret" not in messages


@pytest.mark.asyncio
@pytest.mark.parametrize("recalled", [False, True])
async def test_profile_permission_reads_without_writer_and_observes_recall(recalled):
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from astrbot.core.companion.authority import CompanionAuthority
    from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
    from astrbot.core.companion.likes import AiocqhttpMessageEvent, HostLikes

    revoked = asyncio.Event()
    session = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())

    async def read(*args, **kwargs):
        if recalled:
            revoked.set()
        return {"state": "available"}

    context = SimpleNamespace(
        companion_actions=SimpleNamespace(_closed=False),
        companion_configuration={"likes": {}},
        companion_hooks=SimpleNamespace(active=True),
        sources=SimpleNamespace(
            _scope=lambda _: "test",
            watch_recalls=lambda _: nullcontext(revoked),
            read_in_session=read,
            database=SimpleNamespace(get_db=lambda: nullcontext(session)),
        ),
    )
    context.companion = CompanionAuthority(context)
    context.companion.domain = lambda _: "scope"
    prepared = PreparedCompanionInput(
        "scope", "m", (PreparedSource("m", "v", "u", (), "test"),)
    )
    event = Mock(spec=AiocqhttpMessageEvent)
    event.message_obj = SimpleNamespace(message_id="m")
    event.get_self_id.return_value = "7"
    event.get_group_id.return_value = ""
    event.get_extra.side_effect = {
        "_companion_prepared": prepared,
        "_companion_hook_owner": context.companion_hooks,
    }.get
    result = await HostLikes(context)._allowed(event, {"bot_id": "7"})
    assert result is not recalled
    assert [str(call.args[0]) for call in session.execute.await_args_list] == ["BEGIN"]
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_openai_retries_preserve_extra_body_and_non_moderation_image_errors(
    monkeypatch, stream
):
    from types import SimpleNamespace

    from astrbot.core.exceptions import ProviderContentBlockedError
    from astrbot.core.provider.sources import request_retry
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)
    provider = ProviderOpenAIOfficial(
        provider_config={
            "key": ["one", "two"],
            "id": "offline",
            "type": "openai_chat_completion",
            "model": "test",
        },
        provider_settings={},
    )
    seen_extra_bodies = []

    class RateLimitError(Exception):
        status_code = 429

    def client(_key):
        async def create(**kwargs):
            seen_extra_bodies.append(dict(kwargs.get("extra_body") or {}))
            raise RateLimitError("rate limited")

        api = SimpleNamespace(create=create)
        return SimpleNamespace(chat=SimpleNamespace(completions=api))

    try:
        monkeypatch.setattr(provider, "_client_for_key", client)
        with pytest.raises(RateLimitError):
            if stream:
                async for _ in provider.text_chat_stream(
                    prompt="test",
                    request_max_retries=2,
                    extra_body={"thinking": {"type": "enabled"}},
                ):
                    pytest.fail("unexpected stream output")
            else:
                await provider.text_chat(
                    prompt="test",
                    request_max_retries=2,
                    extra_body={"thinking": {"type": "enabled"}},
                )
        assert seen_extra_bodies == [
            {"thinking": {"type": "enabled"}},
            {"thinking": {"type": "enabled"}},
        ]

        image_payload = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                    ],
                }
            ]
        }
        # Capability error ("not a vlm") raises original error (not terminal ProviderContentBlockedError)
        # so multi-provider VLM fallback can run.
        with pytest.raises(RuntimeError, match="not a vlm") as vlm_exc:
            await provider._handle_api_error(
                RuntimeError("model is not a vlm"),
                payloads=image_payload,
                context_query=image_payload["messages"],
                func_tool=None,
                chosen_key="one",
                available_api_keys=["one"],
                retry_cnt=0,
                max_retries=2,
            )
        assert not isinstance(vlm_exc.value, ProviderContentBlockedError)

        # Transient "download attachment" failure (e.g. 502) retries instead of terminal content block.
        class TransientAttachErr(Exception):
            status_code = 502

        state = await provider._handle_api_error(
            TransientAttachErr("download attachment: upstream 502"),
            payloads=image_payload,
            context_query=image_payload["messages"],
            func_tool=None,
            chosen_key="one",
            available_api_keys=["one"],
            retry_cnt=0,
            max_retries=2,
        )
        assert state[0] is False
        # Actual moderation / invalid attachment rejection remains terminal.
        for msg in ("content_moderated", "invalid_attachment"):
            with pytest.raises(ProviderContentBlockedError):
                await provider._handle_api_error(
                    RuntimeError(msg),
                    payloads=image_payload,
                    context_query=image_payload["messages"],
                    func_tool=None,
                    chosen_key="one",
                    available_api_keys=["one"],
                    retry_cnt=0,
                    max_retries=2,
                )
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_public_http_skips_socks_proxy_and_allows_proxy_only_dns(monkeypatch):
    import asyncio
    import socket
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from astrbot.core.utils import public_http

    requests = []

    class Transport:
        def __init__(self, name):
            self.name = name

        @asynccontextmanager
        async def get(self, url, **kwargs):
            requests.append((self.name, str(url), kwargs.get("proxy")))
            yield SimpleNamespace(status=200, headers={})

    # 1) ALL_PROXY=socks5:// must be skipped cleanly instead of raising ValueError.
    monkeypatch.setattr(
        public_http,
        "getproxies_environment",
        lambda: {"all": "socks5://127.0.0.1:7890"},
    )
    async with public_http.public_http_session(use_env_proxy=True) as client:
        client.direct = Transport("direct")
        client.operator = Transport("operator")
        async with client.get("https://registry.example/index"):
            pass
    assert requests[-1] == ("direct", "https://registry.example/index", None)

    # 2) HTTP_PROXY/HTTPS_PROXY with unresolvable local DNS (proxy-only network) succeeds.
    monkeypatch.setattr(
        public_http,
        "getproxies_environment",
        lambda: {
            "https": "socks5://127.0.0.1:7890",
            "all": "http://127.0.0.1:7800",
        },
    )
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "getaddrinfo",
        AsyncMock(side_effect=socket.gaierror("proxy-only network")),
    )
    async with public_http.public_http_session(use_env_proxy=True) as client:
        client.direct = Transport("direct")
        client.operator = Transport("operator")
        async with client.get("https://registry.example/pkg"):
            pass
    assert requests[-1][0] == "operator" and requests[-1][2].host == "127.0.0.1"

    # 3) Malformed or non-HTTP(S)/non-SOCKS proxies must fail closed instead of bypassing to direct.
    for bad_proxy in ("not-a-proxy", "127.0.0.1:7890", "ftp://127.0.0.1:2121", "socks5://"):
        monkeypatch.setattr(
            public_http,
            "getproxies_environment",
            lambda bad=bad_proxy: {"https": bad},
        )
        async with public_http.public_http_session(use_env_proxy=True) as client:
            client.direct = Transport("direct")
            client.operator = Transport("operator")
            with pytest.raises(ValueError, match="Invalid operator proxy"):
                async with client.get("https://registry.example/pkg"):
                    pytest.fail(f"malformed proxy {bad_proxy!r} must not connect directly")


@pytest.mark.asyncio
async def test_bootstrap_stale_cookie_ignores_rotated_secret_and_malformed_jwt(monkeypatch):
    import jwt
    from starlette.requests import Request

    from astrbot.dashboard.api import auth
    from astrbot.dashboard.responses import ApiError

    monkeypatch.setattr(auth, "current_jwt_secret", lambda _: "new-secret" * 4)
    old_cookie = jwt.encode(
        {"username": "user", "exp": 4102444800},
        "old-secret" * 4,
        algorithm="HS256",
    )
    for bad_cookie in (old_cookie, "not-a-valid-jwt"):
        req = Request(
            {
                "type": "http",
                "headers": [
                    (b"cookie", f"{auth.DASHBOARD_JWT_COOKIE_NAME}={bad_cookie}".encode())
                ],
                "query_string": b"",
            }
        )
        assert await auth.optional_system_auth(req) is None

    # Explicit Authorization header with rotated secret must still be rejected.
    req = Request(
        {
            "type": "http",
            "headers": [
                (b"cookie", f"{auth.DASHBOARD_JWT_COOKIE_NAME}={old_cookie}".encode()),
                (b"authorization", f"Bearer {old_cookie}".encode()),
            ],
            "query_string": b"",
        }
    )
    with pytest.raises(ApiError) as caught:
        await auth.optional_system_auth(req)
    assert caught.value.status_code in {401, 403}


def test_zip_archive_wide_compression_ratio_and_dot_dir_mode(tmp_path):
    import stat
    from zipfile import ZipInfo

    from astrbot.core.utils.archive import validate_archive

    # Multiple sub-1MiB files whose archive-wide compression ratio exceeds MAX_COMPRESSION_RATIO,
    # including an archive totaling exactly 1 MiB (2 x 512 KiB).
    bomb = tmp_path / "multi_bomb.zip"
    with ZipFile(bomb, "w", compression=ZIP_DEFLATED) as z:
        for i in range(2):
            z.writestr(f"part_{i}.bin", b"\x00" * (512 * 1024))
    with ZipFile(bomb) as z, pytest.raises(ValueError, match="ratio"):
        validate_archive(z)

    # "./" entry carrying a symlink mode bit must be rejected before short-circuiting.
    sym = tmp_path / "dot_symlink.zip"
    with ZipFile(sym, "w") as z:
        info = ZipInfo("./")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(info, b"")
    with ZipFile(sym) as z, pytest.raises(ValueError, match="Unsafe archive member"):
        validate_archive(z)


def test_artwork_tools_local_only_omits_private_choice():
    from astrbot.core.companion.owner_share_choice import artwork_tools

    full = artwork_tools().tools[0].parameters["properties"]["choice"]["enum"]
    local = artwork_tools(local_only=True).tools[0].parameters["properties"]["choice"]["enum"]
    assert "private" in full
    assert local == ["keep", "desk", "defer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_gemini_query_handles_non_dict_messages(stream):
    from types import SimpleNamespace

    from google.genai.errors import APIError

    from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI

    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.model_name = "test"
    provider.safety_settings = []
    seen_instructions = []

    async def capture(config, **kwargs):
        seen_instructions.append(config.system_instruction)
        raise APIError(400, {"error": {"message": "stop"}})

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content=capture, generate_content_stream=capture)
    )
    payloads = {
        "model": "test",
        "messages": [
            None,
            {"content": "missing-role"},
            {"role": "system", "content": "valid-sys"},
            {"role": "user", "content": "hi"},
        ],
    }
    with pytest.raises(APIError):
        if stream:
            async for _ in provider._query_stream(payloads, None, request_max_retries=1):
                pytest.fail("unexpected output")
        else:
            await provider._query(payloads, None, request_max_retries=1)
    assert seen_instructions == ["valid-sys"]


@pytest.mark.asyncio
async def test_speech_allowed_uses_read_only_feedback_transaction():
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from astrbot.core.companion.evidence import PreparedCompanionInput
    from astrbot.core.companion.speech import HostSpeech

    read_only_flags = []

    @asynccontextmanager
    async def fake_tx(event, prepared, proposals, *, read_only=False):
        read_only_flags.append(read_only)
        yield (None, None)

    hook = SimpleNamespace(active=True, context=None)
    actions = SimpleNamespace(_closed=False)
    images = SimpleNamespace(_closed=False)

    async def _get_pref(*_):
        return None

    database = SimpleNamespace(get_preference=_get_pref)
    speech = HostSpeech.__new__(HostSpeech)
    context = SimpleNamespace(
        companion_hooks=hook,
        companion_speech=speech,
        companion_actions=actions,
        companion_images=images,
        companion=SimpleNamespace(
            domain=lambda _: "dom",
            database=database,
            _feedback_transaction=fake_tx,
        ),
        platform_state=None,
    )
    hook.context = context
    speech.context = context
    speech._closed = False
    speech.actions = actions
    speech.images = images

    async def fake_route(_event, _style):
        return ("tts", {"provider": "p1"})

    speech._route = fake_route
    prepared = PreparedCompanionInput("dom", "m1", ())
    event = SimpleNamespace(
        get_extra=lambda k, d=None: {
            "_companion_prepared": prepared,
            "_companion_hook_owner": hook,
        }.get(k, d)
    )
    allowed = await speech._allowed(
        event, {"domain": "dom", "provider": "p1", "delivery_style": ""}, sending=False
    )
    assert allowed is True
    assert read_only_flags == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_openai_agy_session_binding_and_extra_body_survive_retry(
    monkeypatch, stream
):
    from types import SimpleNamespace

    from openai.types.chat import (
        ChatCompletion,
        ChatCompletionChunk,
        ChatCompletionMessage,
    )
    from openai.types.chat.chat_completion import Choice
    from openai.types.chat.chat_completion_chunk import (
        Choice as ChunkChoice,
    )
    from openai.types.chat.chat_completion_chunk import (
        ChoiceDelta,
    )

    from astrbot.core.provider.sources import openai_source

    class RateLimitError(Exception):
        status_code = 429

    provider = openai_source.ProviderOpenAIOfficial(
        {
            "id": "agy-retry-test",
            "type": "openai_chat_completion",
            "key": ["k1", "k2"],
            "api_base": "https://example.com/v1",
            "model": "agy-cli/claude-sonnet-4-5",
            "model_config": {"model": "agy-cli/claude-sonnet-4-5"},
        },
        {},
    )
    mgr = provider._get_agy_session_manager()
    seen_plans = []
    orig_prepare = mgr.prepare_request

    def spy_prepare(payloads, **kw):
        plan = orig_prepare(payloads, **kw)
        seen_plans.append(plan)
        return plan

    monkeypatch.setattr(mgr, "prepare_request", spy_prepare)
    seen_extra_bodies = []
    attempts = 0

    class _FakeStream:
        def __aiter__(self):
            self._done = False
            return self

        async def aclose(self):
            pass

        async def __anext__(self):
            if self._done:
                raise StopAsyncIteration
            self._done = True
            return ChatCompletionChunk(
                id="c-stream-1",
                object="chat.completion.chunk",
                created=1,
                model="agy-cli/claude-sonnet-4-5",
                choices=[
                    ChunkChoice(
                        index=0,
                        delta=ChoiceDelta(role="assistant", content="ok"),
                        finish_reason="stop",
                    )
                ],
            )

    def client(_key):
        async def create(**kwargs):
            nonlocal attempts
            attempts += 1
            seen_extra_bodies.append(dict(kwargs.get("extra_body") or {}))
            if attempts == 1:
                raise RateLimitError("rate limited")
            if stream:
                return _FakeStream()
            return ChatCompletion(
                id="c1",
                object="chat.completion",
                created=1,
                model="agy-cli/claude-sonnet-4-5",
                choices=[
                    Choice(
                        index=0,
                        message=ChatCompletionMessage(role="assistant", content="ok"),
                        finish_reason="stop",
                    )
                ],
            )

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    try:
        monkeypatch.setattr(provider, "_client_for_key", client)
        if stream:
            chunks = [
                c
                async for c in provider.text_chat_stream(
                    prompt="hello",
                    conversation_id="conv-agy-1",
                    request_max_retries=2,
                    extra_body={"thinking": {"type": "enabled"}},
                )
            ]
            assert chunks
        else:
            resp = await provider.text_chat(
                prompt="hello",
                conversation_id="conv-agy-1",
                request_max_retries=2,
                extra_body={"thinking": {"type": "enabled"}},
            )
            assert resp.completion_text == "ok"
        assert len(seen_plans) == 2 and all(plan is not None for plan in seen_plans)
        assert len(mgr._sessions) == 1
        assert seen_extra_bodies == [
            {"thinking": {"type": "enabled"}},
            {"thinking": {"type": "enabled"}},
        ]
    finally:
        await provider.terminate()
