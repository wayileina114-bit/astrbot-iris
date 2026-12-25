"""Durable original-host ASR ownership, exact routing and attribution."""

import asyncio
import importlib
import importlib.util
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from astrbot.core.message.components import Record, Video
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceObservation
pytest.importorskip(
    "tests.test_host_image_caption_projection",
    reason="External upstream test harness module not bundled in core snapshot",
)
from tests.test_host_image_caption_projection import caption_host
from tests.test_host_media_probe import clips as clips
from tests.test_host_source_resources import resource_event
from tests.test_source_authority import event_factory as event_factory
from tests.test_source_authority import sources as sources


def audio_type():
    name = "astrbot.core.source_audio"
    assert importlib.util.find_spec(name) is not None, (
        "Original-host audio evidence owner is missing"
    )
    return importlib.import_module(name).SourceAudio


async def audio_host(sources, event_factory, tmp_path, clips, *, audio=True):
    context, _visual, _stage, *_ = await caption_host(sources, tmp_path)
    event, revision = await resource_event(sources, event_factory, "video")
    await context.companion_images.client.aclose()
    context.companion_images.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=clips[audio].read_bytes())
        )
    )
    configuration = {**context.get_config(), "provider_stt_settings": {"enable": True}}
    context.get_config = lambda umo=None: configuration
    selected = SimpleNamespace(
        provider_config={
            "id": "selected-filetrans",
            "model": "exact-configured-filetrans",
        },
        get_model=lambda: "exact-configured-filetrans",
    )
    calls = []

    async def segments(
        path, task_id=None, on_task=None, on_usage=None, provider_guard=None
    ):
        assert await provider_guard(selected)
        calls.append(task_id)
        if task_id is None:
            await on_task("known-task")
        await on_usage({"input_tokens": 11, "output_tokens": 7, "duration": 1})
        return [
            {
                "text": "Full original speech",
                "start": 0.125,
                "end": 0.875,
                "speaker_id": 2,
                "channel_id": 0,
                "words": [{"text": "Full"}],
            }
        ]

    selected.get_segments = segments
    context.get_using_stt_provider_async = AsyncMock(return_value=selected)
    service = audio_type()(context, context.companion_images)
    context.companion_audio = service
    await service.recover()
    sources[0]._test_resources.append(service)
    return context, event, revision, service, selected, calls, configuration


@pytest.mark.asyncio
async def test_twenty_readers_share_one_task_preserve_timing_speaker_and_native_usage(
    sources, event_factory, tmp_path, clips
):
    context, event, revision, service, _provider, calls, _config = await audio_host(
        sources, event_factory, tmp_path, clips
    )
    rows = await asyncio.gather(
        *(
            service.describe(event, "platform", "101", revision, 1, kind="video")
            for _ in range(20)
        )
    )
    assert all(
        row["state"] == "available" and row["interpretation"] == "model_transcription"
        for row in rows
    )
    assert calls == [None] and rows[0]["text"] == "Full original speech"
    assert (
        rows[0]["segments"][0]["start_ms"] == 125
        and rows[0]["segments"][0]["end_ms"] == 875
    )
    assert (
        rows[0]["segments"][0]["speaker_id"] == 2
        and rows[0]["speaker_identity"] == "audio_labels_not_platform_people"
    )
    assert rows[0]["usage"] == {"input_tokens": 11, "output_tokens": 7, "duration": 1}
    assert "task_id" not in rows[0] and "path" not in rows[0]
    rows[0]["segments"][0]["text"] = "Caller mutation"
    assert (
        await service.describe(event, "platform", "101", revision, 1, kind="video")
    )["segments"][0]["text"] == "Full original speech"


@pytest.mark.asyncio
async def test_complete_audio_survives_owner_rebuild_and_new_provider_without_new_submission(
    sources, event_factory, tmp_path, clips
):
    context, event, revision, service, _provider, calls, _config = await audio_host(
        sources, event_factory, tmp_path, clips
    )
    first = await service.describe(event, "platform", "101", revision, 1, kind="video")
    await service.close()
    context.get_using_stt_provider_async = AsyncMock(
        side_effect=AssertionError("Completed source selected a new paid provider")
    )
    again = audio_type()(context, context.companion_images)
    context.companion_audio = again
    try:
        await again.recover()
        assert (
            await again.describe(event, "platform", "101", revision, 1, kind="video")
            == first
        )
        assert calls == [None]
    finally:
        await again.close()


