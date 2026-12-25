"""Observe source-backed ASR after an interrupted submission and a later quote."""

import asyncio
import base64
import hashlib
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from PIL import Image
from sqlalchemy import select

from astrbot.core.agent.message import Message, VideoSelection
from astrbot.core.db.po import SourceAudioJob
from astrbot.core.message.components import Reply
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_audio import SourceAudio
from astrbot.core.source_images import SourceImages
from astrbot.core.source_manager import SourceObservation
from astrbot.core.source_visuals import SourceVisuals
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest_asyncio.fixture
async def media_runtime(tmp_path, monkeypatch):
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    context = manager.context

    async def unexpected(request):
        raise AssertionError("Unexpected media request")

    context.companion_images = SourceImages(
        sources, root=tmp_path / "images", transport=httpx.MockTransport(unexpected)
    )
    try:
        yield context, db
    finally:
        if getattr(context, "companion_audio", None):
            await context.companion_audio.close()
        await context.companion_images.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


def _event(context, mid, query):
    return _make_qq_event(
        context, OWNER_DM, message_id=mid, sender_id=OWNER_ID, text=query
    )


@pytest.mark.parametrize("acknowledged", [True, False])
@pytest.mark.asyncio
async def test_late_audio_original_visibility_and_unacknowledged_replay(
    media_runtime, tmp_path, acknowledged
):
    """#47/86. Only a valid provider task may be queried after a restart."""
    ctx, db = media_runtime
    images = ctx.companion_images
    ctx.get_config = lambda _origin=None: {"provider_stt_settings": {"enable": True}}
    provider = SimpleNamespace(
        provider_config={"id": "speech"},
        get_model=lambda: "offline-filetrans",
    )
    ctx.get_using_stt_provider_async = AsyncMock(return_value=provider)
    ctx.companion_audio = SourceAudio(ctx, images)
    transport = []
    text = "半夜的电车停在紫藤桥"
    task = "real-task-from-stub"

    async def segments(path, *, task_id, on_task, on_usage, provider_guard):
        assert await provider_guard(provider)
        transport.append(task_id)
        if task_id is None:
            if acknowledged:
                await on_task(task)
            raise TimeoutError
        assert acknowledged and task_id == task
        await on_usage({"duration": 2})
        return [{"text": text, "start": 0, "end": 2}]

    provider.get_segments = segments
    event = _event(ctx, "420", "昨天的留言")
    revision = await seed_real_source(
        db,
        ctx.sources,
        event,
        "420",
        sender_id=OWNER_ID,
        text="昨天的留言",
        assets=[
            {"kind": "Record", "position": 0, "reference": "https://media.invalid/clip"}
        ],
        occurred_at=time.time() - 7200,
    )
    # The decoder boundary is offline. Source checks and all durable job logic are live.
    images.audio = AsyncMock(
        return_value=SimpleNamespace(
            path=tmp_path / "sample.wav",
            time_offset_ms=0,
            stream_index=0,
            sample_rate=16000,
            channels=1,
            duration_ms=2000,
            representation="wav",
        )
    )

    async def question(mid):
        later = _event(ctx, mid, "那段语音里说的是哪里？")
        later.message_obj.message = [Reply(id="420", chain=[])]
        req = ProviderRequest()
        owner = ctx.companion_audio
        assert await owner.collect(
            later, req, None, quoted_binding=("420", 0, revision)
        )
        await owner.prepare_records(later, req)
        assert req.context_source_ids == (("420", revision),)
        return req

    before = await question("421")
    frozen = _request_evidence_text(before)
    old_message = Message(role="user", content=before.extra_user_content_parts)
    saved_history = old_message.model_dump_json()
    assert text not in frozen
    assert ("pending" if acknowledged else "unknown") in frozen
    await ctx.companion_audio.close()
    ctx.companion_audio = SourceAudio(ctx, images)
    await ctx.companion_audio.recover()
    if acknowledged:
        provider.provider_config["id"] = "different"
        assert "provider_changed" in _request_evidence_text(await question("422"))
        assert transport == [None]
        provider.provider_config["id"] = "speech"

    for mid in ("423", "424"):
        after = await question(mid)
        material = _request_evidence_text(after)
        assert (text in material) is acknowledged
        assert ("unknown" in material) is not acknowledged
        assert after.extra_user_content_parts[0].source_refs[0].revision == revision
    assert transport == ([None, task] if acknowledged else [None])
    assert _request_evidence_text(before) == frozen
    replay = _event(ctx, "426", "后来认出来了吗？")
    await seed_real_source(
        db,
        ctx.sources,
        replay,
        "426",
        sender_id=OWNER_ID,
        text=replay.message_str,
        occurred_at=time.time(),
    )
    await ctx.companion_hooks.prepare(replay, ProviderRequest())
    replay.set_extra("_companion_conversation_id", "reopened-chat")
    historical = Message.model_validate_json(saved_history)
    current_msg = Message(role="user", content=after.extra_user_content_parts)
    ctx.companion.history.bind_tail(replay, [historical, current_msg], prefix_length=0)
    assert ("420", revision) in current_msg._source_binding.source_refs
    visible = await ctx.companion.history.provider_view(
        replay, [historical, current_msg]
    )
    assert len(visible) == 2 and text not in str(visible[0])
    assert (text in str(visible[1])) is acknowledged
    async with db.get_db() as session:
        row = (await session.scalars(select(SourceAudioJob))).one()
        assert row.state == ("complete" if acknowledged else "unknown")
        assert row.source_revision == revision
        if acknowledged:
            assert json.loads(row.usage) == {"duration": 2}
        else:
            assert row.task_id is None and row.result is None
    await ctx.sources.record(
        SourceObservation(ctx.sources._scope(event), "420", "revoke")
    )
    with pytest.raises(ValueError):
        await question("425")
    after_revoke = await ctx.companion.history.provider_view(
        replay, [historical, current_msg]
    )
    assert text not in str(after_revoke)
    assert transport == ([None, task] if acknowledged else [None])


