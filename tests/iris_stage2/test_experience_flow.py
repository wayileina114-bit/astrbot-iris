"""Desk and QQ integration with seeded history, plus isolated graph controls."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.experience_links import (
    ExperienceEdge,
    ExperienceGraph,
    ExperienceMember,
)
from astrbot.core.companion.turn_view import TurnScope
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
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


@pytest.mark.asyncio
async def test_eight_step_real_chain(tmp_path: Path, monkeypatch):
    """Verify desk and QQ consumers with seeded initial facts and a real desk reply lifecycle."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot

    scheduler = OfflineOneBot(tmp_path).attach(companion, time.time, sharing=False)
    now = time.time()
    monkeypatch.setattr(
        desk_mri_api,
        "_clock",
        lambda: {
            "tod": "day",
            "local_time": "20:00",
            "timezone": "Asia/Shanghai",
            "timestamp": now,
        },
    )
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    plugin = SimpleNamespace(
        context=companion.context,
        services=SimpleNamespace(hooks=hooks),
    )
    page = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(page, "_life_overview", AsyncMock(return_value={"entries": []}))
    exp_key = "work-eight-step-painting"

    try:
        # Step 1: QQ owner sends images A and B and explicitly selects A
        ev1 = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_step1",
            sender_id=OWNER_ID,
            text="发了两张画：米色A和蓝色B，我先选A",
        )
        await seed_real_source(
            db,
            sources,
            ev1,
            "m_step1",
            sender_id=OWNER_ID,
            text="发了两张画：米色A和蓝色B，我先选A",
            assets=[{"kind": "image", "position": 0}, {"kind": "image", "position": 1}],
            occurred_at=now - 7200,
        )
        p1 = await companion.prepare(ev1)
        await companion.remember(
            ev1,
            p1,
            [
                {
                    "type": "fact",
                    "key": "work_owner_init",
                    "content": "主人最早发了画A和画B，明确选了画A",
                    "source_ids": ["m_step1"],
                }
            ],
            automatic=False,
        )

        # Step 2: Companion delivered reply prefers B (independent preference; does NOT overwrite owner's A)
        await seed_real_source(
            db,
            sources,
            ev1,
            "m_step2_cat",
            sender_id=SELF_ID,
            text="我自己其实更喜欢蓝色那张B",
            reply_to=["m_step1"],
            occurred_at=now - 7100,
        )
        ev1.message_obj.message_id = "m_step2_cat"
        p2 = await companion.prepare(ev1, source_ids=("m_step1",))
        await companion.remember(
            ev1,
            p2,
            [
                {
                    "type": "fact",
                    "key": "work_cat_pref",
                    "content": "猫猫在QQ私聊回复过自己更喜欢画B",
                    "source_ids": ["m_step2_cat"],
                }
            ],
            automatic=False,
        )

        # Step 3: Group member sends same-titled image C in group (ZERO bleed into DM or desk!)
        ev3 = _make_qq_event(
            companion.context,
            GROUP_WIN,
            message_id="g_step3_c",
            sender_id="909",
            text="我也画了一张同名蓝图C GROUP_ONLY_MARKER_C",
        )
        await seed_real_source(
            db,
            sources,
            ev3,
            "g_step3_c",
            sender_id="909",
            text="我也画了一张同名蓝图C GROUP_ONLY_MARKER_C",
            occurred_at=now - 7000,
        )

        # Step 4: Owner saves desk note changing selection to B referencing original work
        st_drop, drop_res = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "画稿改选",
                "text": "书桌改选：听你的改用画B DESK_CHANGE_TO_B",
                "experience_key": exp_key,
            },
        )
        assert st_drop in (200, 201) and drop_res["ok"] is True
        desk_note_id = drop_res["item"]["id"]

        # Step 5: Desk reply fails (no provider configured) -> 503 desk_reply_unavailable, ZERO fake offline reply!
        st_rep, rep_res = await call_real_page(
            page.page_desk_cat_reply,
            body={"id": desk_note_id, "client_request_id": "req-step5-fail"},
        )
        assert st_rep == 503
        assert rep_res.get("error") == "desk_reply_unavailable"

        # Verify desk detail holds ONLY the owner note (no fake reply, no group C)
        st_det4, det4 = await call_real_page(
            page.page_experience_detail, query={"experience_key": exp_key}
        )
        assert st_det4 == 200 and det4["match_state"] == "matched"
        assert [v["id"] for v in det4["versions"]] == [desk_note_id]
        assert "GROUP_ONLY_MARKER_C" not in json.dumps(det4, ensure_ascii=False)

        # Step 6: Owner asks in QQ DM about original selection & companion preference
        ev6 = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_step6_ask",
            sender_id=OWNER_ID,
            text="我们最早选了哪张画，你自己更喜欢哪张，现在书桌上改选了什么？",
        )
        await seed_real_source(
            db,
            sources,
            ev6,
            "m_step6_ask",
            sender_id=OWNER_ID,
            text=ev6.get_message_str(),
            occurred_at=now - 100,
        )
        req6 = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
        )
        await hooks.prepare(ev6, req6)
        memo6 = _request_evidence_text(req6)
        assert "画A" in memo6 and "画B" in memo6
        assert "主人最早发了画A" in memo6
        assert "猫猫在QQ私聊回复过自己更喜欢画B" in memo6
        assert "DESK_CHANGE_TO_B" in memo6
        assert "GROUP_ONLY_MARKER_C" not in memo6

        # Ask the actual reply writer, then dismiss its origin.
        async def generate(**kwargs):
            assert "DESK_CHANGE_TO_B" in kwargs["prompt"]
            return "DERIVED_REPLY_MUST_BE_BLOCKED_ON_REVOKE"

        companion.context.get_using_provider = lambda: SimpleNamespace(
            text_chat=generate
        )
        code, reply = await call_real_page(
            page.page_desk_cat_reply,
            body={"note_id": desk_note_id, "client_request_id": "req-step7-success"},
        )
        assert code == 201
        child_id = reply["item"]["id"]
        assert reply["item"]["payload"]["reply_to"] == desk_note_id

        st_dis, _ = await call_real_page(
            page.page_desk_item_action,
            body={"id": desk_note_id, "action": "dismiss"},
        )
        assert st_dis == 200
        assert await hooks.refresh_stale_injected_context(ev6)
        refreshed = _request_evidence_text(req6)
        assert "DESK_CHANGE_TO_B" not in refreshed
        assert "主人最早发了画A" in refreshed
        assert "猫猫在QQ私聊回复过自己更喜欢画B" in refreshed

        # Step 8: Querying either desk_note_id OR its derived cat_reply OR exp_key MUST return 403 revoked!
        st_rev_child, rev_child = await call_real_page(
            page.page_experience_detail, query={"item_id": child_id}
        )
        assert st_rev_child == 403
        assert rev_child.get("revoked") is True
        assert "DERIVED_REPLY_MUST_BE_BLOCKED_ON_REVOKE" not in json.dumps(
            rev_child, ensure_ascii=False
        )

        # Disconnect-and-fail proof: if ExperienceGraph.rebuild didn't filter revoked ancestors,
        # querying the derived cat_reply would return 200 and leak DERIVED_REPLY_MUST_BE_BLOCKED_ON_REVOKE!
        orig_rebuild = ExperienceGraph.rebuild

        class _PassthroughGraph:
            def _member_visible(self, *_a, **_kw):
                return True

        monkeypatch.setattr(
            ExperienceGraph,
            "rebuild",
            classmethod(lambda cls, **kw: _PassthroughGraph()),
        )
        st_leak, leak_res = await call_real_page(
            page.page_experience_detail, query={"item_id": child_id}
        )
        assert st_leak == 200
        assert "DERIVED_REPLY_MUST_BE_BLOCKED_ON_REVOKE" in json.dumps(
            leak_res, ensure_ascii=False
        )

        # Restore ExperienceGraph.rebuild and confirm recovery!
        monkeypatch.setattr(ExperienceGraph, "rebuild", orig_rebuild)
        st_rec, rec_res = await call_real_page(
            page.page_experience_detail, query={"item_id": child_id}
        )
        assert st_rec == 403 and rec_res.get("revoked") is True

        # Branch 3: Independent QQ owner selection of B survives desk revocation!
        ev_indep = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_step8_indep_b",
            sender_id=OWNER_ID,
            text="我在QQ里正式确认现在改用蓝色画B INDEPENDENT_QQ_CHOICE_B",
        )
        await seed_real_source(
            db,
            sources,
            ev_indep,
            "m_step8_indep_b",
            sender_id=OWNER_ID,
            text="我在QQ里正式确认现在改用蓝色画B INDEPENDENT_QQ_CHOICE_B",
            occurred_at=now,
        )
        p_indep = await companion.prepare(ev_indep)
        await companion.remember(
            ev_indep,
            p_indep,
            [
                {
                    "type": "fact",
                    "key": "work_owner_final_qq",
                    "content": "主人在QQ私聊独立确认改用画B",
                    "source_ids": ["m_step8_indep_b"],
                }
            ],
            automatic=False,
        )
        recalled = await companion.recall(
            ev_indep, "画A 画B 现在用哪张", for_injection=True
        )
        recalled_txt = " ".join(str(m.get("content") or "") for m in recalled)
        assert "画A" in recalled_txt and "画B" in recalled_txt
        assert "主人在QQ私聊独立确认改用画B" in recalled_txt
    finally:
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


