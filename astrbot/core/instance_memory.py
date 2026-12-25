"""Lossless read-only canonical memory capture for original-instance migration."""

import copy
import hashlib
import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

MEMORY_COMPANION_SOURCE = "astrbot-instance/memory_companion.db"
HISTORY_ARCHIVE_SOURCE = "astrbot-instance/history_archive.db"
AUTONOMOUS_SOUL_FILES_SOURCE = "astrbot-instance/autonomous_soul_files"

_FTS_SHADOW_SUFFIXES = ("_data", "_idx", "_content", "_docsize", "_config")


@dataclass(frozen=True)
class MemoryTableSnapshot:
    """Original canonical schema and typed immutable rows, never model evidence."""

    name: str
    schema: str
    columns: tuple[str, ...]
    rows: tuple[tuple, ...]


@dataclass(frozen=True)
class MemoryDatabaseSnapshot:
    """One SQLite read transaction; its digest excludes derived FTS internals."""

    tables: tuple[MemoryTableSnapshot, ...]
    digest: str


@dataclass(frozen=True)
class MemoryDomainCandidate:
    """A migration mapping candidate that confers no source/read authority."""

    memory_id: str
    domain: str | None
    reason: str | None
    session_id: str = ""


def memory_snapshot_digest(tables) -> str:
    """Hash typed canonical tables identically during capture/import/load.

    Args:
        tables: Ordered immutable canonical table snapshots.

    Returns:
        SHA256 over complete schema, column order and length-delimited row data.
    """
    digest = hashlib.sha256(b"astrbot-canonical-memory-snapshot-v1\0")
    for table in tables:
        header = json.dumps(
            [table.name, table.schema, table.columns],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        digest.update(len(header).to_bytes(8, "big"))
        digest.update(header)
        for row in table.rows:
            encoded = json.dumps(
                [
                    {"sqlite_blob_hex": item.hex()} if isinstance(item, bytes) else item
                    for item in row
                ],
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
    return digest.hexdigest()


def capture_memory_database(path: Path) -> MemoryDatabaseSnapshot:
    """Capture every canonical column without rewriting or normalizing old rows.

    Args:
        path: Existing original database. No missing database may be created.

    Returns:
        An immutable, content-addressed snapshot from one read transaction.
        Complete vectors and unknown future canonical tables remain unchanged.
        FTS virtual tables and their documented shadow tables are derived data.
    """
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Original memory database is missing: {target}")
    uri = f"file:{target.resolve().as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.execute("BEGIN")
        entries = connection.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall()
        fts_roots = {
            name
            for name, sql in entries
            if isinstance(sql, str) and "VIRTUAL TABLE" in sql.upper() and "FTS" in sql.upper()
        }
        tables: list[MemoryTableSnapshot] = []
        for name, sql in entries:
            if name in fts_roots or any(
                name.startswith(f"{root}{suffix}") and name == f"{root}{suffix}"
                for root in fts_roots
                for suffix in _FTS_SHADOW_SUFFIXES
            ):
                continue
            quoted = '"' + name.replace('"', '""') + '"'
            definition = connection.execute(f"PRAGMA table_info({quoted})").fetchall()
            columns = tuple(str(col[1]) for col in definition)
            pk_cols = [
                '"' + str(col[1]).replace('"', '""') + '"'
                for col in sorted((c for c in definition if c[5]), key=lambda c: c[5])
            ]
            order = (
                ", ".join(pk_cols)
                if pk_cols
                else ", ".join(str(idx) for idx in range(1, len(columns) + 1)) or "1"
            )
            cursor = connection.execute(f"SELECT * FROM {quoted} ORDER BY {order}")
            rows = tuple(tuple(row) for row in cursor.fetchall())
            tables.append(
                MemoryTableSnapshot(
                    name=str(name),
                    schema=str(sql or ""),
                    columns=columns,
                    rows=rows,
                )
            )
        ordered = tuple(tables)
        return MemoryDatabaseSnapshot(
            tables=ordered,
            digest=memory_snapshot_digest(ordered),
        )
    finally:
        connection.close()


def memory_domain_candidates(snapshot, conversations):
    """Resolve legacy memory rows to exact 6-tuple native companion domains.

    Args:
        snapshot: Verified MemoryDatabaseSnapshot.
        conversations: Original host pairs of exact UMO and stored persona ID.
    """
    persona_by_origin = {}
    for origin, persona in conversations:
        if (
            not isinstance(origin, str)
            or not origin
            or not isinstance(persona, str)
            or not persona
        ):
            raise ValueError("Invalid conversation persona target mapping")
        if origin in persona_by_origin and persona_by_origin[origin] != persona:
            raise ValueError("Conflicting persona mapping for conversation origin")
        persona_by_origin[origin] = persona
    memories_table = next(
        (table for table in snapshot.tables if table.name == "memories"), None
    )
    if memories_table is None:
        return ()
    results = []
    for values in memories_table.rows:
        row = dict(zip(memories_table.columns, values, strict=True))
        memory_id = str(row.get("id") or "").strip()
        session_id = str(row.get("session_id") or "").strip()
        if not memory_id:
            continue
        parts = session_id.split(":")
        if (
            len(parts) != 3
            or parts[1] not in {"FriendMessage", "GroupMessage"}
            or not all(parts)
        ):
            results.append(
                MemoryDomainCandidate(memory_id, None, "invalid_session", session_id)
            )
            continue
        scope = str(row.get("scope") or "").strip().lower()
        expected_scope = "private" if parts[1] == "FriendMessage" else "group"
        if scope and scope != expected_scope:
            results.append(
                MemoryDomainCandidate(memory_id, None, "scope_mismatch", session_id)
            )
            continue
        self_id = str(
            row.get("bot_id") or row.get("self_id") or row.get("account_id") or ""
        ).strip()
        if not self_id:
            raw_meta = row.get("metadata")
            if isinstance(raw_meta, str) and raw_meta.strip():
                try:
                    parsed_meta = json.loads(raw_meta)
                    if isinstance(parsed_meta, dict):
                        self_id = str(
                            parsed_meta.get("bot_id")
                            or parsed_meta.get("self_id")
                            or ""
                        ).strip()
                except ValueError:
                    pass
        if not self_id:
            results.append(
                MemoryDomainCandidate(memory_id, None, "account_unknown", session_id)
            )
            continue
        persona = persona_by_origin.get(session_id)
        if not persona:
            results.append(
                MemoryDomainCandidate(memory_id, None, "persona_unknown", session_id)
            )
            continue
        domain = json.dumps(
            ["aiocqhttp", parts[0], self_id, persona, parts[1], parts[2]],
            separators=(",", ":"),
        )
        results.append(MemoryDomainCandidate(memory_id, domain, None, session_id))
    return tuple(results)


@dataclass(frozen=True)
class InstanceMemorySnapshot:
    """Detached fingerprinted snapshot of legacy companion memory tables."""

    _document: dict = field(repr=False)
    sha256: str = ""

    @property
    def document(self) -> dict:
        return copy.deepcopy(self._document)


def capture_instance_memory(root, *, previous_state=None) -> InstanceMemorySnapshot:
    """Inspect legacy memory database availability without modifying source data."""
    if previous_state is not None and not isinstance(previous_state, Mapping):
        raise ValueError("previous_state must be a mapping when provided")
    base = Path(root).resolve()
    digests = (
        dict(previous_state.get("digests", {}))
        if isinstance(previous_state, Mapping)
        else {}
    )
    legacy_db = (
        base / "data/plugin_data/astrbot_plugin_memory_companion/memory_companion.db"
    )
    doc = {
        "schema": "astrbot.instance.memory.v1",
        "legacy_db_present": legacy_db.is_file(),
        "digests": digests,
        "memory_access": {"rules": [], "policies": []},
    }
    encoded = json.dumps(
        doc, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return InstanceMemorySnapshot(
        _document=doc, sha256=hashlib.sha256(encoded).hexdigest()
    )
