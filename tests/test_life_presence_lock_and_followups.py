"""Regression and adversarial tests for v2.1 Presence Lock, anti-tear merge,
zero-leak public reset, and Path B same-window followup validation.
"""

from datetime import datetime, timedelta, timezone

import pytest

from astrbot.core.companion.life import (
    _merge_window_state,
    _update_progress,
    life_state_context,
)
from astrbot.core.companion.life_progress import (
    activity_progress,
    is_presence_locked,
    timed_scene,
    timing_context,
)
from astrbot.core.companion.memory import _followup_has_direct_support
from astrbot.core.companion.proactive_schedule import (
    _public_plan_mutates_scene,
    _public_scene_is_stale,
)

SHANGHAI = timezone(timedelta(hours=8))


def test_presence_lock_holds_past_duration_and_expires_after_cap_and_midnight():
    start = datetime(2026, 12, 23, 12, 15, tzinfo=SHANGHAI)
    base = {
        "current_activity": "在餐厅等主人回来一起吃午饭",
        "activity_started_at": start.isoformat(),
        "scene_note": "饭菜盖好保温罩，坐在餐桌旁等主人",
        "things_to_share": [],
    }
    # Non-owner / allow_presence=False must ignore presence_mode completely
    denied = activity_progress(
        base,
        {"duration_seconds": 1200, "presence_mode": "awaiting_owner"},
        allow_presence=False,
        now=start,
    )
    assert "presence_mode" not in denied and "hold_until" not in denied

    # Owner private write creates bounded lock
    locked_prog = activity_progress(
        base,
        {"duration_seconds": 1200, "presence_mode": "awaiting_owner"},
        allow_presence=True,
        now=start,
    )
    assert locked_prog["presence_mode"] == "awaiting_owner"
    assert "hold_until" in locked_prog
    state = {**base, "activity_progress": locked_prog}

    # +25 min (> 1200s duration, < 3600s min hold): kept alive as awaiting_followup!
    t_25m = start + timedelta(minutes=25)
    assert is_presence_locked(state, t_25m) is True
    view_25 = timed_scene(state, t_25m)
    assert view_25["current_activity"] == base["current_activity"]
    assert view_25["scene_note"] == base["scene_note"]
    assert view_25["activity_timing"]["status"] == "awaiting_followup"
    assert "不" in timing_context(view_25)

    # Public projection strips presence metadata
    pub_ctx = life_state_context(state, include_private_timing=False, now=t_25m)
    assert "presence_mode" not in pub_ctx.get("activity_timing", {})
    assert "hold_until" not in pub_ctx.get("activity_timing", {})

    # +2 hours (> hold_until): lock auto-expires -> standard needs_update, NO deadlock!
    t_2h = start + timedelta(hours=2)
    assert is_presence_locked(state, t_2h) is False
    view_2h = timed_scene(state, t_2h)
    assert view_2h["current_activity"] == ""
    assert view_2h["activity_timing"]["status"] == "needs_update"

    # Cross-day clamp: lock created at 23:30 expires at 23:59:59 same day
    late = datetime(2026, 12, 23, 23, 30, tzinfo=SHANGHAI)
    late_base = {**base, "activity_started_at": late.isoformat()}
    late_prog = activity_progress(
        late_base,
        {"presence_mode": "with_owner"},
        allow_presence=True,
        now=late,
    )
    late_state = {**late_base, "activity_progress": late_prog}
    next_day = datetime(2026, 12, 24, 0, 5, tzinfo=SHANGHAI)
    assert is_presence_locked(late_state, next_day) is False


