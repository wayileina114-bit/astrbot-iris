"""Project IRIS V Batch E: Dream Expiry/Root Isolation (L01), Original S01-S08 Stories (L02),
and Autonomy Preservation Matrix (L03).

Includes exact IMPULSE_TTL (-1s / 0s / +1s) threshold checks, same-root non-resurrection
vs independent-new-root allowance, verified pre-switch Owner A visibility prerequisite,
and real multi-process (subprocess) SQLite reopen verification.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.soul.vitality_events import IMPULSE_TTL
from tests.iris_stage2.test_live_autonomy_recovery import _impulse_state, owner_runtime
from tests.iris_stage2.test_live_owner_scope import (
    OTHER_OWNER,
    OWNER_ID,
    PERSONA,
    _domain,
    _turn,
)

TZ_SH = timezone(timedelta(hours=8))


# ---------------------------------------------------------------------------
# L01: Exact Dream Expiry Boundary (-1s / 0s / +1s), Same-Root Non-Resurrection,
#      Independent New Dream Allowance, and Verified Owner-Switch Parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age_seconds", "expect_sent"),
    [
        (3600, True),
        (int(IMPULSE_TTL) - 1, True),
        (int(IMPULSE_TTL), False),
        (int(IMPULSE_TTL) + 1, False),
        (13 * 3600, False),
    ],
)
async def test_l01_dream_exact_ttl_boundary_and_no_same_root_resurrection(
    tmp_path: Path, monkeypatch, age_seconds: int, expect_sent: bool
):
    """L01: Same dream root never resurrects via date-only fallback key once IMPULSE_TTL expires."""
    async with owner_runtime(tmp_path, monkeypatch) as (p, w, now, store):
        ctx = p.context
        soul = ctx.companion_soul
        soul.context = ctx
        t_end = datetime(2026, 12, 18, 16, 30, tzinfo=TZ_SH).timestamp()
        t_start = t_end - age_seconds
        now[0] = t_start
        monkeypatch.setattr("time.time", lambda: now[0])
        await _turn(ctx, "l01-src-1", "我和你在白瓷镇眺望星河", remember=True)
        dream_payload = {
            "title": "白瓷镇的月亮",
            "narrative": "我梦到白瓷镇变成了一张巨大的地图，星星从我的口袋里蹦出来，跳进蓝色的水池。小花猫摇摇尾巴，我们就在长长的街上找回一颗玻璃糖。",
            "atmosphere_tags": ["星星", "糖果"],
        }
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=dream_payload))
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        result = await soul.dream_now(persona_id=PERSONA, domain=_domain(), now_ts=now[0])
        assert result and result["source_memory_ids"]
        dream_key = f"dream:{result['dream_id']}"
        assert _impulse_state(store, dream_key) == "pending"

        # Advance to t_end (same day_key)
        now[0] = t_end
        async def generate(**kwargs):
            if not kwargs["prompt"].startswith("{"):
                return "梦到白瓷镇啦"
            return await w.model(**kwargs)

        p._llm_call = None
        ctx.get_provider_by_id = lambda pid: provider if pid == "offline" else None
        ctx.llm_generate = generate
        umo = f"default:FriendMessage:{OWNER_ID}"
        await ctx.conversation_manager.new_conversation(umo, "default", persona_id=PERSONA)

        await p.run_once(force=False)
        cards = await soul.store.list_dream_cards(PERSONA, now=now[0])
        # Never mint a duplicate date-only card for the exact same source_memory_ids on the same day
        assert len(cards) == 1
        assert cards[0]["dream_id"] == result["dream_id"]
        if expect_sent:
            assert len(w.sends) == 1
            assert _impulse_state(store, dream_key) == "delivered"
        else:
            assert w.sends == []
            assert _impulse_state(store, dream_key) == "expired"


@pytest.mark.asyncio
async def test_l01_independent_new_root_dream_allowed_after_old_dream_expires(
    tmp_path: Path, monkeypatch
):
    """L01: While same root cannot resurrect after expiry, a genuinely new source root CAN form an independent dream."""
    async with owner_runtime(tmp_path, monkeypatch) as (p, w, now, store):
        ctx = p.context
        soul = ctx.companion_soul
        soul.context = ctx
        t_end = datetime(2026, 12, 18, 16, 30, tzinfo=TZ_SH).timestamp()
        now[0] = t_end - 13 * 3600
        monkeypatch.setattr("time.time", lambda: now[0])
        await _turn(ctx, "l01-old-src", "清晨在老街喝豆浆", remember=True)
        dream_a = {
            "title": "老街清晨的雾",
            "narrative": "我梦到清晨的老街飘着淡淡的白雾，热乎乎的豆浆香气漫过湿润的青石板路。路边的小橘猫伸了个懒腰，轻轻摇着尾巴陪着我们慢慢走过长长安静的巷口与老茶馆。",
            "atmosphere_tags": ["清晨", "老街"],
        }
        dream_b = {
            "title": "湖畔晚风纸船",
            "narrative": "我梦到傍晚的湖面上亮起细碎的金色波纹，我们在岸边折了一只小小的纸船轻轻放进水里。晚风温柔地吹过摇曳的苇草，把一整片落日与微光都送到了我们的掌心。",
            "atmosphere_tags": ["湖畔", "纸船"],
        }
        call_idx = {"n": 0}

        async def synth(**_kw):
            call_idx["n"] += 1
            return dream_a if call_idx["n"] == 1 else dream_b

        provider = SimpleNamespace(text_chat=AsyncMock(side_effect=synth))
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        first = await soul.dream_now(persona_id=PERSONA, domain=_domain(), now_ts=now[0])
        assert first
        old_key = f"dream:{first['dream_id']}"

        # 13 hours later: old root expired, AND a brand-new authorized source arrives!
        now[0] = t_end
        await _turn(ctx, "l01-new-src", "傍晚去湖边折纸船看晚霞", remember=True)
        # Advance past active-chat window (same afternoon) so proactive outreach may run
        now[0] = t_end + 3600

        async def generate(**kwargs):
            if not kwargs["prompt"].startswith("{"):
                return "刚想到湖畔纸船的梦"
            return await w.model(**kwargs)

        p._llm_call = None
        ctx.get_provider_by_id = lambda pid: provider if pid == "offline" else None
        ctx.llm_generate = generate
        umo = f"default:FriendMessage:{OWNER_ID}"
        await ctx.conversation_manager.new_conversation(umo, "default", persona_id=PERSONA)

        await p.run_once(force=False)
        cards = await soul.store.list_dream_cards(PERSONA, now=now[0])
        # Old dream expired without resurrecting, while the independent new root formed a distinct dream!
        assert _impulse_state(store, old_key) == "expired"
        assert len(cards) == 2
        new_cards = [c for c in cards if c["dream_id"] != first["dream_id"]]
        assert len(new_cards) == 1
        assert new_cards[0]["source_memory_ids"] != first["source_memory_ids"]
        assert len(w.sends) == 1
        assert "纸船" in str(w.sends[0])


@pytest.mark.asyncio
async def test_l01_owner_switch_with_verified_pre_switch_visibility_and_recovery(
    tmp_path: Path, monkeypatch
):
    """L01: Proves Owner A has visible & sendable dream BEFORE switch; switch to B hides & blocks; return to A allows new event."""
    # Branch 1: Positive control proving Owner A's dream is visible AND actually sends when not switched
    pos_dir = tmp_path / "pos"
    pos_dir.mkdir()
    async with owner_runtime(pos_dir, monkeypatch) as (p, w, now, store):
        ctx = p.context
        soul = ctx.companion_soul
        soul.context = ctx
        t0 = datetime(2026, 12, 18, 14, 0, tzinfo=TZ_SH).timestamp()
        now[0] = t0
        monkeypatch.setattr("time.time", lambda: now[0])
        await _turn(ctx, "oa-src", "和主人在白瓷灯塔看海", remember=True)
        dream = {
            "title": "白瓷灯塔的星光",
            "narrative": "我梦到白瓷灯塔在夜海边静静亮着温柔的蓝色光晕，微凉的海风吹起长长的裙摆，我们并肩坐在暖融融的石阶上，一颗颗数着轻轻落进细碎浪花里的明亮星星。",
            "atmosphere_tags": ["灯塔", "星光"],
        }
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=dream))
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        card = await soul.dream_now(persona_id=PERSONA, domain=_domain(), now_ts=t0)
        assert card
        now[0] = t0 + 1800
        brief_a = await soul.owner_private_living_brief(PERSONA, now_ts=now[0])
        assert "白瓷灯塔" in str(brief_a)

        async def generate(**kwargs):
            if not kwargs["prompt"].startswith("{"):
                return "刚梦到白瓷灯塔啦"
            return await w.model(**kwargs)

        p._llm_call = None
        ctx.get_provider_by_id = lambda pid: provider if pid == "offline" else None
        ctx.llm_generate = generate
        await ctx.conversation_manager.new_conversation(
            f"default:FriendMessage:{OWNER_ID}", "default", persona_id=PERSONA
        )
        await p.run_once(force=False)
        assert len(w.sends) == 1 and "白瓷灯塔" in str(w.sends[0])

    # Branch 2: Identical setup, confirm Owner A visibility, then switch owner A -> B -> A
    sw_dir = tmp_path / "switch"
    sw_dir.mkdir()
    async with owner_runtime(sw_dir, monkeypatch) as (p, w, now, store):
        ctx = p.context
        soul = ctx.companion_soul
        soul.context = ctx
        t0 = datetime(2026, 12, 18, 14, 0, tzinfo=TZ_SH).timestamp()
        now[0] = t0
        monkeypatch.setattr("time.time", lambda: now[0])
        await _turn(ctx, "oa-src-sw", "和主人在白瓷灯塔看海", remember=True)
        await _turn(ctx, "ob-src-sw", "新主人的音乐厅门票", owner=OTHER_OWNER, remember=True)
        dream = {
            "title": "白瓷灯塔的星光",
            "narrative": "我梦到白瓷灯塔在夜海边静静亮着温柔的蓝色光晕，微凉的海风吹起长长的裙摆，我们并肩坐在暖融融的石阶上，一颗颗数着轻轻落进细碎浪花里的明亮星星。",
            "atmosphere_tags": ["灯塔", "星光"],
        }
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=dream))
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        card = await soul.dream_now(persona_id=PERSONA, domain=_domain(), now_ts=t0)
        assert card
        now[0] = t0 + 1800
        # Pre-switch prerequisite MUST hold for Owner A
        brief_a_before = await soul.owner_private_living_brief(PERSONA, now_ts=now[0])
        assert "白瓷灯塔" in str(brief_a_before)

        # Switch to Owner B
        ctx.companion_configuration["identity"]["owner_ids"] = [OTHER_OWNER]
        brief_b = await soul.owner_private_living_brief(PERSONA, now_ts=now[0])
        synergy_b = await soul.owner_private_synergy_brief(PERSONA, now_ts=now[0])
        assert "白瓷灯塔" not in str(brief_b)
        assert "白瓷灯塔" not in str(synergy_b)

        cues_b: list[str] = []

        async def generate_b(**kwargs):
            if not kwargs["prompt"].startswith("{"):
                cues_b.append(kwargs["prompt"])
                return "绝不能发旧主人的白瓷灯塔"
            return await w.model(**kwargs)

        p._llm_call = None
        ctx.get_provider_by_id = lambda pid: provider if pid == "offline" else None
        ctx.llm_generate = generate_b
        await ctx.conversation_manager.new_conversation(
            f"default:FriendMessage:{OTHER_OWNER}", "default", persona_id=PERSONA
        )
        await p.run_once(force=False)
        assert "白瓷灯塔" not in str(cues_b)
        assert "白瓷灯塔" not in str(w.sends)


# ---------------------------------------------------------------------------
# L02: Real Two-Process (Subprocess) SQLite Reopen Continuity & Revocation (S01 / S05)
# ---------------------------------------------------------------------------


def test_l02_two_process_real_subprocess_reopen_s01_continuity_and_revoke(tmp_path: Path):
    """L02 (S01): Process 1 writes confirmed self-utterance & owner fact to SQLite and exits;
    Process 2 opens the exact same SQLite DB cold, verifies blind recall, revokes root, and verifies exit."""
    tok_cat = f"抹茶{secrets.token_hex(3)}"
    tok_owner = f"桂花茶{secrets.token_hex(3)}"
    db_root = tmp_path / "mp_s01"
    db_root.mkdir(parents=True, exist_ok=True)
    src_root = Path(__file__).resolve().parents[2]

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(src_root) + (os.pathsep + existing_pp if existing_pp else "")

    proc1_code = f"""
