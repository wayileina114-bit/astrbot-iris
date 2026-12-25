"""Keep actual held-tool follow-ups and delivered messages in the same QQ turn."""

import asyncio
import json
from contextlib import AsyncExitStack

import pytest

from astrbot.core.astr_main_agent import MainAgentBuildConfig
from astrbot.core.message.components import Video
from astrbot.core.pipeline.process_stage.follow_up import (
    finalize_follow_up_capture,
    prepare_follow_up_capture,
    try_capture_follow_up,
)
from astrbot.core.source_images import SourceImages
from tests.iris_stage2.test_autonomy_pipeline import _UMO, PERSONA, dialogue_transport


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_late_video_enters_one_source_bound_tool_turn(
    tmp_path, monkeypatch, stream
):
    async with (
        dialogue_transport(tmp_path, monkeypatch) as t,
        AsyncExitStack() as stack,
    ):
        ctx = t.ctx

        async def persona(**kwargs):
            return PERSONA, None, None, False

        ctx.persona_manager.resolve_selected_persona = persona
        ctx.get_platform_inst = lambda pid: t.adapter if pid == "default" else None
        images = ctx.companion_images = SourceImages(
            t.sources, root=tmp_path / "images"
        )
        stack.push_async_callback(images.close)
        attempts = []

        async def stall(self):
            attempts.append(self.file)
            await asyncio.Event().wait()

        monkeypatch.setattr(Video, "convert_to_file_path", stall)
        journal = ctx.companion_hooks.input_journal
        captured = []
        text = "补发一段视频，是刚才提到的木槿"

        def media():
            return [{"type": "video", "data": {"file": "offline-video.mp4"}}]

        async def arrive(runner):
            event = await t.incoming_event(812, text, media())
            await stack.enter_async_context(t.sources.bind(event))
            assert await ctx.companion_hooks.admit_direct(event)
            assert await journal.accept(event)
            continuation = await journal.followup(
                event,
                MainAgentBuildConfig(
                    tool_call_timeout=10,
                    provider_settings={"media_prepare_timeout": 0.15},
                ),
            )
            assert continuation and continuation.current(runner)
            capture = try_capture_follow_up(event, native_source=continuation)
            assert capture
            captured.append(capture)

        try:
            async with asyncio.timeout(7):
                await t.speak(
                    811,
                    "continue",
                    "看到了你的补充。",
                    "给你看个东西",
                    collect=True,
                    on_tool=arrive,
                    stream=stream,
                )
            assert len(captured) == 1
            capture = captured[0]
            consumed, activated = await asyncio.wait_for(
                prepare_follow_up_capture(capture), 1
            )
            assert consumed and not activated and capture.ticket.native_collected
            assert attempts == ["offline-video.mp4"]
            assert len(t.generations) == 2 and len(t.bot.sends) == 1
            assert text not in str(t.generations[0]["contexts"])
            sent = str(t.generations[1]["contexts"])
            assert text in sent and "[Video unavailable]" in sent
            assert "offline-video.mp4" not in sent
            saved = json.loads(
                (await ctx.conversation_manager.get_conversation(_UMO, t.cid)).history
            )
            assert any(text in str(row) for row in saved if row["role"] == "user")
            assert text not in str([row for row in saved if row["role"] == "assistant"])
            assert (
                await t.speak(
                    812, "continue", "重复回复", text, images=media(), collect=True
                )
                is None
            )
            await t.speak(
                813, "continue", "接着聊", "还有件事", collect=True, stream=stream
            )
            assert text in str(t.generations[-1]["contexts"])
            assert len(t.generations) == 3 and len(t.bot.sends) == 2
        finally:
            for capture in captured:
                await finalize_follow_up_capture(
                    capture,
                    activated=locals().get("activated", False),
                    consumed_marked=locals().get("consumed", False),
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stream", "outcome"),
    [
        (True, "silent"),
        (True, "wait"),
        (True, "three"),
        (True, "partial"),
        (True, "unknown"),
        (True, "duplicate"),
        (True, "invalid"),
        (False, "unknown"),
        (False, "timeout"),
        (False, "accepted"),
    ],
)
async def test_reply_counts_and_replay_match_actual_onebot_ids(
    tmp_path, monkeypatch, stream, outcome
):
    async with dialogue_transport(tmp_path, monkeypatch) as t:

        async def persona(**kwargs):
            return PERSONA, None, None, False

        ctx = t.ctx
        ctx.persona_manager.resolve_selected_persona = persona
        ctx.get_platform_inst = lambda pid: t.adapter if pid == "default" else None
        original = t.bot.send_private_msg
        attempts = []
        confirmed = []
        unconfirmed = []

        async def send(**kwargs):
            text = "".join(
                p["data"]["text"] for p in kwargs["message"] if p["type"] == "text"
            )
            attempts.append(text)
            if outcome == "timeout":
                raise TimeoutError("Synthetic transport failure")
            if outcome in {"duplicate", "invalid"} and len(attempts) == 2:
                unconfirmed.append(text)
                await original(**kwargs)
                if outcome == "duplicate":
                    return {"message_id": 8101}
                return {"message_id": 8102, "status": "failed", "retcode": 1200}
            if outcome == "unknown" or (outcome == "partial" and len(attempts) == 2):
                unconfirmed.append(text)
                t.bot.response = "unknown"
            else:
                confirmed.append(text)
                t.bot.response = "accepted"
            return await original(**kwargs)

        t.bot.send_private_msg = send
        silent = outcome in {"wait", "silent"}
        segments = [] if silent else ["山茶花A1。"]
        if outcome in {"three", "partial", "duplicate", "invalid"}:
            segments += ["纸风车B2。", "木槿C3。"]
        choice = outcome if silent else "continue"
        turn = await t.speak(
            851,
            choice,
            "\n\n".join(segments),
            "路上看见了什么？",
            collect=True,
            stream=stream,
        )
        task = turn.get_extra("_companion_commit_task")
        if task:
            await task
        assert [s.strip() for s in attempts] == segments
        receipt = turn.get_extra("_host_response_send_receipt")
        print(
            "transport",
            stream,
            outcome,
            "attempts",
            len(attempts),
            "ack",
            len(confirmed),
            "unknown",
            len(unconfirmed),
            "recorded",
            getattr(receipt, "accepted_sends", None),
            getattr(receipt, "failed_sends", None),
        )
        next_turn = await t.speak(
            852, "silent", "", "刚才你说了什么？", collect=True, stream=stream
        )
        material = str(t.generations[-1]["contexts"])
        for piece in segments:
            assert (piece in material) == any(piece in actual for actual in confirmed)
        assert len(attempts) == len(segments)
        if outcome == "duplicate":
            source = await t.sources.read(turn, "8101")
            assert source["text"].strip() == segments[0]
        assert (turn.get_extra("_host_conversation_reply_accepted") is True) == bool(
            confirmed
        )
        assert receipt is not None or silent
        if receipt is not None:
            assert receipt.accepted_sends == len(confirmed)
            assert receipt.failed_sends == int(outcome == "timeout")
            assert getattr(receipt, "unconfirmed_sends", 0) == len(unconfirmed)
        assert (turn.get_extra("llm_reply_progress") or {}).get(
            "accepted_parts", 0
        ) == len(confirmed)
        assert not next_turn.get_extra("_host_conversation_reply_accepted")


