"""Observe misattributed model proposals at the host's actual consumers."""

import asyncio

import pytest

from astrbot.core.companion.scheduler import IntentionScheduler
from astrbot.core.cron.manager import CronJobManager
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "answer", "actions", "expected"),
    [
        ("需要我提醒你报名吗？", "嗯", ["报名"], ["报名"]),
        (
            "要我明天提醒你交报名表吗？",
            "好的",
            ["提醒主人交报名表"],
            ["提醒主人交报名表"],
        ),
        ("需要我提醒你报名吗？", "嗯", ["提醒你还书"], []),
        ("明天八点我提醒你去报名吗？", "嗯", ["明天八点提醒你去还书"], []),
        ("要我提醒你去图书馆还书吗？", "好", ["提醒你去图书馆报名"], []),
        ("明天我提醒你报名，好吗？", "行", ["明天提醒主人报名"], ["明天提醒主人报名"]),
        ("要帮你把报名表交了吗？", "嗯", ["帮你还书"], []),
        ("我要提醒你交报名表吗？", "嗯", ["提醒你交报名表"], ["提醒你交报名表"]),
        ("报名的时间还早，你吃过饭了吗？", "嗯", ["报名"], []),
        ("需要我提醒你报名吗？还是提醒你还书？", "嗯", ["还书"], []),
        ("要提醒你报名还是还书？", "可以", ["报名"], []),
        ("需要我提醒你报名吗？", "嗯", ["报名", "还书"], []),
        ("需要我提醒你报名吗？", "算了", ["报名"], []),
        ("需要我提醒你报名吗？", "嗯", ["报名", "还书", "独立事项"], ["独立事项"]),
    ],
)
async def test_brief_acknowledgment_at_qq_and_cron(
    tmp_path, monkeypatch, question, answer, actions, expected
):
    """One short message cannot give consent for an unrelated action."""
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=True) as (
        host,
        pipeline,
        provider,
        times,
    ):
        ctx = host.ctx

        async def unused(*args, **kwargs):
            raise AssertionError("A future job should not run during this dialogue")

        ctx.cron_manager = CronJobManager(host.db)
        ctx.companion_scheduler = bridge = IntentionScheduler(ctx, execute=unused)
        try:
            provider.response = {
                "choice": "continue",
                "delivery": "text",
                "reply": question,
                "private": {},
            }
            first = await host.incoming_event(
                7401, "除了别的安排，明天记得提醒我处理独立事项。"
            )
            await asyncio.wait_for(pipeline.execute(first), 12)
            assert first.get_extra("_host_conversation_reply_accepted")
            proposals = [
                {
                    "operation": "schedule",
                    "key": "topic" + str(index),
                    "reason": action,
                    "delay_seconds": 7200,
                    "wake_on_message": False,
                    "source_ids": ["7401" if action == "独立事项" else "7402"],
                }
                for index, action in enumerate(actions)
            ]
            provider.response = {
                "choice": "continue",
                "delivery": "text",
                "reply": "那我把画收好了。",
                "private": {"intentions": proposals},
            }
            second = await host.incoming_event(7402, answer)
            await asyncio.wait_for(pipeline.execute(second), 12)
            task = second.get_extra("_companion_commit_task")
            if task:
                await task
            rows = await ctx.companion.list_intents(second)
            jobs = await ctx.cron_manager.list_jobs()
            assert [row["reason"] for row in rows] == expected
            assert len(jobs) == len(expected)
            assert {j.payload["intent_id"] for j in jobs} == {
                r["intent_id"] for r in rows
            }
            assert second.get_extra("companion_choice") == "continue"
            assert len(host.generations) == 2
            sent = [p for action, p in host.bot.sends if action == "send_private_msg"]
            assert len(sent) == 2 and "那我把画收好了。" in str(sent[-1])
        finally:
            await bridge.close()
            await ctx.cron_manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "claim", "expected"),
    [
        ("我一直喜欢喝奶茶。", "主人喜欢喝茶", False),
        ("我喜欢茶，但不喜欢奶茶。", "主人喜欢茶", True),
        ("我喜欢茶也喜欢咖啡。", "主人喜欢茶", True),
        ("我喜欢茶但不喜欢奶茶。", "主人喜欢茶", True),
        ("我喜欢茶，咖啡只是买给她。", "主人喜欢咖啡", False),
        ("我喜欢喝茶和奶茶。", "主人喜欢奶茶", True),
        ("我喜欢茶，但不喜欢奶茶。", "主人不喜欢茶", False),
        ("我只喜欢可乐鸡翅。", "主人喜欢可乐", False),
        ("我真的很喜欢咖啡和茶。", "主人喜欢茶", True),
        ("我喜欢喝茶和咖啡。", "主人喜欢喝茶", True),
        ("我很喜欢《夜曲》。", "主人喜欢夜曲", True),
        ("我喜欢茶，现在我不再喜欢茶了。", "主人喜欢茶", False),
        ("我现在不再喜欢茶了。", "主人不喜欢茶", True),
    ],
)
async def test_similar_preference_objects_survive_the_memory_roundtrip(
    tmp_path, monkeypatch, source, claim, expected
):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        pipeline,
        provider,
        times,
    ):
        ctx = host.ctx
        ctx.companion_configuration["memory"]["memory_capture"] = {
            "enabled": True,
            "capture_user_messages": True,
            "extract_stable_facts": True,
        }
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "窗外的雨停了。",
            "private": {
                "memory": [
                    {
                        "memory_type": "偏好",
                        "key": "taste",
                        "content": claim,
                        "source_ids": ["7501"],
                    }
                ]
            },
        }
        event = await host.incoming_event(7501, source)
        await asyncio.wait_for(pipeline.execute(event), 12)
        task = event.get_extra("_companion_commit_task")
        if task:
            await task
        recalled = await ctx.companion.recall(event, claim, for_tool=True)
        assert any(r["content"] == claim for r in recalled) == expected
        provider.response = {
            "choice": "silent",
            "delivery": "text",
            "reply": "",
            "private": {},
        }
        later = await host.incoming_event(7502, "我说过喜欢什么来着？")
        await asyncio.wait_for(pipeline.execute(later), 12)
        assert len(host.generations) == 2
        assert (claim in str(host.generations[-1]["contexts"])) == expected
        assert later.get_extra("companion_choice") == "silent"
