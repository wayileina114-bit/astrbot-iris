"""Isolated regressions for HistorySourceBinding max_base_chain_depth=64 cliff."""

from __future__ import annotations

import json

import pytest

from astrbot.core.agent.message import (
    HistorySourceBinding,
    Message,
    SourceReference,
    bind_checkpoint_messages,
    bind_recent_checkpoint_messages,
    dump_messages_with_checkpoints,
)

SCOPE = '["aiocqhttp","default","100","p1","FriendMessage","200"]'
PERSONA = "p1"
MAX_DEPTH = 64


def _rev(tag: str) -> str:
    return f"{abs(hash(tag)):064x}"[-64:]


def _native(i: int) -> tuple[str, str]:
    return (f"msg-{i}", f"{i:064x}")


def _ext(i: int) -> SourceReference:
    return SourceReference(
        scope=SCOPE,
        persona_id=PERSONA,
        namespace="companion_memory",
        source_id=f"mem-{i}",
        revision=f"{(i + 1_000_000):064x}",
    )


def _binding_depth(node: HistorySourceBinding | None) -> int:
    depth = 0
    cur = node.base if node is not None else None
    while cur is not None:
        depth += 1
        cur = cur.base
    return depth


def _binding_json_bytes(record: dict) -> int:
    return len(
        json.dumps(
            record["_source_binding"], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    )


def _build_chained_messages(count: int, *, ext_every: int = 2) -> list[Message]:
    msgs: list[Message] = []
    prev: HistorySourceBinding | None = None
    for i in range(count):
        ext = (_ext(i),) if (i % ext_every == 0) else ()
        binding = HistorySourceBinding(
            scope=SCOPE,
            persona_id=PERSONA,
            source_refs=(_native(i),),
            complete=True,
            base=prev,
            external_refs=ext,
        )
        m = Message(role="user" if i % 2 == 0 else "assistant", content=f"turn-{i}")
        m._source_binding = binding
        msgs.append(m)
        prev = binding
    return msgs


def _build_stuck_cliff_history(
    *, base_chain_len: int = 64, stuck_count: int = 20
) -> list[dict]:
    """Construct a persisted history already trapped on the depth=64 cliff.

    Indices ``0..63`` form a chain of depth ``0..63``. Indices ``64..83``
    all hang off ``base=63`` (so every one has depth=64) and re-emit all
    accumulated native + external refs since index 63.
    """
    msgs = _build_chained_messages(base_chain_len, ext_every=1)
    dumped = dump_messages_with_checkpoints(msgs)
    assert len(dumped) == base_chain_len
    assert "base" not in dumped[0]["_source_binding"]
    assert dumped[-1]["_source_binding"]["base"] == base_chain_len - 2

    # Compute the exact base digest of record 63 (depth=63) by attaching a single
    # probe message at index 64 via dump_messages_with_checkpoints.
    probe = Message(role="user", content="probe")
    probe._source_binding = HistorySourceBinding(
        scope=SCOPE,
        persona_id=PERSONA,
        source_refs=(_native(base_chain_len),),
        complete=True,
        base=msgs[-1]._source_binding,
        external_refs=(_ext(base_chain_len),),
    )
    anchor_idx = base_chain_len - 1
    probe_dump = dump_messages_with_checkpoints(msgs + [probe])
    # Extract base_digest of anchor_idx from a freshly computed reference dict.
    from astrbot.core.agent.message import _binding_digest

    anchor_digest = _binding_digest(
        SCOPE,
        PERSONA,
        True,
        msgs[anchor_idx]._source_binding.source_refs,
        msgs[anchor_idx]._source_binding.external_refs,
        role=msgs[anchor_idx].role,
    )
    assert probe_dump[anchor_idx]["_source_binding"]["base"] == anchor_idx - 1

    cum_native: list[list[str]] = []
    cum_ext: list[dict] = []
    for k in range(stuck_count):
        idx = base_chain_len + k
        cum_native.append(list(_native(idx)))
        cum_ext.append(_ext(idx).model_dump(mode="json"))
        dumped.append(
            {
                "role": "user" if idx % 2 == 0 else "assistant",
                "content": f"stuck-{idx}",
                "_source_binding": {
                    "version": 1,
                    "scope": SCOPE,
                    "persona_id": PERSONA,
                    "source_refs": [list(r) for r in cum_native],
                    "complete": True,
                    "base": anchor_idx,
                    "base_digest": anchor_digest,
                    "external_refs": list(cum_ext),
                },
            }
        )
    # Sanity-check the legacy fixture is indeed valid and trapped at depth=64.
    loaded = bind_checkpoint_messages(dumped)
    assert all(
        _binding_depth(m._source_binding) == MAX_DEPTH for m in loaded[base_chain_len:]
    )
    return dumped


def test_long_incremental_session_avoids_depth_cliff_bloat():
    """180-turn chained conversation resets via periodic depth=0 checkpoints with zero loss."""
    total_turns = 180
    all_msgs = _build_chained_messages(total_turns, ext_every=1)
    dumped = dump_messages_with_checkpoints(all_msgs)
    assert len(dumped) == total_turns

    restored = bind_checkpoint_messages(dumped)
    assert len(restored) == total_turns

    # Every message expands identically and depth never exceeds 64.
    depths: list[int] = []
    sizes: list[int] = []
    anchors: list[int] = []
    for idx, (orig, rest, rec) in enumerate(zip(all_msgs, restored, dumped)):
        assert rest._source_binding is not None
        assert orig._source_binding is not None
        assert rest._source_binding.source_refs == orig._source_binding.source_refs
        assert rest._source_binding.external_refs == orig._source_binding.external_refs
        d = _binding_depth(rest._source_binding)
        assert d <= MAX_DEPTH
        depths.append(d)
        sizes.append(_binding_json_bytes(rec))
        if "base" not in rec["_source_binding"]:
            anchors.append(idx)

    # Periodic anchors emitted at 0, 64, 128 (never pinned at depth=64 forever).
    assert anchors == [0, 64, 128]
    assert depths[63] == 63
    assert depths[64] == 0
    assert depths[65] == 1
    assert depths[127] == 63
    assert depths[128] == 0
    assert depths[129] == 1

    # Non-anchor messages after turn 64 stay small O(delta), not O(N) cumulative.
    non_anchor_post64 = [sizes[i] for i in range(64, total_turns) if i not in anchors]
    assert max(non_anchor_post64) < 600
    avg_post64 = sum(sizes[64:]) / (total_turns - 64)
    # Under the old cliff, avg bytes across 64..179 would exceed 16 KB/msg.
    assert avg_post64 < 1200

    # bind_recent_checkpoint_messages also agrees exactly on the trailing turns.
    tail = bind_recent_checkpoint_messages(dumped, limit=6)
    for a, b in zip(restored[-6:], tail):
        assert a._source_binding.source_refs == b._source_binding.source_refs
        assert a._source_binding.external_refs == b._source_binding.external_refs


@pytest.mark.parametrize("append_mode", ["chained", "flat"])
@pytest.mark.parametrize("incremental", [True, False])
def test_stuck_depth_64_history_escapes_cliff_on_append(
    append_mode: str, incremental: bool
):
    """A history with 20 messages pinned to base=63 escapes immediately when new messages arrive."""
    stuck_history = _build_stuck_cliff_history(base_chain_len=64, stuck_count=20)
    stuck_count_total = len(stuck_history)  # 84
    loaded_prefix = bind_checkpoint_messages(stuck_history)
    assert len(loaded_prefix) == stuck_count_total

    # Remember exact expected refs for every historical message.
    expected_native = [m._source_binding.source_refs for m in loaded_prefix]
    expected_ext = [m._source_binding.external_refs for m in loaded_prefix]

    # Measure the last stuck message size (cliff baseline).
    cliff_tail_bytes = _binding_json_bytes(stuck_history[-1])

    new_msgs: list[Message] = []
    prev = loaded_prefix[-1]._source_binding
    base_native = list(prev.source_refs)
    base_ext = list(prev.external_refs)
    for offset in range(30):
        idx = stuck_count_total + offset
        new_n = _native(idx)
        new_e = _ext(idx)
        if append_mode == "chained":
            binding = HistorySourceBinding(
                scope=SCOPE,
                persona_id=PERSONA,
                source_refs=(new_n,),
                complete=True,
                base=prev,
                external_refs=(new_e,),
            )
            prev = binding
        else:
            base_native.append(new_n)
            base_ext.append(new_e)
            binding = HistorySourceBinding(
                scope=SCOPE,
                persona_id=PERSONA,
                source_refs=tuple(sorted(base_native)),
                complete=True,
                external_refs=tuple(
                    sorted(
                        base_ext, key=lambda r: (r.namespace, r.source_id, r.revision)
                    )
                ),
            )
        m = Message(role="user" if idx % 2 == 0 else "assistant", content=f"new-{idx}")
        m._source_binding = binding
        expected_native.append(binding.source_refs)
        expected_ext.append(binding.external_refs)
        new_msgs.append(m)

    combined_msgs = loaded_prefix + new_msgs
    if incremental:
        delta = dump_messages_with_checkpoints(
            combined_msgs, start_index=stuck_count_total
        )
        assert len(delta) == len(new_msgs)
        final_history = stuck_history + delta
    else:
        final_history = dump_messages_with_checkpoints(combined_msgs)
        assert len(final_history) == len(combined_msgs)

    if incremental:
        # First appended message MUST break out of the cliff as a depth=0 checkpoint anchor.
        first_new_rec = final_history[stuck_count_total]
        assert "base" not in first_new_rec["_source_binding"]
    else:
        # Full re-dump heals the historical cliff right at index 64, so index 84
        # is already safely at depth=20 on the healed chain.
        assert "base" not in final_history[64]["_source_binding"]
        healed_anchors = [
            i
            for i in range(64, len(final_history))
            if "base" not in final_history[i]["_source_binding"]
        ]
        assert healed_anchors == [64]

    restored = bind_checkpoint_messages(final_history)
    assert len(restored) == len(combined_msgs)
    for i, m in enumerate(restored):
        assert m._source_binding is not None
        assert m._source_binding.source_refs == expected_native[i]
        assert m._source_binding.external_refs == expected_ext[i]
        assert _binding_depth(m._source_binding) <= MAX_DEPTH

    # Subsequent appended messages chain cleanly and stay tiny.
    new_depths = [
        _binding_depth(m._source_binding) for m in restored[stuck_count_total:]
    ]
    if incremental:
        assert new_depths == list(range(len(new_msgs)))
        new_followup_bytes = [
            _binding_json_bytes(r) for r in final_history[stuck_count_total + 1 :]
        ]
    else:
        assert new_depths == list(range(20, 20 + len(new_msgs)))
        new_followup_bytes = [
            _binding_json_bytes(r) for r in final_history[stuck_count_total:]
        ]
    assert max(new_followup_bytes) < 600
    assert max(new_followup_bytes) < cliff_tail_bytes * 0.1


def test_same_turn_multi_bubble_checkpoint_avoids_duplicate_full_anchor():
    """At the checkpoint boundary, same-turn identical bubbles emit only one depth=0 anchor."""
    msgs: list[Message] = []
    for turn in range(1, 141):
        all_native = tuple(sorted(_native(i) for i in range(1, turn + 1)))
        all_ext = tuple(
            sorted(
                (_ext(i) for i in range(1, min(turn, 40) + 1)),
                key=lambda r: (r.namespace, r.source_id, r.revision),
            )
        )
        for bubble in (1, 2):
            m = Message(role="assistant", content=f"t{turn}-b{bubble}")
            m._source_binding = HistorySourceBinding(
                scope=SCOPE,
                persona_id=PERSONA,
                source_refs=all_native,
                complete=True,
                external_refs=all_ext,
            )
            msgs.append(m)

    dumped = dump_messages_with_checkpoints(msgs)
    restored = bind_checkpoint_messages(dumped)
    assert len(restored) == len(msgs)

    anchor_indices = [
        i for i, rec in enumerate(dumped) if "base" not in rec["_source_binding"]
    ]
    # Turns 1..3 (indices 0..5) have fewer than 8 total refs so they stay flat.
    # After compression begins at turn 4, only ONE bubble per 64-hop checkpoint
    # boundary becomes a depth=0 anchor (no duplicate full checkpoint on bubble 2).
    post_warmup_anchors = [i for i in anchor_indices if i >= 6]
    assert len(post_warmup_anchors) == 2
    assert post_warmup_anchors[1] - post_warmup_anchors[0] == 128
    # Every anchor is bubble 1 (even index); bubble 2 (index + 1) reuses base.
    assert all(i % 2 == 0 for i in post_warmup_anchors)
    assert all("base" in dumped[i + 1]["_source_binding"] for i in post_warmup_anchors)

    for orig, rest in zip(msgs, restored):
        assert rest._source_binding == orig._source_binding
        assert rest._source_binding._refs
        assert set(rest._source_binding._refs) <= set(orig._source_binding._refs)
        assert _binding_depth(rest._source_binding) <= MAX_DEPTH

    # Corrupting a post-checkpoint base_digest must still fail closed on full bind.
    tamper_idx = post_warmup_anchors[0] + 2
    tampered = [dict(r) for r in dumped]
    tb = dict(tampered[tamper_idx]["_source_binding"])
    assert "base_digest" in tb
    tb["base_digest"] = "0000000000000000"
    tampered[tamper_idx]["_source_binding"] = tb
    with pytest.raises(ValueError, match="Invalid prior history source binding"):
        bind_checkpoint_messages(tampered)

    # Corrupting a base_digest in the active trailing window fails closed on recent bind.
    tail_tampered = [dict(r) for r in dumped]
    ttb = dict(tail_tampered[-1]["_source_binding"])
    assert "base_digest" in ttb
    ttb["base_digest"] = "0000000000000000"
    tail_tampered[-1]["_source_binding"] = ttb
    with pytest.raises(ValueError, match="Invalid prior history source binding"):
        bind_recent_checkpoint_messages(tail_tampered, limit=6)