@pytest.mark.asyncio
async def test_known_pending_task_resumes_after_restart_without_resubmission(
    sources, event_factory, tmp_path, clips
):
    context, event, revision, service, provider, calls, _config = await audio_host(
        sources, event_factory, tmp_path, clips
    )
    actual = provider.get_segments

    async def pending(path, task_id=None, on_task=None, **kwargs):
        calls.append(task_id)
        await on_task("already-submitted")
        raise TimeoutError("Known task is pending")

    provider.get_segments = pending
    result = await service.describe(event, "platform", "101", revision, 1, kind="video")
    assert result["outcome"] == "pending"
    await service.close()
    provider.get_segments = actual
    again = audio_type()(context, context.companion_images)
    context.companion_audio = again
    try:
        await again.recover()
        assert (
            await again.describe(event, "platform", "101", revision, 1, kind="video")
        )["state"] == "available"
        assert calls == [None, "already-submitted"]
    finally:
        await again.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_claim", [False, True])
async def test_native_pending_task_resumes_without_materializing_media_again(
    sources, event_factory, tmp_path, clips, monkeypatch, old_claim
):
    from sqlalchemy import text

    from tests.test_qwen_asr_integrity import Response
    from tests.test_qwen_asr_integrity import provider as qwen_provider

    context, event, revision, service, _stub, _calls, _config = await audio_host(
        sources, event_factory, tmp_path, clips
    )
    provider = qwen_provider()
    context.get_using_stt_provider_async.return_value = provider
    session = SimpleNamespace(
        get=lambda *_args, **_options: Response(
            {
                "transcripts": [
                    {
                        "channel_id": 0,
                        "text": "Still available after reopening",
                        "sentences": [
                            {
                                "text": "Still available after reopening",
                                "begin_time": 125,
                                "end_time": 875,
                            }
                        ],
                    }
                ]
            }
        )
    )
    calls = []
    ready = False

    async def request(_session, method, path, **kwargs):
        assert _session is session
        calls.append((method, path))
        if method == "POST":
            return {"task_id": "original-acknowledged-task"}, {"duration": 1}
        assert path == "/tasks/original-acknowledged-task"
        if not ready:
            raise TimeoutError("The first poll could not complete")
        return {
            "task_status": "SUCCEEDED",
            "results": [
                {
                    "subtask_status": "SUCCEEDED",
                    "transcription_url": "https://result.aliyuncs.com/transcript",
                }
            ],
        }, None

    monkeypatch.setattr(
        provider, "_session_for_request", AsyncMock(return_value=session)
    )
    monkeypatch.setattr(provider, "_upload", AsyncMock(return_value="oss://owned"))
    monkeypatch.setattr(provider, "_request", request)
    original = await context.companion_images.audio(
        event,
        "101",
        revision,
        1,
        kind="video",
        native_formats=provider.native_file_formats,
    )
    pending = await service.describe(
        event, "platform", "101", revision, 1, kind="video"
    )
    assert pending["outcome"] == "pending"
    await service.close()
    if old_claim:
        async with sources[1].get_db() as db:
            await db.execute(text("UPDATE source_audio_jobs SET audio_metadata=NULL"))
            await db.commit()
    ready = True
    unavailable = AsyncMock(side_effect=OSError("Original local media expired"))
    monkeypatch.setattr(context.companion_images, "audio", unavailable)
    restored = audio_type()(context, context.companion_images)
    context.companion_audio = restored
    try:
        result = await restored.describe(
            event, "platform", "101", revision, 1, kind="video"
        )
        assert result["state"] == "available", result
        assert result["text"] == "Still available after reopening"
        if old_claim:
            assert result["time_offset_ms"] is None
            assert result["sample_rate"] is None
            assert "source alignment unavailable" in result["time_basis"]
            unavailable.assert_awaited_once()
        else:
            assert result["time_offset_ms"] == original.time_offset_ms
            assert result["sample_rate"] == original.sample_rate
            assert result["channels"] == original.channels
            assert result["audio_duration_ms"] == original.duration_ms
            assert result["representation"] == original.representation
            unavailable.assert_not_awaited()
        assert result["segments"][0]["start_ms"] == 125
        assert result["usage"] == {"duration": 1}
        assert [method for method, _ in calls] == ["POST", "GET", "GET"]
        provider._upload.assert_awaited_once()
    finally:
        await restored.close()
        await provider.terminate()


@pytest.mark.asyncio
async def test_pending_task_can_be_queried_by_next_consumer_without_reloading_owner(
    sources, event_factory, tmp_path, clips
):
    _context, event, revision, service, provider, calls, _config = await audio_host(
        sources, event_factory, tmp_path, clips
    )
    actual = provider.get_segments

    async def pending(path, task_id=None, on_task=None, **kwargs):
        calls.append(task_id)
        await on_task("pending-once")
        raise TimeoutError("Not ready yet")

    provider.get_segments = pending
    assert (
        await service.describe(event, "platform", "101", revision, 1, kind="video")
    )["outcome"] == "pending"
    provider.get_segments = actual
    assert (
        await service.describe(event, "platform", "101", revision, 1, kind="video")
    )["state"] == "available"
    assert calls == [None, "pending-once"]