@pytest.mark.asyncio
async def test_video_asr_unknown_cannot_become_a_new_paid_task(media_runtime, tmp_path):
    """#47. Neither a new clip interval nor a reopened service permits resubmission."""
    ctx, db = media_runtime
    ctx.get_config = lambda _origin=None: {"provider_stt_settings": {"enable": True}}
    submits = []

    async def submitted(path, **kwargs):
        submits.append(kwargs["task_id"])
        raise TimeoutError

    provider = SimpleNamespace(
        provider_config={"id": "speech"},
        get_model=lambda: "test-filetrans",
        get_segments=submitted,
    )
    ctx.get_using_stt_provider_async = AsyncMock(return_value=provider)
    images = ctx.companion_images
    images.audio = AsyncMock(
        return_value=SimpleNamespace(
            path=tmp_path / "clip.wav",
            time_offset_ms=0,
            stream_index=1,
            sample_rate=16000,
            channels=2,
            duration_ms=2000,
            representation="wav",
        )
    )
    event = _event(ctx, "600", "这段视频在说什么？")
    revision = await seed_real_source(
        db,
        ctx.sources,
        event,
        "600",
        sender_id=OWNER_ID,
        text=event.message_str,
        assets=[
            {"kind": "Video", "position": 1, "reference": "https://media.invalid/video"}
        ],
        occurred_at=time.time(),
    )
    for start in (0, 1000):
        service = ctx.companion_audio = SourceAudio(ctx, images)
        await service.recover()
        view = await service.for_video(
            event,
            "platform",
            "600",
            revision,
            1,
            VideoSelection(start_ms=start, end_ms=start + 700),
        )
        assert view == {"state": "unavailable", "outcome": "unknown"}
        await service.close()
    assert submits == [None]
    async with db.get_db() as session:
        row = (await session.scalars(select(SourceAudioJob))).one()
        assert row.state == "unknown" and row.task_id is None and row.result is None


