"""Regression tests for Project Iris W1 F01 latency, timeout, and lock-isolation fixes."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from astrbot.core import astr_main_agent as ama
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.companion.prompt_cache import PromptPrefixStabilizer
from astrbot.core.companion.telemetry import MindTelemetryObserver
from astrbot.core.message.components import File, Plain, Reply, Video
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
from astrbot.core.provider import Provider
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.provider.sources.qwen_audio_stt_api import (
    DEFAULT_STT_PIPELINE_TIMEOUT_SECONDS,
    QwenAudioSTTProvider,
)
from astrbot.core.source_visuals import SourceVisuals
from astrbot.core.utils import io as io_utils
from astrbot.core.utils import media_utils
from astrbot.core.utils.session_lock import session_lock_manager


def _make_event(
    *,
    umo: str = "aiocqhttp:FriendMessage:u1",
    text: str = "hello",
    components: list | None = None,
    group_id: str = "",
    sender_id: str = "u1",
):
    extras: dict = {}
    msg_components = list(components) if components is not None else [Plain(text=text)]
    event = SimpleNamespace(
        unified_msg_origin=umo,
        message_str=text,
        created_at=time.time(),
        plugins_name=None,
        message_obj=SimpleNamespace(
            message_id="msg-1",
            message=msg_components,
            group_id=group_id,
            group=SimpleNamespace(group_name="Test Group") if group_id else None,
            sender=SimpleNamespace(user_id=sender_id, nickname="Alice"),
        ),
        platform_meta=SimpleNamespace(
            name="aiocqhttp",
            support_proactive_message=False,
            support_streaming_message=False,
        ),
        trace=SimpleNamespace(record=MagicMock()),
        _extras=extras,
        _stopped=False,
        _temp_files=[],
    )
    event.get_extra = lambda key=None, default=None: (
        extras if key is None else extras.get(key, default)
    )
    event.set_extra = lambda key, val: extras.__setitem__(key, val)
    event.get_platform_name = lambda: "aiocqhttp"
    event.get_platform_id = lambda: "qq-main"
    event.get_message_str = lambda: event.message_str
    event.get_messages = lambda: event.message_obj.message
    event.get_group_id = lambda: group_id
    event.get_sender_id = lambda: sender_id
    event.get_message_type = lambda: None
    event.is_private_chat = lambda: not bool(group_id)
    event.is_stopped = lambda: event._stopped
    event.send_typing = AsyncMock()
    event.stop_typing = AsyncMock()
    event.send = AsyncMock()
    event.set_result = MagicMock()
    event.track_temporary_local_file = lambda p: event._temp_files.append(p)
    event.untrack_temporary_local_file = lambda p: (
        event._temp_files.remove(p) if p in event._temp_files else None
    )
    return event


def _make_context(conversation_history: str = "[]"):
    conv = SimpleNamespace(cid="cid-1", history=conversation_history, persona_id=None)
    conv_mgr = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="cid-1"),
        get_conversation=AsyncMock(return_value=conv),
        new_conversation=AsyncMock(return_value="cid-1"),
    )
    persona_mgr = SimpleNamespace(
        get_default_persona_v3=AsyncMock(return_value={"name": "default", "prompt": ""}),
        get_persona_v3_by_id=AsyncMock(return_value=None),
        personas_v3=[],
    )
    ctx = SimpleNamespace(
        conversation_manager=conv_mgr,
        persona_manager=persona_mgr,
        get_config=lambda **_kw: {"provider_settings": {}, "timezone": "UTC"},
        get_provider_by_id=MagicMock(return_value=None),
        get_using_provider=MagicMock(return_value=None),
        get_all_providers=MagicMock(return_value=[]),
        get_llm_tool_manager=MagicMock(
            return_value=SimpleNamespace(get_builtin_tool=MagicMock())
        ),
        companion_telemetry=MindTelemetryObserver(),
        companion_soul=None,
        companion_configuration={},
    )
    return ctx


def _make_provider(provider_id: str = "p1", modalities: list[str] | None = None):
    prov = MagicMock(spec=Provider)
    prov.provider_config = {
        "id": provider_id,
        "modalities": modalities or ["text", "image", "tool_use"],
        "max_context_tokens": 128000,
    }
    prov.get_model.return_value = "test-model"
    prov.meta.return_value = SimpleNamespace(type="openai_chat_completion")
    return prov


@pytest.mark.asyncio
async def test_f01_65_stalled_kb_fails_soft_without_blocking_other_sessions_and_preserves_order(
    monkeypatch,
):
    """#65: A 450s KB stall fails soft within budget, never blocks other sessions, and preserves same-session order."""
    session_a = "aiocqhttp:FriendMessage:f01-session-a"
    session_b = "aiocqhttp:FriendMessage:f01-session-b"
    order_log: list[str] = []
    kb_entered = asyncio.Event()
    session_b_done = asyncio.Event()

    async def fake_retrieve_kb(*, query, umo, context):
        if umo == session_a and query == "turn-1":
            kb_entered.set()
            await asyncio.sleep(450)
            return "never-reached"
        return "fast-kb-hit"

    monkeypatch.setattr(ama, "retrieve_knowledge_base", fake_retrieve_kb)
    monkeypatch.setattr(ama, "_ensure_persona_and_skills", AsyncMock())
    monkeypatch.setattr(ama, "_apply_workspace_extra_prompt", AsyncMock())
    monkeypatch.setattr(
        ama.SessionPluginManager,
        "filter_tools_by_session",
        AsyncMock(side_effect=lambda _e, tools: tools),
    )

    provider = _make_provider()
    cfg = ama.MainAgentBuildConfig(
        tool_call_timeout=30,
        kb_agentic_mode=False,
        add_cron_tools=False,
        llm_safety_mode=False,
        provider_settings={"kb_retrieve_timeout": 0.12},
    )

    async def run_turn(umo: str, label: str, prompt: str):
        async with session_lock_manager.acquire_lock(umo):
            order_log.append(f"start:{label}")
            event = _make_event(umo=umo, text=prompt)
            ctx = _make_context()
            with (
                patch("astrbot.core.astr_main_agent.AgentRunner") as mock_runner_cls,
                patch("astrbot.core.astr_main_agent.AstrAgentContext"),
            ):
                runner = MagicMock()
                runner.reset = AsyncMock()
                mock_runner_cls.return_value = runner
                res = await ama.build_main_agent(
                    event=event,
                    plugin_context=ctx,
                    config=cfg,
                    provider=provider,
                )
            order_log.append(f"end:{label}")
            if label == "B1":
                session_b_done.set()
            return res

    started = time.perf_counter()
    task_a1 = asyncio.create_task(run_turn(session_a, "A1", "turn-1"))
    await asyncio.wait_for(kb_entered.wait(), timeout=2.0)

    # Queue same-session A2 behind A1 AND launch independent session B1 concurrently.
    task_a2 = asyncio.create_task(run_turn(session_a, "A2", "turn-2"))
    task_b1 = asyncio.create_task(run_turn(session_b, "B1", "other-session"))

    # Session B1 MUST finish while Session A1 is still stalled inside its KB budget.
    await asyncio.wait_for(session_b_done.wait(), timeout=1.0)
    assert not task_a1.done()

    res_a1, res_a2, res_b1 = await asyncio.wait_for(
        asyncio.gather(task_a1, task_a2, task_b1),
        timeout=2.0,
    )
    elapsed = time.perf_counter() - started

    assert elapsed < 1.5
    assert res_a1 is not None and res_a2 is not None and res_b1 is not None
    # A1 failed soft without KB text; A2 and B1 got normal KB results.
    assert not any(
        "[Related Knowledge Base Results]" in part.text
        for part in res_a1.provider_request.extra_user_content_parts
    )
    assert any(
        "fast-kb-hit" in part.text
        for part in res_b1.provider_request.extra_user_content_parts
    )
    # Same-session ordering strictly preserved: A1 completes before A2 starts.
    assert order_log.index("start:A1") < order_log.index("end:A1")
    assert order_log.index("end:A1") < order_log.index("start:A2")
    assert order_log.index("start:A2") < order_log.index("end:A2")


