import asyncio
import time
from datetime import datetime, timedelta

import pytest

from astrbot.core.companion.life import load_life_wake_inputs
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["wake", "silent", "revoke", "switch", "accept"])
async def test_qq_sleep(tmp_path, monkeypatch, case):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        fact = "在主人怀里打盹"
        p.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "我钻进你怀里睡一会儿。",
            "private": {"life": {"current_activity": fact}},
        }
        e = await h.incoming_event(7201, "来我怀里睡一会儿吧。")
        e.message_obj.timestamp = int(time.time())
        await s.execute(e)
        ctx = h.ctx
        if ctx.companion_hooks.tasks:
            await asyncio.gather(*tuple(ctx.companion_hooks.tasks))
        ids = e.get_extra("_host_reply_text_ids")
        now = datetime.now().astimezone() + timedelta(minutes=51)
        public, private = await load_life_wake_inputs(ctx, now=now)
        assert ids
        assert fact not in str(public)
        assert fact in str(private["private_timeline"])
        assert private["_review_public_scene"]
        status, data = await call_real_page(h.page.life_overview, query={"limit": "20"})
        assert status == 200
        assert fact in str(data["entries"])
        import json

        from astrbot.core.companion.life import list_life_entries
        from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot

        bot = OfflineOneBot(tmp_path)
        planner = bot.attach(ctx.companion, now.timestamp)
        ctx.companion_configuration["proactive"].update(
            quiet_hours_start=0, quiet_hours_end=0
        )
        sent = list(bot.sends)
        seen = []

        async def decide(**kw):
            plan = json.loads(kw["prompt"])
            seen.append(
                (
                    fact in str(plan),
                    fact in str([plan.get("life_entries"), plan.get("yesterday_life")]),
                )
            )
            if fact in str(plan):
                if case == "silent":
                    return json.dumps({"action": "stay_silent"})
                if case == "accept":
                    return json.dumps({"action": "accept_public_plan"})
                if case == "switch":
                    ctx.companion_configuration["identity"]["owner_ids"] = ["9988"]
                if case == "revoke":
                    await ctx.sources.record(
                        SourceObservation(ctx.sources._scope(e), ids[0], "revoke")
                    )
            return json.dumps(
                {
                    "action": "live_activity",
                    "life_state": {
                        "current_activity": "醒来画画"
                        if fact in str(plan)
                        else "洗画笔",
                        "location": "画室",
                    },
                }
            )

        try:
            planner._llm_call = decide
            outcome = await planner.run_once(force=True)
            assert seen == [(False, False), (True, True)]
            entries = await list_life_entries(
                ctx.companion.database, include_owner_scene=True
            )
            assert ("醒来画画" in str(entries)) == (case == "wake"), outcome
            if (False, False) in seen:
                assert ("洗画笔" in str(entries)) == (case == "accept"), outcome
            if case == "accept" and (False, False) in seen:
                _, after = await load_life_wake_inputs(
                    ctx, now=now + timedelta(minutes=1)
                )
                assert fact in str(after["private_timeline"])
                assert after["private_life_state"]["current_activity"] == "洗画笔"
                later = now + timedelta(minutes=40)
                planner._clock = later.timestamp
                calls = []

                async def reconsider(**kw):
                    frame = json.loads(kw["prompt"])
                    calls.append(frame)
                    if "pending_public_plan" in frame:
                        return json.dumps({"action": "stay_silent"})
                    return json.dumps(
                        {
                            "action": "speak",
                            "target_type": "friend",
                            "target_id": "200",
                            "impulse": "刚洗完画笔",
                        }
                    )

                planner._llm_call = reconsider
                result = await planner.run_once(force=True)
                assert result not in ("error", "dispatched")
                assert fact not in str(calls[0])
                assert len(calls) == 2
                assert fact in str(
                    [calls[1].get("life_entries"), calls[1].get("yesterday_life")]
                )
                assert calls[1]["pending_public_plan"]["action"] == "speak"
                assert fact not in str(calls[1]["pending_public_plan"])
            assert "醒来画画" not in str(
                await list_life_entries(ctx.companion.database)
            )
            assert bot.sends == sent
        finally:
            await planner.close()
        if case not in ("revoke", "switch"):
            await ctx.sources.record(
                SourceObservation(ctx.sources._scope(e), "7201", "revoke")
            )
        _, private = await load_life_wake_inputs(ctx, now=now)
        assert fact not in str(private["private_timeline"])
        assert fact not in str(private["private_life_state"])
        _, data = await call_real_page(h.page.life_overview, query={"limit": "20"})
        assert fact not in str(data["entries"])
        assert fact not in str(data["state"])


@pytest.mark.asyncio
async def test_unconfirmed_sleep_is_not_history(tmp_path, monkeypatch):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=True) as (h, s, p, _):
        original = h.bot.send_private_msg
        sent = []

        async def send(**kw):
            sent.append(kw)
            if len(sent) == 2:
                return {"status": "ok", "retcode": 0, "data": {}}
            return await original(**kw)

        monkeypatch.setattr(h.bot, "send_private_msg", send)
        fact = "钻进怀里睡觉"
        p.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "我把书合上。\n\n钻进怀里睡觉。",
            "private": {"life": {"current_activity": fact}},
        }
        e = await h.incoming_event(7410, "一起睡吧。")
        e.message_obj.timestamp = int(time.time())
        await s.execute(e)
        if h.ctx.companion_hooks.tasks:
            await asyncio.gather(*tuple(h.ctx.companion_hooks.tasks))
        assert len(sent) == 2 and len(e.get_extra("_host_reply_text_ids")) == 1
        _, data = await call_real_page(h.page.life_overview, query={"limit": "20"})
        assert fact not in str(data["entries"])
        assert fact not in str(data["state"])
