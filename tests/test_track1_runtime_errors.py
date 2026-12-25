"""Focused regressions for Track 1 runtime failures and fail-closed invariants."""

from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.astr_main_agent import _append_video_attachment
from astrbot.core.companion.drawing import HostDrawing
from astrbot.core.companion.memes import HostMemes, MemeReservationCoordinator
from astrbot.core.companion_reply import CompanionReplyFilter
from astrbot.core.drawing_settings import ImageRoute, select_drawing
from astrbot.core.image_protocol import DrawingError, ImageProtocol
from astrbot.core.message.components import Video
from astrbot.core.source_images import (
    MediaIntegrityError,
    MediaUnavailableError,
    SourceImages,
)


def _route(node="node_2"):
    return ImageRoute(
        node_id=node,
        api_type="openai_image",
        base_url="https://drawing.invalid/v1",
        model="model-a",
        size="1024x1024",
        timeout=5,
        credentials=("test-key",),
    )


def _response(status, payload):
    request = httpx.Request("POST", "https://drawing.invalid/v1/images/generations")
    return httpx.Response(status, json=payload, request=request)


def _protocol_with(responses):
    client = MagicMock()

    @asynccontextmanager
    async def stream(*args, **kwargs):
        response = responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        yield response

    client.stream.side_effect = stream
    images = SimpleNamespace(client=client, _closed=False)
    async def disk(callback, *args, **kwargs):
        return callback(*args, **kwargs)
    images._disk = disk
    return ImageProtocol(images), client


def _event(**extras):
    values = dict(extras)
    return SimpleNamespace(
        get_extra=lambda key=None, default=None: values if key is None else values.get(key, default),
        set_extra=lambda key, value: values.__setitem__(key, value),
    )


def _filter(*, generated=0, accepted=0, flushed=0, started=False, progress=None):
    event = _event(
        llm_reply_progress=progress,
        _companion_text_output_started=started,
    )
    instance = object.__new__(CompanionReplyFilter)
    instance.event = event
    instance.generated_chars = generated
    instance.protocol_accepted_parts = accepted
    instance.flushed_parts = flushed
    instance.failed = True
    return instance


def _runner():
    runner = object.__new__(ToolLoopAgentRunner)
    runner._invalid_reply_envelope_retries = 0
    return runner


@pytest.mark.parametrize(
    "kwargs",
    [
        {"generated": 1},
        {"accepted": 1},
        {"flushed": 1},
        {"started": True},
        {"progress": {"generated_chars": 1}},
        {"progress": {"protocol_accepted_parts": 1}},
    ],
)
def test_reply_envelope_never_retries_after_any_public_emission(kwargs):
    assert not _filter(**kwargs).can_retry_envelope()


def test_reply_envelope_allows_only_zero_emission_retry():
    assert _filter().can_retry_envelope()
    assert not _filter(generated=0, accepted=0, flushed=0, started=False, progress={}).has_flushed_public_output()


def test_real_reply_filter_can_retry_a_rejected_first_chunk():
    event = _event(llm_reply_progress={"generated_chars": 0})
    instance = CompanionReplyFilter(event)
    instance.failed = True
    assert instance.can_retry_envelope()
    event.get_extra("llm_reply_progress")["accepted_parts"] = 1
    assert not instance.can_retry_envelope()


def test_synthetic_reply_anchor_is_conditional_and_transient():
    runner = _runner()
    parts = []
    runner._append_reply_envelope_anchor(parts, _event(llm_response_filter_enabled=True))
    assert len(parts) == 1
    assert "[Reply channel]" in parts[0].text
    assert parts[0]._no_save
    assert parts[0]._no_save
    plain = []
    runner._append_reply_envelope_anchor(plain, _event())
    assert plain == []


