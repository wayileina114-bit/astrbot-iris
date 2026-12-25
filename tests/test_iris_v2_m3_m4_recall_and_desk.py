"""Iris V.2 M3 + M4 regression suite: in-flight recall purging and honest desk/dream read semantics."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.message import TextPart
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.db.po import SourceHead
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.source_manager import SourceManager

PERSONA = "Gemini"


@pytest.mark.asyncio
async def test_m4_generic_cues_denial_same_title_and_failed_delivery_never_mark_seen(
    tmp_path: Path, monkeypatch
):
    soul = SoulService(store=SoulStateStore(tmp_path / "m4_desk.db"))
    hooks = CompanionHooks.__new__(CompanionHooks)
    hooks.active = True
    hooks.context = SimpleNamespace(companion_soul=soul)
    hooks.notify_owner_living_changed = lambda *_a, **_kw: None
    now = time.time()
    try:
        # Two notes with distinct titles A & B, plus two notes with the SAME title C1 & C2.
        await soul.store.add_desk_inbox(
            "note-A", PERSONA, sender_role="owner", kind="note",
            content={"title": "蓝莓酸奶", "text": "下班顺路买两盒蓝莓酸奶"}, now=now,
        )
        await soul.store.add_desk_inbox(
            "note-B", PERSONA, sender_role="owner", kind="note",
            content={"title": "湖边露营", "text": "周六去东岸湖边露营带保温壶"}, now=now,
        )
        await soul.store.add_desk_inbox(
            "note-C1", PERSONA, sender_role="owner", kind="note",
            content={"title": "备忘", "text": "记得拿干洗店的白色风衣"}, now=now,
        )
        await soul.store.add_desk_inbox(
            "note-C2", PERSONA, sender_role="owner", kind="note",
            content={"title": "备忘", "text": "给阳台的迷迭香浇水"}, now=now,
        )
        async def _dream_gen(_payload):
            return {
                "title": "云端邮局",
                "narrative": "昨晚梦见自己走进一座飘在云海上的木头小邮局，柜台边摆着暖黄台灯，我给寄往湖畔的明信片盖了一枚铜质邮戳，空气里满是纸张和热茶的香气。",
                "atmosphere_tags": ["云海", "邮局"],
                "source_memory_ids": ["m1"],
            }

        cycle = await soul.sleep.maybe_run_sleep_cycle(
            persona_id=PERSONA,
            domain="owner-domain",
            records=[{"id": "m1", "content": "睡前聊起明信片与邮局"}],
            scope_tag="owner_private",
            dream_generator=_dream_gen,
            now_ts=now,
        )
        dream = cycle["dream"]

        refs = {
            "desk_items": [
                {"item_id": "note-A", "title": "蓝莓酸奶", "body": "下班顺路买两盒蓝莓酸奶"},
                {"item_id": "note-B", "title": "湖边露营", "body": "周六去东岸湖边露营带保温壶"},
                {"item_id": "note-C1", "title": "备忘", "body": "记得拿干洗店的白色风衣"},
                {"item_id": "note-C2", "title": "备忘", "body": "给阳台的迷迭香浇水"},
            ],
            "dreams": [{"dream_id": dream["dream_id"], "title": "云端邮局", "body": "梦见在云端邮局盖邮戳"}],
            "radar": [],
        }

        async def _status_map():
            rows = await soul.store.list_desk_inbox(PERSONA, limit=20)
            return {r["item_id"]: r["status"] for r in rows if str(r["item_id"]).startswith("note-")}

        monkeypatch.setattr(
            "astrbot.core.companion_hooks._share_reply_accepted",
            AsyncMock(return_value=True),
        )

        # 1. Generic cue "杯子在桌上" must NOT mark ANY note seen.
        await hooks._settle_living_synergy(SimpleNamespace(), PERSONA, "杯子在桌上放着呢。", refs)
        assert await _status_map() == {
            "note-A": "unread", "note-B": "unread", "note-C1": "unread", "note-C2": "unread",
        }

        # 2. Explicit denial "我没看到纸条，也没看到蓝莓酸奶，昨晚也没做梦" must NOT mark note or dream.
        await hooks._settle_living_synergy(
            SimpleNamespace(), PERSONA, "我没看到纸条，也没看到蓝莓酸奶，昨晚也没做梦。", refs
        )
        assert await _status_map() == {
            "note-A": "unread", "note-B": "unread", "note-C1": "unread", "note-C2": "unread",
        }
        dreams = await soul.store.list_dream_cards(PERSONA, limit=5, now=now)
        assert not dreams[0]["shared_in_dm"]

        # 3. Specific reply to note-B marks ONLY note-B.
        await hooks._settle_living_synergy(
            SimpleNamespace(), PERSONA, "好呀，周六湖边露营我帮你记着带保温壶！", refs
        )
        assert await _status_map() == {
            "note-A": "unread", "note-B": "seen", "note-C1": "unread", "note-C2": "unread",
        }

        # 4. Same-title notes C1 vs C2: mentioning "备忘" alone marks NEITHER; mentioning "迷迭香浇水" marks ONLY C2.
        await hooks._settle_living_synergy(SimpleNamespace(), PERSONA, "嗯嗯，备忘我都记着呢。", refs)
        st_generic = await _status_map()
        assert st_generic["note-C1"] == "unread"
        assert st_generic["note-C2"] == "unread"

        await hooks._settle_living_synergy(
            SimpleNamespace(), PERSONA, "已经记着给阳台的迷迭香浇水啦。", refs
        )
        st = await _status_map()
        assert st["note-C1"] == "unread"
        assert st["note-C2"] == "seen"

        # 5. Tool/delivery failure prevents settlement even on explicit mention of note-A.
        monkeypatch.setattr(
            "astrbot.core.companion_hooks._share_reply_accepted",
            AsyncMock(return_value=False),
        )
        await hooks._settle_living_synergy(
            SimpleNamespace(), PERSONA, "蓝莓酸奶我看到了！", refs
        )
        assert (await _status_map())["note-A"] == "unread"
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_m4_desk_state_api_distinguishes_empty_unread_seen_replied_and_unknown(
    tmp_path: Path,
):
    from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import DeskMriApiMixin

    soul = SoulService(store=SoulStateStore(tmp_path / "m4_api.db"))

    class _FakePage(DeskMriApiMixin):
        def __init__(self, store_obj):
            self._store_obj = store_obj
            self._desk_dir = tmp_path / "desk"
            self._desk_dir.mkdir(exist_ok=True)
            self.context = SimpleNamespace(
                companion_soul=SimpleNamespace(store=store_obj) if store_obj else None
            )
            self.plugin = SimpleNamespace(context=self.context)

        def _persona_id(self):
            return PERSONA

        def _desk_guard(self):
            return None

        def _hub_paths(self):
            from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import _HubState

            return self._store_obj, None, _HubState(self._desk_dir)

        async def _maybe_store(self, method, *args, **kwargs):
            if self._store_obj is None:
                return None
            return await getattr(self._store_obj, method)(*args, **kwargs)

        def _desk_owner_scope(self):
            return "owner-scope-test"

    try:
        # 1. Unavailable store -> state == "unknown", unread_inbox is None.
        page_unknown = _FakePage(None)
        st_unknown = await page_unknown._desk_state_data()
        assert st_unknown["inbox_summary"]["state"] == "unknown"
        assert st_unknown["unread_inbox"] is None

        # 2. Available store with 0 owner notes -> state == "empty", unread_inbox == 0.
        page = _FakePage(soul.store)
        st_empty = await page._desk_state_data()
        assert st_empty["inbox_summary"]["state"] == "empty"
        assert st_empty["unread_inbox"] == 0

        # 3. One unread owner note -> state == "unread", unread_inbox == 1.
        await soul.store.add_desk_inbox(
            "n1", PERSONA, sender_role="owner", kind="note",
            content={"title": "晚茶", "text": "泡一壶焙茶"},
        )
        st_unread = await page._desk_state_data()
        assert st_unread["inbox_summary"]["state"] == "unread"
        assert st_unread["inbox_summary"]["unread"] == 1
        assert st_unread["unread_inbox"] == 1

        # 4. Mark seen -> state == "seen", unread_inbox == 0.
        await soul.store.mark_desk_inbox_discovered("n1", PERSONA)
        st_seen = await page._desk_state_data()
        assert st_seen["inbox_summary"]["state"] == "seen"
        assert st_seen["inbox_summary"]["seen"] == 1
        assert st_seen["unread_inbox"] == 0
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_m3_inflight_recall_purges_living_brief_before_provider_submission(
    tmp_path: Path,
):
    db = SQLiteDatabase(str(tmp_path / "m3_recall.db"))
    sources = SourceManager(db)
    hooks = CompanionHooks.__new__(CompanionHooks)
    hooks.active = True
    hooks.context = SimpleNamespace(sources=sources)
    try:
        scope = '["aiocqhttp","default","bot","GroupMessage","999"]'
        msg_id = "MSG-RECALL-M3-TOKEN"
        async with db.get_db() as session:
            session.add(
                SourceHead(
                    scope=scope,
                    source_id=msg_id,
                    current_revision=1,
                    allowed=True,
                )
            )
            await session.commit()

        prepared = PreparedCompanionInput(scope, "CUR-1", ())
        living_part = TextPart(text="此刻跨组件见闻：群里刚聊到 SECRET_RECALL_MARKER_991").mark_as_temp()
        synergy_part = TextPart(text="群聊见闻（测试群）：SECRET_RECALL_MARKER_991").mark_as_temp()
        extras = {
            "_companion_prepared": prepared,
            "_companion_hook_owner": hooks,
            "_companion_evidence_part": (hooks, prepared, TextPart(text="base")),
            "_companion_living_source_deps": ((scope, msg_id),),
            "_companion_living_parts_for_refresh": (living_part, synergy_part),
            "_companion_living_synergy_text": synergy_part.text,
            "_companion_living_synergy_refs": {"radar": [{"event_hash": "eh1"}]},
        }
        ev = SimpleNamespace(
            get_extra=lambda k, d=None: extras.get(k, d),
            set_extra=lambda k, v: extras.__setitem__(k, v),
        )

        # Before recall, refresh reports no staleness.
        assert await hooks.refresh_stale_injected_context(ev) is False
        assert "SECRET_RECALL_MARKER_991" in living_part.text

        # Simulate platform recall firing AFTER prepare() finished and BEFORE provider submit.
        sources._emit_recall_listeners(scope, msg_id)
        refreshed = await hooks.refresh_stale_injected_context(ev)
        assert refreshed is True
        assert living_part.text == ""
        assert synergy_part.text == ""
        assert extras["_companion_living_synergy_refs"] == {}
    finally:
        await db.engine.dispose()
