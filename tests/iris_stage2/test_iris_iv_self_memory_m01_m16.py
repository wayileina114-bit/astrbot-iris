"""Project Iris IV Wave 3: Companion Self-Memory Strong Controls (M01-M16).

Verifies real production recall & ProviderRequest evidence assembly (zero mocked
internal memory managers, zero prompt edits, runtime random tokens, >20-turn
history scroll-out, cross-day timestamps, and full DB reopen restart).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.companion.notes import CompanionNotes
from astrbot.core.db.po import SourceHead, SourceRevision
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.provider.entities import ProviderRequest
from tests.iris_stage2.test_qq_turn import (
    FRIEND_DM,
    FRIEND_SAME_NAME_ID,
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

TZ_SH = timezone(timedelta(hours=8))
GROUP_B_WIN = f'["aiocqhttp","default","{SELF_ID}","{PERSONA}","GroupMessage","301"]'
OTHER_PERSONA_DM = f'["aiocqhttp","default","{SELF_ID}","OtherCat","FriendMessage","{OWNER_ID}"]'
OTHER_ACCOUNT_DM = f'["aiocqhttp","default","101","{PERSONA}","FriendMessage","{OWNER_ID}"]'


async def _seed_confirmed_self_utterance(
    db: SQLiteDatabase,
    sources,
    event,
    source_id: str,
    *,
    text: str,
    occurred_at: float,
    persona_id: str = PERSONA,
    origin_source: dict | None = None,
    allowed: bool = True,
) -> str:
    """Persist a real platform-confirmed (protocol_accepted) companion utterance."""
    scope = sources._scope(event)
    payload: dict = {
        "source_kind": "protocol_accepted",
        "sender_id": str(event.get_self_id()),
        "persona_id": persona_id,
        "text": text,
        "mentions": [],
        "assets": [],
        "occurred_at": float(occurred_at),
    }
    if origin_source is not None:
        payload["origin_source"] = origin_source
    content = json.dumps(payload, ensure_ascii=False)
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


async def _run_prepare(hooks, db, sources, event, *, filler_turns: int = 0) -> ProviderRequest:
    """Prepare a real ProviderRequest through CompanionHooks with optional >20-turn scrollout."""
    contexts = []
    for idx in range(filler_turns):
        contexts.append({"role": "user", "content": f"日常闲聊第{idx}句，天气不错"})
        contexts.append({"role": "assistant", "content": f"嗯嗯，第{idx}轮收到了"})
    req = ProviderRequest(
        prompt=event.message_str,
        contexts=contexts,
        conversation=SimpleNamespace(
            cid="conv-m",
            history=json.dumps(contexts, ensure_ascii=False),
            persona_id=event.get_extra("_trace_persona_id"),
        ),
    )
    await hooks.prepare(event, req)
    return req


async def _attach_notes(context) -> CompanionNotes:
    context.companion_configuration.setdefault("memory", {}).update(
        {
            "memory_capture": {
                "enabled": True,
                "capture_user_messages": True,
                "capture_bot_responses": True,
                "extract_stable_facts": True,
            },
            "memory_tools": {
                "enable_note_tools": True,
                "enable_recall_tool": True,
                "enable_remember_tool": True,
            },
            "visibility": {"allow_self_timeline_everywhere": True},
        }
    )
    notes = CompanionNotes(context)
    notes.initialize()
    return notes


def _rand_token(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(4)}"


@pytest.mark.asyncio
async def test_m01_m02_confirmed_self_utterance_vs_unconfirmed_draft_after_25_turns(
    tmp_path: Path, monkeypatch
):
    """M01 & M02: Confirmed self utterance survives >20-turn scrollout; unconfirmed draft never enters."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    notes = await _attach_notes(ctx)
    try:
        tok_ok = _rand_token("薄荷松饼")
        tok_draft = _rand_token("未送达草稿榴莲")
        t0 = datetime(2026, 12, 15, 10, 0, tzinfo=TZ_SH).timestamp()
        t_later = datetime(2026, 12, 17, 14, 0, tzinfo=TZ_SH).timestamp()

        ev_seed = _make_qq_event(
            ctx, OWNER_DM, message_id="m01-u1", sender_id=OWNER_ID, text="你平时喜欢什么小点心？"
        )
        u1_rev = await seed_real_source(
            db, sources, ev_seed, "m01-u1", sender_id=OWNER_ID, text=ev_seed.message_str, occurred_at=t0
        )
        # Confirmed segment 1 (protocol_accepted)
        await _seed_confirmed_self_utterance(
            db,
            sources,
            ev_seed,
            "m01-b1",
            text=f"我自己特别喜欢吃{tok_ok}，配温牛奶刚刚好。",
            occurred_at=t0 + 5,
            origin_source={"message_id": "m01-u1", "revision": u1_rev},
        )
        # Unconfirmed segment 2: NOT protocol_accepted (only a non-protocol draft / allowed=False)
        await _seed_confirmed_self_utterance(
            db,
            sources,
            ev_seed,
            "m01-b2-unconfirmed",
            text=f"其实我还偷偷想吃{tok_draft}。",
            occurred_at=t0 + 6,
            allowed=False,
        )

        # 25 filler turns scroll the earlier exchange completely out of request.contexts
        ev_ask = _make_qq_event(
            ctx,
            OWNER_DM,
            message_id="m01-u2",
            sender_id=OWNER_ID,
            text=f"你还记得自己之前提过喜欢{tok_ok}还是{tok_draft}吗？",
        )
        await seed_real_source(
            db, sources, ev_ask, "m01-u2", sender_id=OWNER_ID, text=ev_ask.message_str, occurred_at=t_later
        )
        req = await _run_prepare(hooks, db, sources, ev_ask, filler_turns=25)
        memo = _request_evidence_text(req)

        # Confirmed self-utterance MUST enter ProviderRequest clearly attributed to self
        assert tok_ok in memo
        assert "自己曾说过" in memo
        assert f"subject={SELF_ID}=自己" in memo
        # Unconfirmed draft MUST NOT enter ProviderRequest
        assert tok_draft not in memo
        # Recent filler history must not contain tok_ok (proving recall, not recent window)
        assert tok_ok not in json.dumps(req.contexts, ensure_ascii=False)
    finally:
        await notes.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_m03_m04_m12_subject_isolation_third_party_and_owner_opinion_change(
    tmp_path: Path, monkeypatch
):
    """M03, M04, M12: Cat pref vs Owner pref stay distinct; 3rd-party guess rejected; owner change preserves cat pref."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    notes = await _attach_notes(ctx)
    try:
        cat_tok = _rand_token("海盐焦糖")
        owner_tok_v1 = _rand_token("美式黑咖")
        owner_tok_v2 = _rand_token("桂花乌龙")
        third_tok = _rand_token("猜你爱香菜")
        t0 = datetime(2026, 12, 16, 11, 0, tzinfo=TZ_SH).timestamp()

        # Owner states preference v1
        ev_u1 = _make_qq_event(
            ctx, OWNER_DM, message_id="m03-u1", sender_id=OWNER_ID, text=f"我平时最喜欢喝{owner_tok_v1}。"
        )
        await seed_real_source(
            db, sources, ev_u1, "m03-u1", sender_id=OWNER_ID, text=ev_u1.message_str, occurred_at=t0
        )
        await _run_prepare(hooks, db, sources, ev_u1)
        prep_u1 = ev_u1.get_extra("_companion_prepared")
        r_owner = await companion.remember(
            ev_u1,
            prep_u1,
            [
                {
                    "key": "drink_owner",
                    "operation": "remember",
                    "content": f"主人喜欢喝{owner_tok_v1}",
                    "source_ids": ["m03-u1"],
                    "subject_id": OWNER_ID,
                    "author_id": OWNER_ID,
                    "memory_type": "preference",
                }
            ],
            automatic=True,
        )
        assert r_owner and r_owner[0]["state"] == "committed"
        owner_mem_id = r_owner[0]["memory_id"]

        # Cat states her own preference (confirmed self-utterance)
        await _seed_confirmed_self_utterance(
            db,
            sources,
            ev_u1,
            "m03-b1",
            text=f"我自己的话更喜欢{cat_tok}。",
            occurred_at=t0 + 10,
        )
        # Also test explicit self-subject memory grounded in confirmed self-utterance
        await companion.memory_tools.source(ev_u1, "m03-b1") if hasattr(companion, "memory_tools") else None

        # M04: Third party in group guesses cat's preference -> automatic preference MUST reject!
        ev_grp = _make_qq_event(
            ctx,
            GROUP_WIN,
            message_id="m04-g1",
            sender_id=FRIEND_SAME_NAME_ID,
            text=f"我觉得猫猫肯定最喜欢{third_tok}。",
        )
        await seed_real_source(
            db,
            sources,
            ev_grp,
            "m04-g1",
            sender_id=FRIEND_SAME_NAME_ID,
            text=ev_grp.message_str,
            occurred_at=t0 + 20,
        )
        await _run_prepare(hooks, db, sources, ev_grp)
        prep_g = ev_grp.get_extra("_companion_prepared")
        r_third = await companion.remember(
            ev_grp,
            prep_g,
            [
                {
                    "key": "guess_cat_pref",
                    "operation": "remember",
                    "content": f"猫猫喜欢{third_tok}",
                    "source_ids": ["m04-g1"],
                    "subject_id": SELF_ID,
                    "author_id": FRIEND_SAME_NAME_ID,
                    "memory_type": "preference",
                }
            ],
            automatic=True,
        )
        assert list(r_third) == []

        # M12: Owner changes preference from v1 -> v2; cat's own preference MUST remain intact!
        ev_u2 = _make_qq_event(
            ctx,
            OWNER_DM,
            message_id="m12-u2",
            sender_id=OWNER_ID,
            text=f"我现在更喜欢喝{owner_tok_v2}了，不怎么喝{owner_tok_v1}了。",
        )
        await seed_real_source(
            db, sources, ev_u2, "m12-u2", sender_id=OWNER_ID, text=ev_u2.message_str, occurred_at=t0 + 3600
        )
        await _run_prepare(hooks, db, sources, ev_u2)
        prep_u2 = ev_u2.get_extra("_companion_prepared")
        r_rev = await companion.remember(
            ev_u2,
            prep_u2,
            [
                {
                    "key": "drink_owner",
                    "operation": "revise",
                    "memory_id": owner_mem_id,
                    "expected_revision": 1,
                    "revision_kind": "revision",
                    "content": f"主人现在喜欢喝{owner_tok_v2}",
                    "source_ids": ["m12-u2"],
                    "subject_id": OWNER_ID,
                    "author_id": OWNER_ID,
                    "memory_type": "preference",
                }
            ],
            automatic=True,
        )
        assert r_rev and r_rev[0]["state"] == "committed"

        # Verify ProviderRequest shows BOTH with distinct subjects & zero third-party pollution
        ev_q = _make_qq_event(
            ctx,
            OWNER_DM,
            message_id="m03-q",
            sender_id=OWNER_ID,
            text=f"我们俩分别喜欢什么呀？{cat_tok}和{owner_tok_v2}和{third_tok}",
        )
        await seed_real_source(
            db, sources, ev_q, "m03-q", sender_id=OWNER_ID, text=ev_q.message_str, occurred_at=t0 + 7200
        )
        req = await _run_prepare(hooks, db, sources, ev_q, filler_turns=22)
        memo = _request_evidence_text(req)
        assert cat_tok in memo
        assert owner_tok_v2 in memo
        assert f"subject={SELF_ID}=自己" in memo
        assert f"subject={OWNER_ID}=主人" in memo
        assert f"changed_from=主人喜欢喝{owner_tok_v1}" in memo
        assert third_tok not in memo
    finally:
        await notes.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_m05_m06_m07_m08_notes_revision_correction_retraction_and_modality(
    tmp_path: Path, monkeypatch
):
    """M05, M06, M07, M08: Self life note, changed-mind vs misheard correction, retraction, and modalities."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    notes = await _attach_notes(ctx)
    try:
        t0 = datetime(2026, 12, 16, 9, 0, tzinfo=TZ_SH).timestamp()
        note_tok = _rand_token("窗边雨声观察")
        old_mind = _rand_token("靛蓝颜料")
        new_mind = _rand_token("苔绿颜料")
        misheard = _rand_token("误听萝卜")
        fixed_real = _rand_token("实为螺蛳")
        retract_tok = _rand_token("撤回甜瓜")
        dream_tok = _rand_token("梦里云鲸")
        plan_tok = _rand_token("打算去植物园")
        joke_tok = _rand_token("开玩笑称霸厨房")

        # M05: Self-authored note via CompanionNotes.operate in owner DM
        ev_n = _make_qq_event(
            ctx, OWNER_DM, message_id="m05-u1", sender_id=OWNER_ID, text="今天画画怎么样？"
        )
        await seed_real_source(
            db, sources, ev_n, "m05-u1", sender_id=OWNER_ID, text=ev_n.message_str, occurred_at=t0
        )
        await _run_prepare(hooks, db, sources, ev_n)
        prep_n = ev_n.get_extra("_companion_prepared")
        created_note = await notes.operate(
            ev_n, prep_n, "create", title="今日调色手记", content=f"记录一下{note_tok}的光影变化"
        )
        assert created_note["ok"] is True

        # M06a (changed mind = revision), M06b (misheard = correction), M07 (retraction), M08 (modalities)
        ev_u = _make_qq_event(
            ctx,
            OWNER_DM,
            message_id="m06-u1",
            sender_id=OWNER_ID,
            text=f"记一下：{old_mind}、{misheard}、{retract_tok}、{dream_tok}、{plan_tok}、{joke_tok}",
        )
        await seed_real_source(
            db, sources, ev_u, "m06-u1", sender_id=OWNER_ID, text=ev_u.message_str, occurred_at=t0 + 60
        )
        await _run_prepare(hooks, db, sources, ev_u)
        prep_u = ev_u.get_extra("_companion_prepared")
        r_init = await companion.remember(
            ev_u,
            prep_u,
            [
                {
                    "key": "cat_color",
                    "operation": "remember",
                    "content": f"自己喜欢{old_mind}",
                    "source_ids": ["m06-u1"],
                    "subject_id": SELF_ID,
                    "author_id": SELF_ID,
                    "memory_type": "preference",
                    "occurred_at": datetime.fromtimestamp(t0 + 60, TZ_SH).isoformat(),
                },
                {
                    "key": "cat_dish",
                    "operation": "remember",
                    "content": f"自己喜欢{misheard}",
                    "source_ids": ["m06-u1"],
                    "subject_id": SELF_ID,
                    "author_id": SELF_ID,
                    "memory_type": "observation",
                    "occurred_at": datetime.fromtimestamp(t0 + 60, TZ_SH).isoformat(),
                },
                {
                    "key": "cat_fruit",
                    "operation": "remember",
                    "content": f"自己喜欢{retract_tok}",
                    "source_ids": ["m06-u1"],
                    "subject_id": SELF_ID,
                    "author_id": SELF_ID,
                    "memory_type": "preference",
                },
                {
                    "key": "cat_dream",
                    "operation": "remember",
                    "content": f"梦见了{dream_tok}",
                    "source_ids": ["m06-u1"],
                    "subject_id": SELF_ID,
                    "reality_level": "dream",
                    "memory_type": "event",
                },
                {
                    "key": "cat_plan",
                    "operation": "remember",
                    "content": f"有空{plan_tok}",
                    "source_ids": ["m06-u1"],
                    "subject_id": SELF_ID,
                    "reality_level": "plan",
                    "memory_type": "event",
                },
                {
                    "key": "cat_joke",
                    "operation": "remember",
                    "content": f"随口说了{joke_tok}",
                    "source_ids": ["m06-u1"],
                    "subject_id": SELF_ID,
                    "reality_level": "joke",
                    "memory_type": "observation",
                },
            ],
        )
        id_color, id_dish, id_fruit = r_init[0]["memory_id"], r_init[1]["memory_id"], r_init[2]["memory_id"]

        ev_upd = _make_qq_event(
            ctx,
            OWNER_DM,
            message_id="m06-u2",
            sender_id=OWNER_ID,
            text=f"更新一下：{new_mind}、{fixed_real}",
        )
        await seed_real_source(
            db, sources, ev_upd, "m06-u2", sender_id=OWNER_ID, text=ev_upd.message_str, occurred_at=t0 + 600
        )
        await _run_prepare(hooks, db, sources, ev_upd)
        prep_upd = ev_upd.get_extra("_companion_prepared")
        await companion.remember(
            ev_upd,
            prep_upd,
            [
                {
                    "key": "cat_color",
                    "operation": "revise",
                    "memory_id": id_color,
                    "expected_revision": 1,
                    "revision_kind": "revision",
                    "content": f"自己现在更喜欢{new_mind}",
                    "source_ids": ["m06-u2"],
                    "subject_id": SELF_ID,
                    "memory_type": "preference",
                    "occurred_at": datetime.fromtimestamp(t0 + 600, TZ_SH).isoformat(),
                },
                {
                    "key": "cat_dish",
                    "operation": "revise",
                    "memory_id": id_dish,
                    "expected_revision": 1,
                    "revision_kind": "correction",
                    "content": f"实际说的是{fixed_real}",
                    "source_ids": ["m06-u2"],
                    "subject_id": SELF_ID,
                    "memory_type": "observation",
                    "occurred_at": datetime.fromtimestamp(t0 + 600, TZ_SH).isoformat(),
                },
                {
                    "key": "cat_fruit",
                    "operation": "retract",
                    "memory_id": id_fruit,
                    "expected_revision": 1,
                    "revision_kind": "retraction",
                    "content": "",
                    "source_ids": ["m06-u2"],
                    "subject_id": SELF_ID,
                    "memory_type": "preference",
                },
            ],
        )

        # Verify M05 note recall
        ev_q5 = _make_qq_event(ctx, OWNER_DM, message_id="m05-q", sender_id=OWNER_ID, text=f"{note_tok}")
        await seed_real_source(db, sources, ev_q5, "m05-q", sender_id=OWNER_ID, text=ev_q5.message_str, occurred_at=t0 + 900)
        memo5 = _request_evidence_text(await _run_prepare(hooks, db, sources, ev_q5, filler_turns=21))
        assert note_tok in memo5 and "今日调色手记" in memo5

        # Verify M06a revision keeps old -> new history when queried by old_mind
        ev_q6a = _make_qq_event(ctx, OWNER_DM, message_id="m06a-q", sender_id=OWNER_ID, text=f"你之前不是喜欢{old_mind}吗？")
        await seed_real_source(db, sources, ev_q6a, "m06a-q", sender_id=OWNER_ID, text=ev_q6a.message_str, occurred_at=t0 + 910)
        memo6a = _request_evidence_text(await _run_prepare(hooks, db, sources, ev_q6a, filler_turns=21))
        assert new_mind in memo6a and f"changed_from=自己喜欢{old_mind}" in memo6a

        # Verify M06b correction removes misheard word from active recall AND as_of walk,
        # while M06a non-redacted revision DOES still resolve to rev 1 at historical as_of!
        ev_q6b = _make_qq_event(ctx, OWNER_DM, message_id="m06b-q", sender_id=OWNER_ID, text=f"{misheard}")
        await seed_real_source(db, sources, ev_q6b, "m06b-q", sender_id=OWNER_ID, text=ev_q6b.message_str, occurred_at=t0 + 920)
        rows_old_hist = await companion.memory.recall(ev_q6b, old_mind, as_of=t0 + 120)
        assert any(old_mind in r.get("content", "") for r in rows_old_hist)
        rows_misheard = await companion.memory.recall(ev_q6b, misheard, as_of=t0 + 120)
        assert all(misheard not in r.get("content", "") for r in rows_misheard)
        rows_fixed = await companion.recall(ev_q6b, fixed_real)
        assert any(fixed_real in r.get("content", "") and r.get("revision_kind") == "correction" for r in rows_fixed)

        # Verify M07 retraction vanishes without creating opposite preference
        rows_ret = await companion.recall(ev_q6b, retract_tok)
        assert rows_ret == []

        # Verify M08 modalities explicitly labeled in ProviderRequest
        ev_q8 = _make_qq_event(
            ctx, OWNER_DM, message_id="m08-q", sender_id=OWNER_ID, text=f"{dream_tok} {plan_tok} {joke_tok}"
        )
        await seed_real_source(db, sources, ev_q8, "m08-q", sender_id=OWNER_ID, text=ev_q8.message_str, occurred_at=t0 + 930)
        memo8 = _request_evidence_text(await _run_prepare(hooks, db, sources, ev_q8, filler_turns=21))
        assert dream_tok in memo8 and "reality=dream" in memo8
        assert plan_tok in memo8 and "reality=plan" in memo8
        assert joke_tok in memo8 and "reality=joke" in memo8
    finally:
        await notes.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_m09_m10_m11_m14_isolation_persona_account_revocation_and_owner_switch(
    tmp_path: Path, monkeypatch
):
    """M09, M10, M11, M14: Strict window/group/persona/account/owner-switch isolation + revocation."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    notes = await _attach_notes(ctx)
    try:
        t0 = datetime(2026, 12, 16, 14, 0, tzinfo=TZ_SH).timestamp()
        dm_secret = _rand_token("私聊秘密樱桃")
        dm_note_tok = _rand_token("私聊便笺折纸")
        grp_a_tok = _rand_token("群甲秘密风筝")
        grp_note_tok = _rand_token("群甲笔记灯笼")

        # Seed Owner DM utterance + Owner DM note
        ev_dm = _make_qq_event(ctx, OWNER_DM, message_id="m09-dm1", sender_id=OWNER_ID, text="悄悄聊一句")
        dm_u_rev = await seed_real_source(
            db, sources, ev_dm, "m09-dm1", sender_id=OWNER_ID, text=ev_dm.message_str, occurred_at=t0
        )
        await _seed_confirmed_self_utterance(
            db,
            sources,
            ev_dm,
            "m09-dm-b1",
            text=f"只在私聊里提过{dm_secret}。",
            occurred_at=t0 + 5,
            origin_source={"message_id": "m09-dm1", "revision": dm_u_rev},
        )
        await _run_prepare(hooks, db, sources, ev_dm)
        dm_note = await notes.operate(
            ev_dm, ev_dm.get_extra("_companion_prepared"), "create", title="私聊心事", content=dm_note_tok
        )
        assert dm_note["ok"] is True

        # Seed Group A utterance + Group A note
        ev_ga = _make_qq_event(ctx, GROUP_WIN, message_id="m09-ga1", sender_id=FRIEND_SAME_NAME_ID, text="群里聊聊")
        await seed_real_source(
            db, sources, ev_ga, "m09-ga1", sender_id=FRIEND_SAME_NAME_ID, text=ev_ga.message_str, occurred_at=t0 + 10
        )
        await _seed_confirmed_self_utterance(
            db, sources, ev_ga, "m09-ga-b1", text=f"群甲里说过{grp_a_tok}。", occurred_at=t0 + 15
        )
        await _run_prepare(hooks, db, sources, ev_ga)
        ga_note = await notes.operate(
            ev_ga, ev_ga.get_extra("_companion_prepared"), "create", title="群甲观察", content=grp_note_tok
        )
        assert ga_note["ok"] is True

        # M09a: Group A MUST NOT see Owner DM utterance or Owner DM note
        ev_ga_q = _make_qq_event(
            ctx, GROUP_WIN, message_id="m09-ga-q", sender_id=OWNER_ID, text=f"{dm_secret} {dm_note_tok}"
        )
        await seed_real_source(db, sources, ev_ga_q, "m09-ga-q", sender_id=OWNER_ID, text=ev_ga_q.message_str, occurred_at=t0 + 30)
        memo_ga = _request_evidence_text(await _run_prepare(hooks, db, sources, ev_ga_q, filler_turns=21))
        assert dm_secret not in memo_ga and dm_note_tok not in memo_ga

        # M09b: Group B and Friend DM MUST NOT see Group A or Owner DM material
        for dom, sender, mid in (
            (GROUP_B_WIN, FRIEND_SAME_NAME_ID, "m09-gb-q"),
            (FRIEND_DM, FRIEND_SAME_NAME_ID, "m09-fr-q"),
        ):
            ev_other = _make_qq_event(
                ctx, dom, message_id=mid, sender_id=sender, text=f"{dm_secret} {dm_note_tok} {grp_a_tok} {grp_note_tok}"
            )
            await seed_real_source(db, sources, ev_other, mid, sender_id=sender, text=ev_other.message_str, occurred_at=t0 + 40)
            memo_other = _request_evidence_text(await _run_prepare(hooks, db, sources, ev_other, filler_turns=21))
            for forbidden in (dm_secret, dm_note_tok, grp_a_tok, grp_note_tok):
                assert forbidden not in memo_other

        # M10: Different persona or different bot account MUST NOT see Owner DM utterance or note
        for dom, mid, acct, persona in (
            (OTHER_PERSONA_DM, "m10-p", SELF_ID, "OtherCat"),
            (OTHER_ACCOUNT_DM, "m10-a", "101", PERSONA),
        ):
            ev_iso = _make_qq_event(ctx, dom, message_id=mid, sender_id=OWNER_ID, text=f"{dm_secret} {dm_note_tok}")
            ev_iso.get_self_id = lambda a=acct: a
            ev_iso.set_extra("_trace_persona_id", persona)
            await seed_real_source(db, sources, ev_iso, mid, sender_id=OWNER_ID, text=ev_iso.message_str, occurred_at=t0 + 50)
            memo_iso = _request_evidence_text(await _run_prepare(hooks, db, sources, ev_iso, filler_turns=21))
            assert dm_secret not in memo_iso and dm_note_tok not in memo_iso

        # M14: Switch configured owner from 200 -> 201; new owner 201 MUST NOT read Owner A's note or utterance
        ctx.companion_configuration["identity"]["owner_ids"] = [FRIEND_SAME_NAME_ID]
        ev_new_owner = _make_qq_event(
            ctx, FRIEND_DM, message_id="m14-b", sender_id=FRIEND_SAME_NAME_ID, text=f"{dm_secret} {dm_note_tok}"
        )
        await seed_real_source(
            db, sources, ev_new_owner, "m14-b", sender_id=FRIEND_SAME_NAME_ID, text=ev_new_owner.message_str, occurred_at=t0 + 60
        )
        memo_new_owner = _request_evidence_text(await _run_prepare(hooks, db, sources, ev_new_owner, filler_turns=21))
        assert dm_secret not in memo_new_owner and dm_note_tok not in memo_new_owner
        ctx.companion_configuration["identity"]["owner_ids"] = [OWNER_ID]

        # Positive check before M11 revocation: Owner A CAN see both dm_secret and dm_note_tok
        ev_pos = _make_qq_event(ctx, OWNER_DM, message_id="m11-pos", sender_id=OWNER_ID, text=f"{dm_secret} {dm_note_tok}")
        await seed_real_source(db, sources, ev_pos, "m11-pos", sender_id=OWNER_ID, text=ev_pos.message_str, occurred_at=t0 + 70)
        req_pos = await _run_prepare(hooks, db, sources, ev_pos, filler_turns=21)
        memo_pos = _request_evidence_text(req_pos)
        assert dm_secret in memo_pos and dm_note_tok in memo_pos

        # M11a: Explicit note delete removes note immediately (even while origin is still valid)
        dm_note2 = await notes.operate(
            ev_pos,
            ev_pos.get_extra("_companion_prepared"),
            "create",
            title="待删便笺",
            content="临时记一下很快删掉",
        )
        assert dm_note2["ok"] is True
        del_res = await notes.operate(
            ev_pos,
            ev_pos.get_extra("_companion_prepared"),
            "delete",
            memory_id=dm_note2["memory_id"],
        )
        assert del_res["deleted"] is True

        # M11b: Revoking origin_source m09-dm1 invalidates BOTH dependent self_utterance AND derived dm_note!
        async with db.get_db() as session:
            head = await session.get(SourceHead, (sources._scope(ev_dm), "m09-dm1"))
            head.allowed = False
            await session.commit()

        ev_after = _make_qq_event(ctx, OWNER_DM, message_id="m11-after", sender_id=OWNER_ID, text=f"{dm_secret} {dm_note_tok} 临时记一下很快删掉")
        await seed_real_source(db, sources, ev_after, "m11-after", sender_id=OWNER_ID, text=ev_after.message_str, occurred_at=t0 + 80)
        memo_after = _request_evidence_text(await _run_prepare(hooks, db, sources, ev_after, filler_turns=21))
        assert dm_secret not in memo_after and dm_note_tok not in memo_after and "临时记一下很快删掉" not in memo_after
    finally:
        await notes.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_m13_m15_m16_single_origin_dedupe_keyed_self_memory_and_restart_temporal(
    tmp_path: Path, monkeypatch
):
    """M13, M15, M16: Same-witness dedupe, self-subject keyed behavior survival, and restart + cross-day recall."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    notes = await _attach_notes(ctx)
    tok_dedupe = _rand_token("柚子雪酪")
    tok_beh = _rand_token("熬夜听雨习惯")
    tok_yest = _rand_token("昨日银杏叶")
    t_yest = datetime(2026, 12, 16, 15, 30, tzinfo=TZ_SH).timestamp()
    t_today = datetime(2026, 12, 17, 16, 0, tzinfo=TZ_SH).timestamp()
    try:
        ev_y = _make_qq_event(ctx, OWNER_DM, message_id="m16-u1", sender_id=OWNER_ID, text="昨天下午在做什么？")
        u_rev = await seed_real_source(
            db, sources, ev_y, "m16-u1", sender_id=OWNER_ID, text=ev_y.message_str, occurred_at=t_yest
        )
        await _seed_confirmed_self_utterance(
            db,
            sources,
            ev_y,
            "m16-b1",
            text=f"我昨天夹了一片{tok_yest}，还顺口提了喜欢{tok_dedupe}。",
            occurred_at=t_yest + 12,
            origin_source={"message_id": "m16-u1", "revision": u_rev},
        )
        # Curated memory citing the exact same confirmed witness m16-b1 (M13)
        await _run_prepare(hooks, db, sources, ev_y)
        prep_y = ev_y.get_extra("_companion_prepared")
        # Extend prepared sources with m16-b1 via real read_source path
        from dataclasses import replace

        from astrbot.core.companion.evidence import PreparedSource

        b1_src = await sources.read(ev_y, "m16-b1")
        prep_with_b1 = replace(
            prep_y, sources=(*prep_y.sources, PreparedSource.from_source("m16-b1", b1_src))
        )
        await companion.remember(
            ev_y,
            prep_with_b1,
            [
                {
                    "key": "cat_sorbet",
                    "operation": "remember",
                    "content": f"自己喜欢{tok_dedupe}",
                    "source_ids": ["m16-b1"],
                    "subject_id": SELF_ID,
                    "author_id": SELF_ID,
                    "memory_type": "preference",
                    "occurred_at": datetime.fromtimestamp(t_yest + 12, TZ_SH).isoformat(),
                },
                {
                    "key": "self_night_habit",
                    "operation": "remember",
                    "content": f"自己有{tok_beh}",
                    "source_ids": ["m16-b1"],
                    "subject_id": SELF_ID,
                    "memory_type": "behavior",
                    "occurred_at": datetime.fromtimestamp(t_yest + 12, TZ_SH).isoformat(),
                },
            ],
        )

        # M13: for_injection dedupes curated memory + raw self_utterance sharing witness m16-b1
        trace: list[dict] = []
        ev_ded = _make_qq_event(ctx, OWNER_DM, message_id="m13-q", sender_id=OWNER_ID, text=f"你喜欢{tok_dedupe}吗？")
        await seed_real_source(db, sources, ev_ded, "m13-q", sender_id=OWNER_ID, text=ev_ded.message_str, occurred_at=t_today)
        recalled = await companion.memory.recall(
            ev_ded, tok_dedupe, for_injection=True, trace_out=trace
        )
        matching_dedupe = [r for r in recalled if tok_dedupe in r.get("content", "")]
        assert len(matching_dedupe) == 1
        assert matching_dedupe[0]["memory_type"] == "preference"
        assert any(
            t["id"] == "self_utt:m16-b1" and t["drop_reason"] == "same_source_fact"
            for t in trace
        )

        # M15: self-subject keyed behavior survives in private DM alongside owner
        recalled_beh = await companion.recall(ev_ded, tok_beh, for_injection=True)
        assert any(tok_beh in r.get("content", "") and r.get("subject_id") == SELF_ID for r in recalled_beh)
    finally:
        await notes.close()
        await soul.close()
        await db.engine.dispose()

    # M16: Full cold restart (brand new SQLiteDatabase, SourceManager, CompanionManager, CompanionNotes, CompanionHooks)
    db2, sources2, companion2, soul2, hooks2, refs2 = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx2 = companion2.context
    notes2 = await _attach_notes(ctx2)
    try:
        ev_restart = _make_qq_event(
            ctx2,
            OWNER_DM,
            message_id="m16-after-restart",
            sender_id=OWNER_ID,
            text=f"昨天你说了什么关于{tok_yest}的事？",
        )
        await seed_real_source(
            db2,
            sources2,
            ev_restart,
            "m16-after-restart",
            sender_id=OWNER_ID,
            text=ev_restart.message_str,
            occurred_at=t_today + 60,
        )
        # Recall with explicit yesterday temporal query using today's clock
        rows_yest = await companion2.recall(
            ev_restart,
            ev_restart.message_str,
            now=datetime.fromtimestamp(t_today + 60, TZ_SH),
            for_injection=True,
        )
        assert any(tok_yest in r.get("content", "") and r.get("subject_id") == SELF_ID for r in rows_yest)
        # Also verify full CompanionHooks.prepare after restart
        req2 = await _run_prepare(hooks2, db2, sources2, ev_restart, filler_turns=22)
        memo2 = _request_evidence_text(req2)
        assert tok_yest in memo2 and f"subject={SELF_ID}=自己" in memo2
    finally:
        await notes2.close()
        await soul2.close()
        await db2.engine.dispose()