def test_source_diamond_and_valid_sibling():
    """X02 + #31 + #76 + #98: Root image feeds desk + diary diamond while an independent text sibling
    coexists. Revoking root blocks both branches in any order while preserving sibling; double rebuild is idempotent."""
    scope = TurnScope(
        instance="inst",
        platform="aiocqhttp",
        self_account="100",
        resolved_persona=PERSONA,
        persona_resolution_source="test",
        domain="owner_dm",
        session="owner_dm",
        actor=OWNER_ID,
        viewer_kind="owner_private",
        owner_verified=True,
        auth_generation=1,
        local_zone="Asia/Shanghai",
        turn_id="t-diamond",
    )
    members = [
        ExperienceMember(
            "owner_dm",
            "exp-dia",
            "image",
            "img_root",
            "r1",
            "origin",
            100.0,
            "owner_private",
        ),
        ExperienceMember(
            "owner_dm",
            "exp-dia",
            "desk_card",
            "desk_branch",
            "r1",
            "desk_card",
            110.0,
            "owner_private",
            ancestor_deps=(("img_root", "r1"),),
        ),
        ExperienceMember(
            "owner_dm",
            "exp-dia",
            "diary",
            "diary_branch",
            "r1",
            "diary_bookmark",
            120.0,
            "owner_private",
            ancestor_deps=(("img_root", "r1"),),
        ),
        ExperienceMember(
            "owner_dm",
            "exp-dia",
            "mri",
            "mri_join",
            "r1",
            "followup_item",
            130.0,
            "owner_private",
            # Only direct parents (NO manually flattened img_root!) — proves real multi-hop transitive closure!
            ancestor_deps=(("desk_branch", "r1"), ("diary_branch", "r1")),
        ),
        ExperienceMember(
            "owner_dm",
            "exp-dia",
            "text",
            "txt_sibling",
            "r1",
            "independent_note",
            140.0,
            "owner_private",
        ),
    ]
    edges = [
        ExperienceEdge(
            "exp-dia",
            "img_root",
            "r1",
            "derived_from",
            "desk_branch",
            "r1",
            "p1",
            "owner_dm",
            "owner_private",
        ),
        ExperienceEdge(
            "exp-dia",
            "img_root",
            "r1",
            "derived_from",
            "diary_branch",
            "r1",
            "p2",
            "owner_dm",
            "owner_private",
        ),
        ExperienceEdge(
            "exp-dia",
            "desk_branch",
            "r1",
            "derived_from",
            "mri_join",
            "r1",
            "p3",
            "owner_dm",
            "owner_private",
        ),
    ]

    # Double rebuild idempotency (#76)
    g1 = ExperienceGraph.rebuild(
        members=members, edges=edges, revoked_source_ids=("img_root",)
    )
    g2 = ExperienceGraph.rebuild(
        members=list(reversed(members)),
        edges=list(reversed(edges)),
        revoked_source_ids=("img_root",),
    )

    s1 = g1.query_experience("exp-dia", scope)
    s2 = g2.query_experience("exp-dia", scope)
    assert [m.source_key for m in s1.members] == ["txt_sibling"]
    assert [m.source_key for m in s2.members] == ["txt_sibling"]
    assert s1.edges == ()
    assert s2.edges == ()


