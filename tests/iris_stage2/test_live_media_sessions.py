"""Stalled video in the native main agent with an independent conversation."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core import astr_main_agent as ama
from astrbot.core.message.components import Plain, Video
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.provider.provider import Provider
from astrbot.core.utils.session_lock import session_lock_manager
from tests.test_iris_tomorrow_w1_f01_perf import _make_context, _make_event


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "stream", "video_count"),
    [
        ("刚才说的花是什么？", False, 1),
        ("视频里开的是什么花？", False, 1),
        ("这两段视频和昨天聊的花有关吗？", True, 2),
    ],
)
async def test_blocked_video_and_independent_window_reach_provider(
    monkeypatch, query, stream, video_count
):
    """#65/99. Measure from admission to runner completion, not just request assembly."""
    blocked = asyncio.Event()
    cancelled = asyncio.Event()
    other_returned_before_cancel = []
    entries, requests, finished = [], [], []
    latency = {}
    history = "昨天在河边看到了木槿"
    started_decoders, stopped_decoders = [], []
    first_delta = {}
    delta_text = {}
    limit = ama.DEFAULT_MEDIA_PREPARE_TIMEOUT_SECONDS if stream else 0.65
    fast = "今天还画画吗？"
    later = "我说的是前面聊到的那朵花。"

    async def decode(self):
        started_decoders.append(self.file)
        blocked.set()
        try:
            await asyncio.sleep(450)
        finally:
            stopped_decoders.append(self.file)
            cancelled.set()
        raise AssertionError("Decoder did not time out")

    class OfflineProvider(Provider):
        def get_current_key(self):
            return ""

        def set_key(self, key):
            raise AssertionError("Unexpected model failover")

        async def get_models(self):
            return ["offline"]

        def capture(self, kwargs):
            material = str(kwargs["contexts"])
            requests.append(material)
            if fast in material:
                other_returned_before_cancel.append(not cancelled.is_set())
            # Transport probes must not supply a scripted answer to the question.
            return f"packet-{len(requests)}"

        async def text_chat(self, **kwargs):
            assert not stream
            return LLMResponse(role="assistant", completion_text=self.capture(kwargs))

        async def text_chat_stream(self, **kwargs):
            assert stream
            packet = self.capture(kwargs)
            for part in (packet[:3], packet[3:]):
                yield LLMResponse(role="assistant", completion_text=part, is_chunk=True)
                await asyncio.sleep(0)
            yield LLMResponse(role="assistant", completion_text=packet, is_chunk=False)

    monkeypatch.setattr(Video, "convert_to_file_path", decode)
    monkeypatch.setattr(ama, "_ensure_persona_and_skills", AsyncMock())
    monkeypatch.setattr(ama, "_apply_workspace_extra_prompt", AsyncMock())
    monkeypatch.setattr(ama, "AstrAgentContext", SimpleNamespace)
    monkeypatch.setattr(
        ama.SessionPluginManager,
        "filter_tools_by_session",
        AsyncMock(side_effect=lambda event, tools: tools),
    )
    provider = OfflineProvider(
        {
            "id": "offline",
            "type": "openai_chat_completion",
            "modalities": ["text", "image", "tool_use"],
            "max_context_tokens": 128000,
        },
        {},
    )
    provider.set_model("offline")
    cfg = ama.MainAgentBuildConfig(
        tool_call_timeout=30,
        kb_agentic_mode=True,
        add_cron_tools=False,
        llm_safety_mode=False,
        streaming_response=stream,
        provider_settings={} if stream else {"media_prepare_timeout": limit},
    )

    async def turn(user, text):
        start = time.perf_counter()
        parts = [Plain(text=text)]
        if text == query:
            parts.extend(Video(file=f"stall-{i}.mp4") for i in range(video_count))
        event = _make_event(
            umo="aiocqhttp:FriendMessage:" + user,
            sender_id=user,
            components=parts,
            text=text,
        )
        ctx = _make_context(
            json.dumps([{"role": "user", "content": history}])
            if user == "200"
            else "[]"
        )
        # This bare provider fixture has no loaded plugins. Do not invoke
        # unbound class decorators left in the registry by test collection.
        event.plugins_name = []
        ctx.conversation_manager.get_conversation.return_value.token_usage = 0
        async with session_lock_manager.acquire_lock(event.unified_msg_origin):
            entries.append(text)
            built = await ama.build_main_agent(
                event=event, plugin_context=ctx, config=cfg, provider=provider
            )
            runner = built.agent_runner
            async for item in runner.step_until_done(max_step=2):
                if item.type == "streaming_delta":
                    first_delta.setdefault(
                        text, round((time.perf_counter() - start) * 1000, 2)
                    )
                    delta_text.setdefault(text, []).append(
                        item.data["chain"].get_plain_text()
                    )
            latency[text] = round((time.perf_counter() - start) * 1000, 2)
            finished.append(text)
            return runner.final_llm_resp.completion_text

    current = asyncio.create_task(turn("200", query))
    queued = []
    try:
        await asyncio.wait_for(blocked.wait(), 3)
        queued = [
            asyncio.create_task(turn("200", later)),
            asyncio.create_task(turn("201", fast)),
        ]
        tasks = [current, *queued]
        done, pending = await asyncio.wait(tasks, timeout=limit + 4)
        print(
            "video_scenario_ms",
            query,
            latency,
            "first_delta",
            first_delta,
            "unfinished_before_teardown",
            len(pending),
            "decoders",
            len(started_decoders),
        )
        for task in done:
            task.result()
        assert not pending
        results = [task.result() for task in tasks]
    finally:
        for item in (current, *queued):
            if not item.done():
                item.cancel()
        await asyncio.gather(current, *queued, return_exceptions=True)
    assert results == ["packet-2", "packet-3", "packet-1"]
    assert entries == [query, fast, later]
    assert finished == [fast, query, later]
    assert len(requests) == 3
    assert history not in requests[0] and fast in requests[0]
    assert history in requests[1] and query in requests[1]
    assert requests[1].count("[Video unavailable]") == video_count
    assert "stall-" not in requests[1]
    assert history in requests[2] and later in requests[2] and fast not in requests[2]
    assert cancelled.is_set() and other_returned_before_cancel == [True]
    assert started_decoders == stopped_decoders == ["stall-0.mp4"]
    if stream:
        assert first_delta[fast] < first_delta[query]
        assert first_delta[later] >= limit * 900
        assert first_delta[fast] < 3000
        assert limit * 900 <= first_delta[query] <= (limit + 3) * 1000
        for text, packet in zip((query, later, fast), results, strict=True):
            assert "".join(delta_text[text]) == packet


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_for_record", [False, True])
async def test_quoted_video_source_timeout_preserves_the_source_writer(wait_for_record):
    """Use the same budget for the source barrier and the authorized source read."""
    from astrbot.core.provider.entities import ProviderRequest
    from astrbot.core.source_visuals import SourceVisuals

    event = _make_event(text="接着刚才说")
    req = ProviderRequest(prompt=event.message_str)
    release = asyncio.Event()
    calls = []

    async def read(event, source_id, revision):
        calls.append((source_id, revision))
        await release.wait()

    writer = asyncio.create_task(release.wait())
    if wait_for_record:
        event.set_extra("_source_record_task", writer)
    context = SimpleNamespace(
        companion_visual=object.__new__(SourceVisuals),
        sources=SimpleNamespace(read=read),
    )
    try:
        await asyncio.wait_for(
            ama._append_video_attachment(
                req,
                None,
                quoted=True,
                event=event,
                plugin_context=context,
                quoted_binding=("41", 0, "real-revision"),
                timeout_seconds=0.04,
            ),
            timeout=1,
        )
        assert calls == ([] if wait_for_record else [("41", "real-revision")])
        assert not writer.done()
        assert req.prompt == "接着刚才说"
        assert [p.text for p in req.extra_user_content_parts] == ["[Video unavailable]"]
        assert not event.get_extra("_source_video_bindings")
    finally:
        release.set()
        await writer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "skip"),
    [
        ("先不用看视频了，刚才说的花是什么？", True),
        ("视频先别看，回一下上条消息。", True),
        ("她说‘不用看视频’，你看得出是什么花吗？", False),
        ("不是不用看视频，给我讲讲里面的花。", False),
        ("先不用看视频了，还是帮我看看视频里的花吧。", False),
    ],
)
async def test_explicitly_deferred_video_does_not_block_the_text_turn(
    monkeypatch, query, skip
):
    """Do not fetch a clip that the sender has explicitly deferred."""
    calls = []

    async def decode(self):
        calls.append(self.file)
        await asyncio.Event().wait()

    monkeypatch.setattr(Video, "convert_to_file_path", decode)
    component = Video(file="deferred.mp4")
    event = _make_event(text=query, components=[Plain(text=query), component])
    budget = {} if skip else {"media_prepare_timeout": 0.04}
    async with asyncio.timeout(1):
        req, _ = await ama.collect_initial_request(
            event,
            _make_context(
                json.dumps([{"role": "user", "content": "先前聊到的是木槿"}])
            ),
            ama.MainAgentBuildConfig(tool_call_timeout=5, provider_settings=budget),
        )
    assert req.prompt == query
    assert "木槿" in str(req.contexts)
    assert calls == ([] if skip else [component.file])
    assert not event.get_extra("_source_video_bindings")
    assert "deferred.mp4" not in str(req.extra_user_content_parts)
    assert event.get_messages()[-1] is component


