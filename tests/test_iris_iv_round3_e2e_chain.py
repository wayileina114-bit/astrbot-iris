"""Round 3 end-to-end integration tests through real CompanionHooks -> CompanionManager -> MemoryService -> ToolLoopAgentRunner -> model invocation boundary."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import update

import astrbot.core.companion.temporal as temporal_mod
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
from astrbot.core.companion.evidence import COMPANION_EVIDENCE_HEADER
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.companion.memory_references import MemoryReferences
from astrbot.core.companion.temporal import parse_time_intent
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.provider.provider import Provider
from astrbot.core.source_manager import SourceManager

TZ8 = timezone(timedelta(hours=8))
FIXED_NOW = datetime(2026, 12, 16, 20, 0, tzinfo=TZ8)


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW.astimezone(tz) if tz is not None else FIXED_NOW.replace(tzinfo=None)


class _DummyToolExecutor(BaseFunctionToolExecutor):
    async def execute(self, tool, run_context, **tool_args):
        if False:
            yield


class _CapturingProvider(Provider):
    """Stub ONLY the external model network boundary while recording actual request payloads."""

    def __init__(self, model_name="gemini-4-neon-high"):
        super().__init__({"id": "prov-capture", "max_context_tokens": 0}, {})
        self._model = model_name
        self.captured_payloads: list[dict] = []

    def get_current_key(self) -> str:
        return "test-key"

    def set_key(self, key: str):
        pass

    async def get_models(self) -> list[str]:
        return [self._model]

    def get_model(self) -> str:
        return self._model

    async def text_chat(self, **payload) -> LLMResponse:
        self.captured_payloads.append(payload)
        return LLMResponse(
            role="assistant",
            completion_text=json.dumps(
                {"choice": "continue", "delivery": "text", "reply": "ok", "private": {"reflection": ""}},
                ensure_ascii=False,
            ),
            finish_reason="stop",
        )


def _extract_evidence_from_payload(payload: dict) -> str:
    parts = payload.get("extra_user_content_parts") or []
    texts = []
    for part in parts:
        text = getattr(part, "text", None)
        if text is None and isinstance(part, dict):
            text = part.get("text")
        if isinstance(text, str) and text.startswith(COMPANION_EVIDENCE_HEADER):
            texts.append(text)
    return "\n".join(texts)


class _HostEvent:
    """Minimal weakref-capable host event matching AstrMessageEvent contract."""

    def __init__(
        self,
        text: str,
        *,
        message_id: str,
        sender_id: str = "owner-r3",
        self_id: str = "bot-r3",
        group_id: str = "",
        persona_id: str = "p-r3",
    ):
        mtype = MessageType.GROUP_MESSAGE if group_id else MessageType.FRIEND_MESSAGE
        self._text = text
        self._sender_id = sender_id
        self._self_id = self_id
        self._group_id = group_id
        self._mtype = mtype
        self._extras: dict = {"_trace_persona_id": persona_id}
        self.unified_msg_origin = (
            f"aiocqhttp:GroupMessage:{group_id}"
            if group_id
            else f"aiocqhttp:FriendMessage:{sender_id}"
        )
        self.session_id = group_id or sender_id
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            self_id=self_id,
            type=mtype,
            group_id=group_id,
            sender=SimpleNamespace(user_id=sender_id, nickname=sender_id),
            raw_message={},
            message=[],
        )

    def get_platform_name(self):
        return "aiocqhttp"

    def get_platform_id(self):
        return "aiocqhttp"

    def get_session_id(self):
        return self.session_id

    def get_self_id(self):
        return self._self_id

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        return self._sender_id

    def get_group_id(self):
        return self._group_id

    def get_message_type(self):
        return self._mtype

    def get_message_str(self):
        return self._text

    def get_extra(self, key=None, default=None):
        if key is None:
            return self._extras
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def stop_event(self):
        self._extras["_stopped"] = True

    def is_stopped(self):
        return bool(self._extras.get("_stopped"))


def _make_event(
    text: str,
    *,
    message_id: str,
    sender_id: str = "owner-r3",
    self_id: str = "bot-r3",
    group_id: str = "",
    persona_id: str = "p-r3",
):
    return _HostEvent(
        text,
        message_id=message_id,
        sender_id=sender_id,
        self_id=self_id,
        group_id=group_id,
        persona_id=persona_id,
    )


async def _add_native_source(
    db: SQLiteDatabase,
    scope: str,
    *,
    source_id: str,
    sender_id: str,
    text: str,
    occurred_at: float,
    reply_to: list[str] | None = None,
) -> str:
    payload = {
        "schema_version": 1,
        "source_kind": "platform_message",
        "message_id": source_id,
        "sender_id": sender_id,
        "sender_name": sender_id,
        "text": text,
        "mentions": [],
        "assets": [],
        "reply_to": list(reply_to or []),
        "occurred_at": occurred_at,
    }
    encoded = json.dumps(payload, ensure_ascii=False)
    rev = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    async with db.get_db() as session:
        session.add(
            SourceHead(
                scope=scope,
                source_id=source_id,
                revision=rev,
                allowed=True,
                conflicted=False,
                created_at=occurred_at,
                updated_at=occurred_at,
            )
        )
        session.add(
            SourceRevision(
                scope=scope,
                source_id=source_id,
                revision=rev,
                content=encoded,
                created_at=occurred_at,
            )
        )
        await session.commit()
    return rev


async def _add_memory(
    db: SQLiteDatabase,
    domain: str,
    *,
    entry_id: str,
    payload: dict,
    source_id: str,
    source_rev: str,
    created_at: float,
    revision: int = 1,
):
    async with db.get_db() as session:
        session.add(
            CompanionHead(
                domain=domain,
                kind="memory",
                entry_id=entry_id,
                revision=revision,
                allowed=True,
                created_at=created_at,
                updated_at=created_at,
            )
        )
        session.add(
            CompanionRevision(
                domain=domain,
                kind="memory",
                entry_id=entry_id,
                revision=revision,
                payload=json.dumps(payload, ensure_ascii=False),
                source_refs=json.dumps([{"message_id": source_id, "revision": source_rev}]),
                created_at=created_at,
            )
        )
        await session.commit()


async def _build_real_stack(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "round3_e2e.db"))
    await db.initialize()
    sources = SourceManager(db)

    async def read_source(message_id: str, *, event=None, revision=None):
        return await sources.read(event, message_id, revision=revision)

    ctx = SimpleNamespace(
        db=db,
        _db=db,
        sources=sources,
        read_source=read_source,
        platform_state=None,
        companion_configuration={
            "identity": {"owner_ids": ["owner-r3"]},
            "memory": {
                "enabled": True,
                "scope_control": {
                    "private_recall_enabled": True,
                    "group_recall_enabled": True,
                },
                "memory_injection": {
                    "enabled": True,
                    "max_items": 8,
                    "max_chars": 2400,
                },
                "retrieval": {
                    "mode": "basic",
                    "embedding_enabled": False,
                },
                "retrieval_advanced": {},
            },
            "life": {"enabled": False, "inject_into_chat": False},
        },
        get_config=lambda _origin: {"timezone": "Asia/Shanghai"},
    )
    manager = CompanionManager(ctx)
    ctx.companion = manager
    mem_refs = MemoryReferences(ctx)
    mem_refs.initialize()
    hooks = CompanionHooks(ctx)
    hooks.active = True
    ctx.companion_hooks = hooks

    # Seed isolated owner DM + unrelated group memories
    dm_probe = _make_event("seed", message_id="SEED-DM")
    dm_scope = sources._scope(dm_probe)
    dm_domain = manager.domain(dm_probe)

    grp_probe = _make_event("seed", message_id="SEED-GRP", sender_id="guest-99", group_id="grp-other")
    grp_scope = sources._scope(grp_probe)
    grp_domain = manager.domain(grp_probe)

    ts_dec13 = datetime(2026, 12, 13, 15, 10, tzinfo=TZ8).timestamp()
    ts_dec14 = datetime(2026, 12, 14, 14, 0, tzinfo=TZ8).timestamp()
    ts_dec15 = datetime(2026, 12, 15, 15, 0, tzinfo=TZ8).timestamp()
    ts_dec15_plan = datetime(2026, 12, 15, 21, 0, tzinfo=TZ8).timestamp()
    ts_dec16_resched = datetime(2026, 12, 16, 10, 30, tzinfo=TZ8).timestamp()
    ts_dec16_pm = datetime(2026, 12, 16, 14, 20, tzinfo=TZ8).timestamp()

    rev_13 = await _add_native_source(
        db, dm_scope, source_id="SRC-DEC13", sender_id="owner-r3",
        text="12月13日下午聊了樱桃木书立的尺寸", occurred_at=ts_dec13,
    )
    rev_14 = await _add_native_source(
        db, dm_scope, source_id="SRC-DEC14", sender_id="owner-r3",
        text="12月14日下午聊了旧胶片相机", occurred_at=ts_dec14,
    )
    rev_15 = await _add_native_source(
        db, dm_scope, source_id="SRC-DEC15", sender_id="owner-r3",
        text="12月15日下午聊了雨伞修补", occurred_at=ts_dec15,
    )
    rev_15_plan = await _add_native_source(
        db, dm_scope, source_id="SRC-PLAN-ORIG", sender_id="owner-r3",
        text="昨天约好12月16日下午去北湖茶馆喝热柚子茶", occurred_at=ts_dec15_plan,
    )
    rev_16_resched = await _add_native_source(
        db, dm_scope, source_id="SRC-PLAN-RESCHED", sender_id="owner-r3",
        text="原定今天下午的北湖茶馆之约改期到明天下午去南岸书屋喝焦糖红茶",
        occurred_at=ts_dec16_resched,
    )
    rev_16_pm = await _add_native_source(
        db, dm_scope, source_id="SRC-DEC16", sender_id="owner-r3",
        text="12月16日下午聊了银杏叶标本", occurred_at=ts_dec16_pm,
    )
    rev_grp_13 = await _add_native_source(
        db, grp_scope, source_id="SRC-GRP-13", sender_id="guest-99",
        text="12月13日下午群里聊了周末爬山路线", occurred_at=ts_dec13,
    )

    await _add_memory(
        db, dm_domain, entry_id="MEM-DEC13-PM",
        payload={"memory_type": "event", "content": "12月13日下午聊了樱桃木书立的尺寸"},
        source_id="SRC-DEC13", source_rev=rev_13, created_at=ts_dec13,
    )
    await _add_memory(
        db, dm_domain, entry_id="MEM-DEC14-DIST",
        payload={"memory_type": "event", "content": "12月14日下午聊了旧胶片相机"},
        source_id="SRC-DEC14", source_rev=rev_14, created_at=ts_dec14,
    )
    await _add_memory(
        db, dm_domain, entry_id="MEM-DEC15-DIST",
        payload={"memory_type": "event", "content": "12月15日下午聊了雨伞修补"},
        source_id="SRC-DEC15", source_rev=rev_15, created_at=ts_dec15,
    )
    await _add_memory(
        db, dm_domain, entry_id="MEM-DEC16-PM",
        payload={"memory_type": "event", "content": "12月16日下午聊了银杏叶标本"},
        source_id="SRC-DEC16", source_rev=rev_16_pm, created_at=ts_dec16_pm,
    )
    # 3-stage commitment: proposed Dec 15 for Dec 16 afternoon -> rescheduled Dec 16 morning to Dec 17 afternoon
    await _add_memory(
        db, dm_domain, entry_id="MEM-PLAN-ORIG",
        payload={
            "memory_type": "commitment",
            "continuity_status": "open",
            "_continuity_key": "plan:tea_house",
            "subject_id": "owner-r3",
            "content": "约好12月16日下午去北湖茶馆喝热柚子茶",
        },
        source_id="SRC-PLAN-ORIG", source_rev=rev_15_plan, created_at=ts_dec15_plan,
    )
    await _add_memory(
        db, dm_domain, entry_id="MEM-PLAN-RESCHED",
        payload={
            "memory_type": "commitment",
            "continuity_status": "open",
            "_continuity_key": "plan:tea_house",
            "subject_id": "owner-r3",
            "content": "原定12月16日下午的北湖茶馆之约已改期到明天（12月17日下午）去南岸书屋喝焦糖红茶",
        },
        source_id="SRC-PLAN-RESCHED", source_rev=rev_16_resched, created_at=ts_dec16_resched,
    )
    await _add_memory(
        db, grp_domain, entry_id="MEM-GRP-13",
        payload={"memory_type": "event", "content": "12月13日下午群里聊了周末爬山路线"},
        source_id="SRC-GRP-13", source_rev=rev_grp_13, created_at=ts_dec13,
    )

    return db, ctx, manager, hooks, dm_scope, dm_domain, grp_scope


async def _run_real_turn(
    *,
    db: SQLiteDatabase,
    ctx,
    hooks: CompanionHooks,
    scope: str,
    domain: str | None,
    message_id: str,
    query_text: str,
    prior_contexts: list[dict] | None = None,
    quoted_source: tuple[str, str] | None = None,
    sender_id: str = "owner-r3",
    group_id: str = "",
    stale_bump_memory_id: str | None = None,
):
    """Execute REAL CompanionHooks.prepare -> REAL ToolLoopAgentRunner -> model invocation boundary."""
    ts_now = FIXED_NOW.timestamp()
    context_source_ids = []
    reply_to = []
    if quoted_source is not None:
        q_id, q_text = quoted_source
        q_rev = await _add_native_source(
            db, scope, source_id=q_id, sender_id=sender_id, text=q_text, occurred_at=ts_now - 120
        )
        context_source_ids.append((q_id, q_rev))
        reply_to.append(q_id)

    await _add_native_source(
        db, scope, source_id=message_id, sender_id=sender_id, text=query_text,
        occurred_at=ts_now, reply_to=reply_to,
    )

    ev = _make_event(query_text, message_id=message_id, sender_id=sender_id, group_id=group_id)
    req = ProviderRequest(
        prompt=query_text,
        session_id=ev.session_id,
        contexts=list(prior_contexts or []),
        system_prompt="You are Gemini.",
        model="gemini-4-neon-high",
        conversation=SimpleNamespace(cid=f"cid-{message_id}", history="[]", token_usage=0),
    )
    req.context_source_ids = tuple(context_source_ids)

    await hooks.prepare(ev, req)

    initial_memory_ids = [
        item["memory_id"]
        for item in (ev.get_extra("_companion_evidence_data") or {}).get("memory", [])
    ]

    provider = _CapturingProvider()
    runner = ToolLoopAgentRunner()
    run_ctx = ContextWrapper(context=SimpleNamespace(event=ev, context=ctx))
    await runner.reset(
        provider=provider,
        request=req,
        run_context=run_ctx,
        tool_executor=_DummyToolExecutor(),
        agent_hooks=BaseAgentRunHooks(),
        streaming=False,
    )
    async for _ in runner.step():
        pass
    assert len(provider.captured_payloads) >= 1
    initial_payload = provider.captured_payloads[-1]
    initial_evidence = _extract_evidence_from_payload(initial_payload)

    refreshed_payload = None
    refreshed_evidence = ""
    refreshed_memory_ids = []
    if stale_bump_memory_id and domain is not None:
        # Mutate the injected memory head revision in real SQLite so provider_view raises
        # a genuine StaleInjectedEvidenceError and triggers real hooks.refresh_stale_injected_context!
        async with db.get_db() as session:
            head = await session.get(CompanionHead, (domain, "memory", stale_bump_memory_id))
            assert head is not None
            cur_rev = int(head.revision)
            row = await session.get(
                CompanionRevision, (domain, "memory", stale_bump_memory_id, cur_rev)
            )
            assert row is not None
            new_rev = cur_rev + 1
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="memory",
                    entry_id=stale_bump_memory_id,
                    revision=new_rev,
                    payload=row.payload,
                    source_refs=row.source_refs,
                    created_at=row.created_at,
                )
            )
            await session.execute(
                update(CompanionHead)
                .where(
                    CompanionHead.domain == domain,
                    CompanionHead.kind == "memory",
                    CompanionHead.entry_id == stale_bump_memory_id,
                )
                .values(revision=new_rev)
            )
            await session.commit()

        runner2 = ToolLoopAgentRunner()
        await runner2.reset(
            provider=provider,
            request=req,
            run_context=ContextWrapper(context=SimpleNamespace(event=ev, context=ctx)),
            tool_executor=_DummyToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=False,
        )
        async for _ in runner2.step():
            pass
        assert len(provider.captured_payloads) >= 2
        refreshed_payload = provider.captured_payloads[-1]
        refreshed_evidence = _extract_evidence_from_payload(refreshed_payload)
        refreshed_memory_ids = [
            item["memory_id"]
            for item in (ev.get_extra("_companion_evidence_data") or {}).get("memory", [])
        ]

    return {
        "event": ev,
        "initial_memory_ids": initial_memory_ids,
        "initial_evidence": initial_evidence,
        "initial_payload": initial_payload,
        "refreshed_memory_ids": refreshed_memory_ids,
        "refreshed_evidence": refreshed_evidence,
        "refreshed_payload": refreshed_payload,
    }


@pytest.mark.asyncio
async def test_p0_real_chain_three_context_sources_switch_isolation_and_refresh(
    tmp_path, monkeypatch
):
    """P0: Real hooks -> CompanionManager -> MemoryService -> ToolLoopAgentRunner -> model request across 3 Dec-13 sources, forced refresh, explicit switch, and privacy isolation."""
    monkeypatch.setattr(temporal_mod, "datetime", _FrozenDateTime)
    db, ctx, _manager, hooks, dm_scope, dm_domain, grp_scope = await _build_real_stack(tmp_path)
    try:
        # Source 1: Ordinary prior turn (NOT quoted -> verify prepared.sources only has current msg!)
        res_prior = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=dm_scope, domain=dm_domain,
            message_id="TURN-S1",
            query_text="下午我们聊了什么",
            prior_contexts=[
                {"role": "user", "content": "刚才提到12月13日那次"},
                {"role": "assistant", "content": "嗯，怎么啦？"},
            ],
            stale_bump_memory_id="MEM-DEC13-PM",
        )
        # Confirm ordinary prior turn did NOT enter prepared.sources (comes from request.contexts)
        prepared_s1 = res_prior["event"].get_extra("_companion_prepared")
        assert [s.message_id for s in prepared_s1.sources] == ["TURN-S1"]
        spec_s1 = res_prior["event"].get_extra("_companion_recall_spec")
        intent_s1 = parse_time_intent(spec_s1[4], now=FIXED_NOW, context_text=spec_s1[3])
        assert (intent_s1.display_start, intent_s1.display_end) == ("2026-12-13", "2026-12-13")
        assert "MEM-DEC13-PM" in res_prior["initial_memory_ids"]
        assert "MEM-DEC16-PM" not in res_prior["initial_memory_ids"]
        assert "樱桃木书立" in res_prior["initial_evidence"]
        assert "银杏叶标本" not in res_prior["initial_evidence"]
        # Forced stale refresh MUST preserve the Dec 13 window and NOT fall back to Dec 16!
        assert "MEM-DEC13-PM" in res_prior["refreshed_memory_ids"]
        assert "MEM-DEC16-PM" not in res_prior["refreshed_memory_ids"]
        assert "樱桃木书立" in res_prior["refreshed_evidence"]
        assert "银杏叶标本" not in res_prior["refreshed_evidence"]

        # Source 2: Quoted / reply-to message carrying Dec 13 (both initial and forced refresh)
        res_quote = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=dm_scope, domain=dm_domain,
            message_id="TURN-S2",
            query_text="下午我们聊了什么",
            quoted_source=("QUOTE-S2", "12月13日那次聊得挺开心"),
            stale_bump_memory_id="MEM-DEC13-PM",
        )
        spec_s2 = res_quote["event"].get_extra("_companion_recall_spec")
        intent_s2 = parse_time_intent(spec_s2[4], now=FIXED_NOW, context_text=spec_s2[3])
        assert (intent_s2.display_start, intent_s2.display_end) == ("2026-12-13", "2026-12-13")
        assert "MEM-DEC13-PM" in res_quote["initial_memory_ids"]
        assert "MEM-DEC16-PM" not in res_quote["initial_memory_ids"]
        assert "樱桃木书立" in res_quote["initial_evidence"]
        assert "银杏叶标本" not in res_quote["initial_evidence"]
        assert "MEM-DEC13-PM" in res_quote["refreshed_memory_ids"]
        assert "MEM-DEC16-PM" not in res_quote["refreshed_memory_ids"]
        assert "樱桃木书立" in res_quote["refreshed_evidence"]
        assert "银杏叶标本" not in res_quote["refreshed_evidence"]

        # Source 3: Topic with conflicting dates (prior turn has Dec 16 framing, quoted topic anchors Dec 13)
        res_conflict = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=dm_scope, domain=dm_domain,
            message_id="TURN-S3",
            query_text="下午我们聊了什么",
            prior_contexts=[
                {"role": "user", "content": "今天是12月16日了"},
                {"role": "assistant", "content": "是呀"},
            ],
            quoted_source=("QUOTE-S3", "今天是12月16日，翻到12月13日那次记录"),
            stale_bump_memory_id="MEM-DEC13-PM",
        )
        spec_s3 = res_conflict["event"].get_extra("_companion_recall_spec")
        intent_s3 = parse_time_intent(spec_s3[4], now=FIXED_NOW, context_text=spec_s3[3])
        assert (intent_s3.display_start, intent_s3.display_end) == ("2026-12-13", "2026-12-13")
        assert "MEM-DEC13-PM" in res_conflict["initial_memory_ids"]
        assert "MEM-DEC16-PM" not in res_conflict["initial_memory_ids"]
        assert "樱桃木书立" in res_conflict["initial_evidence"]
        assert "银杏叶标本" not in res_conflict["initial_evidence"]
        assert "MEM-DEC13-PM" in res_conflict["refreshed_memory_ids"]
        assert "MEM-DEC16-PM" not in res_conflict["refreshed_memory_ids"]
        assert "樱桃木书立" in res_conflict["refreshed_evidence"]
        assert "银杏叶标本" not in res_conflict["refreshed_evidence"]

        # Explicit switch: current query explicitly asks about Dec 16 afternoon despite Dec 13 prior turn
        res_switch = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=dm_scope, domain=dm_domain,
            message_id="TURN-SWITCH",
            query_text="今天下午我们聊了什么",
            prior_contexts=[
                {"role": "user", "content": "刚才提到12月13日那次"},
                {"role": "assistant", "content": "嗯"},
            ],
            stale_bump_memory_id="MEM-DEC16-PM",
        )
        assert "MEM-DEC16-PM" in res_switch["initial_memory_ids"]
        assert "MEM-DEC13-PM" not in res_switch["initial_memory_ids"]
        assert "银杏叶标本" in res_switch["initial_evidence"]
        assert "樱桃木书立" not in res_switch["initial_evidence"]
        assert "MEM-DEC16-PM" in res_switch["refreshed_memory_ids"]
        assert "银杏叶标本" in res_switch["refreshed_evidence"]
        assert "樱桃木书立" not in res_switch["refreshed_evidence"]

        # Privacy isolation: unrelated group session MUST NOT receive owner private text
        res_grp = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=grp_scope, domain=None,
            message_id="TURN-GRP",
            query_text="12月13日下午我们聊过什么",
            sender_id="guest-99",
            group_id="grp-other",
        )
        for secret in ("樱桃木书立", "银杏叶标本", "南岸书屋", "北湖茶馆"):
            assert secret not in res_grp["initial_evidence"]
        assert "周末爬山路线" in res_grp["initial_evidence"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_p0_internal_typeerror_no_silent_downgrade_retry(tmp_path, monkeypatch, caplog):
    """P0: An internal TypeError inside MemoryService.recall MUST NOT trigger silent param-stripping retry and MUST remain traceable."""
    monkeypatch.setattr(temporal_mod, "datetime", _FrozenDateTime)
    db, ctx, manager, hooks, dm_scope, _dm_domain, _grp_scope = await _build_real_stack(tmp_path)
    try:
        calls = []

        async def broken_recall(event, query, **kwargs):
            calls.append((query, dict(kwargs)))
            raise TypeError("simulated internal type bug")

        monkeypatch.setattr(manager.memory, "recall", broken_recall)
        caplog.set_level(logging.WARNING)

        res = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=dm_scope, domain=None,
            message_id="TURN-TERR",
            query_text="下午我们聊了什么",
            prior_contexts=[{"role": "user", "content": "刚才提到12月13日那次"}],
        )
        assert len(calls) == 1, f"Expected no degraded retry on internal TypeError, got {len(calls)} calls"
        assert calls[0][1].get("context_text") is not None
        assert calls[0][1].get("time_query") == "下午我们聊了什么"
        assert res["initial_memory_ids"] == []
        assert "银杏叶标本" not in res["initial_evidence"]
        assert any("TypeError" in rec.getMessage() for rec in caplog.records)

        # Also verify refresh_context(kind="memory") does NOT retry on internal TypeError
        calls.clear()
        await hooks.refresh_context(res["event"], kind="memory")
        assert len(calls) == 1
        assert calls[0][1].get("context_text") is not None
        assert calls[0][1].get("time_query") == "下午我们聊了什么"
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_p0_rescheduled_commitment_final_effective_state_real_chain(tmp_path, monkeypatch):
    """P0: Commitment proposed yesterday for today afternoon and later rescheduled MUST surface final effective state in real model request."""
    monkeypatch.setattr(temporal_mod, "datetime", _FrozenDateTime)
    db, ctx, _manager, hooks, dm_scope, _dm_domain, _grp_scope = await _build_real_stack(tmp_path)
    try:
        res = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=dm_scope, domain=None,
            message_id="TURN-RESCHED",
            query_text="之前定在今天下午的事情还记得吗",
        )
        assert "MEM-PLAN-RESCHED" in res["initial_memory_ids"]
        assert "MEM-PLAN-ORIG" not in res["initial_memory_ids"]
        assert "南岸书屋喝焦糖红茶" in res["initial_evidence"]
        assert "12月17日下午" in res["initial_evidence"]
        assert "北湖茶馆喝热柚子茶" not in res["initial_evidence"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_p1_extended_temporal_phrases_and_multi_window_excludes_distractors(
    tmp_path, monkeypatch
):
    """P1: Extended relative phrases (大前天, 昨天的前一天, 前两天, 最近几天) and discrete multi-window filtering excluding Dec 14/15 distractors."""
    monkeypatch.setattr(temporal_mod, "datetime", _FrozenDateTime)

    # 1. Compound relative phrases must not be preempted by shorter substrings
    t_daqiantian = parse_time_intent("大前天下午我们聊了什么", now=FIXED_NOW)
    assert t_daqiantian.active is True
    assert t_daqiantian.display_start == "2026-12-13"
    assert t_daqiantian.display_end == "2026-12-13"
    assert t_daqiantian.start_at == "2026-12-13T04:00:00+00:00"

    t_day_before_yest = parse_time_intent("昨天的前一天上午聊了什么", now=FIXED_NOW)
    assert t_day_before_yest.active is True
    assert t_day_before_yest.display_start == "2026-12-14"
    assert t_day_before_yest.display_end == "2026-12-14"
    assert t_day_before_yest.start_at == "2026-12-13T22:00:00+00:00"
    assert t_day_before_yest.end_at == "2026-12-14T04:00:00+00:00"

    # 2. Fuzzy recent phrases stay fuzzy (multi-day window, clean Chinese label)
    t_qianliangtian = parse_time_intent("前两天聊过什么", now=FIXED_NOW)
    assert t_qianliangtian.active is True
    assert t_qianliangtian.display_start < t_qianliangtian.display_end  # fuzzy span, not single locked day

    t_recent_few = parse_time_intent("最近几天聊了什么", now=FIXED_NOW)
    assert t_recent_few.active is True
    assert "few" not in t_recent_few.label
    assert t_recent_few.label == "最近几天"
    assert t_recent_few.display_start < t_recent_few.display_end

    t_two_rel = parse_time_intent("昨天下午和今天上午分别说过什么", now=FIXED_NOW)
    assert t_two_rel.active is True
    assert len(t_two_rel.windows) == 2
    assert t_two_rel.windows[0] == ("2026-12-15T04:00:00+00:00", "2026-12-15T10:00:00+00:00")
    assert t_two_rel.windows[1] == ("2026-12-15T22:00:00+00:00", "2026-12-16T04:00:00+00:00")

    # 3. Discrete multi-window comparison excludes Dec 14 & Dec 15 distractors in real chain
    db, ctx, _manager, hooks, dm_scope, _dm_domain, _grp_scope = await _build_real_stack(tmp_path)
    try:
        res = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=dm_scope, domain=None,
            message_id="TURN-MULTI",
            query_text="12月13日和12月16日下午分别聊了什么",
        )
        assert "MEM-DEC13-PM" in res["initial_memory_ids"]
        assert "MEM-DEC16-PM" in res["initial_memory_ids"]
        assert "MEM-DEC14-DIST" not in res["initial_memory_ids"]
        assert "MEM-DEC15-DIST" not in res["initial_memory_ids"]
        assert "樱桃木书立" in res["initial_evidence"]
        assert "银杏叶标本" in res["initial_evidence"]
        assert "旧胶片相机" not in res["initial_evidence"]
        assert "雨伞修补" not in res["initial_evidence"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix,suffix",
    [("", ""), ("", "。"), ("记录内容。" * 50, ""), ("记录内容。" * 25, "")],
)
async def test_explicit_quote_survives_history(tmp_path, monkeypatch, prefix, suffix):
    monkeypatch.setattr(temporal_mod, "datetime", _FrozenDateTime)
    db, ctx, _, hooks, scope, domain, _ = await _build_real_stack(tmp_path)
    try:
        a, b = "再说说12月13日那次", "再说说12月16日那次"
        args = {
            "db": db,
            "ctx": ctx,
            "hooks": hooks,
            "scope": scope,
            "domain": domain,
            "query_text": "那天下午聊了什么",
            "prior_contexts": [
                {"role": "assistant" if i % 2 else "user", "content": x}
                for i, x in enumerate([a, "嗯", b, "好"])
            ],
        }
        for n, bump in enumerate([None, "MEM-DEC13-PM"]):
            r = await _run_real_turn(
                **args,
                message_id=f"EX{n}",
                quoted_source=(f"QUOTE{n}", prefix + a + suffix),
                stale_bump_memory_id=bump,
            )
            for stage in (["initial", "refreshed"] if bump else ["initial"]):
                assert "MEM-DEC13-PM" in r[stage + "_memory_ids"]
                assert "MEM-DEC16-PM" not in r[stage + "_memory_ids"]
                assert "樱桃木书立" in r[stage + "_evidence"]
                assert "银杏叶标本" not in r[stage + "_evidence"]
    finally:
        await db.engine.dispose()
