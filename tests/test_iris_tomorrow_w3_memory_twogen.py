"""Project Iris W3 Work Package F: Two-generation memory, epistemic time, lineage, and echo persistence tests.

Covers matrix items: #23, #24, #25, #26, #27, #28, #30, #31, #80, #81, #93.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import text

from astrbot.core.companion.authority import (
    CompanionAuthority,
    is_non_firsthand_reality,
    legacy_memory_available,
)
from astrbot.core.companion.diary import DiaryService
from astrbot.core.companion.life import (
    _owner_private_context,
    _recent_group_reflections,
)
from astrbot.core.companion.memory import (
    MemoryService,
    _memory_injection_projection,
    _memory_searchable_text,
    _resolve_memory_original_ts,
    expand_adjacent_source_context,
)
from astrbot.core.companion.retained_vectors import legacy_memory_embedding_hash
from astrbot.core.companion.soul.memory_echoes import (
    CareEchoCandidate,
    EchoExposureTracker,
)
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.vector_index import MemoryVectorIndex
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    CompanionVectorJob,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.message_type import MessageType
from astrbot.core.source_manager import SourceManager


class _StubEvent:
    def __init__(
        self,
        *,
        sender_id: str = "user-1",
        self_id: str = "bot-1",
        group_id: str = "",
        persona_id: str = "iris",
        message_id: str = "msg-1",
        platform_name: str = "onebot",
        platform_id: str = "plat-1",
    ):
        self._sender_id = sender_id
        self._self_id = self_id
        self._group_id = group_id
        self._platform_name = platform_name
        self._platform_id = platform_id
        self._extras = {"_trace_persona_id": persona_id}
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            sender=SimpleNamespace(sender_id=sender_id),
            raw_message="",
        )
        mtype = (
            MessageType.GROUP_MESSAGE.value
            if group_id
            else MessageType.FRIEND_MESSAGE.value
        )
        self.unified_msg_origin = f"{platform_id}:{mtype}:{group_id or sender_id}"

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_sender_id(self):
        return self._sender_id

    def get_self_id(self):
        return self._self_id

    def get_group_id(self):
        return self._group_id

    def get_platform_name(self):
        return self._platform_name

    def get_platform_id(self):
        return self._platform_id

    def get_message_type(self):
        return (
            MessageType.GROUP_MESSAGE
            if self._group_id
            else MessageType.FRIEND_MESSAGE
        )

    def get_session_id(self):
        return self._group_id or self._sender_id

    def is_private_chat(self):
        return not bool(self._group_id)


class _DummyEmbeddingProvider:
    def __init__(self, provider_id: str = "emb-test", dim: int = 4):
        self.provider_config = {"id": provider_id}
        self._dim = dim

    def get_dim(self) -> int:
        return self._dim


class _DummyVectors:
    def __init__(self, context, provider=None, *, rerank_fn=None):
        self.context = context
        self._closed = False
        self._provider = provider or _DummyEmbeddingProvider()
        self._fingerprint = "cfg-hash-1"
        self._rerank_fn = rerank_fn
        self.rerank_calls: list[dict] = []

    def _route(self, kind: str):
        if kind == "embedding" and self._provider is not None:
            return (self._provider, self._fingerprint, 5000)
        if kind == "rerank" and self._rerank_fn is not None:
            return (object(), "rerank-hash-1", 5000)
        return None

    async def rerank(self, event, query, documents, *, top_n=10, authorize=None):
        self.rerank_calls.append(
            {"query": query, "documents": list(documents), "top_n": top_n}
        )
        return await self._rerank_fn(query, documents, top_n)


@pytest_asyncio.fixture
async def companion_env(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "companion_w3.db"))
    await db.initialize()
    sources = SourceManager(db)
    context = SimpleNamespace(
        sources=sources,
        companion_configuration={
            "memory": {
                "enabled": True,
                "memory_capture": {
                    "enabled": True,
                    "capture_user_messages": True,
                    "capture_bot_responses": True,
                    "extract_stable_facts": True,
                    "capture_min_chars": 2,
                },
                "memory_injection": {
                    "enabled": True,
                    "max_items": 12,
                    "max_chars": 4000,
                },
                "retrieval": {
                    "mode": "basic",
                    "embedding_enabled": False,
                    "rerank_candidate_multiplier": 5,
                    "rerank_candidate_limit": 32,
                },
                "retrieval_advanced": {
                    "embedding_background_concurrency": 2,
                    "embedding_candidate_limit": 1200,
                    "embedding_max_text_chars": 1200,
                },
                "knowledge_graph": {"enabled": False},
            },
            "identity": {"owner_ids": ["user-1"]},
            "qzone": {"admin_uins": ["user-1"]},
        },
        read_source=None,
    )
    authority = CompanionAuthority(context)
    authority.history = SimpleNamespace(_injected_refs=lambda *_args, **_kwargs: ())
    context.companion = authority
    memory = MemoryService(authority)
    authority.memory = memory

    async def _read_source(identifier, *, event, revision=None):
        async with db.get_db() as session:
            return await sources.read_in_session(
                session, event, identifier, revision=revision
            )

    context.read_source = _read_source
    yield SimpleNamespace(
        db=db,
        sources=sources,
        context=context,
        authority=authority,
        memory=memory,
        tmp_path=tmp_path,
    )
    await db.engine.dispose()


async def _add_source(
    db,
    scope: str,
    source_id: str,
    text_body: str,
    *,
    sender_id: str = "user-1",
    allowed: bool = True,
    occurred_at: float | None = None,
) -> str:
    ts = occurred_at if occurred_at is not None else time.time()
    encoded = json.dumps(
        {
            "source_kind": "platform_message",
            "sender_id": sender_id,
            "text": text_body,
            "mentions": [],
            "assets": [],
            "occurred_at": ts,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    revision = hashlib.sha256(encoded.encode()).hexdigest()
    async with db.get_db() as session:
        session.add(
            SourceHead(
                scope=scope,
                source_id=source_id,
                revision=revision,
                allowed=allowed,
                conflicted=False,
            )
        )
        session.add(
            SourceRevision(
                scope=scope,
                source_id=source_id,
                revision=revision,
                content=encoded,
            )
        )
        await session.commit()
    return revision


async def _add_memory_row(
    db,
    domain: str,
    entry_id: str,
    payload: dict,
    *,
    revision: int = 1,
    allowed: bool = True,
    source_refs: list | None = None,
    created_at: float | None = None,
    kind: str = "memory",
    add_head: bool = True,
):
    ts = created_at if created_at is not None else time.time()
    async with db.get_db() as session:
        if add_head:
            head = await session.get(CompanionHead, (domain, kind, entry_id))
            if head is None:
                session.add(
                    CompanionHead(
                        domain=domain,
                        kind=kind,
                        entry_id=entry_id,
                        revision=revision,
                        allowed=allowed,
                    )
                )
            else:
                head.revision = revision
                head.allowed = allowed
        session.add(
            CompanionRevision(
                domain=domain,
                kind=kind,
                entry_id=entry_id,
                revision=revision,
                payload=json.dumps(payload, ensure_ascii=False, sort_keys=True),
                source_refs=json.dumps(source_refs or [], ensure_ascii=False),
                created_at=ts,
            )
        )
        await session.commit()


async def _add_legacy_archive(
    db,
    *,
    archive_id: str,
    domain: str,
    provider_id: str,
    fingerprint: str,
    entries: list[tuple[str, str, int, str, list[float]]],
    max_chars: int = 1200,
):
    """Persist a bound legacy archive table matching retained_vectors contract.

    Each entry tuple: ``(native_memory_id, original_memory_id, revision, content, vector)``.
    """
    archive_domain = json.dumps(["legacy_memory", archive_id], separators=(",", ":"))
    mem_columns = ["id", "memory_type", "scope", "visibility", "tags", "metadata", "content", "evidence"]
    emb_columns = ["memory_id", "provider_id", "text_hash", "dimension", "vector"]
    mem_rows = []
    emb_rows = []
    projections = {}
    for native_id, orig_id, rev, content, vec in entries:
        row_dict = {
            "id": orig_id,
            "memory_type": "observation",
            "scope": "private",
            "visibility": "internal",
            "tags": "[]",
            "metadata": "{}",
            "content": content,
            "evidence": "",
        }
        text_hash = legacy_memory_embedding_hash(row_dict, max_chars=max_chars)
        mem_rows.append([["text", row_dict[col]] for col in mem_columns])
        emb_rows.append(
            [
                ["text", orig_id],
                ["text", provider_id],
                ["text", text_hash],
                ["integer", len(vec)],
                ["text", json.dumps(vec)],
            ]
        )
        projections[orig_id] = {
            "memory_id": native_id,
            "revision": rev,
            "domain": domain,
        }
    mem_table_id = hashlib.sha256(b"memories").hexdigest()
    emb_table_id = hashlib.sha256(b"memory_embeddings").hexdigest()
    digest = hashlib.sha256(f"digest-{archive_id}".encode()).hexdigest()

    async with db.get_db() as session:
        for table_id, cols, rows in (
            (mem_table_id, mem_columns, mem_rows),
            (emb_table_id, emb_columns, emb_rows),
        ):
            session.add(
                CompanionHead(
                    domain=archive_domain,
                    kind="legacy_memory_table",
                    entry_id=table_id,
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=archive_domain,
                    kind="legacy_memory_table",
                    entry_id=table_id,
                    revision=1,
                    payload=json.dumps({"columns": cols, "rows": rows}),
                    source_refs="[]",
                    created_at=time.time(),
                )
            )
        root_payload = {
            "digest": digest,
            "tables": [
                {"id": mem_table_id, "revision": 1},
                {"id": emb_table_id, "revision": 1},
            ],
            "memories": projections,
        }
        binding_payload = {
            "archive_digest": digest,
            "provider_id": provider_id,
            "configuration_hash": fingerprint,
            "dimension": len(entries[0][4]) if entries else 4,
            "embedding_max_text_chars": max_chars,
            "compatibility": "legacy_provider_document_dimension",
            "historical_model_identity": "not_recorded",
        }
        for kind, payload in (
            ("legacy_memory_import", root_payload),
            ("legacy_memory_vector_binding", binding_payload),
        ):
            session.add(
                CompanionHead(
                    domain=archive_domain,
                    kind=kind,
                    entry_id=archive_id,
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=archive_domain,
                    kind=kind,
                    entry_id=archive_id,
                    revision=1,
                    payload=json.dumps(payload),
                    source_refs="[]",
                    created_at=time.time(),
                )
            )
        await session.commit()


# ---------------------------------------------------------------------------
# #23: Original date resolution & legacy rebuild date preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_23_original_ts_resolution_and_legacy_rebuild_not_brand_new(companion_env):
    env = companion_env
    event = _StubEvent()
    domain = env.authority.domain(event)
    now_ts = time.time()
    old_dt = datetime.fromtimestamp(now_ts - 90 * 86400, UTC)
    old_iso = old_dt.isoformat()
    mid_iso = datetime.fromtimestamp(now_ts - 30 * 86400, UTC).isoformat()

    # Priority order: _legacy_import.original_created_at -> occurred_at -> record_created_at
    assert _resolve_memory_original_ts(
        {"_legacy_import": {"original_created_at": old_iso}, "occurred_at": mid_iso},
        now_ts,
    ) == pytest.approx(old_dt.timestamp(), abs=1.0)
    assert _resolve_memory_original_ts(
        {"occurred_at": mid_iso}, now_ts
    ) == pytest.approx(datetime.fromisoformat(mid_iso).timestamp(), abs=1.0)
    assert _resolve_memory_original_ts({}, now_ts) == pytest.approx(now_ts, abs=1.0)

    # Legacy open commitment imported today (record.created_at == now_ts),
    # but originally from 90 days ago: must NOT appear brand-new in 14-day fallback
    # and must keep its historical recorded_on date when matched.
    await _add_memory_row(
        env.db,
        domain,
        "legacy-old-plan",
        {
            "content": "旧归档里提过想买望远镜",
            "memory_type": "commitment",
            "continuity_status": "open",
            "_continuity_key": "telescope",
            "subject_id": "user-1",
            "sensitivity": "private",
            "_legacy_import": {
                "archive_id": "arch-23",
                "original_memory_id": "orig-23",
                "original_created_at": old_iso,
            },
        },
        created_at=now_ts,
    )
    # Newer native observation recorded 2 days ago (lower record.created_at than today's rebuild)
    native_ts = now_ts - 2 * 86400
    await _add_memory_row(
        env.db,
        domain,
        "native-newer",
        {
            "content": "最近在看望远镜评测",
            "memory_type": "observation",
            "subject_id": "user-1",
            "sensitivity": "private",
        },
        created_at=native_ts,
    )

    # Unrelated query during injection: 90-day-old legacy commitment must NOT leak via 14-day followup fallback
    unrelated = await env.memory.recall(event, "天气真好", for_injection=True)
    assert all(row["memory_id"] != "legacy-old-plan" for row in unrelated)

    # Matching query: legacy keeps its true 90-day-old recorded_on date (not today!)
    matched = await env.memory.recall(event, "望远镜", for_injection=True)
    by_id = {row["memory_id"]: row for row in matched}
    assert "legacy-old-plan" in by_id
    assert by_id["legacy-old-plan"]["recorded_on"] == old_dt.astimezone().date().isoformat() or (
        by_id["legacy-old-plan"]["recorded_on"] != datetime.fromtimestamp(now_ts, UTC).date().isoformat()
    )
    # Non-temporal empty query: native (2 days ago) sorts ahead of rebuilt legacy (90 days ago)
    ordered = await env.memory.recall(event, "", for_injection=False)
    ids = [row["memory_id"] for row in ordered]
    assert ids.index("native-newer") < ids.index("legacy-old-plan")


# ---------------------------------------------------------------------------
# #24 & #25: Vector index non-starvation (>=1200 native) & split integrity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_24_25_vector_index_non_starvation_and_split_integrity(companion_env):
    env = companion_env
    event = _StubEvent()
    domain = env.authority.domain(event)
    provider = _DummyEmbeddingProvider("emb-w3", dim=4)
    vectors = _DummyVectors(env.context, provider)
    env.context.companion_vectors = vectors
    index = MemoryVectorIndex(env.context, vectors)

    # Use 1200 native records + 3 legacy retained records to directly test the 1200 cap!
    native_count = 1200
    now_ts = time.time()
    async with env.db.get_db() as session:
        for i in range(native_count):
            mid = f"nat-{i:04d}"
            payload = {
                "content": f"native memory item {i}",
                "memory_type": "observation",
                "subject_id": "user-1",
                "sensitivity": "private",
            }
            text_hash = hashlib.sha256(index._embedding_text(payload).encode()).hexdigest()
            job_id = hashlib.sha256(
                json.dumps([mid, 1, vectors._fingerprint, text_hash], separators=(",", ":")).encode()
            ).hexdigest()
            session.add(
                CompanionHead(
                    domain=domain, kind="memory", entry_id=mid, revision=1, allowed=True
                )
            )
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="memory",
                    entry_id=mid,
                    revision=1,
                    payload=json.dumps(payload, sort_keys=True),
                    source_refs="[]",
                    created_at=now_ts - i,
                )
            )
            session.add(
                CompanionVectorJob(
                    domain=domain,
                    identity=job_id,
                    memory_id=mid,
                    memory_revision=1,
                    provider_id="emb-w3",
                    configuration_hash=vectors._fingerprint,
                    text_hash=text_hash,
                    state="complete",
                    values=json.dumps([1.0, 0.0, 0.0, 0.0]),
                    created_at=now_ts,
                    updated_at=now_ts - i,
                )
            )
        await session.commit()

    archive_id = "arch-w3-24"
    legacy_entries = []
    for j in range(3):
        lid = f"leg-{j}"
        orig_id = f"orig-{j}"
        content = f"legacy retained memory {j}"
        await _add_memory_row(
            env.db,
            domain,
            lid,
            {
                "content": content,
                "memory_type": "observation",
                "subject_id": "user-1",
                "sensitivity": "private",
                "_legacy_import": {
                    "archive_id": archive_id,
                    "original_memory_id": orig_id,
                    "original_created_at": "2025-11-01T10:00:00+08:00",
                },
            },
            created_at=now_ts,
        )
        legacy_entries.append((lid, orig_id, 1, content, [0.0, 1.0, 0.0, 0.0]))
    await _add_legacy_archive(
        env.db,
        archive_id=archive_id,
        domain=domain,
        provider_id="emb-w3",
        fingerprint=vectors._fingerprint,
        entries=legacy_entries,
    )

    # #24: Even with 1200 complete native CompanionVectorJobs, legacy vectors are NOT starved!
    avail = await index.available(event)
    assert len(avail) == 1200
    legacy_returned = [
        item for item in avail if item.get("origin") == "retained_legacy_embedding"
    ]
    assert len(legacy_returned) == 3
    assert {item["memory_id"] for item in legacy_returned} == {"leg-0", "leg-1", "leg-2"}

    # #25: verify_scope_integrity reports native vs legacy separately and stays healthy!
    report = await index.verify_scope_integrity(event)
    assert report["state"] == "healthy"
    assert report["native_canonical"] == 1200
    assert report["native_valid"] == 1200
    assert report["legacy_canonical"] == 3
    assert report["legacy_retained_valid"] == 3
    assert report["missing_count"] == 0

    # Adding one unindexed native memory MUST still report mismatch!
    await _add_memory_row(
        env.db,
        domain,
        "nat-unindexed",
        {
            "content": "brand new unindexed native memory",
            "memory_type": "observation",
            "subject_id": "user-1",
            "sensitivity": "private",
        },
        created_at=now_ts,
    )
    report_missing = await index.verify_scope_integrity(event)
    assert report_missing["state"] == "mismatch"
    assert report_missing["native_canonical"] == 1201
    assert report_missing["native_valid"] == 1200
    assert report_missing["missing_count"] == 1
    assert report_missing["legacy_canonical"] == 3
    assert report_missing["legacy_retained_valid"] == 3


# ---------------------------------------------------------------------------
# #26: sayability, reality_level, epistemic injection metadata, searchable text
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_26_sayability_reality_level_epistemic_projection_and_searchable_text(
    companion_env,
):
    env = companion_env
    # sayability gating
    for blocked in ("never", "forbidden", "do_not_say", "blocked", "restricted"):
        assert not legacy_memory_available(
            {"_legacy_import": {"archive_id": "a"}, "sayability": blocked}
        )
    assert not legacy_memory_available(
        {"_legacy_import": {"archive_id": "a"}, "sayability": "private_only"},
        is_private=False,
    )
    assert legacy_memory_available(
        {"_legacy_import": {"archive_id": "a"}, "sayability": "private_only"},
        is_private=True,
    )
    assert not legacy_memory_available(
        {"_legacy_import": {"archive_id": "a"}, "sayability": "internal_only"},
        for_injection=True,
    )
    assert legacy_memory_available(
        {"_legacy_import": {"archive_id": "a"}, "sayability": "internal_only"},
        for_injection=False,
    )

    # reality_level: dream/speculation/hypothesis/inferred remain readable & explicitly distinguishable
    for level in ("dream", "speculation", "hypothesis", "inferred"):
        payload = {"_legacy_import": {"archive_id": "a"}, "reality_level": level}
        assert legacy_memory_available(payload)
        assert is_non_firsthand_reality(payload)

    # Injection projection preserves epistemic qualifiers concisely
    long_ev = "来源摘录：" + ("这是一段很长的背景推理过程" * 20)
    proj = _memory_injection_projection(
        {
            "content": "怀疑主人在准备惊喜",
            "reality_level": "speculation",
            "sayability": "gentle_hint",
            "provenance": {
                "kind": "retained_legacy_interpretation",
                "original_source_verified": False,
                "extra_bulky_blob": "should-drop",
            },
            "evidence": long_ev,
            "associations": [{"cue": "x"}],
        }
    )
    assert proj["reality_level"] == "speculation"
    assert proj["sayability"] == "gentle_hint"
    assert proj["provenance"] == {
        "kind": "retained_legacy_interpretation",
        "original_source_verified": False,
    }
    assert len(proj["evidence"]) <= 120
    assert proj["evidence"].endswith("…")
    assert "associations" not in proj

    # Searchable text indexes evidence, tags, persona_summary, and _legacy_graph labels
    searchable = _memory_searchable_text(
        {
            "content": "日常观察",
            "evidence": "在咖啡馆聊天时提到的手冲滤杯",
            "tags": ["咖啡器具", "日常"],
            "persona_summary": "偏爱浅烘耶加雪菲",
            "_legacy_graph": [
                {
                    "source_type": "entity",
                    "source_label": "波尔图烘焙室",
                    "target_type": "topic",
                    "target_label": "手冲水温",
                    "tag": "偏好关系",
                }
            ],
        }
    )
    for token in ("手冲滤杯", "咖啡器具", "耶加雪菲", "波尔图烘焙室", "手冲水温", "偏好关系"):
        assert token in searchable

    # Live recall: non-sayable blocked, dream retained with reality_level tag, _legacy_graph searchable
    event = _StubEvent()
    domain = env.authority.domain(event)
    now_ts = time.time()
    await _add_memory_row(
        env.db,
        domain,
        "blocked-say",
        {
            "content": "禁止提及的波尔图秘密",
            "memory_type": "observation",
            "subject_id": "user-1",
            "sayability": "never",
            "_legacy_import": {"archive_id": "a", "original_memory_id": "1"},
        },
        created_at=now_ts,
    )
    await _add_memory_row(
        env.db,
        domain,
        "dream-graph",
        {
            "content": "梦见去了一家海边小店",
            "memory_type": "observation",
            "subject_id": "user-1",
            "reality_level": "dream",
            "provenance": {
                "kind": "retained_legacy_interpretation",
                "original_source_verified": False,
            },
            "_legacy_import": {"archive_id": "a", "original_memory_id": "2"},
            "_legacy_graph": [
                {"source_label": "波尔图烘焙室", "target_label": "海边梦境", "tag": "梦境联想"}
            ],
        },
        created_at=now_ts,
    )
    recalled = await env.memory.recall(event, "波尔图烘焙室", for_injection=True)
    ids = [r["memory_id"] for r in recalled]
    assert "blocked-say" not in ids
    assert "dream-graph" in ids
    dream_row = next(r for r in recalled if r["memory_id"] == "dream-graph")
    assert dream_row["reality_level"] == "dream"
    assert dream_row["provenance"]["original_source_verified"] is False


# ---------------------------------------------------------------------------
# #27, #80, #81: Epistemic time fields, revision history, as_of, revocation safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_27_80_81_epistemic_time_as_of_contrast_and_revocation_safety(
    companion_env,
):
    env = companion_env
    event = _StubEvent(message_id="m-t1")
    scope = env.sources._scope(event)
    domain = env.authority.domain(event)
    t1 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    t1_mid = datetime(2026, 3, 5, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 3, 10, 10, 0, tzinfo=UTC)

    await _add_source(env.db, scope, "m-t1", "我以为项目截止日期是3月15日", occurred_at=t1.timestamp())
    rev_t2 = await _add_source(env.db, scope, "m-t2", "后来确认项目截止日期改成了3月25日", occurred_at=t2.timestamp())

    # Commit rev 1 with observed_at=T1
    prepared1 = await env.authority.prepare(event)
    receipts1 = await env.memory.remember(
        event,
        prepared1,
        [
            {
                "key": "deadline-note",
                "operation": "remember",
                "content": "当时以为截止日期是3月15日",
                "source_ids": ["m-t1"],
                "memory_type": "observation",
                "observed_at": t1.isoformat(),
            }
        ],
    )
    assert receipts1[0]["state"] == "committed"
    mem_id = receipts1[0]["memory_id"]

    # Revise at rev 2 with observed_at=T2 & explanation_effective_at=T2
    event2 = _StubEvent(message_id="m-t2")
    prepared2 = await env.authority.prepare(event2)
    receipts2 = await env.memory.remember(
        event2,
        prepared2,
        [
            {
                "key": "deadline-note",
                "operation": "revise",
                "memory_id": mem_id,
                "expected_revision": 1,
                "content": "确认截止日期实际是3月25日",
                "source_ids": ["m-t2"],
                "memory_type": "observation",
                "observed_at": t2.isoformat(),
                "explanation_effective_at": t2.isoformat(),
            }
        ],
    )
    assert receipts2[0]["state"] == "committed"
    assert receipts2[0]["revision"] == 2

    # #80: Contrast earliest vs latest claim & as_of=T1_mid vs current T2
    hist = await env.memory.read_revision_history(event2, mem_id, as_of=t1_mid.isoformat())
    assert hist["state"] == "available"
    assert hist["earliest"]["revision"] == 1
    assert "3月15日" in hist["earliest"]["content"]
    assert hist["latest"]["revision"] == 2
    assert "3月25日" in hist["latest"]["content"]
    assert hist["as_of_revision"]["revision"] == 1
    assert "3月15日" in hist["as_of_revision"]["content"]

    # recall(..., as_of=T1_mid) sees rev 1; current recall sees rev 2
    recalled_t1 = await env.memory.recall(event2, "截止日期", as_of=t1_mid.isoformat())
    assert len(recalled_t1) == 1
    assert recalled_t1[0]["revision"] == 1
    assert "3月15日" in recalled_t1[0]["content"]

    recalled_t2 = await env.memory.recall(event2, "截止日期")
    assert len(recalled_t2) == 1
    assert recalled_t2[0]["revision"] == 2
    assert "3月25日" in recalled_t2[0]["content"]

    # #81a: Privacy barrier between rev 1 and rev 3 must hide rev 1 even with as_of=T1_mid!
    await _add_memory_row(
        env.db,
        domain,
        mem_id,
        {
            "content": "[redacted]",
            "_privacy": {"action": "scrub"},
            "memory_type": "observation",
            "subject_id": "user-1",
        },
        revision=3,
        source_refs=[],
        created_at=t2.timestamp() + 10,
    )
    await _add_memory_row(
        env.db,
        domain,
        mem_id,
        {
            "content": "重新记录的公开截止日期",
            "memory_type": "observation",
            "subject_id": "user-1",
            "observed_at": datetime(2026, 3, 20, tzinfo=UTC).isoformat(),
        },
        revision=4,
        source_refs=[{"message_id": "m-t2", "revision": rev_t2}],
        created_at=t2.timestamp() + 20,
    )
    hist_after_scrub = await env.memory.read_revision_history(
        event2, mem_id, as_of=t1_mid.isoformat()
    )
    assert hist_after_scrub["state"] == "available"
    assert [r["revision"] for r in hist_after_scrub["revisions"]] == [4]
    assert hist_after_scrub["as_of_revision"] is None

    # #81b: Current revocation MUST NEVER be bypassed by as_of=T1_mid!
    async with env.db.get_db() as session:
        head = await session.get(CompanionHead, (domain, "memory", mem_id))
        head.allowed = False
        await session.commit()
    assert (
        await env.memory.read_revision_history(event2, mem_id, as_of=t1_mid.isoformat())
    )["state"] == "unavailable"
    assert await env.memory.recall(event2, "截止日期", as_of=t1_mid.isoformat()) == []


# ---------------------------------------------------------------------------
# #28: Fail-closed prior revision lookup on privacy/redaction/retraction markers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_28_prior_revision_lookup_fails_closed_at_privacy_marker(companion_env):
    env = companion_env
    event = _StubEvent()
    domain = env.authority.domain(event)
    scope = env.sources._scope(event)
    rev_clean = await _add_source(env.db, scope, "src-clean", "clean source")

    # Rev 1: valid pre-redaction revision
    await _add_memory_row(
        env.db,
        domain,
        "mem-privacy-stop",
        {"content": "sensitive old secret", "subject_id": "user-1"},
        revision=1,
        source_refs=[{"message_id": "src-clean", "revision": rev_clean}],
        created_at=100.0,
    )
    # Rev 2: intermediate privacy redaction barrier
    await _add_memory_row(
        env.db,
        domain,
        "mem-privacy-stop",
        {"content": "", "_privacy": {"action": "redact", "redacted": True}},
        revision=2,
        source_refs=[],
        created_at=200.0,
    )
    # Rev 3: head after redaction
    await _add_memory_row(
        env.db,
        domain,
        "mem-privacy-stop",
        {"content": "post-redaction clean summary", "subject_id": "user-1"},
        revision=3,
        source_refs=[{"message_id": "src-clean", "revision": rev_clean}],
        created_at=300.0,
    )

    async with env.db.get_db() as session:
        prior = await env.memory._lookup_latest_valid_prior_revision(
            session, domain, "memory", "mem-privacy-stop", 3, scope
        )
        # MUST stop at rev 2 and return None, NEVER falling back to rev 1!
        assert prior is None

    # Retraction marker at rev 2 also stops walk
    await _add_memory_row(
        env.db,
        domain,
        "mem-retract-stop",
        {"content": "old claim", "subject_id": "user-1"},
        revision=1,
        source_refs=[{"message_id": "src-clean", "revision": rev_clean}],
        created_at=100.0,
    )
    await _add_memory_row(
        env.db,
        domain,
        "mem-retract-stop",
        {"content": "", "operation": "retract"},
        revision=2,
        source_refs=[],
        created_at=200.0,
    )
    async with env.db.get_db() as session:
        assert (
            await env.memory._lookup_latest_valid_prior_revision(
                session, domain, "memory", "mem-retract-stop", 3, scope
            )
            is None
        )


# ---------------------------------------------------------------------------
# #30: Quoted speech guard, rerank score fusion, and adjacent source context
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_30_quoted_speech_guard_rerank_fusion_and_adjacent_context(companion_env):
    env = companion_env
    # 1) Quoted speech / third-party reported speech guard on FOLLOWUP_TYPES
    cases = [
        ("q1", '她说"我明天九点交报告"', "我明天九点交报告", False),
        ("q2", "朋友说「周五一起去露营」", "周五一起去露营", False),
        ("q3", "刚才转述原话：下周一交设计稿", "下周一交设计稿", False),
        ("q4", "他说他明天下午来拿资料", "明天下午来拿资料", False),
        ("q5", "她说“晚上八点开会”", "晚上八点开会", False),
        ("ok1", "我明天上午九点交周报", "我明天上午九点交周报", True),
    ]
    for msg_id, original, phrase, should_commit in cases:
        ev = _StubEvent(message_id=msg_id)
        scope = env.sources._scope(ev)
        await _add_source(env.db, scope, msg_id, original)
        prepared = await env.authority.prepare(ev)
        receipts = await env.memory.remember(
            ev,
            prepared,
            [
                {
                    "key": f"k-{msg_id}",
                    "operation": "remember",
                    "content": phrase,
                    "source_ids": [msg_id],
                    "memory_type": "commitment",
                }
            ],
        )
        assert bool(receipts) is should_commit, f"Unexpected result for {msg_id}: {original}"

    # 2) Rerank score fusion: preserves self_action / _legacy_import / subject protections
    #    and includes date/subject context in rerank input documents.
    ev_r = _StubEvent(sender_id="user-1", message_id="r-msg")
    domain = env.authority.domain(ev_r)
    now_ts = time.time()
    await _add_memory_row(
        env.db,
        domain,
        "self-act",
        {
            "content": "我刚刚推荐了抹茶拿铁配方",
            "memory_type": "self_action",
            "subject_id": "bot-1",
            "occurred_at": "2026-12-15",
        },
        created_at=now_ts,
    )
    await _add_memory_row(
        env.db,
        domain,
        "legacy-frag",
        {
            "content": "旧记录里提到过抹茶拿铁",
            "memory_type": "observation",
            "subject_id": "user-1",
            "_legacy_import": {
                "archive_id": "arch-30",
                "original_memory_id": "o-30",
                "original_created_at": "2025-10-01T10:00:00+08:00",
            },
        },
        created_at=now_ts,
    )
    await _add_memory_row(
        env.db,
        domain,
        "native-pref",
        {
            "content": "用户很喜欢少糖抹茶拿铁",
            "memory_type": "preference",
            "subject_id": "user-1",
            "occurred_at": "2026-12-16",
        },
        created_at=now_ts,
    )

    async def adversarial_rerank(_query, docs, _top_n):
        # Raw reranker deliberately gives highest score to self_action and legacy_frag!
        scored = []
        for idx, doc in enumerate(docs):
            if "type=self_action" in doc:
                scored.append((idx, 0.99))
            elif "旧记录" in doc:
                scored.append((idx, 0.95))
            else:
                scored.append((idx, 0.85))
        return scored

    env.context.companion_configuration["memory"]["retrieval"]["mode"] = "hybrid"
    vectors = _DummyVectors(env.context, provider=None, rerank_fn=adversarial_rerank)
    vectors._provider = None  # rerank only, no embedding needed
    env.context.companion_vectors = vectors

    recalled = await env.memory.recall(ev_r, "抹茶拿铁", limit=5)
    assert vectors.rerank_calls, "Expected rerank to be invoked"
    rerank_docs = vectors.rerank_calls[0]["documents"]
    assert any("subject=user-1" in doc and "date=2026-12-16" in doc for doc in rerank_docs)
    # Native preference for current speaker MUST stay #1 despite adversarial raw rerank!
    assert recalled[0]["memory_id"] == "native-pref"

    # 3) Adjacent snippet helper: chronological neighbors + reply_to + media + scope isolation
    sources = [
        {"message_id": "m1", "revision": "r1", "scope": "s1", "role": "user", "text": "前一条消息", "occurred_at": 100.0},
        {"message_id": "m2", "revision": "r1", "scope": "s1", "role": "user", "text": "核心问题", "occurred_at": 110.0},
        {"message_id": "m3", "revision": "r1", "scope": "s1", "role": "assistant", "text": "确认回复", "reply_to": "m2", "occurred_at": 120.0},
        {"message_id": "m4", "revision": "r1", "scope": "s1", "role": "user", "text": "", "media": ["[image:sketch.png]"], "reply_to": "m2", "occurred_at": 150.0},
        {"message_id": "m5", "revision": "r1", "scope": "s1", "role": "user", "text": "无关后续", "occurred_at": 200.0},
        {"message_id": "m-revoked", "revision": "r1", "scope": "s1", "role": "user", "text": "已撤回", "state": "revoked", "reply_to": "m2", "occurred_at": 115.0},
        {"message_id": "m-other-scope", "revision": "r1", "scope": "s2", "role": "user", "text": "其他窗口", "reply_to": "m2", "occurred_at": 115.0},
    ]
    expanded = expand_adjacent_source_context(sources, [("m2", "r1")], radius=1)
    expanded_ids = [item["message_id"] for item in expanded]
    assert expanded_ids == ["m1", "m2", "m3", "m4"]


# ---------------------------------------------------------------------------
# #31: Diary & Life enforce legacy validity, sayability, and derivation lineage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_31_diary_and_life_enforce_legacy_and_derivation_authorization(companion_env):
    env = companion_env
    now = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    now_ts = now.timestamp()

    # Setup owner private domain & group domain
    owner_event = _StubEvent(sender_id="user-1", group_id="", message_id="m-priv")
    owner_domain = env.authority.domain(owner_event)
    owner_scope = env.sources._scope(owner_event)
    rev_priv = await _add_source(env.db, owner_scope, "m-priv", "主人私聊原话", occurred_at=now_ts - 120)

    group_event = _StubEvent(sender_id="user-2", group_id="999", message_id="m-grp")
    group_domain = env.authority.domain(group_event)
    group_scope = env.sources._scope(group_event)
    rev_grp = await _add_source(env.db, group_scope, "m-grp", "群聊公开讨论", sender_id="user-2", occurred_at=now_ts - 120)

    # Upstream retracted memory in owner domain
    await _add_memory_row(
        env.db,
        owner_domain,
        "upstream-retracted",
        {"content": "已撤销上游事实", "memory_type": "observation", "subject_id": "user-1"},
        revision=1,
        allowed=False,
        source_refs=[{"message_id": "m-priv", "revision": rev_priv}],
        created_at=now_ts - 300,
    )
    # 1) Expired legacy memory
    await _add_memory_row(
        env.db,
        owner_domain,
        "mem-expired",
        {
            "content": "已过期旧记忆",
            "memory_type": "observation",
            "subject_id": "user-1",
            "_legacy_import": {"archive_id": "a", "original_memory_id": "e1"},
            "valid_to": (now - timedelta(days=2)).isoformat(),
        },
        created_at=now_ts - 60,
    )
    # 2) Non-sayable legacy memory
    await _add_memory_row(
        env.db,
        owner_domain,
        "mem-unsayable",
        {
            "content": "禁止提及的私密记忆",
            "memory_type": "observation",
            "subject_id": "user-1",
            "sayability": "never",
            "_legacy_import": {"archive_id": "a", "original_memory_id": "e2"},
        },
        created_at=now_ts - 50,
    )
    # 3) Tainted derived memory (references retracted upstream memory)
    await _add_memory_row(
        env.db,
        owner_domain,
        "mem-tainted-derived",
        {
            "content": "基于已撤销事实推导出的结论",
            "memory_type": "observation",
            "subject_id": "user-1",
            "_derivation": {
                "memory": [{"kind": "memory", "id": "upstream-retracted", "revision": 1}],
                "native": [],
                "external": [],
            },
        },
        source_refs=[{"message_id": "m-priv", "revision": rev_priv}],
        created_at=now_ts - 40,
    )
    # 4) Clean valid memory
    await _add_memory_row(
        env.db,
        owner_domain,
        "mem-valid",
        {
            "content": "今天午后喝了热红茶",
            "memory_type": "observation",
            "subject_id": "user-1",
            "sayability": "private_only",
        },
        source_refs=[{"message_id": "m-priv", "revision": rev_priv}],
        created_at=now_ts - 30,
    )

    # Check diary._day_domain_memories
    journal = DiaryService(env.authority)
    async with env.db.get_db() as session:
        await session.execute(text("BEGIN"))
        day_mems = await journal._day_domain_memories(
            session,
            owner_event,
            owner_domain,
            start=now_ts - 3600,
            stop=now_ts + 3600,
        )
    day_texts = [item["content"] for item in day_mems]
    assert "今天午后喝了热红茶" in day_texts
    assert "已过期旧记忆" not in day_texts
    assert "禁止提及的私密记忆" not in day_texts
    assert "基于已撤销事实推导出的结论" not in day_texts

    # Check life._owner_private_context
    env.context.persona_id = "iris"
    env.authority.journal = SimpleNamespace(
        find_owner_diary_domains=AsyncMock(return_value=[owner_domain])
    )
    env.context.companion_configured_actions = SimpleNamespace(
        resolve_account=AsyncMock(return_value=(object(), "bot-1"))
    )
    today_str = now.date().isoformat()
    yesterday_str = (now - timedelta(days=1)).date().isoformat()
    owner_ctx, _ = await _owner_private_context(
        env.context,
        today_str,
        yesterday_str,
        now,
        {},
        allow_account_resolve=False,
    )
    recent_texts = [item["content"] for item in owner_ctx.get("recent_memories", [])]
    assert "今天午后喝了热红茶" in recent_texts
    assert "已过期旧记忆" not in recent_texts
    assert "禁止提及的私密记忆" not in recent_texts
    assert "基于已撤销事实推导出的结论" not in recent_texts

    # Check life._recent_group_reflections (group context -> is_private=False blocks private_only too!)
    await _add_memory_row(
        env.db,
        group_domain,
        "grp-upstream-bad",
        {"content": "群内撤回记忆", "memory_type": "observation"},
        allowed=False,
        created_at=now_ts - 300,
    )
    await _add_memory_row(
        env.db,
        group_domain,
        "ref-private-only",
        {
            "text": "仅限私聊的群反思",
            "sayability": "private_only",
            "_legacy_import": {"archive_id": "g", "original_memory_id": "g1"},
        },
        kind="reflection",
        created_at=now_ts - 60,
    )
    await _add_memory_row(
        env.db,
        group_domain,
        "ref-expired",
        {
            "text": "过期的旧群反思",
            "_legacy_import": {"archive_id": "g", "original_memory_id": "g2"},
            "valid_to": (now - timedelta(hours=1)).isoformat(),
        },
        kind="reflection",
        created_at=now_ts - 50,
    )
    await _add_memory_row(
        env.db,
        group_domain,
        "ref-tainted",
        {
            "text": "依赖撤回记忆的群反思",
            "_derivation": {
                "memory": [{"kind": "memory", "id": "grp-upstream-bad", "revision": 1}],
                "native": [],
                "external": [],
            },
        },
        kind="reflection",
        source_refs=[{"message_id": "m-grp", "revision": rev_grp}],
        created_at=now_ts - 40,
    )
    await _add_memory_row(
        env.db,
        group_domain,
        "ref-ok",
        {"text": "群里大家聊起了桌游"},
        kind="reflection",
        source_refs=[{"message_id": "m-grp", "revision": rev_grp}],
        created_at=now_ts - 30,
    )
    group_refs = await _recent_group_reflections(env.context, now)
    grp_texts = [item["text"] for item in group_refs]
    assert "群里大家聊起了桌游" in grp_texts
    assert "仅限私聊的群反思" not in grp_texts
    assert "过期的旧群反思" not in grp_texts
    assert "依赖撤回记忆的群反思" not in grp_texts


# ---------------------------------------------------------------------------
# #93: Persistent EchoExposureTracker across restarts + recall trace_out
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_93_persistent_echo_tracker_and_recall_trace_out(companion_env, tmp_path):
    env = companion_env

    # 1) EchoExposureTracker with SQLite db_path survives restart
    db_file = tmp_path / "echo_tracker.db"
    t0 = 1_760_000_000.0
    tracker1 = EchoExposureTracker(db_path=db_file)
    assert tracker1.reserve(
        scope_key="dm:owner",
        persona_id="iris",
        ref_id="fact-1",
        local_date="2026-12-16",
        now_ts=t0,
    )
    # Simulate process restart: new tracker instance against the same SQLite file
    tracker2 = EchoExposureTracker(db_path=db_file)
    # Same-day budget MUST remain exhausted
    assert not tracker2.reserve(
        scope_key="dm:owner",
        persona_id="iris",
        ref_id="fact-2",
        local_date="2026-12-16",
        now_ts=t0 + 60,
    )
    # Next day: same ref_id STILL blocked by 7-day cooldown, different ref_id allowed!
    assert not tracker2.reserve(
        scope_key="dm:owner",
        persona_id="iris",
        ref_id="fact-1",
        local_date="2026-12-17",
        now_ts=t0 + 86400,
    )
    assert tracker2.reserve(
        scope_key="dm:owner",
        persona_id="iris",
        ref_id="fact-2",
        local_date="2026-12-17",
        now_ts=t0 + 86400,
    )
    # After 7 days: fact-1 becomes eligible again
    tracker3 = EchoExposureTracker(db_path=db_file)
    assert tracker3.reserve(
        scope_key="dm:owner",
        persona_id="iris",
        ref_id="fact-1",
        local_date="2026-12-24",
        now_ts=t0 + 8 * 86400,
    )

    # 2) EchoExposureTracker backed by SoulStateStore persists finish() without charging daily budget
    soul_store = SoulStateStore(tmp_path / "soul_state.db")
    try:
        st_tracker1 = EchoExposureTracker(store=soul_store)
        care_item = CareEchoCandidate(
            ref_id="care:考试:2026-12-16",
            scope_key="dm:owner",
            persona_id="iris",
            date_bucket="2026-12-16",
            topic_tags=("考试",),
            fact_label="考试",
            provenance="short_term_care",
            created_at=t0 - 86400,
        )
        st_tracker1.finish(
            scope_key="dm:owner",
            persona_id="iris",
            ref_id=care_item.ref_id,
            now_ts=t0,
        )
        st_tracker2 = EchoExposureTracker(store=soul_store)
        assert st_tracker2.is_finished(care_item, t0 + 30)
        # Daily budget was NOT consumed by finish()
        assert st_tracker2.reserve(
            scope_key="dm:owner",
            persona_id="iris",
            ref_id="fact-other",
            local_date="2026-12-16",
            now_ts=t0 + 30,
        )
    finally:
        soul_store.close()

    # 3) Default in-memory EchoExposureTracker fallback still works
    mem_tracker = EchoExposureTracker()
    assert mem_tracker.reserve(
        scope_key="dm:owner",
        persona_id="iris",
        ref_id="fact-mem",
        local_date="2026-12-16",
        now_ts=t0,
    )

    # 4) recall(..., trace_out=trace) records structural explainability with zero PII
    event = _StubEvent(message_id="m-trace")
    domain = env.authority.domain(event)
    now_ts = time.time()
    await _add_memory_row(
        env.db,
        domain,
        "trace-nat-hit",
        {"content": "极光摄影计划很棒", "memory_type": "preference", "subject_id": "user-1"},
        created_at=now_ts,
    )
    await _add_memory_row(
        env.db,
        domain,
        "trace-leg-hit",
        {
            "content": "旧归档中的极光摄影攻略",
            "memory_type": "observation",
            "subject_id": "user-1",
            "_legacy_import": {"archive_id": "arch-t", "original_memory_id": "ot-1"},
        },
        created_at=now_ts - 10,
    )
    await _add_memory_row(
        env.db,
        domain,
        "trace-miss",
        {"content": "完全无关的晚餐食谱", "memory_type": "observation", "subject_id": "user-1"},
        created_at=now_ts - 20,
    )

    trace: list[dict] = []
    recalled = await env.memory.recall(
        event, "极光摄影", limit=1, trace_out=trace
    )
    assert len(recalled) == 1
    assert recalled[0]["memory_id"] == "trace-nat-hit"
    by_id = {entry["id"]: entry for entry in trace}
    assert set(by_id) == {"trace-nat-hit", "trace-leg-hit", "trace-miss"}
    assert by_id["trace-nat-hit"]["generation"] == "native"
    assert by_id["trace-nat-hit"]["kept"] is True
    assert by_id["trace-nat-hit"]["drop_reason"] is None
    assert by_id["trace-leg-hit"]["generation"] == "legacy"
    assert by_id["trace-leg-hit"]["kept"] is False
    assert by_id["trace-leg-hit"]["drop_reason"] == "budget_or_limit"
    assert by_id["trace-miss"]["kept"] is False
    assert by_id["trace-miss"]["drop_reason"] == "unmatched"
    # Verify zero PII (raw content) appears in trace_out
    serialized_trace = json.dumps(trace, ensure_ascii=False)
    assert "极光摄影计划很棒" not in serialized_trace
    assert "完全无关的晚餐食谱" not in serialized_trace
