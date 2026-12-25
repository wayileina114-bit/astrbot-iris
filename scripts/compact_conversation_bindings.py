"""Offline, lossless _source_binding delta-compaction tool for conversations.content.

Compacts legacy uncompressed ``_source_binding`` arrays (where each message repeats
the full cumulative ``source_refs`` and ``external_refs``) into ``base`` +
``base_digest`` delta references using the exact format produced by
``dump_messages_with_checkpoints`` and verified by ``bind_checkpoint_messages``.

Safety guarantees:
- Defaults to ``--dry-run`` (strictly read-only).
- Never mutates any non-``_source_binding`` key or record ordering (preserves
  ``_turn_segment_id``, ``_delivery_intent_id``, ``_checkpoint``, ``content``,
  ``tool_calls``, ``reasoning_content``, ``_reply_delivery``, and any extra fields).
- Re-parses every compacted conversation through ``bind_checkpoint_messages`` and
  verifies 100% equivalence of every message's resolved ``scope``, ``persona_id``,
  ``complete``, ``source_refs``, ``external_refs``, ``_binding_digest``, and
  non-empty local ``_refs`` before accepting the compacted output.
- In ``--apply`` mode, creates a consistent SQLite backup by default (via
  ``sqlite3.Connection.backup``) and uses a ``BEGIN IMMEDIATE`` content-digest CAS
  check so concurrent modifications fail closed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

_CORE_ROOT = Path(__file__).resolve().parent.parent
if str(_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CORE_ROOT))

from astrbot.core.agent.message import (  # noqa: E402
    _binding_digest,
    bind_checkpoint_messages,
    is_checkpoint_message,
)

MAX_BASE_CHAIN_DEPTH = 64
MAX_RECENT_BASES = 16


@dataclass(frozen=True)
class CompactionResult:
    conversation_id: str
    record_count: int
    before_bytes: int
    after_bytes: int
    changed_bindings: int
    verified: bool
    applied: bool = False
    skipped_reason: str | None = None


def compact_history_records(
    records: list[dict],
    *,
    max_base_chain_depth: int = MAX_BASE_CHAIN_DEPTH,
    max_recent_bases: int = MAX_RECENT_BASES,
) -> tuple[list[dict], int]:
    """Return a lossless compacted copy of ``records`` and the count of compacted bindings.

    Every non-``_source_binding`` key on every dict is copied verbatim.
    """
    if not isinstance(records, list):
        raise ValueError("Conversation content must be a JSON array")

    orig_messages = bind_checkpoint_messages(records)

    compacted: list[dict] = []
    binding_indices: dict[int, int] = {}
    binding_full: dict[int, tuple[frozenset, frozenset]] = {}
    binding_meta: dict[int, tuple[str, str, bool, str]] = {}
    binding_digests: dict[int, str] = {}
    base_depths: dict[int, int] = {}
    recent_bases: dict[tuple[str, str], list[int]] = {}
    changed_bindings = 0

    def _get_digest(idx: int) -> str:
        cached = binding_digests.get(idx)
        if cached is not None:
            return cached
        sc, pid, comp, role = binding_meta[idx]
        fn, fe = binding_full[idx]
        digest = _binding_digest(sc, pid, comp, fn, fe, role=role)
        binding_digests[idx] = digest
        return digest

    msg_cursor = 0
    for rec_idx, item in enumerate(records):
        if is_checkpoint_message(item):
            compacted.append(dict(item))
            continue
        if not isinstance(item, dict):
            raise ValueError(f"Expected dict record at index {rec_idx}")
        msg = orig_messages[msg_cursor]
        msg_cursor += 1
        out_item = dict(item)
        binding = msg._source_binding
        if binding is not None:
            base_index = None
            ancestor = binding.base
            while ancestor is not None:
                anc_idx = binding_indices.get(id(ancestor))
                if anc_idx is not None and base_depths[anc_idx] < max_base_chain_depth:
                    base_index = anc_idx
                    break
                ancestor = ancestor.base
            if base_index is not None and ancestor is binding.base:
                refs = binding._refs
                external = binding._external_refs
            elif base_index is not None:
                anc_native, anc_ext = binding_full[base_index]
                refs = tuple(r for r in binding.source_refs if r not in anc_native)
                external = tuple(r for r in binding.external_refs if r not in anc_ext)
            else:
                refs = binding.source_refs
                external = binding.external_refs
            if base_index is not None:
                anc_native, anc_ext = binding_full[base_index]
                full_native = anc_native | frozenset(refs) if refs else anc_native
                full_ext = anc_ext | frozenset(external) if external else anc_ext
            else:
                full_native = frozenset(refs)
                full_ext = frozenset(external)
            bucket_key = (binding.scope, binding.persona_id)
            if len(refs) + len(external) >= 8:
                best_saved = (
                    len(binding_full[base_index][0]) + len(binding_full[base_index][1])
                    if base_index is not None
                    else 0
                )
                best_idx = base_index
                must_keep_native = bool(binding._refs)
                for cand_idx in recent_bases.get(bucket_key, ()):
                    if base_depths[cand_idx] >= max_base_chain_depth:
                        continue
                    cand_native, cand_ext = binding_full[cand_idx]
                    if not (cand_native <= full_native and cand_ext <= full_ext):
                        continue
                    if must_keep_native and not (cand_native < full_native):
                        continue
                    saved = len(cand_native) + len(cand_ext)
                    if saved > best_saved:
                        best_saved = saved
                        best_idx = cand_idx
                if best_idx != base_index:
                    base_index = best_idx
                    cand_native, cand_ext = binding_full[base_index]
                    refs = tuple(r for r in binding.source_refs if r not in cand_native)
                    external = tuple(
                        r for r in binding.external_refs if r not in cand_ext
                    )
            new_binding: dict[str, object] = {
                "version": 1,
                "scope": binding.scope,
                "persona_id": binding.persona_id,
                "source_refs": [list(ref) for ref in refs],
                "complete": binding.complete,
            }
            if base_index is not None:
                new_binding["base"] = base_index
                new_binding["base_digest"] = _get_digest(base_index)
            if external:
                new_binding["external_refs"] = [
                    ref.model_dump(mode="json") for ref in external
                ]
            if new_binding != item.get("_source_binding"):
                changed_bindings += 1
            out_item["_source_binding"] = new_binding
            depth = (base_depths[base_index] + 1) if base_index is not None else 0
            base_depths[rec_idx] = depth
            binding_indices.setdefault(id(binding), rec_idx)
            binding_full[rec_idx] = (full_native, full_ext)
            binding_meta[rec_idx] = (
                binding.scope,
                binding.persona_id,
                binding.complete,
                str(msg.role or ""),
            )
            if (full_native or full_ext) and depth < max_base_chain_depth:
                bucket = recent_bases.setdefault(bucket_key, [])
                existing_pos = next(
                    (
                        pos
                        for pos, idx in enumerate(bucket)
                        if binding_full[idx] == (full_native, full_ext)
                    ),
                    None,
                )
                if existing_pos is None:
                    bucket.append(rec_idx)
                    if len(bucket) > max_recent_bases:
                        del bucket[:-max_recent_bases]
                elif depth < base_depths[bucket[existing_pos]]:
                    bucket[existing_pos] = rec_idx
        compacted.append(out_item)

    if msg_cursor != len(orig_messages):
        raise AssertionError(
            f"Message cursor mismatch: {msg_cursor} != {len(orig_messages)}"
        )

    verify_compaction_equivalence(records, compacted, orig_messages=orig_messages)
    return compacted, changed_bindings


def verify_compaction_equivalence(
    original_records: list[dict],
    compacted_records: list[dict],
    *,
    orig_messages=None,
    max_base_chain_depth: int = MAX_BASE_CHAIN_DEPTH,
) -> None:
    """Verify byte-level non-binding identity and exact binding semantic equivalence."""
    if len(original_records) != len(compacted_records):
        raise AssertionError(
            f"Record length mismatch: {len(original_records)} != {len(compacted_records)}"
        )
    for idx, (orig, comp) in enumerate(zip(original_records, compacted_records)):
        if type(orig) is not dict or type(comp) is not dict:
            raise AssertionError(f"Non-dict record at index {idx}")
        orig_other = {k: v for k, v in orig.items() if k != "_source_binding"}
        comp_other = {k: v for k, v in comp.items() if k != "_source_binding"}
        if orig_other != comp_other:
            raise AssertionError(f"Non-binding fields changed at record index {idx}")

    if orig_messages is None:
        orig_messages = bind_checkpoint_messages(original_records)
    new_messages = bind_checkpoint_messages(compacted_records)
    if len(orig_messages) != len(new_messages):
        raise AssertionError(
            f"Bound message count mismatch: {len(orig_messages)} != {len(new_messages)}"
        )
    for idx, (om, nm) in enumerate(zip(orig_messages, new_messages)):
        if om.role != nm.role:
            raise AssertionError(f"Role mismatch at message {idx}")
        ob, nb = om._source_binding, nm._source_binding
        if (ob is None) != (nb is None):
            raise AssertionError(f"Binding presence mismatch at message {idx}")
        if ob is None or nb is None:
            continue
        if (
            ob.scope != nb.scope
            or ob.persona_id != nb.persona_id
            or ob.complete != nb.complete
        ):
            raise AssertionError(f"Binding metadata mismatch at message {idx}")
        o_native = frozenset(ob.source_refs)
        n_native = frozenset(nb.source_refs)
        if o_native != n_native:
            raise AssertionError(
                f"Resolved source_refs mismatch at message {idx}: "
                f"missing={len(o_native - n_native)}, extra={len(n_native - o_native)}"
            )
        o_ext = frozenset(ob.external_refs)
        n_ext = frozenset(nb.external_refs)
        if o_ext != n_ext:
            raise AssertionError(
                f"Resolved external_refs mismatch at message {idx}: "
                f"missing={len(o_ext - n_ext)}, extra={len(n_ext - o_ext)}"
            )
        if bool(ob._refs) and not bool(nb._refs):
            raise AssertionError(
                f"Lost non-empty local _refs invariant at message {idx}"
            )
        o_dig = _binding_digest(
            ob.scope, ob.persona_id, ob.complete, o_native, o_ext, role=str(om.role or "")
        )
        n_dig = _binding_digest(
            nb.scope, nb.persona_id, nb.complete, n_native, n_ext, role=str(nm.role or "")
        )
        if o_dig != n_dig:
            raise AssertionError(f"Binding digest mismatch at message {idx}")
        depth = 0
        walk = nb.base
        while walk is not None:
            depth += 1
            if depth > max_base_chain_depth:
                raise AssertionError(
                    f"Base chain depth exceeded {max_base_chain_depth} at message {idx}"
                )
            walk = walk.base


def _sha256_text(raw: str) -> str:
    h = hashlib.sha256()
    chunk = 262_144
    for i in range(0, len(raw), chunk):
        h.update(raw[i : i + chunk].encode("utf-8"))
    return h.hexdigest()


def _backup_sqlite(src_path: Path, dst_path: Path) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src_uri = f"{src_path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(src_uri, uri=True, timeout=30)) as src_conn:
        with closing(sqlite3.connect(str(dst_path), timeout=30)) as dst_conn:
            src_conn.backup(dst_conn)


def run_compaction(
    db_path: Path,
    *,
    apply: bool = False,
    cids: list[str] | None = None,
    min_bytes: int = 1_048_576,
    backup_path: Path | None = None,
    no_backup: bool = False,
    vacuum: bool = False,
) -> list[CompactionResult]:
    """Analyze (and optionally compact) conversations in ``db_path``."""
    db_path = Path(db_path)
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    if apply and not no_backup:
        if backup_path is None:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            backup_path = db_path.with_name(f"{db_path.name}.pre_compact_{stamp}.bak")
        _backup_sqlite(db_path, backup_path)

    results: list[CompactionResult] = []
    if not apply:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30)
    else:
        conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)

    with closing(conn):
        if cids:
            placeholders = ",".join("?" for _ in cids)
            rows = conn.execute(
                f"SELECT conversation_id, CAST(content AS TEXT), LENGTH(CAST(content AS BLOB)) "
                f"FROM conversations WHERE conversation_id IN ({placeholders})",
                tuple(cids),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT conversation_id, CAST(content AS TEXT), LENGTH(CAST(content AS BLOB)) "
                "FROM conversations WHERE LENGTH(CAST(content AS BLOB)) >= ? "
                "ORDER BY LENGTH(CAST(content AS BLOB)) DESC",
                (min_bytes,),
            ).fetchall()

        for cid, raw_content, raw_bytes in rows:
            if not isinstance(raw_content, str) or not raw_content.strip():
                results.append(
                    CompactionResult(
                        conversation_id=str(cid),
                        record_count=0,
                        before_bytes=int(raw_bytes or 0),
                        after_bytes=int(raw_bytes or 0),
                        changed_bindings=0,
                        verified=True,
                        applied=False,
                        skipped_reason="empty_content",
                    )
                )
                continue
            before_bytes = len(raw_content.encode("utf-8"))
            before_sha = _sha256_text(raw_content)
            parsed = json.loads(raw_content)
            if not isinstance(parsed, list):
                results.append(
                    CompactionResult(
                        conversation_id=str(cid),
                        record_count=0,
                        before_bytes=before_bytes,
                        after_bytes=before_bytes,
                        changed_bindings=0,
                        verified=True,
                        applied=False,
                        skipped_reason="non_list_content",
                    )
                )
                continue
            compacted, changed = compact_history_records(parsed)
            serialized = json.dumps(
                compacted, ensure_ascii=False, separators=(",", ":")
            )
            after_bytes = len(serialized.encode("utf-8"))
            if after_bytes >= before_bytes or changed == 0:
                results.append(
                    CompactionResult(
                        conversation_id=str(cid),
                        record_count=len(parsed),
                        before_bytes=before_bytes,
                        after_bytes=after_bytes,
                        changed_bindings=changed,
                        verified=True,
                        applied=False,
                        skipped_reason="no_reduction",
                    )
                )
                continue
            applied = False
            skipped_reason = None
            if apply:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    live_row = conn.execute(
                        "SELECT CAST(content AS TEXT) FROM conversations WHERE conversation_id = ?",
                        (cid,),
                    ).fetchone()
                    if live_row is None or not isinstance(live_row[0], str):
                        conn.execute("ROLLBACK")
                        skipped_reason = "row_missing"
                    elif _sha256_text(live_row[0]) != before_sha:
                        conn.execute("ROLLBACK")
                        skipped_reason = "concurrent_modification_cas_abort"
                    else:
                        conn.execute(
                            "UPDATE conversations SET content = ? WHERE conversation_id = ?",
                            (serialized, cid),
                        )
                        conn.execute("COMMIT")
                        applied = True
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            results.append(
                CompactionResult(
                    conversation_id=str(cid),
                    record_count=len(parsed),
                    before_bytes=before_bytes,
                    after_bytes=after_bytes,
                    changed_bindings=changed,
                    verified=True,
                    applied=applied,
                    skipped_reason=skipped_reason,
                )
            )
        if apply and vacuum and any(r.applied for r in results):
            conn.execute("VACUUM")
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Losslessly delta-compact legacy uncompressed _source_binding rows in conversations.content."
    )
    parser.add_argument("--db", required=True, help="Path to SQLite database (e.g. data_v4.db)")
    parser.add_argument(
        "--cid",
        action="append",
        dest="cids",
        help="Specific conversation_id to compact (repeatable).",
    )
    parser.add_argument(
        "--min-bytes",
        type=int,
        default=1_048_576,
        help="Minimum content byte size when --cid is not specified (default: 1 MiB).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write compacted content back to the database (default is dry-run).",
    )
    parser.add_argument(
        "--backup",
        type=Path,
        default=None,
        help="Optional backup path before --apply (auto-generated if omitted).",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip creating a pre-apply backup (use only on disposable copies).",
    )
    parser.add_argument(
        "--vacuum",
        action="store_true",
        help="Run VACUUM after applying compactions to reclaim disk space.",
    )
    args = parser.parse_args(argv)

    mode = "APPLY" if args.apply else "DRY-RUN"
    results = run_compaction(
        Path(args.db),
        apply=args.apply,
        cids=args.cids,
        min_bytes=args.min_bytes,
        backup_path=args.backup,
        no_backup=args.no_backup,
        vacuum=args.vacuum,
    )
    total_before = sum(r.before_bytes for r in results)
    total_after = sum(
        r.after_bytes if (r.applied or (not args.apply and not r.skipped_reason)) else r.before_bytes
        for r in results
    )
    print(f"[{mode}] inspected {len(results)} conversation(s)")
    for r in results:
        saved_pct = (
            (1.0 - r.after_bytes / r.before_bytes) * 100.0 if r.before_bytes else 0.0
        )
        status = (
            "applied"
            if r.applied
            else (f"skipped:{r.skipped_reason}" if r.skipped_reason else "would_apply")
        )
        print(
            f"  cid={r.conversation_id} records={r.record_count} "
            f"{r.before_bytes / 1048576:.2f}MiB -> {r.after_bytes / 1048576:.2f}MiB "
            f"(-{saved_pct:.1f}%) changed_bindings={r.changed_bindings} "
            f"verified={r.verified} status={status}"
        )
    if total_before:
        print(
            f"  TOTAL: {total_before / 1048576:.2f}MiB -> {total_after / 1048576:.2f}MiB "
            f"(-{(1.0 - total_after / total_before) * 100.0:.1f}%)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