@pytest.mark.asyncio
async def test_replaced_image_inflight_cannot_shadow_current(media_runtime):
    """#49. Late old bytes may not be served through either revision."""
    ctx, db = media_runtime
    event = _event(ctx, "541", "上面那张图换了")
    await seed_real_source(
        db, ctx.sources, event, "541", sender_id=OWNER_ID, text="上面那张图换了"
    )
    ctx.sources.external_source_policies["art"] = lambda *_: True
    waiting, release = asyncio.Event(), asyncio.Event()
    red, blue = io.BytesIO(), io.BytesIO()
    for stream, color in ((red, "red"), (blue, "blue")):
        Image.new("RGB", (32, 32), color).save(stream, format="PNG")

    async def transfer(request):
        if request.url.path == "/old":
            waiting.set()
            await release.wait()
            body = red.getvalue()
        else:
            assert request.url.path == "/new"
            body = blue.getvalue()
        return httpx.Response(200, content=body, headers={"Content-Type": "image/png"})

    images = ctx.companion_images
    await images.client.aclose()
    images.client = httpx.AsyncClient(transport=httpx.MockTransport(transfer))

    async def revise(which):
        record = await ctx.sources.observe_external_source(
            event,
            "art",
            "canvas",
            {
                "source_kind": "image",
                "assets": [{"kind": "image", "uri": "https://example.org/" + which}],
            },
        )
        return record["revision"]

    async def load(revision):
        return await images.image(event, "canvas", revision, 0, namespace="art")

    old = await revise("old")
    delayed = asyncio.create_task(load(old))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        current = await revise("new")
        assert current != old
        result = await asyncio.wait_for(load(current), 4)
        assert result.sha256 == hashlib.sha256(blue.getvalue()).hexdigest()
    finally:
        release.set()
        outcome = (await asyncio.gather(delayed, return_exceptions=True))[0]
    assert isinstance(outcome, ValueError)
    with pytest.raises(ValueError):
        await load(old)
    assert (await load(current)).path.read_bytes() == blue.getvalue()
    # Check the pixels actually serialized on the native provider boundary.
    visual = ctx.companion_visual = SourceVisuals(ctx, images)
    try:

        async def pixels(revision):
            return await visual._visual_parts(
                event,
                SimpleNamespace(
                    namespace="art", source_id="canvas", revision=revision, video=None
                ),
                0,
            )

        with pytest.raises(ValueError):
            await pixels(old)
        result = await pixels(current)
        assert len(result) == 1
        assert (
            base64.b64decode(result[0].image_url.url.split(",", 1)[1])
            == blue.getvalue()
        )
    finally:
        await visual.close()