@pytest.mark.asyncio
async def test_second_qq_paragraph_timeout_does_not_erase_first_or_replay_draft(
    tmp_path, monkeypatch
):
    async with dialogue_transport(tmp_path, monkeypatch) as t:

        async def persona(**kwargs):
            return PERSONA, None, None, False

        ctx = t.ctx
        ctx.persona_manager.resolve_selected_persona = persona
        ctx.get_platform_inst = lambda pid: t.adapter if pid == "default" else None
        original = t.bot.send_private_msg
        attempts = []

        async def send(**kwargs):
            text = kwargs["message"][0]["data"]["text"]
            attempts.append(text.strip())
            if len(attempts) == 2:
                raise TimeoutError("Simulated QQ transport loss")
            return await original(**kwargs)

        t.bot.send_private_msg = send
        first, second, third = "已发出AA。", "没有回音BB。", "未尝试CC。"
        try:
            await t.speak(
                861,
                "continue",
                "\n\n".join([first, second, third]),
                "这会儿呢？",
                collect=True,
                stream=True,
            )
        except TimeoutError:
            pass
        assert attempts == [first, second]
        await t.speak(862, "silent", "", "你发了什么？", collect=True, stream=True)
        assistant = str(
            [m.content for m in t.generations[-1]["contexts"] if m.role == "assistant"]
        )
        saved = json.loads(
            (await ctx.conversation_manager.get_conversation(_UMO, t.cid)).history
        )
        assert second not in str(saved) and third not in str(saved)
        assert first in assistant and second not in assistant and third not in assistant
        assert attempts == [first, second]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["lineage", "owner"])
async def test_late_binding_loss_does_not_archive_an_unconfirmed_qq_draft(
    tmp_path, monkeypatch, failure
):
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
        InternalAgentSubStage,
    )

    async with dialogue_transport(tmp_path, monkeypatch) as t:

        async def persona(**kwargs):
            return PERSONA, None, None, False

        ctx = t.ctx
        ctx.persona_manager.resolve_selected_persona = persona
        ctx.get_platform_inst = lambda pid: t.adapter if pid == "default" else None
        original = InternalAgentSubStage._save_to_history
        observed = []
        draft = "NEVER_ACKNOWLEDGED_7123"

        async def archive(writer, event, *args, **kwargs):
            observed.append(event.get_extra("_host_response_send_receipt"))
            with monkeypatch.context() as scoped:
                if failure == "lineage":

                    def fail(*args, **kwargs):
                        raise ValueError("Input no longer bound")

                    scoped.setattr(ctx.companion.history, "bind_tail", fail)
                else:
                    event.set_extra("_companion_hook_owner", None)
                return await original(writer, event, *args, **kwargs)

        t.bot.response = "unknown"
        with monkeypatch.context() as scoped:
            scoped.setattr(InternalAgentSubStage, "_save_to_history", archive)
            await t.speak(891, "continue", draft, "刚才的那阵风呢？", collect=True)
        assert len(observed) == 1 and observed[0].unconfirmed_sends == 1
        saved = (await ctx.conversation_manager.get_conversation(_UMO, t.cid)).history
        assert draft not in str(saved)
        await t.speak(892, "silent", "", "你刚才说过什么？", collect=True)
        assert draft not in str(t.generations[-1]["contexts"])