def test_explicit_solo_unlock_without_repeating_activity():
    start = datetime(2026, 12, 23, 14, 0, tzinfo=SHANGHAI)
    state = {
        "current_activity": "在卧室陪主人午休",
        "activity_started_at": start.isoformat(),
        "activity_progress": activity_progress(
            {
                "current_activity": "在卧室陪主人午休",
                "activity_started_at": start.isoformat(),
            },
            {"duration_seconds": 1800, "presence_mode": "with_owner"},
            allow_presence=True,
            now=start,
        ),
    }
    previous = dict(state)
    assert is_presence_locked(state, start + timedelta(minutes=10)) is True

    # Owner says "我去忙了你自由活动": model sends presence_mode="solo" without repeating current_activity
    _update_progress(
        state,
        previous,
        {"activity_progress": {"presence_mode": "solo"}},
        allow_presence=True,
        now=start + timedelta(minutes=10),
    )
    assert "presence_mode" not in state["activity_progress"]
    assert "hold_until" not in state["activity_progress"]
    assert is_presence_locked(state, start + timedelta(minutes=10)) is False


def test_merge_window_state_blocks_blind_public_tear_but_keeps_private_same_room():
    now = datetime(2026, 12, 23, 15, 40, tzinfo=SHANGHAI)
    t_pub_outfit = datetime(2026, 12, 23, 13, 58, tzinfo=SHANGHAI).timestamp()
    t_owner_bed = datetime(2026, 12, 23, 14, 5, tzinfo=SHANGHAI).timestamp()
    t_pub_living = datetime(2026, 12, 23, 15, 16, tzinfo=SHANGHAI).timestamp()

    # Case 1: Blind public scene at 15:16 wins over 14:05 bedroom -> MUST NOT stitch 14:05 bedroom outfit onto 15:16 living room!
    effective_pub = {
        "current_activity": "在客厅吃苹果做书签",
        "location": "客厅",
        "outfit": "米白毛衣配格子裙",
        "scene_note": "坐在客厅茶几旁",
        "autonomous_fields": {
            "current_activity": t_pub_living,
            "location": t_pub_living,
            "scene_note": t_pub_living,
            "outfit": t_pub_outfit,
        },
        "updated_at": datetime.fromtimestamp(t_pub_living, SHANGHAI).isoformat(),
    }
    overlay = {
        "owner_private": True,
        "fields": {
            "current_activity": {"at": t_owner_bed, "value": "在卧室陪主人午休"},
            "location": {"at": t_owner_bed, "value": "卧室"},
            "outfit": {"at": t_owner_bed, "value": "浅紫法兰绒睡衣"},
            "scene_note": {"at": t_owner_bed, "value": "窝在被窝里"},
        },
    }
    merged_pub = _merge_window_state(
        effective_pub,
        overlay,
        now=now,
        blind_public_stamps=effective_pub["autonomous_fields"],
    )
    assert merged_pub["location"] == "客厅"
    assert merged_pub["outfit"] == "米白毛衣配格子裙"

    # Case 2: Informed private_plan=True changes ONLY current_activity in same room -> location MUST stay intact!
    effective_priv = {
        "current_activity": "在卧室继续听雨",
        "location": "",
        "outfit": "浅紫法兰绒睡衣",
        "scene_note": "",
        "autonomous_fields": {
            "current_activity": t_pub_living,  # came from private_stamps, NOT public_stamps!
        },
        "updated_at": datetime.fromtimestamp(t_pub_living, SHANGHAI).isoformat(),
    }
    merged_priv = _merge_window_state(
        effective_priv,
        overlay,
        now=now,
        blind_public_stamps={},  # pure public stamps did NOT change activity!
    )
    assert merged_priv["current_activity"] == "在卧室继续听雨"
    assert merged_priv["location"] == "卧室"

    # Case 3: Public ONLY changes outfit -> overlay activity & location untouched
    effective_outfit_only = {
        "current_activity": "",
        "location": "",
        "outfit": "换了厚毛绒开衫",
        "autonomous_fields": {"outfit": t_pub_living},
        "updated_at": datetime.fromtimestamp(t_pub_living, SHANGHAI).isoformat(),
    }
    merged_outfit = _merge_window_state(
        effective_outfit_only,
        overlay,
        now=now,
        blind_public_stamps=effective_outfit_only["autonomous_fields"],
    )
    assert merged_outfit["outfit"] == "换了厚毛绒开衫"
    assert merged_outfit["current_activity"] == "在卧室陪主人午休"
    assert merged_outfit["location"] == "卧室"


