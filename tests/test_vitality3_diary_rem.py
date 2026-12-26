"""Vitality Module 3 event, diary, and REM regression tests."""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.companion import diary
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.companion.soul.sleep_memory import (
    SleepMemoryEngine,
    build_dream_context,
)
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import (
    Impulse,
    LifeFact,
    VitalityEventStore,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

PERSONA = "cat"
DAY = "2030-01-14"
NOW = datetime(2030, 1, 15, 12, tzinfo=UTC).timestamp()
DRAWING = LifeFact("draw-1", PERSONA, NOW - 86400, "drawing_done", "art-1", "画完了窗边的纸船")


@pytest.mark.parametrize("kind", ["heartbeat", "weather"])
def test_life_fact_rejects_non_activity(kind):
    with pytest.raises(ValueError, match="Unsupported LifeFact kind"):
        replace(DRAWING, kind=kind)


def test_record_fact_deduplicates_event_id(tmp_path):
    store = VitalityEventStore(tmp_path / "soul.db")
    assert store.record_fact(DRAWING)
    assert not store.record_fact(replace(DRAWING, safe_label="另一幅画"))
    assert store.list_day_facts(PERSONA, DRAWING.occurred_at_utc, NOW) == [DRAWING]


def test_impulse_claim_is_atomic_and_terminal_states_are_not_retried(tmp_path):
    store = VitalityEventStore(tmp_path / "soul.db")
    impulse = Impulse("one", PERSONA, "draw", "想画一张画", NOW)
    assert store.enqueue_impulse(impulse, now_ts=NOW)

    def state():
        with closing(sqlite3.connect(store.db_path)) as conn:
            return conn.execute("SELECT state FROM vitality_impulses WHERE impulse_id='one'").fetchone()[0]

    assert state() == "pending"
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=5)
        return VitalityEventStore(store.db_path).claim_next_impulse(PERSONA, now_ts=NOW)

    with ThreadPoolExecutor(max_workers=2) as workers:
        requests = [workers.submit(claim) for _ in range(2)]
        results = [request.result(timeout=10) for request in requests]
    assert results.count(None) == 1
    lease = next(result for result in results if result is not None)
    assert lease.impulse_id == impulse.impulse_id
    assert lease.state == state() == "leased"
    assert store.begin_attempt(
        PERSONA, lease.impulse_id, lease.lease_token, "attempt-one", "2030-01-15", NOW
    )
    assert not store.mark_delivered(replace(lease, lease_token="wrong"), now_ts=NOW)
    assert store.mark_delivered(lease, now_ts=NOW)
    assert state() == "delivered"
    assert not store.mark_uncertain(lease)
    assert store.claim_next_impulse(PERSONA, now_ts=NOW) is None

    next_day = NOW + 86400
    assert store.enqueue_impulse(
        replace(impulse, impulse_id="two", kind="music", created_at=next_day),
        now_ts=next_day,
    )
    uncertain = store.claim_next_impulse(PERSONA, now_ts=next_day)
    assert uncertain is not None
    assert store.begin_attempt(
        PERSONA, uncertain.impulse_id, uncertain.lease_token,
        "attempt-two", "2030-01-16", next_day,
    )
    assert store.mark_uncertain(uncertain)
    assert not store.mark_delivered(uncertain, now_ts=next_day)
    assert store.claim_next_impulse(PERSONA, now_ts=next_day + 3600) is None


def test_impulse_expires_at_twelve_hours(tmp_path):
    store = VitalityEventStore(tmp_path / "soul.db")
    impulse = Impulse("one", PERSONA, "draw", "想画一张画", NOW)
    assert store.enqueue_impulse(impulse, now_ts=NOW)
    assert store.claim_next_impulse(PERSONA, now_ts=NOW + 12 * 3600) is None
    assert not store.enqueue_impulse(replace(impulse, impulse_id="expired"), now_ts=NOW + 12 * 3600)