@pytest.mark.asyncio
async def test_f01_99_slow_video_text_followup_vs_video_question(monkeypatch):
    """#99: Slow video never stalls unrelated text follow-ups and honestly reports unavailable for video questions."""
    monkeypatch.setattr(ama, "DEFAULT_MEDIA_PREPARE_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(ama, "_ensure_persona_and_skills", AsyncMock())
    monkeypatch.setattr(ama, "_apply_workspace_extra_prompt", AsyncMock())
    monkeypatch.setattr(
        ama.SessionPluginManager,
        "filter_tools_by_session",
        AsyncMock(side_effect=lambda _e, tools: tools),
    )

    provider = _make_provider()
    cfg = ama.MainAgentBuildConfig(
        tool_call_timeout=30,
        kb_agentic_mode=True,
        add_cron_tools=False,
        llm_safety_mode=False,
        provider_settings={"media_prepare_timeout": 0.08},
    )

    async def slow_video_decode(self):
        await asyncio.sleep(450)
        return "/tmp/never.mp4"

    # Case 1: User asks "answer my previous text" alongside a slow video attachment.
    history_json = '[{"role": "user", "content": "What is 2+2?"}]'
    event_text = _make_event(
        text="answer my previous text",
        components=[Plain(text="answer my previous text"), Video(file="slow.mp4")],
    )
    ctx_text = _make_context(conversation_history=history_json)
    with (
        patch.object(Video, "convert_to_file_path", slow_video_decode),
        patch("astrbot.core.astr_main_agent.AgentRunner") as mock_runner_cls,
        patch("astrbot.core.astr_main_agent.AstrAgentContext"),
    ):
        runner = MagicMock()
        runner.reset = AsyncMock()
        mock_runner_cls.return_value = runner
        t0 = time.perf_counter()
        res_text = await ama.build_main_agent(
            event=event_text,
            plugin_context=ctx_text,
            config=cfg,
            provider=provider,
        )
        elapsed_text = time.perf_counter() - t0

    assert elapsed_text < 1.0
    assert res_text is not None
    assert res_text.provider_request.prompt == "answer my previous text"
    assert res_text.provider_request.contexts == [{"role": "user", "content": "What is 2+2?"}]
    assert any(
        part.text == "[Video unavailable]"
        for part in res_text.provider_request.extra_user_content_parts
    )

    # Case 2: User asks "what's in the video" through SourceVisuals when video preparation stalls.
    event_video = _make_event(
        text="what's in the video",
        components=[Plain(text="what's in the video"), Video(file="slow2.mp4")],
    )
    ctx_video = _make_context()

    fake_visual = object.__new__(SourceVisuals)

    async def stalled_prepare_videos(event, request, prov, *, skip_markers=()):
        await asyncio.sleep(450)

    fake_visual.prepare_videos = stalled_prepare_videos
    ctx_video.companion_visual = fake_visual
    ctx_video.sources = SimpleNamespace(
        read=AsyncMock(
            return_value={
                "state": "available",
                "revision": "a" * 64,
                "assets": [{"kind": "video", "position": 1}],
            }
        )
    )

    with (
        patch(
            "astrbot.core.source_native_media.prepare_native_chat_media",
            AsyncMock(return_value=set()),
        ),
        patch("astrbot.core.astr_main_agent.AgentRunner") as mock_runner_cls,
        patch("astrbot.core.astr_main_agent.AstrAgentContext"),
    ):
        runner = MagicMock()
        runner.reset = AsyncMock()
        mock_runner_cls.return_value = runner
        t1 = time.perf_counter()
        res_video = await ama.build_main_agent(
            event=event_video,
            plugin_context=ctx_video,
            config=cfg,
            provider=provider,
        )
        elapsed_video = time.perf_counter() - t1

    assert elapsed_video < 1.0
    assert res_video is not None
    part_texts = [p.text for p in res_video.provider_request.extra_user_content_parts]
    assert (
        "[Video source: preparation timed out; video content has not been interpreted yet]"
        in part_texts
    )
    assert "[Video source: original attachment unavailable]" not in part_texts
    assert "[Video source: content awaiting source-bound preparation]" not in part_texts


@pytest.mark.asyncio
async def test_pre_lock_prepare_file_attachments_runs_outside_session_lock_and_deduplicates(
    monkeypatch,
):
    """_prepare_file_attachments runs before session_lock_manager.acquire_lock and does not duplicate."""
    umo = "aiocqhttp:FriendMessage:f01-prelock-file"
    download_started = asyncio.Event()
    allow_download_finish = asyncio.Event()

    file_comp = File(name="report.pdf", url="https://example.test/report.pdf")
    download_calls = 0

    async def slow_get_file(_self, *_args, **_kwargs):
        nonlocal download_calls
        download_calls += 1
        download_started.set()
        await allow_download_finish.wait()
        return "/tmp/report.pdf"

    monkeypatch.setattr(File, "get_file", slow_get_file)
    event = _make_event(umo=umo, text="summarize", components=[Plain("summarize"), file_comp])

    stage = object.__new__(internal.InternalAgentSubStage)
    ctx = _make_context()
    stage.ctx = SimpleNamespace(plugin_manager=SimpleNamespace(context=ctx))
    stage.streaming_response = False
    stage.show_reasoning = False
    stage.main_agent_cfg = ama.MainAgentBuildConfig(tool_call_timeout=30)

    monkeypatch.setattr(internal, "stop_changed_model_runs", AsyncMock())
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal.SessionServiceManager,
        "should_process_llm_request",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(internal, "build_main_agent", AsyncMock(return_value=None))

    async def consume_stage():
        async for _ in stage.process(event, provider_wake_prefix=""):
            pass

    task = asyncio.create_task(consume_stage())
    await asyncio.wait_for(download_started.wait(), timeout=2.0)

    # While file download is in progress, the session lock for this UMO MUST be free!
    lock_acquired_while_downloading = False
    async with asyncio.timeout(0.5):
        async with session_lock_manager.acquire_lock(umo):
            lock_acquired_while_downloading = True

    assert lock_acquired_while_downloading is True
    allow_download_finish.set()
    await asyncio.wait_for(task, timeout=2.0)

    # prepare_admitted_input() ran inside lock, yet get_file() was only invoked once.
    assert download_calls == 1
    assert event.get_extra("_file_attachments_prepared") is True


@pytest.mark.asyncio
async def test_hung_ffmpeg_subprocess_killed_on_timeout_and_cancellation(
    monkeypatch, tmp_path
):
    """Hung ffmpeg/ffprobe subprocesses are killed and awaited on timeout and cancellation."""

    class HungProcess:
        def __init__(self, partial_path: Path | None = None):
            self.returncode = None
            self.killed = False
            self.waited = False
            self._partial_path = partial_path
            self.communicate_started = asyncio.Event()

        async def communicate(self):
            if self._partial_path is not None:
                self._partial_path.write_bytes(b"partial")
            self.communicate_started.set()
            await asyncio.sleep(450)
            return b"", b""

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            self.waited = True
            return -9

    # 1. Timeout on convert_audio_format removes partial output and kills process.
    out_audio = tmp_path / "out.wav"
    proc_audio = HungProcess(partial_path=out_audio)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=proc_audio)
    )
    src_audio = tmp_path / "in.mp3"
    src_audio.write_bytes(b"ID3fake")

    with pytest.raises(TimeoutError):
        await media_utils.convert_audio_format(
            str(src_audio), output_format="wav", output_path=str(out_audio), timeout=0.05
        )
    assert proc_audio.killed is True
    assert proc_audio.waited is True
    assert not out_audio.exists()

    # 2. Timeout on convert_video_format kills process.
    out_video = tmp_path / "out.mp4"
    proc_video = HungProcess(partial_path=out_video)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=proc_video)
    )
    with pytest.raises(TimeoutError):
        await media_utils.convert_video_format(
            str(tmp_path / "in.mov"),
            output_format="mp4",
            output_path=str(out_video),
            timeout=0.05,
        )
    assert proc_video.killed is True
    assert proc_video.waited is True
    assert not out_video.exists()

    # 3. Cancellation on extract_video_cover kills process and cleans up partial file.
    out_cover = tmp_path / "cover.jpg"
    proc_cover = HungProcess(partial_path=out_cover)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=proc_cover)
    )
    cover_task = asyncio.create_task(
        media_utils.extract_video_cover(
            str(tmp_path / "in.mp4"), output_path=str(out_cover), timeout=30.0
        )
    )
    await asyncio.wait_for(proc_cover.communicate_started.wait(), timeout=2.0)
    cover_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cover_task
    assert proc_cover.killed is True
    assert proc_cover.waited is True
    assert not out_cover.exists()

    # 4. Timeout on get_media_duration kills ffprobe and fails soft to None.
    proc_probe = HungProcess()
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=proc_probe)
    )
    assert await media_utils.get_media_duration(str(src_audio), timeout=0.05) is None
    assert proc_probe.killed is True
    assert proc_probe.waited is True


