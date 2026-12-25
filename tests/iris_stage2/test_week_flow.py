"""Synthetic weekly companion timeline with real scheduler and transport-boundary probes."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from astrbot.core.companion.drawing import HostDrawing
from astrbot.core.companion.life import list_life_entries
from astrbot.core.companion.soul.obsession_arcs import ObsessionEngine
from astrbot.core.companion.soul.sleep_memory import SleepMemoryEngine
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_images import SourceImages
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)

SHANGHAI = timezone(timedelta(hours=8))


def _ts(day_offset: int, hour: int, minute: int) -> float:
    return datetime(2026, 12, 7 + day_offset, hour, minute, tzinfo=SHANGHAI).timestamp()


@pytest.mark.asyncio
async def test_continuous_seven_day_real_entry_replay(tmp_path: Path, monkeypatch):
    """Exercise #74 with an unconfirmed drawing share and a full runtime re-open."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    companion.persona_id = PERSONA
    clock_ts = [_ts(0, 19, 20)]
    bot = OfflineOneBot(tmp_path, response="unknown")
    scheduler = bot.attach(companion, lambda: clock_ts[0])
    image_posts = []

    async def endpoint(request):
        image_posts.append((request.method, request.url.path))
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": (
                            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                            "+A8AAQUBAScY42YAAAAASUVORK5CYII="
                        )
                    }
                ]
            },
        )

    images = SourceImages(
        sources, root=tmp_path / "images", transport=httpx.MockTransport(endpoint)
    )
    companion.context.companion_configuration["drawing"] = {
        "providers": [
            {
                "id": "illustration",
                "api_type": "openai_image",
                "base_url": "https://drawing.invalid/v1",
                "model": "model-a",
                "default_size": "1024x1024",
                "timeout": 5,
                "api_key": "offline",
            }
        ],
        "router_config": {"chain_text2img": "illustration"},
    }
    drawing = HostDrawing(companion.context, actions=object(), images=images)
    companion.context.companion_drawing = drawing
    drawing.initialize()
    monkeypatch.setattr(
        desk_mri_api,
        "_clock",
        lambda: {
            "tod": "evening",
            "local_time": "19:20",
            "timezone": "Asia/Shanghai",
            "timestamp": clock_ts[0],
        },
    )
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    plugin = SimpleNamespace(
        context=companion.context, services=SimpleNamespace(hooks=hooks)
    )
    page = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(page, "_life_overview", AsyncMock(return_value={"entries": []}))

    try:
        # MONDAY 19:20: Owner sends A & B, chooses A, drops to desk (reply fails -> 503 no fake reply),
        # mentions Friday interview (separate experience from painting!).
        ev_mon = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="w_mon_1",
            sender_id=OWNER_ID,
            text="发了米色画A和蓝色画B，先选A；另外我周五有场重要面试",
        )
        await seed_real_source(
            db,
            sources,
            ev_mon,
            "w_mon_1",
            sender_id=OWNER_ID,
            text="发了米色画A和蓝色画B，先选A；另外我周五有场重要面试",
            assets=[{"kind": "image", "position": 0}, {"kind": "image", "position": 1}],
            occurred_at=_ts(0, 19, 20),
        )
        p_mon = await companion.prepare(ev_mon)
        await companion.remember(
            ev_mon,
            p_mon,
            [
                {
                    "type": "fact",
                    "key": "week_paint_init",
                    "content": "周一主人发了米色画A和蓝色画B，最初选了画A",
                    "source_ids": ["w_mon_1"],
                },
                {
                    "type": "event",
                    "key": "week_interview",
                    "content": "主人原本约在周五参加面试",
                    "source_ids": ["w_mon_1"],
                },
            ],
            automatic=False,
        )
        st_d, r_d = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "画稿A",
                "text": "周一先把画A放在书桌",
                "experience_key": "week-paint",
            },
        )
        assert st_d in (200, 201)
        note_a_id = r_d["item"]["id"]
        st_rep, rep_res = await call_real_page(
            page.page_desk_cat_reply,
            body={"note_id": note_a_id, "client_request_id": "mon-rep-1"},
        )
        assert st_rep == 503 and rep_res["error"] == "desk_reply_unavailable"

        # TUESDAY 00:02 (cross-midnight!): Owner switches to B; group same-name friend sends blue jacket
        clock_ts[0] = _ts(1, 0, 2)
        ev_tue = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="w_tue_1",
            sender_id=OWNER_ID,
            text="想了想改选蓝色画B，给画B加点云改成画C吧",
        )
        await seed_real_source(
            db,
            sources,
            ev_tue,
            "w_tue_1",
            sender_id=OWNER_ID,
            text="想了想改选蓝色画B，给画B加点云改成画C吧",
            occurred_at=_ts(1, 0, 2),
        )
        p_tue = await companion.prepare(ev_tue)
        await companion.remember(
            ev_tue,
            p_tue,
            [
                {
                    "type": "fact",
                    "key": "week_paint_tue",
                    "content": "周二凌晨主人改选了蓝色画B并提议加云改成画C",
                    "source_ids": ["w_tue_1"],
                }
            ],
            automatic=False,
        )
        ev_grp_tue = _make_qq_event(
            companion.context,
            GROUP_WIN,
            message_id="w_grp_tue",
            sender_id="777",
            text="我今天买了件蓝外套 GROUP_BLUE_JACKET_DECOY",
        )
        await seed_real_source(
            db,
            sources,
            ev_grp_tue,
            "w_grp_tue",
            sender_id="777",
            text="我今天买了件蓝外套 GROUP_BLUE_JACKET_DECOY",
            occurred_at=_ts(1, 14, 0),
        )
        # Let the actual planner, drawing action and owner share determine what to submit.
        clock_ts[0] = _ts(1, 22, 30)
        bot.plan = json.dumps(
            {"action": "create_art", "action_params": {"prompt": "cloudy sky"}}
        )
        assert await scheduler.run_once() == "create_art"
        assert image_posts == [("POST", "/v1/images/generations")]
        (artwork,) = await list_life_entries(db, kinds={"create_art"})
        assert artwork["outcome"] == "completed"
        share_id = f"life:{artwork['entry_id']}:drawing_done"
        assert len(bot.sends) == 1
        assert bot.sends[0][0] == "send_private_msg"
        assert bot.sends[0][1]["user_id"] == int(OWNER_ID)
        with closing(sqlite3.connect(soul.store.db_path)) as conn:
            assert conn.execute(
                "SELECT state FROM vitality_impulses WHERE impulse_id=?", (share_id,)
            ).fetchone() == ("uncertain",)

        # Wednesday. Re-open databases, source manager, scheduler, hooks and page.
        await scheduler.close()
        await drawing.close()
        await images.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
        db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
            tmp_path, monkeypatch
        )
        bot = OfflineOneBot(tmp_path)
        scheduler = bot.attach(companion, lambda: clock_ts[0])
        await scheduler.initialize()
        await scheduler.close()
        scheduler = bot.attach(companion, lambda: clock_ts[0])
        plugin = SimpleNamespace(
            context=companion.context, services=SimpleNamespace(hooks=hooks)
        )
        page = plugin.page_api = CompanionPageApi(plugin)
        monkeypatch.setattr(
            page, "_life_overview", AsyncMock(return_value={"entries": []})
        )
        # New day but less than the twelve-hour impulse TTL.
        clock_ts[0] = _ts(2, 8, 30)
        assert await scheduler.run_once() == "daily_moment"
        assert len(bot.sends) == 1

        clock_ts[0] = _ts(2, 10, 0)
        obs = ObsessionEngine(soul.store)
        await obs.on_project_start(
            persona_id=PERSONA,
            topic="收藏一首安静的湖畔钢琴曲",
            now_ts=_ts(2, 10, 0),
            scope_tag="public_life",
            initial_note="自己收藏了，还没和主人一起听完",
        )

        # THURSDAY 14:00: Owner selects C & reschedules interview from Friday to Sunday
        clock_ts[0] = _ts(3, 14, 0)
        ev_thu = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="w_thu_1",
            sender_id=OWNER_ID,
            text="最后就定画C啦；另外周五的面试改期到周日了",
        )
        await seed_real_source(
            db,
            sources,
            ev_thu,
            "w_thu_1",
            sender_id=OWNER_ID,
            text="最后就定画C啦；另外周五的面试改期到周日了",
            occurred_at=_ts(3, 14, 0),
        )
        p_thu = await companion.prepare(ev_thu)
        await companion.remember(
            ev_thu,
            p_thu,
            [
                {
                    "type": "fact",
                    "key": "week_paint_final",
                    "content": "周四主人最终选定了画C",
                    "source_ids": ["w_thu_1"],
                },
                {
                    "type": "event",
                    "key": "week_interview",
                    "content": "原本周五的面试已经改期到周日",
                    "source_ids": ["w_thu_1"],
                },
            ],
            automatic=False,
        )

        # FRIDAY 18:00: Owner says only "唉" -> bare interjection MUST NOT be treated as interview failure!
        clock_ts[0] = _ts(4, 18, 0)
        ev_fri = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="w_fri_sigh",
            sender_id=OWNER_ID,
            text="唉",
        )
        await seed_real_source(
            db,
            sources,
            ev_fri,
            "w_fri_sigh",
            sender_id=OWNER_ID,
            text="唉",
            occurred_at=_ts(4, 18, 0),
        )
        req_fri = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
        )
        await hooks.prepare(ev_fri, req_fri)
        res_fri = ev_fri.get_extra("_companion_reference_resolution")
        assert res_fri is not None and res_fri["allow_long_term_attribution"] is False

        # SATURDAY 01:00: REM dream about a trip (stays reality_level='dream'), then dismiss note_a_id
        clock_ts[0] = _ts(5, 1, 0)
        sleep_eng = SleepMemoryEngine(soul.store)

        async def _sat_dream(_p):
            return {
                "title": "梦里的雪山缆车",
                "narrative": "我在梦里坐上慢慢上升的雪山缆车，窗外是一大片亮闪闪的冷蓝色松林，玻璃上结了一层很薄的雾气，整段旅程安静得像一张老明信片。",
                "atmosphere_tags": ["雪山", "安静"],
            }

        drm = await sleep_eng.dream_now(
            persona_id=PERSONA,
            domain=OWNER_DM,
            records=[
                {
                    "memory_id": "m-sat",
                    "summary": "睡前看了雪山风景图",
                    "scope_tag": "owner_private",
                }
            ],
            dream_generator=_sat_dream,
            now_ts=_ts(5, 1, 0),
        )
        assert drm is not None and drm["reality_level"] == "dream"
        st_dis, _ = await call_real_page(
            page.page_desk_item_action, body={"id": note_a_id, "action": "dismiss"}
        )
        assert st_dis == 200

        # SUNDAY 20:00: Owner says "过了，面试过了！" -> real QQ prepare sees interview & painting C,
        # NEVER leaks group decoy, and dismissed note_a_id stays 403 revoked!
        clock_ts[0] = _ts(6, 20, 0)
        ev_sun = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="w_sun_pass",
            sender_id=OWNER_ID,
            text="过了！面试过了！对了画C和最早选的画A你还记得吗",
        )
        await seed_real_source(
            db,
            sources,
            ev_sun,
            "w_sun_pass",
            sender_id=OWNER_ID,
            text="过了！面试过了！对了画C和最早选的画A你还记得吗",
            occurred_at=_ts(6, 20, 0),
        )
        req_sun = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
        )
        await hooks.prepare(ev_sun, req_sun)
        memo_sun = _request_evidence_text(req_sun)
        assert "画A" in memo_sun or "画C" in memo_sun
        assert "面试" in memo_sun
        assert "GROUP_BLUE_JACKET_DECOY" not in memo_sun

        st_rev, rev_body = await call_real_page(
            page.page_experience_detail, query={"item_id": note_a_id}
        )
        assert st_rev == 403 and rev_body.get("revoked") is True
        assert len(bot.sends) == 1
        with closing(sqlite3.connect(soul.store.db_path)) as conn:
            assert conn.execute(
                "SELECT state FROM vitality_impulses WHERE impulse_id=?", (share_id,)
            ).fetchone() == ("uncertain",)
        assert await scheduler.reconcile_unrecorded_owner_shares(PERSONA) == 0
    finally:
        await scheduler.close()
        await drawing.close()
        await images.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_group_g1_g6_twenty_interleaved_turns_zero_owner_dm_bleed(
    tmp_path: Path, monkeypatch
):
    """Section 8.2 G1-G6 + #95: 20 interleaved group turns + same-title poster vs vinyl record +
    private owner comment MUST NOT leak into group TurnView or group LLM request."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        base = _ts(0, 14, 0)
        # Owner leaves a private comment in Owner DM
        ev_priv = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="g6_owner_priv",
            sender_id=OWNER_ID,
            text="我私下觉得甲的海报配色太暗了 OWNER_PRIVATE_CRITIQUE_SECRET",
        )
        await seed_real_source(
            db,
            sources,
            ev_priv,
            "g6_owner_priv",
            sender_id=OWNER_ID,
            text="我私下觉得甲的海报配色太暗了 OWNER_PRIVATE_CRITIQUE_SECRET",
            occurred_at=base + 5,
        )
        p_priv = await companion.prepare(ev_priv)
        await companion.remember(
            ev_priv,
            p_priv,
            [
                {
                    "type": "fact",
                    "key": "owner_priv_poster",
                    "content": "主人私下觉得海报配色太暗 OWNER_PRIVATE_CRITIQUE_SECRET",
                    "source_ids": ["g6_owner_priv"],
                }
            ],
            automatic=False,
        )

        # Group G1-G4: User A posts poster -> cat advice -> 20 interleaved turns from B & C -> A replies to cat's advice
        ev_g = _make_qq_event(
            companion.context,
            GROUP_WIN,
            message_id="g1_poster",
            sender_id="801",
            sender_name="甲",
            text="发了一张落日海报初稿",
        )
        await seed_real_source(
            db,
            sources,
            ev_g,
            "g1_poster",
            sender_id="801",
            sender_name="甲",
            text="发了一张落日海报初稿",
            occurred_at=base,
        )
        rev_adv = await seed_real_source(
            db,
            sources,
            ev_g,
            "g2_cat_adv",
            sender_id=SELF_ID,
            sender_name="Gemini",
            text="把标题往左挪一点会更稳 MARKER_CAT_ADVICE_V1",
            reply_to=["g1_poster"],
            occurred_at=base + 10,
        )
        for i in range(20):
            sid = "802" if i % 2 == 0 else "803"
            sname = "乙" if i % 2 == 0 else "丙"
            await seed_real_source(
                db,
                sources,
                ev_g,
                f"g3_noise_{i}",
                sender_id=sid,
                sender_name=sname,
                text=f"落日黑胶唱片闲聊第{i}条",
                occurred_at=base + 20 + i,
            )

        ev_g4 = _make_qq_event(
            companion.context,
            GROUP_WIN,
            message_id="g4_reply",
            sender_id="801",
            sender_name="甲",
            text="按你这个建议改好了",
        )
        await seed_real_source(
            db,
            sources,
            ev_g4,
            "g4_reply",
            sender_id="801",
            sender_name="甲",
            text="按你这个建议改好了",
            reply_to=["g2_cat_adv"],
            occurred_at=base + 500,
        )
        req_g4 = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA),
            context_source_ids=(("g2_cat_adv", rev_adv),),
        )
        await hooks.prepare(ev_g4, req_g4)
        memo_g4 = _request_evidence_text(req_g4)
        res_g4 = ev_g4.get_extra("_companion_reference_resolution")
        assert (
            res_g4 is not None
            and res_g4["resolved_target"]["source_id"] == "g2_cat_adv"
        )
        assert "MARKER_CAT_ADVICE_V1" in (
            ev_g4.get_extra("_companion_recall_query") or ""
        )
        assert "OWNER_PRIVATE_CRITIQUE_SECRET" not in memo_g4
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