def test_impulse_same_kind_collapses_inside_ninety_minutes(tmp_path):
    store = VitalityEventStore(tmp_path / "soul.db")
    impulse = Impulse("one", PERSONA, "draw", "想画一张画", NOW)
    assert store.enqueue_impulse(impulse, now_ts=NOW)
    for seconds, expected in [(89 * 60 + 59, False), (90 * 60, True)]:
        later = replace(impulse, impulse_id="two", created_at=NOW + seconds)
        assert store.enqueue_impulse(later, now_ts=later.created_at) is expected


def test_impulse_cap_counts_pending_and_leased(tmp_path):
    store = VitalityEventStore(tmp_path / "soul.db")
    impulses = [Impulse(str(i), PERSONA, f"kind-{i}", "想做点什么", NOW) for i in range(9)]
    for impulse in impulses[:8]:
        assert store.enqueue_impulse(impulse, now_ts=NOW)
    lease = store.claim_next_impulse(PERSONA, now_ts=NOW)
    assert lease is not None
    assert not store.enqueue_impulse(impulses[8], now_ts=NOW)
    assert store.begin_attempt(
        PERSONA, lease.impulse_id, lease.lease_token, "attempt-one", "2030-01-15", NOW
    )
    assert store.mark_delivered(lease, now_ts=NOW)
    assert store.enqueue_impulse(impulses[8], now_ts=NOW)


def test_recent_desk_clues_cap_each_kind_and_filter_the_48_hour_window(tmp_path):
    path = tmp_path / "desk_hub.json"
    items = [
        {"kind": kind, "created_at": NOW - age, "payload": {field: label}}
        for kind, field, age, label in [
            ("note", "title", 48 * 3600 + 1, "旧便签"),
            ("music_card", "track", 48 * 3600 + 1, "旧歌"),
            ("note", "title", 20, "第三张便签"),
            ("music_card", "track", 30, "第三首歌"),
            ("note", "title", 1, "最新便签"),
            ("music_card", "track", 2, "最新歌"),
            ("note", "title", 3, "第二张便签"),
            ("music_card", "track", 4, "第二首歌"),
        ]
    ]
    path.write_text(json.dumps({"items": items}), encoding="utf-8")
    assert desk_mri_api.read_recent_desk_clues(path, now_ts=NOW) == [
        "主人便签：最新便签", "分享的音乐：最新歌", "主人便签：第二张便签", "分享的音乐：第二首歌",
    ]
    for item in items[:2]:
        path.write_text(json.dumps({"items": [item]}), encoding="utf-8")
        assert desk_mri_api.read_recent_desk_clues(path, now_ts=NOW) == []
    items[0]["created_at"] = NOW - 48 * 3600
    path.write_text(json.dumps({"items": items[:1]}), encoding="utf-8")
    assert desk_mri_api.read_recent_desk_clues(path, now_ts=NOW) == ["主人便签：旧便签"]


def test_recent_desk_clues_fail_soft(tmp_path):
    path = tmp_path / "desk_hub.json"
    assert desk_mri_api.read_recent_desk_clues(path, now_ts=NOW) == []
    path.write_bytes(b"{invalid json")
    assert desk_mri_api.read_recent_desk_clues(path, now_ts=NOW) == []


def test_dream_context_order_and_budget():
    args = (["窗边" * 100, "庭院" * 100], ["日记" * 100], {"energy": 0.2, "warmth": 0.8})
    kwargs = {"desk_clues": ["便签" * 100, "唱片" * 100], "prior_titles": ["旧梦" * 100]}
    rendered = build_dream_context(*args, **kwargs)
    assert [line.split("：", 1)[0] for line in rendered.splitlines()] == [
        "近期记忆", "日记摘录", "当前情绪", "书桌线索", "近期梦卡标题",
    ]
    assert "当前情绪：warmth=0.80；energy=0.20" in rendered
    assert build_dream_context(args[0], args[1], dict(reversed(list(args[2].items()))), **kwargs) == rendered
    assert len(rendered) <= 600
    assert build_dream_context(*args, **kwargs, max_chars=100) == rendered[:100]


