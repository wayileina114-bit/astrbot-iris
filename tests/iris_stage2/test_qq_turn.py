"""R2 / Q01 + Q02 (#04, #16, #18, #19, #20, #77, #78, #87, #89):
Real production QQ turn chain (SourceManager -> CompanionManager -> read_turn_view ->
resolve_turn_references -> CompanionHooks.prepare -> final ProviderRequest) + disconnect-and-fail proofs."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core import companion_hooks as ch_mod
from astrbot.core.companion.consolidation_schedule import build_domain_event
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.companion.memory_references import MemoryReferences
from astrbot.core.companion.soul.mood_physics import MoodVector
from astrbot.core.companion.soul.obsession_arcs import ObsessionEngine
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.db.po import SourceHead, SourceRevision
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceManager

OWNER_ID = "200"
FRIEND_SAME_NAME_ID = "201"
SELF_ID = "100"
PERSONA = "Gemini"
OWNER_DM = f'["aiocqhttp","default","{SELF_ID}","{PERSONA}","FriendMessage","{OWNER_ID}"]'
FRIEND_DM = f'["aiocqhttp","default","{SELF_ID}","{PERSONA}","FriendMessage","{FRIEND_SAME_NAME_ID}"]'
GROUP_WIN = f'["aiocqhttp","default","{SELF_ID}","{PERSONA}","GroupMessage","300"]'


async def build_real_qq_runtime(tmp_path: Path, monkeypatch, *, full_context=False):
    """Assemble real SQLiteDatabase + SourceManager + CompanionManager + SoulService + CompanionHooks."""
    db = SQLiteDatabase(str(tmp_path / "qq_stage2.db"))
    await db.initialize()
    if full_context:
        import asyncio
        import copy

        from astrbot.core.config.default import DEFAULT_CONFIG
        from astrbot.core.star.context import Context

        context = Context(
            event_queue=asyncio.Queue(),
            config=copy.deepcopy(DEFAULT_CONFIG),
            db=db,
            provider_manager=None,
            platform_manager=None,
            conversation_manager=None,
            message_history_manager=None,
            persona_manager=None,
            astrbot_config_mgr=None,
            knowledge_base_manager=None,
            cron_manager=None,
        )
        sources = context.sources
    else:
        sources = SourceManager(db)
        context = SimpleNamespace()
    # A cold production host locates desk_hub.json next to soul_state.db
    # before any request opens the management page.
    soul_path = tmp_path / ("desk/soul_state.db" if full_context else "soul_stage2.db")
    soul = SoulService(store=SoulStateStore(soul_path))

    async def read_source(message_id, *, event, revision=None):
        return await sources.read(event, message_id, revision=revision)

    vars(context).update(
        instance_id="stage2-inst",
        sources=sources,
        read_source=read_source,
        companion_soul=soul,
        companion_configuration={
            "identity": {"owner_ids": [OWNER_ID]},
            "memory": {
                "enabled": True,
                "memory_injection": {"enabled": True},
            },
        },
        get_config=lambda _origin=None: {"timezone": "Asia/Shanghai"},
    )
    companion = context.companion if full_context else CompanionManager(context)
    context.companion = companion
    refs = MemoryReferences(context)
    refs.initialize()
    context.memory_references = refs
    hooks = CompanionHooks(context)
    context.companion_hooks = hooks

    monkeypatch.setattr(ch_mod.HostSpeech, "configured_for", AsyncMock(return_value=None))
    return db, sources, companion, soul, hooks, refs


async def seed_real_source(
    db: SQLiteDatabase,
    sources: SourceManager,
    event,
    source_id: str,
    *,
    sender_id: str,
    text: str,
    sender_name: str = "",
    reply_to: list[str] | None = None,
    assets: list[dict] | None = None,
    occurred_at: float | None = None,
    allowed: bool = True,
) -> str:
    """Persist a real verifiable SourceHead + SourceRevision row into SQLite."""
    scope = sources._scope(event)
    payload: dict = {
        "source_kind": "platform_message",
        "sender_id": str(sender_id),
        "text": text,
        "mentions": [],
        "assets": assets or [],
    }
    if sender_name:
        payload["sender_name"] = sender_name
    if reply_to:
        payload["reply_to"] = list(reply_to)
    if occurred_at is not None:
        payload["occurred_at"] = float(occurred_at)
    content = json.dumps(payload, ensure_ascii=False)
    revision = hashlib.sha256(content.encode("utf-8")).hexdigest()
    async with db.get_db() as session:
        session.add(SourceHead(scope=scope, source_id=source_id, revision=revision, allowed=allowed))
        session.add(SourceRevision(scope=scope, source_id=source_id, revision=revision, content=content))
        await session.commit()
    return revision


def _make_qq_event(
    context,
    domain: str,
    *,
    message_id: str,
    sender_id: str,
    text: str,
    sender_name: str = "",
):
    event = build_domain_event(context, domain)
    event.message_obj.message_id = message_id
    event.message_obj.sender.user_id = str(sender_id)
    event.message_obj.sender.nickname = sender_name or str(sender_id)
    is_group = bool(event.get_group_id())
    event.message_obj.raw_message = (
        {
            "post_type": "message",
            "message_type": "group",
            "sub_type": "normal",
            "group_id": event.get_group_id(),
            "user_id": str(sender_id),
            "self_id": SELF_ID,
            "message_id": message_id,
        }
        if is_group
        else {
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "user_id": str(sender_id),
            "self_id": SELF_ID,
            "message_id": message_id,
        }
    )
    event.message_str = text
    event.get_message_str = lambda: text
    event.get_sender_id = lambda: str(sender_id)
    event.get_sender_name = lambda: sender_name or str(sender_id)
    event.get_self_id = lambda: SELF_ID
    event.set_extra("_trace_persona_id", PERSONA)
    return event


def _request_evidence_text(req: ProviderRequest) -> str:
    return "\n".join(
        str(getattr(part, "text", "") or "")
        for part in (req.extra_user_content_parts or ())
    )


@pytest.mark.asyncio
async def test_scope_reaches_last_request(tmp_path: Path, monkeypatch):
    """Q01 + E04 + #04: Real CompanionHooks.prepare calls CompanionManager.read_turn_view,
    reads real mood `last_updated_ts` (72h old -> stale, NOT now_ts) and obsession `started_at`/`stage_updated_at`,
    and isolates owner_private from same-nickname non-owner friend and group turns."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        now = time.time()
        old_mood_ts = now - 75 * 3600  # 75 hours ago -> MUST be flagged stale!
        mood = MoodVector(energy=0.65, warmth=0.72, curiosity=0.58, pout_level=0.1).to_dict()
        mood.update(
            {
                "persona_id": PERSONA,
                "owner_fatigue_est": 0.2,
                "restraint_mode": "normal",
                "last_updated_ts": old_mood_ts,
                "last_owner_msg_ts": old_mood_ts,
                "scope_tag": "owner_private",
            }
        )
        await soul.store.save_mood_state(mood)

        obs = ObsessionEngine(soul.store)
        priv_arc = await obs.on_project_start(
            persona_id=PERSONA,
            topic="OWNER_PRIVATE_ARC_Q01",
            now_ts=now - 5000,
            scope_tag="owner_private",
            initial_note="private sketch",
        )
        pub_arc = await obs.on_project_start(
            persona_id=PERSONA,
            topic="PUBLIC_LIFE_ARC_Q01",
            now_ts=now - 4000,
            scope_tag="public_life",
            initial_note="public sketch",
        )

        # 1. Owner DM turn
        ev_owner = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_owner_1",
            sender_id=OWNER_ID,
            sender_name="纸鸢",
            text="今晚在忙什么呀",
        )
        await seed_real_source(
            db, sources, ev_owner, "m_owner_1", sender_id=OWNER_ID, sender_name="纸鸢",
            text="今晚在忙什么呀", occurred_at=now - 1,
        )
        req_owner = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_owner, req_owner)

        tv_owner = ev_owner.get_extra("_companion_turn_view")
        assert tv_owner is not None, "read_turn_view MUST be invoked in production prepare()"
        assert tv_owner.scope.owner_verified is True
        assert tv_owner.scope.viewer_kind == "owner_private"
        # E04 freshness truth: 75h-old mood MUST have state='stale' and actual observed_at == old_mood_ts
        soul_sec = tv_owner.freshness["soul"]
        assert soul_sec.state == "stale"
        assert soul_sec.observed_at == pytest.approx(old_mood_ts, abs=1.0)
        assert soul_sec.last_success_at >= now - 5
        assert tv_owner.version_set["soul_mood"] != ""
        # Obsession arcs carry real started_at / last_evidence_at and include owner_private for owner
        owner_act_ids = {a.activity_id for a in tv_owner.active_activities}
        assert priv_arc["arc_id"] in owner_act_ids
        assert pub_arc["arc_id"] in owner_act_ids
        for a in tv_owner.active_activities:
            assert a.started_at is not None and a.started_at > 0
            assert a.last_evidence_at is not None and a.last_evidence_at > 0
        # Verify TurnView freshness + audience-scoped activities actually reach final ProviderRequest!
        owner_parts = _request_evidence_text(req_owner)
        assert "soul_freshness=stale" in owner_parts
        assert priv_arc["arc_id"] in owner_parts
        assert pub_arc["arc_id"] in owner_parts

        # 2. Same-nickname non-owner friend (#04) MUST NOT receive owner_private scope or private arc
        ev_friend = _make_qq_event(
            companion.context,
            FRIEND_DM,
            message_id="m_friend_1",
            sender_id=FRIEND_SAME_NAME_ID,
            sender_name="纸鸢",  # Exact same nickname as owner!
            text="今晚在忙什么呀",
        )
        await seed_real_source(
            db, sources, ev_friend, "m_friend_1", sender_id=FRIEND_SAME_NAME_ID, sender_name="纸鸢",
            text="今晚在忙什么呀", occurred_at=now,
        )
        req_friend = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_friend, req_friend)

        tv_friend = ev_friend.get_extra("_companion_turn_view")
        assert tv_friend is not None
        assert tv_friend.scope.owner_verified is False
        assert tv_friend.scope.viewer_kind == "friend_private"
        friend_act_ids = {a.activity_id for a in tv_friend.active_activities}
        assert priv_arc["arc_id"] not in friend_act_ids
        assert pub_arc["arc_id"] in friend_act_ids
        friend_parts = _request_evidence_text(req_friend)
        assert priv_arc["arc_id"] not in friend_parts
        assert pub_arc["arc_id"] in friend_parts

        # 3. Group turn with owner speaking MUST NOT leak owner_private arc into group TurnView or ProviderRequest
        ev_group = _make_qq_event(
            companion.context,
            GROUP_WIN,
            message_id="m_group_1",
            sender_id=OWNER_ID,
            sender_name="纸鸢",
            text="大家好",
        )
        await seed_real_source(
            db, sources, ev_group, "m_group_1", sender_id=OWNER_ID, sender_name="纸鸢",
            text="大家好", occurred_at=now,
        )
        req_group = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_group, req_group)

        tv_group = ev_group.get_extra("_companion_turn_view")
        assert tv_group is not None
        assert tv_group.scope.owner_verified is False
        assert tv_group.scope.viewer_kind == "group"
        assert priv_arc["arc_id"] not in {a.activity_id for a in tv_group.active_activities}
        group_parts = _request_evidence_text(req_group)
        assert priv_arc["arc_id"] not in group_parts

        # 4. Disconnect-and-fail control: stubbing `read_turn_view` MUST remove stale + activity facts from ProviderRequest
        # Drain any background mood-observe task from earlier turns before re-anchoring old_mood_ts
        import asyncio
        if getattr(hooks, "tasks", None):
            await asyncio.gather(*list(hooks.tasks), return_exceptions=True)
        await soul.store.save_mood_state(dict(mood))
        orig_read_tv = companion.read_turn_view

        async def _broken_tv(*args, **kwargs):
            return None

        monkeypatch.setattr(companion, "read_turn_view", _broken_tv)
        ev_owner_disc = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_owner_1",
            sender_id=OWNER_ID,
            sender_name="纸鸢",
            text="今晚在忙什么呀",
        )
        req_disc = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_owner_disc, req_disc)
        disc_parts = _request_evidence_text(req_disc)
        assert "soul_freshness=stale" not in disc_parts
        assert priv_arc["arc_id"] not in disc_parts

        # Restore -> drain background task from ev_owner_disc, re-anchor old_mood_ts, and verify facts reappear!
        if getattr(hooks, "tasks", None):
            await asyncio.gather(*list(hooks.tasks), return_exceptions=True)
        await soul.store.save_mood_state(dict(mood))
        monkeypatch.setattr(companion, "read_turn_view", orig_read_tv)
        ev_owner_restored = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_owner_1",
            sender_id=OWNER_ID,
            sender_name="纸鸢",
            text="今晚在忙什么呀",
        )
        req_restored = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_owner_restored, req_restored)
        restored_parts = _request_evidence_text(req_restored)
        assert "soul_freshness=stale" in restored_parts
        assert priv_arc["arc_id"] in restored_parts
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_reference_switch_changes_evidence_only(tmp_path: Path, monkeypatch):
    """Q02 + #19 + #89 + disconnect-and-fail: Switching ONLY reply_to between two multi-image messages
    changes the resolved ordinal reference and recall query reaching the final LLM request;
    disconnecting `resolve_turn_references` breaks the ordinal binding assertion."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        now = time.time()
        ev_seed = _make_qq_event(
            companion.context, OWNER_DM, message_id="seed", sender_id=OWNER_ID, text="seed"
        )
        rev_paint = await seed_real_source(
            db, sources, ev_seed, "msg_paintings", sender_id=OWNER_ID,
            text="三周前画的两张水彩 MARKER_PAINTING_GROUP",
            assets=[{"kind": "image", "position": 0}, {"kind": "image", "position": 1}],
            occurred_at=now - 21 * 86400,
        )
        rev_album = await seed_real_source(
            db, sources, ev_seed, "msg_album", sender_id=OWNER_ID,
            text="今天相册里的两张咖啡照片 MARKER_ALBUM_GROUP",
            assets=[{"kind": "image", "position": 0}, {"kind": "image", "position": 1}],
            occurred_at=now - 600,
        )

        async def _run_reply_turn(turn_id: str, reply_target: str):
            ev = _make_qq_event(
                companion.context, OWNER_DM, message_id=turn_id, sender_id=OWNER_ID, text="第二张真好看"
            )
            await seed_real_source(
                db, sources, ev, turn_id, sender_id=OWNER_ID, text="第二张真好看",
                reply_to=[reply_target], occurred_at=now,
            )
            req = ProviderRequest(
                conversation=SimpleNamespace(history="[]", persona_id=PERSONA),
                context_source_ids=(("msg_paintings", rev_paint), ("msg_album", rev_album)),
            )
            await hooks.prepare(ev, req)
            return ev, req

        # Group A: reply_to = msg_paintings
        ev_a, req_a = await _run_reply_turn("m_ask_a", "msg_paintings")
        text_a = _request_evidence_text(req_a)
        res_a = ev_a.get_extra("_companion_reference_resolution")
        assert res_a is not None
        assert res_a["resolved_target"]["source_id"] == "msg_paintings"
        assert res_a["resolved_part"] == ("msg_paintings", rev_paint, 1)
        assert "MARKER_PAINTING_GROUP" in (ev_a.get_extra("_companion_recall_query") or "")
        assert "引用指向消息 msg_paintings 第 2 项对象" in text_a

        # Group B: switch ONLY reply_to -> msg_album
        ev_b, req_b = await _run_reply_turn("m_ask_b", "msg_album")
        text_b = _request_evidence_text(req_b)
        res_b = ev_b.get_extra("_companion_reference_resolution")
        assert res_b is not None
        assert res_b["resolved_target"]["source_id"] == "msg_album"
        assert res_b["resolved_part"] == ("msg_album", rev_album, 1)
        assert "MARKER_ALBUM_GROUP" in (ev_b.get_extra("_companion_recall_query") or "")
        assert "引用指向消息 msg_album 第 2 项对象" in text_b
        assert "引用指向消息 msg_paintings" not in text_b

        # Negative control (disconnect-and-fail): stub resolve_turn_references -> None
        orig_resolver = ch_mod.resolve_turn_references
        monkeypatch.setattr(ch_mod, "resolve_turn_references", lambda *a, **kw: None)
        ev_dc, req_dc = await _run_reply_turn("m_ask_dc", "msg_paintings")
        text_dc = _request_evidence_text(req_dc)
        assert "引用指向消息 msg_paintings 第 2 项对象" not in text_dc

        # Restore and confirm recovery
        monkeypatch.setattr(ch_mod, "resolve_turn_references", orig_resolver)
        ev_rec, req_rec = await _run_reply_turn("m_ask_rec", "msg_paintings")
        assert "引用指向消息 msg_paintings 第 2 项对象" in _request_evidence_text(req_rec)
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_reported_speech_and_same_name_ambiguity_in_production_prepare(tmp_path: Path, monkeypatch):
    """Q02 + #18 + #20: Reported speech sets allow_long_term_attribution=False; same-name distinct
    senders in a group preserve ambiguity in the final LLM evidence memo without collapsing identities."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        now = time.time()
        # 1. Reported speech in DM
        ev_quote = _make_qq_event(
            companion.context, OWNER_DM, message_id="m_rep_1", sender_id=OWNER_ID,
            text="她说我明天去参加活动",
        )
        await seed_real_source(
            db, sources, ev_quote, "m_rep_1", sender_id=OWNER_ID,
            text="她说我明天去参加活动", occurred_at=now,
        )
        req_quote = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_quote, req_quote)
        res_q = ev_quote.get_extra("_companion_reference_resolution")
        assert res_q is not None
        assert res_q["in_quotation"] is True
        assert res_q["allow_long_term_attribution"] is False

        # 2. Same-name distinct senders in group (#20)
        ev_g_seed = _make_qq_event(
            companion.context, GROUP_WIN, message_id="g_seed", sender_id=OWNER_ID, text="seed"
        )
        rev_g1 = await seed_real_source(
            db, sources, ev_g_seed, "g_lin_1", sender_id="501", sender_name="小林",
            text="我带了蓝封面画册", occurred_at=now - 120,
        )
        rev_g2 = await seed_real_source(
            db, sources, ev_g_seed, "g_lin_2", sender_id="502", sender_name="小林",
            text="我带了黑胶唱片", occurred_at=now - 60,
        )
        ev_g_ask = _make_qq_event(
            companion.context, GROUP_WIN, message_id="g_ask", sender_id=OWNER_ID,
            text="小林刚才说的那个放哪了",
        )
        await seed_real_source(
            db, sources, ev_g_ask, "g_ask", sender_id=OWNER_ID,
            text="小林刚才说的那个放哪了", occurred_at=now,
        )
        req_g = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA),
            context_source_ids=(("g_lin_1", rev_g1), ("g_lin_2", rev_g2)),
        )
        await hooks.prepare(ev_g_ask, req_g)
        res_g = ev_g_ask.get_extra("_companion_reference_resolution")
        assert res_g is not None
        assert res_g["ambiguous"] is True
        assert res_g["ambiguity_reason"] == "same_name_distinct_senders"
        assert res_g["allow_long_term_attribution"] is False
        assert "存在同名但不同账号的多个候选对象，未合并归属" in _request_evidence_text(req_g)
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_89_four_variable_single_factor_differential_matrix(tmp_path: Path, monkeypatch):
    """#89: Fixed-sample single-variable differential matrix changing ONLY ONE of
    (1) subject/sender_id, (2) reply_to target, (3) anchor_date, or (4) delivery receipt,
    proving ONLY the corresponding downstream evidence changes while unrelated facts stay stable."""
    from datetime import datetime, timezone

    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        t_anchor_a = datetime(2030, 3, 10, 14, 0, tzinfo=timezone.utc).timestamp()
        ev_seed = _make_qq_event(
            companion.context, OWNER_DM, message_id="m89_stable", sender_id=OWNER_ID,
            text="阳台的薄荷今天长出新芽 STABLE_UNRELATED_MINT",
        )
        # Unrelated stable fact that MUST stay unchanged across all 4 perturbations
        await seed_real_source(
            db, sources, ev_seed, "m89_stable", sender_id=OWNER_ID,
            text="阳台的薄荷今天长出新芽 STABLE_UNRELATED_MINT", occurred_at=t_anchor_a - 3600,
        )
        await companion.remember(
            ev_seed,
            await companion.prepare(ev_seed),
            [{"type": "fact", "key": "mint", "content": "阳台的薄荷长出新芽 STABLE_UNRELATED_MINT", "source_ids": ["m89_stable"]}],
            automatic=False,
        )
        rev_opt1 = await seed_real_source(
            db, sources, ev_seed, "m89_opt1", sender_id=OWNER_ID,
            text="方案一：蓝色封面画册 TARGET_BLUE_ALBUM",
            assets=[{"kind": "image", "position": 0}, {"kind": "image", "position": 1}],
            occurred_at=t_anchor_a - 600,
        )
        rev_opt2 = await seed_real_source(
            db, sources, ev_seed, "m89_opt2", sender_id=OWNER_ID,
            text="方案二：红木画框 TARGET_RED_FRAME",
            assets=[{"kind": "image", "position": 0}, {"kind": "image", "position": 1}],
            occurred_at=t_anchor_a - 300,
        )

        # Factor 1: Change ONLY reply_to (opt1 vs opt2)
        async def _ask_reply(mid: str, reply_to: str, ts: float):
            ev = _make_qq_event(
                companion.context, OWNER_DM, message_id=mid, sender_id=OWNER_ID,
                text="就看刚才那组的第二张",
            )
            await seed_real_source(
                db, sources, ev, mid, sender_id=OWNER_ID,
                text="就看刚才那组的第二张", reply_to=(reply_to,), occurred_at=ts,
            )
            req = ProviderRequest(
                conversation=SimpleNamespace(history="[]", persona_id=PERSONA),
                context_source_ids=(("m89_opt1", rev_opt1), ("m89_opt2", rev_opt2)),
            )
            await hooks.prepare(ev, req)
            return _request_evidence_text(req)

        txt_r1 = await _ask_reply("m89_ask_r1", "m89_opt1", t_anchor_a)
        txt_r2 = await _ask_reply("m89_ask_r2", "m89_opt2", t_anchor_a + 1)
        assert "引用指向消息 m89_opt1 第 2 项对象" in txt_r1
        assert "引用指向消息 m89_opt2 第 2 项对象" not in txt_r1
        assert "引用指向消息 m89_opt2 第 2 项对象" in txt_r2
        assert "引用指向消息 m89_opt1 第 2 项对象" not in txt_r2
        assert "STABLE_UNRELATED_MINT" in txt_r1 and "STABLE_UNRELATED_MINT" in txt_r2

        # Factor 2: Change ONLY subject/sender_id (owner 200 vs same-nickname friend 201)
        ev_f_own = _make_qq_event(
            companion.context, OWNER_DM, message_id="m89_subj_own",
            sender_id=OWNER_ID, sender_name="纸鸢", text="阳台的薄荷怎么样了",
        )
        await seed_real_source(
            db, sources, ev_f_own, "m89_subj_own", sender_id=OWNER_ID, sender_name="纸鸢",
            text="阳台的薄荷怎么样了", occurred_at=t_anchor_a + 2,
        )
        req_own = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_f_own, req_own)

        ev_f_frd = _make_qq_event(
            companion.context, FRIEND_DM, message_id="m89_subj_frd",
            sender_id=FRIEND_SAME_NAME_ID, sender_name="纸鸢", text="阳台的薄荷怎么样了",
        )
        await seed_real_source(
            db, sources, ev_f_frd, "m89_subj_frd", sender_id=FRIEND_SAME_NAME_ID, sender_name="纸鸢",
            text="阳台的薄荷怎么样了", occurred_at=t_anchor_a + 2,
        )
        req_frd = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_f_frd, req_frd)
        assert "STABLE_UNRELATED_MINT" in _request_evidence_text(req_own)
        assert "STABLE_UNRELATED_MINT" not in _request_evidence_text(req_frd)

        # Factor 3: Change ONLY anchor_date (`occurred_at` of question) -> relative "昨天" resolves to different day
        now_ts = time.time()
        dt_a = datetime.fromtimestamp(now_ts - 6 * 86400, timezone.utc)
        dt_b = datetime.fromtimestamp(now_ts - 2 * 86400, timezone.utc)
        ev_mem_a = _make_qq_event(
            companion.context, OWNER_DM, message_id="m89_mem_a", sender_id=OWNER_ID,
            text="今天去了南湖公园 MARKER_ANCHOR_SOUTH_LAKE",
        )
        await seed_real_source(
            db, sources, ev_mem_a, "m89_mem_a", sender_id=OWNER_ID,
            text="今天去了南湖公园 MARKER_ANCHOR_SOUTH_LAKE", occurred_at=dt_a.timestamp() - 86400,
        )
        await companion.remember(
            ev_mem_a,
            await companion.prepare(ev_mem_a),
            [{
                "type": "event",
                "key": "trip_a",
                "content": "去了南湖公园 MARKER_ANCHOR_SOUTH_LAKE",
                "source_ids": ["m89_mem_a"],
            }],
            automatic=False,
        )
        ev_mem_b = _make_qq_event(
            companion.context, OWNER_DM, message_id="m89_mem_b", sender_id=OWNER_ID,
            text="今天去了北山植物园 MARKER_ANCHOR_NORTH_GARDEN",
        )
        await seed_real_source(
            db, sources, ev_mem_b, "m89_mem_b", sender_id=OWNER_ID,
            text="今天去了北山植物园 MARKER_ANCHOR_NORTH_GARDEN", occurred_at=dt_b.timestamp() - 86400,
        )
        await companion.remember(
            ev_mem_b,
            await companion.prepare(ev_mem_b),
            [{
                "type": "event",
                "key": "trip_b",
                "content": "去了北山植物园 MARKER_ANCHOR_NORTH_GARDEN",
                "source_ids": ["m89_mem_b"],
            }],
            automatic=False,
        )

        ev_d1 = _make_qq_event(
            companion.context, OWNER_DM, message_id="m89_d1", sender_id=OWNER_ID, text="昨天去了哪里"
        )
        await seed_real_source(
            db, sources, ev_d1, "m89_d1", sender_id=OWNER_ID, text="昨天去了哪里", occurred_at=dt_a.timestamp()
        )
        req_d1 = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_d1, req_d1)

        ev_d2 = _make_qq_event(
            companion.context, OWNER_DM, message_id="m89_d2", sender_id=OWNER_ID, text="昨天去了哪里"
        )
        await seed_real_source(
            db, sources, ev_d2, "m89_d2", sender_id=OWNER_ID, text="昨天去了哪里", occurred_at=dt_b.timestamp()
        )
        req_d2 = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_d2, req_d2)
        txt_d1 = _request_evidence_text(req_d1)
        txt_d2 = _request_evidence_text(req_d2)
        assert "MARKER_ANCHOR_SOUTH_LAKE" in txt_d1 and "MARKER_ANCHOR_NORTH_GARDEN" not in txt_d1
        assert "MARKER_ANCHOR_NORTH_GARDEN" in txt_d2 and "MARKER_ANCHOR_SOUTH_LAKE" not in txt_d2

        # Factor 4: Change ONLY real delivery receipt (accepted vs failed) -> assistant mood mirrors ONLY when delivered
        import asyncio
        import sqlite3
        from contextlib import closing

        ev_fail = _make_qq_event(
            companion.context, OWNER_DM, message_id="m89_rcpt_fail", sender_id=OWNER_ID, text="晚安"
        )
        await seed_real_source(
            db, sources, ev_fail, "m89_rcpt_fail", sender_id=OWNER_ID, text="晚安", occurred_at=now_ts - 10
        )
        req_fail = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_fail, req_fail)
        fut_fail = asyncio.get_running_loop().create_future()
        fut_fail.set_result(True)
        ev_fail.set_extra("_host_delivery_done", fut_fail)
        ev_fail.set_extra("_host_conversation_reply_accepted", False)
        await hooks._commit(ev_fail, {"life": {"mood": "开心"}}, reply_text="晚安喵", has_feedback=True)

        ev_ok = _make_qq_event(
            companion.context, OWNER_DM, message_id="m89_rcpt_ok", sender_id=OWNER_ID, text="晚安"
        )
        await seed_real_source(
            db, sources, ev_ok, "m89_rcpt_ok", sender_id=OWNER_ID, text="晚安", occurred_at=now_ts - 5
        )
        req_ok = ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        await hooks.prepare(ev_ok, req_ok)
        fut_ok = asyncio.get_running_loop().create_future()
        fut_ok.set_result(True)
        ev_ok.set_extra("_host_delivery_done", fut_ok)
        ev_ok.set_extra("_host_conversation_reply_accepted", True)
        await hooks._commit(ev_ok, {"life": {"mood": "开心"}}, reply_text="晚安喵", has_feedback=True)

        with closing(sqlite3.connect(soul.store.db_path)) as sdb:
            dedupe_ids = {
                row[0]
                for row in sdb.execute(
                    "SELECT event_id FROM vitality_event_dedupe WHERE kind='chat_affect' AND persona_id=?",
                    (PERSONA,),
                ).fetchall()
            }
        assert "chat_affect:m89_rcpt_fail" not in dedupe_ids
        assert "chat_affect:m89_rcpt_ok" in dedupe_ids
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