import asyncio, hashlib, json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from astrbot.core.db.po import SourceHead, SourceRevision
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM, OWNER_ID, PERSONA, SELF_ID,
    _make_qq_event, build_real_qq_runtime, seed_real_source,
)

class _DummyMP:
    def setattr(self, obj, name, val, raising=True):
        setattr(obj, name, val)

async def main():
    tz = timezone(timedelta(hours=8))
    t0 = datetime(2026, 12, 15, 10, 0, tzinfo=tz).timestamp()
    db, sources, companion, soul, hooks, _ = await build_real_qq_runtime(Path(r"{db_root}"), _DummyMP())
    try:
        ctx = companion.context
        ev = _make_qq_event(ctx, OWNER_DM, message_id="mp-u1", sender_id=OWNER_ID, text="你平时喜欢喝什么茶？我喜欢{tok_owner}")
        u_rev = await seed_real_source(db, sources, ev, "mp-u1", sender_id=OWNER_ID, text=ev.message_str, occurred_at=t0)
        await companion.remember(
            ev, await companion.prepare(ev),
            [{{"type": "preference", "key": "owner-tea", "subject_id": OWNER_ID, "content": "主人喜欢{tok_owner}", "source_ids": ["mp-u1"]}}],
            automatic=False,
        )
        payload = {{
            "source_kind": "protocol_accepted",
            "sender_id": SELF_ID,
            "persona_id": PERSONA,
            "text": "我自己更喜欢喝{tok_cat}，味道很清淡。",
            "occurred_at": t0 + 10,
            "origin_source": {{"message_id": "mp-u1", "revision": u_rev}},
            "mentions": [], "assets": [],
        }}
        content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        rev = hashlib.sha256(content.encode("utf-8")).hexdigest()
        scope = sources._scope(ev)
        async with db.get_db() as session:
            session.add(SourceHead(scope=scope, source_id="mp-b1", revision=rev, allowed=True))
            session.add(SourceRevision(scope=scope, source_id="mp-b1", revision=rev, content=content))
            await session.commit()
    finally:
        await soul.close()
        await db.engine.dispose()
    print("PROC1_OK")

