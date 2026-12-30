"""Regression coverage for legacy speaker evidence in long conversations."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.message import HistorySourceBinding
from astrbot.core.companion.memory import MemoryService, _legacy_corroboration

REV = "a" * 64


def _row(key, text, *, base=None, role="assistant", complete=True, persona="p"):
    binding = {
        "version": 1,
        "scope": "dm",
        "persona_id": persona,
        "source_refs": [[key, REV]],
        "complete": complete,
    }
    if base is not None:
        binding["base"] = base
    return {"role": role, "content": text, "_source_binding": binding}


def _session(*results):
    return SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                SimpleNamespace(all=lambda rows=rows: rows) for rows in results
            ]
        )
    )


@pytest.mark.asyncio
async def test_long_chain_never_expands_inherited_refs(monkeypatch):
    history = [_row("root", "reply")]
    for i in range(1, 1200):
        history.append(_row(str(i), "reply", base=i - 1))
    session = _session([("cid", 1, "p")], [("cid", history)])

    def reject_expansion(_binding):
        pytest.fail("Building a cache must not materialize every ancestor per reply")

    monkeypatch.setattr(HistorySourceBinding, "source_refs", property(reject_expansion))
    service = MemoryService(None)
    keys = {("root", REV): "reply", ("1199", REV): "reply"}
    result = await service._corroborate_legacy_self_personas(session, "dm", "u", keys)
    assert result == {key: {"p"} for key in keys}


@pytest.mark.asyncio
async def test_branching_cache_agrees_with_full_audit_and_rechecks_inputs():
    history = [
        _row("root", "question", role="user"),
        _row("left", "one", base=0),
        {"role": "_checkpoint", "content": {"id": "marker"}},
        _row("right", "two", base=0),
        _row("skipped", "draft", base=1, complete=False),
        _row("left", [{"type": "text", "text": " one "}], base=4),
        _row("separate", "three"),
        _row("right", "two", persona="other"),
        _row("empty", None) | {"tool_calls": []},
    ]
    meta = [("cid", 1, "p")]
    service = MemoryService(None)
    lookup = service._corroborate_legacy_self_personas
    targets = {
        ("root", REV): "one",
        ("left", REV): "one",
        ("right", REV): "two",
        ("skipped", REV): "one",
        ("separate", REV): "three",
        ("empty", REV): "",
        ("left", "b" * 64): "one",
    }
    expected = _legacy_corroboration(
        [("u", "p", history)],
        {("u", *key): ("dm", text) for key, text in targets.items()},
    )
    actual = await lookup(_session(meta, [("cid", history)]), "dm", "u", targets)
    assert actual == {(sid, rev): people for (_, sid, rev), people in expected.items()}
    assert (
        actual["root", REV] == actual["right", REV] == {"p", "<conflict>", "<invalid>"}
    )
    assert actual["left", REV] == actual["skipped", REV] == {"p"}
    assert actual["empty", REV] == {"<conflict>", "<invalid>"}
    for scope, content in (("group", "one"), ("dm", "changed")):
        result = await lookup(_session(meta), scope, "u", {("left", REV): content})
        assert result == {("left", REV): {"<conflict>", "<invalid>"}}
    assert await lookup(_session([]), "dm", "different-user", targets) == {}

    # A malformed replacement must invalidate all old evidence, including a valid prefix.
    tampered = [_row("left", "one"), _row("broken", "one", base=0)]
    tampered[1]["_source_binding"]["base_digest"] = "invalid"
    assert (
        await lookup(
            _session([("cid", 2, "p")], [("cid", tampered)]), "dm", "u", targets
        )
        == {}
    )


@pytest.mark.asyncio
async def test_conflicting_conversation_still_counts_after_cache_eviction():
    service = MemoryService(None)
    meta = [(str(i), 1, "p") for i in range(17)]
    contents = [
        (cid, [_row("shared", "conflict" if cid == "0" else "reply")])
        for cid, _, _ in meta
    ]
    for cold in (True, False):
        session = _session(meta, contents if cold else contents[:1])
        result = await service._corroborate_legacy_self_personas(
            session, "dm", "u", {("shared", REV): "reply"}
        )
        assert result == {("shared", REV): {"p", "<conflict>", "<invalid>"}}
        assert len(service._legacy_corroboration_cache) <= 16
