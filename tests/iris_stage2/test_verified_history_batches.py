"""Exercise history visibility and ordering against the SQLite companion store."""

import json
from pathlib import Path

import pytest

from astrbot.core.companion.history import HistorySources
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    SourceHead,
    SourceRevision,
)
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
async def test_replay_visibility_for_additive_revisions_and_scrubs(
    tmp_path: Path, monkeypatch
):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="m0", sender_id=OWNER_ID, text="init"
        )
        scope = sources._scope(ev)
        await seed_real_source(
            db, sources, ev, "m0", sender_id=OWNER_ID, text="init", occurred_at=1.0
        )
        history = HistorySources(comp)

        cases = [
            ("c_plain_big", "not json " + ("x" * 50_000), True),
            (
                "c_normal_json_big",
                json.dumps({"text": "y" * 50_000, "assets": []}),
                True,
            ),
            ("dup", '{"_privacy":null,"_privacy":{"action":"revoke"}}', False),
            ("unicode", r'{"_privac\u0079":{"action":"revoke"}}', False),
            ("c_privacy_scrub", json.dumps({"_privacy": {"action": "scrub"}}), False),
            ("c_privacy_upper", json.dumps({"_privacy": {"action": "REDACT"}}), False),
            ("c_privacy_unicode_key", '{"\\u005fprivacy":{"action":"revoke"}}', False),
            (
                "c_privacy_null_tombstone",
                json.dumps(
                    {"_privacy": None, "_privacy_tombstone": {"action": "scrub"}}
                ),
                True,
            ),
            (
                "c_privacy_tombstone_only",
                json.dumps({"_privacy_tombstone": {"action": "forget"}}),
                False,
            ),
            (
                "c_privacy_benign_action",
                json.dumps({"_privacy": {"action": "note"}}),
                True,
            ),
            (
                "c_nan_invalid_json_scrub",
                '{"x": NaN, "_privacy": {"action": "scrub"}}',
                False,
            ),
            ("c_nan_invalid_json_ok", '{"x": NaN, "text": "hello"}', True),
        ]
        async with db.get_db() as s:
            for sid, body, _expected in cases:
                s.add(
                    SourceHead(scope=scope, source_id=sid, revision="2", allowed=True)
                )
                s.add(
                    SourceRevision(
                        scope=scope,
                        source_id=sid,
                        revision="1",
                        content=json.dumps({"text": "orig"}),
                    )
                )
                s.add(
                    SourceRevision(
                        scope=scope, source_id=sid, revision="2", content=body
                    )
                )
            await s.commit()

        async with db.get_db() as s:
            await s.begin()
            sources.share_source_validation_rows(s)
            out = {}
            await history._replay_sources_available(
                s,
                [(sid, "1") for sid, _, _ in cases],
                scope=scope,
                exact_denied=True,
                _out_status=out,
            )
            for sid, _body, expected in cases:
                assert out[(sid, "1")] is expected, (
                    f"mismatch for {sid}: got {out[(sid, '1')]} expected {expected}"
                )
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_memory_limit_is_global_across_id_batches(tmp_path, monkeypatch):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="s1", sender_id=OWNER_ID, text="garden"
        )
        ev.set_extra("_trace_persona_id", PERSONA)
        revision = await seed_real_source(
            db, sources, ev, "s1", sender_id=OWNER_ID, text="garden", occurred_at=1.0
        )
        ids = [f"entry-{i:04}" for i in range(402)]
        async with db.get_db() as session:
            for i, entry_id in enumerate(ids):
                key = {
                    "domain": comp.domain(ev),
                    "kind": "memory",
                    "entry_id": entry_id,
                    "revision": 1,
                }
                session.add(CompanionHead(**key))
                session.add(
                    CompanionRevision(
                        **key,
                        created_at=float(i),
                        payload=json.dumps({"content": "garden"}),
                        source_refs=json.dumps(
                            [{"message_id": "s1", "revision": revision}]
                        ),
                    )
                )
            await session.commit()
        async with db.get_db() as session:
            rows = await comp._authorized_records(
                session,
                ev,
                "memory",
                entry_ids=ids,
                limit=2,
                order_by=(CompanionRevision.created_at.desc(),),
            )
            assert [row[0].entry_id for row in rows] == ids[-2:][::-1]
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
