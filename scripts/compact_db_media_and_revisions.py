#!/usr/bin/env python3
"""Offline lossless SQLite compaction & pruning tool for AstrBot `data_v4.db`.

Safety guarantees:
- Defaults to ``--dry-run`` using a strictly read-only SQLite URI (``mode=ro``).
- ``--apply`` requires no active writer (checks ``BEGIN IMMEDIATE`` with short
  busy timeout), creates an online backup snapshot in ``--backup-dir`` (or next
  to the database), verifies ``PRAGMA quick_check == 'ok'`` on the backup before
  making any change, and never touches ``astrbot_plugin_gemini_reborn`` or
  ``meme_index_embedding`` / ``unknown`` / ``requested`` / ``companion_heads`` /
  ``companion_pending_affect`` rows.
- ``--vacuum`` only runs when explicitly requested AND free disk space is at
  least 2x the current database size, followed by ``PRAGMA integrity_check``.

Stages (configurable via ``--stages A,B,C,D``):
- A: Externalize ``source_revisions.assets[].reference`` (``protocol_accepted``
     HEAD rows with inline ``base64://`` / ``data:`` exceeding
     ``--asset-threshold``) into content-addressed ``owned_sha256`` `.media`
     files, updating ``source_heads`` atomically only when zero external tables
     reference the old revision.
- B: Prune ``external_action_jobs`` ``receipt.values`` for
     ``namespace='numeric_embedding' AND state='acknowledged'`` older than
     ``--numeric-keep-hours`` while preserving the full audit row and marking
     ``pruned=true``.
- C: Delete stale ``companion_vector_jobs`` rows (``state IN ('complete','stale')``)
     belonging to inactive provider configs past ``--stale-provider-grace-days``,
     superseded ``memory_revision < head.revision``, or missing/disallowed heads.
- D: Prune non-HEAD ``companion_revisions`` rows strictly outside
     ``companion_heads`` and ``companion_pending_affect`` according to per-kind
     retention limits, with optional ``--export-pruned-gz`` archival before delete.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Allow running directly as `python -B scripts/compact_db_media_and_revisions.py`.
_CORE_ROOT = Path(__file__).resolve().parent.parent
if str(_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CORE_ROOT))

from astrbot.core.companion.memory_references import (  # noqa: E402
    revision_invalidates,
)
from astrbot.core.utils.owned_media import (  # noqa: E402
    _OWNED_PREFIX,
    _inline_payload,
    compact_inline_reference,
)

_STAGE_D_SAFE_DEFAULT_KINDS = frozenset({"life_state", "accepted_input"})


@dataclass
class StageAReport:
    candidates: int = 0
    compacted: int = 0
    reused_media_files: int = 0
    new_media_files: int = 0
    skipped_referenced: int = 0
    skipped_hash_mismatch: int = 0
    skipped_media_verify_failed: int = 0
    skipped_concurrent_change: int = 0
    verified_after: int = 0
    reclaimable_bytes: int = 0
    reclaimed_bytes: int = 0


@dataclass
class StageBReport:
    candidates: int = 0
    pruned: int = 0
    already_pruned: int = 0
    skipped_invalid_json: int = 0
    protected_other_namespaces: int = 0
    reclaimable_bytes: int = 0
    reclaimed_bytes: int = 0


@dataclass
class StageCReport:
    active_config_hash: str | None = None
    active_config_source: str = "none"
    candidates_old_provider: int = 0
    candidates_old_rev: int = 0
    candidates_orphan_or_disallowed: int = 0
    skipped_missing_heads_table: bool = False
    deleted: int = 0
    protected_inflight_or_unknown: int = 0
    reclaimable_bytes: int = 0
    reclaimed_bytes: int = 0


@dataclass
class StageDReport:
    protected_heads: int = 0
    protected_pending_affect: int = 0
    protected_derivation_revs: int = 0
    protected_privacy_markers: int = 0
    skipped_non_whitelist_kinds: int = 0
    include_other_nonhead: bool = False
    candidates_by_kind: dict[str, int] = field(default_factory=dict)
    bytes_by_kind: dict[str, int] = field(default_factory=dict)
    exported_rows: int = 0
    deleted: int = 0
    reclaimable_bytes: int = 0
    reclaimed_bytes: int = 0


@dataclass
class CompactionReport:
    mode: str
    db_path: str
    media_dir: str
    db_bytes_before: int
    wal_bytes_before: int
    db_bytes_after: int | None = None
    wal_bytes_after: int | None = None
    backup_path: str | None = None
    backup_quick_check: str | None = None
    vacuum_ran: bool = False
    integrity_check: str | None = None
    stage_a: StageAReport | None = None
    stage_b: StageBReport | None = None
    stage_c: StageCReport | None = None
    stage_d: StageDReport | None = None


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=1.0)
    conn.execute("PRAGMA busy_timeout = 1000")
    return conn


def _connect_rw_exclusive_check(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path.resolve()), timeout=0.5, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 500")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        conn.close()
        raise RuntimeError(
            f"Database is busy or locked by a live writer; stop the instance first ({exc})"
        ) from exc
    return conn


def _create_verified_backup(
    src_path: Path, backup_dir: Path | None
) -> tuple[Path, str]:
    target_dir = (backup_dir or src_path.parent).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = target_dir / f"{src_path.stem}.pre-compact-{ts}.db"
    if backup_path.exists():
        backup_path = target_dir / f"{src_path.stem}.pre-compact-{ts}-{os.getpid()}.db"

    src_conn = _connect_ro(src_path)
    dst_conn = sqlite3.connect(str(backup_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    check_conn = _connect_ro(backup_path)
    try:
        row = check_conn.execute("PRAGMA quick_check").fetchone()
        result = str(row[0]) if row else "unknown"
    finally:
        check_conn.close()

    if result != "ok":
        raise RuntimeError(f"Backup quick_check failed: {result} ({backup_path})")
    return backup_path, result


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


_HEX64_RE = re.compile(r"[0-9a-f]{64}")


def _collect_external_revision_refs(
    conn: sqlite3.Connection, candidate_revs: set[str]
) -> set[str]:
    """Return subset of ``candidate_revs`` referenced outside ``source_heads``/self.

    Uses O(N) 64-hex digest extraction intersected against ``candidate_revs`` so
    scanning large JSON columns stays fast and conservatively protects any
    nested reference (e.g. ``companion_revisions.payload._derivation``,
    ``external_source_revisions.payload.dependencies``,
    ``source_revisions.content.origin_sources`` / ``external_dependencies``).
    """
    if not candidate_revs:
        return set()
    found: set[str] = set()

    def _scan_text_column(table: str, col: str) -> None:
        if col not in _table_columns(conn, table):
            return
        cur = conn.execute(f'SELECT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL')
        for (val,) in cur:
            if not isinstance(val, str) or len(val) < 64:
                continue
            for match in _HEX64_RE.findall(val):
                if match in candidate_revs:
                    found.add(match)
            if found == candidate_revs:
                return

    # Exact revision equality checks first (fast indexed/direct lookups).
    for table, col in (
        ("external_source_grants", "origin_revision"),
        ("source_audio_jobs", "source_revision"),
        ("external_visual_jobs", "source_revision"),
        ("pixiv_delivery_claims", "origin_revision"),
        ("external_source_media", "revision"),
    ):
        if found == candidate_revs:
            return found
        if col in _table_columns(conn, table):
            remaining = list(candidate_revs - found)
            for i in range(0, len(remaining), 500):
                batch = remaining[i : i + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f'SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}" IN ({placeholders})',
                    batch,
                ).fetchall()
                for (val,) in rows:
                    if val in candidate_revs:
                        found.add(val)

    # Full-table JSON/text digest scans covering all known ref-bearing columns.
    scan_targets = [
        ("conversations", "content"),
        ("companion_revisions", "source_refs"),
        ("companion_revisions", "payload"),
        ("external_source_revisions", "payload"),
        ("external_source_observations", "payload"),
        ("external_action_jobs", "source_refs"),
        ("external_action_jobs", "request"),
        ("external_action_jobs", "receipt"),
        ("history_summary_chunks", "source_refs"),
        ("history_summary_parts", "source_refs"),
    ]
    # Defensively scan any qzone_patrol_receipt* tables present in the DB.
    patrol_tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'qzone_patrol_receipt%'"
        ).fetchall()
    ]
    for tbl in patrol_tables:
        for info in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall():
            col_name, col_type = info[1], str(info[2] or "").upper()
            if any(k in col_type for k in ("CHAR", "TEXT", "CLOB")) or col_type == "":
                scan_targets.append((tbl, col_name))
    for table, col in scan_targets:
        if found == candidate_revs:
            return found
        _scan_text_column(table, col)

    # Self-table reference keys: origin_source, origin_sources, external_dependencies.
    if "origin_source" in _table_columns(conn, "source_revisions"):
        _scan_text_column("source_revisions", "origin_source")
    if found != candidate_revs and {"content", "revision"} <= _table_columns(
        conn, "source_revisions"
    ):
        cur = conn.execute(
            "SELECT revision, content FROM source_revisions "
            "WHERE content LIKE '%\"origin_source\"%' "
            "   OR content LIKE '%\"origin_sources\"%' "
            "   OR content LIKE '%\"external_dependencies\"%'"
        )
        for row_rev, content in cur:
            if not isinstance(content, str):
                continue
            try:
                payload = json.loads(content)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            for key in ("origin_source", "origin_sources", "external_dependencies"):
                val = payload.get(key)
                if val is None:
                    continue
                val_str = json.dumps(val, ensure_ascii=False)
                for match in _HEX64_RE.findall(val_str):
                    if match != row_rev and match in candidate_revs:
                        found.add(match)
            if found == candidate_revs:
                return found

    return found


def _canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _run_stage_a(
    conn: sqlite3.Connection,
    *,
    media_dir: Path,
    asset_threshold: int,
    apply: bool,
) -> StageAReport:
    report = StageAReport()
    if not (
        _table_exists(conn, "source_heads") and _table_exists(conn, "source_revisions")
    ):
        return report

    head_rows = conn.execute(
        """
        SELECT h.scope, h.source_id, h.revision, r.content
        FROM source_heads h
        JOIN source_revisions r
          ON r.scope = h.scope AND r.source_id = h.source_id AND r.revision = h.revision
        WHERE h.allowed = 1
          AND h.conflicted = 0
          AND LENGTH(r.content) > ?
          AND (r.content LIKE '%"base64://%' OR r.content LIKE '%"data:%')
        """,
        (asset_threshold,),
    ).fetchall()

    candidates: list[tuple[str, str, str, str, dict[str, Any], list[int]]] = []
    candidate_revs: set[str] = set()
    for scope, source_id, old_rev, content in head_rows:
        if not isinstance(content, str):
            continue
        actual_sha = hashlib.sha256(content.encode()).hexdigest()
        if actual_sha != old_rev:
            report.skipped_hash_mismatch += 1
            continue
        try:
            payload = json.loads(content)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("source_kind") != "protocol_accepted":
            continue
        assets = payload.get("assets")
        if not isinstance(assets, list):
            continue
        compact_idxs: list[int] = []
        for idx, asset in enumerate(assets):
            if not isinstance(asset, dict):
                continue
            ref = asset.get("reference")
            if not isinstance(ref, str):
                continue
            b64 = _inline_payload(ref)
            if b64 is not None and len(b64) > asset_threshold and len(b64) % 4 == 0:
                compact_idxs.append(idx)
        if not compact_idxs:
            continue
        candidates.append((scope, source_id, old_rev, content, payload, compact_idxs))
        candidate_revs.add(old_rev)

    report.candidates = len(candidates)
    if not candidates:
        return report

    referenced_revs = _collect_external_revision_refs(conn, candidate_revs)
    verified_digests: set[str] = set()
    seen_new_digests: set[str] = set()

    for scope, source_id, old_rev, old_content, payload, compact_idxs in candidates:
        if old_rev in referenced_revs:
            report.skipped_referenced += 1
            continue

        new_payload = json.loads(old_content)
        if "wire_revision" not in new_payload:
            wire_digest = hashlib.sha256(
                _canonical_json({**payload, "occurred_at": None}).encode()
            ).hexdigest()
            new_payload["wire_revision"] = wire_digest

        compacted_any = False
        reused_here = 0
        created_here = 0
        media_failed = False

        import base64

        # Pre-validate all inline assets in the row before writing any .media file
        # so corrupt multi-asset rows skip cleanly without leaving orphan files.
        validated_assets: list[tuple[int, str, str]] = []
        for idx in compact_idxs:
            ref = new_payload["assets"][idx]["reference"]
            try:
                raw = base64.b64decode(_inline_payload(ref) or "", validate=True)
            except Exception:
                media_failed = True
                break
            if not raw:
                continue
            validated_assets.append((idx, ref, hashlib.sha256(raw).hexdigest()))

        if media_failed:
            report.skipped_media_verify_failed += 1
            continue

        for idx, ref, expected_digest in validated_assets:
            asset = new_payload["assets"][idx]
            target = media_dir / f"{expected_digest}.media"
            existed_before = target.is_file()

            if not apply:
                if existed_before or expected_digest in seen_new_digests:
                    reused_here += 1
                else:
                    seen_new_digests.add(expected_digest)
                    created_here += 1
                asset["owned_sha256"] = expected_digest
                del asset["reference"]
                compacted_any = True
                continue

            compacted = compact_inline_reference(
                ref, root=media_dir, threshold=asset_threshold
            )
            if not compacted.startswith(_OWNED_PREFIX):
                media_failed = True
                break
            digest = compacted.removeprefix(_OWNED_PREFIX)
            target = media_dir / f"{digest}.media"
            if digest not in verified_digests:
                if not target.is_file() or _sha256_file(target) != digest:
                    media_failed = True
                    break
                verified_digests.add(digest)
            if existed_before or digest in seen_new_digests:
                reused_here += 1
            else:
                seen_new_digests.add(digest)
                created_here += 1
            asset["owned_sha256"] = digest
            del asset["reference"]
            compacted_any = True

        if media_failed:
            report.skipped_media_verify_failed += 1
            continue
        if not compacted_any:
            continue

        new_content = _canonical_json(new_payload)
        saved = max(0, len(old_content.encode("utf-8")) - len(new_content.encode("utf-8")))
        report.reclaimable_bytes += saved
        report.reused_media_files += reused_here
        report.new_media_files += created_here

        if not apply:
            continue

        new_rev = hashlib.sha256(new_content.encode()).hexdigest()
        if new_rev == old_rev:
            continue

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT OR IGNORE INTO source_revisions (scope, source_id, revision, content) "
                "VALUES (?, ?, ?, ?)",
                (scope, source_id, new_rev, new_content),
            )
            cur = conn.execute(
                "UPDATE source_heads SET revision = ? "
                "WHERE scope = ? AND source_id = ? AND revision = ?",
                (new_rev, scope, source_id, old_rev),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                report.skipped_concurrent_change += 1
                continue
            conn.execute(
                "DELETE FROM source_revisions WHERE scope = ? AND source_id = ? AND revision = ?",
                (scope, source_id, old_rev),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        # Post-commit integrity check on the updated head row.
        verify_row = conn.execute(
            """
            SELECT h.revision, r.content
            FROM source_heads h
            JOIN source_revisions r
              ON r.scope = h.scope AND r.source_id = h.source_id AND r.revision = h.revision
            WHERE h.scope = ? AND h.source_id = ?
            """,
            (scope, source_id),
        ).fetchone()
        if (
            verify_row is None
            or verify_row[0] != new_rev
            or hashlib.sha256(verify_row[1].encode()).hexdigest() != new_rev
        ):
            raise RuntimeError(
                f"Stage A post-verification failed for source_id={source_id[:8]}"
            )
        report.compacted += 1
        report.verified_after += 1
        report.reclaimed_bytes += saved

    return report


def _run_stage_b(
    conn: sqlite3.Connection,
    *,
    numeric_keep_hours: float,
    apply: bool,
) -> StageBReport:
    report = StageBReport()
    if not _table_exists(conn, "external_action_jobs"):
        return report

    report.protected_other_namespaces = conn.execute(
        "SELECT COUNT(*) FROM external_action_jobs WHERE namespace != 'numeric_embedding'"
    ).fetchone()[0]

    cutoff = time.time() - max(0.0, numeric_keep_hours) * 3600.0
    now_iso = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        """
        SELECT job_id, receipt
        FROM external_action_jobs
        WHERE namespace = 'numeric_embedding'
          AND state = 'acknowledged'
          AND updated_at < ?
        """,
        (cutoff,),
    ).fetchall()

    from astrbot.core.companion.vector_codec import checked_embedding_receipt

    updates: list[tuple[str, str, str | bytes]] = []
    for job_id, receipt_raw in rows:
        if isinstance(receipt_raw, (bytes, bytearray, memoryview)):
            try:
                receipt_text = bytes(receipt_raw).decode("utf-8")
            except UnicodeDecodeError:
                report.skipped_invalid_json += 1
                continue
        elif isinstance(receipt_raw, str):
            receipt_text = receipt_raw
        else:
            report.skipped_invalid_json += 1
            continue
        if not receipt_text:
            report.skipped_invalid_json += 1
            continue
        try:
            rc = checked_embedding_receipt(json.loads(receipt_text))
        except (TypeError, ValueError, RecursionError):
            report.skipped_invalid_json += 1
            continue
        if rc.get("pruned") is True:
            report.already_pruned += 1
            continue
        dimension = len(rc["values"])
        new_receipt = json.dumps(
            {
                "state": "acknowledged",
                "pruned": True,
                "dim": dimension,
                "pruned_at": now_iso,
            },
            separators=(",", ":"),
        )
        saved = max(
            0,
            len(receipt_text.encode("utf-8")) - len(new_receipt.encode("utf-8")),
        )
        report.candidates += 1
        report.reclaimable_bytes += saved
        if apply:
            updates.append((new_receipt, job_id, receipt_raw))

    if apply and updates:
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.executemany(
                "UPDATE external_action_jobs SET receipt = ? "
                "WHERE job_id = ? AND namespace = 'numeric_embedding' "
                "AND state = 'acknowledged' AND receipt = ? AND updated_at < ?",
                ((*row, cutoff) for row in updates),
            )
            if changed.rowcount != len(updates):
                raise RuntimeError("Embedding receipt changed during maintenance")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        report.pruned = len(updates)
        report.reclaimed_bytes = report.reclaimable_bytes

    return report


def _infer_active_vector_config(conn: sqlite3.Connection) -> tuple[str | None, str]:
    rows = conn.execute(
        """
        SELECT configuration_hash, MAX(updated_at) AS latest
        FROM companion_vector_jobs
        WHERE state = 'complete'
        GROUP BY configuration_hash
        ORDER BY latest DESC
        """
    ).fetchall()
    if not rows:
        return None, "none"
    return str(rows[0][0]), "auto_latest_complete"


def _run_stage_c(
    conn: sqlite3.Connection,
    *,
    active_vector_config: str | None,
    stale_provider_grace_days: float,
    apply: bool,
) -> StageCReport:
    report = StageCReport()
    if not _table_exists(conn, "companion_vector_jobs"):
        return report

    if active_vector_config:
        report.active_config_hash = active_vector_config
        report.active_config_source = "explicit"
    else:
        cfg_hash, src = _infer_active_vector_config(conn)
        report.active_config_hash = cfg_hash
        report.active_config_source = src

    report.protected_inflight_or_unknown = conn.execute(
        "SELECT COUNT(*) FROM companion_vector_jobs WHERE state NOT IN ('complete', 'stale')"
    ).fetchone()[0]

    has_heads_table = _table_exists(conn, "companion_heads")
    heads: dict[tuple[str, str], tuple[int, int]] = {}
    if has_heads_table:
        for d, eid, rev, allowed in conn.execute(
            "SELECT domain, entry_id, revision, allowed "
            "FROM companion_heads WHERE kind IN ('memory', 'note')"
        ).fetchall():
            heads[(d, eid)] = (int(rev), int(bool(allowed)))
    else:
        report.skipped_missing_heads_table = True

    grace_cutoff = time.time() - max(0.0, stale_provider_grace_days) * 86400.0
    try:
        conn.execute("SELECT octet_length(?)", (b"",)).fetchone()
    except sqlite3.OperationalError:
        value_length_sql = 'length(CAST("values" AS BLOB))'
    else:
        value_length_sql = 'octet_length("values")'
    rows = conn.execute(
        f"""
        SELECT domain, identity, memory_id, memory_revision, configuration_hash,
               state, updated_at, COALESCE({value_length_sql}, 0)
        FROM companion_vector_jobs
        WHERE state IN ('complete', 'stale')
        """
    ).fetchall()

    to_delete: list[tuple[str, str]] = []
    for d, jid, mid, mrev, cfg_hash, _state, upd, vlen in rows:
        head = heads.get((d, mid)) if has_heads_table else None
        reason: str | None = None
        if (
            report.active_config_hash is not None
            and cfg_hash != report.active_config_hash
            and upd < grace_cutoff
        ):
            reason = "old_provider"
        elif has_heads_table and (head is None or head[1] == 0):
            reason = "orphan_or_disallowed"
        elif has_heads_table and head is not None and int(mrev) < head[0]:
            reason = "old_rev"

        if reason is None:
            continue
        if reason == "old_provider":
            report.candidates_old_provider += 1
        elif reason == "old_rev":
            report.candidates_old_rev += 1
        else:
            report.candidates_orphan_or_disallowed += 1
        report.reclaimable_bytes += int(vlen or 0)
        to_delete.append((d, jid))

    if apply and to_delete:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                "DELETE FROM companion_vector_jobs "
                "WHERE domain = ? AND identity = ? AND state IN ('complete', 'stale')",
                to_delete,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        report.deleted = len(to_delete)
        report.reclaimed_bytes = report.reclaimable_bytes

    return report


def _collect_derivation_intervals(
    conn: sqlite3.Connection,
    head_revs: dict[tuple[str, str, str], int],
) -> tuple[dict[tuple[str, str, str], list[tuple[int, int]]], int]:
    """Build protected ``[ref_revision, head_revision]`` ranges.

    Covers:
    1. Active ``companion_heads`` rows' ``_derivation.memory`` references;
    2. ``external_source_revisions.payload.memory_refs`` references (dict/list).

    Returns ``(intervals, unreadable_count)``. When ``unreadable_count > 0``,
    callers must fail closed for opt-in non-whitelist pruning.
    """
    intervals: dict[tuple[str, str, str], list[tuple[int, int]]] = defaultdict(list)
    unreadable = 0

    keys_by_entry_id: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for key in head_revs:
        keys_by_entry_id[key[2]].append(key)

    def _add_interval(key: tuple[str, str, str], dep_rev: int) -> None:
        head_rev = head_revs.get(key)
        hi = head_rev if head_rev is not None and head_rev >= dep_rev else dep_rev
        intervals[key].append((dep_rev, hi))

    cur = conn.execute(
        """
        SELECT r.domain, r.payload
        FROM companion_heads h
        JOIN companion_revisions r
          ON r.domain = h.domain AND r.kind = h.kind
         AND r.entry_id = h.entry_id AND r.revision = h.revision
        WHERE h.allowed = 1 AND r.payload LIKE '%_derivation%'
        """
    )
    for dom, payload_raw in cur:
        if not isinstance(payload_raw, str):
            unreadable += 1
            continue
        try:
            body = json.loads(payload_raw)
        except Exception:
            unreadable += 1
            continue
        der = body.get("_derivation") if isinstance(body, dict) else None
        refs = der.get("memory") if isinstance(der, dict) else None
        if not isinstance(refs, list):
            continue
        for item in refs:
            if not isinstance(item, dict):
                continue
            dep_id = item.get("id") or item.get("memory_id") or item.get("entry_id")
            dep_kind = item.get("kind") or "memory"
            dep_rev = item.get("revision")
            if (
                not isinstance(dep_id, str)
                or not isinstance(dep_rev, int)
                or isinstance(dep_rev, bool)
            ):
                continue
            _add_interval((dom, str(dep_kind), dep_id), dep_rev)

    if _table_exists(conn, "external_source_revisions") and "payload" in _table_columns(
        conn, "external_source_revisions"
    ):
        ext_cur = conn.execute(
            "SELECT payload FROM external_source_revisions "
            "WHERE payload LIKE '%memory_refs%'"
        )
        for (payload_raw,) in ext_cur:
            if not isinstance(payload_raw, str):
                unreadable += 1
                continue
            try:
                body = json.loads(payload_raw)
            except Exception:
                unreadable += 1
                continue
            if not isinstance(body, dict):
                continue
            raw_refs = body.get("memory_refs")
            if not raw_refs:
                continue
            ref_items: list[Any]
            if isinstance(raw_refs, list):
                ref_items = raw_refs
            elif isinstance(raw_refs, dict):
                ref_items = list(raw_refs.values())
            else:
                continue
            for item in ref_items:
                if not isinstance(item, dict):
                    continue
                dep_id = (
                    item.get("memory_id") or item.get("id") or item.get("entry_id")
                )
                dep_rev = item.get("revision")
                if (
                    not isinstance(dep_id, str)
                    or not isinstance(dep_rev, int)
                    or isinstance(dep_rev, bool)
                ):
                    continue
                dep_domain = item.get("domain")
                dep_kind = item.get("kind")
                matched = False
                for key in keys_by_entry_id.get(dep_id, ()):
                    if dep_domain and key[0] != str(dep_domain):
                        continue
                    if dep_kind and key[1] != str(dep_kind):
                        continue
                    _add_interval(key, dep_rev)
                    matched = True
                if not matched and dep_domain and dep_kind:
                    _add_interval((str(dep_domain), str(dep_kind), dep_id), dep_rev)

    return intervals, unreadable


def _in_protected_interval(
    intervals: dict[tuple[str, str, str], list[tuple[int, int]]],
    key: tuple[str, str, str],
    rev: int,
) -> bool:
    for lo, hi in intervals.get(key, ()):
        if lo <= rev <= hi:
            return True
    return False


def _has_privacy_marker(payload_raw: str | None, rev: int) -> bool:
    """Conservatively return True when a payload carries any privacy/tombstone marker."""
    if not isinstance(payload_raw, str):
        return True
    try:
        if revision_invalidates(payload_raw, marker_revision=rev, ref_revision=rev):
            return True
        body = json.loads(payload_raw)
    except Exception:
        return True
    if not isinstance(body, dict):
        return True
    return bool(body.get("_privacy") or body.get("_privacy_tombstone"))


def _run_stage_d(
    conn: sqlite3.Connection,
    *,
    life_state_keep: int,
    life_state_keep_hours: float = 24.0,
    dossier_keep: int,
    accepted_input_nonhead_days: float,
    other_keep: int,
    include_other_nonhead: bool = False,
    export_pruned_gz: Path | None,
    apply: bool,
) -> StageDReport:
    report = StageDReport(include_other_nonhead=bool(include_other_nonhead))
    if not (
        _table_exists(conn, "companion_heads")
        and _table_exists(conn, "companion_revisions")
    ):
        return report

    head_keys: set[tuple[str, str, str, int]] = set()
    head_revs: dict[tuple[str, str, str], int] = {}
    for d, kind, eid, rev in conn.execute(
        "SELECT domain, kind, entry_id, revision FROM companion_heads"
    ).fetchall():
        irev = int(rev)
        head_keys.add((d, kind, eid, irev))
        head_revs[(d, kind, eid)] = irev
    report.protected_heads = len(head_keys)

    pending_affect_keys: set[tuple[str, str, int]] = set()
    if _table_exists(conn, "companion_pending_affect"):
        pending_affect_keys = set(
            conn.execute(
                "SELECT domain, entry_id, revision FROM companion_pending_affect"
            ).fetchall()
        )
    report.protected_pending_affect = len(pending_affect_keys)

    derivation_intervals: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
    unreadable_derivations = 0
    if include_other_nonhead:
        derivation_intervals, unreadable_derivations = _collect_derivation_intervals(
            conn, head_revs
        )

    now_ts = time.time()
    life_state_cutoff = now_ts - max(0.0, life_state_keep_hours) * 3600.0
    accepted_cutoff = now_ts - max(0.0, accepted_input_nonhead_days) * 86400.0
    groups: dict[tuple[str, str, str], list[tuple[int, float, int]]] = defaultdict(list)

    cur = conn.execute(
        """
        SELECT domain, kind, entry_id, revision, created_at,
               COALESCE(LENGTH(payload), 0) + COALESCE(LENGTH(source_refs), 0)
        FROM companion_revisions
        """
    )
    for d, kind, eid, rev, created_at, row_bytes in cur:
        groups[(d, kind, eid)].append((int(rev), float(created_at or 0.0), int(row_bytes or 0)))

    to_delete: list[tuple[str, str, str, int]] = []
    for (d, kind, eid), items in groups.items():
        # Newest revision first.
        items.sort(key=lambda item: item[0], reverse=True)
        for rank, (rev, created_at, row_bytes) in enumerate(items):
            if (d, kind, eid, rev) in head_keys:
                continue
            if (d, eid, rev) in pending_affect_keys:
                continue
            if not include_other_nonhead and kind not in _STAGE_D_SAFE_DEFAULT_KINDS:
                report.skipped_non_whitelist_kinds += 1
                continue
            keep = False
            if kind == "life_state":
                keep = rank < max(1, life_state_keep) or created_at >= life_state_cutoff
            elif kind == "companion_dossier":
                keep = rank < max(1, dossier_keep)
            elif kind == "accepted_input":
                keep = created_at >= accepted_cutoff
            else:
                keep = rank < max(1, other_keep)
            if keep:
                continue
            if include_other_nonhead and kind not in _STAGE_D_SAFE_DEFAULT_KINDS:
                if unreadable_derivations > 0 or _in_protected_interval(
                    derivation_intervals, (d, kind, eid), rev
                ):
                    report.protected_derivation_revs += 1
                    continue
                payload_row = conn.execute(
                    "SELECT payload FROM companion_revisions "
                    "WHERE domain = ? AND kind = ? AND entry_id = ? AND revision = ?",
                    (d, kind, eid, rev),
                ).fetchone()
                if payload_row is None or _has_privacy_marker(payload_row[0], rev):
                    report.protected_privacy_markers += 1
                    continue
            to_delete.append((d, kind, eid, rev))
            report.candidates_by_kind[kind] = report.candidates_by_kind.get(kind, 0) + 1
            report.bytes_by_kind[kind] = report.bytes_by_kind.get(kind, 0) + row_bytes
            report.reclaimable_bytes += row_bytes

    if not apply or not to_delete:
        return report

    if export_pruned_gz is not None:
        export_pruned_gz.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(export_pruned_gz, "wt", encoding="utf-8") as gz:
            for i in range(0, len(to_delete), 200):
                batch = to_delete[i : i + 200]
                for key in batch:
                    row = conn.execute(
                        "SELECT domain, kind, entry_id, revision, payload, source_refs, created_at "
                        "FROM companion_revisions "
                        "WHERE domain = ? AND kind = ? AND entry_id = ? AND revision = ?",
                        key,
                    ).fetchone()
                    if row is None:
                        continue
                    gz.write(
                        json.dumps(
                            {
                                "domain": row[0],
                                "kind": row[1],
                                "entry_id": row[2],
                                "revision": row[3],
                                "payload": row[4],
                                "source_refs": row[5],
                                "created_at": row[6],
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    report.exported_rows += 1

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "DELETE FROM companion_revisions "
            "WHERE domain = ? AND kind = ? AND entry_id = ? AND revision = ?",
            to_delete,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    report.deleted = len(to_delete)
    report.reclaimed_bytes = report.reclaimable_bytes
    return report


def _wal_size(db_path: Path) -> int:
    wal = Path(str(db_path) + "-wal")
    return wal.stat().st_size if wal.exists() else 0


def _fmt_mb(n: int | None) -> str:
    if n is None:
        return "-"
    return f"{n / (1024 * 1024):.2f} MB"


def _print_report(report: CompactionReport) -> None:
    print(f"=== compact_db_media_and_revisions ({report.mode}) ===")
    print(f"DB: {report.db_path} ({_fmt_mb(report.db_bytes_before)}, WAL {_fmt_mb(report.wal_bytes_before)})")
    print(f"Media dir: {report.media_dir}")
    if report.backup_path:
        print(f"Backup: {report.backup_path} (quick_check={report.backup_quick_check})")

    total_est = 0
    total_done = 0
    if report.stage_a is not None:
        a = report.stage_a
        total_est += a.reclaimable_bytes
        total_done += a.reclaimed_bytes
        print(
            f"[Stage A] source_revisions.assets: candidates={a.candidates} compacted={a.compacted} "
            f"reused_media={a.reused_media_files} new_media={a.new_media_files} "
            f"skipped_ref={a.skipped_referenced} skipped_hash={a.skipped_hash_mismatch} "
            f"skipped_media={a.skipped_media_verify_failed} reclaimable={_fmt_mb(a.reclaimable_bytes)} "
            f"reclaimed={_fmt_mb(a.reclaimed_bytes)}"
        )
    if report.stage_b is not None:
        b = report.stage_b
        total_est += b.reclaimable_bytes
        total_done += b.reclaimed_bytes
        print(
            f"[Stage B] numeric_embedding receipts: candidates={b.candidates} pruned={b.pruned} "
            f"already_pruned={b.already_pruned} protected_other_ns={b.protected_other_namespaces} "
            f"reclaimable={_fmt_mb(b.reclaimable_bytes)} reclaimed={_fmt_mb(b.reclaimed_bytes)}"
        )
    if report.stage_c is not None:
        c = report.stage_c
        total_est += c.reclaimable_bytes
        total_done += c.reclaimed_bytes
        print(
            f"[Stage C] companion_vector_jobs: active_cfg={str(c.active_config_hash)[:12]} ({c.active_config_source}) "
            f"old_provider={c.candidates_old_provider} old_rev={c.candidates_old_rev} "
            f"orphan={c.candidates_orphan_or_disallowed} deleted={c.deleted} "
            f"protected_inflight={c.protected_inflight_or_unknown} "
            f"reclaimable={_fmt_mb(c.reclaimable_bytes)} reclaimed={_fmt_mb(c.reclaimed_bytes)}"
        )
    if report.stage_d is not None:
        d = report.stage_d
        total_est += d.reclaimable_bytes
        total_done += d.reclaimed_bytes
        print(
            f"[Stage D] companion_revisions non-HEAD: include_other={d.include_other_nonhead} "
            f"protected_heads={d.protected_heads} protected_pending_affect={d.protected_pending_affect} "
            f"skipped_non_whitelist={d.skipped_non_whitelist_kinds} "
            f"protected_derivation={d.protected_derivation_revs} "
            f"protected_privacy={d.protected_privacy_markers} "
            f"deleted={d.deleted} exported={d.exported_rows} "
            f"reclaimable={_fmt_mb(d.reclaimable_bytes)} reclaimed={_fmt_mb(d.reclaimed_bytes)}"
        )
        for kind, cnt in sorted(
            d.candidates_by_kind.items(),
            key=lambda kv: d.bytes_by_kind.get(kv[0], 0),
            reverse=True,
        ):
            print(f"    - {kind}: {cnt} rows ({_fmt_mb(d.bytes_by_kind.get(kind, 0))})")
    print(f"TOTAL payload reclaimable={_fmt_mb(total_est)} reclaimed={_fmt_mb(total_done)}")
    if report.mode == "apply":
        print(
            f"After: DB {_fmt_mb(report.db_bytes_after)} (WAL {_fmt_mb(report.wal_bytes_after)}), "
            f"vacuum={report.vacuum_ran}, integrity_check={report.integrity_check}"
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Safe offline lossless compaction for AstrBot data_v4.db."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=_CORE_ROOT / "data" / "data_v4.db",
        help="Path to SQLite database (default: core/data/data_v4.db).",
    )
    parser.add_argument(
        "--media-dir",
        type=Path,
        default=None,
        help="Owned media directory (default: <db_dir>/companion/media).",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Backup directory for --apply snapshot (default: alongside --db).",
    )
    parser.add_argument(
        "--stages",
        default="A,B,C,D",
        help="Comma-separated stages to run from A,B,C,D (default: A,B,C,D).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Read-only plan without modifying files or DB (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Execute backup + requested compaction stages (requires stopped instance).",
    )
    parser.add_argument(
        "--vacuum",
        action="store_true",
        help="With --apply, run WAL checkpoint + VACUUM + integrity_check if >=2x free space.",
    )
    parser.add_argument("--asset-threshold", type=int, default=8192)
    parser.add_argument("--numeric-keep-hours", type=float, default=24.0)
    parser.add_argument("--stale-provider-grace-days", type=float, default=7.0)
    parser.add_argument("--active-vector-config", default=None)
    parser.add_argument("--life-state-keep", type=int, default=5)
    parser.add_argument(
        "--life-state-keep-hours",
        type=float,
        default=24.0,
        help="Minimum age window (hours) to retain life_state snapshots for time-index lookups (default: 24).",
    )
    parser.add_argument("--dossier-keep", type=int, default=5)
    parser.add_argument("--accepted-input-nonhead-days", type=float, default=1.0)
    parser.add_argument("--other-keep", type=int, default=3)
    parser.add_argument(
        "--include-other-nonhead",
        action="store_true",
        help="Opt-in high-risk flag: also prune non-HEAD rows outside (life_state, accepted_input), still protecting privacy tombstones and _derivation.memory intervals.",
    )
    parser.add_argument("--export-pruned-gz", type=Path, default=None)
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    db_path = args.db.resolve()
    if not db_path.is_file():
        print(f"ERROR: database not found: {db_path}", file=sys.stderr)
        return 2
    media_dir = (args.media_dir or (db_path.parent / "companion" / "media")).resolve()
    stages = {s.strip().upper() for s in args.stages.split(",") if s.strip()}
    invalid = stages - {"A", "B", "C", "D"}
    if invalid:
        print(f"ERROR: unknown stage(s): {sorted(invalid)}", file=sys.stderr)
        return 2
    apply = bool(args.apply)

    report = CompactionReport(
        mode="apply" if apply else "dry-run",
        db_path=str(db_path),
        media_dir=str(media_dir),
        db_bytes_before=db_path.stat().st_size,
        wal_bytes_before=_wal_size(db_path),
    )

    if apply:
        if args.vacuum:
            free = shutil.disk_usage(db_path.parent).free
            required = 2 * (report.db_bytes_before + report.wal_bytes_before)
            if free < required:
                print(
                    f"ERROR: insufficient free disk space for VACUUM "
                    f"(free={_fmt_mb(free)}, required={_fmt_mb(required)})",
                    file=sys.stderr,
                )
                return 3
        conn = _connect_rw_exclusive_check(db_path)
        try:
            backup_path, qc = _create_verified_backup(db_path, args.backup_dir)
            report.backup_path = str(backup_path)
            report.backup_quick_check = qc

            if "A" in stages:
                report.stage_a = _run_stage_a(
                    conn,
                    media_dir=media_dir,
                    asset_threshold=args.asset_threshold,
                    apply=True,
                )
            if "B" in stages:
                report.stage_b = _run_stage_b(
                    conn,
                    numeric_keep_hours=args.numeric_keep_hours,
                    apply=True,
                )
            if "C" in stages:
                report.stage_c = _run_stage_c(
                    conn,
                    active_vector_config=args.active_vector_config,
                    stale_provider_grace_days=args.stale_provider_grace_days,
                    apply=True,
                )
            if "D" in stages:
                report.stage_d = _run_stage_d(
                    conn,
                    life_state_keep=args.life_state_keep,
                    life_state_keep_hours=args.life_state_keep_hours,
                    dossier_keep=args.dossier_keep,
                    accepted_input_nonhead_days=args.accepted_input_nonhead_days,
                    other_keep=args.other_keep,
                    include_other_nonhead=args.include_other_nonhead,
                    export_pruned_gz=args.export_pruned_gz,
                    apply=True,
                )
            if args.vacuum:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("VACUUM")
                report.vacuum_ran = True
                row = conn.execute("PRAGMA integrity_check").fetchone()
                report.integrity_check = str(row[0]) if row else "unknown"
                if report.integrity_check != "ok":
                    raise RuntimeError(
                        f"Post-VACUUM integrity_check failed: {report.integrity_check}"
                    )
        finally:
            conn.close()
        report.db_bytes_after = db_path.stat().st_size
        report.wal_bytes_after = _wal_size(db_path)
    else:
        conn = _connect_ro(db_path)
        try:
            if "A" in stages:
                report.stage_a = _run_stage_a(
                    conn,
                    media_dir=media_dir,
                    asset_threshold=args.asset_threshold,
                    apply=False,
                )
            if "B" in stages:
                report.stage_b = _run_stage_b(
                    conn,
                    numeric_keep_hours=args.numeric_keep_hours,
                    apply=False,
                )
            if "C" in stages:
                report.stage_c = _run_stage_c(
                    conn,
                    active_vector_config=args.active_vector_config,
                    stale_provider_grace_days=args.stale_provider_grace_days,
                    apply=False,
                )
            if "D" in stages:
                report.stage_d = _run_stage_d(
                    conn,
                    life_state_keep=args.life_state_keep,
                    life_state_keep_hours=args.life_state_keep_hours,
                    dossier_keep=args.dossier_keep,
                    accepted_input_nonhead_days=args.accepted_input_nonhead_days,
                    other_keep=args.other_keep,
                    include_other_nonhead=args.include_other_nonhead,
                    export_pruned_gz=None,
                    apply=False,
                )
        finally:
            conn.close()

    if args.json:
        print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    else:
        _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