@pytest.mark.asyncio
async def test_unknown_submission_never_repeats_paid_request(
    sources, event_factory, tmp_path, clips
):
    context, event, revision, service, provider, calls, _config = await audio_host(
        sources, event_factory, tmp_path, clips
    )

    async def unknown(path, **kwargs):
        calls.append(None)
        raise TimeoutError("Submission acknowledgement lost")

    provider.get_segments = unknown
    assert (
        await service.describe(event, "platform", "101", revision, 1, kind="video")
    )["outcome"] == "unknown"
    assert (
        await service.describe(event, "platform", "101", revision, 1, kind="video")
    )["outcome"] == "unknown"
    assert calls == [None]


@pytest.mark.asyncio
async def test_silent_video_and_disabled_asr_make_zero_model_calls(
    sources, event_factory, tmp_path, clips
):
    (
        context,
        event,
        revision,
        service,
        _provider,
        calls,
        configuration,
    ) = await audio_host(sources, event_factory, tmp_path, clips, audio=False)
    assert (
        await service.describe(event, "platform", "101", revision, 1, kind="video")
    )["outcome"] == "no_audio"
    assert calls == []
    configuration["provider_stt_settings"]["enable"] = False
    assert (
        await service.describe(event, "platform", "101", revision, 1, kind="video")
    )["outcome"] == "disabled"
    assert calls == []


@pytest.mark.asyncio
async def test_source_revoked_during_asr_never_publishes_transcript(
    sources, event_factory, tmp_path, clips
):
    _context, event, revision, service, provider, calls, _config = await audio_host(
        sources, event_factory, tmp_path, clips
    )
    actual = provider.get_segments

    async def revoked(*args, **kwargs):
        result = await actual(*args, **kwargs)
        await sources[0].record(
            SourceObservation(sources[0]._scope(event), "101", "revoke")
        )
        return result

    provider.get_segments = revoked
    result = await service.describe(event, "platform", "101", revision, 1, kind="video")
    assert result["state"] == "unavailable" and "text" not in result and calls == [None]


@pytest.mark.asyncio
async def test_record_preprocess_preserves_original_component_and_prepare_uses_one_transcript(
    sources, event_factory, tmp_path, clips, monkeypatch
):
    from astrbot.core.pipeline.preprocess_stage.stage import PreProcessStage

    context, _event, _revision, service, _provider, calls, _config = await audio_host(
        sources, event_factory, tmp_path, clips
    )
    event, revision = await resource_event(
        sources, event_factory, "record", identity="102"
    )
    record = next(part for part in event.get_messages() if isinstance(part, Record))

    async def no_legacy(*args, **kwargs):
        pytest.fail("Native voice returned to legacy download/STT")

    monkeypatch.setattr(Record, "convert_to_file_path", no_legacy)
    stage = PreProcessStage()
    stage.config = {}
    stage.platform_settings = {}
    stage.stt_settings = {"enable": True}
    stage.plugin_manager = SimpleNamespace(context=context)
    before = event.get_message_str()
    await stage.process(event)
    assert record in event.get_messages() and event.get_message_str() == before
    request = ProviderRequest(prompt=before)
    assert await service.collect(event, request, record)
    await service.prepare_records(event, request)
    assert request.audio_urls == [] and calls == [None]
    parts = request.extra_user_content_parts
    assert any("Full original speech" in part.text for part in parts)
    assert any(
        ref.source_id == "102" and ref.revision == revision
        for part in parts
        for ref in part.source_refs
    )
    count = len(parts)
    await service.prepare_records(event, request)
    assert len(request.extra_user_content_parts) == count and calls == [None]


@pytest.mark.asyncio
async def test_video_main_preparation_and_exact_tool_share_full_source_asr_with_attributed_audio(
    sources, event_factory, tmp_path, clips
):
    from astrbot.core import astr_main_agent as main
    from astrbot.core.agent.message import VideoSelection

    (
        context,
        event,
        revision,
        _service,
        _provider,
        calls,
        _configuration,
    ) = await audio_host(sources, event_factory, tmp_path, clips)
    component = next(part for part in event.get_messages() if isinstance(part, Video))
    request = ProviderRequest(prompt="Actual video")
    await main._append_video_attachment(
        request, component, event=event, plugin_context=context
    )
    provider = SimpleNamespace(provider_config={"modalities": ["text", "image"]})
    await context.companion_visual.prepare_videos(event, request, provider)
    assert calls == [None]
    text = " ".join(
        getattr(part, "text", "") for part in request.extra_user_content_parts
    )
    assert (
        '"audio_content":"model_transcription"' in text
        and "Full original speech" in text
    )
    result = await context.companion_visual.video_result(
        event,
        "platform",
        "101",
        revision,
        1,
        VideoSelection(start_ms=250, end_ms=500),
        provider,
    )
    assert calls == [None]
    assert "Full original speech" in result.content[0].text