@pytest.mark.asyncio
async def test_timeout_inside_transcription_preserves_remaining_video_budget():
    from astrbot.core.agent.message import TextPart
    from astrbot.core.provider.entities import ProviderRequest
    from astrbot.core.source_audio import SourceAudio
    from astrbot.core.source_visuals import SourceVisuals

    class Audio(SourceAudio):
        async def prepare_records(self, event, request, *, skip_markers=()):
            raise TimeoutError("STT timeout raised before shared deadline")

    class Visual(SourceVisuals):
        async def prepare_videos(self, event, request, provider, *, skip_markers=()):
            video.text = "actual frames survived"

    event = _make_event(text="这两段分别是什么？")
    voice = TextPart(text="[Voice source: awaiting source-bound transcription]")
    video = TextPart(text="[Video source: content awaiting source-bound preparation]")
    event.set_extra("_source_record_bindings", (("21", "a", 0, voice),))
    event.set_extra("_source_video_bindings", (("21", "a", 1, video),))
    req = ProviderRequest(
        prompt=event.message_str, extra_user_content_parts=[voice, video]
    )
    ctx = SimpleNamespace(
        companion_audio=object.__new__(Audio), companion_visual=object.__new__(Visual)
    )
    provider = SimpleNamespace(
        provider_config={"modalities": ["text"]}, get_model=lambda: "text"
    )
    budget = ama._MediaPreparationBudget(1)
    await ama._prepare_bound_media(event, req, provider, ctx, budget)
    assert budget.remaining > 0
    assert voice.text == "[Voice unavailable]"
    assert video.text == "actual frames survived"
    assert req.prompt == event.message_str