@pytest.mark.asyncio
async def test_download_file_enforces_bounded_default_and_custom_timeout(
    monkeypatch, tmp_path
):
    """download_file replaces hardcoded 1800s timeout with bounded ClientTimeout."""
    recorded_timeouts: list[object] = []

    class _FakeContent:
        def __init__(self, chunks: list[bytes]):
            self._chunks = list(chunks)

        async def read(self, _size: int) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

    class _FakeResp:
        status = 200
        headers = {"content-length": "2"}

        def __init__(self):
            self.content = _FakeContent([b"ok"])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class _FakeSession:
        def __init__(self, fail_ssl: bool = False):
            self._fail_ssl = fail_ssl

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def get(self, _url, **kwargs):
            recorded_timeouts.append(kwargs.get("timeout"))
            if self._fail_ssl:
                raise FakeSSLError("ssl fail")
            return _FakeResp()

    class FakeSSLError(Exception):
        pass

    sessions = [_FakeSession(), _FakeSession(), _FakeSession(fail_ssl=True), _FakeSession()]
    monkeypatch.setattr(io_utils.aiohttp, "TCPConnector", lambda **_kw: object())
    monkeypatch.setattr(
        io_utils.aiohttp, "ClientSession", lambda **_kw: sessions.pop(0)
    )
    monkeypatch.setattr(io_utils.aiohttp, "ClientConnectorSSLError", FakeSSLError)
    monkeypatch.setattr(io_utils.aiohttp, "ClientConnectorCertificateError", FakeSSLError)

    # Default timeout -> ClientTimeout(total=60.0, sock_connect=15.0, sock_read=30.0)
    await io_utils.download_file("https://example.test/a.bin", str(tmp_path / "a.bin"))
    default_to = recorded_timeouts[0]
    assert isinstance(default_to, aiohttp.ClientTimeout)
    assert default_to.total == 60.0
    assert default_to.sock_connect == 15.0
    assert default_to.sock_read == 30.0

    # Custom small timeout -> clamped sock_connect and sock_read
    await io_utils.download_file(
        "https://example.test/b.bin", str(tmp_path / "b.bin"), timeout=5.0
    )
    custom_to = recorded_timeouts[1]
    assert isinstance(custom_to, aiohttp.ClientTimeout)
    assert custom_to.total == 5.0
    assert custom_to.sock_connect == 5.0
    assert custom_to.sock_read == 5.0

    # SSL fallback also respects bounded timeout
    await io_utils.download_file(
        "https://example.test/c.bin", str(tmp_path / "c.bin"), timeout=12.0
    )
    fallback_to = recorded_timeouts[3]
    assert isinstance(fallback_to, aiohttp.ClientTimeout)
    assert fallback_to.total == 12.0


