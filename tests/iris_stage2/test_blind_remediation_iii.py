"""Permanent regression suite locking the 8 production fixes surfaced by Stage III blind review:
- GAP-BC1: childhood/past-tense negated preference ('小的时候...但现在不爱吃了')
- PROBE_F: ordinary 2-3 char Chinese third-party named preference ('林夏最喜欢吃...我根本不爱吃')
- PROBE_A: page_desk_state dream_cards/dream revocation filtering
- PROBE_B: chat-sourced diary binding soul_moments desk_note facts & invalidating on dismiss
- PROBE_C: page_desk_cat_reply blocking notes whose bound QQ source_refs were revoked
- PROBE_D: SoulService._owner_dream_previews validating diary._sources_valid & desk_note citations
- PROBE_E: DeskCapsuleService._live_note_keys checking sibling core DB source_heads revocations
- PROBE_G: CompanionHooks.prepare retrying reconcile_unmirrored_chat_affect after transient error
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from astrbot.core.companion.reference_resolver import preference_has_direct_support
from astrbot.core.companion.soul import service as soul_service_mod
from astrbot.core.companion.soul.vitality_events import VitalityEventStore
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceObservation
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.desk_capsules import DeskCapsuleService
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


def test_past_tense_negated_and_generic_chinese_name_preferences_rejected():
    """GAP-BC1 & PROBE_F: Neither childhood superseded preferences nor generic Chinese
    third-party names may be committed as current owner preferences, while explicit
    present-tense owner preferences still pass."""
    assert not preference_has_direct_support(
        "喜欢桂花酒酿圆子",
        "200",
        [("200", "小的时候我喜欢吃桂花酒酿圆子，但现在不爱吃了。")],
        ambiguous=False,
    )
    assert not preference_has_direct_support(
        "喜欢青椒炒肉",
        "200",
        [("200", "林夏最喜欢吃青椒炒肉，我根本不爱吃。")],
        ambiguous=False,
    )
    assert preference_has_direct_support(
        "喜欢温热红茶",
        "200",
        [("200", "林夏最喜欢吃青椒炒肉，我只喜欢温热红茶。")],
        ambiguous=False,
    )


@pytest.mark.asyncio
async def test_secondary_revocation_surfaces_and_affect_reconcile_retry(
    tmp_path: Path, monkeypatch
):
    """PROBE_A/B/C/D/E/G: All secondary desk/diary/dream/capsule surfaces fail closed
    on desk dismiss or QQ source revocation, and transient reconcile errors retry."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    companion.persona_id = PERSONA
    soul.context = companion.context
    companion.context.companion_configuration["identity"]["enabled"] = True
    companion.context.companion_configuration["diary"] = {"enabled": True}
    companion.context.persona_manager = SimpleNamespace(
        selected_default_persona_id=PERSONA
    )
    hooks.vitality_event_store = VitalityEventStore(soul.store.db_path)
    companion.context.companion_hooks = hooks
    desk_dir = tmp_path / "desk"
    desk_dir.mkdir(exist_ok=True)
    soul.store.desk_snapshot_path = desk_dir / "desk_hub.json"
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: desk_dir)
    plugin = SimpleNamespace(
        context=companion.context,
        services=SimpleNamespace(hooks=hooks),
    )
    page = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(page, "_persona_id", lambda: PERSONA)
    monkeypatch.setattr(
        soul_service_mod, "resolve_owner_rem_domain", AsyncMock(return_value=OWNER_DM)
    )
    monkeypatch.setattr(
        soul_service_mod, "resolve_soul_persona_id", lambda *_a, **_kw: PERSONA
    )
    monkeypatch.setattr(page, "_life_overview", AsyncMock(return_value={"entries": []}))
    monkeypatch.setattr(
        page, "_write_desk_reply", AsyncMock(return_value="猫猫回条内容")
    )

    try:
        tz = ZoneInfo("Asia/Shanghai")
        now = time.time()

        # 1. PROBE_G: transient error in reconcile_unmirrored_chat_affect MUST retry on next turn
        calls = 0
        orig_reconcile = hooks.reconcile_unmirrored_chat_affect

        async def _flaky_reconcile(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient_sqlite_busy")
            return await orig_reconcile(*args, **kwargs)

        monkeypatch.setattr(hooks, "reconcile_unmirrored_chat_affect", _flaky_reconcile)
        for idx in (1, 2):
            ev_g = _make_qq_event(
                companion.context, OWNER_DM, message_id=f"m_pg_{idx}", sender_id=OWNER_ID, text="嗨"
            )
            await seed_real_source(
                db, sources, ev_g, f"m_pg_{idx}", sender_id=OWNER_ID, text="嗨", occurred_at=now - 10 + idx
            )
            await hooks.prepare(
                ev_g, ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
            )
        assert calls == 2

        # 2. PROBE_C & PROBE_E: QQ source revocation blocks page_desk_cat_reply & DeskCapsuleService._live_note_keys
        ev_q = _make_qq_event(
            companion.context, OWNER_DM, message_id="m_qq_bound", sender_id=OWNER_ID, text="原图记录"
        )
        rev_q = await seed_real_source(
            db, sources, ev_q, "m_qq_bound", sender_id=OWNER_ID, text="原图记录", occurred_at=now - 5
        )
        st_drop, dropped = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "绑定QQ原图便签",
                "text": "绑定QQ原图便签正文",
                "source_refs": [
                    {"namespace": "qq", "source_id": "m_qq_bound", "revision": rev_q}
                ],
            },
        )
        assert st_drop in (200, 201)
        bound_id = dropped["item"]["id"]

        # Revoke m_qq_bound in SourceManager
        rec = await sources.record(
            SourceObservation(sources._scope(ev_q), "m_qq_bound", "revoke")
        )
        assert rec["state"] == "revoked"

        st_rep, rep_body = await call_real_page(
            page.page_desk_cat_reply, body={"note_id": bound_id}
        )
        assert st_rep == 409 and rep_body.get("error") == "desk_note_revoked"

        # DeskCapsuleService._live_note_keys excludes bound_id via sibling core DB
        hub_sibling = soul.store.db_path.with_name("desk_hub.json")
        hub_sibling.write_text(
            (desk_dir / "desk_hub.json").read_text(encoding="utf-8"), encoding="utf-8"
        )
        owner_scope = dropped["item"]["owner_scope"]
        live_keys = DeskCapsuleService._live_note_keys(
            soul.store.db_path, owner_scope, PERSONA
        )
        assert f"desk_note:{bound_id}" not in live_keys

        # 3. PROBE_A & PROBE_D: dismissed desk note removes derived dream from page_desk_state & _owner_dream_previews
        day_d = datetime(2026, 12, 11, 14, 0, tzinfo=tz)
        st_nd, r_nd = await call_real_page(
            page.page_desk_drop,
            body={"kind": "note", "title": "衍生便签", "text": "衍生便签正文"},
        )
        nd_id = r_nd["item"]["id"]
        with sqlite3.connect(soul.store.db_path) as sconn:
            sconn.execute(
                "UPDATE life_facts SET occurred_at_utc=? WHERE persona_id=? AND event_id=?",
                (day_d.timestamp(), PERSONA, f"desk_note:{nd_id}"),
            )
            sconn.commit()
        ev_ctx = _make_qq_event(
            companion.context, OWNER_DM, message_id="m_d_ctx", sender_id=OWNER_ID, text="diary"
        )
        prep_d = await companion.journal.consolidation_diary(
            ev_ctx, local_now=datetime(2026, 12, 12, 8, 30, tzinfo=tz), zone=tz, lookback_days=1
        )
        assert prep_d is not None
        day_d_input, _ = prep_d
        res_d = await companion.journal.write_quiet_day_diary(
            ev_ctx,
            day_d_input,
            generate=AsyncMock(return_value={"title": "静日", "content": "收到衍生便签。"}),
        )
        diary_id = res_d["diary"][0]["entry_id"]
        dhash = soul_service_mod.scope_domain_hash(OWNER_DM)
        dream_id = f"rem:{dhash}:remed_dream"
        dream_ts = time.time() + 60
        def _insert_dream(conn):
            conn.execute(
                "INSERT INTO dream_cards (dream_id, persona_id, day_key, title, narrative, "
                "source_memory_ids_json, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    dream_id,
                    PERSONA,
                    "2026-12-11",
                    "衍生梦境",
                    "梦见衍生便签",
                    json.dumps([diary_id], ensure_ascii=False),
                    dream_ts,
                    dream_ts + 7 * 86400,
                ),
            )

        await soul.store.run(_insert_dream)
        # Dismiss nd_id -> dream MUST vanish from BOTH page_desk_state AND _owner_dream_previews
        st_dis, _ = await call_real_page(
            page.page_desk_item_action, body={"action": "dismiss", "id": nd_id}
        )
        assert st_dis == 200
        st_ds, ds_body = await call_real_page(page.page_desk_state)
        assert st_ds == 200
        assert not any(d.get("dream_id") == dream_id for d in ds_body.get("dream_cards", []))
        monkeypatch.setattr(
            soul_service_mod, "resolve_owner_rem_domain", AsyncMock(return_value=OWNER_DM)
        )
        previews = await soul._owner_dream_previews(
            [{"dream_id": dream_id}], PERSONA, dream_ts + 60
        )
        assert not any(r.get("dream_id") == dream_id for r in previews)

        # 4. PROBE_B: normal chat-sourced diary incorporating soul_moments desk_note invalidates on dismiss
        day_b = datetime(2026, 12, 12, 14, 0, tzinfo=tz)
        st_nb, r_nb = await call_real_page(
            page.page_desk_drop,
            body={"kind": "note", "title": "普通日便签", "text": "普通日便签内容"},
        )
        nb_id = r_nb["item"]["id"]
        with sqlite3.connect(soul.store.db_path) as sconn:
            sconn.execute(
                "UPDATE life_facts SET occurred_at_utc=? WHERE persona_id=? AND event_id=?",
                (day_b.timestamp(), PERSONA, f"desk_note:{nb_id}"),
            )
            sconn.commit()
        ev_b = _make_qq_event(
            companion.context, OWNER_DM, message_id="m_dayb", sender_id=OWNER_ID, text="下午在书房看书"
        )
        await seed_real_source(
            db, sources, ev_b, "m_dayb", sender_id=OWNER_ID, text="下午在书房看书", occurred_at=day_b.timestamp() + 300
        )
        await hooks.prepare(
            ev_b, ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA))
        )
        await hooks._commit(ev_b, {"reflection": {"summary": "看书"}}, reply_text="好呀")
        prep_b = await companion.journal.consolidation_diary(
            ev_ctx, local_now=datetime(2026, 12, 13, 8, 30, tzinfo=tz), zone=tz, lookback_days=1
        )
        assert prep_b is not None
        day_b_input, day_b_prepared = prep_b
        assert "普通日便签" in json.dumps(day_b_input.get("soul_moments", {}), ensure_ascii=False)
        await companion.write_diary(
            ev_b,
            day_b_prepared,
            [{
                "key": "2026-12-12",
                "operation": "write",
                "day": "2026-12-12",
                "title": "书房与便签",
                "content": "下午看书并收到普通日便签。",
                "source_ids": ["m_dayb"],
            }],
        )
        await call_real_page(
            page.page_desk_item_action, body={"action": "dismiss", "id": nb_id}
        )
        assert await companion.journal.read_diary(ev_ctx, day="2026-12-12") == []
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
