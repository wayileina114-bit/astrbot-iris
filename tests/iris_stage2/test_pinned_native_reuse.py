"""Validate only immutable native ancestry once per pinned interpretation batch."""

import json
from dataclasses import FrozenInstanceError

import pytest
from sqlalchemy import text

from astrbot.core.db.po import CompanionHead, CompanionRevision
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    _make_qq_event,
    build_real_qq_runtime,
)
from tests.iris_stage2.test_source_graph_call_memo_and_dag import _put_native


@pytest.mark.asyncio
@pytest.mark.parametrize("change_epoch", [False, True])
async def test_shared_ancestor_is_rechecked_after_epoch_or_revoke(
    tmp_path, monkeypatch, change_epoch
):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="root", sender_id=OWNER_ID, text="ok"
        )
        scope = sources._scope(ev)
        domain = comp.domain(ev)
        current = await _put_native(sources, scope, "current", "current")
        prior = await _put_native(sources, scope, "prior", "prior")
        evidence = json.dumps([{"message_id": "current", "revision": current}])
        derivation = {"native": [{"message_id": "prior", "revision": prior}]}
        async with db.get_db() as session:
            for i in range(3):
                key = {
                    "domain": domain,
                    "kind": "memory",
                    "entry_id": str(i),
                    "revision": 1,
                }
                session.add(CompanionHead(**key, allowed=True))
                session.add(
                    CompanionRevision(
                        **key,
                        payload=json.dumps(
                            {"content": str(i), "_derivation": derivation}
                        ),
                        source_refs=evidence,
                        created_at=1.0,
                    )
                )
            await session.commit()

        original = sources.read_many_in_session
        calls = []

        async def tracked(session, event, requested, **kw):
            result = await original(session, event, requested, **kw)
            if ("prior", prior) in result:
                calls.append(1)
                if change_epoch:
                    session.info["_delivery_check_epoch"] = len(calls)
            return result

        monkeypatch.setattr(sources, "read_many_in_session", tracked)
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            records = await comp._authorized_records(session, ev, "memory")
            assert len(records) == 3
            refs_in_memory = [r[2]["_derivation"]["native"][0] for r in records]
            assert len({id(r) for r in refs_in_memory}) == 3
            assert len({id(r["revision"]) for r in refs_in_memory}) == 1
            assert all(r["revision"] == prior for r in refs_in_memory)
            assert len(calls) == (3 if change_epoch else 1)
            row = sources.source_validation_rows(session, "native")[scope, "prior"]
            with pytest.raises(FrozenInstanceError):
                row[0].allowed = False
        async with db.get_db() as session:
            await session.execute(
                text("UPDATE source_heads SET allowed=0 WHERE source_id='prior'")
            )
            await session.commit()
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            assert await comp._authorized_records(session, ev, "memory") == []
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
async def test_37_days_of_history_preserve_all_versions_and_revoke_the_oldest():
    import hashlib
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from astrbot.core.agent.message import HistorySourceBinding
    from astrbot.core.companion.memory import MemoryService

    refs = tuple(
        (f"day-{i}", hashlib.sha256(str(i).encode()).hexdigest()) for i in range(38)
    )
    conflict = (refs[0][0], hashlib.sha256(b"second revision").hexdigest())
    with pytest.raises(ValueError, match="Invalid history source binding"):
        HistorySourceBinding("window", "persona", (*refs, conflict))
    states = {pair: {"state": "available"} for pair in refs}
    verify = AsyncMock(return_value=states)
    owner = SimpleNamespace(
        database=SimpleNamespace(),
        domain=lambda _: "domain",
        sources=SimpleNamespace(_scope=lambda _: "window", read_many_in_session=verify),
        history=SimpleNamespace(_injected_refs=lambda *_: ()),
        _interpretation_dependencies_available=AsyncMock(return_value=True),
    )
    service = MemoryService(owner)
    extras = {
        "_trace_persona_id": "persona",
        "_companion_history_binding": HistorySourceBinding("window", "persona", refs),
    }
    event = SimpleNamespace(get_extra=extras.get)

    async def consume():
        return await service._consumed_dependencies(None, event, None, "memory", None)

    sources, _ = await consume()
    assert [(r["message_id"], r["revision"]) for r in sources] == sorted(refs)
    assert verify.await_args.args[2] == tuple(sorted(refs))
    states[refs[0]] = {"state": "withdrawn"}
    with pytest.raises(ValueError, match="no longer available"):
        await consume()
    for scope, persona in (("foreign", "persona"), ("window", "foreign")):
        extras["_companion_history_binding"] = HistorySourceBinding(
            scope, persona, refs
        )
        with pytest.raises(ValueError, match="another consumer"):
            await consume()
    assert verify.await_count == 2