def test_companion_extras_restore_discards_only_retry_attempt_state():
    runner = _runner()
    lock = threading.Lock()
    factory = partial(lambda captured: captured, lock)
    event = _event(
        companion_terminal=None,
        companion_feedback={"initial": []},
        llm_reply_progress={"generated_chars": 1},
        _companion_text_output_started=False,
        source_deliveries=[{"state": "initial"}],
        llm_response_filter_factory=factory,
        llm_service=lock,
        companion_service=lock,
        _companion_hook_owner=lock,
        unrelated={"keep": True},
    )
    snapshot = runner._snapshot_companion_extras(event)
    assert set(snapshot) == {
        "companion_terminal",
        "companion_feedback",
        "llm_reply_progress",
        "_companion_text_output_started",
        "source_deliveries",
    }
    event.set_extra("companion_terminal", "failed")
    event.set_extra("companion_feedback", {"bad": True})
    event.set_extra("llm_reply_progress", {"generated_chars": 3})
    event.set_extra("_companion_text_output_started", True)
    event.set_extra("source_deliveries", [{"state": "accepted"}])
    runner._restore_companion_extras(event, snapshot)
    assert event.get_extra("companion_terminal") is None
    assert event.get_extra("companion_feedback") == {"initial": []}
    assert event.get_extra("llm_reply_progress") == {"generated_chars": 1}
    assert event.get_extra("_companion_text_output_started") is False
    assert event.get_extra("source_deliveries") == [{"state": "initial"}]
    assert event.get_extra("llm_response_filter_factory") is factory
    assert event.get_extra("llm_service") is lock
    assert event.get_extra("companion_service") is lock
    assert event.get_extra("_companion_hook_owner") is lock
    assert event.get_extra("unrelated") == {"keep": True}


def test_source_integrity_and_unavailable_are_distinct(tmp_path):
    images = object.__new__(SourceImages)
    with pytest.raises(MediaUnavailableError):
        images._resource_info(tmp_path / "evicted.png")
    original = tmp_path / "original.png"
    original.write_bytes(b"owned-bytes")
    with pytest.raises(MediaIntegrityError):
        images._resource_info(original, "wrong-hash")
    assert images._resource_info(original).sha256


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.asyncio
async def test_missing_video_media_becomes_readable_placeholder(quoted, monkeypatch):
    request = SimpleNamespace(extra_user_content_parts=[], context_source_ids=())
    video = Video(file="")
    monkeypatch.setattr(Video, "convert_to_file_path", AsyncMock(side_effect=MediaUnavailableError("evicted")))
    await _append_video_attachment(request, video, quoted=quoted)
    assert [part.text for part in request.extra_user_content_parts] == ["[Video unavailable]"]


@pytest.mark.asyncio
async def test_video_integrity_error_always_fails_closed(monkeypatch):
    request = SimpleNamespace(extra_user_content_parts=[], context_source_ids=())
    video = Video(file="")
    monkeypatch.setattr(Video, "convert_to_file_path", AsyncMock(side_effect=MediaIntegrityError("tampered")))
    with pytest.raises(MediaIntegrityError):
        await _append_video_attachment(request, video)
    assert request.extra_user_content_parts == []


@pytest.mark.asyncio
async def test_http_503_is_transient_and_preserves_details():
    protocol, client = _protocol_with([
        _response(503, {"error": {"message": "upstream temporarily unavailable"}})
    ])
    with pytest.raises(DrawingError) as caught:
        await protocol.generate(_route(), "prompt")
    assert caught.value.http_status == 503
    assert caught.value.transient
    assert caught.value.reason == "image_service_unavailable"
    assert caught.value.detail == "upstream temporarily unavailable"
    assert client.stream.call_count == 1


@pytest.mark.asyncio
async def test_http_400_is_terminal_and_preserves_detail():
    protocol, client = _protocol_with([_response(400, {"error": {"message": "invalid seed"}})])
    with pytest.raises(DrawingError) as caught:
        await protocol.generate(_route(), "prompt")
    assert caught.value.http_status == 400
    assert not caught.value.transient
    assert caught.value.detail == "invalid seed"
    assert client.stream.call_count == 1