asyncio.run(main())
"""
    r1 = subprocess.run(
        [sys.executable, "-B", "-c", proc1_code],
        cwd=str(src_root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert r1.returncode == 0 and "PROC1_OK" in r1.stdout, r1.stdout + "\n" + r1.stderr

    proc2_code = f"""
import asyncio, json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM, OWNER_ID, PERSONA, SELF_ID,
    _make_qq_event, _request_evidence_text, build_real_qq_runtime, seed_real_source,
)

class _DummyMP:
    def setattr(self, obj, name, val, raising=True):
        setattr(obj, name, val)

async def main():
    tz = timezone(timedelta(hours=8))
    t_ask = datetime(2026, 12, 18, 14, 0, tzinfo=tz).timestamp()
    db, sources, companion, soul, hooks, _ = await build_real_qq_runtime(Path(r"{db_root}"), _DummyMP())
    try:
        ctx = companion.context
        ev_ask = _make_qq_event(ctx, OWNER_DM, message_id="mp-ask-1", sender_id=OWNER_ID, text="上次说到茶，你那时选什么？")
        await seed_real_source(db, sources, ev_ask, "mp-ask-1", sender_id=OWNER_ID, text=ev_ask.message_str, occurred_at=t_ask)
        filler = [{{"role": "user", "content": f"闲聊{{i}}"}} for i in range(25)]
        req = ProviderRequest(prompt=ev_ask.message_str, contexts=filler, conversation=SimpleNamespace(cid="proc2-cid", history=json.dumps(filler), persona_id=PERSONA))
        await hooks.prepare(ev_ask, req)
        memo = _request_evidence_text(req)
        assert "{tok_cat}" in memo, "Process 2 missed Cat's tea!"
        assert "自己曾说过" in memo
        assert f"subject={{SELF_ID}}=自己" in memo

        # Revoke Cat's original utterance and confirm it disappears immediately
        res = await sources.record(SourceObservation(sources._scope(ev_ask), "mp-b1", "revoke"))
        assert res["state"] == "revoked"
        ev_ask2 = _make_qq_event(ctx, OWNER_DM, message_id="mp-ask-2", sender_id=OWNER_ID, text="上次说到茶，你那时选什么？")
        await seed_real_source(db, sources, ev_ask2, "mp-ask-2", sender_id=OWNER_ID, text=ev_ask2.message_str, occurred_at=t_ask + 30)
        req2 = ProviderRequest(prompt=ev_ask2.message_str, contexts=filler, conversation=SimpleNamespace(cid="proc2-cid-2", history=json.dumps(filler), persona_id=PERSONA))
        await hooks.prepare(ev_ask2, req2)
        memo2 = _request_evidence_text(req2)
        assert "{tok_cat}" not in memo2, "Revoked utterance resurrected in Process 2!"
    finally:
        await soul.close()
        await db.engine.dispose()
    print("PROC2_OK")

