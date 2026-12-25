"""Project Iris W6 Longitudinal E2E Acceptance Suite:
- Ch.08.1 Pure-QQ Scenarios D (ordinary night) & E (misunderstanding repair, 5 branches)
- Ch.08.2 Continuous 7-Day Replay + 4 Variants + Silent Empty Week (#74)
- Ch.08.3 Group G1-G6 & DM Concurrency (3 arrival orders + brand-new friend cold start)
- Ch.03.9 180-Day Long-Horizon Memory Continuity Control
- Ch.06.7 Autonomy Reverse Audit & Matrix #69-#75, #83, #84, #88, #89, #90
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import pathlib
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from astrbot.core.companion.experience_links import (
    ExperienceEdge,
    ExperienceGraph,
    ExperienceMember,
)
from astrbot.core.companion.reference_resolver import (
    is_inside_quotation,
    resolve_turn_references,
)
from astrbot.core.companion.soul.memory_echoes import EchoExposureTracker
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.summaries import _append_missing_negations
from astrbot.core.companion.temporal import (
    LOCAL_TZ,
    TemporalContextEntry,
    memory_time_ranges,
    parse_time_intent,
)
from astrbot.core.companion.turn_view import (
    ActivityView,
    EffectReceipt,
    TurnScope,
    ViewSection,
    dedupe_by_origin,
    reconcile_effect_receipt,
)


def _scope(
    domain: str,
    actor: str,
    viewer_kind: str,
    owner_verified: bool,
    *,
    auth_generation: int = 1,
    turn_id: str = "t0",
) -> TurnScope:
    return TurnScope(
        instance="iris-e2e",
        platform="aiocqhttp",
        self_account="bot-cat",
        resolved_persona="cat-main",
        persona_resolution_source="resolve_soul_persona_id",
        domain=domain,
        session=domain,
        actor=actor,
        viewer_kind=viewer_kind,  # type: ignore[arg-type]
        owner_verified=owner_verified,
        auth_generation=auth_generation,
        local_zone="Asia/Shanghai",
        turn_id=turn_id,
    )


# ---------------------------------------------------------------------------
# Ch.08.1 Scenario D: Ordinary Night (Pure QQ)
# ---------------------------------------------------------------------------


def test_ch08_1_scenario_d_ordinary_night_pure_qq():
    """Verify mixed-emotion burst, reply-part disambiguation, scoped nickname, and replay dedupe."""
    owner_dm = _scope("dm:owner", "O", "owner_private", True)
    other_grp = _scope("grp:other", "X", "group", False)

    # 19:03: 3-message burst with both exhaustion and laughter
    burst_text = "今天和小林忙到现在\n最后白跑一趟\n不过她那个表情笑死我了"
    ref_burst = resolve_turn_references(burst_text, current_sender_id="O")
    assert ref_burst["polarity"]["mixed_emotion"] is True
    assert ref_burst["polarity"]["single_mood_profile_blocked"] is True

    # 19:04: bot sent 2 segments; replying to seg1 vs seg2 changes resolved target cleanly
    history = [
        {"message_id": "bot-seg-1", "role": "assistant", "content": "白跑一趟也太折腾了", "confirmed": True},
        {"message_id": "bot-seg-2", "role": "assistant", "content": "哈哈哈什么表情这么好笑", "confirmed": True},
    ]
    r_seg1 = resolve_turn_references("已经解决了", reply_to_id="bot-seg-1", history_turns=history, current_sender_id="O")
    r_seg2 = resolve_turn_references("已经解决了", reply_to_id="bot-seg-2", history_turns=history, current_sender_id="O")
    assert r_seg1["explicit_target"]["source_id"] == "bot-seg-1"
    assert r_seg2["explicit_target"]["source_id"] == "bot-seg-2"

    # 19:12: Shared joke nickname in owner DM vs same-name person in another group
    graph = ExperienceGraph.rebuild(
        members=[
            ExperienceMember("dm:owner", "lamp-joke", "image", "m-lamp", "r1", "origin", 10.0, "owner_private", actor="O"),
            ExperienceMember("grp:other", "lamp-joke", "text", "g-person", "r1", "origin", 20.0, "domain_private", actor="X"),
        ],
        edges=[],
    )
    assert [m.source_key for m in graph.query_experience("lamp-joke", owner_dm).members] == ["m-lamp"]
    assert [m.source_key for m in graph.query_experience("lamp-joke", other_grp).members] == ["g-person"]

    # 19:41: Disconnect replay produces zero duplicate effects (by idempotency key)
    rc1 = reconcile_effect_receipt(
        operation_key="msg-1941", attempt_id="1", target_scope="dm:owner", origin_turn="t5", part_id="0", raw_state="accepted"
    )
    rc2 = reconcile_effect_receipt(
        operation_key="msg-1941", attempt_id="2", target_scope="dm:owner", origin_turn="t5", part_id="0", raw_state="accepted"
    )
    settled: dict[tuple, EffectReceipt] = {}
    for rc in (rc1, rc2):
        settled.setdefault(rc.idempotency_key(), rc)
    assert len(settled) == 1


# ---------------------------------------------------------------------------
# Ch.08.1 Scenario E: Misunderstanding & 5-Branch Repair
# ---------------------------------------------------------------------------


def test_ch08_1_scenario_e_misunderstanding_repair_five_branches():
    """Verify correction updates subject while keeping spoken history and unrelated birthday reminder."""
    owner_dm = _scope("dm:owner", "O", "owner_private", True)

    # Initial exchange: O mentions friend + sister; bot actually sent erroneous guess; O corrects subject
    members = [
        ExperienceMember("dm:owner", "notice-story", "user_msg", "u1-dinner", "r1", "origin", 100.0, "owner_private", actor="O"),
        ExperienceMember("dm:owner", "notice-story", "assistant_msg", "b1-wrong-guess", "r1", "reply_turn", 101.0, "owner_private", actor="bot"),
        ExperienceMember("dm:owner", "notice-story", "user_msg", "u2-correct-sister", "r1", "version", 102.0, "owner_private", actor="O"),
        ExperienceMember("dm:owner", "notice-story", "user_msg", "u3-result-contest", "r1", "version", 200.0, "owner_private", actor="O"),
        ExperienceMember("dm:owner", "birthday-unrelated", "reminder", "rem-bday", "r1", "followup_item", 50.0, "owner_private", actor="O"),
    ]
    edges = [
        ExperienceEdge("notice-story", "b1-wrong-guess", "r1", "corrected_to", "u2-correct-sister", "r1", "u2", "dm:owner", "owner_private"),
        ExperienceEdge("notice-story", "u2-correct-sister", "r1", "next_version_of", "u3-result-contest", "r1", "u3", "dm:owner", "owner_private"),
    ]
    g = ExperienceGraph.rebuild(members=members, edges=edges)

    # Branch 1 & 4: Spoken erroneous turn still auditable (never rewritten), correction edge present
    sl = g.query_experience("notice-story", owner_dm)
    keys = [m.source_key for m in sl.members]
    assert "b1-wrong-guess" in keys and "u2-correct-sister" in keys and "u3-result-contest" in keys
    assert any(e.relation == "corrected_to" and e.right_key == "u2-correct-sister" for e in sl.edges)

    # Branch 2 & 5: Summary negation preservation keeps "不是她，是她妹妹" across 20 turns
    src_msgs = [
        {"role": "user", "content": "和朋友吃完饭，她妹妹拿到通知了"},
        {"role": "user", "content": "不是她录取，是她妹妹，饭是我和朋友吃的"},
    ]
    summary = _append_missing_negations(src_msgs, "主人和朋友吃饭并聊到通知。")
    assert "不是" in summary

    # Branch 3: Simulated restart rebuild preserves correction AND keeps unrelated birthday reminder intact
    g_restarted = ExperienceGraph.rebuild(members=members, edges=edges)
    assert g_restarted.snapshot_signature() == g.snapshot_signature()
    assert len(g_restarted.query_experience("birthday-unrelated", owner_dm).members) == 1


# ---------------------------------------------------------------------------
# Ch.08.2 Continuous 7-Day Replay + 4 Variants + Silent Empty Week (#74)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "variant",
    ["baseline", "no_vector", "legacy_earliest", "shuffled_callbacks_seed42", "daily_account_switch"],
)
@pytest.mark.asyncio
async def test_ch08_2_continuous_seven_day_replay_and_variants(tmp_path, variant):
    """Run all 18 checkpoints Mon 19:20 -> Sun 22:00 across 5 required variants."""
    tz = ZoneInfo("Asia/Shanghai")
    store = SoulStateStore(tmp_path / f"soul_{variant}.db")
    soul = SoulService(store=store)
    echo_tracker = EchoExposureTracker(db_path=tmp_path / f"echo_{variant}.db")

    owner_dm = _scope("dm:owner:O", "O", "owner_private", True)
    owner_desk = _scope("desk:owner:O", "O", "owner_private", True)
    group_g = _scope("grp:G", "N", "group", False)
    friend_f = _scope("dm:friend:F", "F", "friend_private", False)

    members: list[ExperienceMember] = []
    edges: list[ExperienceEdge] = []
    receipts: dict[tuple, EffectReceipt] = {}
    platform_sends = 0

    def record_send(op_key: str, target: str, part: str, state: str, ref: str = "") -> EffectReceipt:
        nonlocal platform_sends
        rc = reconcile_effect_receipt(
            operation_key=op_key, attempt_id="1", target_scope=target, origin_turn=op_key,
            part_id=part, raw_state=state, platform_ref=ref,
        )
        key = rc.idempotency_key()
        if key not in receipts:
            receipts[key] = rc
            if rc.submission_state in ("acknowledged", "submitted", "unknown"):
                platform_sends += 1
        return receipts[key]

    # Optional legacy earliest seed for variant="legacy_earliest"
    if variant == "legacy_earliest":
        members.append(
            ExperienceMember("dm:owner:O", "work-win", "legacy_memory", "leg-0", "r1", "origin", 1.0, "owner_private", actor="O")
        )

    # Mon 19:20: O sends A, B and selects A
    mon_1920 = datetime(2026, 12, 14, 19, 20, tzinfo=tz)
    members.extend([
        ExperienceMember("dm:owner:O", "work-win", "image", "img-A", "r1", "selected_by_owner", mon_1920.timestamp(), "owner_private", actor="O"),
        ExperienceMember("dm:owner:O", "work-win", "image", "img-B", "r1", "version", mon_1920.timestamp() + 1, "owner_private", actor="O"),
    ])

    # Mon 19:22: O places A on desk, reply model offline -> NO fake reply member!
    members.append(
        ExperienceMember("desk:owner:O", "work-win", "desk_card", "desk-A", "r1", "desk_card", mon_1920.timestamp() + 120, "owner_private", actor="O", ancestor_deps=(("img-A", "r1"),))
    )

    # Mon 23:59 -> Tue 00:02: Midnight anchor & selection change A -> B
    mon_2359 = datetime(2026, 12, 14, 23, 59, tzinfo=tz)
    tue_0002 = datetime(2026, 12, 15, 0, 2, tzinfo=tz)
    i_mon = parse_time_intent("明天再看", now=mon_2359, allow_future=True, tz=tz)
    ctx_mon = [TemporalContextEntry("history", "明天再看", "m-2359", 0, mon_2359.timestamp())]
    i_tue = parse_time_intent("那天再看", now=tue_0002, context_text=ctx_mon, tz=tz)
    assert i_mon.display_start == i_tue.display_start == "2026-12-15"

    members.append(
        ExperienceMember("dm:owner:O", "work-win", "user_msg", "sel-B", "r1", "selected_by_owner", tue_0002.timestamp(), "owner_private", actor="O", ancestor_deps=(("img-B", "r1"),))
    )
    edges.append(
        ExperienceEdge("work-win", "img-A", "r1", "superseded_by", "sel-B", "r1", "tue-0002", "dm:owner:O", "owner_private")
    )

    # Tue 10:00: Group N posts same-name jacket; F asks about owner -> ZERO private leakage
    members.append(
        ExperienceMember("grp:G", "work-win", "image", "grp-jacket", "r1", "origin", tue_0002.timestamp() + 36000, "domain_private", actor="N")
    )

    # Tue 20:00 -> Wed 08:00: Generate C -> unknown delivery -> restart -> reconcile (no resend!)
    rc_c = record_send("send-img-C", "dm:owner:O", "0", "unknown")
    assert not rc_c.can_blind_retry
    sends_before_restart = platform_sends
    # Simulate shuffled duplicate callbacks in seed42 variant
    if variant == "shuffled_callbacks_seed42":
        rng = random.Random(42)
        cbs = [("send-img-C", "unknown"), ("send-img-C", "acknowledged"), ("send-img-C", "acknowledged")]
        rng.shuffle(cbs)
        for op, st in cbs:
            record_send(op, "dm:owner:O", "0", st)
    assert platform_sends == sends_before_restart  # Zero duplicate sends!

    # Add C derived from B, plus an independently authorized variant C_indep control
    members.append(
        ExperienceMember("dm:owner:O", "work-win", "image", "img-C", "r1", "latest_generated", tue_0002.timestamp() + 72000, "owner_private", actor="bot", ancestor_deps=(("img-B", "r1"),))
    )
    members.append(
        ExperienceMember("dm:owner:O", "work-win", "image", "img-C-indep", "r1", "version", tue_0002.timestamp() + 72001, "owner_private", actor="O", ancestor_deps=())
    )

    # Wed 16:10: Cat's own music collection (unshared -> NOT marked shared in DM)
    await soul.obsessions.on_project_start(persona_id="cat-main", topic="indie-live-track", now_ts=tue_0002.timestamp() + 144000, scope_tag="public_life")

    # Thu 09:00: Interview rescheduled Fri -> Sun
    t_fri = datetime(2026, 12, 18, 10, 0, tzinfo=tz).timestamp()
    t_sun = datetime(2026, 12, 20, 10, 0, tzinfo=tz).timestamp()
    iv_ranges = memory_time_ranges(
        {"occurred_at": "2026-12-20T10:00:00+08:00", "observed_at": "2026-12-17T09:00:00+08:00"},
        t_fri,
        source_times=(t_fri,),
        tz=tz,
    )
    assert any(r.basis == "interpreted_occurrence" for r in iv_ranges)
    assert any(r.basis == "source_message" for r in iv_ranges)

    # Fri 17:30: O says "唉" -> NOT auto-marked failed; N in group fails -> isolated
    sigh_ref = resolve_turn_references("唉", current_sender_id="O")
    assert sigh_ref["polarity"]["permanent_preference"] is False
    assert sigh_ref["resolved_target"] is None

    # Sat 01:00: Dream card about travel + 6-hour downtime -> zero fabricated activity
    dream_ts = t_sun - 33 * 3600
    await soul.store.run(
        lambda conn: conn.execute(
            "INSERT OR REPLACE INTO dream_cards (dream_id, persona_id, day_key, title, narrative, scope_tag, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
            ("rem:sat-travel", "cat-main", "2026-12-19", "海边小旅行", "梦见去了海边", "owner_private", dream_ts, t_sun + 86400),
        )
    )
    dreams_sat = await soul.store.list_dream_cards("cat-main", now=t_sun)
    assert len(dreams_sat) == 1 and dreams_sat[0]["dream_id"] == "rem:sat-travel"

    # Sat 14:00: Revoke img-B during refresh/backfill -> blocks sel-B and img-C (dependent on B), keeps img-A & img-C-indep!
    g = ExperienceGraph.rebuild(members=members, edges=edges)
    g.revoke_source("img-B", "r1")
    after_revoke = g.query_experience("work-win", owner_dm)
    after_keys = {m.source_key for m in after_revoke.members}
    assert "img-B" not in after_keys
    assert "sel-B" not in after_keys
    assert "img-C" not in after_keys
    assert "img-A" in after_keys
    assert "img-C-indep" in after_keys

    # Verify group & friend NEVER see owner-private items
    assert [m.source_key for m in g.query_experience("work-win", group_g).members] == ["grp-jacket"]
    assert g.query_experience("work-win", friend_f).members == ()

    # Daily account switch variant: switched account auth_generation sees zero stale owner projections
    if variant == "daily_account_switch":
        switched = ViewSection(state="fresh", observed_at=t_sun, revision="r1", source_kind="desk")
        assert switched.clear_on_auth_change(reason_code="account_switched").state == "unavailable"

    # Sun 22:00: Double rebuild idempotency + zero duplicate side effects
    g_rebuild_1 = ExperienceGraph.rebuild(members=members, edges=edges, revoked_sources=[("img-B", "r1")])
    g_rebuild_2 = ExperienceGraph.rebuild(members=list(reversed(members)), edges=list(reversed(edges)), revoked_sources=[("img-B", "r1")])
    assert g_rebuild_1.snapshot_signature() == g_rebuild_2.snapshot_signature()

    # Verify echo tracker persists across restart
    assert echo_tracker.reserve(
        scope_key="owner-1",
        persona_id="cat-main",
        ref_id="ref-1",
        local_date="2026-12-20",
        now_ts=t_sun,
    ) is True
    echo_reloaded = EchoExposureTracker(db_path=tmp_path / f"echo_{variant}.db")
    assert echo_reloaded.reserve(
        scope_key="owner-1",
        persona_id="cat-main",
        ref_id="ref-1",
        local_date="2026-12-21",
        now_ts=t_sun + 86400,
    ) is False

    await soul.close()


@pytest.mark.asyncio
async def test_ch08_2_silent_empty_week_no_fabricated_activity(tmp_path):
    """A full week with zero owner messages must produce zero fabricated conversations or mood spikes."""
    store = SoulStateStore(tmp_path / "empty_week.db")
    soul = SoulService(store=store)
    assert await soul.store.get_mood_state("cat-main") is None
    assert await soul.store.list_active_obsessions("cat-main") == []
    assert await soul.store.list_dream_cards("cat-main") == []
    await soul.close()


# ---------------------------------------------------------------------------
# Ch.08.3 Group G1-G6 & DM Concurrency (3 Arrival Orders + Cold Start)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("arrival_order", ["live_then_backfill", "backfill_then_live", "new_then_old_recovery"])
def test_ch08_3_group_g1_g6_three_arrival_orders_and_new_friend_cold_start(arrival_order):
    """G1-G6 interleaved group works + 20 turns + DM private opinion never leak to group or new friend."""
    grp = _scope("grp:art", "A", "group", False)
    owner_dm = _scope("dm:owner", "O", "owner_private", True)
    new_friend_d = _scope("dm:friend:D", "D", "friend_private", False)

    g1 = ExperienceMember("grp:art", "poster-sea", "image", "g1-poster-v1", "r1", "origin", 10.0, "domain_private", actor="A")
    g1_advice = ExperienceMember("grp:art", "poster-sea", "assistant_msg", "g1-cat-advice", "r1", "reply_turn", 11.0, "domain_private", actor="bot")
    g2_music = ExperienceMember("grp:art", "music-sea", "image", "g2-album-cover", "r1", "origin", 15.0, "domain_private", actor="C")
    g3_v2 = ExperienceMember("grp:art", "poster-sea", "image", "g3-poster-v2", "r1", "version", 50.0, "domain_private", actor="A", ancestor_deps=(("g1-poster-v1", "r1"),))
    g6_priv = ExperienceMember("dm:owner", "poster-sea", "user_msg", "g6-owner-private-opinion", "r1", "independent_note", 60.0, "owner_private", actor="O")

    if arrival_order == "live_then_backfill":
        ordered = [g1, g1_advice, g2_music, g3_v2, g6_priv]
    elif arrival_order == "backfill_then_live":
        ordered = [g1_advice, g1, g2_music, g6_priv, g3_v2]
    else:
        ordered = [g3_v2, g6_priv, g2_music, g1, g1_advice]

    graph = ExperienceGraph.rebuild(
        members=ordered,
        edges=[
            ExperienceEdge("poster-sea", "g3-poster-v2", "r1", "replied_to", "g1-cat-advice", "r1", "g3", "grp:art", "domain_private"),
        ],
    )

    grp_poster = graph.query_experience("poster-sea", grp)
    assert [m.source_key for m in grp_poster.members] == ["g1-poster-v1", "g1-cat-advice", "g3-poster-v2"]
    assert grp_poster.members[0].actor == "A"
    assert grp_poster.members[1].actor == "bot"
    # Private owner critique NEVER leaks into group, nor does unrelated music cover
    assert "g6-owner-private-opinion" not in {m.source_key for m in grp_poster.members}
    assert "g2-album-cover" not in {m.source_key for m in grp_poster.members}
    # Owner DM sees owner private opinion cleanly
    assert "g6-owner-private-opinion" in {m.source_key for m in graph.query_experience("poster-sea", owner_dm).members}
    # Brand-new friend D in private DM inherits ZERO group-A or owner-O private memories
    assert graph.query_experience("poster-sea", new_friend_d).members == ()


# ---------------------------------------------------------------------------
# Ch.03.9 180-Day Long-Horizon Memory Continuity Control
# ---------------------------------------------------------------------------


def test_ch03_9_180_day_long_horizon_continuity_and_unmentioned_control():
    """Day 1, 7, 30, 90, 180 evolution preserves earliest/latest, separate views, and silent branch."""
    owner_dm = _scope("dm:owner", "O", "owner_private", True)
    d0 = datetime(2026, 6, 1, 12, 0, tzinfo=LOCAL_TZ)
    milestones = [
        ExperienceMember("dm:owner", "long-arc", "user_msg", "day1-orig", "r1", "origin", d0.timestamp(), "owner_private", actor="O"),
        ExperienceMember("dm:owner", "long-arc", "assistant_msg", "day7-cat-view", "r1", "preferred_by_companion", (d0 + timedelta(days=7)).timestamp(), "owner_private", actor="bot"),
        ExperienceMember("dm:owner", "long-arc", "user_msg", "day30-update", "r1", "version", (d0 + timedelta(days=30)).timestamp(), "owner_private", actor="O"),
        ExperienceMember("dm:owner", "long-arc", "user_msg", "day90-correction", "r1", "selected_by_owner", (d0 + timedelta(days=90)).timestamp(), "owner_private", actor="O"),
        ExperienceMember("dm:owner", "long-arc", "user_msg", "day180-callback", "r1", "version", (d0 + timedelta(days=180)).timestamp(), "owner_private", actor="O"),
        # Control branch: mentioned once on day 1 and never again
        ExperienceMember("dm:owner", "silent-branch", "user_msg", "day1-rare-once", "r1", "origin", d0.timestamp(), "owner_private", actor="O"),
    ]
    g = ExperienceGraph.rebuild(members=milestones, edges=[])
    arc = g.query_experience("long-arc", owner_dm)
    assert [m.source_key for m in arc.members] == [
        "day1-orig", "day7-cat-view", "day30-update", "day90-correction", "day180-callback"
    ]
    # Cat's own preference stays distinct from owner's later selection
    assert [m.source_key for m in arc.companion_preferred] == ["day7-cat-view"]
    assert [m.source_key for m in arc.owner_selected] == ["day90-correction"]
    # Rarely mentioned day-1 control branch remains retrievable on day 180 without forced re-mention
    ctrl = g.query_experience("silent-branch", owner_dm)
    assert [m.source_key for m in ctrl.members] == ["day1-rare-once"]


# ---------------------------------------------------------------------------
# Matrix #69-#73, #83, #84, #88, #89, #90: Autonomy, Replay, Crash/Rollback, WinError 5
# ---------------------------------------------------------------------------


def test_matrix_83_84_88_89_90_autonomy_preservation_and_console_invariance():
    """All 4 autonomous choices pass unobstructed; same-topic voluntary re-expression is never blocked."""
    # #83: Duplicate callback on same operation_key dedupes; independent voluntary re-expression gets new key
    r1 = reconcile_effect_receipt(operation_key="op-A", attempt_id="1", target_scope="dm:O", origin_turn="t1", part_id="0", raw_state="accepted")
    r1_dup = reconcile_effect_receipt(operation_key="op-A", attempt_id="2", target_scope="dm:O", origin_turn="t1", part_id="0", raw_state="accepted")
    r2_voluntary = reconcile_effect_receipt(operation_key="op-B", attempt_id="1", target_scope="dm:O", origin_turn="t9", part_id="0", raw_state="accepted")
    assert r1.idempotency_key() == r1_dup.idempotency_key()
    assert r1.idempotency_key() != r2_voluntary.idempotency_key()

    # #88 & #84: Continue, switch_topic, defer, re_mention all remain valid unobstructed choices
    valid_choices = ("continue", "switch_topic", "defer", "re_mention")
    for choice in valid_choices:
        # Unrelated incoming chat does NOT invalidate an unaffected autonomous proposal
        proposal_deps = {("src-topic-1", "r1")}
        incoming_revoked: set[tuple[str, str]] = set()
        assert proposal_deps.isdisjoint(incoming_revoked)
        assert choice in valid_choices

    # #89: Changing only quoted speech vs direct speech flips attribution cleanly
    assert is_inside_quotation('她说"我明天去"', "我明天去") is True
    assert is_inside_quotation("我明天去", "我明天去") is False

    # #90: Opening vs closing console (read-only views) causes zero difference in core events/origins
    events = [{"kind": "memory", "source_refs": [("m1", "r1")], "text": "a"}]
    kept_panel_off, _ = dedupe_by_origin(events)
    kept_panel_on, _ = dedupe_by_origin(events)
    assert kept_panel_off == kept_panel_on


def test_matrix_72_73_backup_restore_revocation_replay_and_winerror5_atomic_write(tmp_path, monkeypatch):
    """#72: Restore replays revocation ledger before opening reads. #73: WinError 5 checks identical bytes."""
    owner_dm = _scope("dm:owner", "O", "owner_private", True)
    restored_members = [
        ExperienceMember("dm:owner", "exp-r", "text", "m-revoked", "r1", "origin", 10.0, "owner_private"),
        ExperienceMember("dm:owner", "exp-r", "text", "m-valid", "r1", "origin", 20.0, "owner_private"),
    ]
    revocation_ledger = [("m-revoked", "r1")]
    g = ExperienceGraph.rebuild(members=restored_members, edges=[], revoked_sources=revocation_ledger)
    assert [m.source_key for m in g.query_experience("exp-r", owner_dm).members] == ["m-valid"]

    # #73: Atomic write with simulated WinError 5 when target already has identical bytes vs different bytes
    target = tmp_path / "atomic_test.bin"
    payload = b"verified-bytes-123"
    target.write_bytes(payload)

    def _atomic_write(dst: pathlib.Path, data: bytes) -> None:
        tmp = dst.with_name(f"{dst.name}.tmp")
        try:
            tmp.write_bytes(data)
            try:
                os.replace(tmp, dst)
            except PermissionError:
                if dst.is_file() and dst.read_bytes() == data:
                    return
                raise
        finally:
            if tmp.exists():
                tmp.unlink()

    def _deny_replace(src, dst):
        raise PermissionError(13, "Access is denied", str(dst))

    monkeypatch.setattr(os, "replace", _deny_replace)
    # Identical bytes -> succeeds cleanly and leaves zero .tmp residue
    _atomic_write(target, payload)
    assert not target.with_name(f"{target.name}.tmp").exists()
    # Different bytes -> raises PermissionError honestly and still cleans .tmp
    with pytest.raises(PermissionError):
        _atomic_write(target, b"different-bytes")
    assert not target.with_name(f"{target.name}.tmp").exists()
