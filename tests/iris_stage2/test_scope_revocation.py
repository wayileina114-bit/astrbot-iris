"""R1 / D03 + D04 (backend): Scope projection isolation and server-side revocation enforcement."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from astrbot.core.companion.soul.mood_physics import MoodVector
from astrbot.core.companion.soul.obsession_arcs import ObsessionEngine
from tests.iris_stage2.test_detail_contract import (
    NOW,
    PERSONA,
    call_real_page,
    make_real_page_api,
)


@pytest.mark.asyncio
async def test_public_details_exclude_owner_music_and_unscoped_journals(
    tmp_path, monkeypatch
):
    from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore

    page, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        events = VitalityEventStore(soul.store.db_path)
        for kind in ("music_played", "life_activity", "drawing_done"):
            events.record_fact(
                LifeFact(
                    "fact-" + kind, PERSONA, NOW, kind, "art-ref", "片段LABEL_" + kind
                )
            )
        status, owner = await call_real_page(
            page.page_experience_detail, query={"item_id": "art-ref"}
        )
        assert status == 200 and "LABEL_music_played" in str(owner)
        assert "LABEL_life_activity" in str(owner)
        status, public = await call_real_page(
            page.page_experience_detail,
            query={"item_id": "art-ref", "scope": "public_life"},
        )
        assert status == 200 and "LABEL_drawing_done" in str(public)
        assert "LABEL_music_played" not in str(public)
        assert "LABEL_life_activity" not in str(public)
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_public_projection_excludes_private_descendants(
    tmp_path: Path, monkeypatch
):
    """D03: Calling scope=public_life with public item p1 and same-titled private note n1 MUST NOT leak n1,
    private dreams, private capsules, private inbox counts, or private mood timestamps."""
    page, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        obs = ObsessionEngine(soul.store)
        p1 = await obs.on_project_start(
            persona_id=PERSONA,
            topic="Lakeside Sketch",
            now_ts=NOW - 3600,
            scope_tag="public_life",
            initial_note="Public watercolor study",
        )
        p1_id = p1["arc_id"]

        await obs.on_project_start(
            persona_id=PERSONA,
            topic="PRIVATE_ARC_SECRET",
            now_ts=NOW - 1200,
            scope_tag="owner_private",
            initial_note="Owner private obsession",
        )

        # Seed owner-private mood state with distinctive recent timestamp
        mood1 = MoodVector(
            energy=0.77, warmth=0.81, curiosity=0.62, pout_level=0.1
        ).to_dict()
        mood1.update(
            {
                "persona_id": PERSONA,
                "owner_fatigue_est": 0.2,
                "restraint_mode": "normal",
                "last_updated_ts": NOW - 12,
                "last_owner_msg_ts": NOW - 12,
                "scope_tag": "owner_private",
            }
        )
        await soul.store.save_mood_state(mood1)
        # Seed owner-private dream card directly via store.run
        await soul.store.run(
            lambda conn: conn.execute(
                "INSERT INTO dream_cards (dream_id, persona_id, day_key, title, narrative, "
                "atmosphere_tags_json, source_memory_ids_json, aesthetic_tags_json, art_sha256, "
                "shared_in_dm, scope_tag, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "dream-priv-1",
                    PERSONA,
                    "2026-12-16",
                    "PRIVATE_DREAM_TITLE",
                    "PRIVATE_DREAM_BODY",
                    '["quiet"]',
                    "[]",
                    "[]",
                    "",
                    0,
                    "owner_private",
                    NOW - 50,
                    NOW + 86400,
                ),
            )
        )
        # Seed owner-private desk note n1 with SAME title as public p1
        st_drop, r_drop = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "Lakeside Sketch",
                "text": "PRIVATE_NOTE_N1_BODY_V1",
            },
        )
        assert st_drop in (200, 201)
        n1_id = r_drop["item"]["id"]

        # Owner private scope CAN read n1
        st_owner, owner_res = await call_real_page(
            page.page_experience_detail,
            query={"item_id": n1_id, "scope": "owner_private"},
        )
        assert st_owner == 200 and owner_res["ok"] is True
        assert [v["id"] for v in owner_res["versions"]] == [n1_id]

        # Public scope querying p1 MUST return p1 and ZERO private data
        st_pub1, pub1 = await call_real_page(
            page.page_experience_detail,
            query={"item_id": p1_id, "scope": "public_life"},
        )
        assert st_pub1 == 200 and pub1["ok"] is True
        assert any(arc["arc_id"] == p1_id for arc in pub1["exhibition"])
        pub1_dump = json.dumps(pub1, ensure_ascii=False)
        for forbidden in (
            "PRIVATE_NOTE_N1_BODY_V1",
            n1_id,
            "PRIVATE_ARC_SECRET",
            "PRIVATE_DREAM_TITLE",
            "PRIVATE_DREAM_BODY",
        ):
            assert forbidden not in pub1_dump
        assert pub1["versions"] == []
        assert pub1["dreams"] == []
        assert pub1["capsules"] == []
        assert pub1["timeline"]["current_state"]["unread_inbox"] == 0
        assert pub1["timeline"]["current_state"]["replied_inbox"] == 0

        # Mutate private state: add another private note n2 + update private mood timestamp
        await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "Lakeside Sketch",
                "text": "PRIVATE_NOTE_N2_EXTRA",
            },
        )
        mood2 = MoodVector(
            energy=0.11, warmth=0.22, curiosity=0.33, pout_level=0.9
        ).to_dict()
        mood2.update(
            {
                "persona_id": PERSONA,
                "owner_fatigue_est": 0.8,
                "restraint_mode": "sleepy_cozy",
                "last_updated_ts": NOW - 1,
                "last_owner_msg_ts": NOW - 1,
                "scope_tag": "owner_private",
            }
        )
        await soul.store.save_mood_state(mood2)

        # Public scope result for p1 MUST remain byte-identical despite private mutations!
        st_pub2, pub2 = await call_real_page(
            page.page_experience_detail,
            query={"item_id": p1_id, "scope": "public_life"},
        )
        assert st_pub2 == 200
        assert pub2 == pub1

        # Requesting private note n1 directly under public_life MUST NOT reveal its existence or content
        st_priv_via_pub, priv_via_pub = await call_real_page(
            page.page_experience_detail,
            query={"item_id": n1_id, "scope": "public_life"},
        )
        assert st_priv_via_pub == 200
        assert priv_via_pub["versions"] == []
        assert priv_via_pub["match_state"] == "not_found"
        assert "PRIVATE_NOTE_N1" not in json.dumps(priv_via_pub, ensure_ascii=False)

        # Unknown scope MUST fail closed with 403, NEVER default to owner_private
        st_bad_scope, bad_scope = await call_real_page(
            page.page_experience_detail,
            query={"item_id": n1_id, "scope": "admin_escalation"},
        )
        assert st_bad_scope == 403
        assert bad_scope.get("ok") is False
        assert bad_scope.get("state") == "forbidden"
        assert "PRIVATE_NOTE_N1" not in json.dumps(bad_scope, ensure_ascii=False)
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_dismissed_note_returns_revoked_not_ok_empty(tmp_path: Path, monkeypatch):
    """D04 (backend): Dismissing note n1 MUST mark it revoked so detail queries return 403 revoked."""
    page, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        st1, r1 = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "To Be Revoked",
                "text": "SENSITIVE_BEFORE_REVOKE",
            },
        )
        assert st1 in (200, 201)
        n1_id = r1["item"]["id"]

        st_dis, r_dis = await call_real_page(
            page.page_desk_item_action,
            body={"id": n1_id, "action": "dismiss"},
        )
        assert st_dis == 200 and r_dis.get("ok") is True

        st_after, res_after = await call_real_page(
            page.page_experience_detail,
            query={"item_id": n1_id},
        )
        assert st_after == 403
        assert res_after.get("ok") is False
        assert res_after.get("revoked") is True
        assert res_after.get("state") == "revoked"
        assert "SENSITIVE_BEFORE_REVOKE" not in json.dumps(
            res_after, ensure_ascii=False
        )
    finally:
        await soul.close()