@pytest.mark.asyncio
async def test_http_400_details_scrub_credentials_and_are_bounded():
    fake_sk = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
    detail = (
        "invalid seed; Authorization: Bearer secret-bearer-value; "
        'api_key="secret-api-key-value"; token=secret-token-value; '
        f"{fake_sk} "
        + "diagnostic-tail-" * 80
    )
    protocol, client = _protocol_with([_response(400, {"error": {"message": detail}})])
    with pytest.raises(DrawingError) as caught:
        await protocol.generate(_route(), "prompt")
    scrubbed = caught.value.detail
    assert caught.value.http_status == 400
    assert not caught.value.transient
    assert len(scrubbed) <= 512
    assert "invalid seed" in scrubbed
    assert "Bearer [REDACTED]" in scrubbed
    assert "[REDACTED]" in scrubbed
    for secret in (
        "secret-bearer-value",
        "secret-api-key-value",
        "secret-token-value",
        fake_sk,
    ):
        assert secret not in scrubbed
    assert client.stream.call_count == 1


def _failover_configuration():
    return {
        "providers": [
            {
                "id": node,
                "api_type": "openai_image",
                "base_url": f"https://{node}.invalid/v1",
                "model": "model-a",
                "default_size": "1024x1024",
                "timeout": 5,
                "api_key": f"{node}-key",
            }
            for node in ("node_2", "node_1")
        ],
        "router_config": {"chain_text2img": "node_2,node_1"},
    }


@pytest.mark.asyncio
async def test_503_failover_uses_real_route_lookup_and_reuses_single_job():
    protocol, client = _protocol_with([
        _response(503, {"error": {"message": "upstream temporarily unavailable"}}),
        _response(200, {"data": [{"url": "https://images.invalid/a.png"}]}),
    ])
    drawing = object.__new__(HostDrawing)
    drawing.protocol = protocol
    selection = {"mode": "draw", "references": []}
    request = {
        "model": "model-a",
        "prompt": "same prompt",
        "selection": {"references": []},
    }
    submitted_jobs = []
    authorizations = []

    async def authorize():
        authorizations.append("authorize")
        return True

    async def single_job():
        submitted_jobs.append("job-123")
        return await drawing._generate_with_failover(
            _failover_configuration(),
            selection,
            select_drawing(_failover_configuration(), node="node_2"),
            request,
            (),
            count=1,
            seed=42,
            parameters={},
            authorize=authorize,
        )

    result = await single_job()
    assert result["resources"][0]["url"] == "https://images.invalid/a.png"
    assert submitted_jobs == ["job-123"]
    assert client.stream.call_count == 2
    first, second = client.stream.call_args_list
    assert first.args[0] == second.args[0] == "POST"
    assert str(first.args[1]) == "https://node_2.invalid/v1/images/generations"
    assert str(second.args[1]) == "https://node_1.invalid/v1/images/generations"
    assert first.kwargs["json"] == second.kwargs["json"]
    assert first.kwargs["json"]["prompt"] == "same prompt"
    assert first.kwargs["json"]["seed"] == 42
    assert first.kwargs["json"]["n"] == 1
    assert authorizations == ["authorize", "authorize"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx.ReadError("connection lost after POST"), "image_transport_unknown"),
        (_response(408, {"error": {"message": "request timeout"}}), "image_request_rejected"),
        (_response(504, {"error": {"message": "gateway timeout"}}), "image_request_rejected"),
        (_response(500, {"error": {"message": "ambiguous server failure"}}), "image_request_rejected"),
    ],
)
async def test_ambiguous_image_failures_never_retry_or_failover(response, reason):
    protocol, client = _protocol_with([response])
    drawing = object.__new__(HostDrawing)
    drawing.protocol = protocol
    selection = {"mode": "draw", "references": []}
    request = {
        "model": "model-a",
        "prompt": "same prompt",
        "selection": {"references": []},
    }
    submitted_jobs = []

    async def single_job():
        submitted_jobs.append("job-123")
        return await drawing._generate_with_failover(
            _failover_configuration(),
            selection,
            select_drawing(_failover_configuration(), node="node_2"),
            request,
            (),
            count=1,
            seed=42,
            parameters={},
            authorize=AsyncMock(return_value=True),
        )

    with pytest.raises(DrawingError) as caught:
        await single_job()
    assert caught.value.reason == reason
    assert not caught.value.transient
    assert submitted_jobs == ["job-123"]
    assert client.stream.call_count == 1
    assert str(client.stream.call_args.args[1]) == "https://node_2.invalid/v1/images/generations"


