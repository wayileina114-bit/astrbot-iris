import asyncio
import time
from datetime import datetime, timedelta

import pytest

from astrbot.core.companion.life import load_life_wake_inputs
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue


@pytest.mark.asyncio
async def test_busy_day_keeps_confirmed_scene(tmp_path, monkeypatch):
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

        from astrbot.core.companion.life import sync_life_from_chat

        assert ids
        stamp = datetime.now().astimezone()
        domain = ctx.companion.domain(e)
        for i in range(52):
            await sync_life_from_chat(
                ctx.companion.database,
                ctx.companion_configuration,
                context=ctx,
                domain=domain,
                is_owner_private=True,
                life_update={"mood": f"想起下午的事 {i}"},
                now=stamp + timedelta(seconds=i + 1),
            )
        now = stamp + timedelta(minutes=90)
        public, private = await load_life_wake_inputs(ctx, now=now)
        assert fact not in str(public)
        assert fact in str(private["private_timeline"])
        _, data = await call_real_page(h.page.life_overview, query={"limit": "20"})
        assert sum(item.get("summary") == fact for item in data["entries"]) == 1
        _, expired = await load_life_wake_inputs(ctx, now=now + timedelta(hours=24))
        assert fact not in str(expired["private_timeline"])
        await ctx.sources.record(
            SourceObservation(ctx.sources._scope(e), "7201", "revoke")
        )
        _, current = await load_life_wake_inputs(ctx, now=now)
        assert fact not in str(current["private_timeline"])
        _, data = await call_real_page(h.page.life_overview, query={"limit": "20"})
        assert fact not in str(data["entries"])
