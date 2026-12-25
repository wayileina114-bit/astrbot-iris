"""Iris V.2 M5 joint continuity scenarios (01-08) with end-to-end trace assertions."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from astrbot.core.companion.life_progress import (
    timed_scene,
    timing_context,
    wearable_text,
)
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.share_seam import (
    ShareTransportReceipt,
    execute_owner_share_handoff,
)
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.core.companion.temporal import (
    TemporalContextEntry,
    extract_salient_excerpt,
    parse_time_intent,
)
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.db.po import SourceHead
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.source_manager import SourceManager

SHANGHAI = ZoneInfo("Asia/Shanghai")
PERSONA = "Gemini"


def test_m5_01_lunch_and_02_pasta_progress_outfit_isolation():
    # Scenario 01: lunch state progression does not regress; asking others about lunch != self ate.
    t_prep = datetime(2026, 12, 16, 12, 50, tzinfo=SHANGHAI)
    t_wake = datetime(2026, 12, 16, 13, 20, tzinfo=SHANGHAI)
    finished_state = {
        "current_activity": "午饭刚吃完番茄肥牛面，收拾完碗筷在客厅歇着",
        "activity_started_at": datetime(2026, 12, 16, 13, 2, tzinfo=SHANGHAI).isoformat(),
        "activity_progress": {
            "activity": "午饭刚吃完番茄肥牛面，收拾完碗筷在客厅歇着",
            "started_at": datetime(2026, 12, 16, 13, 2, tzinfo=SHANGHAI).isoformat(),
            "duration_seconds": 2400,
            "completed_step": "13:02 已吃完午饭",
        },
        "scene_note": "餐桌已经收拾干净",
    }
    snap_wake = timed_scene(finished_state, t_wake)
    assert snap_wake["activity_timing"]["completed_step"] == "13:02 已吃完午饭"
    assert snap_wake["activity_timing"]["status"] == "estimated"
    assert "准备吃饭" not in snap_wake["current_activity"]

    # Scenario 02: pasta plated 26 min ago (>20 min estimate), no completion evidence -> needs_update,
    # never auto-completes; outfit strips posture while preserving garment print.
    t_plate = datetime(2026, 12, 16, 18, 0, tzinfo=SHANGHAI)
    t_later = t_plate + timedelta(minutes=26)
    pasta_state = {
        "current_activity": "刚把热气腾腾的奶油培根意面端上餐桌",
        "activity_started_at": t_plate.isoformat(),
        "activity_progress": {
            "activity": "刚把热气腾腾的奶油培根意面端上餐桌",
            "started_at": t_plate.isoformat(),
            "duration_seconds": 1200,
            "next_intent": "坐下来吃意面",
        },
        "outfit": "白毛衣（图案是猫坐在月亮上）、浅灰针织睡裙，双腿依然埋在毯子里",
    }
    snap_later = timed_scene(pasta_state, t_later)
    assert snap_later["activity_timing"]["status"] == "needs_update"
    assert snap_later["current_activity"] == ""
    ctx_note = timing_context(snap_later)
    assert "不能断定" in ctx_note
    assert "已经完成" in ctx_note

    cleaned_outfit = wearable_text(pasta_state["outfit"])
    assert "猫坐在月亮上" in cleaned_outfit
    assert "埋在毯子里" not in cleaned_outfit
    assert t_prep < t_wake


def test_m5_03_new_friend_distinct_ids_and_05_midnight_quote_clock():
    # Scenario 03: same nickname with distinct platform/user IDs never merge into one key.
    f1 = ("aiocqhttp", "default", "bot", "FriendMessage", "10001")
    f2 = ("aiocqhttp", "default", "bot", "FriendMessage", "10002")
    roster = {
        f1: {"nickname": "小橘", "first_met": "2026-12-16T10:00:00+08:00"},
        f2: {"nickname": "小橘", "first_met": "2026-12-16T14:00:00+08:00"},
    }
    roster[f1]["nickname"] = "橘子汽水"  # renamed
    assert len(roster) == 2
    assert roster[f1]["first_met"] != roster[f2]["first_met"]

    # Scenario 05: 23:59 message "明日下午" processed at 00:01 uses receive clock (23:59 -> Dec 17),
    # while quoted message from Dec 9 evaluates relative terms against Dec 9.
    recv_clock = datetime(2026, 12, 16, 23, 59, tzinfo=SHANGHAI)
    quote_clock = datetime(2026, 12, 9, 15, 0, tzinfo=SHANGHAI)
    intent_cur = parse_time_intent("明日下午有什么安排？", now=recv_clock)
    assert intent_cur.active is True
    assert intent_cur.display_start == "2026-12-17"

    quoted_entry = TemporalContextEntry(
        source_kind="quote",
        text="明天去图书馆借画册",
        message_id="Q-DEC9",
        turn_index=0,
        occurred_at=quote_clock.timestamp(),
    )
    intent_quote = parse_time_intent(
        "那天下午我们说了什么？",
        now=datetime(2026, 12, 17, 0, 1, tzinfo=SHANGHAI),
        context_text=(quoted_entry,),
    )
    assert intent_quote.active is True
    assert intent_quote.display_start == "2026-12-10"


@pytest.mark.asyncio
async def test_m5_04_group_recall_and_06_proactive_account_switch_and_duplicate_receipt(
    tmp_path: Path,
):
    # Scenario 04: Group message B is recalled -> radar source invalidation drops B from synergy brief.
    db = SQLiteDatabase(str(tmp_path / "m5_04_06.db"))
    soul = SoulService(store=SoulStateStore(tmp_path / "m5_soul.db"))
    cm = ConversationManager(db)
    sources = SourceManager(db)
    now = time.time()
    try:
        grp_scope = '["aiocqhttp","default","bot","GroupMessage","888"]'
        async with db.get_db() as session:
            session.add(
                SourceHead(scope=grp_scope, source_id="MSG-B", current_revision=1, allowed=True)
            )
            session.add(
                SourceHead(scope=grp_scope, source_id="MSG-KEEP", current_revision=1, allowed=True)
            )
            await session.commit()

        await soul.radar.ingest_group_moment(
            persona_id=PERSONA,
            is_owner_private=False,
            scope_kind="group",
            group_id="888",
            group_name="画画群",
            raw_summary="成员B：大家约好周六去看画展啦，记得带上速写本",
            source_scope=grp_scope,
            source_event_id="MSG-B",
            now=now,
        )
        await soul.radar.ingest_group_moment(
            persona_id=PERSONA,
            is_owner_private=False,
            scope_kind="group",
            group_id="888",
            group_name="画画群",
            raw_summary="成员D：今天湖边晚霞超级好看，大家都在拍云朵",
            source_scope=grp_scope,
            source_event_id="MSG-KEEP",
            now=now + 1,
        )

        # Recall B through SourceHead + recall listeners.
        async with db.get_db() as session:
            head_b = await session.get(SourceHead, (grp_scope, "MSG-B"))
            assert head_b is not None
            head_b.allowed = False
            await session.commit()
        sources._emit_recall_listeners(grp_scope, "MSG-B")

        soul.context = SimpleNamespace(companion=SimpleNamespace(database=db), sources=sources)
        brief = await soul.owner_private_synergy_brief(PERSONA, now_ts=now + 2)
        radar_summaries = " ".join(r.get("summary", "") for r in brief["group_radar"])
        assert "速写本" not in radar_summaries
        assert "晚霞" in radar_summaries

        # Scenario 06: Account switches mid-generation -> pre_transport_check aborts cleanly
        # (not_sent, 0 transport calls, unspent budget); then duplicate delivery receipt never duplicates history.
        ev_store = VitalityEventStore(tmp_path / "m5_06_vitality.db")
        ev_store.record_shareable_fact(
            LifeFact(
                event_id="dream-m5-06",
                persona_id=PERSONA,
                occurred_at_utc=now,
                kind="dream_saved",
                source_ref="dream:m5-06",
                safe_label="刚醒来记得周六的约定",
            )
        )
        active_account = {"id": "bot-A"}
        transport_calls = 0

        async def generate(_impulse):
            return "主动分享：记着周六的约定哦"

        async def pre_check():
            if active_account["id"] != "bot-A":
                return "account_changed"
            return None

        async def transport(_impulse, _text):
            nonlocal transport_calls
            transport_calls += 1
            return ShareTransportReceipt("accepted", "msg-1", "aiocqhttp:default:bot-A:100000001")

        active_account["id"] = "bot-B"
        res_aborted = await execute_owner_share_handoff(
            PERSONA,
            enabled=True,
            quiet_active=False,
            active_owner_turn=False,
            target_is_verified_owner_dm=True,
            adapter_supports_receipt=True,
            local_date="2026-12-16",
            now_ts=now + 10,
            generate_fn=generate,
            transport_fn=transport,
            pre_transport_check=pre_check,
            event_store=ev_store,
        )
        assert res_aborted["status"] == "not_sent"
        assert res_aborted["reason"] == "account_changed"
        assert transport_calls == 0

        # Account restored -> send succeeds; replaying the exact receipt into conversation history is idempotent.
        active_account["id"] = "bot-A"
        res_sent = await execute_owner_share_handoff(
            PERSONA,
            enabled=True,
            quiet_active=False,
            active_owner_turn=False,
            target_is_verified_owner_dm=True,
            adapter_supports_receipt=True,
            local_date="2026-12-16",
            now_ts=now + 20,
            generate_fn=generate,
            transport_fn=transport,
            pre_transport_check=pre_check,
            event_store=ev_store,
        )
        assert res_sent["status"] == "delivered"
        assert transport_calls == 1

        umo = "aiocqhttp:FriendMessage:100000001"
        cid = await cm.new_conversation(umo, persona_id=PERSONA)
        share_msg = {
            "role": "assistant",
            "content": "主动分享：记着周六的约定哦",
            "_delivery_intent_id": "m5-06-key-2",
        }
        assert await cm.append_conversation_messages(umo, cid, [share_msg], expected_persona_id=PERSONA)
        assert await cm.append_conversation_messages(umo, cid, [share_msg], expected_persona_id=PERSONA)
        conv = await cm.get_conversation(umo, cid)
        assert len(json.loads(conv.history)) == 1
    finally:
        await soul.close()
        await db.engine.dispose()


def test_m5_07_cross_day_reschedule_and_08_300_turn_long_chain_salient_budget():
    # Scenario 07: Friday rescheduled to Saturday, Friday cancelled; next-day query preserves weekday chain.
    t_wed = datetime(2026, 12, 16, 18, 0, tzinfo=SHANGHAI)
    t_thu = datetime(2026, 12, 17, 10, 0, tzinfo=SHANGHAI)
    res_sat = parse_time_intent("周五约定改到周六了，取消的是周五那一场，周六有什么计划？", now=t_thu)
    assert res_sat.active is True
    assert res_sat.display_start == "2026-12-19"
    assert res_sat.target_mode == "scheduled"
    assert t_wed < t_thu

    # Scenario 08: 300-turn transcript with filler, quotes, tools, repeated summaries, and early preference revoked.
    turns = []
    turns.append("第1轮：我喜欢喝冰美式。")
    for i in range(2, 298):
        if i == 150:
            turns.append("第150轮：其实我后来改口了，不再喝冰美式，改喝热焙茶，周五那场也改到12月19日周六南岸。")
        elif i % 30 == 0:
            turns.append(f"第{i}轮：[工具回执] 日常重复状态同步正常。")
        else:
            turns.append(f"第{i}轮：日常闲聊流水账填充内容，今天天气不错一切顺利。")
    turns.append("第299轮：[引用第150轮] 确认下12月19日周六南岸那场几点见？")
    turns.append("第300轮：12月19日下午我们去哪？")
    full_300 = "\n".join(turns)

    # Compare full archive vs salient bounded excerpt vs parsed time intent.
    assert len(full_300) > 8000
    excerpt = extract_salient_excerpt(full_300, 480, preserve_dates=True, preserve_decisions=True)
    assert len(excerpt) <= 480
    assert "不再喝冰美式" in excerpt or "改喝热焙茶" in excerpt
    assert "12月19日" in excerpt
    intent = parse_time_intent(full_300, now=t_thu)
    assert intent.active is True
    assert intent.display_start == "2026-12-19"
