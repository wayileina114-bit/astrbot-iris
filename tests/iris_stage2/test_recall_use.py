"""R2 / Q03 + Q04 (#27, #29, #80, #81, #93, #94):
Joint multi-turn exchange survival via real SourceManager.read_adjacent_in_scope +
expand_adjacent_source_context -> final LLM request (with disconnect-and-fail proof),
plus Q04 mistake/correction without erasing prior delivered speech."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core import companion_hooks as ch_mod
from astrbot.core.companion.summaries import missing_critical_negations
from astrbot.core.provider.entities import ProviderRequest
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
async def test_joint_exchange_survives_compression(tmp_path: Path, monkeypatch):
    """Q03 + disconnect-and-fail: Weeks after a 3-turn crooked-lamp joke (owner lamp -> cat sunflower
    metaphor -> owner night-shift callback), recalling the lamp memory expands authorized same-scope
    adjacent turns into the final LLM request while excluding cross-group and revoked turns."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        now = time.time()
        three_weeks_ago = now - 21 * 86400

        # 1. Seed the 3-turn joint exchange from 3 weeks ago in Owner DM
        ev_dm = _make_qq_event(
            companion.context, OWNER_DM, message_id="m_lamp", sender_id=OWNER_ID, text="歪台灯照片"
        )
        rev_lamp = await seed_real_source(
            db, sources, ev_dm, "m_lamp", sender_id=OWNER_ID,
            text="刚拍的这盏歪台灯", occurred_at=three_weeks_ago,
        )
        await seed_real_source(
            db, sources, ev_dm, "m_sunflower", sender_id=SELF_ID,
            text="像一株歪着脑袋晒月亮的向日葵 MARKER_SUNFLOWER_METAPHOR",
            reply_to=["m_lamp"], occurred_at=three_weeks_ago + 30,
        )
        await seed_real_source(
            db, sources, ev_dm, "m_nightshift", sender_id=OWNER_ID,
            text="那它晚上上班 MARKER_NIGHTSHIFT_JOKE",
            reply_to=["m_sunflower"], occurred_at=three_weeks_ago + 60,
        )
        # Seed a revoked neighbor in Owner DM that MUST NOT leak!
        await seed_real_source(
            db, sources, ev_dm, "m_revoked_neighbor", sender_id=OWNER_ID,
            text="已撤回的敏感句 MARKER_REVOKED_LEAK",
            occurred_at=three_weeks_ago + 75, allowed=False,
        )
        # Seed a cross-group message at the exact same timestamp that MUST NOT leak!
        ev_grp = _make_qq_event(
            companion.context, GROUP_WIN, message_id="g_other", sender_id="999", text="群里加班"
        )
        await seed_real_source(
            db, sources, ev_grp, "g_other", sender_id="999",
            text="另一个群的夜班吐槽 MARKER_OTHER_GROUP_LEAK",
            occurred_at=three_weeks_ago + 45,
        )

        # 2. Store a real compressed memory pointing ONLY to `m_lamp` (simulating compression losing m_sunflower)
        ev_dm.message_obj.message_id = "m_lamp"
        prepared_lamp = await companion.prepare(ev_dm)
        committed = await companion.remember(
            ev_dm,
            prepared_lamp,
            [
                {
                    "type": "event",
                    "key": "crooked_lamp_nightshift",
                    "content": "主人发了一盏歪台灯，后来聊到夜班那位又歪了",
                    "source_ids": ["m_lamp"],
                }
            ],
            automatic=False,
        )
        assert len(committed) == 1

        # 3. Weeks later, owner asks in real QQ DM: "夜班那位又歪了"
        async def _ask_weeks_later(mid: str):
            ev_ask = _make_qq_event(
                companion.context, OWNER_DM, message_id=mid, sender_id=OWNER_ID,
                text="夜班那位又歪了",
            )
            await seed_real_source(
                db, sources, ev_ask, mid, sender_id=OWNER_ID,
                text="夜班那位又歪了", occurred_at=now,
            )
            req = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
            await hooks.prepare(ev_ask, req)
            return ev_ask, req

        ev_ok, req_ok = await _ask_weeks_later("m_ask_weeks_1")
        memo_ok = _request_evidence_text(req_ok)
        assert "MARKER_SUNFLOWER_METAPHOR" in memo_ok
        assert "MARKER_NIGHTSHIFT_JOKE" in memo_ok
        assert "MARKER_REVOKED_LEAK" not in memo_ok
        assert "MARKER_OTHER_GROUP_LEAK" not in memo_ok
        adj_ids = ev_ok.get_extra("_companion_adjacent_source_ids") or ()
        assert "m_sunflower" in adj_ids

        # 4. Disconnect-and-fail negative control: cut expand_adjacent_source_context -> []
        orig_expand = ch_mod.expand_adjacent_source_context
        monkeypatch.setattr(ch_mod, "expand_adjacent_source_context", lambda *a, **kw: [])
        ev_dc, req_dc = await _ask_weeks_later("m_ask_weeks_dc")
        memo_dc = _request_evidence_text(req_dc)
        assert "MARKER_SUNFLOWER_METAPHOR" not in memo_dc
        assert "MARKER_NIGHTSHIFT_JOKE" not in memo_dc

        # 5. Restore and verify full recovery
        monkeypatch.setattr(ch_mod, "expand_adjacent_source_context", orig_expand)
        ev_rec, req_rec = await _ask_weeks_later("m_ask_weeks_rec")
        memo_rec = _request_evidence_text(req_rec)
        assert "MARKER_SUNFLOWER_METAPHOR" in memo_rec
        assert "MARKER_NIGHTSHIFT_JOKE" in memo_rec
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_correct_person_without_erasing_prior_speech(tmp_path: Path, monkeypatch):
    """Q04 + #27 + #29 + #80 + #81 + #94:
    Owner mentions dinner with A-Ning & sister's notice -> cat's delivered question '阿宁被录取了？' ->
    owner corrects person (sister) & event type (competition finalist) -> unrelated A-Ning birthday stays intact,
    prior delivered question is NOT rewritten as false fact, and summary negation guard catches dropped negations."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        now = time.time()
        ev = _make_qq_event(
            companion.context, OWNER_DM, message_id="m_q04_1", sender_id=OWNER_ID,
            text="和阿宁吃完饭，她妹妹拿到通知了",
        )
        await seed_real_source(
            db, sources, ev, "m_q04_1", sender_id=OWNER_ID,
            text="和阿宁吃完饭，她妹妹拿到通知了", occurred_at=now - 3600,
        )
        await seed_real_source(
            db, sources, ev, "m_q04_2", sender_id=SELF_ID,
            text="阿宁被录取了？", reply_to=["m_q04_1"], occurred_at=now - 3500,
        )
        await seed_real_source(
            db, sources, ev, "m_q04_3", sender_id=OWNER_ID,
            text="不是阿宁，是她妹妹拿到通知，而且不是录取，是比赛入围",
            reply_to=["m_q04_2"], occurred_at=now - 3400,
        )
        await seed_real_source(
            db, sources, ev, "m_q04_bday", sender_id=OWNER_ID,
            text="记一下阿宁的生日提醒：12月28日", occurred_at=now - 7200,
        )

        # Commit unrelated A-Ning birthday reminder + initial dinner + corrected finalist notice
        ev.message_obj.message_id = "m_q04_bday"
        p_bday = await companion.prepare(ev)
        await companion.remember(
            ev, p_bday,
            [{"type": "fact", "key": "aning_birthday", "content": "阿宁生日提醒是12月28日", "source_ids": ["m_q04_bday"]}],
            automatic=False,
        )

        ev.message_obj.message_id = "m_q04_1"
        p_din = await companion.prepare(ev, source_ids=("m_q04_2",))
        await companion.remember(
            ev, p_din,
            [
                {"type": "event", "key": "aning_dinner", "content": "主人和阿宁一起吃了饭", "source_ids": ["m_q04_1"]},
                {"type": "fact", "key": "notice_result", "content": "猫猫当时问过阿宁被录取了吗", "source_ids": ["m_q04_1", "m_q04_2"]},
            ],
            automatic=False,
        )

        # Revise `notice_result` with owner's correction (preserving revision history & not touching birthday!)
        ev.message_obj.message_id = "m_q04_3"
        p_cor = await companion.prepare(ev)
        await companion.remember(
            ev, p_cor,
            [
                {
                    "type": "fact",
                    "key": "notice_result",
                    "content": "不是阿宁，也不是录取；是阿宁的妹妹比赛入围拿到通知（猫猫当时曾误问阿宁被录取了吗）",
                    "source_ids": ["m_q04_3"],
                }
            ],
            automatic=False,
        )

        # 1. Recall "收到通知的是谁" -> sees sister & competition finalist
        recalled_notice = await companion.recall(ev, "收到通知的是谁", for_injection=True)
        joined_notice = " ".join(str(m.get("content") or m.get("summary") or "") for m in recalled_notice)
        assert "妹妹" in joined_notice and "比赛入围" in joined_notice

        # 2. Recall "阿宁生日" -> unrelated birthday reminder completely untouched!
        recalled_bday = await companion.recall(ev, "阿宁生日提醒", for_injection=True)
        joined_bday = " ".join(str(m.get("content") or m.get("summary") or "") for m in recalled_bday)
        assert "12月28日" in joined_bday

        # 3. Verify original delivered question `m_q04_2` in SourceManager is UNCHANGED (not rewritten!)
        orig_q = await sources.read(ev, "m_q04_2")
        assert orig_q["state"] == "available"
        assert orig_q["text"] == "阿宁被录取了？"

        # 4. Verify summary negation guard catches any bad summary that drops "不是阿宁" / "不是录取"
        missing = missing_critical_negations(
            [{"role": "user", "content": "不是阿宁，是她妹妹拿到通知，而且不是录取，是比赛入围"}],
            "阿宁妹妹拿到了录取通知",
        )
        assert len(missing) >= 1
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
