"""Verify raw prefetch and check ordering with overlapping native sources."""

import pytest

from astrbot.core.source_manager import SourceObservation, _UniqueChecksList
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    _make_qq_event,
    build_real_qq_runtime,
)
from tests.iris_stage2.test_source_graph_call_memo_and_dag import _put_native


@pytest.mark.asyncio
async def test_shared_parents_keep_grant_order_and_recheck_withdrawals(
    tmp_path, monkeypatch
):
    db, sources, comp, _, hooks, _ = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        event = _make_qq_event(
            comp.context, OWNER_DM, message_id="turn", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(event)
        calls = []
        blocked = set()

        def policy(event, source, grant):
            calls.append((source["source_id"], grant["origin_id"]))
            return source["source_id"] not in blocked

        sources.external_source_policies["receipt_test"] = policy
        origins = []
        leaves = []
        for i in range(4):
            sid = f"origin-{i}"
            rev = await _put_native(sources, scope, sid, "origin")
            origins.append((sid, rev))
            receipt = await sources.observe_external_source(
                event,
                "receipt_test",
                f"ext-{i}",
                {"number": i},
                grant_source=(sid, rev),
            )
            dep = {
                "namespace": "receipt_test",
                "source_id": f"ext-{i}",
                "revision": receipt["revision"],
            }
            leaf = f"leaf-{i}"
            leaves.append(
                (leaf, await _put_native(sources, scope, leaf, "leaf", ext_deps=[dep]))
            )
        branches = []
        for i, order in enumerate(((0, 1, 2), (0, 1, 3), (3, 2, 1))):
            sid = f"branch-{i}"
            rev = await _put_native(
                sources, scope, sid, "branch", parents=[leaves[n] for n in order]
            )
            branches.append((sid, rev))
        top = ("top", await _put_native(sources, scope, "top", "top", parents=branches))
        invalid = (
            "invalid",
            await _put_native(sources, scope, "invalid", "bad", ext_deps=[{}]),
        )
        async with db.get_db() as session, session.begin():
            sources.share_source_validation_rows(session)
            metrics = session.info["rem_metrics"] = {}
            checks = _UniqueChecksList()
            rows = await sources.read_many_in_session(
                session, event, [top, invalid], _checks=checks, states_only=True
            )
            assert rows[top]["state"] == "available"
            assert rows[invalid]["state"] == "unavailable"
            assert metrics["grant_queries"] == 1
            calls.clear()
            assert sources._authority_current(event, checks)
            assert calls == [
                (f"ext-{i}", origin[0]) for i, origin in enumerate(origins)
            ]
            blocked.add("ext-3")
            assert not sources._authority_current(event, checks)
            blocked.clear()

        await sources.record(SourceObservation(scope, origins[3][0], "revoke"))
        async with db.get_db() as session, session.begin():
            sources.share_source_validation_rows(session)
            rows = await sources.read_many_in_session(
                session, event, [top, *branches], states_only=True
            )
            assert rows[top]["state"] == "unavailable"
            assert rows[branches[0]]["state"] == "available"
            assert rows[branches[1]]["state"] == "unavailable"
            assert rows[branches[2]]["state"] == "unavailable"
    finally:
        await hooks.close()
        await db.close()
