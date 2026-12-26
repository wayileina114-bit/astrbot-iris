"""Regression tests for Wave A lifecycle edge case and Wave B roadmap fixes.

All tests are fully isolated with synthetic data and in-memory/tmp_path SQLite DBs.
No production databases or live network endpoints are touched.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import func, literal_column, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

import astrbot.core.provider.sources.request_retry as request_retry
from astrbot.core.agent.message import Message
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.companion.affect import AFFECT_CURSOR_MIN_ADVANCE_S, AffectService
from astrbot.core.companion.consolidation import CompanionConsolidator
from astrbot.core.companion.memory import MemoryService
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.summaries import HistorySummaries
from astrbot.core.companion.vector_index import MemoryVectorIndex
from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
from astrbot.core.db.po import (
    CompanionCursor,
    CompanionHead,
    CompanionRevision,
    ExternalActionJob,
    HistorySummaryChunk,
    HistorySummaryPart,
    SourceHead,
    SourceRevision,
)
from astrbot.core.exceptions import ProviderNotFoundError
from astrbot.core.external_parser.bilibili import (
    BilibiliProtocol,
    trim_bilibili_observation,
)
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.utils.turn_timing import TurnTiming


class _MemoryDB:
    """Minimal async SQLite database helper backed by a real SQLAlchemy engine."""

    def __init__(self, db_path: Path | str = ":memory:"):
        url = (
            "sqlite+aiosqlite:///:memory:"
            if db_path == ":memory:"
            else f"sqlite+aiosqlite:///{db_path}"
        )
        self.engine = create_async_engine(url)
        self._maker = async_sessionmaker(self.engine, expire_on_commit=False)

    async def init(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    def get_db(self):
        return self._maker()

    async def close(self) -> None:
        await self.engine.dispose()


# ── 1. Core lifecycle: _drain_event_bus self-exclusion & restart join timeout ─


@pytest.mark.asyncio
async def test_drain_event_bus_excludes_current_task_on_restart_and_stop():
    events: list[str] = []

    def _make_lc():
        lc = AstrBotCoreLifecycle.__new__(AstrBotCoreLifecycle)
        lc.temp_dir_cleaner = None
        lc.curr_tasks = []
        lc.cron_manager = None
        lc.star_context = SimpleNamespace(platform_state=None)
        lc.plugin_manager = SimpleNamespace(
            context=SimpleNamespace(get_all_stars=lambda: []),
            _terminate_plugin=AsyncMock(),
        )
        lc.provider_manager = SimpleNamespace(terminate=AsyncMock())
        lc.platform_manager = SimpleNamespace(terminate=AsyncMock())
        lc.kb_manager = SimpleNamespace(terminate=AsyncMock())
        lc.dashboard_shutdown_event = MagicMock()
        lc.db = SimpleNamespace(
            close=AsyncMock(side_effect=lambda: events.append("db_closed"))
        )
        return lc

    lc = _make_lc()
    started = asyncio.Event()

    async def restart_from_bus():
        lc.event_bus = SimpleNamespace(_pending_tasks={asyncio.current_task()})
        started.set()
        await lc.restart()
        events.append("restart_returned")

    with (
        patch("astrbot.core.core_lifecycle.shutdown_local_booter", new=AsyncMock()),
        patch("astrbot.core.utils.trace_store.close_trace_store"),
        patch(
            "astrbot.core.core_lifecycle.restart_process",
            side_effect=lambda: events.append("restart_process"),
        ),
    ):
        task = asyncio.create_task(restart_from_bus(), name="bus-restart")
        await asyncio.wait_for(task, timeout=2.0)

    assert started.is_set()
    assert "db_closed" in events
    assert "restart_returned" in events

    events.clear()
    lc_stop = _make_lc()

    async def stop_from_bus():
        lc_stop.event_bus = SimpleNamespace(_pending_tasks={asyncio.current_task()})
        await lc_stop.stop()
        events.append("stop_returned")

    with (
        patch("astrbot.core.core_lifecycle.shutdown_local_booter", new=AsyncMock()),
        patch("astrbot.core.utils.trace_store.close_trace_store"),
    ):
        task = asyncio.create_task(stop_from_bus(), name="bus-stop")
        await asyncio.wait_for(task, timeout=2.0)

    assert events == ["db_closed", "stop_returned"]


@pytest.mark.asyncio
async def test_restart_bounds_curr_task_that_ignores_cancellation():
    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                # Deliberately swallow cancellation to prove restart does not hang.
                continue

    worker = asyncio.create_task(stubborn(), name="stubborn-worker")
    await asyncio.sleep(0)

    lc = AstrBotCoreLifecycle.__new__(AstrBotCoreLifecycle)
    lc.temp_dir_cleaner = None
    lc.curr_tasks = [worker]
    lc.cron_manager = None
    lc.event_bus = None
    lc.star_context = SimpleNamespace(platform_state=None)
    lc.plugin_manager = SimpleNamespace(
        context=SimpleNamespace(get_all_stars=lambda: []),
        _terminate_plugin=AsyncMock(),
    )
    lc.provider_manager = SimpleNamespace(terminate=AsyncMock())
    lc.platform_manager = SimpleNamespace(terminate=AsyncMock())
    lc.kb_manager = SimpleNamespace(terminate=AsyncMock())
    lc.dashboard_shutdown_event = MagicMock()
    db_closed = False

    async def close_db():
        nonlocal db_closed
        db_closed = True

    lc.db = SimpleNamespace(close=close_db)

    orig_wait = asyncio.wait

    async def fast_wait(fs, *args, timeout=None, **kwargs):
        return await orig_wait(
            fs, *args, timeout=min(timeout, 0.15) if timeout is not None else None, **kwargs
        )

    try:
        with (
            patch("astrbot.core.core_lifecycle.asyncio.wait", side_effect=fast_wait),
            patch("astrbot.core.core_lifecycle.shutdown_local_booter", new=AsyncMock()),
            patch("astrbot.core.utils.trace_store.close_trace_store"),
            patch("astrbot.core.core_lifecycle.restart_process"),
        ):
            await asyncio.wait_for(lc.restart(), timeout=2.0)
        assert db_closed is True
    finally:
        release.set()
        await asyncio.wait_for(worker, timeout=1.0)


# ── 2. summaries.py: partial deadlock -> blocked & shielded finally writes ────


@pytest.mark.asyncio
async def test_summaries_sliced_unknown_chunk_transitions_to_blocked_without_spinning():
    db = _MemoryDB()
    await db.init()
    try:
        calls: list[str] = []

        async def fake_llm_generate(**kwargs):
            calls.append(kwargs.get("prompt", ""))
            raise TimeoutError("simulated upstream timeout")

        ctx = SimpleNamespace(
            llm_generate=fake_llm_generate, companion=SimpleNamespace(database=db)
        )
        summaries = HistorySummaries(ctx)
        domain = "dom-1"
        identity = "part-1"
        cfg_hash = "cfg-1"
        input_hash = "in-1"
        binding = SimpleNamespace(source_refs=[["m1", "1"]])
        messages = [Message(role="user", content="hello"), Message(role="assistant", content="world")]
        snapshot = (domain, identity, cfg_hash, input_hash, binding, messages)
        plan = [
            {"spans": [{"start": 0, "stop": 1}], "contexts": [messages[0]]},
            {"spans": [{"start": 1, "stop": 2}], "contexts": [messages[1]]},
        ]
        provider = SimpleNamespace(
            provider_config={"id": "p1", "max_context_tokens": 4096},
            get_model=lambda: "m1",
        )
        event = SimpleNamespace(unified_msg_origin="qq:1")

        async def fake_snapshot(*_args, **_kwargs):
            return snapshot

        summaries._snapshot = fake_snapshot

        await summaries._generate_sliced(
            event, "conv-1", 0, 2, provider, "inst", lambda: True, snapshot, plan
        )
        # Must stop after chunk 1 becomes unknown instead of burning chunk 2.
        assert len(calls) == 1

        async with db.get_db() as session:
            part = await session.get(HistorySummaryPart, (domain, identity))
            chunks = (
                await session.execute(select(HistorySummaryChunk))
            ).scalars().all()
            assert part is not None
            assert part.state in {"unknown", "blocked"}
            assert len(chunks) == 1
            assert chunks[0].state == "unknown"

        # Re-calling must NOT transition blocked -> preparing or call LLM again.
        await summaries._generate_sliced(
            event, "conv-1", 0, 2, provider, "inst", lambda: True, snapshot, plan
        )
        assert len(calls) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_summaries_sliced_provider_unavailable_stays_partial():
    db = _MemoryDB()
    await db.init()
    try:
        async def unavailable_llm(**_kwargs):
            raise ProviderNotFoundError("no provider")

        ctx = SimpleNamespace(
            llm_generate=unavailable_llm, companion=SimpleNamespace(database=db)
        )
        summaries = HistorySummaries(ctx)
        domain, identity, cfg_hash, input_hash = "dom-p", "part-p", "cfg", "in"
        binding = SimpleNamespace(source_refs=[["m1", "1"]])
        messages = [Message(role="user", content="a"), Message(role="assistant", content="b")]
        snapshot = (domain, identity, cfg_hash, input_hash, binding, messages)
        plan = [
            {"spans": [{"start": 0, "stop": 1}], "contexts": [messages[0]]},
            {"spans": [{"start": 1, "stop": 2}], "contexts": [messages[1]]},
        ]
        provider = SimpleNamespace(
            provider_config={"id": "p1", "max_context_tokens": 4096},
            get_model=lambda: "m1",
        )
        event = SimpleNamespace(unified_msg_origin="qq:1")

        async def fake_snapshot(*_args, **_kwargs):
            return snapshot

        summaries._snapshot = fake_snapshot

        await summaries._generate_sliced(
            event, "conv-1", 0, 2, provider, "inst", lambda: True, snapshot, plan
        )
        async with db.get_db() as session:
            part = await session.get(HistorySummaryPart, (domain, identity))
            assert part is not None
            assert part.state == "partial"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_summaries_generate_shields_finally_settlement_on_cancel():
    db = _MemoryDB()
    await db.init()
    try:
        entered = asyncio.Event()

        async def hanging_llm(**_kwargs):
            entered.set()
            await asyncio.sleep(60)

        ctx = SimpleNamespace(
            llm_generate=hanging_llm, companion=SimpleNamespace(database=db)
        )
        summaries = HistorySummaries(ctx)
        domain, identity, cfg_hash, input_hash = "dom-c", "part-c", "cfg", "in"
        binding = SimpleNamespace(source_refs=[["m1", "1"]])
        messages = [Message(role="user", content="hi")]
        snapshot = (domain, identity, cfg_hash, input_hash, binding, messages)
        provider = SimpleNamespace(
            provider_config={"id": "p1", "max_context_tokens": 4096},
            get_model=lambda: "m1",
        )
        event = SimpleNamespace(unified_msg_origin="qq:1")

        async def fake_snapshot(*_args, **_kwargs):
            return snapshot

        summaries._snapshot = fake_snapshot

        task = asyncio.create_task(
            summaries._generate(
                event, "conv-1", 0, 1, provider, "inst", lambda: True, snapshot
            )
        )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        async with db.get_db() as session:
            part = await session.get(HistorySummaryPart, (domain, identity))
            assert part is not None
            assert part.state == "unknown"
    finally:
        await db.close()


# ── 3. consolidation.py: order="newest" must not drop older accepted_input ────


@pytest.mark.asyncio
async def test_consolidation_newest_review_does_not_hide_older_accepted_input():
    db = _MemoryDB()
    await db.init()
    try:
        scope = json.dumps(["qq", "bot1", "friend", "u1", ""], separators=(",", ":"))
        domain = json.dumps(
            ["qq", "bot1", "friend", "persona1", "u1", ""], separators=(",", ":")
        )
        native_domain = json.dumps(["native_input", scope], separators=(",", ":"))

        async with db.get_db() as session:
            # Active domain marker so sole_domain/scope_domains resolves.
            session.add(
                CompanionHead(
                    domain=domain, kind="memory", entry_id="seed", revision=1, allowed=True
                )
            )
            for idx, text_val, ts in (
                (1, "我周末打算去爬山看日出", 100.0),
                (2, "下个月我要准备钢琴考级", 200.0),
                (3, "今晚想煮一锅热腾腾的番茄牛腩", 300.0),
            ):
                mid = f"msg-{idx}"
                session.add(
                    SourceHead(
                        scope=scope,
                        source_id=mid,
                        revision="1",
                        allowed=True,
                        conflicted=False,
                    )
                )
                session.add(
                    SourceRevision(
                        scope=scope,
                        source_id=mid,
                        revision="1",
                        content=json.dumps(
                            {
                                "text": text_val,
                                "sender_id": "u1",
                                "source_kind": "platform_message",
                            },
                            ensure_ascii=False,
                        ),
                    )
                )
                session.add(
                    CompanionHead(
                        domain=native_domain,
                        kind="accepted_input",
                        entry_id=f"in-{idx}",
                        revision=1,
                        allowed=True,
                    )
                )
                session.add(
                    CompanionRevision(
                        domain=native_domain,
                        kind="accepted_input",
                        entry_id=f"in-{idx}",
                        revision=1,
                        payload=json.dumps({"state": "completed", "scope": scope}),
                        source_refs=json.dumps(
                            [{"message_id": mid, "revision": "1"}]
                        ),
                        created_at=ts,
                    )
                )
            # Mark ONLY the newest (msg-3 at ts=300) as reviewed.
            session.add(
                CompanionHead(
                    domain=domain,
                    kind="memory_reviewed",
                    entry_id="msg-3:1",
                    revision=1,
                    allowed=True,
                )
            )
            await session.commit()

        class _FakeSources:
            def _scope(self, _event):
                return scope

            async def read_many_in_session(self, _session, _event, pairs):
                out = {}
                for sid, rev in pairs:
                    out[(sid, rev)] = {
                        "state": "available",
                        "revision": rev,
                        "mentions": (),
                        "text": f"测试消息足够长度内容-{sid}",
                        "sender_id": "u1",
                        "source_kind": "platform_message",
                        "occurred_at": 100.0,
                    }
                return out

        cfg = {
            "memory": {
                "enabled": True,
                "memory_capture": {
                    "enabled": True,
                    "capture_user_messages": True,
                    "min_chars": 4,
                },
                "memory_recall": {"enabled": True},
            }
        }
        authority = SimpleNamespace(
            context=SimpleNamespace(companion_configuration=cfg),
            database=db,
            sources=_FakeSources(),
            domain=lambda _event: domain,
        )
        consolidator = CompanionConsolidator(authority)
        event = SimpleNamespace(
            get_sender_id=lambda: "u1",
            get_self_id=lambda: "bot1",
            get_extra=lambda *_args: None,
            message_obj=SimpleNamespace(message_id="msg-2"),
            unified_msg_origin="qq:FriendMessage:u1",
        )

        with patch(
            "astrbot.core.companion.consolidation.memory_scope_enabled",
            new=AsyncMock(return_value=True),
        ):
            summary = await consolidator.pending_summary()
            assert len(summary) == 1
            assert summary[0]["pending"] == 2

            _prepared, batch = await consolidator.select_pending_batch(
                event, batch_size=10, max_chars=5000, order="newest", all_speakers=True
            )
        selected_ids = [item["message_id"] for item in batch]
        assert selected_ids == ["msg-2", "msg-1"]
    finally:
        await db.close()


# ── 4. memory.py: _lookup_latest_valid_prior_revision respects min_valid_rev ──


@pytest.mark.asyncio
async def test_prior_revision_respects_min_valid_revision_and_fails_closed():
    db = _MemoryDB()
    await db.init()
    try:
        domain, scope = "dom-m", "scope-m"
        async with db.get_db() as session:
            session.add(
                SourceHead(
                    scope=scope, source_id="s1", revision="1", allowed=True, conflicted=False
                )
            )
            # Case A: rev 2 is a correction with min_valid_revision=2 (inclusive baseline)
            session.add(
                CompanionHead(domain=domain, kind="memory", entry_id="eA", revision=3, allowed=True)
            )
            for rev, payload in (
                (1, {"content": "old wrong"}),
                (
                    2,
                    {
                        "content": "corrected fact",
                        "_privacy": {"action": "redact", "min_valid_revision": 2},
                    },
                ),
                (3, {"content": "newer detail"}),
            ):
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id="eA",
                        revision=rev,
                        payload=json.dumps(payload),
                        source_refs=json.dumps([{"message_id": "s1", "revision": "1"}]),
                        created_at=float(rev),
                    )
                )

            # Case B: rev 3 is an empty marker with min_valid_revision=2 -> rev 2 valid, rev 1 blocked
            session.add(
                CompanionHead(domain=domain, kind="memory", entry_id="eB", revision=4, allowed=True)
            )
            for rev, payload in (
                (1, {"content": "pre-floor"}),
                (2, {"content": "clean baseline"}),
                (3, {"_privacy": {"action": "redact", "min_valid_revision": 2}}),
                (4, {"content": "latest"}),
            ):
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id="eB",
                        revision=rev,
                        payload=json.dumps(payload),
                        source_refs=json.dumps([{"message_id": "s1", "revision": "1"}]),
                        created_at=float(rev),
                    )
                )

            # Case C: hard deleted flag or malformed min_valid_revision must fail closed
            for eid, bad_payload in (
                ("eC1", {"content": "x", "deleted": True, "_privacy": {"action": "redact", "min_valid_revision": 2}}),
                ("eC2", {"content": "x", "_privacy": {"action": "redact", "min_valid_revision": "bad"}}),
                ("eC3", {"content": "x", "_privacy": {"action": "redact", "min_valid_revision": True}}),
            ):
                session.add(
                    CompanionHead(domain=domain, kind="memory", entry_id=eid, revision=3, allowed=True)
                )
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id=eid,
                        revision=1,
                        payload=json.dumps({"content": "should not leak"}),
                        source_refs=json.dumps([{"message_id": "s1", "revision": "1"}]),
                        created_at=1.0,
                    )
                )
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id=eid,
                        revision=2,
                        payload=json.dumps(bad_payload),
                        source_refs=json.dumps([{"message_id": "s1", "revision": "1"}]),
                        created_at=2.0,
                    )
                )
            await session.commit()

        async with db.get_db() as session:
            prior_a = await MemoryService._lookup_latest_valid_prior_revision(
                session, domain, "memory", "eA", 3, scope
            )
            assert prior_a is not None
            assert prior_a.revision == 2

            prior_b = await MemoryService._lookup_latest_valid_prior_revision(
                session, domain, "memory", "eB", 4, scope
            )
            assert prior_b is not None
            assert prior_b.revision == 2

            for eid in ("eC1", "eC2", "eC3"):
                assert (
                    await MemoryService._lookup_latest_valid_prior_revision(
                        session, domain, "memory", eid, 3, scope
                    )
                    is None
                )
    finally:
        await db.close()


# ── 5. external_parser/bilibili.py: whitelist-trim observation payload ────────


@pytest.mark.asyncio
async def test_bilibili_observation_trim_shrinks_bloat_and_preserves_contract():
    bloated_video = {
        "bvid": "BV1xx411c7mD",
        "aid": 170001,
        "title": "Sample Video",
        "desc": "Short desc",
        "duration": 120,
        "pic": "https://i0.hdslb.com/cover.jpg",
        "state": 0,
        "rights": {"download": 1},
        "owner": {"mid": 42, "name": "UP", "face": "https://i0.hdslb.com/f.jpg", "extra": "drop"},
        "pages": [
            {"cid": 999, "page": 1, "part": "P1", "duration": 120, "dimension": {"width": 1920}}
        ],
        "ugc_season": {"sections": [{"episodes": [{"title": "x" * 200} for _ in range(100)]}]},
        "subtitle": {"list": [{"content": "ignored" * 100}]},
    }
    raw_size = len(json.dumps(bloated_video, separators=(",", ":")))
    trimmed = trim_bilibili_observation(bloated_video)
    trimmed_size = len(json.dumps(trimmed, separators=(",", ":")))

    assert "ugc_season" not in trimmed
    assert "subtitle" not in trimmed
    assert trimmed["bvid"] == "BV1xx411c7mD"
    assert trimmed["aid"] == 170001
    assert trimmed["pages"][0]["cid"] == 999
    assert trimmed["state"] == 0
    assert trimmed["rights"] == {"download": 1}
    assert trimmed_size < raw_size * 0.1  # >90% reduction

    bangumi_raw = {
        "season_id": 12345,
        "title": "Show",
        "evaluate": "Good",
        "section": [{"episodes": [{"id": i, "title": "s" * 200} for i in range(50)]}],
        "episodes": [{"id": i, "title": "e" * 200} for i in range(50)],
        "seasons": [{"season_id": i} for i in range(30)],
    }
    trimmed_bangumi = trim_bilibili_observation(bangumi_raw)
    assert "section" not in trimmed_bangumi
    assert "episodes" not in trimmed_bangumi
    assert "seasons" not in trimmed_bangumi
    assert trimmed_bangumi["season_id"] == 12345

    proto = BilibiliProtocol(client=MagicMock())
    proto._json = AsyncMock(return_value={"code": 0, "data": bloated_video})
    res = await proto.video("BV1xx411c7mD", page=1)
    assert "ugc_season" not in res["payload"]["original"]
    assert res["payload"]["original"]["pages"][0]["cid"] == 999


# ── 6. vector_index.py: digest-keyed cache cuts footprint by ~40% ─────────────


def test_vector_index_cache_stores_digest_and_fits_320x4096_under_64mib():
    idx = MemoryVectorIndex.__new__(MemoryVectorIndex)
    idx._vector_values_cache = __import__("collections").OrderedDict()
    idx._vector_cache_bytes = 0
    idx._closed = False

    dim = 4096
    raw = "[" + ",".join(["0.123456789012"] * dim) + "]"
    assert len(raw) > 50_000

    for i in range(320):
        mid = f"m-{i}"
        identity = hashlib.sha256(
            json.dumps([mid, 1, "cfg", f"th-{i}"], separators=(",", ":")).encode()
        ).hexdigest()
        job = SimpleNamespace(
            state="complete",
            identity=identity,
            memory_id=mid,
            memory_revision=1,
            configuration_hash="cfg",
            text_hash=f"th-{i}",
            values=raw,
            dimension=dim,
            updated_at=1.0,
        )
        vals = idx._current_values("dom", job, dim)
        assert vals is not None and len(vals) == dim

    assert len(idx._vector_values_cache) == 320
    assert idx._vector_cache_bytes < 64 * 1024 * 1024
    first_entry = next(iter(idx._vector_values_cache.values()))
    assert isinstance(first_entry[0], bytes) and len(first_entry[0]) == 32

    # In-place mutation with identical byte length & timestamp must invalidate.
    mutated = "[" + ",".join(["0.987654321098"] * dim) + "]"
    assert len(mutated) == len(raw)
    job0 = SimpleNamespace(
        state="complete",
        identity=hashlib.sha256(
            json.dumps(["m-0", 1, "cfg", "th-0"], separators=(",", ":")).encode()
        ).hexdigest(),
        memory_id="m-0",
        memory_revision=1,
        configuration_hash="cfg",
        text_hash="th-0",
        values=mutated,
        dimension=dim,
        updated_at=1.0,
    )
    refreshed = idx._current_values("dom", job0, dim)
    assert refreshed is not None
    assert abs(refreshed[0] - 0.987654321098) < 1e-9


# ── 7. vector_reads.py: unresolved query hits ix_numeric_receipt_candidate ────


def test_vector_reads_unresolved_union_all_uses_expression_index():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            """
            CREATE TABLE external_action_jobs (
                job_id TEXT PRIMARY KEY,
                account TEXT,
                namespace TEXT,
                fingerprint TEXT,
                state TEXT,
                request TEXT,
                source_refs TEXT,
                receipt TEXT,
                created_at REAL,
                updated_at REAL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX ix_numeric_receipt_candidate
            ON external_action_jobs (
                account, namespace, state,
                json_extract(request, '$.configuration'),
                json_extract(request, '$.kind'),
                json_extract(request, '$.identity')
            )
            WHERE json_valid(request)
            """
        )
        request_kind = func.json_extract(
            ExternalActionJob.request, literal_column("'$.kind'")
        )
        request_identity = func.json_extract(
            ExternalActionJob.request, literal_column("'$.identity'")
        )
        base = select(
            ExternalActionJob.request, ExternalActionJob.source_refs
        ).where(
            ExternalActionJob.account == "acc",
            ExternalActionJob.namespace == "numeric_embedding",
            ExternalActionJob.fingerprint != "fp-cur",
            ExternalActionJob.state.in_(["requested", "unknown"]),
            func.json_valid(ExternalActionJob.request),
        )
        q = base.where(
            request_kind == "source_numeric_preparation_v1"
        ).union_all(
            base.where(
                (request_kind == "source_numeric_preparation_v2")
                & (request_identity == "log-1")
            )
        )
        compiled = str(
            select(q.subquery()).compile(compile_kwargs={"literal_binds": True})
        )
        plan = conn.execute(f"EXPLAIN QUERY PLAN {compiled}").fetchall()
        plan_text = " ".join(str(row[3]) for row in plan)
        assert "ix_numeric_receipt_candidate" in plan_text
    finally:
        conn.close()


# ── 8. request_retry.py: Retry-After, Full Jitter & shared 429 cooldown ───────


def test_request_retry_parses_retry_after_and_uses_full_jitter(monkeypatch):
    class _Err(Exception):
        def __init__(self, status_code: int, headers: dict | None = None):
            self.status_code = status_code
            self.response = SimpleNamespace(status_code=status_code, headers=headers or {})

    assert request_retry.parse_retry_after_seconds(_Err(429, {"Retry-After": "12"})) == 12.0
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=45), usegmt=True)
    http_date_wait = request_retry.parse_retry_after_seconds(
        _Err(429, {"retry-after": future})
    )
    assert http_date_wait is not None and 40.0 <= http_date_wait <= 46.0
    assert request_retry.parse_retry_after_seconds(_Err(429, {"Retry-After": "nan"})) is None
    assert request_retry.parse_retry_after_seconds(_Err(429, {"Retry-After": "-5"})) is None
    assert request_retry.parse_retry_after_seconds(_Err(429, {"Retry-After": "9999"}), max_s=30.0) == 30.0

    # _retry_wait_seconds honors Retry-After and applies Full Jitter otherwise.
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0.2)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 30.0)
    state_429 = SimpleNamespace(
        attempt_number=1,
        outcome=SimpleNamespace(exception=lambda: _Err(429, {"Retry-After": "7"})),
    )
    assert request_retry._retry_wait_seconds(state_429) == 7.0

    monkeypatch.setattr(request_retry.random, "uniform", lambda a, b: b * 0.5)
    state_500 = SimpleNamespace(
        attempt_number=3,
        outcome=SimpleNamespace(exception=lambda: _Err(500)),
    )
    # attempt=3 -> cap = min(30, max(0.2, 2^(3-1)=4.0)) = 4.0 -> 0.5 * 4.0 = 2.0
    assert request_retry._retry_wait_seconds(state_500) == 2.0


@pytest.mark.asyncio
async def test_shared_429_cooldown_across_runner_context_and_soul():
    request_retry.clear_all_rate_limit_cooldowns()
    try:
        assert ToolLoopAgentRunner._provider_rate_limit_until is request_retry.PROVIDER_RATE_LIMIT_UNTIL

        class _RateLimitError(Exception):
            status_code = 429
            response = SimpleNamespace(status_code=429, headers={"Retry-After": "60"})

        ToolLoopAgentRunner._mark_provider_rate_limited("prov-primary", _RateLimitError())
        assert request_retry.provider_rate_limit_remaining("prov-primary") > 50.0
        assert request_retry.order_provider_ids_for_rate_limit(
            ["prov-primary", "prov-fallback"]
        ) == ["prov-fallback", "prov-primary"]

        soul_provider = SimpleNamespace(
            provider_config={"id": "prov-primary"},
            text_chat=AsyncMock(return_value=LLMResponse(role="assistant", completion_text="{}")),
        )
        soul = SoulService.__new__(SoulService)
        soul.context = SimpleNamespace(
            companion_configuration={},
            get_using_provider=lambda: soul_provider,
            persona_manager=None,
        )
        soul.store = SimpleNamespace(
            get_mood_state=AsyncMock(return_value={}),
            list_active_obsessions=AsyncMock(return_value=[]),
            list_aesthetic_genes=AsyncMock(return_value=[]),
        )
        with (
            patch(
                "astrbot.core.companion.life.load_life_persona",
                new=AsyncMock(return_value="cat"),
            ),
            pytest.raises(RuntimeError, match="shared 429 cooldown"),
        ):
            await soul._generate_dream(
                {
                    "persona_id": "cat",
                    "digest": [],
                    "desk_clues": [],
                    "previous_titles": [],
                },
                now=1000.0,
            )
        soul_provider.text_chat.assert_not_awaited()

        # Clearing clears for everyone.
        request_retry.clear_provider_rate_limit("prov-primary")
        assert request_retry.provider_rate_limit_remaining("prov-primary") == 0.0
    finally:
        request_retry.clear_all_rate_limit_cooldowns()


# ── 9. affect.py: avoid BEGIN IMMEDIATE on normal reads ───────────────────────


@pytest.mark.asyncio
async def test_affect_read_avoids_begin_immediate_until_cursor_interval():
    db = _MemoryDB()
    await db.init()
    try:
        domain = "dom-aff"
        immediate_count = 0
        orig_get_db = db.get_db

        class _CountingSession:
            def __init__(self, inner):
                self._inner = inner

            async def __aenter__(self):
                self._s = await self._inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self._inner.__aexit__(*args)

            async def execute(self, stmt, *args, **kwargs):
                nonlocal immediate_count
                if "BEGIN IMMEDIATE" in str(stmt).upper():
                    immediate_count += 1
                return await self._s.execute(stmt, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._s, name)

        async with orig_get_db() as session:
            session.add(CompanionCursor(domain=domain, kind="affect", evaluated_at=1000.0))
            await session.commit()

        authority = SimpleNamespace(
            domain=lambda _event: domain,
            database=SimpleNamespace(get_db=lambda: _CountingSession(orig_get_db())),
            _authorized_records=AsyncMock(return_value=[]),
            sources=SimpleNamespace(read_in_session=AsyncMock(return_value={"state": "missing"})),
        )
        service = AffectService(authority)
        event = SimpleNamespace(message_obj=SimpleNamespace(message_id="m1"))

        # Within AFFECT_CURSOR_MIN_ADVANCE_S -> zero BEGIN IMMEDIATE!
        res1 = await service.affect(event, now=1000.0 + AFFECT_CURSOR_MIN_ADVANCE_S - 1.0)
        assert immediate_count == 0
        assert res1["evolved_at"] == pytest.approx(1000.0 + AFFECT_CURSOR_MIN_ADVANCE_S - 1.0)

        # Past interval -> persists once.
        res2 = await service.affect(event, now=1000.0 + AFFECT_CURSOR_MIN_ADVANCE_S + 5.0)
        assert immediate_count == 1
        assert res2["evolved_at"] == pytest.approx(1000.0 + AFFECT_CURSOR_MIN_ADVANCE_S + 5.0)

        # Clock rollback -> zero BEGIN IMMEDIATE, stays clamped to persisted cursor.
        res3 = await service.affect(event, now=900.0)
        assert immediate_count == 1
        assert res3["evolved_at"] == pytest.approx(1000.0 + AFFECT_CURSOR_MIN_ADVANCE_S + 5.0)
    finally:
        await db.close()


# ── 10. turn_timing.py: slow=False normal turns downgrade to DEBUG ────────────


@pytest.mark.parametrize(
    "outcome",
    [
        "full_delivery",
        "normal_silence",
        "merged",
        "passive_listened",
        "follow_up_consumed",
        "skipped",
    ],
)
def test_turn_timing_downgrades_fast_normal_outcome_to_debug(outcome: str):
    info_lines: list[str] = []
    debug_lines: list[str] = []
    clock = [1_000_000_000]
    timing = TurnTiming(
        turn_id="t-fast",
        outcome=outcome,
        _clock_ns=lambda: clock[0],
        _wall_clock=lambda: 100.0,
    )
    timing.mark("t_in", at_ns=1_000_000_000, overwrite=True)
    clock[0] = 1_100_000_000  # 100ms < 3000ms
    timing.mark("t_drained", overwrite=True)

    timing.emit_summary(
        lambda msg, *args: info_lines.append(msg % args),
        debug_log_fn=lambda msg, *args: debug_lines.append(msg % args),
    )
    assert info_lines == []
    assert len(debug_lines) == 1


@pytest.mark.parametrize(
    "outcome",
    ["error", "aborted", "cancelled", "unacknowledged", "partial_delivery", "unknown"],
)
def test_turn_timing_keeps_abnormal_outcome_at_info(outcome: str):
    info_lines: list[str] = []
    debug_lines: list[str] = []
    timing = TurnTiming(
        turn_id="t-abn",
        outcome=outcome,
        _clock_ns=lambda: 1_000_000_000,
        _wall_clock=lambda: 100.0,
    )
    timing.mark("t_in", at_ns=1_000_000_000, overwrite=True)
    timing.mark("t_drained", at_ns=1_050_000_000, overwrite=True)

    timing.emit_summary(
        lambda msg, *args: info_lines.append(msg % args),
        debug_log_fn=lambda msg, *args: debug_lines.append(msg % args),
    )
    assert len(info_lines) == 1
    assert debug_lines == []


def test_turn_timing_keeps_slow_turn_and_legacy_caller_at_info():
    info_lines: list[str] = []
    debug_lines: list[str] = []
    timing = TurnTiming(
        turn_id="t-slow",
        outcome="full_delivery",
        _clock_ns=lambda: 1_000_000_000,
        _wall_clock=lambda: 100.0,
    )
    timing.mark("t_in", at_ns=1_000_000_000, overwrite=True)
    timing.mark("t_drained", at_ns=5_000_000_000, overwrite=True)  # 4000ms > 3000ms

    timing.emit_summary(
        lambda msg, *args: info_lines.append(msg % args),
        debug_log_fn=lambda msg, *args: debug_lines.append(msg % args),
    )
    assert len(info_lines) == 1
    assert debug_lines == []

    # Without debug_log_fn, fast normal turn still uses log_fn.
    fast_info: list[str] = []
    fast = TurnTiming(
        turn_id="t-legacy",
        outcome="full_delivery",
        _clock_ns=lambda: 1_000_000_000,
        _wall_clock=lambda: 100.0,
    )
    fast.mark("t_in", at_ns=1_000_000_000, overwrite=True)
    fast.mark("t_drained", at_ns=1_100_000_000, overwrite=True)
    fast.emit_summary(lambda msg, *args: fast_info.append(msg % args))
    assert len(fast_info) == 1


# ── 11. Deep-review regressions added in second-pass verification ────────────


@pytest.mark.asyncio
async def test_restart_waits_for_multiple_stubborn_curr_tasks_concurrently():
    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                continue

    workers = [asyncio.create_task(stubborn(), name=f"stubborn-{i}") for i in range(4)]
    await asyncio.sleep(0)

    lc = AstrBotCoreLifecycle.__new__(AstrBotCoreLifecycle)
    lc.temp_dir_cleaner = None
    lc.curr_tasks = workers
    lc.cron_manager = None
    lc.event_bus = None
    lc.star_context = SimpleNamespace(platform_state=None)
    lc.plugin_manager = SimpleNamespace(
        context=SimpleNamespace(get_all_stars=lambda: []),
        _terminate_plugin=AsyncMock(),
    )
    lc.provider_manager = SimpleNamespace(terminate=AsyncMock())
    lc.platform_manager = SimpleNamespace(terminate=AsyncMock())
    lc.kb_manager = SimpleNamespace(terminate=AsyncMock())
    lc.dashboard_shutdown_event = MagicMock()
    lc.db = SimpleNamespace(close=AsyncMock())

    orig_wait = asyncio.wait
    wait_calls = 0

    async def fast_wait(fs, *args, timeout=None, **kwargs):
        nonlocal wait_calls
        wait_calls += 1
        return await orig_wait(
            fs,
            *args,
            timeout=min(timeout, 0.15) if timeout is not None else None,
            **kwargs,
        )

    try:
        with (
            patch("astrbot.core.core_lifecycle.asyncio.wait", side_effect=fast_wait),
            patch("astrbot.core.core_lifecycle.shutdown_local_booter", new=AsyncMock()),
            patch("astrbot.core.utils.trace_store.close_trace_store"),
            patch("astrbot.core.core_lifecycle.restart_process"),
        ):
            await asyncio.wait_for(lc.restart(), timeout=2.0)
        assert wait_calls == 1
        lc.db.close.assert_awaited_once()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*workers), timeout=1.0)


@pytest.mark.asyncio
async def test_prior_revision_fails_closed_on_scope_narrowed_float_and_tombstone():
    db = _MemoryDB()
    await db.init()
    try:
        domain, scope = "dom-priv", "scope-priv"
        cases = (
            (
                "e-scope-narrow",
                {
                    "content": "wider scope secret",
                    "scope_narrowed": True,
                    "_privacy": {"action": "scope_narrow", "min_valid_revision": 2},
                },
            ),
            (
                "e-underscore-scope-narrow",
                {
                    "content": "wider scope secret",
                    "_scope_narrowed": True,
                    "_privacy": {"action": "scope_narrow", "min_valid_revision": 2},
                },
            ),
            (
                "e-float-floor",
                {
                    "content": "truncated floor",
                    "_privacy": {"action": "redact", "min_valid_revision": 2.9},
                },
            ),
            (
                "e-shadowed-tombstone",
                {
                    "content": "shadowed delete",
                    "_privacy": {"action": "redact", "min_valid_revision": 2},
                    "_privacy_tombstone": {"deleted": True},
                },
            ),
        )
        async with db.get_db() as session:
            session.add(
                SourceHead(
                    scope=scope,
                    source_id="s1",
                    revision="1",
                    allowed=True,
                    conflicted=False,
                )
            )
            for eid, bad_payload in cases:
                session.add(
                    CompanionHead(
                        domain=domain, kind="memory", entry_id=eid, revision=3, allowed=True
                    )
                )
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id=eid,
                        revision=1,
                        payload=json.dumps({"content": "pre-floor"}),
                        source_refs=json.dumps([{"message_id": "s1", "revision": "1"}]),
                        created_at=1.0,
                    )
                )
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id=eid,
                        revision=2,
                        payload=json.dumps(bad_payload),
                        source_refs=json.dumps([{"message_id": "s1", "revision": "1"}]),
                        created_at=2.0,
                    )
                )
            await session.commit()

        async with db.get_db() as session:
            for eid, _ in cases:
                assert (
                    await MemoryService._lookup_latest_valid_prior_revision(
                        session, domain, "memory", eid, 3, scope
                    )
                    is None
                )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_summaries_sliced_orphaned_requested_chunk_blocks_without_burning_next():
    db = _MemoryDB()
    await db.init()
    try:
        calls: list[str] = []

        async def fake_llm(**kwargs):
            calls.append(kwargs.get("prompt", ""))
            return LLMResponse(role="assistant", completion_text="ok")

        ctx = SimpleNamespace(
            llm_generate=fake_llm, companion=SimpleNamespace(database=db)
        )
        summaries = HistorySummaries(ctx)
        domain, identity, cfg_hash, input_hash = "dom-req", "part-req", "cfg", "in"
        binding = SimpleNamespace(source_refs=[["m1", "1"]])
        messages = [
            Message(role="user", content="first"),
            Message(role="assistant", content="second"),
        ]
        snapshot = (domain, identity, cfg_hash, input_hash, binding, messages)
        plan = [
            {"spans": [{"start": 0, "stop": 1}], "contexts": [messages[0]]},
            {"spans": [{"start": 1, "stop": 2}], "contexts": [messages[1]]},
        ]
        encoded_0 = json.dumps(
            {
                "parent": input_hash,
                "index": 0,
                "spans": plan[0]["spans"],
                "contexts": [m.model_dump() for m in plan[0]["contexts"]],
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        digest_0 = hashlib.sha256(encoded_0.encode()).hexdigest()
        chunk_id_0 = hashlib.sha256(
            json.dumps(
                [domain, identity, cfg_hash, 0, digest_0], separators=(",", ":")
            ).encode()
        ).hexdigest()

        async with db.get_db() as session:
            session.add(
                HistorySummaryPart(
                    domain=domain,
                    part_id=identity,
                    conversation_id="conv-1",
                    start=0,
                    stop=2,
                    configuration_hash=cfg_hash,
                    input_hash=input_hash,
                    source_refs=json.dumps([["m1", "1"]]),
                    state="partial",
                    claim_token="old-part-token",
                    created_at=1.0,
                    updated_at=1.0,
                )
            )
            session.add(
                HistorySummaryChunk(
                    domain=domain,
                    part_id=chunk_id_0,
                    conversation_id="conv-1",
                    start=0,
                    stop=2,
                    configuration_hash=cfg_hash,
                    input_hash=digest_0,
                    source_refs=json.dumps([["m1", "1"]]),
                    slice_spec=json.dumps(plan[0]["spans"], separators=(",", ":")),
                    state="requested",
                    claim_token="stale-token",
                    created_at=1.0,
                    updated_at=1.0,
                )
            )
            await session.commit()

        provider = SimpleNamespace(
            provider_config={"id": "p1", "max_context_tokens": 4096},
            get_model=lambda: "m1",
        )
        event = SimpleNamespace(unified_msg_origin="qq:1")

        async def fake_snapshot(*_args, **_kwargs):
            return snapshot

        summaries._snapshot = fake_snapshot

        await summaries._generate_sliced(
            event, "conv-1", 0, 2, provider, "inst", lambda: True, snapshot, plan
        )
        assert calls == []
        async with db.get_db() as session:
            part = await session.get(HistorySummaryPart, (domain, identity))
            assert part is not None
            assert part.state == "blocked"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_summaries_generate_waits_for_slow_settlement_before_propagating_cancel():
    db = _MemoryDB()
    await db.init()
    try:
        entered = asyncio.Event()
        settled_committed = False
        orig_get_db = db.get_db

        class _SlowCommitSession:
            def __init__(self, inner):
                self._inner = inner

            async def __aenter__(self):
                self._s = await self._inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self._inner.__aexit__(*args)

            async def commit(self):
                nonlocal settled_committed
                await asyncio.sleep(0.08)
                res = await self._s.commit()
                if entered.is_set():
                    settled_committed = True
                return res

            def __getattr__(self, name):
                return getattr(self._s, name)

        async def hanging_llm(**_kwargs):
            entered.set()
            await asyncio.sleep(60)

        ctx = SimpleNamespace(
            llm_generate=hanging_llm,
            companion=SimpleNamespace(
                database=SimpleNamespace(get_db=lambda: _SlowCommitSession(orig_get_db()))
            ),
        )
        summaries = HistorySummaries(ctx)
        domain, identity, cfg_hash, input_hash = "dom-sc", "part-sc", "cfg", "in"
        binding = SimpleNamespace(source_refs=[["m1", "1"]])
        messages = [Message(role="user", content="hi")]
        snapshot = (domain, identity, cfg_hash, input_hash, binding, messages)
        provider = SimpleNamespace(
            provider_config={"id": "p1", "max_context_tokens": 4096},
            get_model=lambda: "m1",
        )
        event = SimpleNamespace(unified_msg_origin="qq:1")

        async def fake_snapshot(*_args, **_kwargs):
            return snapshot

        summaries._snapshot = fake_snapshot

        task = asyncio.create_task(
            summaries._generate(
                event, "conv-1", 0, 1, provider, "inst", lambda: True, snapshot
            )
        )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Settlement must already be committed when CancelledError propagates.
        assert settled_committed is True
        async with orig_get_db() as session:
            part = await session.get(HistorySummaryPart, (domain, identity))
            assert part is not None
            assert part.state == "unknown"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_summaries_run_background_blocks_partial_with_unknown_chunk_and_advances():
    db = _MemoryDB()
    await db.init()
    try:
        from astrbot.core.agent.context.config import ContextConfig
        from astrbot.core.db.po import ConversationV2

        domain = "dom-bg"
        conv_id = "conv-bg"
        records = [
            {"role": "user", "content": "r0 " * 80},
            {"role": "assistant", "content": "a0 " * 80},
            {"role": "user", "content": "r1 " * 80},
            {"role": "assistant", "content": "a1 " * 80},
            {"role": "user", "content": "r2 " * 80},
            {"role": "assistant", "content": "a2 " * 80},
        ]
        cfg_hash = "cfg-bg"
        range0_hash = hashlib.sha256(
            json.dumps(
                records[0:2],
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()
        async with db.get_db() as session:
            session.add(
                ConversationV2(
                    conversation_id=conv_id,
                    user_id="qq:1",
                    platform_id="qq",
                    content=records,
                )
            )
            session.add(
                HistorySummaryPart(
                    domain=domain,
                    part_id="part-0",
                    conversation_id=conv_id,
                    start=0,
                    stop=2,
                    configuration_hash=cfg_hash,
                    input_hash=range0_hash,
                    source_refs="[]",
                    state="partial",
                    claim_token="old-bg-token",
                    created_at=1.0,
                    updated_at=1.0,
                )
            )
            await session.commit()

        prepared_ranges: list[tuple[int, int]] = []
        provider = SimpleNamespace(
            provider_config={"id": "p1", "max_context_tokens": 8192},
            get_model=lambda: "m1",
        )
        ctx = SimpleNamespace(companion=SimpleNamespace(database=db))
        summaries = HistorySummaries(ctx)
        summaries._configuration_hash = staticmethod(lambda _p, _i: cfg_hash)
        summaries._request_authorized = AsyncMock(return_value=True)
        summaries._conversation_matches_persona = AsyncMock(return_value=True)
        summaries._range_snapshot = lambda _e, _c, s, e, _p, _ch, _v: (
            domain,
            f"p-{s}-{e}",
            cfg_hash,
            "ih",
            None,
            [],
        )
        summaries.for_request = AsyncMock(
            return_value=[Message(role=r["role"], content=r["content"]) for r in records]
        )

        async def fake_prepare(_ev, _cid, *, start, stop, **_kw):
            prepared_ranges.append((start, stop))
            if (start, stop) == (0, 2):
                async with db.get_db() as session:
                    job = await session.get(HistorySummaryPart, (domain, "part-0"))
                    job.state = "blocked"
                    await session.commit()

        summaries.prepare = fake_prepare
        cfg = ContextConfig(
            max_context_tokens=100,
            llm_compress_keep_recent_ratio=0.0,
            llm_compress_provider=provider,
            llm_compress_instruction="inst",
        )
        key = (domain, conv_id)
        event = SimpleNamespace(
            unified_msg_origin="qq:1", get_platform_id=lambda: "qq"
        )
        # First pass settles legacy partial (0,2) -> blocked and stops via continue.
        summaries._pending[key] = (event, conv_id, cfg, None)
        await summaries._run_background(key)
        assert prepared_ranges == [(0, 2)]

        # Second pass skips blocked (0,2) and advances directly to (2,6).
        summaries._pending[key] = (event, conv_id, cfg, None)
        await summaries._run_background(key)
        assert prepared_ranges == [(0, 2), (2, 6)]
    finally:
        await db.close()


def test_bilibili_dynamic_item_with_season_id_is_not_treated_as_bangumi():
    dynamic_item = {
        "id_str": "1234567890",
        "season_id": 77,
        "modules": {"module_author": {"name": "UP"}, "module_dynamic": {"desc": "hi"}},
        "ugc_season": {"sections": ["huge"]},
    }
    trimmed = trim_bilibili_observation(dynamic_item)
    assert trimmed["id_str"] == "1234567890"
    assert "modules" in trimmed
    assert "ugc_season" not in trimmed


@pytest.mark.asyncio
async def test_context_llm_generate_marks_and_clears_shared_429_cooldown():
    from astrbot.core.provider.provider import Provider
    from astrbot.core.star.context import Context

    request_retry.clear_all_rate_limit_cooldowns()
    try:
        class _429Error(Exception):
            status_code = 429
            response = SimpleNamespace(status_code=429, headers={"Retry-After": "90"})

        class _FakeProvider(Provider):
            def __init__(self, mode: str):
                self.provider_config = {"id": "canonical-prov"}
                self._mode = mode

            def get_current_key(self):
                return "k"

            def set_key(self, key: str):
                pass

            async def get_models(self):
                return []

            async def text_chat(self, **_kw):
                if self._mode == "429":
                    raise _429Error()
                if self._mode == "err":
                    return LLMResponse(role="err", completion_text="bad")
                return LLMResponse(role="assistant", completion_text="ok")

            async def text_chat_stream(self, **_kw):
                if self._mode == "429":
                    raise _429Error()
                yield LLMResponse(role="assistant", completion_text="ok", is_chunk=False)

        ctx = Context.__new__(Context)
        ctx._db = None
        ctx.get_current_chat_provider_id = AsyncMock(return_value="alias-prov")

        # Non-streaming 429 marks canonical provider_config["id"].
        ctx.provider_manager = SimpleNamespace(
            get_provider_by_id=AsyncMock(return_value=_FakeProvider("429"))
        )
        with pytest.raises(_429Error):
            await ctx.llm_generate(chat_provider_id="alias-prov", umo="qq:1", prompt="hi")
        assert request_retry.provider_rate_limit_remaining("canonical-prov") > 80.0

        # Non-streaming role="err" response must NOT clear active cooldown.
        ctx.provider_manager = SimpleNamespace(
            get_provider_by_id=AsyncMock(return_value=_FakeProvider("err"))
        )
        resp = await ctx.llm_generate(chat_provider_id="alias-prov", umo="qq:1", prompt="hi")
        assert resp.role == "err"
        assert request_retry.provider_rate_limit_remaining("canonical-prov") > 80.0

        # Streaming success clears cooldown.
        ctx.provider_manager = SimpleNamespace(
            get_provider_by_id=AsyncMock(return_value=_FakeProvider("ok"))
        )
        resp = await ctx.llm_generate(
            chat_provider_id="alias-prov", umo="qq:1", prompt="hi", stream=True
        )
        assert resp.completion_text == "ok"
        assert request_retry.provider_rate_limit_remaining("canonical-prov") == 0.0

        # Streaming 429 re-marks cooldown.
        ctx.provider_manager = SimpleNamespace(
            get_provider_by_id=AsyncMock(return_value=_FakeProvider("429"))
        )
        with pytest.raises(_429Error):
            await ctx.llm_generate(
                chat_provider_id="alias-prov", umo="qq:1", prompt="hi", stream=True
            )
        assert request_retry.provider_rate_limit_remaining("canonical-prov") > 80.0
    finally:
        request_retry.clear_all_rate_limit_cooldowns()


@pytest.mark.asyncio
async def test_soul_generate_dream_does_not_clear_cooldown_on_err_response():
    request_retry.clear_all_rate_limit_cooldowns()
    try:
        soul_provider = SimpleNamespace(
            provider_config={"id": "soul-prov"},
            text_chat=AsyncMock(
                return_value=LLMResponse(role="err", completion_text="upstream fail")
            ),
        )
        soul = SoulService.__new__(SoulService)
        soul.context = SimpleNamespace(
            companion_configuration={},
            get_using_provider=lambda: soul_provider,
            persona_manager=None,
        )
        soul.store = SimpleNamespace(
            get_mood_state=AsyncMock(return_value={}),
            list_active_obsessions=AsyncMock(return_value=[]),
            list_aesthetic_genes=AsyncMock(return_value=[]),
        )
        # Seed a mock cooldown only inside the assertion window by checking clear helper wasn't called.
        with (
            patch(
                "astrbot.core.companion.life.load_life_persona",
                new=AsyncMock(return_value="cat"),
            ),
            patch(
                "astrbot.core.provider.sources.request_retry.clear_provider_rate_limit"
            ) as mock_clear,
            pytest.raises(request_retry.BackgroundProviderError),
        ):
            await soul._generate_dream(
                {
                    "persona_id": "cat",
                    "digest": [],
                    "desk_clues": [],
                    "previous_titles": [],
                },
                now=1000.0,
            )
        mock_clear.assert_not_called()
    finally:
        request_retry.clear_all_rate_limit_cooldowns()