@pytest.mark.asyncio
async def test_audio_source_revision_change_invalidates_pending_and_old_transcript(
    media_runtime, tmp_path
):
    """#86(a). Re-observing source 420 invalidates old pending/complete jobs."""
    ctx, db = media_runtime
    images = ctx.companion_images
    ctx.get_config = lambda _origin=None: {"provider_stt_settings": {"enable": True}}
    ctx.sources.external_source_policies["clip"] = lambda *_: True
    transport = []

    async def segments(path, *, task_id, on_task, on_usage, provider_guard):
        assert await provider_guard(provider)
        transport.append((Path_name := str(path), task_id))
        if task_id is None and "v1" in Path_name:
            await on_task("task-v1")
            raise TimeoutError
        assert task_id is None and "v2" in Path_name
        await on_usage({"duration": 3})
        return [{"text": "新版录音内容", "start": 0, "end": 3}]

    provider = SimpleNamespace(
        provider_config={"id": "speech", "api_key": "k1"},
        get_model=lambda: "offline-filetrans",
        get_segments=segments,
    )
    ctx.get_using_stt_provider_async = AsyncMock(return_value=provider)
    ctx.companion_audio = SourceAudio(ctx, images)

    async def fake_audio(event, source_id, revision, position, **kwargs):
        tag = "v1" if revision == rev1 else "v2"
        return SimpleNamespace(
            path=tmp_path / f"sample-{tag}.wav",
            time_offset_ms=0,
            stream_index=0,
            sample_rate=16000,
            channels=1,
            duration_ms=2000,
            representation="wav",
        )

    images.audio = AsyncMock(side_effect=fake_audio)
    event = _event(ctx, "420", "留言")
    p_rev1 = await seed_real_source(
        db,
        ctx.sources,
        event,
        "420",
        sender_id=OWNER_ID,
        text="留言v1",
        assets=[
            {"kind": "Record", "position": 0, "reference": "https://media.invalid/v1"}
        ],
        occurred_at=time.time() - 600,
    )
    # 1) External source "420" revision change: rev1 pending -> re-observe as rev2.
    rec1 = await ctx.sources.observe_external_source(
        event,
        "clip",
        "420",
        {
            "source_kind": "record",
            "assets": [{"kind": "record", "uri": "https://media.invalid/v1"}],
        },
    )
    rev1 = rec1["revision"]
    first = await ctx.companion_audio.describe(event, "clip", "420", rev1, 0, kind="record")
    assert first == {"state": "unavailable", "outcome": "pending"}
    assert len(transport) == 1

    rec2 = await ctx.sources.observe_external_source(
        event,
        "clip",
        "420",
        {
            "source_kind": "record",
            "assets": [{"kind": "record", "uri": "https://media.invalid/v2"}],
        },
    )
    rev2 = rec2["revision"]
    assert rev2 != rev1

    await ctx.companion_audio.close()
    ctx.companion_audio = SourceAudio(ctx, images)
    await ctx.companion_audio.recover()

    # Old rev1 pending job is invalidated and must never query task-v1.
    stale = await ctx.companion_audio.describe(event, "clip", "420", rev1, 0, kind="record")
    assert stale == {"state": "unavailable", "outcome": "source_unavailable"}
    assert len(transport) == 1

    # New rev2 runs independently without reusing rev1's task_id.
    fresh = await ctx.companion_audio.describe(event, "clip", "420", rev2, 0, kind="record")
    assert fresh["state"] == "available"
    assert fresh["text"] == "新版录音内容"
    assert fresh["source_revision"] == rev2
    assert len(transport) == 2 and transport[1][1] is None

    # 2) Platform source "420" re-observed with conflicting content invalidates rev1.
    p_payload_v2 = json.dumps(
        {
            "source_kind": "platform_message",
            "sender_id": OWNER_ID,
            "text": "留言v2-冲突内容",
            "mentions": [],
            "assets": [
                {
                    "kind": "Record",
                    "position": 0,
                    "reference": "https://media.invalid/v2",
                }
            ],
        },
        ensure_ascii=False,
    )
    p_rev2 = hashlib.sha256(p_payload_v2.encode("utf-8")).hexdigest()
    assert p_rev2 != p_rev1
    await ctx.sources.record(
        SourceObservation(
            ctx.sources._scope(event),
            "420",
            "record",
            revision=p_rev2,
            content=p_payload_v2,
        )
    )
    conflicted = await ctx.companion_audio.describe(
        event, "platform", "420", p_rev1, 0, kind="record"
    )
    assert conflicted == {"state": "unavailable", "outcome": "source_unavailable"}


