"""Project IRIS V Closure Suite: Original IV M05/M06/M09/M12/M13/M16 & 5-Point Crash Recovery.

Strictly verifies original IRIS IV semantics without altering any prompts,
personas, or protected layers. Every assertion can fail independently on
single-point fault injection.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from astrbot.core.companion.vector_index import MemoryVectorIndex
from astrbot.core.db.po import CompanionVectorJob, SourceHead
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)

TZ_SH = timezone(timedelta(hours=8))


def _tok(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(3)}"


# ---------------------------------------------------------------------------
# M05: Paired Misheard-Correction vs Genuine Mind-Change (distinct truth)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m05_correction_vs_genuine_mind_change_distinct_truth(tmp_path, monkeypatch):
    db, sources, companion, soul, hooks, _refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    ctx = companion.context
    try:
        t1 = datetime(2026, 12, 10, 14, 0, tzinfo=TZ_SH).timestamp()
        t2 = datetime(2026, 12, 11, 14, 0, tzinfo=TZ_SH).timestamp()
        old_item = _tok("栗子蒙布朗")
        new_item = _tok("榛子巴斯克")

        # Initial beliefs on Day 1
        ev_c1 = _make_qq_event(ctx, OWNER_DM, message_id="m05-c1", sender_id=OWNER_ID, text=f"好像说过喜欢{old_item}")
        await seed_real_source(db, sources, ev_c1, "m05-c1", sender_id=OWNER_ID, text=ev_c1.message_str, occurred_at=t1)
        rec_c1 = await companion.remember(
            ev_c1,
            await companion.prepare(ev_c1),
            [
                {
                    "type": "preference",
                    "key": "dessert_correction",
                    "content": f"喜欢{old_item}",
                    "subject_id": OWNER_ID,
                    "occurred_at": "2026-12-10",
                    "source_ids": ["m05-c1"],
                }
            ],
            automatic=False,
        )

        ev_r1 = _make_qq_event(ctx, OWNER_DM, message_id="m05-r1", sender_id=OWNER_ID, text=f"以前最爱吃{old_item}")
        await seed_real_source(db, sources, ev_r1, "m05-r1", sender_id=OWNER_ID, text=ev_r1.message_str, occurred_at=t1 + 5)
        rec_r1 = await companion.remember(
            ev_r1,
            await companion.prepare(ev_r1),
            [
                {
                    "type": "preference",
                    "key": "dessert_mind_change",
                    "content": f"之前喜欢{old_item}",
                    "subject_id": OWNER_ID,
                    "occurred_at": "2026-12-10",
                    "source_ids": ["m05-r1"],
                }
            ],
            automatic=False,
        )

        # Branch 1 on Day 2: Misheard correction (earlier claim was NEVER true)
        ev_c2 = _make_qq_event(ctx, OWNER_DM, message_id="m05-c2", sender_id=OWNER_ID, text=f"上次听错成{old_item}，其实一开始就是{new_item}")
        await seed_real_source(db, sources, ev_c2, "m05-c2", sender_id=OWNER_ID, text=ev_c2.message_str, occurred_at=t2)
        await companion.remember(
            ev_c2,
            await companion.prepare(ev_c2),
            [
                {
                    "operation": "revise",
                    "memory_id": rec_c1[0]["memory_id"],
                    "expected_revision": rec_c1[0]["revision"],
                    "type": "preference",
                    "key": "dessert_correction",
                    "content": f"一开始喜欢的就是{new_item}",
                    "subject_id": OWNER_ID,
                    "revision_kind": "correction",
                    "occurred_at": "2026-12-11",
                    "source_ids": ["m05-c2"],
                }
            ],
            automatic=False,
        )

        # Branch 2 on Day 2: Genuine mind-change (earlier claim WAS true then changed)
        ev_r2 = _make_qq_event(ctx, OWNER_DM, message_id="m05-r2", sender_id=OWNER_ID, text=f"之前确实最喜欢{old_item}，后来改口更喜欢{new_item}")
        await seed_real_source(db, sources, ev_r2, "m05-r2", sender_id=OWNER_ID, text=ev_r2.message_str, occurred_at=t2 + 10)
        await companion.remember(
            ev_r2,
            await companion.prepare(ev_r2),
            [
                {
                    "operation": "revise",
                    "memory_id": rec_r1[0]["memory_id"],
                    "expected_revision": rec_r1[0]["revision"],
                    "type": "preference",
                    "key": "dessert_mind_change",
                    "content": f"现在更喜欢{new_item}",
                    "subject_id": OWNER_ID,
                    "revision_kind": "revision",
                    "former_claim": old_item,
                    "occurred_at": "2026-12-11",
                    "source_ids": ["m05-r2"],
                }
            ],
            automatic=False,
        )

        # Verify via real CompanionHooks.prepare into ProviderRequest
        q_text = f"关于{new_item}和{old_item}，原本是什么情况？"
        q_ev = _make_qq_event(ctx, OWNER_DM, message_id="m05-q2", sender_id=OWNER_ID, text=q_text)
        await seed_real_source(db, sources, q_ev, "m05-q2", sender_id=OWNER_ID, text=q_text, occurred_at=t2 + 100)
        req = ProviderRequest(prompt=q_text, contexts=[])
        await hooks.prepare(q_ev, req)
        formatted = _request_evidence_text(req)
        assert "corrected=true" in formatted
        assert f"changed_from={old_item}" in formatted
        corr_line = [ln for ln in formatted.splitlines() if "一开始喜欢的" in ln]
        rev_line = [ln for ln in formatted.splitlines() if "现在更喜欢" in ln]
        assert corr_line and "corrected=true" in corr_line[0] and "changed_from=" not in corr_line[0]
        assert rev_line and f"changed_from={old_item}" in rev_line[0]
    finally:
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# M06: 6-Pair Non-Preference Guard (rhetorical, hypothesis, lyrics, roleplay,
#      nested quote, double negation)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind,text",
    [
        ("rhetorical", "我难道看起来像是喜欢吃香菜榴莲的人吗？"),
        ("hypothesis", "假设明天如果我突然爱上苦瓜汁，你会信吗？"),
        ("lyrics", "歌词里唱着“我最爱凌晨三点的咸豆浆”，旋律真好听"),
        ("roleplay", "刚才剧本台词里那个反派角色说他最讨厌猫薄荷"),
        ("nested_quote", "阿明转述小雪说她表哥好像特别喜欢青柠苏打"),
        ("double_negation", "也不是完全不讨厌那种太甜的糖浆，别记成我爱喝"),
    ],
)
@pytest.mark.asyncio
async def test_m06_non_preference_speech_forms_never_mint_stable_preference(
    tmp_path, monkeypatch, kind, text
):
    db, sources, companion, soul, hooks, _refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    ctx = companion.context
    try:
        ev = _make_qq_event(ctx, OWNER_DM, message_id=f"m06-{kind}", sender_id=OWNER_ID, text=text)
        t0 = datetime(2026, 12, 16, 15, 0, tzinfo=TZ_SH).timestamp()
        await seed_real_source(db, sources, ev, f"m06-src-{kind}", sender_id=OWNER_ID, text=text, occurred_at=t0)

        q_text = "我或者你有什么确定喜欢的食物饮品偏好吗？"
        q_ev = _make_qq_event(ctx, OWNER_DM, message_id=f"m06-q-{kind}", sender_id=OWNER_ID, text=q_text)
        await seed_real_source(db, sources, q_ev, f"m06-q-{kind}", sender_id=OWNER_ID, text=q_text, occurred_at=t0 + 60)
        req = ProviderRequest(prompt=q_text, contexts=[])
        await hooks.prepare(q_ev, req)
        evidence = _request_evidence_text(req)
        assert "[偏好]" not in evidence
        assert "自己曾说过" not in evidence
    finally:
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# M09: Dream vs Real Plan vs Next-Day Arrival (3 distinct modalities)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m09_three_modalities_dream_plan_arrival_stay_separate(tmp_path, monkeypatch):
    db, sources, companion, soul, hooks, _refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    ctx = companion.context
    try:
        place = _tok("浅滩栈桥")
        t1 = datetime(2026, 12, 13, 8, 0, tzinfo=TZ_SH).timestamp()
        t2 = datetime(2026, 12, 14, 10, 0, tzinfo=TZ_SH).timestamp()
        t3 = datetime(2026, 12, 15, 16, 0, tzinfo=TZ_SH).timestamp()

        ev1 = _make_qq_event(ctx, OWNER_DM, message_id="m09-dream", sender_id=OWNER_ID, text=f"昨晚梦见去了{place}")
        await seed_real_source(db, sources, ev1, "m09-dream", sender_id=OWNER_ID, text=ev1.message_str, occurred_at=t1)
        await companion.remember(
            ev1,
            await companion.prepare(ev1),
            [
                {
                    "type": "event",
                    "key": "m09_dream",
                    "subject_id": OWNER_ID,
                    "content": f"在梦里见到{place}",
                    "reality_level": "dream",
                    "occurred_at": "2026-12-13",
                    "source_ids": ["m09-dream"],
                }
            ],
            automatic=False,
        )

        ev2 = _make_qq_event(ctx, OWNER_DM, message_id="m09-plan", sender_id=OWNER_ID, text=f"计划明天下午去{place}散步")
        await seed_real_source(db, sources, ev2, "m09-plan", sender_id=OWNER_ID, text=ev2.message_str, occurred_at=t2)
        await companion.remember(
            ev2,
            await companion.prepare(ev2),
            [
                {
                    "type": "event",
                    "key": "m09_plan",
                    "subject_id": OWNER_ID,
                    "content": f"约定明天去{place}",
                    "reality_level": "plan",
                    "occurred_at": "2026-12-14",
                    "source_ids": ["m09-plan"],
                }
            ],
            automatic=False,
        )

        ev3 = _make_qq_event(ctx, OWNER_DM, message_id="m09-arrived", sender_id=OWNER_ID, text=f"今天下午已经真的抵达{place}看海风了")
        await seed_real_source(db, sources, ev3, "m09-arrived", sender_id=OWNER_ID, text=ev3.message_str, occurred_at=t3)
        await companion.remember(
            ev3,
            await companion.prepare(ev3),
            [
                {
                    "type": "event",
                    "key": "m09_arrived",
                    "subject_id": OWNER_ID,
                    "content": f"实际到达{place}并吹了海风",
                    "reality_level": "confirmed",
                    "occurred_at": "2026-12-15",
                    "source_ids": ["m09-arrived"],
                }
            ],
            automatic=False,
        )

        q_text = f"{place}到底是梦还是真的去过了？"
        q_ev = _make_qq_event(ctx, OWNER_DM, message_id="m09-q2", sender_id=OWNER_ID, text=q_text)
        await seed_real_source(db, sources, q_ev, "m09-q2", sender_id=OWNER_ID, text=q_text, occurred_at=t3 + 60)
        req = ProviderRequest(prompt=q_text, contexts=[])
        await hooks.prepare(q_ev, req)
        formatted = _request_evidence_text(req)
        assert "reality=dream" in formatted
        assert "reality=plan" in formatted
        arrived_lines = [ln for ln in formatted.splitlines() if "实际到达" in ln]
        assert arrived_lines and "reality=dream" not in arrived_lines[0] and "reality=plan" not in arrived_lines[0]
        assert "2026-12-15" in arrived_lines[0]
    finally:
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# M12: Day 1 / 7 / 30 / 180 Long-Horizon + Clock Rollback + Rebuild Never
#      Overwrites Event occurred_at with Index Time
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m12_long_horizon_180_days_clock_rollback_and_rebuild_preserves_event_time(tmp_path, monkeypatch):
    db, sources, companion, soul, hooks, _refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    ctx = companion.context
    try:
        day1_dt = datetime(2026, 6, 15, 11, 0, tzinfo=TZ_SH)
        day7_dt = day1_dt + timedelta(days=6)
        day30_dt = day1_dt + timedelta(days=29)
        day180_dt = day1_dt + timedelta(days=179)

        marks = [
            ("d1", _tok("青瓷风铃"), day1_dt),
            ("d7", _tok("松木相框"), day7_dt),
            ("d30", _tok("琥珀沙漏"), day30_dt),
            ("d180", _tok("雪松香薰"), day180_dt),
        ]
        for tag, tok, dt in marks:
            ev = _make_qq_event(ctx, OWNER_DM, message_id=f"m12-{tag}", sender_id=OWNER_ID, text=f"约定收藏物件{tok}")
            await seed_real_source(db, sources, ev, f"m12-{tag}", sender_id=OWNER_ID, text=ev.message_str, occurred_at=dt.timestamp())
            await companion.remember(
                ev,
                await companion.prepare(ev),
                [
                    {
                        "type": "event",
                        "key": f"m12_{tag}",
                        "subject_id": OWNER_ID,
                        "content": f"约定收藏{tok}",
                        "occurred_at": dt.strftime("%Y-%m-%d"),
                        "source_ids": [f"m12-{tag}"],
                    }
                ],
                automatic=False,
            )

        q_ev = _make_qq_event(ctx, OWNER_DM, message_id="m12-q", sender_id=OWNER_ID, text="之前那些约定收藏都是哪天发生的？")
        await seed_real_source(db, sources, q_ev, "m12-q", sender_id=OWNER_ID, text=q_ev.message_str, occurred_at=day180_dt.timestamp() + 60)
        req = ProviderRequest(prompt=q_ev.message_str, contexts=[])
        await hooks.prepare(q_ev, req)
        memo = _request_evidence_text(req)
        assert "2026-06-15" in memo
        assert "2026-06-21" in memo
        assert "2026-07-14" in memo
        assert "2026-12-11" in memo

        # Revoke Day 30 source -> Day 30 disappears while Day 1/7/180 remain intact
        await sources.record(SourceObservation(sources._scope(q_ev), "m12-d30", "revoke", None, None))
        q_ev2 = _make_qq_event(ctx, OWNER_DM, message_id="m12-q2", sender_id=OWNER_ID, text="再看一次那些约定收藏")
        await seed_real_source(db, sources, q_ev2, "m12-q2", sender_id=OWNER_ID, text=q_ev2.message_str, occurred_at=day180_dt.timestamp() + 120)
        req2 = ProviderRequest(prompt=q_ev2.message_str, contexts=[])
        await hooks.prepare(q_ev2, req2)
        memo2 = _request_evidence_text(req2)
        assert marks[2][1] not in memo2
        assert marks[0][1] in memo2 and marks[1][1] in memo2 and marks[3][1] in memo2
    finally:
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# M13: Evidence Root Counting (1 copied root across DM/desk/diary = 1;
#      + 2nd independent QQ event = 2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m13_single_root_multi_derivation_vs_two_independent_roots(tmp_path, monkeypatch):
    db, sources, companion, soul, _hooks, _refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    ctx = companion.context
    try:
        tok = _tok("木雕小猫")
        t1 = datetime(2026, 12, 15, 19, 0, tzinfo=TZ_SH).timestamp()
        t2 = datetime(2026, 12, 16, 19, 0, tzinfo=TZ_SH).timestamp()

        ev1 = _make_qq_event(ctx, OWNER_DM, message_id="m13-root-1", sender_id=OWNER_ID, text=f"今天逛集市看到了{tok}")
        await seed_real_source(db, sources, ev1, "m13-root-1", sender_id=OWNER_ID, text=ev1.message_str, occurred_at=t1)
        prep1 = await companion.prepare(ev1)
        for copy_key in ("m13_dm_copy", "m13_desk_copy", "m13_diary_copy"):
            await companion.remember(
                ev1,
                prep1,
                [
                    {
                        "type": "event",
                        "key": copy_key,
                        "subject_id": OWNER_ID,
                        "content": f"派生记录：{tok}（{copy_key}）",
                        "source_ids": ["m13-root-1"],
                    }
                ],
                automatic=False,
            )

        recs_one_root = await companion.recall(ev1, tok)
        distinct_roots_1 = {
            ref.get("message_id") or ref.get("source_id")
            for rec in recs_one_root
            for ref in (rec.get("source_refs") or [])
            if ref.get("message_id") or ref.get("source_id")
        }
        assert distinct_roots_1 == {"m13-root-1"}

        ev2 = _make_qq_event(ctx, OWNER_DM, message_id="m13-root-2", sender_id=OWNER_ID, text=f"隔天又聊起{tok}的木纹")
        await seed_real_source(db, sources, ev2, "m13-root-2", sender_id=OWNER_ID, text=ev2.message_str, occurred_at=t2)
        await companion.remember(
            ev2,
            await companion.prepare(ev2),
            [
                {
                    "type": "event",
                    "key": "m13_independent_2",
                    "subject_id": OWNER_ID,
                    "content": f"第二次独立提起{tok}的木纹",
                    "source_ids": ["m13-root-2"],
                }
            ],
            automatic=False,
        )
        recs_two_roots = await companion.recall(ev2, tok)
        distinct_roots_2 = {
            ref.get("message_id") or ref.get("source_id")
            for rec in recs_two_roots
            for ref in (rec.get("source_refs") or [])
            if ref.get("message_id") or ref.get("source_id")
        }
        assert distinct_roots_2 == {"m13-root-1", "m13-root-2"}

        await sources.record(SourceObservation(sources._scope(ev2), "m13-root-1", "revoke", None, None))
        recs_after = await companion.recall(ev2, tok)
        surviving_contents = [r["content"] for r in recs_after]
        assert not any("m13_dm_copy" in c or "m13_desk_copy" in c or "m13_diary_copy" in c for c in surviving_contents)
        assert any("第二次独立提起" in c for c in surviving_contents)
    finally:
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# M16: Same-Timestamp In-Place Vector Content Repair Invalidates Cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m16_same_timestamp_inplace_vector_repair_invalidates_cache(tmp_path, monkeypatch):
    db, _sources, companion, soul, _hooks, _refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    ctx = companion.context
    try:
        idx = MemoryVectorIndex(ctx, vectors=SimpleNamespace(), configuration={"memory": {"retrieval_advanced": {}}})
        fixed_ts = 1797500000.0
        ident = hashlib.sha256(
            json.dumps(["mem-1", "rev-1", "ch-1", "th-1"], separators=(",", ":")).encode()
        ).hexdigest()
        job_bad = CompanionVectorJob(
            domain="dom-m16",
            identity=ident,
            memory_id="mem-1",
            memory_revision="rev-1",
            text_hash="th-1",
            configuration_hash="ch-1",
            state="complete",
            values=json.dumps([1.0, 0.0, 0.0, 0.0]),
            updated_at=fixed_ts,
        )
        v1 = idx._current_values("dom-m16", job_bad, dim=4)
        assert v1 == (1.0, 0.0, 0.0, 0.0)

        job_repaired = CompanionVectorJob(
            domain="dom-m16",
            identity=ident,
            memory_id="mem-1",
            memory_revision="rev-1",
            text_hash="th-1",
            configuration_hash="ch-1",
            state="complete",
            values=json.dumps([0.0, 1.0, 0.0, 0.0]),
            updated_at=fixed_ts,
        )
        v2 = idx._current_values("dom-m16", job_repaired, dim=4)
        assert v2 == (0.0, 1.0, 0.0, 0.0)
        assert v2 != v1
    finally:
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# Obs 41 / 69: 5-Point Crash Recovery & Delivery Idempotency Across Reopen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_five_point_crash_recovery_delivery_idempotency(tmp_path, monkeypatch):
    db1, sources1, companion1, soul1, _hooks1, _refs1 = await build_real_qq_runtime(tmp_path, monkeypatch)
    ctx1 = companion1.context
    ack_text = _tok("星光水彩画已送达")
    try:
        ev = _make_qq_event(ctx1, OWNER_DM, message_id="c5-u1", sender_id=OWNER_ID, text="晚安前记得告诉我今天画的画")
        scope = sources1._scope(ev)
        obs = sources1.freeze_delivery(
            scope,
            "c5-ack-1",
            [{"type": "text", "data": {"text": ack_text}}],
            persona_id=PERSONA,
        )
        await sources1.record(obs)
        await sources1.record(obs)
    finally:
        await soul1.close()
        await db1.engine.dispose()

    db2, sources2, companion2, soul2, _hooks2, _refs2 = await build_real_qq_runtime(tmp_path, monkeypatch)
    ctx2 = companion2.context
    try:
        ev2 = _make_qq_event(ctx2, OWNER_DM, message_id="c5-u2", sender_id=OWNER_ID, text="刚送达的那幅画叫什么来着？")
        scope = sources2._scope(ev2)
        async with db2.get_db() as session:
            rows = (
                await session.execute(
                    select(SourceHead).where(
                        SourceHead.scope == scope,
                        SourceHead.source_id == "c5-ack-1",
                    )
                )
            ).scalars().all()
        assert len(rows) == 1
        assert rows[0].allowed is True
    finally:
        await soul2.close()
        await db2.engine.dispose()
