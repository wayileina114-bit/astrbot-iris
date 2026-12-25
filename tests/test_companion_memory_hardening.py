"""Targeted regression tests for Wave 2.1 companion memory hardening."""

import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import event, select

from astrbot.core.agent.message import HistorySourceBinding, Message
from astrbot.core.companion.consolidation_schedule import (
    HostConsolidationSchedule,
    build_domain_event,
)
from astrbot.core.companion.management import (
    _parse_domain_window,
    _parse_scope_window,
    action_review_revision,
    list_authorized_windows,
    read_companion_status,
    reset_unknown_compute_job,
)
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.companion.summaries import HistorySummaries
from astrbot.core.companion.vector_index import MemoryVectorIndex
from astrbot.core.db.po import (
    CompanionVectorJob,
    ConversationV2,
    HistorySummaryChunk,
    HistorySummaryPart,
    SourceAudioJob,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.source_manager import SourceManager

DM_DOMAIN = '["aiocqhttp","default","100","Gemini","FriendMessage","200"]'
DM_OTHER_PERSONA = '["aiocqhttp","default","100","Claude","FriendMessage","200"]'
GROUP_DOMAIN = '["aiocqhttp","default","100","Gemini","GroupMessage","300"]'
TG_DOMAIN = '["telegram","tg_main","bot42","Gemini","FriendMessage","user9"]'
TG_SCOPE = '["telegram","tg_main","bot42","FriendMessage","user9"]'


class FakeRateLimitError(Exception):
    status_code = 429


class InMemoryRateLimitRegistry:
    """Minimal registry matching astrbot.core.provider.rate_limit_registry contract."""

    def __init__(self, clock):
        self._clock = clock
        self._until: dict[str, float] = {}

    def mark_rate_limited(
        self, provider_id, cooldown_s=None, retry_after_s=None, exc=None
    ) -> float:
        wait_s = retry_after_s if retry_after_s is not None else (cooldown_s or 60.0)
        until = self._clock() + float(wait_s)
        self._until[provider_id] = max(self._until.get(provider_id, 0.0), until)
        return self._until[provider_id]

    def is_cooling_down(self, provider_id) -> bool:
        return self.cooldown_remaining(provider_id) > 0.0

    def cooldown_remaining(self, provider_id) -> float:
        return max(0.0, self._until.get(provider_id, 0.0) - self._clock())

    def cooldown_until(self, provider_id) -> float:
        return self._until.get(provider_id, 0.0)

    def earliest_ready_provider(self, provider_ids):
        if not provider_ids:
            return None
        for pid in provider_ids:
            if not self.is_cooling_down(pid):
                return pid
        return min(provider_ids, key=lambda pid: self._until.get(pid, 0.0))

    def clear(self, provider_id=None) -> None:
        if provider_id is None:
            self._until.clear()
        else:
            self._until.pop(provider_id, None)


@pytest_asyncio.fixture
async def db(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "hardening.db"))
    await database.initialize()
    try:
        yield database
    finally:
        await database.engine.dispose()


@pytest_asyncio.fixture
async def companion_env(db):
    sources = SourceManager(db)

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
                    "min_events": 1,
                    "trigger_event_count": 1,
                    "transient_retry_cooldown_minutes": 10,
                    "non_transient_retry_cooldown_minutes": 30,
                },
                "retrieval_advanced": {
                    "embedding_backfill_enabled": True,
                    "embedding_backfill_batch_size": 10,
                    "embedding_backfill_interval_seconds": 0,
                    "embedding_max_text_chars": 1200,
                },
            },
        },
        get_config=lambda _origin: {"timezone": "UTC"},
    )
    context.companion = manager = CompanionManager(context)
    return context, manager, sources


async def _insert_source(sources, event, source_id: str, text_body: str = "hello"):
    scope = sources._scope(event)
    content = json.dumps(
        {
            "source_kind": "platform_message",
            "sender_id": "200",
            "text": text_body,
            "mentions": [],
            "assets": [],
        }
    )
    rev = hashlib.sha256(content.encode()).hexdigest()
    async with sources.database.get_db() as session:
        session.add(SourceHead(scope=scope, source_id=source_id, revision=rev))
        session.add(
            SourceRevision(
                scope=scope, source_id=source_id, revision=rev, content=content
            )
        )
        await session.commit()
    return scope, rev


# ---------------------------------------------------------------------------
# 1. consolidation_schedule.py
# ---------------------------------------------------------------------------


