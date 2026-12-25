"""Iris V.1 A02: 5 independent isolated, deterministic, zero-network reproducers on 565683c.

Each test reproduces a verified gap on baseline 565683c without modifying any
core files under astrbot/ or touching production databases/dist.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.message import Message
from astrbot.core.astr_main_agent import _wire_nextgen_turn_seams
from astrbot.core.companion import temporal as temporal_mod
from astrbot.core.companion.life import _owner_private_context
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.companion.memory_references import MemoryReferences
from astrbot.core.companion.participation import GroupAdmission, should_join_group
from astrbot.core.companion.soul.living_snapshot import (
    LivingSnapshot,
    OwnerScope,
    render_owner_brief,
    render_owner_synergy_brief,
)
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.sleep_memory import SleepMemoryEngine
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.db.po import (
    SourceHead,
    SQLModel,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
    InternalAgentSubStage,
)
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.source_manager import SourceManager
from tests import test_group_participation_context_silent_fix as grp_fix
from tests import test_iris_iv_round3_e2e_chain as r3

TZ = timezone(timedelta(hours=8))
FIXED_NOW = datetime(2026, 12, 16, 20, 0, tzinfo=TZ)


def _dm_domain(platform_id: str, bot_id: str, persona_id: str, owner_id: str) -> str:
    return json.dumps(
        ["aiocqhttp", platform_id, bot_id, persona_id, "FriendMessage", owner_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _dm_scope(platform_id: str, bot_id: str, owner_id: str) -> str:
    return json.dumps(
        ["aiocqhttp", platform_id, bot_id, "FriendMessage", owner_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )


class _PlatformEvent:
    """Weakref-capable host event matching AstrMessageEvent & SourceManager contracts."""

    def __init__(
        self,
        text: str,
        *,
        message_id: str,
        sender_id: str = "10001",
        self_id: str = "bot-A",
        platform_id: str = "qq1",
        group_id: str = "",
        group_name: str = "",
        persona_id: str = "default",
        raw_message: dict | None = None,
    ):
        self._text = text
        self._sender_id = sender_id
        self._self_id = self_id
        self._platform_id = platform_id
        self._group_id = group_id
        self._mtype = MessageType.GROUP_MESSAGE if group_id else MessageType.FRIEND_MESSAGE
        self._extras: dict = {"_trace_persona_id": persona_id}
        self.is_at_or_wake_command = False
        raw = (
            dict(raw_message)
            if raw_message is not None
            else (
                {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": group_id,
                    "user_id": sender_id,
                    "self_id": self_id,
                    "message_id": message_id,
                }
                if group_id
                else {
                    "post_type": "message",
                    "message_type": "private",
                    "sub_type": "friend",
                    "user_id": sender_id,
                    "self_id": self_id,
                    "message_id": message_id,
                }
            )
        )
        self.unified_msg_origin = (
            f"{platform_id}:GroupMessage:{group_id}"
            if group_id
            else f"{platform_id}:FriendMessage:{sender_id}"
        )
        self.session_id = group_id or sender_id
        self.message_str = text
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            self_id=self_id,
            type=self._mtype,
            group_id=group_id,
            group=SimpleNamespace(group_name=group_name or f"群{group_id}") if group_id else None,
            sender=SimpleNamespace(user_id=sender_id, nickname=sender_id),
            raw_message=raw,
            message=[],
        )

    def is_private_chat(self) -> bool:
        return not bool(self._group_id)

    def get_platform_name(self) -> str:
        return "aiocqhttp"

    def get_platform_id(self) -> str:
        return self._platform_id

    def get_session_id(self) -> str:
        return self.session_id

    def get_self_id(self) -> str:
        return self._self_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_id

    def get_group_id(self) -> str:
        return self._group_id

    def get_message_type(self):
        return self._mtype

    def get_message_str(self) -> str:
        return self._text

    def get_messages(self) -> list:
        return list(self.message_obj.message)

    def get_extra(self, key=None, default=None):
        if key is None:
            return self._extras
        return self._extras.get(key, default)

    def set_extra(self, key, value) -> None:
        self._extras[key] = value

    def stop_event(self) -> None:
        self._extras["_stopped"] = True

    def is_stopped(self) -> bool:
        return bool(self._extras.get("_stopped"))


def _make_platform_event(
    text: str,
    *,
    message_id: str,
    sender_id: str = "10001",
    self_id: str = "bot-A",
    platform_id: str = "qq1",
    group_id: str = "",
    group_name: str = "",
    persona_id: str = "default",
    raw_message: dict | None = None,
):
    return _PlatformEvent(
        text,
        message_id=message_id,
        sender_id=sender_id,
        self_id=self_id,
        platform_id=platform_id,
        group_id=group_id,
        group_name=group_name,
        persona_id=persona_id,
        raw_message=raw_message,
    )


async def _seed_native_source_and_memory(
    db: SQLiteDatabase,
    *,
    domain: str,
    scope: str,
    entry_id: str,
    source_id: str,
    content: str,
    created_at: float,
    sender_id: str = "10001",
    memory_type: str = "event",
    importance: float = 0.9,
) -> str:
    rev = await r3._add_native_source(
        db,
        scope,
        source_id=source_id,
        sender_id=sender_id,
        text=content,
        occurred_at=created_at,
    )
    await r3._add_memory(
        db,
        domain,
        entry_id=entry_id,
        payload={
            "memory_type": memory_type,
            "content": content,
            "importance": importance,
            "warmth": 0.7,
        },
        source_id=source_id,
        source_rev=rev,
        created_at=created_at,
    )
    return rev


# ---------------------------------------------------------------------------
# 1. A02-P01: Reverse interleave between append_conversation_messages (C)
#    and InternalAgentSubStage._save_to_history (B1, B2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a02_p01_reverse_interleave_save_to_history(tmp_path: Path):
    """P01: Share C committed via append_conversation_messages between read [A] and _save_to_history(B1, B2) must survive."""
    db_file = tmp_path / "p01_conv.db"
    db_chat = SQLiteDatabase(str(db_file))
    db_share = SQLiteDatabase(str(db_file))
    await db_chat.initialize()
    await db_share.initialize()
    try:
        conv_mgr_chat = ConversationManager(db_chat)
        conv_mgr_share = ConversationManager(db_share)
        umo = "qq1:FriendMessage:10001"
        cid = await conv_mgr_chat.new_conversation(umo, "qq1", persona_id="default")
        await conv_mgr_chat.update_conversation(
            umo, cid, history=[{"role": "user", "content": "msg-A"}]
        )
        conv_snapshot = await conv_mgr_chat.get_conversation(umo, cid)
        assert conv_snapshot is not None

        # Barrier: ensure proactive share C commits via second DB connection BEFORE _save_to_history writes.
        share_committed = asyncio.Event()

        async def _commit_share_c():
            ok = await conv_mgr_share.append_conversation_messages(
                umo,
                cid,
                [{"role": "assistant", "content": "share-C"}],
            )
            assert ok is True
            share_committed.set()

        await _commit_share_c()
        await asyncio.wait_for(share_committed.wait(), timeout=2.0)

        stage = InternalAgentSubStage()
        stage.conv_manager = conv_mgr_chat
        event = _make_platform_event("msg-B1", message_id="m-b1")
        req = ProviderRequest(
            prompt="msg-B1",
            session_id="10001",
            conversation=conv_snapshot,
        )
        all_messages = [
            Message(role="user", content="msg-A"),
            Message(role="user", content="msg-B1"),
            Message(role="assistant", content="reply-B2"),
        ]
        llm_response = LLMResponse(role="assistant", completion_text="reply-B2")

        await stage._save_to_history(
            event=event,
            req=req,
            llm_response=llm_response,
            all_messages=all_messages,
            runner_stats=None,
        )

        final_conv = await db_share.get_conversation_by_id(cid)
        assert final_conv is not None
        serialized = [json.dumps(m, ensure_ascii=False) for m in (final_conv.content or [])]
        assert any("msg-A" in s for s in serialized), f"Missing A: {serialized}"
        assert any("share-C" in s for s in serialized), (
            f"Proactive share C was overwritten by _save_to_history: {serialized}"
        )
        assert any("msg-B1" in s for s in serialized), f"Missing B1: {serialized}"
        assert any("reply-B2" in s for s in serialized), f"Missing B2: {serialized}"
    finally:
        await db_chat.engine.dispose()
        await db_share.engine.dispose()


# ---------------------------------------------------------------------------
# 2. A02-P04: Prewarmed OwnerLivingSnapshotCache retains recalled sentinel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a02_p04_prewarmed_living_snapshot_recall(tmp_path: Path, monkeypatch):
    """P04: Native friend_recall after prewarmed living snapshot must purge sentinel from next owner DM request."""
    monkeypatch.setattr("astrbot.core.companion_hooks.get_astrbot_root", lambda: str(tmp_path))

    db = SQLiteDatabase(str(tmp_path / "p04.db"))
    await db.initialize()
    sources = SourceManager(db)
    soul_store = SoulStateStore(tmp_path / "p04_soul.db")

    async def read_source(message_id: str, *, event=None, revision=None):
        return await sources.read(event, message_id, revision=revision)

    ctx = SimpleNamespace(
        db=db,
        _db=db,
        sources=sources,
        read_source=read_source,
        platform_state=None,
        companion_configuration={
            "identity": {"owner_ids": ["10001"]},
            "memory": {
                "enabled": True,
                "scope_control": {"private_recall_enabled": True, "group_recall_enabled": True},
                "memory_injection": {"enabled": True, "max_items": 8, "max_chars": 2400},
                "retrieval": {"mode": "basic", "embedding_enabled": False},
            },
            "life": {"enabled": False, "inject_into_chat": False},
        },
        get_config=lambda _origin=None: {
            "timezone": "Asia/Shanghai",
            "plugin_set": ["*"],
            "provider_settings": {"enable": True},
        },
    )
    manager = CompanionManager(ctx)
    ctx.companion = manager
    mem_refs = MemoryReferences(ctx)
    mem_refs.initialize()
    soul = SoulService(store=soul_store, context=ctx)
    ctx.companion_soul = soul
    hooks = CompanionHooks(ctx)
    ctx.companion_hooks = hooks

    async def _no_dream(payload, *, now):
        return None

    soul._generate_dream = _no_dream

    try:
        sentinel = "蓝色书签不可再现"
        dm_domain = _dm_domain("qq1", "bot-A", "default", "10001")
        dm_scope = _dm_scope("qq1", "bot-A", "10001")
        now_ts = time.time()

        # Record real source + memory + frozen sleep digest containing the sentinel.
        src_ev = _make_platform_event(sentinel, message_id="SRC-BOOKMARK-1")
        obs = SourceManager.freeze(src_ev)
        assert obs is not None
        await sources.record(obs)
        await _seed_native_source_and_memory(
            db,
            domain=dm_domain,
            scope=dm_scope,
            entry_id="MEM-BOOKMARK-1",
            source_id="SRC-BOOKMARK-KEEP-CHECK",
            content="无关的日常备忘一条",
            created_at=now_ts - 120,
        )
        # Bind MEM-BOOKMARK-SENTINEL directly to SRC-BOOKMARK-1 recorded through SourceManager.
        async with db.get_db() as session:
            row = await session.get(SourceHead, (dm_scope, "SRC-BOOKMARK-1"))
            assert row is not None and row.allowed is True
            src_rev = row.revision
        await r3._add_memory(
            db,
            dm_domain,
            entry_id="MEM-BOOKMARK-SENTINEL",
            payload={
                "memory_type": "event",
                "content": sentinel,
                "importance": 0.99,
                "warmth": 0.8,
            },
            source_id="SRC-BOOKMARK-1",
            source_rev=src_rev,
            created_at=now_ts - 60,
        )

        built = await soul.maybe_run_sleep_cycle(
            persona_id="default", domain=dm_domain, now_ts=now_ts
        )
        assert built["state"] == "built"
        assert sentinel in built["digest_text"]

        # Prewarm OwnerLivingSnapshotCache via normal schedule_refresh.
        probe_ev = _make_platform_event("prewarm", message_id="MSG-PREWARM")
        scope = hooks._owner_living_scope(
            probe_ev, "default", ctx.companion_configuration, dm_domain
        )
        hooks.owner_living_cache.schedule_refresh(
            scope, lambda: hooks._load_owner_living("default", "Asia/Shanghai", scope)
        )
        for task in list(hooks.owner_living_cache._tasks):
            await task
        warm = hooks.owner_living_cache.peek(scope, time.time())
        assert warm is not None and sentinel in (warm.digest_text or "")

        # Execute synthetic native friend_recall through SourceManager.freeze / record.
        recall_ev = _make_platform_event(
            "",
            message_id="SRC-BOOKMARK-1",
            raw_message={
                "post_type": "notice",
                "notice_type": "friend_recall",
                "message_id": "SRC-BOOKMARK-1",
                "user_id": "10001",
                "self_id": "bot-A",
            },
        )
        revoke_obs = SourceManager.freeze(recall_ev)
        assert revoke_obs is not None and revoke_obs.operation == "revoke"
        await sources.record(revoke_obs)

        # Verify get_frozen_digest no longer contains the recalled sentinel.
        digest_after = await soul.get_frozen_digest(
            persona_id="default",
            domain=dm_domain,
            viewer_scope="owner_private",
            now_ts=time.time(),
        )
        assert digest_after is None or sentinel not in (digest_after.get("digest_text") or "")

        # Prepare next owner DM turn "你好呀".
        turn_ev = _make_platform_event("你好呀", message_id="MSG-NEXT-TURN")
        await sources.record(SourceManager.freeze(turn_ev))
        req = ProviderRequest(
            prompt="你好呀",
            session_id="10001",
            contexts=[],
            system_prompt="You are Iris.",
            conversation=SimpleNamespace(cid="cid-p04", history="[]", token_usage=0),
        )
        await hooks.prepare(turn_ev, req)

        all_prompt_text = (req.system_prompt or "") + "\n" + "\n".join(
            str(getattr(p, "text", p)) for p in req.extra_user_content_parts
        )
        assert sentinel not in all_prompt_text, (
            f"Recalled sentinel leaked via prewarmed living snapshot: {all_prompt_text}"
        )
    finally:
        await hooks.owner_living_cache.close()
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# 3. A02-P07: Group recall must scrub group_radar on COLD owner living load
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a02_p07_group_recall_cold_snapshot(tmp_path: Path, monkeypatch):
    """P07: Group G22 message revoked via native group_recall must not appear in COLD owner DM living request."""
    monkeypatch.setattr("astrbot.core.companion_hooks.get_astrbot_root", lambda: str(tmp_path))

    db = SQLiteDatabase(str(tmp_path / "p07.db"))
    await db.initialize()
    sources = SourceManager(db)
    soul_store = SoulStateStore(tmp_path / "p07_soul.db")

    async def read_source(message_id: str, *, event=None, revision=None):
        return await sources.read(event, message_id, revision=revision)

    ctx = SimpleNamespace(
        db=db,
        _db=db,
        sources=sources,
        read_source=read_source,
        platform_state=None,
        companion_configuration={
            "identity": {"owner_ids": ["10001"]},
            "memory": {
                "enabled": True,
                "scope_control": {"private_recall_enabled": True, "group_recall_enabled": True},
                "memory_injection": {"enabled": True, "max_items": 8, "max_chars": 2400},
                "retrieval": {"mode": "basic", "embedding_enabled": False},
            },
            "life": {"enabled": False, "inject_into_chat": False},
            "proactive": {"excluded_group_ids": []},
        },
        get_config=lambda _origin=None: {
            "timezone": "Asia/Shanghai",
            "plugin_set": ["*"],
            "provider_settings": {"enable": True},
        },
    )
    manager = CompanionManager(ctx)
    ctx.companion = manager
    mem_refs = MemoryReferences(ctx)
    mem_refs.initialize()
    soul = SoulService(store=soul_store, context=ctx)
    ctx.companion_soul = soul
    hooks = CompanionHooks(ctx)
    ctx.companion_hooks = hooks

    try:
        secret_group_text = "周日到西湖参加采风顺便带相机拍照"
        grp_ev = _make_platform_event(
            secret_group_text,
            message_id="GRP22-MSG-1",
            sender_id="member-99",
            group_id="22",
            group_name="测试群22",
        )
        grp_obs = SourceManager.freeze(grp_ev)
        assert grp_obs is not None
        await sources.record(grp_obs)

        grp_req = ProviderRequest(prompt=secret_group_text, session_id="qq1:GroupMessage:22")
        await _wire_nextgen_turn_seams(grp_ev, grp_req, ctx)

        # Native group_recall revokes GRP22-MSG-1.
        recall_ev = _make_platform_event(
            "",
            message_id="GRP22-MSG-1",
            sender_id="member-99",
            group_id="22",
            raw_message={
                "post_type": "notice",
                "notice_type": "group_recall",
                "message_id": "GRP22-MSG-1",
                "group_id": "22",
                "user_id": "member-99",
                "self_id": "bot-A",
            },
        )
        revoke_obs = SourceManager.freeze(recall_ev)
        assert revoke_obs is not None and revoke_obs.operation == "revoke"
        await sources.record(revoke_obs)

        # COLD-load owner living snapshot (empty cache) and prepare next owner DM request.
        dm_domain = _dm_domain("qq1", "bot-A", "default", "10001")
        dm_probe = _make_platform_event("你好呀", message_id="DM-MSG-1")
        await sources.record(SourceManager.freeze(dm_probe))
        scope = hooks._owner_living_scope(
            dm_probe, "default", ctx.companion_configuration, dm_domain
        )
        assert hooks.owner_living_cache.peek(scope, time.time()) is None

        # Cold load populates the cache on first read / refresh, then owner DM turn prepares request.
        hooks.owner_living_cache.schedule_refresh(
            scope, lambda: hooks._load_owner_living("default", "Asia/Shanghai", scope)
        )
        for task in list(hooks.owner_living_cache._tasks):
            await task

        dm_req = ProviderRequest(
            prompt="你好呀",
            session_id="10001",
            contexts=[],
            system_prompt="You are Iris.",
            conversation=SimpleNamespace(cid="cid-p07", history="[]", token_usage=0),
        )
        await hooks.prepare(dm_probe, dm_req)

        all_prompt_text = (dm_req.system_prompt or "") + "\n" + "\n".join(
            str(getattr(p, "text", p)) for p in dm_req.extra_user_content_parts
        )
        assert "西湖" not in all_prompt_text and secret_group_text not in all_prompt_text, (
            f"Recalled group moment leaked into owner DM request after cold load: {all_prompt_text}"
        )
    finally:
        await hooks.owner_living_cache.close()
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# 4. A02-T02: Natural arrangement / plan queries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a02_t02_natural_arrangement_queries(tmp_path: Path, monkeypatch):
    """T02: Natural phrasing ('明天下午有什么安排', '12月19日有什么计划', '今天下午有哪些安排') resolves properly."""
    monkeypatch.setattr(temporal_mod, "datetime", r3._FrozenDateTime)
    monkeypatch.setattr(r3, "FIXED_NOW", FIXED_NOW)

    db, ctx, _manager, hooks, dm_scope, dm_domain, _grp_scope = await r3._build_real_stack(tmp_path)
    try:
        dec16_pm = datetime(2026, 12, 16, 14, 0, tzinfo=TZ).timestamp()
        rev_prop19 = await r3._add_native_source(
            db,
            dm_scope,
            source_id="SRC-DEC16-PROP19",
            sender_id="owner-r3",
            text="今天下午约定12月19日去青峰山看雾凇",
            occurred_at=dec16_pm,
        )
        await r3._add_memory(
            db,
            dm_domain,
            entry_id="MEM-PLAN-DEC19",
            payload={
                "memory_type": "commitment",
                "content": "12月16日下午约定12月19日去青峰山看雾凇",
                "continuity_status": "open",
                "_continuity_key": "plan:qingfeng",
                "subject_id": "owner-r3",
                "importance": 0.8,
            },
            source_id="SRC-DEC16-PROP19",
            source_rev=rev_prop19,
            created_at=dec16_pm,
        )

        failures: list[str] = []

        # (1) "明天下午有什么安排" -> must hit Dec-17 Nan'an reschedule, NOT Dec-16 ginkgo / Dec-19 Qingfengshan
        res_tomorrow = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=dm_scope,
            domain=dm_domain,
            message_id="Q-T02-TOMORROW",
            query_text="明天下午有什么安排",
            prior_contexts=[],
        )
        if "MEM-PLAN-RESCHED" not in res_tomorrow["initial_memory_ids"]:
            failures.append(
                f"(1) tomorrow expected MEM-PLAN-RESCHED, got ids={res_tomorrow['initial_memory_ids']}"
            )
        if "MEM-DEC16-PM" in res_tomorrow["initial_memory_ids"]:
            failures.append(
                f"(1) tomorrow leaked MEM-DEC16-PM: ids={res_tomorrow['initial_memory_ids']}"
            )
        if "MEM-PLAN-DEC19" in res_tomorrow["initial_memory_ids"]:
            failures.append(
                f"(1) tomorrow leaked MEM-PLAN-DEC19: ids={res_tomorrow['initial_memory_ids']}"
            )

        # (2) "12月19日有什么计划" -> must hit Dec-19 Qingfengshan
        res_dec19 = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=dm_scope,
            domain=dm_domain,
            message_id="Q-T02-DEC19",
            query_text="12月19日有什么计划",
            prior_contexts=[],
        )
        if "MEM-PLAN-DEC19" not in res_dec19["initial_memory_ids"]:
            failures.append(
                f"(2) dec19 expected MEM-PLAN-DEC19, got ids={res_dec19['initial_memory_ids']}"
            )

        # (3) "今天下午有哪些安排" -> must distinguish today's Dec-16 execution from future Dec-19 plan
        res_today = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=dm_scope,
            domain=dm_domain,
            message_id="Q-T02-TODAY",
            query_text="今天下午有哪些安排",
            prior_contexts=[],
        )
        if "MEM-PLAN-DEC19" in res_today["initial_memory_ids"]:
            failures.append(
                f"(3) today leaked future MEM-PLAN-DEC19: ids={res_today['initial_memory_ids']}"
            )
        assert not failures, "Natural arrangement query failures:\n" + "\n".join(failures)
    finally:
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# 5. A02-T04: Mid-text corrections across temporal quote, life/REM/living,
#    and group participation judge prompt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a02_t04_mid_text_corrections(tmp_path: Path, monkeypatch):
    """T04: Mid-text dates and mid-text corrections must survive clipping in quote, life/REM/living, and group judge."""
    monkeypatch.setattr(temporal_mod, "datetime", r3._FrozenDateTime)
    monkeypatch.setattr(r3, "FIXED_NOW", FIXED_NOW)

    failures: list[str] = []

    # (a) Long quote with Dec-13 in middle (offset 2200) and earlier Dec-16 mention in prior context
    db, ctx, _manager, hooks, dm_scope, dm_domain, _grp_scope = await r3._build_real_stack(tmp_path)
    try:
        mid_quote = ("甲" * 2200) + "。12月13日下午聊了书立。" + ("乙" * 6400)
        assert len(mid_quote) > 8192
        res_a = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=dm_scope,
            domain=dm_domain,
            message_id="Q-T04-MIDQUOTE",
            query_text="那天下午聊了什么",
            prior_contexts=[{"role": "user", "content": "刚才提到12月16日那次"}],
            quoted_source=("QUOTE-MID-13", mid_quote),
        )
        if "MEM-DEC13-PM" not in res_a["initial_memory_ids"]:
            failures.append(
                f"(a) mid-quote Dec-13 dropped when slicing >8192 quote: ids={res_a['initial_memory_ids']}"
            )
    finally:
        await db.engine.dispose()

    # (b) 264-char event with "最后改到南岸。" in the middle across life.py, sleep_memory.py, living_snapshot.py
    db_b = SQLiteDatabase(str(tmp_path / "t04_b_life.db"))
    await db_b.initialize()
    soul_store_b = SoulStateStore(tmp_path / "t04_b_soul.db")
    try:
        owner_dom = _dm_domain("qq1", "bot-A", "default", "owner-A")
        owner_sc = _dm_scope("qq1", "bot-A", "owner-A")
        mid_event = "约好北湖见面。" + ("相关说明。" * 24) + "最后改到南岸。" + ("相关说明。" * 26)
        assert len(mid_event) == 264

        await _seed_native_source_and_memory(
            db_b,
            domain=owner_dom,
            scope=owner_sc,
            entry_id="mem-264-mid",
            source_id="src-264-mid",
            content=mid_event,
            created_at=FIXED_NOW.timestamp() - 300,
            sender_id="owner-A",
            memory_type="event",
            importance=0.9,
        )

        class _Journal:
            async def find_owner_diary_domains(self):
                return [owner_dom]

        ctx_b = SimpleNamespace(
            companion=SimpleNamespace(database=db_b, journal=_Journal()),
            companion_configuration={"capabilities": {"memory": True}, "memory": {}},
        )
        local_ctx, _ = await _owner_private_context(
            ctx_b,
            FIXED_NOW.date().isoformat(),
            (FIXED_NOW - timedelta(days=1)).date().isoformat(),
            FIXED_NOW,
            {},
        )
        recent = local_ctx.get("recent_memories", [])
        if not (recent and "南岸" in recent[0]["content"]):
            failures.append(
                f"(b1) mid-text correction lost in life.py recent_memories: {recent}"
            )

        rem_ctx, _ = await _owner_private_context(
            ctx_b,
            FIXED_NOW.date().isoformat(),
            (FIXED_NOW - timedelta(days=1)).date().isoformat(),
            FIXED_NOW,
            {},
            rem_domain=owner_dom,
        )
        rem_records = rem_ctx.get("rem_records", [])
        if not (rem_records and "南岸" in rem_records[0]["summary"]):
            failures.append(
                f"(b2) mid-text correction lost in life.py rem_records: {rem_records}"
            )

        engine = SleepMemoryEngine(soul_store_b)
        digest = await engine.compile_memory_digest(
            persona_id="default",
            domain=owner_dom,
            records=rem_records,
            scope_tag="owner_private",
            now_ts=FIXED_NOW.timestamp(),
        )
        if not (digest is not None and "南岸" in digest["digest_text"]):
            failures.append(
                f"(b3) mid-text correction lost in sleep_memory.py digest: {digest}"
            )

        snap = LivingSnapshot(
            scope=OwnerScope("inst", "qq1", "owner-A", 1, owner_dom),
            generation=1,
            digest_text=mid_event,
            digest_valid_until=FIXED_NOW.timestamp() + 3600,
            synergy_brief=json.dumps(
                {
                    "group_radar": [
                        {"group_name": "测试群", "summary": mid_event, "event_hash": "h1"}
                    ]
                },
                ensure_ascii=False,
            ),
        )
        brief_text = render_owner_brief(snap, now_ts=FIXED_NOW.timestamp())
        synergy_text, _ = render_owner_synergy_brief(
            snap, now_ts=FIXED_NOW.timestamp(), already_shown_text=brief_text
        )
        if "南岸" not in brief_text:
            failures.append(
                f"(b4) mid-text correction lost in living_snapshot.py render_owner_brief: {brief_text}"
            )
        if "南岸" not in synergy_text:
            failures.append(
                f"(b5) mid-text correction lost in living_snapshot.py render_owner_synergy_brief: {synergy_text}"
            )
    finally:
        soul_store_b.close()
        await db_b.engine.dispose()

    # (c) Group participation (participation.py): mid-text "已取消" in quote and "不要插话" in current message
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine_c = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine_c.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory_c = async_sessionmaker(engine_c, expire_on_commit=False)
    fake_db_c = grp_fix._FakeDB(factory_c)

    try:
        scope_c = '["aiocqhttp","default","42","GroupMessage","123"]'
        quote_text = ("说明。" * 50) + "已取消" + ("说明。" * 50)
        cur_text = ("这是群友的发言。" * 26) + "不要插话" + ("这是群友的发言。" * 26)
        assert len(quote_text) > 120 and len(cur_text) > 320

        records = {
            ("0", "r"): {
                "state": "available",
                "source_kind": "platform_message",
                "sender_id": "42",
                "text": quote_text,
                "occurred_at": 1000.0,
                "reply_to": [],
                "mentions": [],
                "assets": [],
            },
            **{
                (str(idx), "r"): {
                    "state": "available",
                    "source_kind": "platform_message",
                    "sender_id": "77",
                    "text": f"群友中间闲聊第{idx}句",
                    "occurred_at": 1000.0 + idx * 10,
                    "reply_to": [],
                    "mentions": [],
                    "assets": [],
                }
                for idx in range(1, 19)
            },
            ("19", "r"): {
                "state": "available",
                "source_kind": "platform_message",
                "sender_id": "2",
                "text": cur_text,
                "occurred_at": 1300.0,
                "reply_to": ["0"],
                "mentions": [],
                "assets": [],
            },
        }
        async with factory_c() as session:
            for sid, rev in records:
                session.add(SourceHead(scope=scope_c, source_id=sid, revision=rev))
            await session.commit()

        sources_c = grp_fix._FakeSources(fake_db_c, records, scope_c)
        provider_c = SimpleNamespace(
            get_model=lambda: "kimi-k2.8-preview", provider_config={"id": "p"}
        )
        judge = AsyncMock(return_value=LLMResponse(role="assistant", completion_text="**LISTEN**"))
        context_c = SimpleNamespace(
            sources=sources_c,
            get_all_providers=lambda: [provider_c],
            llm_generate=judge,
            companion_configuration={"proactive": {"quiet_hours_start": 0, "quiet_hours_end": 0}},
        )
        context_c.companion_hooks = SimpleNamespace(context=context_c, active=True)
        event_c, _ = grp_fix._make_event(
            sender_id="2", bot_id="42", group_id="123", message_id="19", text=cur_text
        )
        admission_c = GroupAdmission(
            context_c.companion_hooks, scope_c, event_c.unified_msg_origin, "19", "r"
        )
        event_c.set_extra("_companion_group_admission", admission_c)

        await should_join_group(event_c, admission_c)
        assert judge.await_count >= 1
        prompt_text = judge.call_args.kwargs["prompt"]
        excerpt_json = json.loads(prompt_text.split("\n\n")[0])
        if "已取消" not in excerpt_json[-1]["reply_context"][0]["text"]:
            failures.append(
                f"(c1) mid-quote '已取消' lost in judge excerpt: {excerpt_json[-1]['reply_context']}"
            )
        if "不要插话" not in excerpt_json[-1]["text"]:
            failures.append(
                f"(c2) mid-text '不要插话' lost in judge excerpt: {excerpt_json[-1]['text']}"
            )
    finally:
        await engine_c.dispose()

    assert not failures, "Mid-text correction failures:\n" + "\n".join(failures)
