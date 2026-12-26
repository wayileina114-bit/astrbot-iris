from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.message.components import Plain, Reply
from astrbot.core.pipeline.content_safety_check.stage import ContentSafetyCheckStage
from astrbot.core.pipeline.content_safety_check.strategies.strategy import (
    StrategySelector,
)


@pytest.mark.asyncio
async def test_content_safety_checks_combined_message_text_once():
    event = SimpleNamespace(
        is_at_or_wake_command=False,
        get_message_str=lambda: "current message",
        get_messages=lambda: [Reply(id="1", message_str="quoted message")],
        stop_event=Mock(),
    )
    stage = ContentSafetyCheckStage()
    stage.strategy_selector = SimpleNamespace(check=Mock(return_value=(True, "")))

    async for _ in stage.process(event):
        pass

    stage.strategy_selector.check.assert_called_once_with(
        "current message\nquoted message"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "keyword", "check_text", "expected_stopped"),
    [
        (
            Reply(id="1", message_str="引用中包含淀粉砖"),
            "淀粉砖",
            None,
            True,
        ),
        (
            Reply(id="1", message_str="", chain=[Plain("引用中包含淀粉砖")]),
            "淀粉砖",
            None,
            True,
        ),
        (
            Reply(id="1", message_str="引用中包含淀粉砖"),
            "^你说呢\n引用中包含淀粉砖$",
            None,
            True,
        ),
        (
            Reply(id="1", message_str="引用中包含淀粉砖"),
            "淀粉砖",
            "",
            False,
        ),
    ],
)
async def test_content_safety_checks_quoted_text_only_for_inbound_messages(
    reply: Reply,
    keyword: str,
    check_text: str | None,
    expected_stopped: bool,
):
    stopped = False

    def stop_event() -> None:
        nonlocal stopped
        stopped = True

    event = SimpleNamespace(
        is_at_or_wake_command=False,
        get_message_str=lambda: "你说呢",
        get_messages=lambda: [reply],
        stop_event=stop_event,
    )
    stage = ContentSafetyCheckStage()
    stage.strategy_selector = StrategySelector(
        {
            "internal_keywords": {
                "enable": True,
                "extra_keywords": [keyword],
            },
            "baidu_aip": {"enable": False},
        }
    )

    async for _ in stage.process(event, check_text=check_text):
        pass

    assert stopped is expected_stopped


@pytest.mark.asyncio
@pytest.mark.parametrize("wake", [True, False])
@pytest.mark.parametrize("allowed", [True, False])
async def test_pipeline_never_processes_or_echoes_blocked_input(wake, allowed):
    from astrbot.core.pipeline.scheduler import PipelineScheduler

    stop = Mock()
    event = SimpleNamespace(
        is_at_or_wake_command=wake,
        get_message_str=lambda: "input text",
        get_messages=lambda: [],
        is_stopped=lambda: stop.called,
        stop_event=stop,
        set_result=Mock(),
        send=AsyncMock(),
    )
    stage = ContentSafetyCheckStage()
    stage.strategy_selector = SimpleNamespace(check=lambda _: (allowed, ""))
    downstream = AsyncMock()
    scheduler = PipelineScheduler.__new__(PipelineScheduler)
    scheduler.stages = [stage, SimpleNamespace(process=downstream)]
    await scheduler._process_stages(event)
    assert downstream.await_count == int(allowed)
    assert stop.called is not allowed
    assert event.send.await_count == int(wake and not allowed)
    if event.send.await_count:
        notice = event.send.await_args.args[0]
        assert notice.is_stopped()
        assert "blocked" in notice.chain[0].text
        assert "input text" not in notice.chain[0].text