@pytest.mark.asyncio
async def test_auto_and_manual_rem_render_identical_snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path)
    (tmp_path / "desk_hub.json").write_text(json.dumps({"items": [
        {"kind": "note", "created_at": NOW, "payload": {"title": "窗边的便签"}},
    ]}), encoding="utf-8")
    records = [{"memory_id": "m1", "summary": "记得窗边的纸船"}]
    generator = AsyncMock(return_value={
        "title": "窗边纸船", "narrative": "我看见窗边的纸船漂过月光。" * 6,
        "atmosphere_tags": ["安静", "月色"],
    })
    auto_store = SoulStateStore(tmp_path / "auto.db")
    manual_store = SoulStateStore(tmp_path / "manual.db")
    try:
        auto = await SleepMemoryEngine(auto_store).maybe_run_sleep_cycle(
            persona_id=PERSONA, records=records, now_ts=NOW, dream_generator=generator,
        )
        manual = await SleepMemoryEngine(manual_store).dream_now(
            persona_id=PERSONA, records=records, now_ts=NOW, dream_generator=generator,
        )
        assert auto["dream"] is not None and manual is not None
        assert generator.await_count == 2
        auto_prompt, manual_prompt = [call.args[0] for call in generator.await_args_list]
        assert auto_prompt == manual_prompt
        assert "近期记忆：记得窗边的纸船" in auto_prompt["digest"]
        assert auto_prompt["desk_clues"] == ("主人便签：窗边的便签",)
        assert "书桌线索" not in auto_prompt["digest"]
        assert len(auto_prompt["digest"]) <= 600
    finally:
        auto_store.close()
        manual_store.close()


@pytest.mark.asyncio
async def test_vitality_day_prompt_marks_dream_and_limits_length(tmp_path):
    events = VitalityEventStore(tmp_path / "soul.db")
    for i in range(6):
        assert events.record_fact(replace(DRAWING, event_id=f"draw-{i}", safe_label="纸船" * 40))
    soul = SimpleNamespace(
        list_dream_cards=AsyncMock(return_value=[{
            "created_at": DRAWING.occurred_at_utc, "title": "纸船的梦", "narrative": "漂过月光" * 30,
        }]),
        get_mood_history=AsyncMock(return_value=[
            {"last_updated_ts": DRAWING.occurred_at_utc + i, "warmth": 0.5, "energy": 0.8,
             "curiosity": 0.2, "pout_level": 0.3, "owner_fatigue_est": 0.4}
            for i in range(6)
        ]),
    )
    context = await diary.build_vitality_day_context(
        PERSONA, NOW - 86400, NOW, event_store=events, soul_store=soul,
    )
    assert context["rendered"].startswith("梦境片段（非现实发生）：纸船的梦")
    assert "已完成：纸船" in context["rendered"]
    assert len(context["rendered"]) <= 600


