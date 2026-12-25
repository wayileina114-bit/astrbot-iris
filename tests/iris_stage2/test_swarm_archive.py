"""Full archive append boundaries. Keep exact semantics under large payloads."""

import json

import pytest

from astrbot.core.db.sqlite import SQLiteDatabase, _history_items


@pytest.mark.parametrize(
    "bad",
    [
        "[{},]",
        "[{} {}]",
        "[1",
        "[,2]",
        "[{}] [{}]",
        "[\n]",
        '[\t3e30,{}, [1,2], "🚀", null]',
        '{"legacy":true}',
    ],
)
def test_row_decoder_follows_standard_json(bad):
    raw = " " * 1_050_000 + bad + "\r\n"
    try:
        canonical = json.loads(raw)
    except ValueError:
        with pytest.raises(ValueError):
            list(_history_items(raw, json.loads))
    else:
        assert list(_history_items(raw, json.loads)) == (
            canonical if isinstance(canonical, list) else []
        )
    assert list(_history_items(raw, lambda _: ["custom"])) == ["custom"]


@pytest.mark.asyncio
async def test_append_keeps_entire_archive_and_idempotency(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "large.db"))
    await db.initialize()
    try:
        first = {
            "role": "user",
            "content": "archived",
            "_source_binding": {"scope": "a", "source_refs": [["u", "1"]]},
        }
        reply = {"role": "assistant", "content": "same", "_turn_segment_id": "a"}
        intent = {"role": "assistant", "content": "later", "_delivery_intent_id": "one"}
        archive = [first, reply, intent] + [
            {"role": "assistant", "content": "🌿" * 1050 + str(i)} for i in range(200)
        ]
        conv = await db.create_conversation("scope", "default", content=archive)
        cid = conv.conversation_id
        new = {"role": "assistant", "content": "same", "_turn_segment_id": "b"}
        assert await db.append_conversation_messages(
            cid, [first, reply, intent, new], token_usage=321
        )
        assert await db.append_conversation_messages(cid, [new], token_usage=322)
        saved = await db.get_conversation_by_id(cid)
        assert saved.content == archive + [new]
        assert saved.token_usage == 322
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_privacy_floor_is_per_revision_within_a_single_snapshot(tmp_path):
    from types import SimpleNamespace

    from astrbot.core.companion.history import HistorySources
    from astrbot.core.db.po import SourceHead, SourceRevision

    db = SQLiteDatabase(str(tmp_path / "ordered.db"))
    await db.initialize()
    try:
        history = HistorySources(
            SimpleNamespace(sources=SimpleNamespace(), database=db)
        )
        async with db.get_db() as s, s.begin():
            s.add(
                SourceHead(
                    scope="owner",
                    source_id="msg",
                    revision="3",
                    allowed=True,
                    conflicted=False,
                )
            )
            for version in ("1", "2", "3"):
                body = (
                    {"_privacy": {"action": "scrub"}}
                    if version == "1"
                    else {"text": "independent"}
                )
                s.add(
                    SourceRevision(
                        scope="owner",
                        source_id="msg",
                        revision=version,
                        content=json.dumps(body),
                    )
                )
        async with db.get_db() as s, s.begin():
            result = {}
            ok = await history._replay_sources_available(
                s,
                [("msg", "1"), ("msg", "2")],
                scope="owner",
                exact_denied=True,
                _out_status=result,
            )
            assert (ok, result) == (False, {("msg", "1"): False, ("msg", "2"): True})
    finally:
        await db.close()
