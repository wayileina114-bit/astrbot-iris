"""Exercise large private history with synthetic, content-free evidence."""

import asyncio

import pytest

from astrbot.core.agent.message import (
    bind_checkpoint_messages,
    dump_messages_with_checkpoints,
)
from tests.iris_stage2.test_live_retrieval import (  # noqa: F401
    _archive,
    _message,
    retrieval_runtime,
)


def test_identical_histories_share_only_immutable_references():
    def row(i):
        return {
            "role": "assistant",
            "content": "reply",
            "_source_binding": {
                "version": 1,
                "scope": "scope",
                "persona_id": "p",
                "complete": True,
                "source_refs": [[str(j), "a" * 64] for j in range(1, 200)]
                + [[str(i), "b" * 64]],
                "external_refs": [
                    {
                        "namespace": "desk",
                        "scope": "scope",
                        "persona_id": "p",
                        "source_id": "desk",
                        "revision": "r",
                    }
                ],
            },
        }

    rows = [row(200), row(201), row(202)]
    messages = bind_checkpoint_messages(rows)
    first, second, third = (m._source_binding for m in messages)
    assert first._refs[0] is second._refs[0]
    assert first._external_refs[0] is third._external_refs[0]
    assert first._refs[-1] != second._refs[-1]
    restored = bind_checkpoint_messages(dump_messages_with_checkpoints(messages))
    assert [m._source_binding for m in restored] == [first, second, third]
    rows[-1]["_source_binding"]["source_refs"][1][1] = "x" * 64
    with pytest.raises(ValueError):
        bind_checkpoint_messages(rows)


def test_mixed_ancestors_reject_revision_conflicts():
    from astrbot.core.agent.message import HistorySourceBinding, SourceReference

    ref = SourceReference(
        scope="s", persona_id="p", namespace="desk", source_id="d", revision="v"
    )
    root = HistorySourceBinding("s", "p", (("one", "a" * 64),), external_refs=(ref,))
    child = HistorySourceBinding("s", "p", (("two", "b" * 64),), base=root)
    with pytest.raises(ValueError, match="Conflicting history"):
        HistorySourceBinding(
            "s", "p", (("three", "c" * 64), ("one", "d" * 64)), base=child
        )
    with pytest.raises(ValueError, match="Conflicting external"):
        HistorySourceBinding(
            "s",
            "p",
            (),
            base=child,
            external_refs=(ref.model_copy(update={"revision": "v2"}),),
        )


@pytest.mark.asyncio
async def test_transport_trace_reuse_and_disconnect(caplog):
    from types import SimpleNamespace

    from astrbot.core.provider.sources.vllm_rerank_source import _connection_trace

    trace = _connection_trace()
    trace.freeze()
    state = SimpleNamespace()
    await trace.on_request_start.send(None, state, None)
    await trace.on_connection_queued_start.send(None, state, None)
    assert state.phase == "pool"
    await trace.on_connection_reuseconn.send(None, state, None)
    assert state.reused and state.connected >= state.started
    await trace.on_request_exception.send(
        None, state, SimpleNamespace(exception=TimeoutError("private"))
    )
    assert "private" not in caplog.text


@pytest.mark.asyncio
async def test_local_admission_does_not_consume_provider_timeout(
    retrieval_runtime,  # noqa: F811
    monkeypatch,
):
    from astrbot.core.companion.memory import chat_recall_budget
    from astrbot.core.provider.entities import RerankResult

    ctx, db, _, rank = retrieval_runtime
    question = "山野大桥附近有间木屋吗？"
    event = await _message(ctx, db, "8308", question)
    from datetime import UTC, datetime

    await _archive(
        db,
        "bridges",
        datetime.now(UTC).isoformat(),
        [
            ("left", "山野大桥附近有间木屋 VECTOR_BRIDGE", "approved"),
            ("right", "山野大桥附近的木屋旁有火车站", "approved"),
            ("west", "山野大桥附近有间咖啡厅", "approved"),
        ],
    )
    ctx.companion_configuration["memory"]["retrieval"].update(
        mode="rerank", embedding_enabled=False
    )
    vectors = ctx.companion_vectors
    original = vectors.rerank
    calls = []

    async def answer(query, documents, top_n):
        calls.append(len(documents))
        return [
            RerankResult(index=i, relevance_score=1 / (i + 1))
            for i in range(min(len(documents), top_n))
        ]

    async def admit(*args, **kwargs):
        await asyncio.sleep(2.25)
        return await original(*args, **kwargs)

    monkeypatch.setattr(rank, "rerank", answer)
    monkeypatch.setattr(vectors, "rerank", admit)
    async with asyncio.timeout(8) as limit:
        with chat_recall_budget(limit):
            result = await ctx.companion.recall(event, question, for_injection=True)
    assert len(calls) == 1
    assert any("VECTOR_BRIDGE" in row["content"] for row in result)