@pytest_asyncio.fixture
async def quiet_diary(tmp_path, monkeypatch):
    database = SQLiteDatabase(str(tmp_path / "core.db"))
    await database.initialize()
    path = tmp_path / "soul.db"
    events = VitalityEventStore(path)
    monkeypatch.setattr(diary, "VitalityEventStore", lambda: events)
    monkeypatch.setattr(diary, "SoulStateStore", lambda: SoulStateStore(path))
    scope = json.dumps(["aiocqhttp", "100", "private", "200"])
    sources = SimpleNamespace(database=database, _scope=lambda event: scope, read_many_in_session=AsyncMock(return_value={}))
    context = SimpleNamespace(
        sources=sources, companion_configuration={"identity": {"owner_ids": [200]}},
        get_config=lambda origin: {"timezone": "UTC"},
    )
    companion = CompanionManager(context)
    extra = {"_trace_persona_id": PERSONA}
    event = SimpleNamespace(
        unified_msg_origin="qq:FriendMessage:200", message_obj=SimpleNamespace(
            message_id="maintenance",
            raw_message={"post_type": "message", "message_type": "private", "sub_type": "friend", "user_id": "200", "self_id": "100"},
        ),
        get_extra=extra.get, set_extra=extra.__setitem__, get_platform_name=lambda: "aiocqhttp",
        get_sender_id=lambda: "200", get_self_id=lambda: "100", is_private_chat=lambda: True,
        get_group_id=lambda: "",
    )
    try:
        yield companion, event, events
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "failure"), [
    ("write_missing_diary", "exception"), ("write_missing_diary", "no_provider"),
    ("consolidate", "timeout"), ("consolidate", "invalid_json"),
])
async def test_chatless_drawing_persists_grounded_fallback(quiet_diary, monkeypatch, method, failure):
    companion, event, events = quiet_diary
    assert events.record_fact(DRAWING)
    monkeypatch.setattr(companion.consolidator, "_resolve_provider_id", AsyncMock(return_value=None))
    if method == "consolidate":
        dry = await companion.consolidator.consolidate(event, now=NOW, dry_run=True)
        assert dry["state"] == "empty"
        assert await companion.read_diary(event, day=DAY) == []

    calls = []

    async def generator(system, prompt):
        calls.append((system, json.loads(prompt)))
        if failure == "timeout":
            await asyncio.Event().wait()
        if failure == "exception":
            raise RuntimeError("provider failed")
        return "invalid JSON"

    result = await getattr(companion.consolidator, method)(
        event, now=NOW, llm_call=None if failure == "no_provider" else generator,
        provider_timeout=0.1,
    )
    assert result["state"] == "completed"
    assert result["diary"][0]["state"] == "committed"
    if failure != "no_provider":
        [(system, prompt)] = calls
        assert "There are no\nchat sources" in system
        assert prompt == {"day": DAY, "observations": f"已完成：{DRAWING.safe_label}"}
    [saved] = await companion.read_diary(event, day=DAY)
    assert saved["content"] == diary.render_quiet_day_diary_fallback([DRAWING])
    assert saved["vitality_fact_ids"] == [DRAWING.event_id]
    assert saved["source_refs"] == []


@pytest.mark.asyncio
async def test_batched_consolidation_keeps_chat_and_quiet_diary_inputs_separate(quiet_diary, monkeypatch):
    companion, event, events = quiet_diary
    assert events.record_fact(DRAWING)
    prepared = PreparedCompanionInput(companion.domain(event), "old-chat", (), None)
    batch = [{"message_id": "old-chat", "sender_id": "200", "occurred_at": NOW - 86400 * 7, "text": "Past chat"}]
    monkeypatch.setattr(companion.consolidator, "select_pending_batch", AsyncMock(return_value=(prepared, batch)))
    monkeypatch.setattr(companion.dossier, "consolidation_snapshot", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(companion, "recall", AsyncMock(return_value=[]))
    write = AsyncMock(
        side_effect=[
            json.dumps(
                {"diary": {"title": "窗边的纸船", "content": "我画完了窗边的纸船。"}}
            ),
            json.dumps({"memory_reviewed": True, "memories": []}),
        ]
    )
    result = await companion.consolidator.consolidate(event, now=NOW, llm_call=write)
    assert result["state"] == "completed" and result["batch_size"] == 1
    assert result["diary_skipped"] is False
    assert result["diary"][0]["state"] == "committed"
    quiet_prompt, batch_prompt = [json.loads(call.args[1]) for call in write.await_args_list]
    assert "Past chat" not in json.dumps(quiet_prompt)
    assert "diary" not in batch_prompt
    [saved] = await companion.read_diary(event, day=DAY)
    assert saved["content"] == "我画完了窗边的纸船。"
    assert saved["source_refs"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["write_missing_diary", "consolidate"])
async def test_chatless_day_without_facts_skips(quiet_diary, method):
    companion, event, _ = quiet_diary
    generator = AsyncMock()
    result = await getattr(companion.consolidator, method)(event, now=NOW, llm_call=generator)
    assert result["state"] == "empty"
    generator.assert_not_awaited()
    assert await companion.read_diary(event, day=DAY) == []