@pytest.mark.asyncio
async def test_audio_stt_config_and_credential_revocation_between_sessions(
    media_runtime, tmp_path
):
    """#86(b). Disabling STT or revoking/rotating credentials stops recovery queries."""
    ctx, db = media_runtime
    images = ctx.companion_images
    stt_enabled = [True]
    ctx.get_config = lambda _origin=None: {
        "provider_stt_settings": {"enable": stt_enabled[0]}
    }
    transport = []
    provider = SimpleNamespace(
        provider_config={"id": "speech", "api_key": "secret-v1"},
        get_model=lambda: "offline-filetrans",
    )

    async def segments(path, *, task_id, on_task, on_usage, provider_guard):
        assert await provider_guard(provider)
        transport.append(task_id)
        if task_id is None:
            await on_task("task-cred-1")
            raise TimeoutError
        await on_usage({"duration": 2})
        return [{"text": "凭据有效后的转写", "start": 0, "end": 2}]

    provider.get_segments = segments
    ctx.get_using_stt_provider_async = AsyncMock(return_value=provider)
    ctx.companion_audio = SourceAudio(ctx, images)
    images.audio = AsyncMock(
        return_value=SimpleNamespace(
            path=tmp_path / "cred.wav",
            time_offset_ms=0,
            stream_index=0,
            sample_rate=16000,
            channels=1,
            duration_ms=2000,
            representation="wav",
        )
    )
    event = _event(ctx, "420", "语音")
    revision = await seed_real_source(
        db,
        ctx.sources,
        event,
        "420",
        sender_id=OWNER_ID,
        text="语音",
        assets=[
            {"kind": "Record", "position": 0, "reference": "https://media.invalid/cred"}
        ],
        occurred_at=time.time() - 300,
    )
    # Session 1: submit task and time out -> persisted pending with task-cred-1.
    res1 = await ctx.companion_audio.describe(
        event, "platform", "420", revision, 0, kind="record"
    )
    assert res1 == {"state": "unavailable", "outcome": "pending"}
    assert transport == [None]

    # Session 2a: STT disabled between sessions -> unavailable/disabled, zero queries.
    await ctx.companion_audio.close()
    stt_enabled[0] = False
    ctx.companion_audio = SourceAudio(ctx, images)
    await ctx.companion_audio.recover()
    res_disabled = await ctx.companion_audio.describe(
        event, "platform", "420", revision, 0, kind="record"
    )
    assert res_disabled == {"state": "unavailable", "outcome": "disabled"}
    assert transport == [None]

    # Session 2b: STT re-enabled, but provider removed (credential revoked -> None).
    stt_enabled[0] = True
    ctx.get_using_stt_provider_async = AsyncMock(return_value=None)
    res_none = await ctx.companion_audio.describe(
        event, "platform", "420", revision, 0, kind="record"
    )
    assert res_none == {"state": "unavailable", "outcome": "provider_unavailable"}
    assert transport == [None]

    # Session 2c: provider credential rotated (api_key changed) -> provider_changed.
    ctx.get_using_stt_provider_async = AsyncMock(return_value=provider)
    provider.provider_config["api_key"] = "secret-rotated"
    res_rotated = await ctx.companion_audio.describe(
        event, "platform", "420", revision, 0, kind="record"
    )
    assert res_rotated == {"state": "unavailable", "outcome": "provider_changed"}
    assert transport == [None]

    # Restoring original credential allows completing the pending task once.
    provider.provider_config["api_key"] = "secret-v1"
    res_ok = await ctx.companion_audio.describe(
        event, "platform", "420", revision, 0, kind="record"
    )
    assert res_ok["state"] == "available"
    assert res_ok["text"] == "凭据有效后的转写"
    assert transport == [None, "task-cred-1"]


