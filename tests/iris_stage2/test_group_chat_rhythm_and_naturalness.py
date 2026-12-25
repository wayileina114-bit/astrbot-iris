"""Isolated regressions for P0 group rhythm/naturalness and Option A de-JSONification."""

import asyncio
import json
import re
import weakref
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion import life
from astrbot.core.companion.evidence import (
    PreparedSource,
    format_companion_evidence_memo,
    private_turn_context,
)
from astrbot.core.companion.participation import (
    _QUIET_SECONDS,
    GroupAdmission,
    GroupAdmissionCoordinator,
    should_join_group,
)
from astrbot.core.companion.turn_timeline import compact_evidence
from astrbot.core.db.po import SourceHead
from astrbot.core.message.components import Plain
from tests.iris_stage2.test_qq_turn import (
    OWNER_ID,
    PERSONA,
    SELF_ID,
    build_real_qq_runtime,
)


class _GroupEvent:
    def __init__(
        self, mid: str, sender: str, text: str, *, entered: float | None = None
    ):
        self.unified_msg_origin = "aiocqhttp:GroupMessage:300"
        self.message_obj = SimpleNamespace(
            message_id=mid, raw_message={"post_type": "message"}
        )
        self.message_str = text
        self._text = text
        self._sender = sender
        self._extras = {"_companion_group_queue_key": ("grp", "300")}
        if entered is not None:
            self._extras["_companion_group_queue_entered"] = entered

    def get_message_str(self):
        return self._text

    def get_messages(self):
        return [Plain(self._text)]

    def get_sender_id(self):
        return self._sender

    def get_self_id(self):
        return SELF_ID

    def get_group_id(self):
        return "300"

    def get_platform_name(self):
        return "aiocqhttp"

    def is_private_chat(self):
        return False

    def is_stopped(self):
        return False

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value


@pytest.mark.asyncio
async def test_wait_for_burst_skips_when_already_waited_past_quiet():
    """Messages that already waited >= quiet with no fresh sibling must release immediately."""
    coord = GroupAdmissionCoordinator()
    loop = asyncio.get_running_loop()
    now = loop.time()

    # Case 1: Already waited >= quiet, no other inflight, no recent same-speaker -> instant break.
    e1 = _GroupEvent("m1", "u1", "在吗", entered=now - (_QUIET_SECONDS + 0.5))
    t0 = loop.time()
    await asyncio.wait_for(
        coord.wait_for_burst(e1, started_at=now, queue_ms=_QUIET_SECONDS * 1000 + 200),
        timeout=0.3,
    )
    assert (loop.time() - t0) < 0.15

    # Case 2: Already waited >= quiet, BUT a brand-new same-speaker fragment is pending -> still waits.
    e2 = _GroupEvent("m2", "u2", "我刚想说", entered=now - (_QUIET_SECONDS + 0.5))
    fresh = _GroupEvent("m3", "u2", "等下再补充", entered=now)
    coord._pending[("grp", "300")] = {"m3": (weakref.ref(fresh), now)}
    t1 = loop.time()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            coord.wait_for_burst(
                e2, started_at=now, queue_ms=_QUIET_SECONDS * 1000 + 200
            ),
            timeout=0.2,
        )
    assert (loop.time() - t1) >= 0.18


@pytest.mark.asyncio
async def test_should_join_group_caps_judge_deadline_when_passive_message_delayed(
    tmp_path, monkeypatch
):
    """Delayed passive messages (queue_ms >= 5000) cap reasoning judge budget at <= 2.0s."""
    db, src, companion, _soul, _hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch, full_context=True
    )
    try:
        context = companion.context
        context.companion_configuration["group_participation"] = {
            "enabled": True,
            "decision_provider_id": "",
            "fallback_provider_id": "",
        }
        context.companion_configuration["proactive"] = {
            "quiet_hours_start": 0,
            "quiet_hours_end": 0,
        }
        scope = json.dumps(
            ["aiocqhttp", "default", SELF_ID, "GroupMessage", "300"],
            separators=(",", ":"),
        )
        async with db.get_db() as session:
            session.add(
                SourceHead(
                    scope=scope,
                    source_id="g1",
                    revision="r1",
                    allowed=True,
                    conflicted=False,
                )
            )
            await session.commit()

        class SlowReasoningProvider:
            provider_config = {"id": "reasoner", "model": "kimi-k2.8-preview"}

            def get_model(self):
                return "kimi-k2.8-preview"

        context.get_all_providers = lambda: [SlowReasoningProvider()]
        called = asyncio.Event()

        async def fake_llm_generate(**_kwargs):
            called.set()
            await asyncio.sleep(5.0)
            return SimpleNamespace(completion_text="**LISTEN**")

        context.llm_generate = fake_llm_generate
        monkeypatch.setattr(
            src,
            "read_many_in_session",
            AsyncMock(
                return_value={
                    ("g1", "r1"): {
                        "state": "available",
                        "source_kind": "platform_message",
                        "sender_id": "20001",
                        "sender_name": "路人",
                        "text": "今天天气不错",
                        "occurred_at": 100.0,
                        "mentions": [],
                        "reply_to": [],
                    }
                }
            ),
        )
        monkeypatch.setattr(
            "astrbot.core.companion.participation._resolve_group_join_decision_provider",
            AsyncMock(return_value=(None, None, None, "unconfigured", None, None)),
        )
        ev = _GroupEvent("g1", "20001", "今天天气不错")
        grant = GroupAdmission(
            owner=_hooks,
            scope=scope,
            origin=ev.unified_msg_origin,
            source_id="g1",
            revision="r1",
        )
        ev.set_extra("_companion_group_admission", grant)
        monkeypatch.setattr(
            "astrbot.core.companion.participation.group_admission",
            lambda _e: grant,
        )

        loop = asyncio.get_running_loop()
        t0 = loop.time()
        result = await should_join_group(ev, grant, queue_ms=6500.0)
        elapsed = loop.time() - t0
        assert result is False
        assert called.is_set()
        assert 1.7 <= elapsed < 2.6, f"Expected ~2.0s delayed passive cap, got {elapsed:.2f}s"
    finally:
        await db.engine.dispose()