def test_domain_has_active_runner_strips_persona_to_5_tuple(companion_env, monkeypatch):
    context, _manager, _sources = companion_env
    active_event = build_domain_event(context, DM_OTHER_PERSONA)
    fake_runner = SimpleNamespace(
        run_context=SimpleNamespace(context=SimpleNamespace(event=active_event))
    )
    monkeypatch.setattr(
        "astrbot.core.pipeline.process_stage.follow_up._ACTIVE_AGENT_RUNNERS",
        {"r1": fake_runner},
    )
    schedule = HostConsolidationSchedule(context)
    # Different persona in the same 5-tuple scope MUST still be skipped.
    assert schedule._domain_has_active_runner(DM_DOMAIN) is True
    # Different window (group) must NOT match.
    assert schedule._domain_has_active_runner(GROUP_DOMAIN) is False
    # Malformed domain fails safely to False.
    assert schedule._domain_has_active_runner("not-json") is False


@pytest.mark.asyncio
async def test_schedule_429_switches_fallback_without_domain_freeze(
    companion_env, monkeypatch
):
    context, manager, _sources = companion_env
    now = [1000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    monkeypatch.setattr(
        "astrbot.core.companion.consolidation_schedule.get_rate_limit_registry",
        lambda: reg,
    )
    monkeypatch.setattr(
        "astrbot.core.companion.consolidation_schedule.is_rate_limit_exception",
        lambda exc: getattr(exc, "status_code", None) == 429,
    )
    monkeypatch.setattr(
        manager.consolidator,
        "_resolve_provider_ids",
        AsyncMock(return_value=["primary", "backup"]),
    )
    monkeypatch.setattr(
        manager.consolidator,
        "pending_summary",
        AsyncMock(
            return_value=[
                {"domain": DM_DOMAIN, "pending": 2, "oldest_at": 1.0, "newest_at": 2.0}
            ]
        ),
    )
    monkeypatch.setattr(
        manager.journal, "find_owner_diary_domains", AsyncMock(return_value=[])
    )

    used_providers = []

    async def fake_llm_generate(*, chat_provider_id, **_kwargs):
        used_providers.append(chat_provider_id)
        return LLMResponse(
            role="assistant", completion_text='{"memories": [], "memory_reviewed": true}'
        )

    context.llm_generate = fake_llm_generate

    call_count = {"n": 0}

    async def fake_consolidate(_event, *, llm_call=None, **_kwargs):
        call_count["n"] += 1
        if llm_call is None:
            raise FakeRateLimitError("429 Too Many Requests")
        raw = await llm_call("sys", "user")
        assert json.loads(raw)["memory_reviewed"] is True
        return {"state": "completed", "batch_size": 2, "reviewed_count": 2, "errors": []}

    monkeypatch.setattr(manager.consolidator, "consolidate", fake_consolidate)

    schedule = HostConsolidationSchedule(context, clock=lambda: now[0])
    outcomes = await schedule.run_once()
    assert outcomes[0]["state"] == "completed"
    assert call_count["n"] == 2
    assert used_providers == ["backup"]
    assert reg.is_cooling_down("primary") is True
    assert reg.is_cooling_down("backup") is False
    domain_state = schedule.status()["domains"][DM_DOMAIN]
    assert domain_state["consecutive_failures"] == 0
    assert domain_state["cooldown_until"] is None


@pytest.mark.asyncio
async def test_schedule_all_providers_cooling_aligns_to_min_cooldown(
    companion_env, monkeypatch
):
    context, manager, _sources = companion_env
    now = [2000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    reg.mark_rate_limited("p1", cooldown_s=45.0)
    reg.mark_rate_limited("p2", cooldown_s=12.0)

    monkeypatch.setattr(
        "astrbot.core.companion.consolidation_schedule.get_rate_limit_registry",
        lambda: reg,
    )
    monkeypatch.setattr(
        manager.consolidator,
        "_resolve_provider_ids",
        AsyncMock(return_value=["p1", "p2"]),
    )
    monkeypatch.setattr(
        manager.consolidator,
        "pending_summary",
        AsyncMock(
            return_value=[
                {"domain": DM_DOMAIN, "pending": 2, "oldest_at": 1.0, "newest_at": 2.0}
            ]
        ),
    )
    monkeypatch.setattr(
        manager.journal, "find_owner_diary_domains", AsyncMock(return_value=[])
    )
    fake_consolidate = AsyncMock()
    monkeypatch.setattr(manager.consolidator, "consolidate", fake_consolidate)

    schedule = HostConsolidationSchedule(context, clock=lambda: now[0])
    outcomes = await schedule.run_once()
    assert fake_consolidate.await_count == 0
    assert outcomes[0]["state"] == "rate_limited"
    domain_state = schedule.status()["domains"][DM_DOMAIN]
    assert domain_state["consecutive_failures"] == 0
    assert domain_state["cooldown_until"] == pytest.approx(2000.0 + 12.0)


# ---------------------------------------------------------------------------
# 2. summaries.py
# ---------------------------------------------------------------------------


def _make_summary_provider(provider_id="sum-p1", max_context_tokens=0):
    return SimpleNamespace(
        provider_config={
            "id": provider_id,
            "model": "test-summary",
            "max_context_tokens": max_context_tokens,
        },
        get_model=lambda: "test-summary",
    )


async def _seed_conversation(context, sources, event, conv_id="conv-1", turns=1):
    scope = sources._scope(event)
    records = []
    source_refs = []
    for idx in range(turns):
        sid = f"m-{idx}"
        _s, rev = await _insert_source(sources, event, sid, f"user message {idx}")
        source_refs.append((sid, rev))
        binding = {
            "version": 1,
            "scope": scope,
            "persona_id": event.get_extra("_trace_persona_id"),
            "source_refs": [[sid, rev]],
            "complete": True,
        }
        records.append(
            {
                "role": "user",
                "content": f"user message {idx} " + ("detail " * 80),
                "_source_binding": binding,
            }
        )
        records.append(
            {
                "role": "assistant",
                "content": f"assistant reply {idx} " + ("answer " * 80),
                "_source_binding": binding,
            }
        )
    async with sources.database.get_db() as session:
        session.add(
            ConversationV2(
                conversation_id=conv_id,
                user_id=event.unified_msg_origin,
                platform_id=event.get_platform_id(),
                persona_id=event.get_extra("_trace_persona_id"),
                content=records,
            )
        )
        await session.commit()
    return records, source_refs


@pytest.mark.asyncio
async def test_summaries_defers_on_rate_limit_without_writing_unknown(
    companion_env, monkeypatch
):
    context, _manager, sources = companion_env
    now = [5000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    reg.mark_rate_limited("sum-p1", cooldown_s=30.0)
    monkeypatch.setattr(
        "astrbot.core.companion.summaries.get_rate_limit_registry", lambda: reg
    )
    monkeypatch.setattr(
        "astrbot.core.companion.summaries.is_rate_limit_exception",
        lambda exc: getattr(exc, "status_code", None) == 429,
    )

    provider = _make_summary_provider("sum-p1")
    context.get_provider_by_id = lambda pid: provider if pid == "sum-p1" else None
    context.llm_generate = AsyncMock()

    summaries = HistorySummaries(context, clock=lambda: now[0])
    event = build_domain_event(context, DM_DOMAIN)
    await _seed_conversation(context, sources, event, "conv-rl", turns=1)

    res = await summaries.prepare(
        event,
        "conv-rl",
        start=0,
        stop=2,
        provider=provider,
        instruction="Summarize",
        authorize=AsyncMock(return_value=True),
    )
    assert res["state"] == "rate_limited"
    assert context.llm_generate.await_count == 0
    async with sources.database.get_db() as session:
        rows = (await session.scalars(select(HistorySummaryPart))).all()
        assert rows == []


@pytest.mark.asyncio
async def test_summaries_429_exception_settles_not_submitted_and_marks_registry(
    companion_env, monkeypatch
):
    context, _manager, sources = companion_env
    now = [6000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    monkeypatch.setattr(
        "astrbot.core.companion.summaries.get_rate_limit_registry", lambda: reg
    )
    monkeypatch.setattr(
        "astrbot.core.companion.summaries.is_rate_limit_exception",
        lambda exc: getattr(exc, "status_code", None) == 429,
    )
    provider = _make_summary_provider("sum-p2")
    context.get_provider_by_id = lambda pid: provider if pid == "sum-p2" else None
    context.llm_generate = AsyncMock(side_effect=FakeRateLimitError("429"))

    summaries = HistorySummaries(context, clock=lambda: now[0])
    event = build_domain_event(context, DM_DOMAIN)
    await _seed_conversation(context, sources, event, "conv-429", turns=1)

    res = await summaries.prepare(
        event,
        "conv-429",
        start=0,
        stop=2,
        provider=provider,
        instruction="Summarize",
        authorize=AsyncMock(return_value=True),
    )
    assert res["state"] == "rate_limited"
    assert reg.is_cooling_down("sum-p2") is True
    async with sources.database.get_db() as session:
        rows = (await session.scalars(select(HistorySummaryPart))).all()
        assert len(rows) == 1
        assert rows[0].state == "not_submitted"


@pytest.mark.asyncio
async def test_summaries_bounded_retry_limit_and_manual_reset(
    companion_env, monkeypatch
):
    context, _manager, sources = companion_env
    now = [7000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    monkeypatch.setattr(
        "astrbot.core.companion.summaries.get_rate_limit_registry", lambda: reg
    )
    provider = _make_summary_provider("sum-retry")
    context.get_provider_by_id = lambda pid: provider if pid == "sum-retry" else None
    llm_mock = AsyncMock(side_effect=RuntimeError("boom"))
    context.llm_generate = llm_mock

    summaries = HistorySummaries(context, clock=lambda: now[0])
    event = build_domain_event(context, DM_DOMAIN)
    await _seed_conversation(context, sources, event, "conv-retry", turns=1)
    auth = AsyncMock(return_value=True)

    # Initial attempt -> unknown (retries_used = 0, cooldown = 30s)
    r0 = await summaries.prepare(
        event, "conv-retry", start=0, stop=2, provider=provider, instruction="Sum", authorize=auth
    )
    assert r0["state"] == "unknown"
    assert llm_mock.await_count == 1

    # Immediate call before cooldown -> does NOT resend
    r_wait = await summaries.prepare(
        event, "conv-retry", start=0, stop=2, provider=provider, instruction="Sum", authorize=auth
    )
    assert r_wait["state"] == "unknown"
    assert llm_mock.await_count == 1

    # Retry #1 after 30s
    now[0] += 31.0
    await summaries.prepare(
        event, "conv-retry", start=0, stop=2, provider=provider, instruction="Sum", authorize=auth
    )
    assert llm_mock.await_count == 2

    # Retry #2 after 120s
    now[0] += 121.0
    r2 = await summaries.prepare(
        event, "conv-retry", start=0, stop=2, provider=provider, instruction="Sum", authorize=auth
    )
    assert r2["state"] == "unknown"
    assert r2["retry_exhausted"] is True
    assert llm_mock.await_count == 3

    # Exhausted -> NEVER auto-retries even after a long wait
    now[0] += 10000.0
    r3 = await summaries.prepare(
        event, "conv-retry", start=0, stop=2, provider=provider, instruction="Sum", authorize=auth
    )
    assert r3["state"] == "unknown"
    assert r3["retry_exhausted"] is True
    assert llm_mock.await_count == 3

    # Explicit operator reset via management.py unlocks manual retry
    reset_res = await reset_unknown_compute_job(
        sources.database,
        "summary_part",
        domain=DM_DOMAIN,
        job_id=r0["part_id"],
        summary_owner=summaries,
    )
    assert reset_res["state"] == "reset"
    llm_mock.side_effect = None
    llm_mock.return_value = LLMResponse(
        role="assistant", completion_text="Clean summary.", finish_reason="stop"
    )
    r4 = await summaries.prepare(
        event, "conv-retry", start=0, stop=2, provider=provider, instruction="Sum", authorize=auth
    )
    assert r4["state"] == "complete"
    assert r4["summary"] == "Clean summary."
    assert llm_mock.await_count == 4


@pytest.mark.asyncio
async def test_summaries_sliced_converges_parent_to_terminal_blocking_state(
    companion_env, monkeypatch
):
    context, _manager, sources = companion_env
    now = [8000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    monkeypatch.setattr(
        "astrbot.core.companion.summaries.get_rate_limit_registry", lambda: reg
    )
    # Small max_context_tokens forces _generate_sliced across multiple turns.
    provider = _make_summary_provider("sum-slice", max_context_tokens=1600)
    context.get_provider_by_id = lambda pid: provider if pid == "sum-slice" else None

    call_n = {"n": 0}

    async def fake_gen(**_kwargs):
        call_n["n"] += 1
        if call_n["n"] == 1:
            return LLMResponse(
                role="assistant", completion_text="Chunk 1 ok.", finish_reason="stop"
            )
        raise RuntimeError("chunk 2 crashed")

    context.llm_generate = fake_gen
    summaries = HistorySummaries(context, clock=lambda: now[0])
    event = build_domain_event(context, DM_DOMAIN)
    await _seed_conversation(context, sources, event, "conv-slice", turns=6)
    auth = AsyncMock(return_value=True)

    res = await summaries.prepare(
        event, "conv-slice", start=0, stop=12, provider=provider, instruction="Sum", authorize=auth
    )
    # Must NOT stay "partial" (which causes SQLite write spin on every message save).
    assert res["state"] == "unknown"
    async with sources.database.get_db() as session:
        chunks = (await session.scalars(select(HistorySummaryChunk))).all()
        assert len(chunks) >= 2
        assert any(c.state == "unknown" for c in chunks)
        part = await session.get(HistorySummaryPart, (DM_DOMAIN, res["part_id"]))
        assert part is not None and part.state == "unknown"


# ---------------------------------------------------------------------------
# 3. vector_index.py
# ---------------------------------------------------------------------------


class _FakeEmbeddingVector:
    def __init__(self, values, fingerprint):
        self.values = list(values)
        self.configuration_hash = fingerprint


class _FakeNoteRecord:
    def __init__(self, revision=1, title="t", content="c"):
        self.head = SimpleNamespace(revision=revision, entry_id="note-1")
        self.payload = {"title": title, "content": content}


@pytest.mark.asyncio
async def test_vector_index_note_preserves_revision_and_hash_validation(
    companion_env, monkeypatch
):
    context, _manager, sources = companion_env
    now = [9000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    monkeypatch.setattr(
        "astrbot.core.companion.vector_index.get_rate_limit_registry", lambda: reg
    )
    provider = SimpleNamespace(provider_config={"id": "emb-1"}, get_dim=lambda: 2)
    fingerprint = "fp-1"

    note_state = {"rev": 1, "content": "original note body"}

    class FakeNotes:
        def current(self, _event):
            return True

        def domain(self, _event):
            return DM_DOMAIN

        async def records(self, _session, _event, entry_id=None):
            head = SimpleNamespace(entry_id="note-1", revision=note_state["rev"])
            rec = SimpleNamespace(payload=json.dumps({"title": "n", "content": note_state["content"]}))
            return [(head, rec, {"title": "n", "content": note_state["content"]}, ())]

    class FakeVectors:
        _closed = False

        def _route(self, _kind):
            return (provider, fingerprint, 10.0)

        async def embedding_from(self, _event, _content, **_kwargs):
            # Simulate note being modified concurrently while embedding ran!
            note_state["rev"] = 2
            note_state["content"] = "mutated note body"
            return _FakeEmbeddingVector([0.1, 0.2], fingerprint)

    vectors = FakeVectors()
    context.companion_notes = FakeNotes()
    context.companion_vectors = vectors
    context.companion.domain = lambda _event: DM_DOMAIN
    monkeypatch.setattr(
        "astrbot.core.companion.vector_index.extends_preparation", lambda *_a: True
    )
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def noop_tx(*_a, **_kw):
        yield

    context.companion._feedback_transaction = noop_tx

    idx = MemoryVectorIndex(context, vectors, clock=lambda: now[0])
    event = build_domain_event(context, DM_DOMAIN)
    result = await idx.index(event, ["note-1"], kind="note")
    assert result[0]["state"] == "stale"
    async with sources.database.get_db() as session:
        job = (await session.scalars(select(CompanionVectorJob))).one()
        assert job.state == "stale"
        assert job.values is None


@pytest.mark.asyncio
async def test_vector_index_bounded_auto_retry_and_manual_reset(
    companion_env, monkeypatch
):
    context, manager, sources = companion_env
    now = [10000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    monkeypatch.setattr(
        "astrbot.core.companion.vector_index.get_rate_limit_registry", lambda: reg
    )
    provider = SimpleNamespace(provider_config={"id": "emb-2"}, get_dim=lambda: 2)
    fingerprint = "fp-2"
    calls = {"n": 0}
    should_fail = {"flag": True}

    class FakeVectors:
        _closed = False

        def _route(self, _kind):
            return (provider, fingerprint, 10.0)

        async def query(self, _event, _content, durable=False):
            calls["n"] += 1
            if should_fail["flag"]:
                raise RuntimeError("transient embedding failure")
            return _FakeEmbeddingVector([0.5, 0.5], fingerprint)

    vectors = FakeVectors()
    context.companion_vectors = vectors
    event = build_domain_event(context, DM_DOMAIN)
    head = SimpleNamespace(domain=DM_DOMAIN, entry_id="mem-1", revision=1)
    payload = {"content": "tea preference"}
    monkeypatch.setattr(
        manager,
        "_authorized_records",
        AsyncMock(return_value=[(head, SimpleNamespace(payload=json.dumps(payload)), payload, ())]),
    )
    monkeypatch.setattr(
        "astrbot.core.companion.vector_index.memory_scope_enabled",
        AsyncMock(return_value=True),
    )

    idx = MemoryVectorIndex(context, vectors, clock=lambda: now[0])
    # Initial failure -> unknown
    r0 = await idx.index(event, ["mem-1"])
    assert r0[0]["state"] == "unknown"
    assert calls["n"] == 1

    # Before cooldown -> skipped
    r_wait = await idx.index(event, ["mem-1"])
    assert r_wait[0]["state"] == "unknown"
    assert calls["n"] == 1

    # Retry #1 after 30s
    now[0] += 31.0
    await idx.index(event, ["mem-1"])
    assert calls["n"] == 2

    # Retry #2 after 120s -> exhausted
    now[0] += 121.0
    r2 = await idx.index(event, ["mem-1"])
    assert r2[0]["state"] == "unknown"
    assert calls["n"] == 3

    # After exhaustion -> never auto-retries even if clock advances far ahead
    now[0] += 9999.0
    r3 = await idx.index(event, ["mem-1"])
    assert r3[0]["state"] == "unknown"
    assert r3[0]["retry_exhausted"] is True
    assert calls["n"] == 3

    # Explicit reset via management.py allows re-indexing
    async with sources.database.get_db() as session:
        job = (await session.scalars(select(CompanionVectorJob))).one()
        job_id = job.identity
    reset_res = await reset_unknown_compute_job(
        sources.database, "vector", domain=DM_DOMAIN, job_id=job_id, vector_owner=idx
    )
    assert reset_res["state"] == "reset"
    should_fail["flag"] = False
    r4 = await idx.index(event, ["mem-1"])
    assert r4[0]["state"] == "complete"
    assert calls["n"] == 4


# ---------------------------------------------------------------------------
# 4. management.py
# ---------------------------------------------------------------------------


def test_parse_window_supports_generic_platforms():
    parsed_dom = _parse_domain_window(TG_DOMAIN, "tg_main", "bot42")
    assert parsed_dom == ("tg_main:FriendMessage:user9", "FriendMessage", "user9", TG_SCOPE)
    parsed_scope = _parse_scope_window(TG_SCOPE, "tg_main", "bot42")
    assert parsed_scope == ("tg_main:FriendMessage:user9", "FriendMessage", "user9")
    assert _parse_domain_window('["","tg_main","bot42","Gemini","FriendMessage","user9"]', "tg_main", "bot42") is None


@pytest.mark.asyncio
async def test_management_status_windows_chunked_lookup_and_generic_platform(db):
    now = time.time()
    # Seed many unrelated allowed sources plus one matching audio job source.
    async with db.get_db() as session:
        session.add(
            SourceHead(
                scope=TG_SCOPE,
                source_id="needed-audio-src",
                revision="a" * 64,
                allowed=True,
            )
        )
        for i in range(10):
            session.add(
                SourceHead(
                    scope=TG_SCOPE,
                    source_id=f"unrelated-{i}",
                    revision="b" * 64,
                    allowed=True,
                )
            )
        session.add(
            SourceAudioJob(
                domain=TG_DOMAIN,
                identity="aud-1",
                namespace="platform_audio",
                source_id="needed-audio-src",
                source_revision="a" * 64,
                position=0,
                kind="voice",
                provider_id="p",
                provider_model="m",
                provider_signature="sig",
                claim_token="tok",
                state="unknown",
            )
        )
        session.add(
            HistorySummaryPart(
                domain=TG_DOMAIN,
                part_id="sp-1",
                conversation_id="conv-tg",
                start=0,
                stop=2,
                configuration_hash="cfg",
                input_hash="ih",
                source_refs="[]",
                state="blocked",
                chunk_ids='["sc-1"]',
                claim_token="tok",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            HistorySummaryChunk(
                domain=TG_DOMAIN,
                part_id="sc-1",
                conversation_id="conv-tg",
                start=0,
                stop=2,
                configuration_hash="cfg",
                input_hash="ihc",
                source_refs="[]",
                slice_spec="[]",
                state="unknown",
                claim_token="tok",
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    # Track SQL statements executed during list_authorized_windows to verify no full scan.
    executed_sql: list[str] = []

    def _capture(_conn, _cursor, statement, _params, _ctx, _many):
        executed_sql.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", _capture)
    try:
        platform = SimpleNamespace(meta=lambda: SimpleNamespace(id="tg_main"))
        context = SimpleNamespace(
            sources=SimpleNamespace(database=db),
            companion_configured_actions=SimpleNamespace(
                resolve_account=AsyncMock(return_value=(platform, "bot42"))
            ),
        )
        items = await list_authorized_windows(context, only_unknown=True)
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", _capture)

    assert len(items) == 1
    assert items[0]["window"] == "tg_main:FriendMessage:user9"
    # audio(unknown) + summary_part(blocked) + summary_chunk(unknown) = 3
    assert items[0]["unknown_count"] == 3
    assert items[0]["unreviewed_count"] == 3
    # Verify NO unconditional full-table source_heads scan occurred.
    source_head_scans = [
        sql for sql in executed_sql if "FROM source_heads" in sql and "source_id" in sql
    ]
    assert source_head_scans
    assert all(" IN " in sql for sql in source_head_scans)

    status = await read_companion_status(db, projection="summary")
    assert status["summary_part_jobs"] == {"blocked": 1}
    assert status["summary_chunk_jobs"] == {"unknown": 1}

    # Explicit reset with expected_revision resets parent + blocking chunk together.
    async with db.get_db() as session:
        part = await session.get(HistorySummaryPart, (TG_DOMAIN, "sp-1"))
        rev = action_review_revision("summary_part", part)

    stale_res = await reset_unknown_compute_job(
        db, "summary_part", domain=TG_DOMAIN, job_id="sp-1", expected_revision="bad"
    )
    assert stale_res["state"] == "stale"

    ok_res = await reset_unknown_compute_job(
        db, "summary_part", domain=TG_DOMAIN, job_id="sp-1", expected_revision=rev
    )
    assert ok_res["state"] == "reset"
    assert ok_res["reset_chunks"] == 1
    async with db.get_db() as session:
        part = await session.get(HistorySummaryPart, (TG_DOMAIN, "sp-1"))
        chunk = await session.get(HistorySummaryChunk, (TG_DOMAIN, "sc-1"))
        assert part.state == "not_submitted"
        assert chunk.state == "not_submitted"


# ---------------------------------------------------------------------------
# 5. Round 2 regression tests for @boost-reviewer findings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summaries_returns_cached_complete_during_rate_limit(
    companion_env, monkeypatch
):
    context, _manager, sources = companion_env
    now = [11000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    monkeypatch.setattr(
        "astrbot.core.companion.summaries.get_rate_limit_registry", lambda: reg
    )
    provider = _make_summary_provider("sum-cached")
    context.get_provider_by_id = lambda pid: provider if pid == "sum-cached" else None
    llm_mock = AsyncMock(
        return_value=LLMResponse(
            role="assistant", completion_text="Cached summary.", finish_reason="stop"
        )
    )
    context.llm_generate = llm_mock

    summaries = HistorySummaries(context, clock=lambda: now[0])
    event = build_domain_event(context, DM_DOMAIN)
    await _seed_conversation(context, sources, event, "conv-cached", turns=1)
    auth = AsyncMock(return_value=True)

    first = await summaries.prepare(
        event, "conv-cached", start=0, stop=2, provider=provider, instruction="Sum", authorize=auth
    )
    assert first["state"] == "complete"
    assert llm_mock.await_count == 1

    # Now rate-limit the provider; reading the already-complete summary MUST still succeed!
    reg.mark_rate_limited("sum-cached", cooldown_s=120.0)
    second = await summaries.prepare(
        event, "conv-cached", start=0, stop=2, provider=provider, instruction="Sum", authorize=auth
    )
    assert second["state"] == "complete"
    assert second["summary"] == "Cached summary."
    assert llm_mock.await_count == 1


@pytest.mark.asyncio
async def test_vector_index_returns_cached_complete_during_rate_limit(
    companion_env, monkeypatch
):
    context, manager, _sources = companion_env
    now = [12000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    monkeypatch.setattr(
        "astrbot.core.companion.vector_index.get_rate_limit_registry", lambda: reg
    )
    provider = SimpleNamespace(provider_config={"id": "emb-cached"}, get_dim=lambda: 2)
    fingerprint = "fp-cached"
    calls = {"n": 0}

    class FakeVectors:
        _closed = False

        def _route(self, _kind):
            return (provider, fingerprint, 10.0)

        async def query(self, _event, _content, durable=False):
            calls["n"] += 1
            return _FakeEmbeddingVector([0.3, 0.7], fingerprint)

    vectors = FakeVectors()
    context.companion_vectors = vectors
    event = build_domain_event(context, DM_DOMAIN)
    head = SimpleNamespace(domain=DM_DOMAIN, entry_id="mem-cached", revision=1)
    payload = {"content": "coffee preference"}
    monkeypatch.setattr(
        manager,
        "_authorized_records",
        AsyncMock(return_value=[(head, SimpleNamespace(payload=json.dumps(payload)), payload, ())]),
    )
    monkeypatch.setattr(
        "astrbot.core.companion.vector_index.memory_scope_enabled",
        AsyncMock(return_value=True),
    )

    idx = MemoryVectorIndex(context, vectors, clock=lambda: now[0])
    r1 = await idx.index(event, ["mem-cached"])
    assert r1[0]["state"] == "complete"
    assert calls["n"] == 1

    reg.mark_rate_limited("emb-cached", cooldown_s=120.0)
    r2 = await idx.index(event, ["mem-cached"])
    assert r2[0]["state"] == "complete"
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_schedule_fallback_handles_err_response_and_empty_provider_ids_guard(
    companion_env, monkeypatch
):
    context, manager, _sources = companion_env
    now = [13000.0]
    reg = InMemoryRateLimitRegistry(lambda: now[0])
    monkeypatch.setattr(
        "astrbot.core.companion.consolidation_schedule.get_rate_limit_registry",
        lambda: reg,
    )
    monkeypatch.setattr(
        "astrbot.core.companion.consolidation_schedule.is_rate_limit_exception",
        lambda exc: getattr(exc, "status_code", None) == 429,
    )
    monkeypatch.setattr(
        manager.consolidator,
        "_resolve_provider_ids",
        AsyncMock(return_value=["p1", "p2", "p3"]),
    )
    monkeypatch.setattr(
        manager.consolidator,
        "pending_summary",
        AsyncMock(
            return_value=[
                {"domain": DM_DOMAIN, "pending": 2, "oldest_at": 1.0, "newest_at": 2.0}
            ]
        ),
    )
    monkeypatch.setattr(
        manager.journal, "find_owner_diary_domains", AsyncMock(return_value=[])
    )
    reg.mark_rate_limited("p1", cooldown_s=60.0)

    called = []

    async def fake_llm_generate(*, chat_provider_id, **_kwargs):
        called.append(chat_provider_id)
        if chat_provider_id == "p2":
            return LLMResponse(role="err", completion_text="HTTP 429 Too Many Requests")
        return LLMResponse(
            role="assistant", completion_text='{"memories": [], "memory_reviewed": true}'
        )

    context.llm_generate = fake_llm_generate

    async def fake_consolidate(_event, *, llm_call=None, **_kwargs):
        assert llm_call is not None
        raw = await llm_call("sys", "user")
        assert json.loads(raw)["memory_reviewed"] is True
        return {"state": "completed", "batch_size": 2, "reviewed_count": 2, "errors": []}

    monkeypatch.setattr(manager.consolidator, "consolidate", fake_consolidate)

    schedule = HostConsolidationSchedule(context, clock=lambda: now[0])
    outcomes = await schedule.run_once()
    assert outcomes[0]["state"] == "completed"
    assert called == ["p2", "p3"]
    assert reg.is_cooling_down("p2") is True

    # Empty provider_ids + 429 MUST apply bounded guard cooldown (not None).
    monkeypatch.setattr(
        manager.consolidator, "_resolve_provider_ids", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        manager.consolidator,
        "consolidate",
        AsyncMock(side_effect=FakeRateLimitError("429")),
    )
    schedule2 = HostConsolidationSchedule(context, clock=lambda: now[0])
    outcomes2 = await schedule2.run_once()
    assert outcomes2[0]["state"] == "rate_limited"
    st = schedule2.status()["domains"][DM_DOMAIN]
    assert st["consecutive_failures"] == 0
    assert st["cooldown_until"] == pytest.approx(now[0] + 30.0)