@pytest.mark.asyncio
async def test_two_hop_desk_transitive_revocation(tmp_path: Path, monkeypatch):
    """Real multi-hop chain in desk_mri_api: note_root (dismissed) <- hop1 <- hop2 (no direct ref to note_root).
    Querying hop2 MUST return 403 ancestor_source_revoked via ExperienceGraph transitive closure."""
    from tests.iris_stage2.test_detail_contract import make_real_page_api

    page_api, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        st1, d1 = await call_real_page(
            page_api.page_desk_drop,
            body={
                "kind": "note",
                "text": "ROOT_NOTE_SECRET",
                "experience_key": "exp-2hop",
            },
        )
        assert st1 in (200, 201)
        root_id = str(d1["item"]["id"])
        hop1_id = "111111112222222233333333"
        hop2_id = "444444445555555566666666"
        _, _, cache = page_api._hub_paths()
        hub_data = cache.load()
        owner_scope = hub_data["items"][0].get("owner_scope") or ""
        card_persona = hub_data["items"][0].get("persona_id") or "default"
        hub_data["items"].extend(
            [
                {
                    "id": hop1_id,
                    "kind": "cat_reply",
                    "persona_id": card_persona,
                    "owner_scope": owner_scope,
                    "created_at": time.time() - 20,
                    "payload": {
                        "reply_to": root_id,
                        "experience_key": "exp-2hop",
                        "text": "HOP1_REPLY",
                        "reply_source": "llm",
                    },
                },
                {
                    "id": hop2_id,
                    "kind": "cat_reply",
                    "persona_id": card_persona,
                    "owner_scope": owner_scope,
                    "created_at": time.time() - 10,
                    "payload": {
                        # Notice: ONLY references hop1_id, NOT root_id!
                        "reply_to": hop1_id,
                        "experience_key": "exp-2hop",
                        "text": "HOP2_DERIVED",
                        "reply_source": "llm",
                    },
                },
            ]
        )
        cache.save(hub_data)

        # Before revocation, hop2 is matched and visible (200)
        st_pre, pre_body = await call_real_page(
            page_api.page_experience_detail,
            query={"item_id": hop2_id, "scope": "owner_private"},
        )
        assert st_pre == 200
        assert pre_body.get("match_state") == "matched"

        # Dismiss ONLY root_id -> hop2 MUST be transitively blocked with 403 ancestor_source_revoked
        st_dis, _ = await call_real_page(
            page_api.page_desk_item_action,
            body={"id": root_id, "action": "dismiss"},
        )
        assert st_dis == 200

        st_post, body_post = await call_real_page(
            page_api.page_experience_detail,
            query={"item_id": hop2_id, "scope": "owner_private"},
        )
        assert st_post == 403
        assert body_post.get("revoked") is True
        assert body_post.get("error") == "ancestor_source_revoked"
        assert "HOP2_DERIVED" not in json.dumps(body_post, ensure_ascii=False)
    finally:
        await soul.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["desk_first", "diary_first", "offline_diary_recovery"])
