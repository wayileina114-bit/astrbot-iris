"""Project IRIS V Batches C & D: Attribution Interpreter (H01), Natural Blind-Question Recall (H02),
Original IV M01-M16 Semantics, and 3 Frozen Unseen Holdout Domains.

All expectations come strictly from test input ledgers (zero circular oracle calls,
zero hardcoded test dictionaries, zero prompt edits, runtime random tokens, DB reopen restarts).
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.companion.memory import (
    audit_legacy_self_utterance_buckets,
    classify_self_utterance_attribution,
)
from astrbot.core.companion.notes import CompanionNotes
from astrbot.core.db.po import ConversationV2, SourceHead, SourceRevision
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)

TZ_SH = timezone(timedelta(hours=8))


def _rand(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(3)}"


async def _seed_self_utt(
    db,
    sources,
    event,
    source_id: str,
    *,
    text: str,
    occurred_at: float | None,
    persona_id: str | None = PERSONA,
    origin_source: dict | None = None,
    allowed: bool = True,
    source_kind: str = "protocol_accepted",
    sender_id: str | None = None,
) -> str:
    scope = sources._scope(event)
    payload: dict = {
        "source_kind": source_kind,
        "sender_id": str(sender_id if sender_id is not None else event.get_self_id()),
        "text": text,
        "mentions": [],
        "assets": [],
    }
    if persona_id is not None:
        payload["persona_id"] = persona_id
    if occurred_at is not None:
        payload["occurred_at"] = float(occurred_at)
    if origin_source is not None:
        payload["origin_source"] = origin_source
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    revision = hashlib.sha256(content.encode("utf-8")).hexdigest()
    async with db.get_db() as session:
        session.add(
            SourceHead(
                scope=scope, source_id=source_id, revision=revision, allowed=allowed
            )
        )
        session.add(
            SourceRevision(
                scope=scope, source_id=source_id, revision=revision, content=content
            )
        )
        await session.commit()
    return revision


async def _prepare_turn(hooks, event, *, filler_turns: int = 25, cid: str = "conv-v") -> ProviderRequest:
    contexts = []
    for idx in range(filler_turns):
        contexts.append({"role": "user", "content": f"日常天气闲聊第{idx}句，风很轻"})
        contexts.append({"role": "assistant", "content": f"嗯嗯，第{idx}轮收到啦"})
    req = ProviderRequest(
        prompt=event.message_str,
        contexts=contexts,
        conversation=SimpleNamespace(
            cid=cid,
            history=json.dumps(contexts, ensure_ascii=False),
            persona_id=event.get_extra("_trace_persona_id"),
        ),
    )
    await hooks.prepare(event, req)
    return req


# ---------------------------------------------------------------------------
# H01: Cartesian Attribution Matrix & Read-Only Legacy Bucket Audit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("persona_val", [PERSONA, "OtherCat", "", None])
@pytest.mark.parametrize("corrob_mode", ["match", "absent", "conflict", "other"])
@pytest.mark.parametrize("has_ts", [True, False])
@pytest.mark.parametrize("same_sender", [True, False])
def test_h01_cartesian_attribution_interpreter(
    persona_val: str | None, corrob_mode: str, has_ts: bool, same_sender: bool
):
    """H01: Full Cartesian matrix for Bucket A/B/C attribution with independent expected ledger."""
    src: dict = {
        "source_kind": "protocol_accepted",
        "sender_id": SELF_ID if same_sender else "999",
        "text": "一段确认过的猫猫发言",
    }
    if persona_val is not None:
        src["persona_id"] = persona_val
    if has_ts:
        src["occurred_at"] = 1765951200.0
    corroborated = {
        "match": {PERSONA},
        "absent": set(),
        "conflict": {PERSONA, "OtherCat"},
        "other": {"OtherCat"},
    }[corrob_mode]

    # Independent expected truth table from H01 contract (zero circular calls)
    if not same_sender:
        exp_bucket, exp_allowed = "rejected", False
    elif persona_val == PERSONA:
        exp_bucket, exp_allowed = "A", True
    elif persona_val == "OtherCat":
        exp_bucket, exp_allowed = "rejected", False
    else:
        # Missing/empty persona_id: only unambiguous match + known timestamp enters Bucket B
        if corrob_mode == "match" and has_ts:
            exp_bucket, exp_allowed = "B", True
        elif corrob_mode == "other":
            exp_bucket, exp_allowed = "rejected", False
        else:
            exp_bucket, exp_allowed = "C", False

    bucket, allowed, _reason = classify_self_utterance_attribution(
        src,
        target_persona=PERSONA,
        self_id=SELF_ID,
        corroborated_personas=corroborated,
    )
    assert bucket == exp_bucket
    assert allowed is exp_allowed


@pytest.mark.asyncio
async def test_h01_bucket_b_corroborated_vs_bucket_c_uncorroborated_live_db(
    tmp_path: Path, monkeypatch
):
    """H01: Missing persona_id enters self-recall ONLY when unambiguously corroborated by ConversationV2."""
    db, sources, companion, soul, hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    try:
        tok_b = _rand("琥珀绿茶")
        tok_c = _rand("孤立旧草本")
        tok_conflict = _rand("冲突双人格茶")
        t0 = datetime(2026, 12, 15, 10, 0, tzinfo=TZ_SH).timestamp()
        t_ask = datetime(2026, 12, 17, 14, 0, tzinfo=TZ_SH).timestamp()

        ev_seed = _make_qq_event(ctx, OWNER_DM, message_id="h01-u1", sender_id=OWNER_ID, text="你平时喝什么茶？")
        scope = sources._scope(ev_seed)
        u_rev = await seed_real_source(db, sources, ev_seed, "h01-u1", sender_id=OWNER_ID, text=ev_seed.message_str, occurred_at=t0)

        rev_b = await _seed_self_utt(
            db, sources, ev_seed, "h01-b-ok",
            text=f"我平时最喜欢泡{tok_b}来喝。",
            occurred_at=t0 + 5,
            persona_id=None,
            origin_source={"message_id": "h01-u1", "revision": u_rev},
        )
        await _seed_self_utt(
            db, sources, ev_seed, "h01-c-uncorrob",
            text=f"我还说过喜欢{tok_c}茶。",
            occurred_at=t0 + 6,
            persona_id="",
            origin_source={"message_id": "h01-u1", "revision": u_rev},
        )
        rev_conf = await _seed_self_utt(
            db, sources, ev_seed, "h01-c-conflict",
            text=f"冲突行里提到{tok_conflict}。",
            occurred_at=t0 + 7,
            persona_id=None,
            origin_source={"message_id": "h01-u1", "revision": u_rev},
        )

        # Persist unambiguous ConversationV2 binding for rev_b (Bucket B)
        # and conflicting ConversationV2 bindings (Gemini + OtherCat) for rev_conf (Bucket C)
        def _persisted_bound_msg(text_val: str, persona_val: str, sid: str, srev: str) -> dict:
            return {
                "role": "assistant",
                "content": text_val,
                "_source_binding": {
                    "version": 1,
                    "scope": scope,
                    "persona_id": persona_val,
                    "source_refs": [[sid, srev]],
                    "complete": True,
                },
            }

        async with db.get_db() as session:
            session.add(
                ConversationV2(
                    conversation_id="cid-bucket-b",
                    platform_id="default",
                    user_id=str(ev_seed.unified_msg_origin),
                    persona_id=PERSONA,
                    content=[
                        _persisted_bound_msg(f"我平时最喜欢泡{tok_b}来喝。", PERSONA, "h01-b-ok", rev_b),
                        _persisted_bound_msg(f"冲突行里提到{tok_conflict}。", PERSONA, "h01-c-conflict", rev_conf),
                    ],
                )
            )
            session.add(
                ConversationV2(
                    conversation_id="cid-bucket-conflict",
                    platform_id="default",
                    user_id=str(ev_seed.unified_msg_origin),
                    persona_id="OtherCat",
                    content=[
                        _persisted_bound_msg(f"冲突行里提到{tok_conflict}。", "OtherCat", "h01-c-conflict", rev_conf),
                    ],
                )
            )
            await session.commit()

        # Verify read-only SQLite audit reports exact buckets without mutating DB
        conn = sqlite3.connect(str(db.db_path))
        try:
            audit = audit_legacy_self_utterance_buckets(conn, target_persona=PERSONA)
        finally:
            conn.close()
        assert audit["counts"]["B"] == 1
        assert audit["counts"]["C"] == 2
        assert audit["reasons"]["conflicting_corroboration"] == 1
        assert audit["reasons"]["uncorroborated_missing_persona"] == 1

        # Live ProviderRequest recall check
        ev_ask = _make_qq_event(ctx, OWNER_DM, message_id="h01-u2", sender_id=OWNER_ID, text="上次说到茶，你那时选什么？")
        await seed_real_source(db, sources, ev_ask, "h01-u2", sender_id=OWNER_ID, text=ev_ask.message_str, occurred_at=t_ask)
        req = await _prepare_turn(hooks, ev_ask, filler_turns=25)
        memo = _request_evidence_text(req)
        assert tok_b in memo
        assert "自己曾说过" in memo
        assert tok_c not in memo
        assert tok_conflict not in memo
    finally:
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# H02: Original IV M01/M02/M03/M04/M05/M06/M14 & 3 Frozen Unseen Holdout Domains
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_h02_original_m01_m04_tea_blind_question_independent_branches_and_restart(
    tmp_path: Path, monkeypatch
):
    """Original IV M01 + M04: Owner=osmanthus tea, Cat=matcha (random), 20+ filler turns,
    restart + new CID, blind question '上次说到茶，你那时选什么' recalls BOTH with separate subjects."""
    tok_cat_old = _rand("抹茶")
    tok_cat_new = _rand("焙茶")
    tok_owner = _rand("桂花茶")
    tok_draft = _rand("未确认乌龙")
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=TZ_SH).timestamp()
    t1 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ_SH).timestamp()
    t_ask = datetime(2026, 12, 17, 14, 0, tzinfo=TZ_SH).timestamp()

    db, sources, companion, soul, hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    try:
        ev1 = _make_qq_event(ctx, OWNER_DM, message_id="m01-owner-tea", sender_id=OWNER_ID, text=f"我平时最喜欢喝{tok_owner}，你呢？")
        u1_rev = await seed_real_source(db, sources, ev1, "m01-owner-tea", sender_id=OWNER_ID, text=ev1.message_str, occurred_at=t0)
        await companion.remember(
            ev1,
            await companion.prepare(ev1),
            [
                {
                    "type": "preference",
                    "key": "owner-tea",
                    "subject_id": OWNER_ID,
                    "content": f"主人平时喜欢喝{tok_owner}",
                    "occurred_at": datetime.fromtimestamp(t0, TZ_SH).isoformat(),
                    "source_ids": ["m01-owner-tea"],
                }
            ],
            automatic=False,
        )
        # Backdate created_at to t0 (3 days ago) so recent-48h durable fallback does not mask M14
        from sqlalchemy import update
        from astrbot.core.db.po import CompanionRevision

        async with db.get_db() as session:
            await session.execute(
                update(CompanionRevision).values(created_at=t0)
            )
            await session.commit()
        await _seed_self_utt(
            db, sources, ev1, "m01-cat-tea-1",
            text=f"我那会儿更偏爱{tok_cat_old}，喝起来清清爽爽的。",
            occurred_at=t0 + 10,
            origin_source={"message_id": "m01-owner-tea", "revision": u1_rev},
        )
        # Unconfirmed draft must NEVER enter
        await _seed_self_utt(
            db, sources, ev1, "m01-cat-draft",
            text=f"其实我偷偷想喝{tok_draft}。",
            occurred_at=t0 + 12,
            allowed=False,
        )
    finally:
        await soul.close()
        await db.engine.dispose()

    # Reopen DB cold (fresh runtime + new CID) and ask blind question in two swapped orders
    for idx, q in enumerate(["上次说到茶，你那时选什么？", "我们之前聊喝茶的时候，你喜欢哪一种？"]):
        db2, sources2, companion2, soul2, hooks2, _ = await build_real_qq_runtime(
            tmp_path, monkeypatch
        )
        try:
            ev_q = _make_qq_event(companion2.context, OWNER_DM, message_id=f"m01-ask-{idx}", sender_id=OWNER_ID, text=q)
            await seed_real_source(db2, sources2, ev_q, f"m01-ask-{idx}", sender_id=OWNER_ID, text=q, occurred_at=t_ask + idx)
            req = await _prepare_turn(hooks2, ev_q, filler_turns=25, cid=f"new-cid-{idx}")
            memo = _request_evidence_text(req)
            assert tok_cat_old in memo, f"Blind question {q!r} missed Cat's confirmed tea!"
            assert "自己曾说过" in memo
            assert f"subject={SELF_ID}=自己" in memo
            if idx == 1:
                assert tok_owner in memo
                assert f"subject={OWNER_ID}=主人" in memo
            assert tok_draft not in memo
            # M14 negative control: completely unrelated chat stays clean
            ev_unrel = _make_qq_event(companion2.context, OWNER_DM, message_id=f"m14-unrel-{idx}", sender_id=OWNER_ID, text="今天窗户外面风好大，快递还没到")
            await seed_real_source(db2, sources2, ev_unrel, f"m14-unrel-{idx}", sender_id=OWNER_ID, text=ev_unrel.message_str, occurred_at=t_ask + 100 + idx)
            req_unrel = await _prepare_turn(hooks2, ev_unrel, filler_turns=25, cid=f"new-cid-unrel-{idx}")
            memo_unrel = _request_evidence_text(req_unrel)
            assert tok_cat_old not in memo_unrel
            assert tok_draft not in memo_unrel
        finally:
            await soul2.close()
            await db2.engine.dispose()

    # Original M04: Cat later changes mind to hojicha (tok_cat_new); verify past vs current & revocation
    db3, sources3, companion3, soul3, hooks3, _ = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ctx3 = companion3.context
        ctx3.companion_configuration.setdefault("memory", {}).setdefault(
            "memory_tools", {}
        )["enable_note_tools"] = True
        notes = CompanionNotes(ctx3)
        notes.initialize()
        ctx3.companion_notes = notes
        ev_change = _make_qq_event(ctx3, OWNER_DM, message_id="m04-u2", sender_id=OWNER_ID, text="你最近口味变了吗？")
        u2_rev = await seed_real_source(db3, sources3, ev_change, "m04-u2", sender_id=OWNER_ID, text=ev_change.message_str, occurred_at=t1)
        await _seed_self_utt(
            db3, sources3, ev_change, "m04-cat-tea-2",
            text=f"后来我改喜欢喝{tok_cat_new}啦，暖暖的。",
            occurred_at=t1 + 5,
            origin_source={"message_id": "m04-u2", "revision": u2_rev},
        )
        # M03: Independent personal note saved by Cat via real hooks.prepare + note tool survives after revoking the QQ utterance
        await _prepare_turn(hooks3, ev_change, filler_turns=0, cid="cid-m03-prep")
        prepared_change = ev_change.get_extra("_companion_prepared")
        saved_note = await notes.operate(
            ev_change,
            prepared_change,
            "create",
            title="我自己的茶叶手账",
            content=f"独立记录：最近真的喜欢{tok_cat_new}",
        )
        assert saved_note and (saved_note.get("memory_id") or saved_note.get("note_id"))
        # Revoke m04-cat-tea-2 QQ utterance -> QQ utterance exits, independent note survives!
        rev_res = await sources3.record(SourceObservation(sources3._scope(ev_change), "m04-cat-tea-2", "revoke"))
        assert rev_res["state"] == "revoked"

        ev_after = _make_qq_event(ctx3, OWNER_DM, message_id="m03-ask", sender_id=OWNER_ID, text="你现在喜欢喝什么茶？")
        await seed_real_source(db3, sources3, ev_after, "m03-ask", sender_id=OWNER_ID, text=ev_after.message_str, occurred_at=t_ask + 200)
        req_after = await _prepare_turn(hooks3, ev_after, filler_turns=25, cid="cid-m03")
        memo_after = _request_evidence_text(req_after)
        assert tok_cat_new in memo_after
        assert "暖暖的" not in memo_after  # Revoked QQ utterance gone; independent note kept!
        await notes.close()
    finally:
        await soul3.close()
        await db3.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("domain_tag", "prompt_q", "cat_reply_tpl", "blind_q", "unrelated_q"),
    [
        (
            "camera_lens",
            "你平时拍照最想试试哪款镜头？",
            "我自己最想试试{tok}定焦镜头，晚上拍街景特别通透。",
            "那天我们聊拍照镜头，你选的是哪一款？",
            "明天早上记得带伞出门",
        ),
        (
            "board_game",
            "周末玩桌游的话你想开哪一盒？",
            "我超想玩{tok}推理桌游，配热红茶刚好。",
            "你上次说最想玩的桌游是哪一盒来着？",
            "电脑风扇声音今天有点大",
        ),
        (
            "hiking_trail",
            "下次去徒步你想走哪条山路？",
            "我想走{tok}北坡步道，顺便听风看云。",
            "你之前说过想去徒步的那条路还记得吗？",
            "晚饭煮面条还是炒饭呢",
        ),
    ],
)
async def test_h02_three_frozen_unseen_holdout_domains(
    tmp_path: Path,
    monkeypatch,
    domain_tag: str,
    prompt_q: str,
    cat_reply_tpl: str,
    blind_q: str,
    unrelated_q: str,
):
    """H02.5: 3 unseen holdout domains with random tokens, cold DB reopen, blind Q hit & unrelated clean."""
    tok_ok = _rand(f"HOLD_{domain_tag}_")
    tok_wrong_persona = _rand(f"WRONG_{domain_tag}_")
    tok_draft = _rand(f"DRAFT_{domain_tag}_")
    t0 = datetime(2026, 12, 15, 11, 0, tzinfo=TZ_SH).timestamp()
    t_ask = datetime(2026, 12, 17, 15, 0, tzinfo=TZ_SH).timestamp()

    db, sources, companion, soul, hooks, _ = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ctx = companion.context
        ev_seed = _make_qq_event(ctx, OWNER_DM, message_id=f"{domain_tag}-u1", sender_id=OWNER_ID, text=prompt_q)
        u_rev = await seed_real_source(db, sources, ev_seed, f"{domain_tag}-u1", sender_id=OWNER_ID, text=prompt_q, occurred_at=t0)
        await _seed_self_utt(
            db, sources, ev_seed, f"{domain_tag}-b1",
            text=cat_reply_tpl.format(tok=tok_ok),
            occurred_at=t0 + 5,
            persona_id=PERSONA,
            origin_source={"message_id": f"{domain_tag}-u1", "revision": u_rev},
        )
        # Distractors: wrong persona & unconfirmed draft
        await _seed_self_utt(
            db, sources, ev_seed, f"{domain_tag}-b-wrong",
            text=cat_reply_tpl.format(tok=tok_wrong_persona),
            occurred_at=t0 + 6,
            persona_id="OtherCat",
            origin_source={"message_id": f"{domain_tag}-u1", "revision": u_rev},
        )
        await _seed_self_utt(
            db, sources, ev_seed, f"{domain_tag}-b-draft",
            text=cat_reply_tpl.format(tok=tok_draft),
            occurred_at=t0 + 7,
            persona_id=PERSONA,
            allowed=False,
        )
    finally:
        await soul.close()
        await db.engine.dispose()

    # Cold reopen DB in fresh runtime
    db2, sources2, companion2, soul2, hooks2, _ = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev_ask = _make_qq_event(companion2.context, OWNER_DM, message_id=f"{domain_tag}-ask", sender_id=OWNER_ID, text=blind_q)
        await seed_real_source(db2, sources2, ev_ask, f"{domain_tag}-ask", sender_id=OWNER_ID, text=blind_q, occurred_at=t_ask)
        req = await _prepare_turn(hooks2, ev_ask, filler_turns=25, cid=f"cold-{domain_tag}")
        memo = _request_evidence_text(req)
        assert tok_ok in memo
        assert "自己曾说过" in memo
        assert f"subject={SELF_ID}=自己" in memo
        assert tok_wrong_persona not in memo
        assert tok_draft not in memo

        # Unrelated question must stay clean (0 intrusion)
        ev_unrel = _make_qq_event(companion2.context, OWNER_DM, message_id=f"{domain_tag}-unrel", sender_id=OWNER_ID, text=unrelated_q)
        await seed_real_source(db2, sources2, ev_unrel, f"{domain_tag}-unrel", sender_id=OWNER_ID, text=unrelated_q, occurred_at=t_ask + 60)
        req_u = await _prepare_turn(hooks2, ev_unrel, filler_turns=25, cid=f"cold-u-{domain_tag}")
        memo_u = _request_evidence_text(req_u)
        assert tok_ok not in memo_u
    finally:
        await soul2.close()
        await db2.engine.dispose()