def test_public_scene_is_stale_and_mutates_scene_guards():
    now = datetime(2026, 12, 23, 14, 0, tzinfo=SHANGHAI)
    # Same-day fresh non-sleeping public snapshot -> NOT stale even if _review_public_scene=True
    assert (
        _public_scene_is_stale(
            {"current_activity": "在书房看书", "_review_public_scene": True},
            {"day": "2026-12-23", "updated_at": (now - timedelta(minutes=30)).isoformat()},
            now,
        )
        is False
    )
    # Cross-day -> stale
    assert (
        _public_scene_is_stale(
            {"current_activity": "看书"},
            {"day": "2026-12-22", "updated_at": (now - timedelta(hours=1)).isoformat()},
            now,
        )
        is True
    )
    # Raw public base sleeping -> stale
    assert (
        _public_scene_is_stale(
            {"current_activity": "熟睡中"},
            {"day": "2026-12-23", "updated_at": (now - timedelta(minutes=30)).isoformat()},
            now,
        )
        is True
    )
    # Public updated_at >= 4h -> stale
    assert (
        _public_scene_is_stale(
            {"current_activity": "看书"},
            {"day": "2026-12-23", "updated_at": (now - timedelta(hours=5)).isoformat()},
            now,
        )
        is True
    )
    # Scene mutation detection
    assert _public_plan_mutates_scene({"action": "live_activity"}) is True
    assert _public_plan_mutates_scene({"action": "speak", "life_state": {"location": "客厅"}}) is True
    assert _public_plan_mutates_scene({"action": "speak", "impulse": "打个招呼"}) is False


@pytest.mark.parametrize(
    ("original", "content", "status", "expected"),
    [
        # Valid Path A (verbatim)
        ("明天上午九点去青峰山看雾凇", "明天上午九点去青峰山看雾凇", "open", True),
        # Valid Path B (faithful concise summaries & synonym normalization)
        ("我半个小时后回来一起吃午饭", "半小时后回来吃午饭", "open", True),
        ("今晚八点不加班了，回来一起吃火锅", "今晚八点回来一起吃火锅", "open", True),
        ("明天不去吃火锅了，改去吃烤肉", "明天去吃烤肉", "open", True),
        ("先在卧室午休二十分钟，醒了再去洗漱", "卧室午休醒了再去洗漱", "open", True),
        # Valid Path B resolved closure
        ("明天上午九点不去青峰山看雾凇了", "不去青峰山看雾凇", "resolved", True),
        # Adversarial Attack 1: negation flipped to positive open commitment -> REJECT
        ("我明天上午九点不去青峰山看雾凇了", "明天上午九点去青峰山看雾凇", "open", False),
        ("明天不去吃火锅了，改去吃烤肉", "明天去吃火锅", "open", False),
        # Adversarial Attack 2: time/date mutated -> REJECT
        ("我这周末去青峰山看雾凇", "下周三去青峰山看雾凇", "open", False),
        ("今晚八点回来一起吃火锅", "今晚九点回来一起吃火锅", "open", False),
        # Adversarial Attack 3: interrogative / hypothetical -> REJECT
        ("要是明天不下雨要不要去青峰山看雾凇？", "明天去青峰山看雾凇", "open", False),
        ("明天一起吃火锅好不好？", "明天一起吃火锅", "open", False),
        # Adversarial Attack 4: third-party reported speech (open AND resolved) -> REJECT
        ("她说“明天上午九点去青峰山看雾凇”", "明天上午九点去青峰山看雾凇", "open", False),
        ("朋友说「明天去吃烤肉」", "明天去吃烤肉", "open", False),
        ("她说明天不去青峰山看雾凇了", "不去青峰山看雾凇", "resolved", False),
        ("转述原话：下周三交实验报告", "下周三交实验报告", "open", False),
    ],
)
def test_followup_path_b_adversarial_matrix(original, content, status, expected):
    ok, reason = _followup_has_direct_support(original, content, status=status)
    assert ok is expected, f"orig={original!r} content={content!r} status={status} got=({ok}, {reason})"