async def test_diamond_revocation_across_desk_diary_mri_all_orders(
    tmp_path: Path, monkeypatch, order: str
):
    """#31/#76/#98: Real multi-source diamond revocation across QQ image + desk card +
    diary + MRI snapshot + independent valid text sibling across all 3 update orders,
    with independent SQL/hash double-rebuild idempotency verification."""
    import hashlib
    import sqlite3
    from contextlib import closing
    from datetime import UTC, datetime

    from astrbot.core.companion.diary import (
        build_vitality_day_context,
        read_panel_diaries,
    )
    from astrbot.core.companion.soul.sleep_memory import scope_domain_hash
    from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
    from astrbot.core.db.po import SourceHead
    from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot

    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    scheduler = OfflineOneBot(tmp_path).attach(companion, time.time, sharing=False)
    day_str = "2030-06-15"
    sib_day = "2030-06-14"
    day_start = datetime(2030, 6, 15, 0, 0, tzinfo=UTC).timestamp()
    day_end = day_start + 86400
    now = day_start + 14 * 3600
    companion.context.get_config = lambda umo=None: {"timezone": "UTC"}
    monkeypatch.setattr(
        desk_mri_api,
        "_clock",
        lambda: {
            "tod": "day",
            "local_time": "14:00",
            "timezone": "UTC",
            "timestamp": now,
        },
    )
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    plugin = SimpleNamespace(
        context=companion.context,
        services=SimpleNamespace(hooks=hooks),
    )
    page = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(page, "_life_overview", AsyncMock(return_value={"entries": []}))

    try:
        # 1) Seed real QQ owner image source (root) + independent valid text sibling
        ev_img = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_img_root",
            sender_id=OWNER_ID,
            text="蓝图原稿图片 DIAMOND_ROOT_IMG_SECRET",
        )
        await seed_real_source(
            db,
            sources,
            ev_img,
            "m_img_root",
            sender_id=OWNER_ID,
            text="蓝图原稿图片 DIAMOND_ROOT_IMG_SECRET",
            assets=[{"kind": "image", "position": 1}],
            occurred_at=now - 3600,
        )
        img_read = await sources.read(ev_img, "m_img_root")
        assert img_read["state"] == "available"
        img_rev = img_read["revision"]

        ev_sib = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_txt_sib",
            sender_id=OWNER_ID,
            text="独立晴天记录 INDEPENDENT_TEXT_SIBLING_OK",
        )
        await seed_real_source(
            db,
            sources,
            ev_sib,
            "m_txt_sib",
            sender_id=OWNER_ID,
            text="独立晴天记录 INDEPENDENT_TEXT_SIBLING_OK",
            occurred_at=day_start - 3600,
        )

        # Remember both into CompanionHead so REM dreams & sleep digests cite real entry IDs
        p_img = await companion.prepare(ev_img)
        [mem_img] = await companion.remember(
            ev_img,
            p_img,
            [
                {
                    "type": "fact",
                    "key": "diamond_img_mem",
                    "content": "主人发来蓝图原稿 DIAMOND_ROOT_IMG_SECRET",
                    "source_ids": ["m_img_root"],
                }
            ],
            automatic=False,
        )
        p_sib = await companion.prepare(ev_sib)
        [mem_sib] = await companion.remember(
            ev_sib,
            p_sib,
            [
                {
                    "type": "fact",
                    "key": "independent_sib_mem",
                    "content": "独立晴天记录 INDEPENDENT_TEXT_SIBLING_OK",
                    "source_ids": ["m_txt_sib"],
                }
            ],
            automatic=False,
        )
        mem_img_id = mem_img["memory_id"]
        mem_sib_id = mem_sib["memory_id"]

        # Author independent valid sibling diary on sib_day citing ONLY m_txt_sib
        await companion.write_diary(
            ev_sib,
            p_sib,
            [
                {
                    "key": "sib-diary",
                    "operation": "write",
                    "day": sib_day,
                    "title": "独立晴天日记",
                    "content": "独立晴天记录 INDEPENDENT_DIARY_SIBLING_OK",
                    "source_ids": ["m_txt_sib"],
                }
            ],
        )

        # 2) Drop real desk note referencing m_img_root + independent desk sibling
        st_drop, drop_img = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "蓝图原稿便签",
                "text": "关于蓝图原稿 DIAMOND_DESK_BRANCH_SECRET",
                "experience_key": "exp-diamond-e2e",
                "source_refs": [
                    {
                        "namespace": "qq",
                        "source_id": "m_img_root",
                        "revision": img_rev,
                        "part_index": 1,
                        "role": "origin",
                    }
                ],
            },
        )
        assert st_drop in (200, 201) and drop_img["ok"] is True
        desk_img_id = drop_img["item"]["id"]
        assert drop_img["item"]["source_refs"][0]["source_id"] == "m_img_root"

        st_sib_drop, drop_sib = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "独立纸条",
                "text": "独立便签内容 INDEPENDENT_DESK_SIBLING_OK",
                "experience_key": "exp-sibling-e2e",
            },
        )
        assert st_sib_drop in (200, 201) and drop_sib["ok"] is True
        desk_sib_id = drop_sib["item"]["id"]

        # Align desk_note life_facts occurred_at_utc inside [day_start, day_end)
        # (page_desk_drop uses wall time; test uses deterministic day_str)
        with closing(sqlite3.connect(soul.store.db_path)) as conn, conn:
            conn.execute(
                "UPDATE life_facts SET occurred_at_utc=? WHERE event_id=?",
                (now - 600, f"desk_note:{desk_img_id}"),
            )
            conn.execute(
                "UPDATE life_facts SET occurred_at_utc=? WHERE event_id=?",
                (now - 500, f"desk_note:{desk_sib_id}"),
            )
            count_before = conn.execute(
                "SELECT count(*) FROM life_facts WHERE persona_id=? AND event_id=?",
                (PERSONA, f"desk_note:{desk_img_id}"),
            ).fetchone()[0]
            assert count_before == 1

        # 3) Seed real REM dreams + sleep digest in SoulStateStore (exact production schema)
        domain = companion.domain(ev_img)
        dom_hash = scope_domain_hash(domain)
        digest_atmo = {
            "_deps": {
                "domain": domain,
                "memory_ids": [mem_img_id],
                "memory_refs": [{"message_id": "m_img_root", "revision": img_rev}],
            }
        }

        def _seed_soul_rows(conn):
            conn.execute(
                "INSERT INTO dream_cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"rem:{dom_hash}:diamond",
                    PERSONA,
                    day_str,
                    "DIAMOND_DREAM_SECRET",
                    "梦见蓝图原稿的星光",
                    json.dumps(["星光"], ensure_ascii=False),
                    json.dumps([mem_img_id]),
                    json.dumps([]),
                    "",
                    0,
                    0,
                    "owner_private",
                    now - 100,
                    now + 7 * 86400,
                ),
            )
            conn.execute(
                "INSERT INTO dream_cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"rem:{dom_hash}:sibling",
                    PERSONA,
                    day_str,
                    "INDEPENDENT_DREAM_OK",
                    "梦见独立晴天的风铃",
                    json.dumps(["晴天"], ensure_ascii=False),
                    json.dumps([mem_sib_id]),
                    json.dumps([]),
                    "",
                    0,
                    0,
                    "owner_private",
                    now - 200,
                    now + 7 * 86400,
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO sleep_digests VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    PERSONA,
                    dom_hash,
                    "owner_private",
                    "蓝图睡眠摘要 DIAMOND_DIGEST_SECRET",
                    hashlib.sha256(b"diamond-digest").hexdigest(),
                    1,
                    json.dumps(digest_atmo, ensure_ascii=False),
                    now - 50,
                    now + 7 * 86400,
                ),
            )

        await soul.store.run(_seed_soul_rows)

        async def _write_diamond_vitality_diary():
            async with db.get_db() as session:
                day_ctx = await build_vitality_day_context(
                    PERSONA,
                    day_start,
                    day_end,
                    event_store=VitalityEventStore(soul.store.db_path),
                    soul_store=soul.store,
                    session=session,
                    domain=domain,
                    authority=companion,
                    event=ev_img,
                )
            assert any(f.event_id == f"desk_note:{desk_img_id}" for f in day_ctx["facts"])
            assert day_ctx["vitality_source_refs"]
            res = await companion.journal.write_quiet_day_diary(
                ev_img,
                {"day": day_str, "domain": domain, **day_ctx},
                generate=AsyncMock(
                    return_value={
                        "title": "蓝图日记",
                        "content": "写下蓝图便签 DIAMOND_DIARY_SECRET",
                    }
                ),
            )
            assert res["state"] == "completed"

        async def _revoke_qq_root():
            async with db.get_db() as session:
                head = await session.get(SourceHead, (sources._scope(ev_img), "m_img_root"))
                assert head is not None and head.allowed
                head.allowed = False
                await session.commit()

        async def _dismiss_desk_branch():
            st_dis, _ = await call_real_page(
                page.page_desk_item_action,
                body={"id": desk_img_id, "action": "dismiss"},
            )
            assert st_dis == 200

        # 4) Execute each of the 3 update orders
        if order == "desk_first":
            await _write_diamond_vitality_diary()
            # Pre-check: diamond diary, desk detail, and MRI snapshot are visible
            assert len(await companion.read_diary(ev_img, day=day_str)) == 1
            st_mri_pre, mri_pre = await call_real_page(page.page_mri_snapshot)
            assert st_mri_pre == 200
            assert "DIAMOND_DREAM_SECRET" in json.dumps(mri_pre, ensure_ascii=False)
            assert "DIAMOND_DIGEST_SECRET" in json.dumps(mri_pre, ensure_ascii=False)

            # Dismiss desk FIRST -> life_facts deleted, vitality_diary immediately blocked
            await _dismiss_desk_branch()
            with closing(sqlite3.connect(soul.store.db_path)) as conn:
                rem_rows = conn.execute(
                    "SELECT count(*) FROM life_facts WHERE persona_id=? AND (source_ref=? OR event_id=?)",
                    (PERSONA, desk_img_id, f"desk_note:{desk_img_id}"),
                ).fetchone()[0]
                assert rem_rows == 0
            assert await companion.read_diary(ev_img, day=day_str) == []
            panel_mid = await read_panel_diaries(db)
            assert all(d["date"] != day_str for d in panel_mid["diaries"])
            assert any(d["date"] == sib_day for d in panel_mid["diaries"])

            # Then revoke QQ root -> MRI drops diamond dream & digest while keeping sibling
            await _revoke_qq_root()

        elif order == "diary_first":
            await _write_diamond_vitality_diary()
            assert len(await companion.read_diary(ev_img, day=day_str)) == 1

            # Revoke QQ root FIRST (before touching desk_hub.json!)
            await _revoke_qq_root()
            # Diary, desk detail, and MRI MUST immediately block diamond branch
            assert await companion.read_diary(ev_img, day=day_str) == []
            panel_mid = await read_panel_diaries(db)
            assert all(d["date"] != day_str for d in panel_mid["diaries"])
            assert any(d["date"] == sib_day for d in panel_mid["diaries"])

            st_det_mid, det_mid = await call_real_page(
                page.page_experience_detail, query={"item_id": desk_img_id}
            )
            assert st_det_mid == 403 and det_mid.get("revoked") is True
            assert "DIAMOND_DESK_BRANCH_SECRET" not in json.dumps(det_mid, ensure_ascii=False)

            st_mri_mid, mri_mid = await call_real_page(page.page_mri_snapshot)
            assert st_mri_mid == 200
            mri_mid_txt = json.dumps(mri_mid, ensure_ascii=False)
            assert "DIAMOND_DREAM_SECRET" not in mri_mid_txt
            assert "DIAMOND_DIGEST_SECRET" not in mri_mid_txt
            assert "INDEPENDENT_DREAM_OK" in mri_mid_txt

            # Now dismiss desk card cleanly as well
            await _dismiss_desk_branch()

        else:  # offline_diary_recovery
            # Revoke desk + QQ root BEFORE diary consolidation runs
            await _dismiss_desk_branch()
            await _revoke_qq_root()
            # Simulate a crash leaving a stale life_facts row behind while desk_hub.json has revoked_ids
            VitalityEventStore(soul.store.db_path).record_fact(
                LifeFact(
                    f"desk_note:{desk_img_id}",
                    PERSONA,
                    now - 600,
                    "desk_note",
                    desk_img_id,
                    "收到主人便签《蓝图原稿便签》",
                )
            )
            async with db.get_db() as session:
                recovered_ctx = await build_vitality_day_context(
                    PERSONA,
                    day_start,
                    day_end,
                    event_store=VitalityEventStore(soul.store.db_path),
                    soul_store=soul.store,
                    session=session,
                    domain=domain,
                    authority=companion,
                    event=ev_img,
                )
            assert all(f.source_ref != desk_img_id for f in recovered_ctx["facts"])
            assert any(f.source_ref == desk_sib_id for f in recovered_ctx["facts"])
            assert "蓝图原稿" not in recovered_ctx["rendered"]
            assert "DIAMOND_DREAM_SECRET" not in recovered_ctx["rendered"]
            assert "INDEPENDENT_DREAM_OK" in recovered_ctx["rendered"]

        # 5) Final cross-surface assertions & double-rebuild idempotency (#76)
        assert await companion.read_diary(ev_img, day=day_str) == []
        sib_diaries = await companion.read_diary(ev_sib, day=sib_day)
        assert len(sib_diaries) == 1
        assert "INDEPENDENT_DIARY_SIBLING_OK" in sib_diaries[0]["content"]

        st_det_img, det_img = await call_real_page(
            page.page_experience_detail, query={"item_id": desk_img_id}
        )
        assert st_det_img == 403 and det_img.get("revoked") is True
        st_det_sib, det_sib = await call_real_page(
            page.page_experience_detail, query={"item_id": desk_sib_id}
        )
        assert st_det_sib == 200 and "INDEPENDENT_DESK_SIBLING_OK" in json.dumps(
            det_sib, ensure_ascii=False
        )

        # Double-rebuild idempotency via independent SHA-256 hashes
        def _canonical_mri_hash(snap: dict) -> str:
            nodes = sorted(
                (n.get("id"), n.get("kind"), n.get("label"), n.get("snippet"))
                for n in snap.get("nodes", ())
            )
            return hashlib.sha256(
                json.dumps(nodes, ensure_ascii=False).encode("utf-8")
            ).hexdigest()

        st_m1, mri_1 = await call_real_page(page.page_mri_snapshot)
        st_m2, mri_2 = await call_real_page(page.page_mri_snapshot)
        assert st_m1 == 200 and st_m2 == 200
        mri_txt = json.dumps(mri_1, ensure_ascii=False)
        assert "DIAMOND_DREAM_SECRET" not in mri_txt
        assert "DIAMOND_DIGEST_SECRET" not in mri_txt
        assert "INDEPENDENT_DREAM_OK" in mri_txt
        assert _canonical_mri_hash(mri_1) == _canonical_mri_hash(mri_2)

        p1 = await read_panel_diaries(db)
        p2 = await read_panel_diaries(db)
        h_p1 = hashlib.sha256(
            json.dumps(p1, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        h_p2 = hashlib.sha256(
            json.dumps(p2, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        assert h_p1 == h_p2
        assert all(d["date"] != day_str for d in p1["diaries"])
        assert any(d["date"] == sib_day for d in p1["diaries"])

        # Independent SQL verification on SourceHead authority
        async with db.get_db() as session:
            root_head = await session.get(SourceHead, (sources._scope(ev_img), "m_img_root"))
            sib_head = await session.get(SourceHead, (sources._scope(ev_sib), "m_txt_sib"))
            assert root_head is not None and not root_head.allowed
            assert sib_head is not None and sib_head.allowed
    finally:
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
