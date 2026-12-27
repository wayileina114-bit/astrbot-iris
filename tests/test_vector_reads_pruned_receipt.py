"""Regression tests for pruned numeric_embedding receipts in vector_reads.py."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.vector_reads import (
    CompanionVectorReads,
    NumericPreparationPermissionChanged,
    QueryVector,
)
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.db.sqlite import SQLiteDatabase

SCOPE = '["onebot","bot","42","cat","FriendMessage","123"]'
DOMAIN = SCOPE
ACCOUNT = '["onebot","bot","42"]'
SIGNATURE = "cfg-siliconflow-test"
QUERY = "remember the starry puzzle"


def _make_logical(current_id="msg-1", current_rev="rev-1"):
    return hashlib.sha256(
        json.dumps(
            ["embedding", SCOPE, current_id, current_rev, QUERY, (), None],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def _make_request(logical):
    return {
        "kind": "source_numeric_preparation_v2",
        "operation": "embedding",
        "identity": logical,
        "configuration": SIGNATURE,
    }


def _make_v1_request(current_id="msg-1", current_rev="rev-1"):
    return {
        "kind": "source_numeric_preparation_v1",
        "operation": "embedding",
        "identity": hashlib.sha256(
            json.dumps(
                [
                    "embedding",
                    SCOPE,
                    current_id,
                    [[current_id, current_rev]],
                    QUERY,
                    (),
                    None,
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest(),
        "configuration": SIGNATURE,
    }


def _make_fingerprint(request):
    encoded = json.dumps(
        request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _make_event():
    extras = {}
    return SimpleNamespace(
        unified_msg_origin="onebot:FriendMessage:123",
        get_extra=lambda key, default=None: extras.get(key, default),
        set_extra=lambda key, value: extras.__setitem__(key, value),
    )


def _make_prepared(current_id="msg-1", current_rev="rev-1"):
    return SimpleNamespace(
        current_id=current_id,
        sources=(SimpleNamespace(message_id=current_id, revision=current_rev),),
    )


def _make_provider(dim=4):
    return SimpleNamespace(
        provider_config={"id": "sf-embed-test"},
        get_dim=lambda: dim,
    )


@pytest_asyncio.fixture
async def setup_reads(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "vector_reads_pruned.db"))
    await database.initialize()

    @asynccontextmanager
    async def feedback_tx(*_args, **_kwargs):
        async with database.get_db() as session:
            yield session, []

    authority = SimpleNamespace(
        database=database,
        domain=lambda _event: DOMAIN,
        sources=SimpleNamespace(_scope=lambda _event: SCOPE),
        _feedback_transaction=feedback_tx,
    )
    context = SimpleNamespace(companion=authority)
    actions = HostActions(authority)
    reads = CompanionVectorReads(context)
    context.companion_actions = actions
    context.companion_vectors = reads

    yield database, actions, reads
    await database.engine.dispose()


async def _insert_job(
    database,
    *,
    job_id,
    namespace="numeric_embedding",
    request,
    receipt,
    state="acknowledged",
    created_at=100.0,
):
    fp = _make_fingerprint(request)
    async with database.get_db() as session:
        session.add(
            ExternalActionJob(
                job_id=job_id,
                account=ACCOUNT,
                namespace=namespace,
                domain=DOMAIN,
                fingerprint=fp,
                source_refs=json.dumps([["msg-1", "rev-1"]]),
                request=json.dumps(request, ensure_ascii=False, sort_keys=True),
                claim_token="",
                state=state,
                receipt=json.dumps(receipt, ensure_ascii=False),
                created_at=created_at,
                updated_at=created_at,
            )
        )
        await session.commit()
    return request, fp


@pytest.mark.asyncio
async def test_pruned_receipt_is_skipped_and_recomputed_safely(setup_reads):
    database, actions, reads = setup_reads
    await _insert_job(
        database,
        job_id="job-pruned-1",
        request=_make_request(_make_logical()),
        receipt={
            "state": "acknowledged",
            "pruned": True,
            "dim": 4,
            "pruned_at": "2026-12-25T12:00:00+00:00",
        },
    )

    provider = _make_provider(dim=4)
    route = (provider, SIGNATURE, 5.0)
    recomputed = QueryVector("sf-embed-test", SIGNATURE, (0.25, 0.5, 0.75, 1.0))
    compute = AsyncMock(return_value=recomputed)
    actions_run = AsyncMock(side_effect=AssertionError("should not invoke actions.run"))
    actions.run = actions_run

    result = await reads._prepared_perform(
        _make_event(),
        "embedding",
        route,
        QUERY,
        compute=compute,
        authorize=AsyncMock(return_value=True),
        consumer_current=lambda: True,
        consumer_waiting=lambda: True,
        route_reader=lambda: route,
        prepared=_make_prepared(),
    )

    assert result == recomputed
    assert compute.await_count == 1
    assert actions_run.await_count == 0


@pytest.mark.asyncio
async def test_same_fingerprint_replay_returning_pruned_receipt_fails_safe(setup_reads):
    """If candidate lookup misses (e.g. race) and actions.run replays a pruned receipt, recompute instead of raising."""
    _database, actions, reads = setup_reads
    provider = _make_provider(dim=4)
    route = (provider, SIGNATURE, 5.0)
    recomputed = QueryVector("sf-embed-test", SIGNATURE, (0.1, 0.2, 0.3, 0.4))
    compute = AsyncMock(return_value=recomputed)
    actions.run = AsyncMock(
        return_value={
            "state": "acknowledged",
            "pruned": True,
            "dim": 4,
            "pruned_at": "2026-12-25T12:00:00+00:00",
        }
    )

    result = await reads._prepared_perform(
        _make_event(),
        "embedding",
        route,
        QUERY,
        compute=compute,
        authorize=AsyncMock(return_value=True),
        consumer_current=lambda: True,
        consumer_waiting=lambda: True,
        route_reader=lambda: route,
        prepared=_make_prepared(),
    )

    assert result == recomputed
    assert actions.run.await_count == 1
    assert compute.await_count == 1


@pytest.mark.asyncio
async def test_unpruned_acknowledged_receipt_still_hits_cache_without_recompute(
    setup_reads,
):
    database, actions, reads = setup_reads
    cached_values = [0.5, 0.25, 0.125, 0.0625]
    await _insert_job(
        database,
        job_id="job-live-1",
        request=_make_request(_make_logical()),
        receipt={"state": "acknowledged", "values": cached_values},
    )

    provider = _make_provider(dim=4)
    route = (provider, SIGNATURE, 5.0)
    compute = AsyncMock(side_effect=AssertionError("cache hit must not recompute"))
    actions.run = AsyncMock(side_effect=AssertionError("cache hit must not call run"))

    result = await reads._prepared_perform(
        _make_event(),
        "embedding",
        route,
        QUERY,
        compute=compute,
        authorize=AsyncMock(return_value=True),
        consumer_current=lambda: True,
        consumer_waiting=lambda: True,
        route_reader=lambda: route,
        prepared=_make_prepared(),
    )

    assert result == QueryVector("sf-embed-test", SIGNATURE, tuple(cached_values))
    assert compute.await_count == 0
    assert actions.run.await_count == 0


@pytest.mark.asyncio
async def test_pruned_receipt_respects_permission_denial(setup_reads):
    """Pruned receipt recomputation must fail closed when authorization is denied."""
    database, _actions, reads = setup_reads
    await _insert_job(
        database,
        job_id="job-pruned-deny",
        request=_make_request(_make_logical()),
        receipt={
            "state": "acknowledged",
            "pruned": True,
            "dim": 4,
            "pruned_at": "2026-12-25T12:00:00+00:00",
        },
    )
    provider = _make_provider(dim=4)
    route = (provider, SIGNATURE, 5.0)
    compute = AsyncMock(side_effect=AssertionError("denied call must not compute"))

    with pytest.raises(NumericPreparationPermissionChanged):
        await reads._prepared_perform(
            _make_event(),
            "embedding",
            route,
            QUERY,
            compute=compute,
            authorize=AsyncMock(return_value=False),
            consumer_current=lambda: True,
            consumer_waiting=lambda: True,
            route_reader=lambda: route,
            prepared=_make_prepared(),
        )

    assert compute.await_count == 0


@pytest.mark.asyncio
async def test_pruned_replay_checks_unresolved_submission_enum(setup_reads):
    """ActionAuthorizationDenied Enum is truthy; `auth is not True` must block recompute."""
    database, actions, reads = setup_reads
    await _insert_job(
        database,
        job_id="job-unresolved-1",
        request=_make_v1_request(),
        receipt={"state": "unknown"},
        state="unknown",
        created_at=90.0,
    )

    provider = _make_provider(dim=4)
    route = (provider, SIGNATURE, 5.0)
    compute = AsyncMock(side_effect=AssertionError("unresolved must block compute"))
    actions.run = AsyncMock(
        return_value={"state": "acknowledged", "pruned": True, "dim": 4}
    )

    with pytest.raises(NumericPreparationPermissionChanged, match="unresolved"):
        await reads._prepared_perform(
            _make_event(),
            "embedding",
            route,
            QUERY,
            compute=compute,
            authorize=AsyncMock(return_value=True),
            consumer_current=lambda: True,
            consumer_waiting=lambda: True,
            route_reader=lambda: route,
            prepared=_make_prepared(),
        )

    assert compute.await_count == 0


@pytest.mark.asyncio
async def test_pruned_candidate_plus_unresolved_unknown_blocks_recompute(setup_reads):
    """P1 regression: finding a pruned acknowledged row must still clear `previous` so UNRESOLVED_SUBMISSION runs."""
    database, actions, reads = setup_reads
    await _insert_job(
        database,
        job_id="job-pruned-p1",
        request=_make_request(_make_logical()),
        receipt={
            "state": "acknowledged",
            "pruned": True,
            "dim": 4,
            "pruned_at": "2026-12-25T12:00:00+00:00",
        },
        created_at=100.0,
    )
    await _insert_job(
        database,
        job_id="job-unresolved-p1",
        request=_make_v1_request(),
        receipt={"state": "unknown"},
        state="unknown",
        created_at=90.0,
    )

    provider = _make_provider(dim=4)
    route = (provider, SIGNATURE, 5.0)
    compute = AsyncMock(side_effect=AssertionError("unresolved must block compute"))
    actions.run = AsyncMock(side_effect=AssertionError("must not invoke actions.run"))

    with pytest.raises(NumericPreparationPermissionChanged, match="unresolved"):
        await reads._prepared_perform(
            _make_event(),
            "embedding",
            route,
            QUERY,
            compute=compute,
            authorize=AsyncMock(return_value=True),
            consumer_current=lambda: True,
            consumer_waiting=lambda: True,
            route_reader=lambda: route,
            prepared=_make_prepared(),
        )

    assert compute.await_count == 0
    assert actions.run.await_count == 0


@pytest.mark.asyncio
async def test_prefers_newer_unpruned_acknowledged_over_older_pruned(setup_reads):
    """P2 regression: same logical input with older pruned + newer unpruned row must hit cache."""
    database, actions, reads = setup_reads
    cached_values = [0.2, 0.4, 0.6, 0.8]
    await _insert_job(
        database,
        job_id="job-older-pruned",
        request=_make_v1_request(),
        receipt={"state": "acknowledged", "pruned": True, "dim": 4},
        created_at=100.0,
    )
    await _insert_job(
        database,
        job_id="job-newer-unpruned",
        request=_make_request(_make_logical()),
        receipt={"state": "acknowledged", "values": cached_values},
        created_at=200.0,
    )

    provider = _make_provider(dim=4)
    route = (provider, SIGNATURE, 5.0)
    compute = AsyncMock(side_effect=AssertionError("must hit newer unpruned cache"))
    actions.run = AsyncMock(side_effect=AssertionError("must not invoke actions.run"))

    result = await reads._prepared_perform(
        _make_event(),
        "embedding",
        route,
        QUERY,
        compute=compute,
        authorize=AsyncMock(return_value=True),
        consumer_current=lambda: True,
        consumer_waiting=lambda: True,
        route_reader=lambda: route,
        prepared=_make_prepared(),
    )

    assert result == QueryVector("sf-embed-test", SIGNATURE, tuple(cached_values))
    assert compute.await_count == 0
    assert actions.run.await_count == 0


@pytest.mark.asyncio
async def test_pruned_recompute_registers_producer_for_close_cancel(setup_reads):
    """P2 regression: in-flight pruned recompute must register in `_producers` and cancel cleanly on `close()`."""
    database, _actions, reads = setup_reads
    await _insert_job(
        database,
        job_id="job-pruned-cancel",
        request=_make_request(_make_logical()),
        receipt={"state": "acknowledged", "pruned": True, "dim": 4},
    )
    started = asyncio.Event()
    gate = asyncio.Event()

    async def blocking_compute():
        started.set()
        await gate.wait()
        return QueryVector("sf-embed-test", SIGNATURE, (1.0, 0.0, 0.0, 0.0))

    provider = _make_provider(dim=4)
    route = (provider, SIGNATURE, 5.0)
    caller = asyncio.create_task(
        reads._prepared_perform(
            _make_event(),
            "embedding",
            route,
            QUERY,
            compute=blocking_compute,
            authorize=AsyncMock(return_value=True),
            consumer_current=lambda: True,
            consumer_waiting=lambda: True,
            route_reader=lambda: route,
            prepared=_make_prepared(),
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert len(reads._producers) == 1

    await reads.close()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, timeout=2.0)
    assert len(reads._producers) == 0


@pytest.mark.asyncio
async def test_compact_replay_still_checks_revocations_and_never_resubmits(setup_reads):
    from astrbot.core.companion.vector_codec import compact_embedding_receipt

    database, actions, reads = setup_reads
    cached = [0.0001220703125, -0.00390625, 0.015625, -0.0] * 1024
    original = {"state": "acknowledged", "values": cached}
    compact = compact_embedding_receipt(original)
    assert "values" not in compact and "values_f32" in compact
    assert len(json.dumps(compact)) < len(json.dumps(original))
    await _insert_job(
        database,
        job_id="packed",
        request=_make_request(_make_logical()),
        receipt=compact,
    )
    route = (_make_provider(dim=len(cached)), SIGNATURE, 5.0)
    compute = AsyncMock(side_effect=AssertionError("must not resubmit"))
    actions.run = AsyncMock(side_effect=AssertionError("must not claim"))

    async def replay():
        return await reads._prepared_perform(
            _make_event(),
            "embedding",
            route,
            QUERY,
            compute=compute,
            authorize=AsyncMock(return_value=True),
            consumer_current=lambda: True,
            consumer_waiting=lambda: True,
            route_reader=lambda: route,
            prepared=_make_prepared(),
        )

    assert (await replay()).values == tuple(cached)
    verify = AsyncMock(return_value={("msg-1", "rev-1"): {"state": "available"}})
    actions.authority.sources.read_many_in_session = verify
    async with database.get_db() as session:
        result = await actions._status_in_session(session, _make_event(), "packed")
        assert result["values"] == cached and "values_f32" not in result
        verify.return_value = {}
        assert await actions._status_in_session(session, _make_event(), "packed") == {
            "state": "unavailable"
        }
        job = await session.get(ExternalActionJob, "packed")
        job.receipt = json.dumps({**compact, "values_f32": "AAAA"})
        await session.commit()
    with pytest.raises(ValueError, match="compact embedding"):
        await replay()
    compute.assert_not_awaited()
    actions.run.assert_not_awaited()


def test_only_exact_complete_acknowledged_vectors_can_be_archived():
    from astrbot.core.companion.vector_codec import (
        compact_embedding_receipt,
        expand_embedding_receipt,
    )

    for receipt in (
        {"state": "unknown", "retry_allowed": False},
        {"state": "requested"},
        {"state": "acknowledged", "pruned": True},
        {"state": "acknowledged", "values": [0.1] * 4096},
    ):
        assert compact_embedding_receipt(receipt) is receipt
        assert expand_embedding_receipt(receipt) is receipt
    for malformed in (
        {"state": "unknown", "values_f32": "AAAA"},
        {"state": "acknowledged", "pruned": True, "values_f32": "AAAA"},
        {"state": "acknowledged", "values": [1.0], "values_f32": "AAAA"},
    ):
        with pytest.raises(ValueError):
            expand_embedding_receipt(malformed)