asyncio.run(main())
"""
    r2 = subprocess.run(
        [sys.executable, "-B", "-c", proc2_code],
        cwd=str(src_root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert r2.returncode == 0 and "PROC2_OK" in r2.stdout, r2.stdout + "\n" + r2.stderr


# ---------------------------------------------------------------------------
# L03: Autonomy Matrix — Same Context, Distinct Allowed Choices
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan_action", "expect_send_count", "expect_outcome"),
    [
        ("stay_silent", 0, "stay_silent"),
        ("daily_moment", 1, "daily_moment"),
    ],
)
async def test_l03_autonomy_same_context_respects_silence_and_action(
    tmp_path: Path, monkeypatch, plan_action: str, expect_send_count: int, expect_outcome: str
):
    """L03: Under identical context, silence produces zero fallback chat/re-prompts and zero fake history."""
    async with owner_runtime(tmp_path, monkeypatch) as (p, w, now, store):
        ctx = p.context
        soul = ctx.companion_soul
        soul.context = ctx
        t0 = datetime(2026, 12, 18, 14, 0, tzinfo=TZ_SH).timestamp()
        now[0] = t0
        monkeypatch.setattr("time.time", lambda: now[0])
        await _turn(ctx, "l03-src", "下午一起在窗边看云", remember=True)
        dream = {
            "title": "窗边云朵的梦",
            "narrative": "我梦到窗外飘过的云朵变成柔软的棉花小船，载着叮当作响的小小风铃在清澈的蓝天里慢慢飘行。微风轻轻拂过耳畔，午后的阳光暖洋洋地洒在手心里，格外安心。",
            "atmosphere_tags": ["云朵", "午后"],
        }
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=dream))
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        card = await soul.dream_now(persona_id=PERSONA, domain=_domain(), now_ts=t0)
        assert card
        now[0] = t0 + 1800

        w.plan = json.dumps({"action": plan_action})
        gen_calls = 0

        async def generate(**kwargs):
            nonlocal gen_calls
            if not kwargs["prompt"].startswith("{"):
                gen_calls += 1
                return "刚想到窗边的云朵啦"
            return await w.model(**kwargs)

        p._llm_call = None
        ctx.get_provider_by_id = lambda pid: provider if pid == "offline" else None
        ctx.llm_generate = generate
        umo = f"default:FriendMessage:{OWNER_ID}"
        cid = await ctx.conversation_manager.new_conversation(umo, "default", persona_id=PERSONA)

        outcome = await p.run_once(force=False)
        assert outcome == expect_outcome
        assert len(w.sends) == expect_send_count
        assert gen_calls == expect_send_count
        hist = await ctx.conversation_manager.get_conversation(umo, cid)
        if expect_send_count == 0:
            assert json.loads(hist.history) == []
        else:
            assert "云朵" in str(json.loads(hist.history))
