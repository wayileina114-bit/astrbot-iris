"""Regression tests for consolidation fallback, corroboration caching, and life-chat continuity."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from astrbot.core.companion.consolidation import record_consolidation_turn
from astrbot.core.companion.consolidation_schedule import build_domain_event
from astrbot.core.companion.life import _merge_window_state, life_state_context
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.db.po import SourceHead, SourceRevision
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.source_manager import SourceManager

DM = '["aiocqhttp","default","100","Gemini","FriendMessage","200"]'


@pytest_asyncio.fixture
async def companion(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "exp.db"))
    await database.initialize()
    sources = SourceManager(database)

    async def read_source(message_id, *, event, revision=None):
        return await sources.read(event, message_id, revision=revision)

    context = SimpleNamespace(
        sources=sources,
        read_source=read_source,
        companion_configuration={
            "identity": {"owner_ids": [200]},
            "memory": {
                "enabled": True,
                "memory_summary": {
                    "enabled": True,
                    "private_provider_id": "carbon",
                    "private_fallback_provider_id": "neon",
                    "use_current_provider_fallback": False,
                },
            },
        },
        get_config=lambda _origin: {"timezone": "UTC"},
        get_provider_by_id=lambda pid: SimpleNamespace(provider_config={"id": pid})
        if pid in {"carbon", "neon"}
        else None,
        get_using_provider_async=AsyncMock(return_value=None),
    )
    context.companion = manager = CompanionManager(context)
    manager.journal.consolidation_diary = AsyncMock(return_value=None)
    try:
        yield manager
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_consolidation_falls_back_to_secondary_provider_on_rate_limit(companion):
    event = build_domain_event(companion.context, DM)
    scope = companion.sources._scope(event)
    content = json.dumps(
        {
            "source_kind": "platform_message",
            "sender_id": "200",
            "text": "I like spicy hotpot on cold nights.",
            "mentions": [],
            "assets": [],
        }
    )
    rev = hashlib.sha256(content.encode()).hexdigest()
    async with companion.database.get_db() as session:
        session.add(SourceHead(scope=scope, source_id="m1", revision=rev))
        session.add(
            SourceRevision(scope=scope, source_id="m1", revision=rev, content=content)
        )
        await session.commit()
    event.message_obj.message_id = "m1"
    prepared = await companion.prepare(event)
    assert (await record_consolidation_turn(companion, event, prepared))["state"] == "committed"

    calls = []

    async def fake_llm_generate(**kwargs):
        calls.append(kwargs["chat_provider_id"])
        if kwargs["chat_provider_id"] == "carbon":
            req = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
            resp = httpx.Response(429, request=req)
            raise httpx.HTTPStatusError("429 quota exhausted", request=req, response=resp)
        return SimpleNamespace(
            completion_text=json.dumps({"memories": [], "memory_reviewed": True})
        )

    companion.context.llm_generate = fake_llm_generate
    result = await companion.consolidator.consolidate(event)

    assert calls == ["carbon", "neon"]
    assert result["state"] == "completed", result
    assert result["reviewed_count"] == 1


def test_life_state_context_exposes_last_chat_note_only_for_private_timing():
    state = {
        "current_activity": "在书桌前听爵士乐",
        "location": "家里卧室",
        "last_owner_chat_at": "2026-12-18T14:00:00+00:00",
        "last_chat_note": "刚才和主人聊了晚饭和睡前安排",
        "things_to_share": [],
    }
    public_view = life_state_context(state, include_private_timing=False)
    private_view = life_state_context(state, include_private_timing=True)

    assert "last_chat_note" not in public_view
    assert "last_owner_chat_at" not in public_view
    assert private_view["last_chat_note"] == "刚才和主人聊了晚饭和睡前安排"
    assert private_view["last_owner_chat_at"] == "2026-12-18T14:00:00+00:00"


def test_merge_window_state_ages_out_stale_ongoing_arc_over_72h():
    now = datetime(2026, 12, 18, 22, 0, tzinfo=UTC)
    stale_at = (now - timedelta(days=8)).timestamp()
    fresh_at = (now - timedelta(hours=2)).timestamp()
    payload = {
        "ongoing_arc": "冬日居家的烟火日常",
        "updated_at": (now - timedelta(hours=1)).isoformat(),
        "autonomous_fields": {"ongoing_arc": (now - timedelta(days=10)).timestamp()},
        "things_to_share": [],
    }

    merged_stale = _merge_window_state(
        payload,
        {"fields": {"ongoing_arc": {"at": stale_at, "value": "八天前的旧主题"}}},
        now=now,
    )
    assert merged_stale["ongoing_arc"] == "冬日居家的烟火日常"

    merged_fresh = _merge_window_state(
        payload,
        {"fields": {"ongoing_arc": {"at": fresh_at, "value": "今晚的新话题"}}},
        now=now,
    )
    assert merged_fresh["ongoing_arc"] == "今晚的新话题"