@pytest.mark.asyncio
async def test_audio_account_switch_on_recovery_does_not_leak_transcript(
    media_runtime, tmp_path
):
    """#86(c). Switching self_id after recovery cannot read prior account transcripts."""
    ctx, db = media_runtime
    images = ctx.companion_images
    ctx.get_config = lambda _origin=None: {"provider_stt_settings": {"enable": True}}
    secret_transcript = "账号100的私密语音内容"
    transport = []

    async def segments(path, *, task_id, on_task, on_usage, provider_guard):
        assert await provider_guard(provider)
        transport.append(task_id)
        if task_id is None:
            await on_task("task-acct-100")
            await on_usage({"duration": 2})
            return [{"text": secret_transcript, "start": 0, "end": 2}]
        raise AssertionError("Unexpected query on switched account")

    provider = SimpleNamespace(
        provider_config={"id": "speech"},
        get_model=lambda: "offline-filetrans",
        get_segments=segments,
    )
    ctx.get_using_stt_provider_async = AsyncMock(return_value=provider)
    ctx.companion_audio = SourceAudio(ctx, images)
    images.audio = AsyncMock(
        return_value=SimpleNamespace(
            path=tmp_path / "acct100.wav",
            time_offset_ms=0,
            stream_index=0,
            sample_rate=16000,
            channels=1,
            duration_ms=2000,
            representation="wav",
        )
    )
    acct100_event = _event(ctx, "420", "账号100语音")
    revision = await seed_real_source(
        db,
        ctx.sources,
        acct100_event,
        "420",
        sender_id=OWNER_ID,
        text="账号100语音",
        assets=[
            {
                "kind": "Record",
                "position": 0,
                "reference": "https://media.invalid/acct100",
            }
        ],
        occurred_at=time.time() - 300,
    )
    done = await ctx.companion_audio.describe(
        acct100_event, "platform", "420", revision, 0, kind="record"
    )
    assert done["state"] == "available" and done["text"] == secret_transcript
    assert transport == [None]

    # Reopen and recover under a switched self_id="101".
    await ctx.companion_audio.close()
    ctx.companion_audio = SourceAudio(ctx, images)
    await ctx.companion_audio.recover()

    other_domain = OWNER_DM.replace('"100"', '"101"')
    acct101_event = _make_qq_event(
        ctx, other_domain, message_id="421", sender_id=OWNER_ID, text="查看语音"
    )
    acct101_event.get_self_id = lambda: "101"
    acct101_event.message_obj.raw_message["self_id"] = "101"

    leaked = await ctx.companion_audio.describe(
        acct101_event, "platform", "420", revision, 0, kind="record"
    )
    assert leaked == {"state": "unavailable", "outcome": "source_unavailable"}
    assert secret_transcript not in str(leaked)
    assert transport == [None]

    # Even if account 101 seeds a message with the SAME message_id "420" and same
    # revision hash, its domain differs and it cannot read account 100's DB row.
    await seed_real_source(
        db,
        ctx.sources,
        acct101_event,
        "420",
        sender_id=OWNER_ID,
        text="账号100语音",
        assets=[
            {
                "kind": "Record",
                "position": 0,
                "reference": "https://media.invalid/acct100",
            }
        ],
        occurred_at=time.time() - 300,
    )
    # Disable STT so no new transcription runs; account 101 must NOT see account 100's cached row.
    ctx.get_using_stt_provider_async = AsyncMock(return_value=None)
    isolated = await ctx.companion_audio.describe(
        acct101_event, "platform", "420", revision, 0, kind="record"
    )
    assert isolated["state"] == "unavailable"
    assert secret_transcript not in str(isolated)
    assert transport == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["base", "openai"])
