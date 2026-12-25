"""Observe the same dream in generation, projection, actual handoff and a later turn."""

import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.message import Message, TextPart, bind_checkpoint_messages
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceObservation
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api as desk
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
from tests.iris_stage2.test_detail_contract import call_real_page as call
from tests.iris_stage2.test_live_autonomy_recovery import owner_runtime
from tests.iris_stage2.test_live_owner_scope import OTHER_OWNER, _turn
from tests.iris_stage2.test_qq_turn import OWNER_DM, OWNER_ID, PERSONA


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    ["native", "switch", "withdraw", "during", "after_share", "standalone", "replay"],
)
async def test_desk_dream_provenance(tmp_path, monkeypatch, mode):
    async with owner_runtime(tmp_path, monkeypatch) as (p, w, now, store):
        # Place the owner turn and dream on one deterministic afternoon. A
        # just-received message still defers outreach until the normal window ends.
        now[0] = datetime(
            2026, 12, 17, 14, 30, tzinfo=timezone(timedelta(hours=8))
        ).timestamp()
        monkeypatch.setattr(time, "time", lambda: now[0])
        ctx = p.context
        soul = ctx.companion_soul
        soul.context = ctx
        monkeypatch.setattr(desk, "_desk_directory", lambda: tmp_path)
        plugin = SimpleNamespace(
            context=ctx, services=SimpleNamespace(hooks=ctx.companion_hooks)
        )
        page = plugin.page_api = CompanionPageApi(plugin)
        monkeypatch.setattr(
            page, "_life_overview", AsyncMock(return_value={"entries": []})
        )
        await _turn(ctx, "independent", "今天下午我去了河边", remember=True)
        await _turn(ctx, "other", "去看音乐剧", remember=True, owner=OTHER_OWNER)
        ev = await _turn(ctx, "origin", "画画")
        rev = (await ctx.sources.read(ev, "origin"))["revision"]
        refs = (
            []
            if mode == "standalone"
            else [{"namespace": "qq", "source_id": "origin", "revision": rev}]
        )
        rc, note = await call(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "风铃木",
                "text": "今夜的微风",
                "source_refs": refs,
            },
        )
        assert rc == 201, note
        key = note["item"]["id"]

        async def revoke():
            assert (
                await ctx.sources.record(
                    SourceObservation(ctx.sources._scope(ev), "origin", "revoke")
                )
            )["state"] == "revoked"

        seen = []

        async def dream(**kw):
            seen.append(kw["prompt"])
            if mode == "during" and len(seen) == 1:
                await revoke()
            return {
                "title": "风铃树下的星星",
                "narrative": "我梦到风铃木变成了一张巨大的地图，星星从我的口袋里蹦出来，跳进蓝色的水池。小花猫摇摇尾巴，我们就在长长的街上找回一颗玻璃糖。",
                "atmosphere_tags": ["星星", "糖果"],
            }

        provider = SimpleNamespace(text_chat=AsyncMock(side_effect=dream))
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        card = await soul.dream_now(
            persona_id=PERSONA, domain=OWNER_DM, now_ts=time.time()
        )
        assert "风铃木" in str(seen)
        if mode == "during":
            assert not card
            return
        assert card
        did = card["dream_id"]

        async def visible():
            wall = await call(page.page_desk_state)
            live = await soul.owner_private_living_brief(PERSONA)
            synergy = await soul.owner_private_synergy_brief(PERSONA)
            return (
                "风铃树" in str(wall),
                "风铃树" in str(live),
                "风铃树" in str(synergy),
            )

        assert all(await visible())
        assert "desk_note:" + key in card["source_memory_ids"]
        if mode == "replay":
            again = await soul.dream_now(
                persona_id=PERSONA, domain=OWNER_DM, now_ts=time.time() + 1
            )
            assert again and again["dream_id"] == did
            assert len(seen) == 1
            return
        if mode in ("after_share", "standalone"):

            async def answer(**kwargs):
                if kwargs["prompt"].startswith("{"):
                    return await w.model(**kwargs)
                return (
                    "梦里的纸船与玻璃糖"
                    if "风铃树" in kwargs["prompt"]
                    else "另一场独立活动"
                )

            p._llm_call = None
            ctx.get_provider_by_id = lambda pid: provider if pid == "offline" else None
            ctx.llm_generate = answer
            umo = "default:FriendMessage:" + OWNER_ID
            manager = ctx.conversation_manager
            cid = await manager.new_conversation(umo, "default", persona_id=PERSONA)
            assert await p.run_once(force=False) == "active_chat_deferred"
            assert not w.sends
            now[0] += p._config()["active_chat_defer_seconds"] + 60
            await p.run_once(force=False)
            assert "纸船与玻璃糖" in str(w.sends)

            async def replay(mid):
                history = await manager.get_conversation(umo, cid)
                event = await _turn(ctx, mid, "我们刚说到哪里？")
                req = ProviderRequest(
                    conversation=history, contexts=json.loads(history.history)
                )
                await ctx.companion_hooks.prepare(event, req)
                event.set_extra("_companion_conversation_id", cid)
                visible_history = await ctx.companion.history.provider_view(
                    event,
                    [
                        *bind_checkpoint_messages(json.loads(history.history)),
                        Message(
                            role="user",
                            content=[
                                TextPart(text="我们刚说到哪里？"),
                                *req.extra_user_content_parts,
                            ],
                        ),
                    ],
                )
                got = await ctx.sources.read(event, "8101")
                return "纸船与玻璃糖" in str(visible_history), got.get(
                    "state"
                ) == "available"

            assert await replay("earlier") == (True, True)
            assert (
                await call(
                    page.page_desk_item_action, body={"action": "dismiss", "id": key}
                )
            )[0] == 200
            assert (await ctx.sources.read(ev, "origin"))["state"] == "available"
            assert await replay("later") == (False, False)
            assert len(w.sends) == 1
            return
        if mode == "native":
            await revoke()
        if mode == "switch":
            ctx.companion_configuration["identity"]["owner_ids"] = [OTHER_OWNER]
        if mode == "withdraw":
            status, obj = await call(
                page.page_desk_item_action, body={"action": "dismiss", "id": key}
            )
            assert status == 200, obj
        after = await visible()
        rc, body = await call(page.page_desk_pin_dream, body={"dream_id": did})
        assert not any(after)
        assert rc in (403, 404)
        if mode == "native":
            await soul.dream_now(
                persona_id=PERSONA, domain=OWNER_DM, now_ts=time.time() + 4000
            )
            assert len(seen) > 1 and "风铃树" not in seen[-1]
