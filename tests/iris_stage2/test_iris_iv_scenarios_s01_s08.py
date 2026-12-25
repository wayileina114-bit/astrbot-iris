"""Project Iris IV Wave 4: Artwork Fact Provenance (4.1), S01-S08 Continuity Scenarios,
and Deterministic 5-Timestamp Dream Clock Matrix (5.2).
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.life import list_life_entries
from astrbot.core.db.po import CompanionRevision, SourceHead
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_iris_iv_self_memory_m01_m16 import (
    GROUP_B_WIN,
    _attach_notes,
    _rand_token,
    _run_prepare,
    _seed_confirmed_self_utterance,
)
from tests.iris_stage2.test_owner_artwork_choice import (
    OWNER_ID,
    PERSONA,
    _painting,
)
from tests.iris_stage2.test_qq_turn import (
    FRIEND_SAME_NAME_ID,
    GROUP_WIN,
    OWNER_DM,
    SELF_ID,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)

TZ_SH = timezone(timedelta(hours=8))


@pytest.mark.asyncio
async def test_4_1_artwork_fact_provenance_distinguishes_ab_redacts_secrets_and_invalidates(
    tmp_path: Path, monkeypatch
):
    """4.1: Distinct paintings A/B carry authorized title/theme_intent, hide prompts/paths/thoughts, and invalidate on change."""
    dir_a = tmp_path / "art_a"
    dir_a.mkdir()
    prompts_a: list[str] = []
    async with _painting(dir_a, monkeypatch, "private") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        title_a = f"雨夜灯塔_{secrets.token_hex(3)}"
        theme_a = "水彩速写"
        secret_thought = f"私下想法绝不能泄露_{secrets.token_hex(3)}"
        secret_prompt = f"https://secret.invalid/img.png C:\\secret\\x.png raw_prompt_{secrets.token_hex(3)}"
        model.wire.plan = json.dumps(
            {
                "action": "create_art",
                "thought": secret_thought,
                "action_params": {
                    "title": title_a,
                    "activity": theme_a,
                    "prompt": secret_prompt,
                },
            },
            ensure_ascii=False,
        )
        orig_chat = model.text_chat

        async def capture_a(**kw):
            if kw["prompt"].startswith("{"):
                return await orig_chat(**kw)
            prompts_a.append(kw["prompt"])
            return await orig_chat(**kw)

        monkeypatch.setattr(model, "text_chat", capture_a)
        assert await planner.run_once(force=True) == "create_art"
        assert len(prompts_a) == 1
        assert f"标题：{title_a}" in prompts_a[0]
        assert f"主题意图：{theme_a}" in prompts_a[0]
        assert secret_thought not in prompts_a[0]
        assert "secret.invalid" not in prompts_a[0]
        assert "raw_prompt_" not in prompts_a[0]
        assert "C:\\secret" not in prompts_a[0]
        assert len(model.wire.sends) == 1

    # Painting B carries a completely distinct authorized title
    dir_b = tmp_path / "art_b"
    dir_b.mkdir()
    prompts_b: list[str] = []
    async with _painting(dir_b, monkeypatch, "keep") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        title_b = f"午后银杏窗台_{secrets.token_hex(3)}"
        model.wire.plan = json.dumps(
            {
                "action": "create_art",
                "action_params": {"title": title_b, "prompt": "gingko window"},
            },
            ensure_ascii=False,
        )
        orig_chat = model.text_chat

        async def capture_b(**kw):
            if kw["prompt"].startswith("{"):
                return await orig_chat(**kw)
            prompts_b.append(kw["prompt"])
            return await orig_chat(**kw)

        monkeypatch.setattr(model, "text_chat", capture_b)
        assert await planner.run_once(force=True) == "create_art"
        assert len(prompts_b) == 1
        assert f"标题：{title_b}" in prompts_b[0]
        assert title_a not in prompts_b[0]
        assert len(model.wire.sends) == 0

    # Untrusted / URL-polluted title falls back cleanly to generic "完成了一幅画"
    dir_c = tmp_path / "art_c"
    dir_c.mkdir()
    prompts_c: list[str] = []
    async with _painting(dir_c, monkeypatch, "desk") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        model.wire.plan = json.dumps(
            {
                "action": "create_art",
                "action_params": {
                    "title": "https://leak.invalid/x.png",
                    "prompt": "plain sketch",
                },
            },
            ensure_ascii=False,
        )
        orig_chat = model.text_chat

        async def capture_c(**kw):
            if kw["prompt"].startswith("{"):
                return await orig_chat(**kw)
            prompts_c.append(kw["prompt"])
            return await orig_chat(**kw)

        monkeypatch.setattr(model, "text_chat", capture_c)
        assert await planner.run_once(force=True) == "create_art"
        assert prompts_c == ["想分享的真实线索：完成了一幅画"]

    # Invalidation: if artwork entry sha256 changes (redraw), factual_clue voids cleanly
    dir_d = tmp_path / "art_d"
    dir_d.mkdir()
    async with _painting(dir_d, monkeypatch, "defer") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        model.wire.plan = json.dumps(
            {"action": "create_art", "action_params": {"title": "原版湖畔", "prompt": "lake"}},
            ensure_ascii=False,
        )
        assert await planner.run_once(force=True) == "create_art"
        (art,) = await list_life_entries(planner.database, kinds={"create_art"})
        # Mutate life_entry sha256 to simulate redraw replacing bytes
        async with planner.database.get_db() as session:
            from sqlalchemy import select

            row = (
                await session.execute(
                    select(CompanionRevision).where(
                        CompanionRevision.kind == "life_entry",
                        CompanionRevision.entry_id == art["entry_id"],
                    )
                )
            ).scalars().first()
            body = json.loads(row.payload)
            body["artifacts"][0]["sha256"] = "0" * 64
            row.payload = json.dumps(body, ensure_ascii=False)
            await session.commit()
        model.choice = "private"
        now[0] += 900
        model.wire.plan = '{"action":"stay_silent"}'
        await planner.run_once(force=True)
        assert len(model.wire.sends) == 0


@pytest.mark.asyncio
async def test_s01_s02_artwork_week_desk_quote_nickname_dismiss_and_cold_restart(
    tmp_path: Path, monkeypatch
):
    """S01 & S02: Cat title + desk card + owner desk note nickname coexist distinctly in QQ, and dismiss survives cold restart."""
    cat_title = f"雨夜灯塔原题_{secrets.token_hex(3)}"
    owner_nick = f"小蓝灯塔昵称_{secrets.token_hex(3)}"
    work_dir = tmp_path / "s01s02"
    work_dir.mkdir()
    card_id = ""
    async with _painting(work_dir, monkeypatch, "desk") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        ctx = planner.context
        model.wire.plan = json.dumps(
            {
                "action": "create_art",
                "action_params": {"title": cat_title, "prompt": "rainy lighthouse"},
            },
            ensure_ascii=False,
        )
        # Model puts cat's own title caption on desk card
        orig_chat = model.text_chat

        async def desk_with_title(**kw):
            if kw["prompt"].startswith("{"):
                return await orig_chat(**kw)
            assert cat_title in kw["prompt"]
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["choose_artwork_destination"],
                tools_call_ids=["s01-desk-1"],
                tools_call_args=[{"choice": "desk", "text": cat_title}],
            )

        monkeypatch.setattr(model, "text_chat", desk_with_title)
        assert await planner.run_once(force=True) == "create_art"

        rc, desk_state = await call_real_page(page.page_desk_state)
        assert rc == 200
        (art_card,) = [i for i in desk_state["items"] if i["kind"] == "artwork_card"]
        card_id = art_card["id"]
        assert art_card["payload"]["text"] == cat_title

        # S02: Owner drops desk note quoting the artwork with owner's own nickname
        rc_drop, note_res = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "给画起外号",
                "text": f"我叫它{owner_nick}，右上角微光真好看",
                "source_refs": [
                    {
                        "namespace": "desk",
                        "source_id": card_id,
                        "revision": art_card["version"],
                        "role": "reference",
                    }
                ],
            },
        )
        assert rc_drop == 201, note_res

        # Days later in Owner QQ DM: ProviderRequest receives BOTH cat's original artwork title AND owner's note distinctly!
        ev_qq = _make_qq_event(
            ctx,
            OWNER_DM,
            message_id="s01-qq-1",
            sender_id=OWNER_ID,
            text=f"书桌上那张{owner_nick}画得真好",
        )
        await seed_real_source(
            ctx.companion.database,
            ctx.sources,
            ev_qq,
            "s01-qq-1",
            sender_id=OWNER_ID,
            text=ev_qq.message_str,
            occurred_at=now[0] + 3 * 86400,
        )
        req = ProviderRequest(
            prompt=ev_qq.message_str,
            contexts=[],
            conversation=SimpleNamespace(cid="c-s01", history="[]", persona_id=PERSONA),
        )
        await ctx.companion_hooks.prepare(ev_qq, req)
        memo = _request_evidence_text(req)
        assert cat_title in memo
        assert owner_nick in memo

        # Dismiss card -> cold restart -> must NOT resurrect
        rc_dis, _ = await call_real_page(
            page.page_desk_item_action, body={"id": card_id, "action": "dismiss"}
        )
        assert rc_dis == 200

    await desk_mri_api.shutdown_desk_mri_runtime()
    # Reopen clean desk_state via fresh owner_runtime against the exact same work_dir (no re-seeding 'before')
    from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
    from tests.iris_stage2.test_live_autonomy_recovery import owner_runtime

    async with owner_runtime(work_dir, monkeypatch) as (planner2, wire2, now2, store2):
        ctx2 = planner2.context
        monkeypatch.setattr(
            desk_mri_api, "_desk_directory", lambda: store2.db_path.parent
        )
        plugin2 = SimpleNamespace(
            context=ctx2, services=SimpleNamespace(hooks=ctx2.companion_hooks)
        )
        page2 = plugin2.page_api = CompanionPageApi(plugin2)
        rc2, desk_after = await call_real_page(page2.page_desk_state)
        assert rc2 == 200
        assert all(i["id"] != card_id for i in desk_after["items"])
        ev_qq2 = _make_qq_event(
            ctx2,
            OWNER_DM,
            message_id="s01-qq-after",
            sender_id=OWNER_ID,
            text="书桌上还有那张灯塔画吗？",
        )
        await seed_real_source(
            ctx2.companion.database,
            ctx2.sources,
            ev_qq2,
            "s01-qq-after",
            sender_id=OWNER_ID,
            text=ev_qq2.message_str,
            occurred_at=now2[0] + 4 * 86400,
        )
        req2 = ProviderRequest(
            prompt=ev_qq2.message_str,
            contexts=[],
            conversation=SimpleNamespace(cid="c-s01-2", history="[]", persona_id=PERSONA),
        )
        await ctx2.companion_hooks.prepare(ev_qq2, req2)
        memo2 = _request_evidence_text(req2)
        assert cat_title not in memo2
        assert owner_nick not in memo2


@pytest.mark.asyncio
async def test_s03_s04_s05_s06_s07_s08_full_continuity_scenarios(
    tmp_path: Path, monkeypatch
):
    """S03-S08: Self day note, changed mind, misheard correction, partial delivery, concurrent DM/group, restart+revoke."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    notes = await _attach_notes(ctx)
    t_day1 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ_SH).timestamp()
    t_day2 = datetime(2026, 12, 17, 15, 0, tzinfo=TZ_SH).timestamp()
    tok_life = _rand_token("午后听雨整理书架")
    tok_pref_a = _rand_token("柑橘汽水")
    tok_pref_b = _rand_token("白桃乌龙")
    tok_wrong = _rand_token("听错酸笋")
    tok_right = _rand_token("其实酸奶")
    tok_seg1 = _rand_token("已发出前半段云朵")
    tok_seg2 = _rand_token("未送达后半段流星")
    tok_dm_only = _rand_token("私聊独享星砂")
    tok_grp_a = _rand_token("群甲话题风车")
    try:
        # S03: Self life note persisted through CompanionNotes.save_life_note (no chat origin, bot_self)
        async def _fake_resolve(_context):
            return ("aiocqhttp", "default", SELF_ID, PERSONA)

        import astrbot.core.companion.life as life_mod

        monkeypatch.setattr(life_mod, "resolve_life_account", _fake_resolve)
        ctx.companion_configuration["life"] = {"enabled": True}
        saved_life = await notes.save_life_note("独处下午", f"今天自己{tok_life}")
        assert saved_life.get("note_id")

        # S04 & S05 & S06 & S08 Day 1 exchanges
        ev1 = _make_qq_event(
            ctx, OWNER_DM, message_id="s-d1-u1", sender_id=OWNER_ID, text="今天聊点日常吧"
        )
        u1_rev = await seed_real_source(
            db, sources, ev1, "s-d1-u1", sender_id=OWNER_ID, text=ev1.message_str, occurred_at=t_day1
        )
        # S06: Confirmed segment 1 vs unconfirmed segment 2
        await _seed_confirmed_self_utterance(
            db,
            sources,
            ev1,
            "s-d1-b1",
            text=f"刚抬头看到{tok_seg1}，我还只在私聊提过{tok_dm_only}。",
            occurred_at=t_day1 + 5,
            origin_source={"message_id": "s-d1-u1", "revision": u1_rev},
        )
        await _seed_confirmed_self_utterance(
            db,
            sources,
            ev1,
            "s-d1-b2-fail",
            text=f"下半句没发出去：{tok_seg2}",
            occurred_at=t_day1 + 6,
            allowed=False,
        )
        # S04 & S05 memories
        await _run_prepare(hooks, db, sources, ev1)
        prep1 = ev1.get_extra("_companion_prepared")
        r1 = await companion.remember(
            ev1,
            prep1,
            [
                {
                    "key": "s04_drink",
                    "operation": "remember",
                    "content": f"自己喜欢{tok_pref_a}",
                    "source_ids": ["s-d1-u1"],
                    "subject_id": SELF_ID,
                    "memory_type": "preference",
                    "occurred_at": datetime.fromtimestamp(t_day1, TZ_SH).isoformat(),
                },
                {
                    "key": "s05_food",
                    "operation": "remember",
                    "content": f"自己爱吃{tok_wrong}",
                    "source_ids": ["s-d1-u1"],
                    "subject_id": SELF_ID,
                    "memory_type": "observation",
                    "occurred_at": datetime.fromtimestamp(t_day1, TZ_SH).isoformat(),
                },
            ],
        )
        id_pref, id_food = r1[0]["memory_id"], r1[1]["memory_id"]

        # Day 2: S04 revision (changed mind) + S05 correction (misheard)
        ev2 = _make_qq_event(
            ctx, OWNER_DM, message_id="s-d2-u2", sender_id=OWNER_ID, text="今天换个口味"
        )
        await seed_real_source(
            db, sources, ev2, "s-d2-u2", sender_id=OWNER_ID, text=ev2.message_str, occurred_at=t_day2
        )
        await _run_prepare(hooks, db, sources, ev2)
        prep2 = ev2.get_extra("_companion_prepared")
        await companion.remember(
            ev2,
            prep2,
            [
                {
                    "key": "s04_drink",
                    "operation": "revise",
                    "memory_id": id_pref,
                    "expected_revision": 1,
                    "revision_kind": "revision",
                    "content": f"自己现在更喜欢{tok_pref_b}",
                    "source_ids": ["s-d2-u2"],
                    "subject_id": SELF_ID,
                    "memory_type": "preference",
                },
                {
                    "key": "s05_food",
                    "operation": "revise",
                    "memory_id": id_food,
                    "expected_revision": 1,
                    "revision_kind": "correction",
                    "content": f"实际爱喝的是{tok_right}",
                    "source_ids": ["s-d2-u2"],
                    "subject_id": SELF_ID,
                    "memory_type": "observation",
                },
            ],
        )

        # S07: Seed Group A utterance and run Owner DM + Group A + Group B CONCURRENTLY
        ev_ga = _make_qq_event(
            ctx, GROUP_WIN, message_id="s07-ga1", sender_id=FRIEND_SAME_NAME_ID, text="群里闲聊"
        )
        await seed_real_source(
            db, sources, ev_ga, "s07-ga1", sender_id=FRIEND_SAME_NAME_ID, text=ev_ga.message_str, occurred_at=t_day2 + 10
        )
        await _seed_confirmed_self_utterance(
            db, sources, ev_ga, "s07-ga-b1", text=f"群甲聊到{tok_grp_a}。", occurred_at=t_day2 + 12
        )

        ev_c_dm = _make_qq_event(
            ctx, OWNER_DM, message_id="s07-q-dm", sender_id=OWNER_ID, text=f"{tok_life} {tok_pref_a} {tok_seg1} {tok_seg2} {tok_dm_only} {tok_grp_a}"
        )
        ev_c_ga = _make_qq_event(
            ctx, GROUP_WIN, message_id="s07-q-ga", sender_id=OWNER_ID, text=f"{tok_grp_a} {tok_dm_only}"
        )
        ev_c_gb = _make_qq_event(
            ctx, GROUP_B_WIN, message_id="s07-q-gb", sender_id=FRIEND_SAME_NAME_ID, text=f"{tok_grp_a} {tok_dm_only}"
        )
        for ev_c, mid, sid in (
            (ev_c_dm, "s07-q-dm", OWNER_ID),
            (ev_c_ga, "s07-q-ga", OWNER_ID),
            (ev_c_gb, "s07-q-gb", FRIEND_SAME_NAME_ID),
        ):
            await seed_real_source(
                db, sources, ev_c, mid, sender_id=sid, text=ev_c.message_str, occurred_at=t_day2 + 30
            )
        req_dm, req_ga, req_gb = await asyncio.gather(
            _run_prepare(hooks, db, sources, ev_c_dm, filler_turns=21),
            _run_prepare(hooks, db, sources, ev_c_ga, filler_turns=21),
            _run_prepare(hooks, db, sources, ev_c_gb, filler_turns=21),
        )
        memo_dm = _request_evidence_text(req_dm)
        memo_ga = _request_evidence_text(req_ga)
        memo_gb = _request_evidence_text(req_gb)

        # S03, S04, S06 assertions in Owner DM
        assert tok_life in memo_dm
        assert tok_pref_b in memo_dm and f"changed_from=自己喜欢{tok_pref_a}" in memo_dm
        assert tok_seg1 in memo_dm and tok_seg2 not in memo_dm
        assert tok_dm_only in memo_dm and tok_grp_a not in memo_dm
        # S05 correction never resurrects tok_wrong even at historical as_of
        assert all(
            tok_wrong not in r.get("content", "")
            for r in await companion.memory.recall(ev_c_dm, tok_wrong, as_of=t_day1 + 60)
        )
        # S07 isolation in Group A and Group B
        assert tok_grp_a in memo_ga and tok_dm_only not in memo_ga
        assert tok_grp_a not in memo_gb and tok_dm_only not in memo_gb
    finally:
        await notes.close()
        await soul.close()
        await db.engine.dispose()

    # S08: Cold restart -> Day 1 confirmed utterance still recalled -> then revoke -> vanishes immediately
    db2, sources2, companion2, soul2, hooks2, refs2 = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx2 = companion2.context
    notes2 = await _attach_notes(ctx2)
    try:
        ev_r1 = _make_qq_event(
            ctx2, OWNER_DM, message_id="s08-q1", sender_id=OWNER_ID, text=f"昨天你说了{tok_seg1}对吧？"
        )
        await seed_real_source(
            db2, sources2, ev_r1, "s08-q1", sender_id=OWNER_ID, text=ev_r1.message_str, occurred_at=t_day2 + 120
        )
        rows_before = await companion2.memory.recall(
            ev_r1,
            ev_r1.message_str,
            now=datetime.fromtimestamp(t_day2 + 120, TZ_SH),
            for_injection=True,
        )
        assert any(tok_seg1 in r.get("content", "") for r in rows_before)

        # Revoke s-d1-b1 -> disappears immediately
        async with db2.get_db() as session:
            head = await session.get(SourceHead, (sources2._scope(ev_r1), "s-d1-b1"))
            head.allowed = False
            await session.commit()
        rows_after = await companion2.memory.recall(
            ev_r1,
            ev_r1.message_str,
            now=datetime.fromtimestamp(t_day2 + 120, TZ_SH),
            for_injection=True,
        )
        assert all(tok_seg1 not in r.get("content", "") for r in rows_after)
    finally:
        await notes2.close()
        await soul2.close()
        await db2.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "dt", "tz_name", "future_source"),
    [
        ("14_59_sh", datetime(2026, 12, 17, 14, 59, tzinfo=TZ_SH), "Asia/Shanghai", False),
        ("15_00_sh", datetime(2026, 12, 17, 15, 0, tzinfo=TZ_SH), "Asia/Shanghai", False),
        ("22_59_sh", datetime(2026, 12, 17, 22, 59, tzinfo=TZ_SH), "Asia/Shanghai", False),
        ("23_00_sh", datetime(2026, 12, 17, 23, 0, tzinfo=TZ_SH), "Asia/Shanghai", False),
        ("cross_day_09_00_utc", datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc), "UTC", False),
        ("future_source_rejected", datetime(2026, 12, 17, 15, 0, tzinfo=TZ_SH), "Asia/Shanghai", True),
    ],
)
async def test_5_2_deterministic_dream_clock_and_owner_switch_matrix(
    tmp_path: Path, monkeypatch, label, dt, tz_name, future_source
):
    """5.2: Deterministic 5-timestamp + timezone + owner A->B->A + future-source rejection matrix."""
    from tests.iris_stage2.test_live_autonomy_recovery import owner_runtime

    fixed_ts = dt.timestamp()
    monkeypatch.setattr(time, "time", lambda: fixed_ts)
    async with owner_runtime(tmp_path, monkeypatch) as (planner, _wire, now, _store):
        now[0] = fixed_ts
        ctx = planner.context
        ctx.get_config = lambda _origin=None: {"timezone": tz_name}
        soul = ctx.companion_soul
        soul.context = ctx
        db, sources, companion, hooks = (
            ctx.companion.database,
            ctx.sources,
            ctx.companion,
            ctx.companion_hooks,
        )
        ev = _make_qq_event(
            ctx, OWNER_DM, message_id=f"clk-{label}", sender_id=OWNER_ID, text="河边散步看到了白鹤"
        )
        src_ts = fixed_ts + 3600 if future_source else fixed_ts - 600
        await seed_real_source(
            db, sources, ev, f"clk-{label}", sender_id=OWNER_ID, text=ev.message_str, occurred_at=src_ts
        )
        await _run_prepare(hooks, db, sources, ev)
        prep = ev.get_extra("_companion_prepared")
        # Stamp record at src_ts so future_source genuinely has created_at > now_ts
        monkeypatch.setattr(time, "time", lambda: src_ts)
        await companion.remember(
            ev,
            prep,
            [
                {
                    "key": f"walk_{label}",
                    "operation": "remember",
                    "content": "今天去河边散步看到了白鹤",
                    "source_ids": [f"clk-{label}"],
                    "subject_id": OWNER_ID,
                    "memory_type": "observation",
                    "occurred_at": datetime.fromtimestamp(src_ts, dt.tzinfo).isoformat(),
                }
            ],
        )
        monkeypatch.setattr(time, "time", lambda: fixed_ts)

        dream_title = "河岸白鹤钟楼梦"

        async def _dream_gen(**_kw):
            return {
                "title": dream_title,
                "narrative": "我在梦里沿着河岸慢慢走，水面泛着淡蓝的波纹，一只白鹤从薄雾里舒展翅膀飞向远处的钟楼，晚风里带着淡淡的青草和微凉的水汽，河滩上的鹅卵石在余晖里一闪一闪地发着柔光。",
                "atmosphere_tags": ["河岸", "白鹤"],
            }

        ctx.get_using_provider_async = AsyncMock(
            return_value=SimpleNamespace(text_chat=AsyncMock(side_effect=_dream_gen))
        )
        card = await soul.dream_now(persona_id=PERSONA, domain=OWNER_DM, now_ts=fixed_ts)
        if future_source:
            assert not card
            return
        assert card and card["reality_level"] == "dream"

        # Owner A -> B -> A switch parity: B never sees A's dream, A regains visibility on switch back
        ctx.companion_configuration["identity"]["owner_ids"] = [FRIEND_SAME_NAME_ID]
        brief_b = await soul.owner_private_living_brief(PERSONA, now_ts=fixed_ts)
        assert dream_title not in str(brief_b)
        ctx.companion_configuration["identity"]["owner_ids"] = [OWNER_ID]
        brief_a = await soul.owner_private_living_brief(PERSONA, now_ts=fixed_ts)
        assert dream_title in str(brief_a)