@pytest.mark.asyncio
async def test_qwen_audio_stt_get_segments_outer_timeout_bounds_pipeline():
    """QwenAudioSTTProvider.get_segments enforces an outer timeout across upload/submit/poll."""
    default_prov = QwenAudioSTTProvider({"api_key": "k"}, {})
    assert default_prov.pipeline_timeout == DEFAULT_STT_PIPELINE_TIMEOUT_SECONDS

    prov = QwenAudioSTTProvider({"api_key": "k", "timeout": 0.08}, {})
    prov._session_for_request = AsyncMock(return_value=object())

    async def slow_upload(_session, _path):
        await asyncio.sleep(450)
        return "oss://never"

    prov._upload = slow_upload
    started = time.perf_counter()
    with pytest.raises(TimeoutError, match="ASR pending"):
        await prov.get_segments("local_audio.wav")
    assert time.perf_counter() - started < 1.0


@pytest.mark.asyncio
async def test_request_img_caption_timeout_cancels_orphan_only_without_other_waiters(
    tmp_path,
):
    """_request_img_caption cancels stalled task when last waiter leaves, but keeps it alive for remaining waiters."""
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    # Case 1: Single waiter times out -> underlying task is cancelled cleanly.
    cancelled_flag = asyncio.Event()
    prov1 = _make_provider("cap-1")

    async def stalled_chat(**_kwargs):
        try:
            await asyncio.sleep(450)
        except asyncio.CancelledError:
            cancelled_flag.set()
            raise

    prov1.text_chat = stalled_chat
    ctx1 = _make_context()
    ctx1.get_provider_by_id = MagicMock(return_value=prov1)

    with pytest.raises(TimeoutError):
        await ama._request_img_caption(
            "cap-1", {}, [str(img)], ctx1, scope="s1", timeout=0.05
        )
    await asyncio.wait_for(cancelled_flag.wait(), timeout=1.0)
    assert ctx1._image_caption_request_pending == {}
    assert ctx1._image_caption_request_waiters == {}

    # Case 2: Two waiters share one task -> first times out, second still gets result.
    prov2 = _make_provider("cap-2")
    call_count = 0

    async def slow_then_ok(**_kwargs):
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.15)
        return LLMResponse(role="assistant", completion_text="shared caption")

    prov2.text_chat = slow_then_ok
    ctx2 = _make_context()
    ctx2.get_provider_by_id = MagicMock(return_value=prov2)

    w1 = asyncio.create_task(
        ama._request_img_caption("cap-2", {}, [str(img)], ctx2, scope="s2", timeout=0.05)
    )
    w2 = asyncio.create_task(
        ama._request_img_caption("cap-2", {}, [str(img)], ctx2, scope="s2", timeout=1.0)
    )
    with pytest.raises(TimeoutError):
        await w1
    assert await w2 == "shared caption"
    assert call_count == 1
    assert ctx2._image_caption_request_pending == {}
    assert ctx2._image_caption_request_waiters == {}


