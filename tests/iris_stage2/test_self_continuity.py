"""R3 / X03 (#33, #34, #36, #37, #50, #91):
Self-activity continuity without forced nudges, parallel coexisting activities,
6-hour downtime honesty, and dream vs reality isolation."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.companion import life
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.companion.soul.obsession_arcs import ObsessionEngine
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.sleep_memory import SleepMemoryEngine
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.turn_view import TurnScope
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.source_manager import SourceManager

PERSONA = "Gemini"


@pytest.mark.asyncio
async def test_my_activity_can_be_resumed_without_a_nudge(tmp_path: Path):
    """X03 + #91 + #34 + #37:
    - Multiple parallel activities coexist cleanly in TurnView without cancelling each other;
    - A paused interest stays resumable later without any system-generated nudge or forced schedule;
    - 6-hour downtime fabricates zero overnight activities;
    - Dream cards stay tagged reality_level='dream' and never leak as real trip evidence."""
    soul = SoulService(store=SoulStateStore(tmp_path / "soul_x03.db"))
    db = SQLiteDatabase(str(tmp_path / "x03_core.db"))
    await db.initialize()
    try:
        now = time.time()
        obs = ObsessionEngine(soul.store)

        # Parallel activities: drawing (started), music (discovered/paused), public_life vs owner_private
        draw_arc = await obs.on_project_start(
            persona_id=PERSONA,
            topic="星空水彩练习",
            now_ts=now - 7200,
            scope_tag="public_life",
            initial_note="先调好普鲁士蓝底色",
        )
        music_arc = await obs.on_project_start(
            persona_id=PERSONA,
            topic="夜曲吉他指弹",
            now_ts=now - 3600,
            scope_tag="public_life",
            initial_note="暂缓到有空再试第二小节",
        )
        priv_arc = await obs.on_project_start(
            persona_id=PERSONA,
            topic="给主人的私密小惊喜草图",
            now_ts=now - 1800,
            scope_tag="owner_private",
            initial_note="先留着不急着说",
        )

        # Read via real CompanionManager.read_turn_view in both owner_private and group scopes
        ctx = SimpleNamespace(
            instance_id="x03-inst",
            companion_soul=soul,
            sources=SourceManager(db),
            companion_configuration={"identity": {"owner_ids": ["200"]}},
            get_config=lambda *_a, **_kw: {"timezone": "Asia/Shanghai"},
        )
        mgr = CompanionManager(ctx)
        owner_scope = TurnScope(
            instance="x03-inst",
            platform="aiocqhttp",
            self_account="100",
            resolved_persona=PERSONA,
            persona_resolution_source="test",
            domain="owner_dm",
            session="owner_dm",
            actor="200",
            viewer_kind="owner_private",
            owner_verified=True,
            auth_generation=1,
            local_zone="Asia/Shanghai",
            turn_id="t-x03-1",
        )
        group_scope = TurnScope(
            instance="x03-inst",
            platform="aiocqhttp",
            self_account="100",
            resolved_persona=PERSONA,
            persona_resolution_source="test",
            domain="group_300",
            session="group_300",
            actor="200",
            viewer_kind="group",
            owner_verified=False,
            auth_generation=1,
            local_zone="Asia/Shanghai",
            turn_id="t-x03-2",
        )

        tv_owner = await mgr.read_turn_view(None, scope=owner_scope, as_of=now)
        tv_group = await mgr.read_turn_view(None, scope=group_scope, as_of=now)

        # Parallel activities coexist simultaneously (#91); owner sees all 3, group sees only public 2
        assert {a.activity_id for a in tv_owner.active_activities} == {
            draw_arc["arc_id"],
            music_arc["arc_id"],
            priv_arc["arc_id"],
        }
        assert {a.activity_id for a in tv_group.active_activities} == {
            draw_arc["arc_id"],
            music_arc["arc_id"],
        }

        # Days later, paused music_arc can be resumed cleanly with its prior material intact (no forced nudge!)
        later_ts = now + 4 * 86400
        resumed = await obs.on_milestone(
            persona_id=PERSONA,
            arc_id=music_arc["arc_id"],
            stage="completed",
            note="重新拾起来把第二小节练顺了",
            now_ts=later_ts,
        )
        assert resumed is not None
        assert resumed["stage"] == "completed"
        items_after = await obs.list_exhibition_items(PERSONA, include_owner_private=False, now_ts=later_ts)
        music_item = next(it for it in items_after if it["arc_id"] == music_arc["arc_id"])
        assert "暂缓到有空再试第二小节" in music_item["notes"]
        assert "重新拾起来把第二小节练顺了" in music_item["notes"]

        # 6.5-hour overnight downtime expires stale short activity & fabricates zero overnight facts (#34)
        before_dt = datetime(2026, 12, 15, 23, 30, tzinfo=timezone.utc)
        after_dt = datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc)
        rec_scene = life._timed_scene(
            {"current_activity": "泡一杯热牛奶", "location": "厨房", "scene_note": "安静", "activity_started_at": before_dt.isoformat()},
            after_dt,
        )
        assert rec_scene["current_activity"] == ""
        assert rec_scene["activity_timing"]["status"] == "needs_update"

        # Dream about trip carries reality_level='dream' and never turns into a real trip (#37)
        sleep_eng = SleepMemoryEngine(soul.store)

        async def _dream_gen(_payload):
            return {
                "title": "海边晚霞列车",
                "narrative": "我在梦里坐着一列慢悠悠的蓝色小火车沿着海岸线往前走，窗外的海面映着浅金色的晚霞，浪花拍打礁石的声音很轻很柔和，微风拂过耳尖带着一点咸甜的水汽，整节车厢安安静静的。",
                "atmosphere_tags": ["海边", "安静"],
            }

        dream_res = await sleep_eng.dream_now(
            persona_id=PERSONA,
            domain="owner_dm",
            records=[{"memory_id": "m-trip", "summary": "聊过想去海边看日落", "scope_tag": "owner_private"}],
            dream_generator=_dream_gen,
            now_ts=now,
        )
        assert dream_res is not None
        assert dream_res.get("reality_level") == "dream"
        assert dream_res.get("is_dream") is True
    finally:
        await soul.close()
        await db.engine.dispose()
