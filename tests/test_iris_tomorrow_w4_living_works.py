"""Project Iris W4 Work Package G+H+J regression tests (Ch.04 Living Continuity & Works).

Covers test matrix #32, #33, #34, #35, #36, #37, #55, #56, #57, #82, #85, #95, #96
plus Ch.04.4 ObsessionEngine.list_exhibition_items and Ch.04.2/04.12 page_experience_detail.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from starlette.requests import Request

from astrbot.core.companion import diary, life
from astrbot.core.companion.experience_links import (
    ExperienceEdge,
    ExperienceGraph,
    ExperienceMember,
)
from astrbot.core.companion.soul.mood_physics import MoodVector
from astrbot.core.companion.soul.obsession_arcs import ObsessionEngine
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.sleep_memory import SleepMemoryEngine
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import (
    Impulse,
    LifeFact,
    VitalityEventStore,
)
from astrbot.core.companion.turn_view import (
    ActivityView,
    TurnScope,
    reconcile_effect_receipt,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.dashboard.api.plugins import PluginRequest, bind_request_context
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.desk_capsules import DeskCapsuleService
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

PERSONA = "iris-w4-cat"
NOW = datetime.now(timezone.utc).replace(hour=14, minute=0, second=0, microsecond=0).timestamp()


def _make_scope(
    *,
    domain: str,
    actor: str,
    viewer_kind: str,
    owner_verified: bool,
    persona: str = PERSONA,
    turn_id: str = "t1",
) -> TurnScope:
    return TurnScope(
        instance="inst-w4",
        platform="aiocqhttp",
        self_account="bot-w4",
        resolved_persona=persona,
        persona_resolution_source="resolve_soul_persona_id",
        domain=domain,
        session=domain,
        actor=actor,
        viewer_kind=viewer_kind,  # type: ignore[arg-type]
        owner_verified=owner_verified,
        auth_generation=1,
        local_zone="Asia/Shanghai",
        turn_id=turn_id,
    )


@pytest_asyncio.fixture
async def soul(tmp_path):
    service = SoulService(store=SoulStateStore(tmp_path / "soul_w4.db"))
    try:
        yield service
    finally:
        await service.close()


@pytest.fixture
def page(tmp_path, monkeypatch, soul):
    monkeypatch.setattr(
        desk_mri_api,
        "_clock",
        lambda: {"tod": "day", "local_time": "14:00", "timezone": "UTC", "timestamp": NOW},
    )
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    companion = SimpleNamespace(persona_id=PERSONA, telemetry=None)
    hooks = SimpleNamespace(active=True)
    plugin = SimpleNamespace(
        context=SimpleNamespace(companion=companion, companion_soul=soul, companion_hooks=hooks),
        services=SimpleNamespace(hooks=hooks),
    )
    api = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(api, "_life_overview", AsyncMock(return_value={"entries": []}))
    return api


async def call_page(handler, body=None, *, query: dict[str, str] | None = None, username: str | None = "owner"):
    qs = urlencode(query or {}).encode("utf-8")
    scope = {
        "type": "http",
        "method": "GET" if body is None else "POST",
        "path": "/test",
        "query_string": qs,
        "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
    }
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    receive = AsyncMock(return_value={"type": "http.request", "body": raw, "more_body": False})
    req = PluginRequest(Request(scope, receive), username=username, plugin_name="cat_companion")
    with bind_request_context(req):
        response = await handler()
    return response.status_code, json.loads(response.body)


def _owner_scope_for(page, username: str = "owner") -> str:
    scope = {"type": "http", "method": "GET", "path": "/test", "query_string": b"", "headers": []}
    req = PluginRequest(Request(scope), username=username, plugin_name="cat_companion")
    with bind_request_context(req):
        return page._desk_owner_scope()


def _sqlite_snapshot(db_path: Path) -> tuple[list[str], int]:
    with closing(sqlite3.connect(db_path)) as conn:
        dump = list(conn.iterdump())
        version = conn.execute("PRAGMA data_version").fetchone()[0]
    return dump, version


# ---------------------------------------------------------------------------
# Ch.04.4: ObsessionEngine.list_exhibition_items (read-only, honest, firewalled)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ch04_4_exhibition_items_honest_readonly_and_scope_firewalled(tmp_path):
    db_path = tmp_path / "exhibition_soul.db"
    store = SoulStateStore(db_path)
    engine = ObsessionEngine(store)
    try:
        # 1. Empty / missing DB returns [] without creating DB file or synthesizing fake items.
        assert await engine.list_exhibition_items(PERSONA, now_ts=NOW) == []
        assert not db_path.exists()

        # 2. Create real public active, public completed, owner_private, abandoned, and bare arcs.
        pub_active = await engine.on_project_start(
            persona_id=PERSONA,
            topic="水彩云层练习",
            now_ts=NOW - 3600,
            scope_tag="public_life",
            initial_note="试了湿画法晕染",
            artifact_sha256="a" * 64,
        )
        pub_done = await engine.on_project_start(
            persona_id=PERSONA,
            topic="木刻书签",
            now_ts=NOW - 7200,
            scope_tag="public_life",
            initial_note="刻好第一版轮廓",
        )
        await engine.on_milestone(
            persona_id=PERSONA,
            arc_id=pub_done["arc_id"],
            stage="completed",
            note="印出成品并晾干",
            now_ts=NOW - 1800,
        )
        priv_arc = await engine.on_project_start(
            persona_id=PERSONA,
            topic="私密手账整理",
            now_ts=NOW - 1200,
            scope_tag="owner_private",
            initial_note="只在主人私聊里提过",
        )

        # Insert an evidence-less bare arc and an abandoned arc directly to test strict filtering.
        def seed_extra(conn):
            conn.execute(
                "INSERT INTO obsession_arcs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "arc:bare", PERSONA, "空白占位", "discovery", 0.5,
                    "[]", "[]", "start:bare", "public_life",
                    NOW - 600, NOW - 600, NOW + 86400,
                ),
            )
            conn.execute(
                "INSERT INTO obsession_arcs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "arc:abandoned", PERSONA, "已放弃草图", "abandoned", 0.2,
                    json.dumps(["旧记录"], ensure_ascii=False), "[]", "end:ab", "public_life",
                    NOW - 500, NOW - 500, NOW + 86400,
                ),
            )

        await store.run(seed_extra)

        dump_before, ver_before = _sqlite_snapshot(db_path)

        # 3. Public exhibition excludes owner_private, bare, and abandoned arcs; includes active+completed.
        public_items = await engine.list_exhibition_items(
            PERSONA, include_owner_private=False, now_ts=NOW
        )
        public_ids = {item["arc_id"] for item in public_items}
        assert public_ids == {pub_active["arc_id"], pub_done["arc_id"]}
        assert priv_arc["arc_id"] not in public_ids
        assert "arc:bare" not in public_ids
        assert "arc:abandoned" not in public_ids

        # 4. Owner-private exhibition includes owner_private + public_life, still excludes bare/abandoned.
        owner_items = await engine.list_exhibition_items(
            PERSONA, include_owner_private=True, now_ts=NOW
        )
        assert {item["arc_id"] for item in owner_items} == {
            pub_active["arc_id"], pub_done["arc_id"], priv_arc["arc_id"],
        }

        # 5. Polling 20 times never boosts intensity or mutates SQLite.
        initial_intensities = {it["arc_id"]: it["intensity"] for it in owner_items}
        for _ in range(20):
            polled = await engine.list_exhibition_items(
                PERSONA, include_owner_private=True, now_ts=NOW
            )
            assert {it["arc_id"]: it["intensity"] for it in polled} == initial_intensities
        assert _sqlite_snapshot(db_path) == (dump_before, ver_before)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Matrix #32: Same owner event arriving via 3 paths applies mood effect once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_32_same_owner_event_across_three_paths_applies_mood_once(soul):
    base = MoodVector(
        warmth=0.50, energy=0.50, curiosity=0.50, pout_level=0.20,
        owner_fatigue_est=0.20, last_updated_ts=NOW, last_owner_msg_ts=NOW,
    )
    await soul.store.save_mood_state({"persona_id": PERSONA, **base.to_dict()})

    event_id = "owner-event:shared-cup-001"
    deltas = {"warmth": 0.06, "energy": 0.04, "pout_level": -0.05}

    # Path 1: SoulService vitality event (chat / soul path)
    after_path1 = await soul.apply_vitality_event(
        PERSONA, event_id, "desk_note", deltas, now_ts=NOW + 1
    )
    assert after_path1["warmth"] > base.warmth
    history_after_1 = await soul.store.get_mood_history(PERSONA)
    assert len(history_after_1) == 2

    # Path 2: Desk ritual mood physics path (same event_id)
    after_path2 = await soul.store.run(
        lambda conn: desk_mri_api.DeskRitualMoodPhysics.apply_vitality_deltas(
            soul.store, conn, PERSONA, deltas, event_id=event_id, now_ts=NOW + 2
        )
    )
    assert after_path2["warmth"] == pytest.approx(after_path1["warmth"])
    assert after_path2["energy"] == pytest.approx(after_path1["energy"])

    # Path 3: Background / life vitality event path (same event_id)
    after_path3 = await soul.apply_vitality_event(
        PERSONA, event_id, "life_activity", deltas, now_ts=NOW + 3
    )
    assert after_path3 == after_path1
    assert await soul.store.get_mood_history(PERSONA) == history_after_1

    # LifeFact store also deduplicates identical event_id across 3 deliveries.
    events = VitalityEventStore(soul.store.db_path)
    fact = LifeFact(event_id, PERSONA, NOW + 1, "desk_note", "ref-1", "送来一杯热茶")
    assert events.record_fact(fact) is True
    assert events.record_fact(fact) is False
    assert events.record_fact(fact) is False
    assert len(events.list_day_facts(PERSONA, NOW, NOW + 60)) == 1


# ---------------------------------------------------------------------------
# Matrix #33: Public activity vs conflicting private plan never emit 2 locations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_33_public_activity_vs_private_plan_never_emit_two_locations(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "life_m33.db"))
    await database.initialize()
    try:
        t0 = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 6, 15, 10, 30, tzinfo=timezone.utc)
        public_state = {
            "current_activity": "在公园长椅看云",
            "location": "公园长椅",
            "scene_note": "微风吹过树梢",
            "activity_started_at": t0.isoformat(),
        }
        public_stamps = {
            "current_activity": t0.timestamp(),
            "location": t0.timestamp(),
            "scene_note": t0.timestamp(),
        }

        # Commit a newer owner-private location/activity update in CompanionHead/CompanionRevision.
        async with database.get_db() as session:
            life._write(
                session,
                (life._PRIVATE_LIFE_DOMAIN, "life_state", "current"),
                None,
                {
                    "current_activity": "在书房整理画稿",
                    "location": "私人书房",
                    "field_stamps": {
                        "current_activity": t1.timestamp(),
                        "location": t1.timestamp(),
                    },
                },
                t1.timestamp(),
            )
            await session.commit()

        # Public projection MUST retire the superseded public location/activity rather than
        # claiming two simultaneous executed locations, and MUST NOT leak "私人书房".
        async with database.get_db() as session:
            projected = await life._quiet_rest_view(
                session, public_state, None, t1, stamps=public_stamps
            )
        assert projected["location"] == ""
        assert projected["current_activity"] == ""
        assert "私人书房" not in json.dumps(projected, ensure_ascii=False)

        # ActivityView also isolates private plans from group scopes.
        group_scope = _make_scope(
            domain="grp:200", actor="member-1", viewer_kind="group", owner_verified=False
        )
        priv_plan = ActivityView(
            activity_id="plan-priv",
            revision="r1",
            started_at=t1.timestamp(),
            last_evidence_at=t1.timestamp(),
            valid_until=t1.timestamp() + 3600,
            state="planned",
            allowed_public_refs=(),
            owner_only_refs=(("plan_location", "私人书房"),),
        )
        assert priv_plan.project_for(group_scope) is None
    finally:
        await database.engine.dispose()


# ---------------------------------------------------------------------------
# Matrix #34: 6-hour overnight downtime recovery fabricates zero activities
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_34_six_hour_overnight_downtime_fabricates_zero_activities(page, soul):
    before_downtime = datetime(2026, 6, 14, 23, 30, tzinfo=timezone.utc)
    after_downtime = datetime(2026, 6, 15, 6, 0, tzinfo=timezone.utc)  # 6.5 hours later

    stale_state = {
        "current_activity": "泡一杯热牛奶",
        "location": "客厅",
        "scene_note": "灯光很暗",
        "activity_started_at": before_downtime.isoformat(),
    }
    recovered = life._timed_scene(stale_state, after_downtime)
    # Stale overnight scene must expire cleanly rather than fabricating overnight activities.
    assert recovered["current_activity"] == ""
    assert recovered["scene_note"] == ""
    assert recovered["activity_timing"]["status"] == "needs_update"

    # Zero facts recorded during downtime -> list_day_facts & exhibition & experience detail stay empty.
    events = VitalityEventStore(soul.store.db_path)
    assert events.list_day_facts(
        PERSONA, before_downtime.timestamp(), after_downtime.timestamp()
    ) == []
    assert await soul.obsessions.list_exhibition_items(
        PERSONA, include_owner_private=True, now_ts=after_downtime.timestamp()
    ) == []
    status, detail = await call_page(
        page.page_experience_detail, query={"item_id": "downtime-probe"}
    )
    assert status == 200 and detail["ok"] is True
    assert detail["match_state"] == "not_found"
    assert detail["versions"] == []
    assert detail["exhibition"] == []
    assert detail["timeline"]["origin"] is None
    assert detail["timeline"]["changes"] == []
    assert detail["state_meta"]["status"] == "unavailable"


# ---------------------------------------------------------------------------
# Matrix #35: Concurrent manual + auto dream on same source -> single dream card
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_35_concurrent_manual_and_auto_dream_produces_single_card(tmp_path):
    db_path = tmp_path / "dream_race.db"
    store = SoulStateStore(db_path)
    engine = SleepMemoryEngine(store)
    records = [{"memory_id": "mem-race-1", "summary": "傍晚散步时看见雨后彩虹", "scope_tag": "owner_private"}]
    domain = '["aiocqhttp","qq","100","iris-w4-cat","FriendMessage","200"]'

    gen_calls = 0
    gen_entered = asyncio.Event()

    async def slow_generator(_payload):
        nonlocal gen_calls
        gen_calls += 1
        gen_entered.set()
        await asyncio.sleep(0.05)
        return {
            "title": "雨后玻璃彩虹",
            "narrative": "我在梦里沿着雨后的安静小路慢慢往前走，积水里映出一道柔和的玻璃彩虹光影，微风轻轻拂过耳尖，整条街都静悄悄的，连脚步声也跟着放轻了，像是把晚风收进了口袋里。",
            "atmosphere_tags": ["雨后", "安静"],
        }

    try:
        # 1. Race manual dream_now and automatic maybe_run_sleep_cycle concurrently on same engine.
        manual_res, auto_res = await asyncio.gather(
            engine.dream_now(
                persona_id=PERSONA, domain=domain, records=records,
                dream_generator=slow_generator, now_ts=NOW,
            ),
            engine.maybe_run_sleep_cycle(
                persona_id=PERSONA, domain=domain, records=records,
                scope_tag="owner_private", dream_generator=slow_generator, now_ts=NOW + 1,
            ),
        )
        assert manual_res is not None
        assert auto_res["state"] == "built" and auto_res["dream"] is not None
        assert manual_res["dream_id"] == auto_res["dream"]["dream_id"]
        assert gen_calls == 1
        cards = await store.list_dream_cards(PERSONA, now=NOW + 2)
        assert len(cards) == 1

        # 2. Separate engine instance pointing to the SAME SQLite file also settles idempotently.
        other_engine = SleepMemoryEngine(SoulStateStore(db_path))
        try:
            second_manual = await other_engine.dream_now(
                persona_id=PERSONA, domain=domain, records=records,
                dream_generator=slow_generator, now_ts=NOW + 2,
            )
            assert second_manual is not None
            assert second_manual["dream_id"] == manual_res["dream_id"]
            assert len(await store.list_dream_cards(PERSONA, now=NOW + 3)) == 1
        finally:
            other_engine.store.close()
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Matrix #36: What-if sandbox mutates zero mood/memory/diary/share state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_36_whatif_sandbox_mutates_zero_state(page, soul):
    await soul.store.save_mood_state({
        "persona_id": PERSONA,
        "warmth": 0.72, "energy": 0.61, "curiosity": 0.58,
        "pout_level": 0.12, "owner_fatigue_est": 0.25,
        "restraint_mode": "normal", "last_updated_ts": NOW, "last_owner_msg_ts": NOW,
    })
    await soul.obsessions.on_project_start(
        persona_id=PERSONA, topic="胶片摄影", now_ts=NOW, scope_tag="public_life", initial_note="试拍一卷"
    )
    events = VitalityEventStore(soul.store.db_path)
    events.record_fact(LifeFact("f-36", PERSONA, NOW, "drawing_done", "art-36", "画完一张速写"))
    events.enqueue_impulse(Impulse("imp-36", PERSONA, "draw", "想分享速写", NOW), now_ts=NOW)

    _, _, cache = page._hub_paths()
    cache.save({"version": 1, "items": [{"id": "n36", "kind": "note", "payload": {"text": "keep"}}], "ambient": {"enabled": False, "signals": {}}})
    hub_bytes_before = cache.path.read_bytes()
    db_before = _sqlite_snapshot(soul.store.db_path)

    for scope in ("owner_private", "public_group"):
        sim = await soul.whatif_simulate(
            persona_id=PERSONA, scope=scope, message="测试沙盒输入", now_ts=NOW + 10
        )
        assert sim["read_only"] is True
        if scope == "public_group":
            assert sim["firewall"]["decision"] == "public_only"

        status, resp = await call_page(
            page.page_mri_whatif,
            {"nodes": ["mood-now", "memory-self"], "scope": scope, "message": "沙盒测试"},
        )
        assert status == 200 and resp["ok"] is True
        assert resp["read_only"] is True and resp["persisted"] is False

    assert _sqlite_snapshot(soul.store.db_path) == db_before
    assert cache.path.read_bytes() == hub_bytes_before


# ---------------------------------------------------------------------------
# Matrix #37: Dream carries reality_level="dream" & never acts as real evidence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_37_dream_about_trip_carries_dream_reality_and_never_real_evidence(page, soul, tmp_path):
    records = [{"memory_id": "m-trip", "summary": "聊起夏天想去海边看日落", "scope_tag": "owner_private"}]
    trip_dream_payload = {
        "title": "海边列车梦",
        "narrative": "我在梦里搭上通往海边的蓝色小列车，车窗外面全是一闪一闪的柔软浪花和金色晚霞，醒来之后才发现那其实只是昨晚的一场梦，屋里的空气却好像还留着微咸的海风想象。",
        "atmosphere_tags": ["海风", "梦境"],
    }
    cycle = await soul.sleep.maybe_run_sleep_cycle(
        persona_id=PERSONA, records=records, now_ts=NOW,
        dream_generator=AsyncMock(return_value=trip_dream_payload),
    )
    dream = cycle["dream"]
    assert dream is not None
    assert dream["reality_level"] == "dream"
    assert dream["is_dream"] is True

    # Desk, MRI, and experience detail projections all carry explicit dream reality metadata.
    _, desk = await call_page(page.page_desk_state)
    assert desk["dream_cards"][0]["reality_level"] == "dream"
    assert desk["dream_cards"][0]["is_dream"] is True

    _, mri = await call_page(page.page_mri_snapshot)
    assert mri["dream_cards"][0]["reality_level"] == "dream"
    assert mri["dream_cards"][0]["is_dream"] is True

    _, detail = await call_page(page.page_experience_detail, query={"item_id": dream["dream_id"]})
    assert detail["dreams"][0]["reality_level"] == "dream"
    assert detail["dreams"][0]["is_dream"] is True
    assert detail["timeline"]["current_state"]["reality_level"] == "dream"

    # Capsules MUST reject dream_saved as objective real-world evidence.
    caps = DeskCapsuleService(tmp_path / "desk" / "desk_capsules.db")
    cap_status, cap_res = await caps.seal_capsule(
        _owner_scope_for(page),
        PERSONA,
        "req-dream-only",
        eligible_facts=[{
            "source_kind": "life_fact",
            "source_id": f"dream:{dream['dream_id']}",
            "source_local_date": "2026-06-15",
            "fact_kind": "dream_saved",
            "label": "海边列车梦",
        }],
        generate_fn=AsyncMock(return_value="should not run"),
        now_ts=NOW,
    )
    assert cap_status == 200
    assert cap_res["state"] == "unavailable"
    assert cap_res["reason_code"] == "no_eligible_facts"

    # Diary context explicitly labels dreams as non-real ("非现实发生"), never "已完成".
    day_ctx = await diary.build_vitality_day_context(
        PERSONA, NOW - 3600, NOW + 60,
        event_store=VitalityEventStore(soul.store.db_path),
        soul_store=soul.store,
    )
    assert "梦境片段（非现实发生）：海边列车梦" in day_ctx["rendered"]
    assert "已完成：海边列车梦" not in day_ctx["rendered"]


# ---------------------------------------------------------------------------
# Matrix #55: Capsule sealed boundary, revoked source, clock rollback / double-open
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_55_capsule_sealed_boundary_revocation_and_clock_rollback(page, tmp_path):
    _, _, cache = page._hub_paths()
    cap_db = cache.directory / "desk_capsules.db"
    service = DeskCapsuleService(cap_db)
    owner_scope = _owner_scope_for(page)
    secret_body = "SEALED_BODY_TOKEN_DO_NOT_LEAK_55"

    seal_status, sealed = await service.seal_capsule(
        owner_scope,
        PERSONA,
        "req-m55",
        eligible_facts=[{
            "source_kind": "life_fact",
            "source_id": "draw-55",
            "source_local_date": "2026-06-15",
            "fact_kind": "drawing_done",
            "label": "画完一张水彩卡片",
        }],
        generate_fn=AsyncMock(return_value=secret_body),
        now_ts=NOW,
    )
    assert seal_status == 200 and sealed["state"] == "sealed"
    cid = sealed["capsule_id"]

    # Add explicit unlock_at column set in the future to verify unlock_at boundary enforcement.
    with closing(sqlite3.connect(cap_db)) as conn, conn:
        conn.execute("ALTER TABLE desk_time_capsules ADD COLUMN unlock_at REAL")
        conn.execute(
            "UPDATE desk_time_capsules SET unlock_at=? WHERE capsule_id=?",
            (NOW + 7200, cid),
        )

    # 1. Sealed capsule MUST NOT leak body in list_capsules OR page_experience_detail!
    listed = service.list_capsules(owner_scope, PERSONA)
    assert secret_body not in json.dumps(listed, ensure_ascii=False)

    st_sealed, detail_sealed = await call_page(
        page.page_experience_detail, query={"item_id": cid}
    )
    assert st_sealed == 200
    assert secret_body not in json.dumps(detail_sealed, ensure_ascii=False)
    assert detail_sealed["capsules"][0]["state"] == "sealed"
    assert detail_sealed["capsules"][0]["body_hidden"] is True
    assert detail_sealed["capsules"][0]["reflection"] is None

    # 2. Once unlock_at passes, open -> double-open & clock rollback produce zero duplicate open effect.
    with closing(sqlite3.connect(cap_db)) as conn, conn:
        conn.execute("UPDATE desk_time_capsules SET unlock_at=? WHERE capsule_id=?", (NOW - 10, cid))

    first_open = service.open_capsule(owner_scope, PERSONA, cid, now_ts=NOW + 100)
    assert first_open[0] == 200 and first_open[1]["opened_at"] == NOW + 100
    assert first_open[1]["reflection_text"] == secret_body

    # Clock rollback (earlier timestamp) & double-open MUST preserve original opened_at identically.
    rollback_open = service.open_capsule(owner_scope, PERSONA, cid, now_ts=NOW - 3600)
    double_open = service.open_capsule(owner_scope, PERSONA, cid, now_ts=NOW + 900)
    assert rollback_open == first_open
    assert double_open == first_open

    # 3. Revoked / archived capsule shows unavailable & never leaks body.
    arch_status, arch_res = service.archive_capsule(owner_scope, PERSONA, cid, now_ts=NOW + 200)
    assert arch_status == 200 and arch_res["state"] == "archived"
    assert service.open_capsule(owner_scope, PERSONA, cid, now_ts=NOW + 300) == (
        404, {"ok": False, "error": "not_found"}
    )
    _, detail_revoked = await call_page(page.page_experience_detail, query={"item_id": cid})
    assert secret_body not in json.dumps(detail_revoked, ensure_ascii=False)
    assert detail_revoked["capsules"][0]["state"] == "archived"
    assert detail_revoked["capsules"][0]["available"] is False
    assert detail_revoked["capsules"][0]["reflection"] is None


# ---------------------------------------------------------------------------
# Matrix #56: Pinned desk cards protected at retention cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_56_pinned_desk_cards_protected_at_retention_cap(soul):
    pinned_cards = [
        {"id": "pin-note-1", "persona_id": PERSONA, "kind": "note", "pinned": True},
        {"id": "pin-dream-1", "persona_id": PERSONA, "kind": "dream_card", "pinned": True},
        {"id": "pin-photo-1", "persona_id": PERSONA, "kind": "photo", "pinned": True},
    ]
    overflow_items = [
        *pinned_cards,
        *[{"id": f"d-{i}", "persona_id": PERSONA, "kind": "dream_card", "pinned": False} for i in range(6)],
        *[{"id": f"m-{i}", "persona_id": PERSONA, "kind": "music_card", "pinned": False} for i in range(8)],
        *[{"id": f"r-{i}", "persona_id": PERSONA, "kind": "ritual_card", "pinned": False} for i in range(8)],
        *[{"id": f"c-{i}", "persona_id": PERSONA, "kind": "cat_reply", "pinned": False} for i in range(15)],
        *[{"id": f"n-{i}", "persona_id": PERSONA, "kind": "note", "pinned": False} for i in range(110)],
    ]
    kept, evicted = desk_mri_api._trim_desk_items(overflow_items, desk_mri_api.MAX_ITEMS)
    kept_ids = {item["id"] for item in kept}
    assert {"pin-note-1", "pin-dream-1", "pin-photo-1"} <= kept_ids
    assert len(kept) <= desk_mri_api.MAX_ITEMS
    assert len([i for i in kept if i["kind"] == "dream_card" and not i["pinned"]]) <= desk_mri_api.AUTO_DREAM_DESK_LIMIT
    assert len([i for i in kept if i["kind"] == "music_card" and not i["pinned"]]) <= desk_mri_api.MUSIC_CARD_LIMIT
    assert len([i for i in kept if i["kind"] == "ritual_card" and not i["pinned"]]) <= desk_mri_api.RITUAL_CARD_DESK_LIMIT
    assert len([i for i in kept if i["kind"] == "cat_reply" and not i["pinned"]]) <= desk_mri_api.CAT_REPLY_DESK_LIMIT
    assert evicted

    # SQLite desk_objects retention cap (60) also protects pinned keepsakes.
    await soul.store.upsert_desk_object(
        "sql-pin-1", PERSONA, kind="note", title="珍藏", pinned=True, now=NOW - 10000
    )
    for i in range(70):
        await soul.store.upsert_desk_object(
            f"sql-unpin-{i}", PERSONA, kind="note", title=f"n{i}", pinned=False, now=NOW + i
        )
    await soul.store.run(lambda conn: soul.store.prune_expired(conn, NOW + 100))
    surviving_objs = await soul.store.list_desk_objects(PERSONA, limit=100)
    assert len(surviving_objs) == soul.store.RETENTION_CAPS["desk_objects"]
    assert any(obj["object_id"] == "sql-pin-1" for obj in surviving_objs)


# ---------------------------------------------------------------------------
# Matrix #57: 20 GET refreshes cause zero read-flag / mood / LLM side effects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_57_twenty_get_refreshes_zero_side_effects_and_offline_filtered(
    page, soul, monkeypatch
):
    # Unauthenticated caller must be rejected by _desk_guard().
    unauth_status, _ = await call_page(page.page_experience_detail, username=None)
    assert unauth_status == 401

    # Seed mood, unread inbox, unshown dream (shown_on_desk=0), obsession arc, and desk items (incl. offline fake).
    await soul.store.save_mood_state({
        "persona_id": PERSONA,
        "warmth": 0.68, "energy": 0.55, "curiosity": 0.62,
        "pout_level": 0.08, "owner_fatigue_est": 0.22,
        "restraint_mode": "normal", "last_updated_ts": NOW, "last_owner_msg_ts": NOW,
    })
    await soul.obsessions.on_project_start(
        persona_id=PERSONA, topic="陶艺上釉", now_ts=NOW, scope_tag="public_life", initial_note="记下釉色比例"
    )
    await soul.store.run(
        lambda conn: conn.execute(
            "INSERT INTO dream_cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "rem:unshown-57", PERSONA, "2026-06-15", "静夜窗台梦",
                "我在梦里听见雨点打在窗台上的声音，慢慢睡得很安稳。",
                json.dumps(["安静"], ensure_ascii=False), "[]", "[]", "",
                0, 0, "owner_private", NOW - 60, NOW + 86400,
            ),
        )
    )
    drop_status, dropped = await call_page(
        page.page_desk_drop, {"kind": "note", "title": "早安纸条", "text": "记得带伞。"}
    )
    assert drop_status == 201
    note_id = dropped["item"]["id"]

    # Seed a legacy offline placeholder card referencing note_id.
    _, _, cache = page._hub_paths()
    state = cache.load()
    state["items"].append({
        "id": "offline-fake-57",
        "persona_id": PERSONA,
        "owner_scope": state["items"][0]["owner_scope"],
        "visibility": "owner_private",
        "kind": "cat_reply",
        "sender": "companion",
        "reply_source": "offline",
        "payload": {"title": "占位", "text": "离线占位", "reply_source": "offline", "reply_to": note_id},
        "created_at": NOW - 5,
    })
    cache.save(state)

    # Wire a trap LLM provider that explodes if any GET ever triggers generation.
    llm_trap = SimpleNamespace(text_chat=AsyncMock(side_effect=AssertionError("GET must not call LLM")))
    monkeypatch.setattr(
        page.plugin.context, "get_using_provider_async", AsyncMock(return_value=llm_trap), raising=False
    )

    db_before = _sqlite_snapshot(soul.store.db_path)
    hub_bytes_before = cache.path.read_bytes()
    bus_before = desk_mri_api._LIVE_BUS.snapshot()

    for _ in range(20):
        st_desk, desk_body = await call_page(page.page_desk_state)
        assert st_desk == 200 and desk_body["ok"] is True
        assert desk_body["inbox_summary"]["unread"] == 1
        assert desk_body["inbox_summary"]["replied"] == 0

        st_exp, exp_body = await call_page(
            page.page_experience_detail, query={"item_id": note_id}
        )
        assert st_exp == 200 and exp_body["ok"] is True and exp_body["read_only"] is True
        # Offline fake card MUST be excluded from versions & communication evidence!
        assert all(v["id"] != "offline-fake-57" for v in exp_body["versions"])
        assert exp_body["timeline"]["current_state"]["has_real_communication"] is False
        assert exp_body["timeline"]["current_state"]["delivery_state"] == "unread"
        # D01: Unrelated exhibition arcs must NOT leak into a single-note item_id query.
        assert exp_body["exhibition"] == []

    llm_trap.text_chat.assert_not_called()
    assert _sqlite_snapshot(soul.store.db_path) == db_before
    assert cache.path.read_bytes() == hub_bytes_before
    assert desk_mri_api._LIVE_BUS.snapshot() == bus_before
    # Confirm unshown dream was NOT flipped to shown_on_desk=1 by GET!
    (dream_row,) = await soul.store.list_dream_cards(PERSONA, now=NOW)
    assert not dream_row["shown_on_desk"]
    (inbox_row,) = [r for r in await soul.store.list_desk_inbox(PERSONA) if r["item_id"] == note_id]
    assert inbox_row["status"] == "unread"


# ---------------------------------------------------------------------------
# Matrix #82: Cat vs owner differing preferences preserved independently
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_82_independent_owner_and_companion_preferences_never_forced(page):
    _, _, cache = page._hub_paths()
    owner_scope = _owner_scope_for(page)
    exp_key = "exp:cover-study-82"
    cache.save({
        "version": 1,
        "items": [
            {
                "id": "ver-a", "persona_id": PERSONA, "owner_scope": owner_scope,
                "kind": "photo", "sender": "owner", "created_at": NOW - 300,
                "payload": {"title": "版本A", "experience_key": exp_key, "selected_by_owner": True},
            },
            {
                "id": "ver-b", "persona_id": PERSONA, "owner_scope": owner_scope,
                "kind": "photo", "sender": "companion", "created_at": NOW - 200,
                "payload": {"title": "版本B", "experience_key": exp_key, "preferred_by_companion": True},
            },
            {
                "id": "ver-c", "persona_id": PERSONA, "owner_scope": owner_scope,
                "kind": "photo", "sender": "companion", "created_at": NOW - 100,
                "payload": {"title": "版本C", "experience_key": exp_key, "latest_generated": True},
            },
            {
                "id": "ver-d", "persona_id": PERSONA, "owner_scope": owner_scope,
                "kind": "note", "sender": "owner", "created_at": NOW - 50,
                "payload": {"title": "补充草稿", "experience_key": exp_key},
            },
        ],
        "ambient": {"enabled": False, "signals": {}},
    })

    st, detail = await call_page(page.page_experience_detail, query={"experience_key": exp_key})
    assert st == 200
    by_id = {v["id"]: v for v in detail["versions"]}
    assert by_id["ver-a"]["badges"] == {
        "selected_by_owner": True, "preferred_by_companion": False, "latest_generated": False,
    }
    assert by_id["ver-b"]["badges"] == {
        "selected_by_owner": False, "preferred_by_companion": True, "latest_generated": False,
    }
    assert by_id["ver-c"]["badges"] == {
        "selected_by_owner": False, "preferred_by_companion": False, "latest_generated": True,
    }
    assert by_id["ver-d"]["badges"] == {
        "selected_by_owner": False, "preferred_by_companion": False, "latest_generated": False,
    }

    # Owner changes selection to ver-c; companion preference on ver-b evolves independently without forced alignment.
    state = cache.load()
    for it in state["items"]:
        if it["id"] == "ver-a":
            it["payload"]["selected_by_owner"] = False
        if it["id"] == "ver-c":
            it["payload"]["selected_by_owner"] = True
    cache.save(state)

    _, detail_after = await call_page(page.page_experience_detail, query={"experience_key": exp_key})
    by_id_after = {v["id"]: v for v in detail_after["versions"]}
    assert by_id_after["ver-c"]["selected_by_owner"] is True
    assert by_id_after["ver-c"]["latest_generated"] is True
    assert by_id_after["ver-c"]["preferred_by_companion"] is False
    assert by_id_after["ver-b"]["preferred_by_companion"] is True
    assert by_id_after["ver-b"]["selected_by_owner"] is False


# ---------------------------------------------------------------------------
# Matrix #85: Desk reply targeting V1 stays bound to V1 after V2 edit, never sent to QQ
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_85_desk_reply_v1_stays_bound_after_v2_edit_and_never_marked_qq(
    page, soul, monkeypatch
):
    drop_st, dropped = await call_page(
        page.page_desk_drop, {"kind": "note", "title": "周末清单", "text": "V1：先去买颜料。"}
    )
    assert drop_st == 201
    note_id = dropped["item"]["id"]
    v1_hash = dropped["version"]

    provider = SimpleNamespace(text_chat=AsyncMock(return_value="好呀，记得顺便挑一支细勾线笔。"))
    monkeypatch.setattr(
        page.plugin.context, "get_using_provider_async", AsyncMock(return_value=provider), raising=False
    )
    rep_st, rep_body = await call_page(
        page.page_desk_cat_reply, {"note_id": note_id, "version": v1_hash}
    )
    assert rep_st == 201 and rep_body["reply_source"] == "llm"
    reply_id = rep_body["item"]["id"]
    assert rep_body["item"]["payload"]["reply_to"] == note_id
    assert rep_body["item"]["payload"]["reply_to_version"] == v1_hash

    # Edit note to V2 on disk.
    _, _, cache = page._hub_paths()
    state = cache.load()
    for it in state["items"]:
        if it["id"] == note_id:
            it["payload"]["text"] = "V2：改成先去修画框。"
            it["updated_at"] = NOW + 60
            v2_hash = desk_mri_api._desk_card_version(it)
    cache.save(state)
    assert v2_hash != v1_hash

    # Existing reply remains strictly bound to V1 in experience detail, and stale V1 retry is rejected (409).
    _, detail = await call_page(page.page_experience_detail, query={"item_id": note_id})
    reply_ver = next(v for v in detail["versions"] if v["id"] == reply_id)
    assert reply_ver["reply_to"] == note_id
    assert reply_ver["reply_to_version"] == v1_hash
    assert reply_ver["reply_to_version"] != v2_hash
    assert "sent_to_qq" not in reply_ver

    stale_st, stale_body = await call_page(
        page.page_desk_cat_reply, {"note_id": note_id, "version": v1_hash}
    )
    assert stale_st == 409 and stale_body["error"] == "desk_note_stale"

    # Zero QQ share receipts were created by desk replies.
    events = VitalityEventStore(soul.store.db_path)
    assert events.get_share_receipt(PERSONA, reply_id) is None
    assert events.list_unrecorded_share_receipts(PERSONA) == []


# ---------------------------------------------------------------------------
# Matrix #95: Group chat G1-G6 two same-title works + 20 turns + reply to V1
# ---------------------------------------------------------------------------


def test_matrix_95_group_two_same_title_works_20_interleaved_turns_v1_attribution():
    grp_scope = _make_scope(
        domain="grp:studio", actor="G3", viewer_kind="group", owner_verified=False
    )
    members = [
        # Two distinct works sharing the exact same title "雨夜海报" by G1 and G2
        ExperienceMember("grp:studio", "work:g1", "artwork", "art-g1", "v1", "origin", 1.0, "domain_private", actor="G1"),
        ExperienceMember("grp:studio", "work:g2", "artwork", "art-g2", "v1", "origin", 2.0, "domain_private", actor="G2"),
        # 20 interleaved group turns across G1..G6
        *[
            ExperienceMember(
                "grp:studio",
                "work:g1" if i % 2 == 0 else "work:g2",
                "group_msg",
                f"turn-{i:02d}",
                "r1",
                "version",
                10.0 + i,
                "domain_private",
                actor=f"G{(i % 6) + 1}",
            )
            for i in range(1, 21)
        ],
        # G1 uploads V2 later
        ExperienceMember("grp:studio", "work:g1", "artwork", "art-g1", "v2", "latest_generated", 40.0, "domain_private", actor="G1"),
        # Companion replies specifically to G1's earlier V1 suggestion
        ExperienceMember(
            "grp:studio", "work:g1", "assistant_msg", "bot-reply-v1", "r1", "reply_turn", 45.0,
            "domain_private", actor="bot-w4", ancestor_deps=(("art-g1", "v1"),),
        ),
        # Owner-private decoy in DM must never leak into group slice
        ExperienceMember("dm:owner", "work:g1", "desk_note", "owner-secret-95", "r1", "independent_note", 50.0, "owner_private", actor="owner-1"),
    ]
    edges = [
        ExperienceEdge("work:g1", "bot-reply-v1", "r1", "replied_to", "art-g1", "v1", "msg-reply-1", "grp:studio", "domain_private"),
        ExperienceEdge("work:g1", "art-g1", "v2", "next_version_of", "art-g1", "v1", "msg-v2", "grp:studio", "domain_private"),
    ]
    graph = ExperienceGraph.rebuild(members=members, edges=edges)

    slice_g1 = graph.query_experience("work:g1", grp_scope)
    slice_g2 = graph.query_experience("work:g2", grp_scope)

    # Strict separation between the two same-title works and their authors.
    assert any(m.source_key == "art-g1" and m.actor == "G1" for m in slice_g1.members)
    assert all(m.source_key != "art-g2" for m in slice_g1.members)
    assert any(m.source_key == "art-g2" and m.actor == "G2" for m in slice_g2.members)
    assert all(m.source_key != "art-g1" for m in slice_g2.members)

    # Owner-private note never leaks into group scope.
    assert all(m.source_key != "owner-secret-95" for m in slice_g1.members)

    # Companion reply edge points strictly to (art-g1, v1), NOT (art-g1, v2).
    reply_edges = [e for e in slice_g1.edges if e.relation == "replied_to"]
    assert len(reply_edges) == 1
    assert (reply_edges[0].right_key, reply_edges[0].right_revision) == ("art-g1", "v1")
    assert reply_edges[0].right_revision != "v2"


# ---------------------------------------------------------------------------
# Matrix #96: Same work routed through keep / desk / owner DM share / defer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_96_same_work_four_routes_reachable_without_receipt_cross_contamination(
    page, soul
):
    work_key = "exp:work-96"
    owner_scope = _make_scope(
        domain="dm:owner", actor="owner-1", viewer_kind="owner_private", owner_verified=True
    )

    # Route 1 (keep): kept locally in graph without desk or QQ receipt
    # Route 2 (desk): dropped onto Shared Desk carrying experience_key
    drop_st, dropped = await call_page(
        page.page_desk_drop,
        {"kind": "note", "title": "作品96", "text": "留一份在书桌上", "experience_key": work_key},
    )
    assert drop_st == 201
    desk_card_id = dropped["item"]["id"]

    # Route 3 (owner DM share): explicit confirmed QQ delivery receipt
    dm_receipt = reconcile_effect_receipt(
        operation_key=f"share:{work_key}:dm",
        attempt_id="att-dm-1",
        target_scope="dm:owner",
        origin_turn="t96",
        part_id="p0",
        raw_state="accepted",
        platform_ref="qq-msg-96",
    )
    events = VitalityEventStore(soul.store.db_path)
    assert events.record_share_receipt(
        persona_id=PERSONA,
        delivery_intent_id="imp-96",
        dm_scope="dm:owner",
        protocol_message_id="qq-msg-96",
        target_cid="cid-owner",
        umo="qq:FriendMessage:owner-1",
        text_out="把作品96发给你看啦",
        now_ts=NOW,
    )

    # Route 4 (defer): follow-up item explicitly marked not_submitted
    defer_receipt = reconcile_effect_receipt(
        operation_key=f"defer:{work_key}",
        attempt_id="att-defer-1",
        target_scope="dm:owner",
        origin_turn="t96",
        part_id="p1",
        raw_state="not_submitted",
    )

    receipt_member_key = "receipt:" + ":".join(dm_receipt.idempotency_key())
    graph = ExperienceGraph.rebuild(
        members=[
            ExperienceMember("dm:owner", work_key, "artwork", "keep-96", "v1", "origin", NOW - 30, "owner_private"),
            ExperienceMember("desk:owner", work_key, "desk_card", desk_card_id, "v1", "desk_card", NOW - 20, "owner_private"),
            ExperienceMember("dm:owner", work_key, "receipt", receipt_member_key, "v1", "delivery_receipt", NOW - 10, "owner_private"),
            ExperienceMember("dm:owner", work_key, "followup", "defer-96", "v1", "followup_item", NOW, "owner_private"),
        ],
        edges=[
            ExperienceEdge(work_key, desk_card_id, "v1", "derived_from", "keep-96", "v1", "desk-drop", "desk:owner", "owner_private"),
            ExperienceEdge(work_key, receipt_member_key, "v1", "delivered_to", "keep-96", "v1", "qq-msg-96", "dm:owner", "owner_private"),
            ExperienceEdge(work_key, "defer-96", "v1", "derived_from", "keep-96", "v1", "defer-mark", "dm:owner", "owner_private"),
        ],
    )

    # All 4 routes are reachable in graph and desk route is reachable in page_experience_detail.
    sliced = graph.query_experience(work_key, owner_scope)
    assert {m.role for m in sliced.members} == {
        "origin", "desk_card", "delivery_receipt", "followup_item",
    }

    st_detail, detail = await call_page(
        page.page_experience_detail, query={"experience_key": work_key}
    )
    assert st_detail == 200
    assert [v["id"] for v in detail["versions"]] == [desk_card_id]

    # Zero receipt cross-contamination across the 4 routes:
    assert dm_receipt.is_confirmed is True
    assert defer_receipt.is_confirmed is False and defer_receipt.submission_state == "not_submitted"
    assert dm_receipt.idempotency_key() != defer_receipt.idempotency_key()
    assert events.get_share_receipt(PERSONA, "imp-96")["protocol_message_id"] == "qq-msg-96"
    assert events.get_share_receipt(PERSONA, desk_card_id) is None
    assert events.get_share_receipt(PERSONA, "keep-96") is None
    assert events.get_share_receipt(PERSONA, "defer-96") is None