@pytest.mark.asyncio
async def test_quoted_enrichment_timeout_preserves_partial_or_reports_unavailable(
    monkeypatch,
):
    """_process_quote_message bounds optional quoted text enrichment without fabricating content."""
    async def stalled_extract(*_args, **_kwargs):
        await asyncio.sleep(450)
        return "never"

    monkeypatch.setattr(ama, "extract_quoted_message_text", stalled_extract)
    ctx = _make_context()

    # Partial local message_str preserved on timeout.
    reply_partial = Reply(
        id="r1", sender_id="100", sender_nickname="Bob", message_str="exact local quote"
    )
    ev1 = _make_event(text="hi", components=[reply_partial, Plain("hi")])
    req1 = ProviderRequest(prompt="hi")
    await ama._process_quote_message(ev1, req1, "", ctx, fetch_timeout=0.05)
    assert any("exact local quote" in p.text for p in req1.extra_user_content_parts)

    # Empty local message_str reports honest unavailable on timeout.
    reply_empty = Reply(id="r2", sender_id="100", sender_nickname="Bob", message_str="")
    ev2 = _make_event(text="hi", components=[reply_empty, Plain("hi")])
    req2 = ProviderRequest(prompt="hi")
    await ama._process_quote_message(ev2, req2, "", ctx, fetch_timeout=0.05)
    assert any(
        "[Quoted message unavailable]" in p.text for p in req2.extra_user_content_parts
    )


