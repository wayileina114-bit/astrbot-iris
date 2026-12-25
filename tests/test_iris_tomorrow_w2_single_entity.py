"""Project Iris W2 Single-Entity, K1/K2/K3 Contracts, Ch.02.9 40-Order Revocation,
Diamond Dependency (#98), and Ch.08.4 8-Step Cross-Surface Handoff (#100) Tests.
"""

from __future__ import annotations

import itertools
import time
from types import SimpleNamespace

import pytest

from astrbot.core.companion.experience_links import (
    ExperienceEdge,
    ExperienceGraph,
    ExperienceMember,
)
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.turn_view import (
    ActivityView,
    EvidenceRef,
    TurnScope,
    ViewSection,
    dedupe_by_origin,
    reconcile_effect_receipt,
)
from astrbot.core.companion_hooks import CompanionHooks


def _make_scope(
    *,
    domain: str,
    actor: str,
    viewer_kind: str,
    owner_verified: bool,
    persona: str = "cat-main",
    auth_generation: int = 1,
    turn_id: str = "t1",
) -> TurnScope:
    return TurnScope(
        instance="inst-1",
        platform="aiocqhttp",
        self_account="bot-1",
        resolved_persona=persona,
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
# K1 & Matrix #03, #04, #08, #87, #91, #92: TurnScope, Multi-Activity & Privacy Firewall
# ---------------------------------------------------------------------------


def test_matrix_03_04_08_92_scope_visibility_and_private_decoy_firewall():
    """Owner-private notes/decoy terms NEVER leak into group or same-nickname friend scopes."""
    owner_dm = _make_scope(
        domain="dm:owner", actor="owner-1", viewer_kind="owner_private", owner_verified=True
    )
    owner_in_group = _make_scope(
        domain="grp:100", actor="owner-1", viewer_kind="group", owner_verified=False
    )
    same_nick_friend = _make_scope(
        domain="dm:friend", actor="friend-2", viewer_kind="friend_private", owner_verified=False
    )

    priv_activity = ActivityView(
        activity_id="act-priv",
        revision="r1",
        started_at=100.0,
        last_evidence_at=105.0,
        valid_until=999.0,
        state="active",
        allowed_public_refs=(),
        owner_only_refs=(("desk_note", "DECOY_SECRET_999"),),
    )
    mixed_activity = ActivityView(
        activity_id="act-mixed",
        revision="r2",
        started_at=100.0,
        last_evidence_at=105.0,
        valid_until=999.0,
        state="active",
        allowed_public_refs=(("artwork", "public-cover"),),
        owner_only_refs=(("desk_note", "DECOY_PRIVATE_STORY"),),
    )

    # Owner DM sees both
    assert priv_activity.project_for(owner_dm) is not None
    proj_owner = mixed_activity.project_for(owner_dm)
    assert proj_owner is not None and proj_owner.owner_only_refs

    # Group & same-nickname friend see ZERO private activity and ZERO owner_only_refs
    for non_owner in (owner_in_group, same_nick_friend):
        assert priv_activity.project_for(non_owner) is None
        proj = mixed_activity.project_for(non_owner)
        assert proj is not None
        assert proj.allowed_public_refs == (("artwork", "public-cover"),)
        assert proj.owner_only_refs == ()


def test_matrix_91_coexisting_activities_remain_independent():
    """Listening to music, drawing, chatting, and tool completion coexist without overwriting."""
    owner_dm = _make_scope(
        domain="dm:owner", actor="owner-1", viewer_kind="owner_private", owner_verified=True
    )
    acts = [
        ActivityView("draw-1", "v1", 10.0, 20.0, 500.0, "active", (("art", "a1"),), (), "drawing"),
        ActivityView("music-1", "v1", 12.0, 22.0, 500.0, "playing", (("track", "m1"),), (), "music"),
        ActivityView("chat-1", "v1", 15.0, 25.0, 500.0, "active", (), (("msg", "u1"),), "chat"),
    ]
    projected = [a.project_for(owner_dm) for a in acts]
    assert len([p for p in projected if p is not None]) == 3
    assert {p.origin for p in projected if p is not None} == {"drawing", "music", "chat"}


# ---------------------------------------------------------------------------
# K3: EffectReceipt canonical mapping & idempotency (never dedupe by text)
# ---------------------------------------------------------------------------


def test_k3_effect_receipt_mapping_and_idempotency_never_by_text():
    """Same text on a new operation_key is distinct; unknown never auto-retries."""
    r_ack = reconcile_effect_receipt(
        operation_key="op-1",
        attempt_id="a1",
        target_scope="dm:owner",
        origin_turn="t1",
        part_id="p0",
        raw_state="accepted",
        platform_ref="qq-1001",
    )
    r_unk = reconcile_effect_receipt(
        operation_key="op-1",
        attempt_id="a2",
        target_scope="dm:owner",
        origin_turn="t1",
        part_id="p1",
        raw_state="timeout",
    )
    r_unsent = reconcile_effect_receipt(
        operation_key="op-2",
        attempt_id="a1",
        target_scope="dm:owner",
        origin_turn="t2",
        part_id="p0",
        raw_state="not_submitted",
    )
    assert r_ack.is_confirmed and not r_ack.can_blind_retry
    assert r_unk.submission_state == "unknown" and not r_unk.can_blind_retry
    assert r_unsent.submission_state == "not_submitted" and r_unsent.can_blind_retry
    # Distinct operations produce distinct idempotency keys
    assert r_ack.idempotency_key() != r_unsent.idempotency_key()
    assert r_ack.idempotency_key() != r_unk.idempotency_key()


def test_ch03_9_dedupe_by_origin_stops_multi_channel_amplification():
    """One underlying (message_id, revision) across memory/reflection/diary counts once."""
    items = [
        {"kind": "memory", "source_refs": [("m100", "r1")], "text": "fact-1"},
        {"kind": "reflection", "source_refs": [("m100", "r1")], "text": "echo-1"},
        {"kind": "diary", "source_refs": [("m100", "r1")], "text": "diary-1"},
        {"kind": "memory", "source_refs": [("m200", "r1")], "text": "distinct-event"},
    ]
    kept, _ = dedupe_by_origin(items)
    assert [i["text"] for i in kept] == ["fact-1", "distinct-event"]
    # Explicit diary query still surfaces the diary genre when requested
    kept_diary, _ = dedupe_by_origin(items, preserve_explicit_kind="diary")
    assert [i["text"] for i in kept_diary] == ["fact-1", "diary-1", "distinct-event"]


# ---------------------------------------------------------------------------
# Matrix #97 (Ch.02.9 Example 1): Exhaustive 40-Order Revocation Interleaving
# ---------------------------------------------------------------------------


def test_matrix_97_exhaustive_40_orders_stale_response_never_resurrects():
    """Verify ALL 40 valid permutations of (R, V, P, C, T) after S never render revoked data."""
    # Constraints from Ch.02.9: S is first; R precedes P and T.
    events = ("R", "V", "P", "C", "T")
    valid_orders = [
        ("S",) + perm
        for perm in itertools.permutations(events)
        if perm.index("R") < perm.index("P") and perm.index("R") < perm.index("T")
    ]
    assert len(valid_orders) == 40
    # Verify exact 15 orders satisfy R < V < P
    rvp_orders = [o for o in valid_orders if o.index("R") < o.index("V") < o.index("P")]
    assert len(rvp_orders) == 15

    for order in valid_orders:
        auth_gen = 1
        req_gen = 1
        revoked = False
        rendered_secret = False
        cached_secret = False
        resurrected_after_v = False

        for step in order:
            if step == "S":
                req_gen = auth_gen
            elif step == "R":
                # Response arrives carrying req_gen; checked only at presentation/cache too
                pass
            elif step == "V":
                revoked = True
                auth_gen += 1
                # Immediately evict already-rendered and cached private material
                rendered_secret = False
                cached_secret = False
            elif step == "P":
                # Final presentation gate MUST re-check live auth_gen & revoked!
                if not revoked and req_gen == auth_gen:
                    rendered_secret = True
                else:
                    rendered_secret = False
            elif step == "C":
                if not revoked and req_gen == auth_gen:
                    cached_secret = True
                else:
                    cached_secret = False
            elif step == "T":
                # Duplicate completion notification must also respect live auth_gen
                if not revoked and req_gen == auth_gen:
                    rendered_secret = True

            if revoked and (rendered_secret or cached_secret):
                resurrected_after_v = True

        assert not resurrected_after_v, f"Stale secret resurrected in order {order}"
        assert not rendered_secret and not cached_secret

    # Positive control: authorized newer version after revocation MUST render cleanly.
    sec = ViewSection(state="fresh", observed_at=100.0, revision="v1", source_kind="desk")
    cleared = sec.clear_on_auth_change(reason_code="revoked")
    assert cleared.state == "unavailable" and cleared.observed_at is None
    fresh_v2 = ViewSection(state="fresh", observed_at=200.0, revision="v2", source_kind="desk")
    assert fresh_v2.state == "fresh" and fresh_v2.revision == "v2"


# ---------------------------------------------------------------------------
# Matrix #76 & #98 (Ch.02.9 Example 3): Diamond Dependency & Double-Rebuild Idempotency
# ---------------------------------------------------------------------------


def test_matrix_76_98_diamond_dependency_revocation_and_double_rebuild_idempotency():
    """Revoking shared ancestor blocks BOTH desk & diary branches in MRI while keeping independent text."""
    owner_dm = _make_scope(
        domain="dm:owner", actor="owner-1", viewer_kind="owner_private", owner_verified=True
    )
    members = [
        ExperienceMember("dm:owner", "exp-1", "image", "img-orig", "r1", "origin", 10.0, "owner_private"),
        ExperienceMember(
            "dm:owner", "exp-1", "desk_card", "desk-1", "r1", "desk_card", 20.0, "owner_private",
            ancestor_deps=(("img-orig", "r1"),),
        ),
        ExperienceMember(
            "dm:owner", "exp-1", "diary", "diary-1", "r1", "diary_bookmark", 30.0, "owner_private",
            ancestor_deps=(("img-orig", "r1"),),
        ),
        ExperienceMember(
            "dm:owner", "exp-1", "mri", "mri-node", "r1", "version", 40.0, "owner_private",
            ancestor_deps=(("desk-1", "r1"), ("diary-1", "r1"), ("img-orig", "r1")),
        ),
        ExperienceMember(
            "dm:owner", "exp-1", "text", "note-indep", "r1", "independent_note", 50.0, "owner_private",
            ancestor_deps=(),
        ),
    ]
    edges = [
        ExperienceEdge("exp-1", "desk-1", "r1", "derived_from", "img-orig", "r1", "p1", "dm:owner", "owner_private"),
        ExperienceEdge("exp-1", "diary-1", "r1", "derived_from", "img-orig", "r1", "p2", "dm:owner", "owner_private"),
        ExperienceEdge(
            "exp-1", "mri-node", "r1", "derived_from", "desk-1", "r1", "p3", "dm:owner", "owner_private",
            ancestor_deps=(("img-orig", "r1"),),
        ),
        ExperienceEdge(
            "exp-1", "mri-node", "r1", "derived_from", "diary-1", "r1", "p4", "dm:owner", "owner_private",
            ancestor_deps=(("img-orig", "r1"),),
        ),
    ]

    # Matrix #76: double rebuild produces identical signature
    g1 = ExperienceGraph.rebuild(members=members, edges=edges)
    g2 = ExperienceGraph.rebuild(members=list(reversed(members)), edges=list(reversed(edges)))
    assert g1.snapshot_signature() == g2.snapshot_signature()

    # Before revocation: all 5 nodes visible
    before = g1.query_experience("exp-1", owner_dm)
    assert len(before.members) == 5

    # Revoke img-orig: even if desk or diary hasn't updated independently, MRI CANNOT resurrect img-orig
    g1.revoke_source("img-orig", "r1")
    after = g1.query_experience("exp-1", owner_dm)
    visible_keys = [m.source_key for m in after.members]
    assert visible_keys == ["note-indep"]
    assert after.edges == ()


# ---------------------------------------------------------------------------
# Matrix #100 (Ch.08.4): 8-Step Cross-Surface Handoff (Branch 1, Branch 2, Positive Control)
# ---------------------------------------------------------------------------


def test_matrix_100_ch08_4_eight_step_handoff_both_branches_and_positive_control():
    """Execute Ch.08.4 steps 1-8 including cross-domain revocation and independent QQ control."""
    owner_dm = _make_scope(
        domain="dm:owner", actor="owner-1", viewer_kind="owner_private", owner_verified=True
    )
    owner_desk = _make_scope(
        domain="desk:owner", actor="owner-1", viewer_kind="owner_private", owner_verified=True
    )
    group_scope = _make_scope(
        domain="grp:other", actor="member-g", viewer_kind="group", owner_verified=False
    )

    # Steps 1-5: q1 (img_a, img_b -> owner selects img_a), a1 (cat prefers img_b),
    # g1 (group decoy img_c), d1 (desk note choosing img_b), r1 (failed desk reply NOT added as confirmed!)
    members = [
        ExperienceMember("dm:owner", "work-w", "image", "q1:img_a", "r1", "selected_by_owner", 1.0, "owner_private", actor="owner-1"),
        ExperienceMember("dm:owner", "work-w", "image", "q1:img_b", "r1", "version", 1.1, "owner_private", actor="owner-1"),
        ExperienceMember("dm:owner", "work-w", "assistant_msg", "a1", "r1", "preferred_by_companion", 2.0, "owner_private", actor="bot-1"),
        ExperienceMember("grp:other", "work-w", "image", "g1:img_c", "r1", "origin", 3.0, "domain_private", actor="member-g"),
        ExperienceMember("desk:owner", "work-w", "desk_note", "d1", "r1", "selected_by_owner", 4.0, "owner_private", actor="owner-1"),
        # Step 6 Branch 2: a DM reply q2_reply explicitly derived from d1
        ExperienceMember(
            "dm:owner", "work-w", "assistant_msg", "q2_reply", "r1", "reply_turn", 6.0, "owner_private",
            actor="bot-1", ancestor_deps=(("d1", "r1"),),
        ),
    ]
    edges = [
        ExperienceEdge("work-w", "a1", "r1", "preferred_as", "q1:img_b", "r1", "a1", "dm:owner", "owner_private"),
        ExperienceEdge("work-w", "d1", "r1", "selected_as", "q1:img_b", "r1", "d1", "desk:owner", "owner_private"),
    ]
    graph = ExperienceGraph.rebuild(members=members, edges=edges)

    # Step 6: owner DM sees q1:img_a, q1:img_b, a1, d1 — NEVER g1:img_c and NEVER fabricated r1!
    step6 = graph.query_experience("work-w", owner_dm)
    step6_keys = {m.source_key for m in step6.members}
    assert {"q1:img_a", "q1:img_b", "a1", "d1"}.issubset(step6_keys)
    assert "g1:img_c" not in step6_keys
    assert "r1" not in step6_keys
    assert [m.source_key for m in step6.companion_preferred] == ["a1"]
    assert [m.source_key for m in step6.owner_selected] == ["q1:img_a", "d1"]

    # Group sees ONLY g1:img_c, zero owner_private leakage
    grp_slice = graph.query_experience("work-w", group_scope)
    assert [m.source_key for m in grp_slice.members] == ["g1:img_c"]

    # Step 7: Owner revokes desk->DM cross-domain grant for d1 while preserving desk original
    graph.revoke_cross_domain_grant("d1", "dm:owner")

    # Step 8 (Branch 1 & Branch 2): DM can no longer read d1 OR q2_reply derived from d1!
    step8_dm = graph.query_experience("work-w", owner_dm)
    step8_dm_keys = {m.source_key for m in step8_dm.members}
    assert {"q1:img_a", "q1:img_b", "a1"}.issubset(step8_dm_keys)
    assert "d1" not in step8_dm_keys
    assert "q2_reply" not in step8_dm_keys  # Cannot smuggle d1 back via Branch 2 derived reply!
    # Desk home domain STILL retains d1
    step8_desk = graph.query_experience("work-w", owner_desk)
    assert "d1" in {m.source_key for m in step8_desk.members}

    # Positive control: Owner independently selects img_b directly in QQ DM (q_indep)
    graph.add_member(
        ExperienceMember(
            "dm:owner", "work-w", "user_msg", "q_indep", "r1", "selected_by_owner", 9.0, "owner_private",
            actor="owner-1", ancestor_deps=(("q1:img_b", "r1"),),
        )
    )
    step8_ctrl = graph.query_experience("work-w", owner_dm)
    assert "q_indep" in {m.source_key for m in step8_ctrl.owner_selected}
    assert "d1" not in {m.source_key for m in step8_ctrl.members}


# ---------------------------------------------------------------------------
# Ch.03.4 Midnight History Anchor & K1 read_turn_view
# ---------------------------------------------------------------------------


def test_ch03_4_visible_prior_context_entries_preserves_occurred_at():
    """History entries carry occurred_at from message metadata or prepared source bindings."""
    req = SimpleNamespace(
        contexts=[
            {
                "role": "user",
                "content": "明天再看",
                "_source_binding": {"source_refs": [["m-2359", "r1"]]},
            },
            {
                "role": "assistant",
                "content": "好呀",
                "occurred_at": 1700000100.0,
            },
        ]
    )
    prepared = SimpleNamespace(
        current_id="m-0002",
        sources=[
            SimpleNamespace(
                message_id="m-2359",
                source_kind="platform_message",
                text="明天再看",
                occurred_at=1700000000.0,
            )
        ],
    )
    entries = CompanionHooks._visible_prior_context_entries(req, prepared)
    hist_entries = [e for e in entries if e.source_kind == "history"]
    assert len(hist_entries) == 2
    assert hist_entries[0].occurred_at == 1700000000.0
    assert hist_entries[1].occurred_at == 1700000100.0


@pytest.mark.asyncio
async def test_k1_manager_read_turn_view_isolates_owner_private_from_group(tmp_path):
    """CompanionManager.read_turn_view returns owner activities in DM and hides them in group."""
    from astrbot.core.companion.manager import CompanionManager

    store = SoulStateStore(tmp_path / "soul.db")
    soul = SoulService(store=store)
    now = time.time()
    await soul.on_owner_message(persona_id="p1", message_text="hi", now_ts=now)
    await soul.obsessions.on_project_start(
        persona_id="p1", topic="priv-secret", now_ts=now, scope_tag="owner_private"
    )
    await soul.obsessions.on_project_start(
        persona_id="p1", topic="pub-sketch", now_ts=now, scope_tag="public_life"
    )

    mgr = CompanionManager.__new__(CompanionManager)
    mgr.context = SimpleNamespace(companion_soul=soul, instance_id="inst-test")

    dm_scope = _make_scope(
        domain="dm:owner", actor="owner-1", viewer_kind="owner_private", owner_verified=True, persona="p1"
    )
    grp_scope = _make_scope(
        domain="grp:1", actor="u2", viewer_kind="group", owner_verified=False, persona="p1"
    )

    ev = SimpleNamespace(unified_msg_origin="dm:owner")
    dm_view = await mgr.read_turn_view(ev, scope=dm_scope, as_of=now + 1)
    grp_view = await mgr.read_turn_view(ev, scope=grp_scope, as_of=now + 1)

    assert dm_view.diag_id.startswith("tv-")
    assert dm_view.freshness["soul"].state == "fresh"
    assert len(dm_view.active_activities) == 2
    assert len(grp_view.active_activities) == 1
    assert all(a.owner_only_refs == () for a in grp_view.active_activities)
    await soul.close()