@pytest.mark.asyncio
async def test_native_audio_tool_result_is_source_bound_and_reuses_completed_transcript(
    sources, event_factory, tmp_path, clips
):
    from astrbot.core.agent.tool_result import HostToolResult

    (
        context,
        event,
        revision,
        service,
        _provider,
        calls,
        _configuration,
    ) = await audio_host(sources, event_factory, tmp_path, clips)
    result = await service.result(event, "platform", "101", revision, 1, kind="video")
    assert isinstance(result, HostToolResult) and calls == [None]
    assert result.content_sources[0][0].source_id == "101"
    assert "Full original speech" in result.content[0].text
    assert (
        await service.result(event, "platform", "101", revision, 1, kind="video")
        == result
    )
    assert calls == [None]


@pytest.mark.asyncio
async def test_one_waiter_cancel_preserves_owner_and_owner_close_retains_known_task(
    sources, event_factory, tmp_path, clips
):
    (
        context,
        event,
        revision,
        service,
        provider,
        calls,
        _configuration,
    ) = await audio_host(sources, event_factory, tmp_path, clips)
    actual = provider.get_segments
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused(path, task_id=None, on_task=None, **kwargs):
        calls.append(task_id)
        await on_task("running-known-task")
        entered.set()
        await release.wait()
        return [{"text": "Complete after pause", "start": 0, "end": 1}]

    provider.get_segments = paused
    first = asyncio.create_task(
        service.describe(event, "platform", "101", revision, 1, kind="video")
    )
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        second = asyncio.create_task(
            service.describe(event, "platform", "101", revision, 1, kind="video")
        )
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert calls == [None]
        await service.close()
        try:
            stopped = await second
        except asyncio.CancelledError:
            pass
        else:
            assert stopped["state"] == "unavailable" and "text" not in stopped
        provider.get_segments = actual
        again = audio_type()(context, context.companion_images)
        context.companion_audio = again
        try:
            await again.recover()
            assert (
                await again.describe(
                    event, "platform", "101", revision, 1, kind="video"
                )
            )["state"] == "available"
            assert calls == [None, "running-known-task"]
        finally:
            await again.close()
    finally:
        release.set()
        await service.close()


@pytest.mark.asyncio
async def test_provider_configuration_change_during_asr_keeps_result_out_of_context(
    sources, event_factory, tmp_path, clips
):
    (
        _context,
        event,
        revision,
        service,
        provider,
        calls,
        _configuration,
    ) = await audio_host(sources, event_factory, tmp_path, clips)
    actual = provider.get_segments

    async def changed(*args, **kwargs):
        rows = await actual(*args, **kwargs)
        provider.provider_config["model"] = "externally-changed-model"
        return rows

    provider.get_segments = changed
    result = await service.describe(event, "platform", "101", revision, 1, kind="video")
    assert result["outcome"] == "stale" and "text" not in result and calls == [None]


@pytest.mark.asyncio
async def test_unreadable_voice_returns_explicit_unavailable_without_asr_call(
    sources, event_factory, tmp_path, clips
):
    (
        context,
        event,
        revision,
        service,
        _provider,
        calls,
        _configuration,
    ) = await audio_host(sources, event_factory, tmp_path, clips)
    await context.companion_images.client.aclose()
    context.companion_images.client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(404))
    )
    result = await service.describe(event, "platform", "101", revision, 1, kind="video")
    assert result["state"] == "unavailable" and result["outcome"] == "media_unavailable"
    assert calls == [] and "text" not in result


@pytest.mark.asyncio
async def test_record_deferred_when_stt_disabled_and_provider_lacks_audio_modality(
    sources, event_factory, tmp_path, clips
):
    from astrbot.core.message.components import Record
    from astrbot.core.provider.entities import ProviderRequest

    context, _event, _revision, service, _provider, calls, configuration = (
        await audio_host(sources, event_factory, tmp_path, clips)
    )
    configuration["provider_stt_settings"]["enable"] = False
    ai_studio = SimpleNamespace(
        get_model=lambda: "ai-studio/gemini-4-hydrogen",
        provider_config={
            "api_base": "http://127.0.0.1:3425/v1",
            "modalities": ["text", "image", "tool_use"],
        },
    )
    event, _rev = await resource_event(sources, event_factory, "record", identity="109")
    record = next(part for part in event.get_messages() if isinstance(part, Record))
    event.set_extra("_trace_persona_id", "cat")
    assert await service.should_defer_records(event, provider=ai_studio)
    request = ProviderRequest(prompt="")
    assert await service.collect(event, request, record, provider=ai_studio)
    await service.prepare_records(event, request)
    assert request.audio_urls == [] and calls == []
    assert any(
        "speech-to-text is disabled" in part.text
        for part in request.extra_user_content_parts
    )