@pytest.mark.asyncio
async def test_wire_nextgen_turn_seams_defers_stalled_radar_and_single_prefix_compute(
    monkeypatch,
):
    """Stalled radar SQLite write detaches into tracked task, and deferred telemetry computes prefix once."""
    monkeypatch.setattr(ama, "DEFAULT_RADAR_INGEST_INLINE_WAIT_SECONDS", 0.05)

    radar_started = asyncio.Event()
    radar_release = asyncio.Event()

    async def stalled_ingest(**_kwargs):
        radar_started.set()
        await radar_release.wait()

    soul = SimpleNamespace(
        get_frozen_digest=AsyncMock(return_value={}),
        radar=SimpleNamespace(ingest_group_moment=stalled_ingest),
        store=SimpleNamespace(
            list_active_obsessions=AsyncMock(return_value=[]),
            list_aesthetic_genes=AsyncMock(return_value=[]),
        ),
    )
    ctx = _make_context()
    ctx.companion_soul = soul
    ctx.companion_configuration = {"identity": {"owner_ids": ["owner"]}}

    event = _make_event(
        umo="aiocqhttp:GroupMessage:g1",
        text="we are talking about a really interesting gardening project today",
        group_id="g1",
        sender_id="member-2",
    )
    event.set_extra("_nextgen_defer_telemetry", True)

    req = ProviderRequest(
        prompt="hi",
        system_prompt="STATIC PROMPT",
        session_id="g1",
        conversation=SimpleNamespace(cid="g1", persona_id="p"),
    )
    tools = ToolSet()
    tools.add_tool(
        FunctionTool(
            name="ping",
            description="ping",
            parameters={"type": "object", "properties": {}},
            handler=None,
        )
    )
    req.func_tool = tools

    build_calls = 0
    orig_build = PromptPrefixStabilizer.build_frozen_prefix

    def spy_build(self, payload, schemas):
        nonlocal build_calls
        build_calls += 1
        return orig_build(self, payload, schemas)

    monkeypatch.setattr(PromptPrefixStabilizer, "build_frozen_prefix", spy_build)

    t0 = time.perf_counter()
    await ama._wire_nextgen_turn_seams(event, req, ctx)
    elapsed = time.perf_counter() - t0

    # Radar stalled -> detached cleanly after inline wait budget, never stalled agent_build_ms.
    assert elapsed < 0.8
    assert radar_started.is_set()
    assert len(getattr(ctx, "_nextgen_radar_tasks", set())) == 1
    # Deferred telemetry did NOT redundantly compute PromptPrefixStabilizer before finalize.
    assert build_calls == 0

    ama.finalize_nextgen_turn_telemetry(event, req, ctx)
    assert build_calls == 1
    assert req._nextgen_prefix_hash

    # Clean up tracked background radar task.
    radar_release.set()
    await asyncio.gather(*list(ctx._nextgen_radar_tasks), return_exceptions=True)
    assert ctx._nextgen_radar_tasks == set()
