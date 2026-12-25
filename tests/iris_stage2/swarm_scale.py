"""Synthetic QQ history and source rows for the IRIS scale regression."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_native_payload(
    *,
    source_id: str,
    sender_id: str,
    text: str,
    occurred_at: float,
    assets: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    payload = {
        "source_kind": "platform_message",
        "message_id": source_id,
        "sender_id": str(sender_id),
        "text": text,
        "mentions": [],
        "assets": [] if assets is None else list(assets),
        "occurred_at": float(occurred_at),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return _sha(raw), raw


def _make_ext_payload(
    *,
    namespace: str,
    source_id: str,
    text: str,
    deps: list[dict[str, str]] | None = None,
) -> tuple[str, str]:
    payload: dict[str, Any] = {
        "source_kind": namespace,
        "source_id": source_id,
        "text": text,
        "assets": [],
        "dependencies": deps or [],
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return _sha(raw), raw


def validate_tool_pairing(messages: list[dict[str, Any]]) -> None:
    """Hard-fail if any tool message lacks a preceding matching assistant tool_call."""
    open_ids: set[str] = set()
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            tcs = m.get("tool_calls") or []
            for tc in tcs:
                if not isinstance(tc, dict) or not tc.get("id"):
                    raise ValueError(
                        f"TOOL_PAIR_ERROR: msg[{i}] malformed tool_call: {tc}"
                    )
                open_ids.add(str(tc["id"]))
        elif role == "tool":
            tcid = m.get("tool_call_id")
            if not tcid or str(tcid) not in open_ids:
                raise ValueError(
                    f"TOOL_PAIR_ERROR: msg[{i}] orphan tool message tool_call_id={tcid!r}"
                )
            open_ids.remove(str(tcid))
    if open_ids:
        raise ValueError(
            f"TOOL_PAIR_ERROR: unclosed assistant tool_calls={sorted(open_ids)}"
        )


def build_valid_scale_payload(
    *,
    scope: str,
    persona_id: str,
    owner_id: str = "10001",
    self_id: str = "20002",
    n_messages: int = 683,
    n_native_unique: int = 890,
    n_ext_unique: int = 266,
    base_ts: float = 1797300000.0,
) -> dict[str, Any]:
    """Build valid 683-message payload (~33.5 MB) with 890 decodable native & 266 external sources."""
    assert n_messages == 683, "Shape locked to production owner conversation (683 msgs)"
    # Build 890 valid native sources (ALL with assets: [])
    native_pool: list[tuple[str, str, str]] = []
    for i in range(n_native_unique):
        sid = f"nat_{i:04d}"
        sender = owner_id if (i % 3 == 0) else self_id
        txt = f"synthetic valid native message {i}"
        rev, raw = _make_native_payload(
            source_id=sid, sender_id=sender, text=txt, occurred_at=base_ts + i * 10.0
        )
        native_pool.append((sid, rev, raw))

    # Build 266 valid external sources across 2 namespaces
    ext_pool: list[dict[str, Any]] = []
    for i in range(n_ext_unique):
        ns = "desk_synth" if (i % 2 == 0) else "diary_synth"
        sid = f"ext_{i:04d}"
        rev, raw = _make_ext_payload(
            namespace=ns, source_id=sid, text=f"synthetic external item {i}"
        )
        ext_pool.append(
            {"namespace": ns, "source_id": sid, "revision": rev, "content": raw}
        )

    # Role layout: user=227, assistant=440, tool=16 (with every tool paired to preceding assistant tool_calls!)
    roles: list[str] = []
    tool_pairs_placed = 0
    user_left = 227
    asst_left = 440
    # Place 16 (assistant tool_call, tool) pairs cleanly near the middle/end (including inside final 160 window!)
    pair_positions = {40 + k * 25 for k in range(12)} | {560, 590, 620, 650}
    i_pos = 0
    while len(roles) < n_messages:
        if i_pos in pair_positions and tool_pairs_placed < 16 and asst_left > 0:
            roles.append("assistant_tc")
            roles.append("tool")
            asst_left -= 1
            tool_pairs_placed += 1
            i_pos += 2
            continue
        if user_left > 0 and (len(roles) % 3 == 0 or asst_left == 0):
            roles.append("user")
            user_left -= 1
        elif asst_left > 0:
            roles.append("assistant")
            asst_left -= 1
        elif user_left > 0:
            roles.append("user")
            user_left -= 1
        i_pos += 1
    assert len(roles) == 683
    assert sum(1 for r in roles if r == "user") == 227
    assert sum(1 for r in roles if r in ("assistant", "assistant_tc")) == 440
    assert sum(1 for r in roles if r == "tool") == 16

    # Distribute ~203,904 native ref slots & ~57,007 ext ref slots across 683 msgs (~33.5 MB binding JSON)
    nat_per_msg = 203_904 // n_messages  # 298
    nat_rem = 203_904 % n_messages
    ext_per_msg = 57_007 // n_messages  # 83
    ext_rem = 57_007 % n_messages

    messages: list[dict[str, Any]] = []
    tc_counter = 0
    pending_tc_id: str | None = None
    nat_total = 0
    ext_total = 0
    total_text_chars = 0
    binding_chars = 0

    for i, r in enumerate(roles):
        n_nat = nat_per_msg + (1 if i < nat_rem else 0)
        n_ext = ext_per_msg + (1 if i < ext_rem else 0)
        # Deterministic sliding window over the 890 native & 266 external pools
        s_refs = [
            [
                native_pool[(i * 7 + j) % n_native_unique][0],
                native_pool[(i * 7 + j) % n_native_unique][1],
            ]
            for j in range(n_nat)
        ]
        e_refs = [
            {
                "scope": scope,
                "persona_id": persona_id,
                "namespace": ext_pool[(i * 5 + j) % n_ext_unique]["namespace"],
                "source_id": ext_pool[(i * 5 + j) % n_ext_unique]["source_id"],
                "revision": ext_pool[(i * 5 + j) % n_ext_unique]["revision"],
            }
            for j in range(n_ext)
        ]
        nat_total += len(s_refs)
        ext_total += len(e_refs)
        binding: dict[str, Any] = {
            "version": 1,
            "scope": scope,
            "persona_id": persona_id,
            "source_refs": s_refs,
            "external_refs": e_refs,
            "complete": True,
        }
        # 70-node integer base chain for messages 0..69 (representative of prod chain shape)
        if 1 <= i < 70:
            binding["base"] = i - 1

        # Match prod total text chars (~106,884 -> ~156 chars/msg average)
        text = (f"msg_{i:04d} " + "字" * 145)[:156]
        total_text_chars += len(text)
        binding_chars += len(
            json.dumps(binding, ensure_ascii=False, separators=(",", ":"))
        )

        if r == "assistant_tc":
            tc_counter += 1
            tc_id = f"call_synth_{tc_counter:03d}"
            pending_tc_id = tc_id
            messages.append(
                {
                    "role": "assistant",
                    "content": text,
                    "tool_calls": [
                        {
                            "id": tc_id,
                            "type": "function",
                            "function": {
                                "name": "synth_lookup",
                                "arguments": json.dumps({"idx": i}),
                            },
                        }
                    ],
                    "_source_binding": binding,
                }
            )
        elif r == "tool":
            assert pending_tc_id is not None
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": pending_tc_id,
                    "name": "synth_lookup",
                    "content": f"tool_result_{tc_counter:03d} ok",
                    "_source_binding": binding,
                }
            )
            pending_tc_id = None
        else:
            messages.append(
                {
                    "role": r,
                    "content": text,
                    "_source_binding": binding,
                }
            )

    validate_tool_pairing(messages)
    raw_json = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
    return {
        "scope": scope,
        "persona_id": persona_id,
        "native_pool": native_pool,
        "ext_pool": ext_pool,
        "messages": messages,
        "stats": {
            "message_count": len(messages),
            "role_counts": {
                "user": sum(1 for m in messages if m["role"] == "user"),
                "assistant": sum(1 for m in messages if m["role"] == "assistant"),
                "tool": sum(1 for m in messages if m["role"] == "tool"),
            },
            "paired_tool_calls": tc_counter,
            "raw_json_chars": len(raw_json),
            "raw_json_utf8_bytes": len(raw_json.encode("utf-8")),
            "binding_json_chars": binding_chars,
            "binding_pct_of_raw": round(
                100.0 * binding_chars / max(len(raw_json), 1), 2
            ),
            "total_text_chars": total_text_chars,
            "native_refs_total": nat_total,
            "native_refs_unique": n_native_unique,
            "external_refs_total": ext_total,
            "external_refs_unique": n_ext_unique,
            "base_chain_nodes": 70,
        },
    }


def seed_valid_sources_and_dag(
    db_path: Path, ds: dict[str, Any], *, diamond_layers: int = 11
) -> dict[str, Any]:
    """Seed all 890 native + 266 external + 11-layer diamond DAG rows directly into SQLite (exact po.py schema)."""
    scope = ds["scope"]
    persona = ds["persona_id"]
    origin_sid, origin_rev, _ = ds["native_pool"][0]
    with closing(sqlite3.connect(str(db_path))) as con:
        cur = con.cursor()
        # Native SourceHead + SourceRevision
        cur.executemany(
            "INSERT OR REPLACE INTO source_heads (scope, source_id, revision, allowed, conflicted) VALUES (?, ?, ?, 1, 0)",
            [(scope, sid, rev) for sid, rev, _ in ds["native_pool"]],
        )
        cur.executemany(
            "INSERT OR REPLACE INTO source_revisions (scope, source_id, revision, content) VALUES (?, ?, ?, ?)",
            [(scope, sid, rev, raw) for sid, rev, raw in ds["native_pool"]],
        )
        # External rows + real origin-backed grants (exact po.py schema)
        cur.executemany(
            "INSERT OR REPLACE INTO external_source_heads (scope, namespace, source_id, revision, allowed, fetch_generation) VALUES (?, ?, ?, ?, 1, 1)",
            [
                (scope, e["namespace"], e["source_id"], e["revision"])
                for e in ds["ext_pool"]
            ],
        )
        cur.executemany(
            "INSERT OR REPLACE INTO external_source_revisions (scope, namespace, source_id, revision, payload) VALUES (?, ?, ?, ?, ?)",
            [
                (scope, e["namespace"], e["source_id"], e["revision"], e["content"])
                for e in ds["ext_pool"]
            ],
        )
        cur.executemany(
            "INSERT OR REPLACE INTO external_source_grants (scope, namespace, source_id, persona_id, origin_id, origin_revision, granted_by, source_revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    scope,
                    e["namespace"],
                    e["source_id"],
                    persona,
                    origin_sid,
                    origin_rev,
                    "owner",
                    e["revision"],
                )
                for e in ds["ext_pool"]
            ],
        )
        # Build 11-layer diamond external DAG (2 nodes/layer -> 2^11 = 2048+ paths)
        prev_layer: list[dict[str, str]] = []
        dag_nodes = []
        for layer in range(diamond_layers):
            cur_layer = []
            for branch in (0, 1):
                sid = f"dag_L{layer:02d}_B{branch}"
                rev, raw = _make_ext_payload(
                    namespace="desk_synth",
                    source_id=sid,
                    text=f"dag node {layer}/{branch}",
                    deps=prev_layer,
                )
                dag_nodes.append((scope, "desk_synth", sid, rev, raw))
                cur_layer.append(
                    {"namespace": "desk_synth", "source_id": sid, "revision": rev}
                )
            prev_layer = cur_layer
        # Single root referencing final layer
        root_sid = "dag_ROOT"
        root_rev, root_raw = _make_ext_payload(
            namespace="desk_synth", source_id=root_sid, text="dag root", deps=prev_layer
        )
        dag_nodes.append((scope, "desk_synth", root_sid, root_rev, root_raw))
        cur.executemany(
            "INSERT OR REPLACE INTO external_source_heads (scope, namespace, source_id, revision, allowed, fetch_generation) VALUES (?, ?, ?, ?, 1, 1)",
            [(sc, ns, sid, rv) for sc, ns, sid, rv, _ in dag_nodes],
        )
        cur.executemany(
            "INSERT OR REPLACE INTO external_source_revisions (scope, namespace, source_id, revision, payload) VALUES (?, ?, ?, ?, ?)",
            dag_nodes,
        )
        cur.executemany(
            "INSERT OR REPLACE INTO external_source_grants (scope, namespace, source_id, persona_id, origin_id, origin_revision, granted_by, source_revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (sc, ns, sid, persona, origin_sid, origin_rev, "owner", rv)
                for sc, ns, sid, rv, _ in dag_nodes
            ],
        )
        con.commit()
    return {
        "native_seeded": len(ds["native_pool"]),
        "ext_seeded": len(ds["ext_pool"]),
        "dag_nodes": len(dag_nodes),
        "refs": [
            {
                "scope": sc,
                "persona_id": persona,
                "namespace": ns,
                "source_id": sid,
                "revision": rv,
            }
            for sc, ns, sid, rv, _ in dag_nodes
        ],
        "diamond_root": {
            "scope": scope,
            "persona_id": persona,
            "namespace": "desk_synth",
            "source_id": root_sid,
            "revision": root_rev,
        },
    }


def apply_revocation_state(
    db_path: Path, ds: dict[str, Any], *, mode: str
) -> dict[str, Any]:
    """Switch DB source authorization state for the 3 required benchmark conditions."""
    with closing(sqlite3.connect(str(db_path))) as con:
        if mode == "valid_history":
            con.execute("UPDATE source_heads SET allowed=1, conflicted=0")
            con.execute("UPDATE external_source_heads SET allowed=1")
            revoked_native = []
            revoked_ext = []
        elif mode == "all_denied":
            # Revoke ALL historical/external sources while keeping the live current turn source 'ts_cur' valid!
            con.execute("UPDATE source_heads SET allowed=0 WHERE source_id != 'ts_cur'")
            con.execute("UPDATE external_source_heads SET allowed=0")
            revoked_native = [sid for sid, _, _ in ds["native_pool"]]
            revoked_ext = [e["source_id"] for e in ds["ext_pool"]]
        elif mode == "partial_revocation":
            # Revoke deterministic subset of ~10% native & ext sources (skipping nat_0000 grant origin so unrevoked ext stays valid!)
            con.execute("UPDATE source_heads SET allowed=1, conflicted=0")
            con.execute("UPDATE external_source_heads SET allowed=1")
            revoked_native = [sid for sid, _, _ in ds["native_pool"][1:90]]
            revoked_ext = [e["source_id"] for e in ds["ext_pool"][:27]]
            con.executemany(
                "UPDATE source_heads SET allowed=0 WHERE source_id=?",
                [(s,) for s in revoked_native],
            )
            con.executemany(
                "UPDATE external_source_heads SET allowed=0 WHERE source_id=?",
                [(s,) for s in revoked_ext],
            )
        else:
            raise ValueError(f"Unknown mode: {mode}")
        con.commit()
    return {
        "mode": mode,
        "revoked_native_count": len(revoked_native),
        "revoked_ext_count": len(revoked_ext),
    }
