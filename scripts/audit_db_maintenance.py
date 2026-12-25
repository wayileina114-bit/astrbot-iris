"""Read-only diagnostics and safe maintenance planner for AstrBot data_v4.db.

Default mode is strictly read-only (--dry-run): inspects table sizes, freelist,
companion_revisions breakdown by domain/kind, retracted source_revisions payload
bytes, and terminal external_action_jobs payload bytes, without touching the DB.
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

DEFAULT_DB = Path(
    r"D:\astrbot\launcher-data\instances\00000000-0000-0000-0000-000000000000\core\data\data_v4.db"
)


def _fmt_mb(num_bytes: float) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def inspect_database(db_path: Path) -> None:
    if not db_path.exists():
        raise SystemExit(f"Database not found: {db_path}")

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    cur = con.cursor()

    page_count = cur.execute("PRAGMA page_count").fetchone()[0]
    freelist = cur.execute("PRAGMA freelist_count").fetchone()[0]
    page_size = cur.execute("PRAGMA page_size").fetchone()[0]
    total_bytes = page_count * page_size
    free_bytes = freelist * page_size

    print(f"=== data_v4.db Diagnostics ({db_path}) ===")
    print(f"Total allocated : {_fmt_mb(total_bytes)} (page_size={page_size})")
    print(f"Freelist (VACUUM): {_fmt_mb(free_bytes)} ({freelist} pages)")
    print()

    # 1. companion_revisions breakdown by domain/kind
    cols = {r[1] for r in cur.execute("PRAGMA table_info(companion_revisions)").fetchall()}
    if {"domain", "kind", "payload"}.issubset(cols) or {"domain", "kind", "content"}.issubset(cols):
        val_col = "payload" if "payload" in cols else "content"
        print("--- companion_revisions by (domain, kind) ---")
        rows = cur.execute(
            f"""
            SELECT domain, kind, COUNT(*) AS cnt,
                   COALESCE(SUM(LENGTH(CAST({val_col} AS BLOB))), 0) AS bytes
            FROM companion_revisions
            GROUP BY domain, kind
            ORDER BY bytes DESC
            LIMIT 15
            """
        ).fetchall()
        for domain, kind, cnt, b in rows:
            print(f"  {domain:18s} | {kind:24s} | {cnt:6d} rows | {_fmt_mb(b)}")
        print()

    # 2. source_revisions vs retracted heads
    s_cols = {r[1] for r in cur.execute("PRAGMA table_info(source_revisions)").fetchall()}
    h_cols = {r[1] for r in cur.execute("PRAGMA table_info(source_heads)").fetchall()}
    if "content" in s_cols:
        total_src_rows, total_src_bytes = cur.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) FROM source_revisions"
        ).fetchone()
        print("--- source_revisions ---")
        print(f"  Total rows: {total_src_rows}, content payload: {_fmt_mb(total_src_bytes)}")
        if {"allowed", "scope", "source_id"}.issubset(h_cols) and {"scope", "source_id"}.issubset(s_cols):
            ret_rows, ret_bytes = cur.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(r.content AS BLOB))), 0)
                FROM source_revisions r
                JOIN source_heads h ON h.scope = r.scope AND h.source_id = r.source_id
                WHERE h.allowed = 0
                """
            ).fetchone()
            print(f"  Retracted (allowed=0) rows: {ret_rows}, payload: {_fmt_mb(ret_bytes)}")
        print()

    # 3. external_action_jobs breakdown by state/status
    a_cols = {r[1] for r in cur.execute("PRAGMA table_info(external_action_jobs)").fetchall()}
    status_col = "state" if "state" in a_cols else ("status" if "status" in a_cols else None)
    if status_col:
        payload_expr_parts = [
            f"COALESCE(LENGTH(CAST({c} AS BLOB)), 0)"
            for c in ("request_json", "result_json", "receipt_json", "source_refs", "payload", "request", "receipt", "result")
            if c in a_cols
        ]
        expr = " + ".join(payload_expr_parts) if payload_expr_parts else "0"
        print(f"--- external_action_jobs by {status_col} ---")
        rows = cur.execute(
            f"""
            SELECT {status_col}, COUNT(*) AS cnt, COALESCE(SUM({expr}), 0) AS bytes
            FROM external_action_jobs
            GROUP BY {status_col}
            ORDER BY bytes DESC
            """
        ).fetchall()
        for status, cnt, b in rows:
            print(f"  {str(status):18s} | {cnt:6d} rows | {_fmt_mb(b)}")
        print()

    con.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect AstrBot data_v4.db bloat safely (read-only).")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to data_v4.db")
    args = parser.parse_args()
    inspect_database(args.db)


if __name__ == "__main__":
    main()