async def test_native_first_video_survives_stall_and_later_recall(
    media_runtime, tmp_path, monkeypatch, adapter
):
    """A timed-out sibling must not leave a wire marker without its bytes or its source."""
    import shutil
    import subprocess

    from astrbot.core import astr_main_agent as ama
    from astrbot.core.message.components import Plain, Video
    from astrbot.core.provider.provider import Provider

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required for a real video container")
    video = tmp_path / "owner.mp4"
    await asyncio.to_thread(
        subprocess.run,
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=24x24:r=4",
            "-frames:v",
            "2",
            "-c:v",
            "mpeg4",
            str(video),
        ],
        check=True,
        timeout=12,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    content = video.read_bytes()
    ctx, db = media_runtime
    event = _event(ctx, "674", "两段视频有什么不同？")
    images = ctx.companion_images
    visual = ctx.companion_visual = SourceVisuals(ctx, images)
    components = [
        Plain(text=event.message_str),
        Video(file="first"),
        Video(file="second"),
    ]
    event.message_obj.message = components
    event.get_messages = lambda: components
    prepared = []

    async def resource(event, source_id, revision, position, *, kind):
        assert kind == "video" and source_id == "674"
        prepared.append(position)
        if position == 2:
            await asyncio.Event().wait()
        return SimpleNamespace(
            path=video, size=len(content), sha256=hashlib.sha256(content).hexdigest()
        )

    monkeypatch.setattr(images, "resource", resource)
    try:
        await seed_real_source(
            db,
            ctx.sources,
            event,
            "674",
            sender_id=OWNER_ID,
            text=event.message_str,
            assets=[
                {"kind": "Video", "position": i, "reference": c.file}
                for i, c in enumerate(components)
                if i
            ],
            occurred_at=time.time(),
        )
        from astrbot.core.agent.runners.tool_loop_agent_runner import (
            ToolLoopAgentRunner,
        )
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

        provider = object.__new__(ProviderOpenAIOfficial)
        provider.get_model = lambda: "offline"
        provider.provider_config = {"modalities": ["text", "video"]}
        if adapter == "base":
            provider._ensure_message_to_dicts = lambda msgs: (
                Provider._ensure_message_to_dicts(provider, msgs)
            )
        req = ProviderRequest(prompt=event.message_str)
        for comp in components[1:]:
            await ama._append_video_attachment(
                req, comp, event=event, plugin_context=ctx
            )
        assert len(event.get_extra("_source_video_bindings")) == 2
        fallback = AsyncMock(
            side_effect=AssertionError("Unexpected fallback after exhaustion")
        )
        monkeypatch.setattr(visual, "prepare_videos", fallback)
        async with asyncio.timeout(2):
            await ama._prepare_bound_media(
                event, req, provider, ctx, ama._MediaPreparationBudget(0.35)
            )
        assert any(
            p.text
            == "[Video source: preparation timed out; video content has not been interpreted yet]"
            for p in req.extra_user_content_parts
        )
        assert not any(
            p.text == "[Video source: original attachment unavailable]"
            for p in req.extra_user_content_parts
        )
        assert "awaiting" not in str(req.extra_user_content_parts)
        assert prepared == [1, 2]
        assert req.native_chat_media is not None
        assert len(req.native_chat_media.entries) == 1
        canonical = [Message.model_validate(await req.assemble_context())]
        runner = ToolLoopAgentRunner()
        runner.req = req
        runner.provider = provider
        payload = {"contexts": runner._sanitize_contexts_for_provider(canonical)}
        wire, used = await req.native_chat_media.payload(
            provider, payload, canonical_contexts=canonical
        )
        parts = wire["contexts"][0]["content"]
        urls = [
            part["video_url"]["url"]
            for part in parts
            if part.get("type") == "video_url"
        ]
        assert used and len(urls) == 1
        assert base64.b64decode(urls[0].split(",")[1]) == content
        assert str(tmp_path) not in str(parts)
        key = next(iter(req.native_chat_media.entries))
        forged = {
            "contexts": [{"role": "user", "content": [{"type": "text", "text": key}]}]
        }
        assert not (await req.native_chat_media.payload(provider, forged))[1]
        # Copying marker text in an ordinary message must neither consume
        # the single real attachment nor move its bytes into the wrong turn.
        for copy_first in (True, False):
            copied = Message.model_validate(forged["contexts"][0])
            both = [copied, *canonical] if copy_first else [*canonical, copied]
            mixed = {"contexts": runner._sanitize_contexts_for_provider(both)}
            actual, native = await req.native_chat_media.payload(
                provider, mixed, canonical_contexts=both
            )
            assert native
            assert [
                idx
                for idx, row in enumerate(actual["contexts"])
                for part in row["content"]
                if part["type"] == "video_url"
            ] == [int(copy_first)]
        if adapter == "base":
            assert not (await req.native_chat_media.payload(provider, payload))[1]
        lowered, native = await req.native_chat_media.payload(
            provider, payload, force_fallback=True, canonical_contexts=canonical
        )
        assert not native and "[Video unavailable]" in str(lowered)
        assert "data:video" not in str(lowered)
        fallback.assert_not_awaited()
        await ctx.sources.record(
            SourceObservation(ctx.sources._scope(event), "674", "revoke")
        )
        with pytest.raises(ValueError, match="Original media source changed"):
            await req.native_chat_media.payload(
                provider, payload, canonical_contexts=canonical
            )
    finally:
        await visual.close()