def _meme(*, allowed=True, error=None):
    meme = object.__new__(HostMemes)
    meme._active = set()
    meme._reservations = MemeReservationCoordinator()
    async def disk(callback):
        return callback()
    meme.images = SimpleNamespace(_disk=disk)
    snapshot = SimpleNamespace(categories={"cat": "cat"}, entries=[SimpleNamespace(identifier="meme:1", category="cat")])
    meme._snapshot = MagicMock(return_value=snapshot)
    meme._request = MagicMock(return_value={"scope": "test-scope"})
    meme.choose = MagicMock(return_value=snapshot.entries[0])
    meme.prepare_source = AsyncMock(side_effect=error)
    meme._allowed = AsyncMock(return_value=allowed)
    async def run(*args, **kwargs):
        return await args[4]()
    meme.actions = SimpleNamespace(run=run)
    return meme


@pytest.mark.asyncio
async def test_meme_missing_file_fallback_is_logged_without_submission(caplog):
    meme = _meme(error=FileNotFoundError("evicted.png"))
    result = await meme.send(_event(_companion_prepared=object()), "cat")
    assert result["state"] == "not_submitted"
    assert result["reason"] == "selection_unavailable"
    assert result["diagnostics"]["error_type"] == "FileNotFoundError"
    assert "Meme file unavailable" in caplog.text


@pytest.mark.asyncio
async def test_meme_missing_candidate_falls_back_without_reselecting_or_resubmitting():
    first = SimpleNamespace(identifier="meme:missing", category="cat")
    second = SimpleNamespace(identifier="meme:available", category="cat")
    reference = {"source_id": "configured-meme", "revision": "revision-1"}
    selected = SimpleNamespace(
        identifier=second.identifier,
        pack_id="pack",
        category="cat",
        sha256="digest",
        media_type="image/png",
        width=64,
        height=64,
        frames=1,
    )
    resource = SimpleNamespace(path="meme.png")
    meme = _meme(error=[FileNotFoundError("evicted.png"), (reference, selected, resource)])
    meme._snapshot.return_value.entries = [first, second]
    meme.choose.return_value = first
    meme.images._resource_info = MagicMock(return_value=object())

    @asynccontextmanager
    async def delivery_dependencies(*args, **kwargs):
        yield

    meme.context = SimpleNamespace(
        sources=SimpleNamespace(
            read_external_source=AsyncMock(
                return_value={"state": "available", "revision": "revision-1"}
            ),
            delivery_dependencies=delivery_dependencies,
        )
    )
    event = _event(
        _companion_prepared=SimpleNamespace(sources=()),
        source_deliveries=[],
    )

    async def send(chain):
        event.get_extra("source_deliveries").append(
            {
                "state": "protocol_accepted",
                "delivery_kind": "image",
                "message_id": "message-1",
            }
        )

    event.send = AsyncMock(side_effect=send)
    submitted = []

    async def action_run(*args, **kwargs):
        submitted.append("action-run-once")
        return await args[4]()

    meme.actions.run = action_run
    result = await meme.send(event, "cat")
    assert result["state"] == "acknowledged"
    assert submitted == ["action-run-once"]
    event.send.assert_awaited_once()
    meme.choose.assert_called_once()
    assert [call.args[1] for call in meme.prepare_source.await_args_list] == [first, second]


@pytest.mark.asyncio
async def test_meme_closed_turn_is_distinct_from_missing_file():
    meme = _meme(error=FileNotFoundError("evicted.png"))
    meme._allowed = AsyncMock(side_effect=[True, False, False])
    result = await meme.send(_event(_companion_prepared=object()), "cat")
    assert result == {"state": "permission_denied", "reason": "turn_closed"}


@pytest.mark.asyncio
async def test_meme_integrity_error_is_never_swallowed():
    meme = _meme(error=MediaIntegrityError("tampered meme"))
    with pytest.raises(MediaIntegrityError):
        await meme.send(_event(_companion_prepared=object()), "cat")