def test_followup_snapshot_keeps_media_and_detects_nested_edits():
    from astrbot.core.astr_main_agent import (
        _same_archived_value,
        _snapshot_history_json,
    )

    media = "b" * 200000
    original = {
        "content": [{"image": media}],
        "_source_binding": {"source_refs": [["1", "a" * 64]]},
    }
    saved = _snapshot_history_json(original)
    assert _same_archived_value(original, saved)
    assert saved["content"][0]["image"] is media
    original["_source_binding"]["source_refs"][0][1] = "b" * 64
    assert not _same_archived_value(original, saved)


def test_dump_messages_compacts_flattened_history_and_preserves_local_refs():
    import json

    from astrbot.core.agent.message import (
        HistorySourceBinding,
        Message,
        SourceReference,
    )

    def make_ref(i: int) -> tuple[str, str]:
        return (f"m{i}", f"{i:064x}")

    def make_ext(i: int) -> SourceReference:
        return SourceReference(
            scope="scope",
            persona_id="p",
            namespace="desk",
            source_id=f"d{i}",
            revision=f"r{i}",
        )

    messages: list[Message] = []
    # 210 turns of flattened O(N^2) assistant bindings plus intermediate wrapper
    # and same-turn multi-bubble assistant replies sharing identical full refs.
    for turn in range(1, 211):
        user = Message(role="user", content=f"u{turn}")
        user._source_binding = HistorySourceBinding("scope", "p", (make_ref(turn),))
        messages.append(user)

        all_native = tuple(sorted(make_ref(i) for i in range(1, turn + 1)))
        all_ext = tuple(
            sorted(
                (make_ext(i) for i in range(1, min(turn, 40) + 1)),
                key=lambda r: (r.namespace, r.source_id, r.revision),
            )
        )
        # First bubble has a flat binding (base=None), simulating _companion_history_binding.
        first_bubble = Message(role="assistant", content=f"a{turn}-1")
        first_bubble._source_binding = HistorySourceBinding(
            "scope", "p", all_native, external_refs=all_ext
        )
        # Second bubble shares identical full native + external refs in the same turn.
        second_bubble = Message(role="assistant", content=f"a{turn}-2")
        second_bubble._source_binding = HistorySourceBinding(
            "scope", "p", all_native, external_refs=all_ext
        )
        messages.append(first_bubble)
        messages.append(second_bubble)

    # Also append a message chained through an unattached intermediate wrapper node.
    last_attached = messages[-1]._source_binding
    unattached = HistorySourceBinding(
        "scope", "p", (), base=last_attached, external_refs=(make_ext(999),)
    )
    wrapped_msg = Message(role="assistant", content="wrapped")
    wrapped_msg._source_binding = HistorySourceBinding(
        "scope", "p", (make_ref(999),), base=unattached
    )
    messages.append(wrapped_msg)

    dumped = dump_messages_with_checkpoints(messages)
    dumped_bytes = len(json.dumps(dumped, ensure_ascii=False).encode("utf-8"))
    flat_size = sum(
        len(
            json.dumps(
                {
                    "role": m.role,
                    "content": m.content,
                    "_source_binding": {
                        "version": 1,
                        "scope": m._source_binding.scope,
                        "persona_id": m._source_binding.persona_id,
                        "source_refs": [list(r) for r in m._source_binding.source_refs],
                        "complete": m._source_binding.complete,
                        **(
                            {
                                "external_refs": [
                                    r.model_dump(mode="json")
                                    for r in m._source_binding.external_refs
                                ]
                            }
                            if m._source_binding.external_refs
                            else {}
                        ),
                    },
                },
                ensure_ascii=False,
            ).encode("utf-8")
        )
        for m in messages
    )
    assert dumped_bytes < flat_size * 0.25

    restored = bind_checkpoint_messages(dumped)
    assert len(restored) == len(messages)
    max_depth = 0
    for orig, rest in zip(messages, restored):
        assert rest._source_binding == orig._source_binding
        if orig._source_binding._refs:
            # Both same-turn bubbles must keep non-empty local _refs for turn_timeline.
            assert rest._source_binding._refs
            assert set(rest._source_binding._refs) <= set(orig._source_binding._refs)
            if orig.role == "assistant" and orig.content != "wrapped":
                turn_num = int(orig.content.split("-")[0][1:])
                assert make_ref(turn_num) in rest._source_binding._refs
        depth = 0
        cur = rest._source_binding.base
        while cur is not None:
            depth += 1
            cur = cur.base
        max_depth = max(max_depth, depth)
    assert max_depth <= 64
    assert dumped[-1]["_source_binding"].get("base") is not None