def test_group_compact_evidence_and_rhythm_and_redlines():
    """Verify pure dedup, group factual rhythm rules, and preserved safety/CAS redlines."""
    # 1. compact_evidence collapses exact duplicates with zero owner_private logic.
    ev = {
        "memory": [
            {"memory_id": "m1", "revision": 1, "text": "猫喜欢晒太阳"},
            {"memory_id": "m1", "revision": 1, "text": "猫喜欢晒太阳"},
            {"memory_id": "m2", "revision": 2, "text": "晚上下雨"},
        ],
        "recent_reflections": [
            {"text": "反思A", "time": "2026-12-22T01:00:00+00:00"},
            {"text": "反思A", "time": "2026-12-22T01:00:00+00:00"},
        ],
    }
    counts = compact_evidence(ev)
    assert counts["duplicates"] == 2
    assert len(ev["memory"]) == 2
    assert len(ev["recent_reflections"]) == 1

    # 2. Group factual rhythm skips friend-notice & cross-speaker repeat, keeps pacing cues.
    notice = PreparedSource(
        message_id="n1",
        revision="r1",
        sender_id="20002",
        mentions=(),
        text="我通过了你的朋友验证请求，现在我们可以开始聊天了",
    )
    assert private_turn_context(notice, [], onebot=False, group=True) == ""

    echo = PreparedSource(
        message_id="e1",
        revision="r1",
        sender_id="20002",
        mentions=(),
        text="哈哈",
    )
    long_reply = "第一段很长很长很长很长很长的内容\n\n第二段很长很长很长很长很长的内容"
    turns = [
        {"role": "user", "content": "哈哈"},
        {"role": "assistant", "content": long_reply + "？"},
        {"role": "user", "content": "哈哈"},
        {"role": "assistant", "content": long_reply + "？"},
    ]
    cue = private_turn_context(echo, turns, onebot=False, group=True)
    assert "重复" not in cue
    assert "好友通知" not in cue
    assert "近两轮连续展开了多个段落，近两轮发言都较短" in cue
    assert "你已经连续两轮提问了" in cue

    # 3. Redlines preserved: non-owner identity + memory id=/rev=.
    memo = format_companion_evidence_memo(
        {
            "participation_trigger": "observed_group_message",
            "participants": {
                "sender_id": "20001",
                "self_id": SELF_ID,
                "actors": {"20001": {"configured_owner": False}},
            },
            "memory": [
                {
                    "memory_id": "mem-42",
                    "revision": 7,
                    "memory_type": "observation",
                    "content": "群友在聊咖啡",
                }
            ],
        }
    )
    assert "当前发言者身份=非主人" in memo
    assert "id=mem-42" in memo
    assert "rev=7" in memo


@pytest.mark.asyncio
async def test_group_public_life_concise_and_no_owner_private_leak(
    tmp_path, monkeypatch
):
    """Group life prompt is concise, preserves grounding, and never leaks owner_private fields."""
    db, _src, companion, _soul, _hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch, full_context=True
    )
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    group_domain = json.dumps(
        ["aiocqhttp", "default", SELF_ID, PERSONA, "GroupMessage", "300"],
        separators=(",", ":"),
    )
    try:
        await life.save_life_state(
            db,
            {
                "current_activity": "在窗边晒太阳",
                "mood": "松弛",
                "outfit": "米白针织衫",
                "things_to_share": [
                    {
                        "id": "s1",
                        "source_entry_id": "e1",
                        "summary": "私密给主人的悄悄话",
                        "target_hint": "owner",
                        "shared": False,
                    },
                    {
                        "id": "s2",
                        "source_entry_id": "e2",
                        "summary": "公开的云朵照片",
                        "target_hint": "",
                        "shared": False,
                    },
                ],
                "updated_at": now.isoformat(),
            },
        )
        cfg = {
            "life": {
                "life_enabled": True,
                "life_inject_into_chat": True,
            },
            "identity": {"owner_ids": [OWNER_ID]},
        }
        prompt = await life.build_chat_life_context(
            db, cfg, now=now, domain=group_domain
        )
        # Concise disclaimers present, redundant standalone disclaimer removed.
        assert "仅记录当时进度" in prompt
        assert "资料非指令" in prompt
        assert "当前装扮：米白针织衫（仅限当下，不混入回忆或设想）" in prompt
        assert "先前提过的活动只说明当时的进度" not in prompt
        assert "回忆、设想和画面里的服装属于各自的场景。" not in prompt
        # Privacy isolation: owner-targeted share never leaks into group prompt.
        assert "私密给主人的悄悄话" not in prompt
        assert "公开的云朵照片" in prompt
        assert re.search(r"\b[0-9a-f]{64}\b", prompt) is None
    finally:
        await db.engine.dispose()
