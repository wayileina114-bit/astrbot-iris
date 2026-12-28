"""Dedicated, lazy WAL store for companion soul state.

No SQLModel declarations or connections to ``data_v4.db`` live here. Readers
filter scope in SQL and retain a second Python check as defence in depth.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path
from time import perf_counter as _perf_counter
from typing import TypeVar

from astrbot.core.companion.desk_io import desk_read
from astrbot.core.companion.projection_timing import current_timing
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

T = TypeVar("T")
_MOOD_HISTORY_CAP = 48
_VITALITY_EVENT_CAP = 200

_DREAM_CARDS_TABLE = """
CREATE TABLE IF NOT EXISTS dream_cards (
    dream_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL, day_key TEXT NOT NULL,
    title TEXT NOT NULL CHECK (length(title) <= 80),
    narrative TEXT NOT NULL CHECK (length(narrative) <= 320),
    atmosphere_tags_json TEXT NOT NULL DEFAULT '[]', source_memory_ids_json TEXT NOT NULL DEFAULT '[]',
    aesthetic_tags_json TEXT NOT NULL DEFAULT '[]', art_sha256 TEXT NOT NULL DEFAULT '',
    shown_on_desk INTEGER NOT NULL DEFAULT 0 CHECK (shown_on_desk IN (0,1)),
    shared_in_dm INTEGER NOT NULL DEFAULT 0 CHECK (shared_in_dm IN (0,1)),
    scope_tag TEXT NOT NULL DEFAULT 'owner_private' CHECK (scope_tag = 'owner_private'),
    created_at REAL NOT NULL, expires_at REAL NOT NULL
)
"""
_DREAM_CARDS_INDEX = "CREATE INDEX IF NOT EXISTS idx_dream_cards_persona_day ON dream_cards (persona_id,day_key DESC)"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mood_state (
    persona_id TEXT PRIMARY KEY,
    warmth REAL NOT NULL DEFAULT 0.65 CHECK (warmth BETWEEN 0.0 AND 1.0),
    energy REAL NOT NULL DEFAULT 0.65 CHECK (energy BETWEEN 0.0 AND 1.0),
    curiosity REAL NOT NULL DEFAULT 0.60 CHECK (curiosity BETWEEN 0.0 AND 1.0),
    pout_level REAL NOT NULL DEFAULT 0.05 CHECK (pout_level BETWEEN 0.0 AND 1.0),
    owner_fatigue_est REAL NOT NULL DEFAULT 0.20 CHECK (owner_fatigue_est BETWEEN 0.0 AND 1.0),
    restraint_mode TEXT NOT NULL DEFAULT 'normal'
        CHECK (restraint_mode IN ('normal', 'gentle_brief', 'playful', 'sleepy_cozy')),
    last_updated_ts REAL NOT NULL,
    last_owner_msg_ts REAL NOT NULL DEFAULT 0.0,
    scope_tag TEXT NOT NULL DEFAULT 'owner_private' CHECK (scope_tag = 'owner_private')
);
CREATE TABLE IF NOT EXISTS mood_history (
    history_id INTEGER PRIMARY KEY,
    persona_id TEXT NOT NULL,
    warmth REAL NOT NULL,
    energy REAL NOT NULL,
    curiosity REAL NOT NULL,
    pout_level REAL NOT NULL,
    owner_fatigue_est REAL NOT NULL,
    restraint_mode TEXT NOT NULL,
    last_updated_ts REAL NOT NULL,
    last_owner_msg_ts REAL NOT NULL,
    scope_tag TEXT NOT NULL DEFAULT 'owner_private' CHECK (scope_tag = 'owner_private')
);
CREATE INDEX IF NOT EXISTS idx_mood_history_persona_time
    ON mood_history (persona_id,scope_tag,last_updated_ts DESC,history_id DESC);
CREATE TABLE IF NOT EXISTS vitality_event_dedupe (
    persona_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    applied_ts REAL NOT NULL,
    PRIMARY KEY (persona_id, event_id)
);
CREATE TABLE IF NOT EXISTS obsession_arcs (
    arc_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL, topic TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('discovery','tinkering','struggle','breakthrough','showcase','completed','abandoned')),
    intensity REAL NOT NULL DEFAULT 0.5 CHECK (intensity BETWEEN 0.0 AND 1.0),
    notes_json TEXT NOT NULL DEFAULT '[]', artifacts_json TEXT NOT NULL DEFAULT '[]',
    last_action_id TEXT NOT NULL DEFAULT '',
    scope_tag TEXT NOT NULL DEFAULT 'public_life' CHECK (scope_tag IN ('public_life','owner_private')),
    started_at REAL NOT NULL, stage_updated_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obsession_active ON obsession_arcs (persona_id,stage,scope_tag,expires_at);
CREATE TABLE IF NOT EXISTS aesthetic_ledger (
    persona_id TEXT NOT NULL,
    tag TEXT NOT NULL CHECK (tag <> ''),
    category TEXT NOT NULL CHECK (category IN ('lighting','palette','composition','mood','texture','style')),
    weight REAL NOT NULL DEFAULT 1.0 CHECK (weight >= 0.0),
    hit_count INTEGER NOT NULL DEFAULT 1 CHECK (hit_count >= 1),
    source_pids_json TEXT NOT NULL DEFAULT '[]', last_seen_ts REAL NOT NULL,
    last_used_ts REAL NOT NULL DEFAULT 0.0,
    suppressed INTEGER NOT NULL DEFAULT 0 CHECK (suppressed IN (0,1)),
    scope_tag TEXT NOT NULL DEFAULT 'public_life' CHECK (scope_tag = 'public_life'),
    PRIMARY KEY (persona_id,tag)
);
CREATE TABLE IF NOT EXISTS aesthetic_reflections (
    job_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL,
    injected_tags_json TEXT NOT NULL DEFAULT '[]', art_sha256 TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT 'neutral' CHECK (verdict IN ('keep','boost','dampen','neutral')),
    note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 240),
    scope_tag TEXT NOT NULL DEFAULT 'public_life' CHECK (scope_tag = 'public_life'),
    created_at REAL NOT NULL
);
""" + _DREAM_CARDS_TABLE + ";\n" + _DREAM_CARDS_INDEX + ";\n" + """
CREATE TABLE IF NOT EXISTS sleep_digests (
    persona_id TEXT NOT NULL, domain_hash TEXT NOT NULL,
    scope_tag TEXT NOT NULL CHECK (scope_tag IN ('owner_private','public_group','public_life')),
    digest_text TEXT NOT NULL, digest_hash TEXT NOT NULL,
    memory_count INTEGER NOT NULL DEFAULT 0, atmosphere_summary_json TEXT NOT NULL DEFAULT '{}',
    built_at REAL NOT NULL, valid_until REAL NOT NULL,
    PRIMARY KEY (persona_id,domain_hash)
);
CREATE TABLE IF NOT EXISTS group_radar (
    event_hash TEXT PRIMARY KEY, persona_id TEXT NOT NULL,
    source_group_id TEXT NOT NULL, source_group_name TEXT NOT NULL DEFAULT '',
    summary_text TEXT NOT NULL CHECK (length(summary_text) <= 200),
    vibe_tag TEXT NOT NULL DEFAULT 'casual',
    scope_tag TEXT NOT NULL DEFAULT 'public_group' CHECK (scope_tag = 'public_group'),
    consumed_in_dm INTEGER NOT NULL DEFAULT 0 CHECK (consumed_in_dm IN (0,1)),
    created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_radar_fresh ON group_radar (persona_id,consumed_in_dm,expires_at DESC);
CREATE TABLE IF NOT EXISTS group_radar_sources (
    event_hash TEXT NOT NULL,
    persona_id TEXT NOT NULL,
    source_scope TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_revision TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (event_hash, source_scope, source_id)
);
CREATE INDEX IF NOT EXISTS idx_group_radar_sources_hash ON group_radar_sources (event_hash);
CREATE TABLE IF NOT EXISTS desk_objects (
    object_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL, kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}',
    x REAL NOT NULL DEFAULT 0.5, y REAL NOT NULL DEFAULT 0.5, z_index INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0,1)),
    scope_tag TEXT NOT NULL DEFAULT 'owner_private' CHECK (scope_tag = 'owner_private'),
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS desk_inbox (
    item_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL,
    sender_role TEXT NOT NULL CHECK (sender_role IN ('owner','companion','system')),
    kind TEXT NOT NULL, content_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'unread' CHECK (status IN ('unread','seen','acted','archived')),
    scope_tag TEXT NOT NULL DEFAULT 'owner_private' CHECK (scope_tag = 'owner_private'),
    created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_desk_inbox_status ON desk_inbox (persona_id,status,created_at DESC);
CREATE TABLE IF NOT EXISTS ambient_state (
    persona_id TEXT NOT NULL, signal_key TEXT NOT NULL,
    value_json TEXT NOT NULL DEFAULT '{}', source TEXT NOT NULL DEFAULT 'internal',
    scope_tag TEXT NOT NULL DEFAULT 'owner_private' CHECK (scope_tag IN ('owner_private','public_life')),
    observed_at REAL NOT NULL, expires_at REAL NOT NULL,
    PRIMARY KEY (persona_id,signal_key)
);
"""


# The desk projection and the individual readers share scope filters and ordering.
_MOOD_ROWS = "SELECT * FROM mood_state WHERE persona_id=? AND scope_tag='owner_private'"
_ARC_ROWS = (
    "SELECT * FROM obsession_arcs WHERE persona_id=? AND stage NOT IN ('completed','abandoned') "
    "AND expires_at>? AND scope_tag IN ({allowed}) ORDER BY started_at"
)
_GENE_ROWS = "SELECT * FROM aesthetic_ledger WHERE persona_id=? AND scope_tag='public_life'"
_DREAM_ROWS = "SELECT * FROM dream_cards WHERE persona_id=? AND scope_tag='owner_private' AND expires_at>?"
_DREAM_ORDER = " ORDER BY created_at DESC, dream_id DESC LIMIT ?"
_OBJECT_ROWS = (
    "SELECT * FROM desk_objects WHERE persona_id=? AND scope_tag='owner_private' "
    "ORDER BY z_index,updated_at DESC LIMIT ?"
)
_INBOX_ROWS = (
    "SELECT * FROM desk_inbox WHERE persona_id=? AND scope_tag='owner_private' "
    "AND expires_at>? ORDER BY created_at DESC LIMIT ?"
)


class SoulStateStore:
    """Lazy SQLite owner; all public CRUD methods are safe to await."""

    DEFAULT_PATH = Path("data/companion_soul/soul_state.db")
    RETENTION_CAPS = {
        "group_radar": 5,
        "dream_cards": 30,
        "aesthetic_ledger": 120,
        "aesthetic_reflections": 100,
        "obsession_arcs": 24,
        "desk_inbox": 50,
        "desk_objects": 60,
    }
    TTLS = {
        "group_radar": 24 * 3600,
        "dream_cards": 30 * 86400,
        "sleep_digests": 24 * 3600,
        "desk_inbox": 30 * 86400,
        "ambient_state": 60 * 86400,
    }

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = (
            Path(db_path)
            if db_path is not None
            else Path(get_astrbot_data_path()) / "companion_soul" / "soul_state.db"
        )
        self.browse_only_ids: set[str] = set()
        self.desk_snapshot_path = self.db_path.parent / "desk_hub.json"
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._closing = False
        self._io_lock = threading.Lock()
        self._io_counters = {
            op: {"finished": 0, "errors": 0, "cancelled": 0, "fallbacks": {},
                 "last_ms": {}, "max_ms": {}, "total_ms": {}}
            for op in ("read", "write")
        }

    def _ensure_conn(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(
                    str(self.db_path), timeout=10, isolation_level=None,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA synchronous = NORMAL")
                    conn.execute("PRAGMA busy_timeout = 5000")
                    conn.execute("PRAGMA foreign_keys = ON")
                    conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                    conn.executescript(_SCHEMA)
                    self._normalize_persona_ids(conn)
                except BaseException:
                    conn.close()
                    raise
                self._conn = conn
            return self._conn

    @staticmethod
    def _normalize_persona_ids(conn: sqlite3.Connection) -> None:
        """Migrate prompt-sized/ownership IDs inside soul_state.db only.

        Invalid rows are folded into ``default``. UPDATE OR IGNORE protects
        primary/unique keys; rows left behind by those conflicts are removed,
        making the migration idempotent and restart-safe.
        """
        tables = (
            "mood_state", "mood_history", "obsession_arcs", "aesthetic_ledger",
            "aesthetic_reflections", "dream_cards", "sleep_digests",
            "group_radar", "desk_objects", "desk_inbox", "ambient_state",
        )
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in tables:
                migrated = conn.execute(
                    f"UPDATE OR IGNORE {table} SET persona_id='default' "
                    "WHERE persona_id='owner' OR length(persona_id)>64"
                ).rowcount
                if table == "mood_history" and migrated:
                    SoulStateStore._prune_mood_history(conn, "default")
                conn.execute(
                    f"DELETE FROM {table} "
                    "WHERE persona_id='owner' OR length(persona_id)>64"
                )
            if any(index[3] == "u" for index in conn.execute("PRAGMA index_list(dream_cards)")):
                # Preserve IDs and pin state when removing the pre-REM daily constraint.
                conn.execute("ALTER TABLE dream_cards RENAME TO dream_cards_legacy")
                conn.execute(_DREAM_CARDS_TABLE)
                conn.execute("INSERT INTO dream_cards SELECT * FROM dream_cards_legacy")
                conn.execute("DROP TABLE dream_cards_legacy")
                conn.execute(_DREAM_CARDS_INDEX)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    @contextmanager
    def transaction(self, *, read_only: bool = False):
        with self._lock:
            conn = self._ensure_conn()
            conn.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            try:
                yield conn
                if read_only:
                    conn.rollback()
                else:
                    conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def io_snapshot(self) -> dict:
        """Return bounded per-store counters without paths, SQL, identifiers or error text.

        Cancellation counts waiters. An already running worker may also finish.
        """
        with self._io_lock:
            return {
                op: {
                    **counters,
                    "fallbacks": counters["fallbacks"].copy(),
                    **{
                        key: {k: round(v, 3) for k, v in counters[key].items()}
                        for key in ("last_ms", "max_ms", "total_ms")
                    },
                }
                for op, counters in self._io_counters.items()
            }

    def _run_locked(
        self, fn: Callable[[sqlite3.Connection], T], *, read_only: bool = False,
        timing: dict | None = None,
    ) -> T:
        waiting = _perf_counter()
        with self._lock:
            if timing is not None:
                timing["lock"] = (_perf_counter() - waiting) * 1000
            with self.transaction(read_only=read_only) as conn:
                return fn(conn)

    def _io_worker(self, fn, op, submitted):
        started = _perf_counter()
        sample = {"queue": (started - submitted) * 1000, "lock": 0.0, "callback": 0.0}

        def measured(conn):
            before = _perf_counter()
            try:
                return fn(conn)
            finally:
                sample["callback"] += (_perf_counter() - before) * 1000

        failed = True
        try:
            if op == "read":
                result = self._run_readonly_sync(measured, timing=sample)
            else:
                result = self._run_locked(measured, timing=sample)
            failed = False
            return result
        finally:
            sample["worker"] = (_perf_counter() - started) * 1000
            if op == "read" and (timing := current_timing()):
                timing.values["soul_queue_ms"] += sample["queue"]
                timing.values["soul_worker_ms"] += sample["worker"]
            reason = sample.pop("fallback", None)
            with self._io_lock:
                counters = self._io_counters[op]
                counters["finished"] += 1
                counters["errors"] += int(failed)
                if reason:
                    counts = counters["fallbacks"]
                    counts[reason] = counts.get(reason, 0) + 1
                counters["last_ms"] = sample
                for key, duration in sample.items():
                    maxima, totals = counters["max_ms"], counters["total_ms"]
                    maxima[key] = max(maxima.get(key, 0.0), duration)
                    totals[key] = totals.get(key, 0.0) + duration

    async def _submit_io(self, fn, op, *, offload=None):
        try:
            submit = offload or asyncio.to_thread
            return await submit(self._io_worker, fn, op, _perf_counter())
        except asyncio.CancelledError:
            with self._io_lock:
                self._io_counters[op]["cancelled"] += 1
            raise

    async def run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return await self._submit_io(fn, "write")

    def _run_readonly_sync(
        self, fn: Callable[[sqlite3.Connection], T], *, timing: dict | None = None
    ) -> T:
        reason = "memory" if str(self.db_path) == ":memory:" else "missing_file"
        try:
            conn = self.readonly_connection()
        except sqlite3.OperationalError:
            conn = None
            reason = "open_failed"
        if conn is not None:
            try:
                conn.execute("BEGIN")
                try:
                    return fn(conn)
                finally:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                for token, label in (
                    ("no such table", "missing_table"), ("unable to open", "open_failed"),
                    ("wal", "wal"), ("readonly", "readonly"),
                    ("locked", "locked"), ("busy", "busy"),
                ):
                    if token in msg:
                        reason = label
                        break
                else:
                    raise
            finally:
                conn.close()
        if timing is not None:
            timing["fallback"] = reason
        return self._run_locked(fn, read_only=True, timing=timing)

    async def run_readonly(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return await self._submit_io(fn, "read")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    async def aclose(self) -> None:
        """Close the store off the event loop so an in-flight worker lock never hangs asyncio."""
        await asyncio.to_thread(self.close)

    def readonly_connection(self) -> sqlite3.Connection | None:
        """Open an existing database without creating, migrating, or taking the writer lock."""
        if str(self.db_path) == ":memory:" or not self.db_path.is_file():
            return None
        conn = sqlite3.connect(
            self.db_path.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=5,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def prune_expired(conn: sqlite3.Connection, now: float) -> dict[str, int]:
        removed = {}
        for table, ttl in SoulStateStore.TTLS.items():
            expiry_column = "valid_until" if table == "sleep_digests" else "expires_at"
            removed[table] = conn.execute(
                f"DELETE FROM {table} WHERE {expiry_column} <= ?", (now,)
            ).rowcount
        # Runaway old active arcs expire even if their timestamp was not advanced.
        removed["obsession_arcs"] = removed.get("obsession_arcs", 0) + conn.execute(
            "UPDATE obsession_arcs SET stage='abandoned' WHERE stage NOT IN ('completed','abandoned') AND expires_at <= ?",
            (now,),
        ).rowcount
        # Caps are per persona so one character cannot evict another's state.
        for table, cap in SoulStateStore.RETENTION_CAPS.items():
            if table == "group_radar":
                continue
            personas = conn.execute(f"SELECT DISTINCT persona_id FROM {table}").fetchall()
            for row in personas:
                pid = row[0]
                count = conn.execute(f"SELECT count(*) FROM {table} WHERE persona_id=?", (pid,)).fetchone()[0]
                if count > cap:
                    if table == "aesthetic_ledger":
                        order = "weight * exp(-max(0, ? - last_seen_ts) / 1209600.0) DESC, tag"
                        params = (pid, now, cap)
                    elif table == "obsession_arcs":
                        order = "expires_at DESC"
                        params = (pid, cap)
                    elif table == "dream_cards":
                        order = "created_at DESC, rowid DESC"
                        params = (pid, cap)
                    elif table == "desk_objects":
                        order = "pinned DESC, updated_at DESC, rowid DESC"
                        params = (pid, cap)
                    elif table in ("aesthetic_reflections", "desk_inbox"):
                        order = "created_at DESC, rowid DESC"
                        params = (pid, cap)
                    else:
                        order = "updated_at DESC"
                        params = (pid, cap)
                    removed[table] = removed.get(table, 0) + conn.execute(
                        f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE persona_id=? ORDER BY {order} LIMIT -1 OFFSET ?)",
                        params,
                    ).rowcount
        return removed

    @staticmethod
    def _select_rows(conn, sql, params, scope):
        result = [dict(row) for row in conn.execute(sql, params).fetchall()]
        if scope is not None:
            result = [row for row in result if row.get("scope_tag") == scope]
        return result

    async def _get(self, sql: str, params: tuple = (), *, scope: str | None = None):
        return await self.run_readonly(lambda c: self._select_rows(c, sql, params, scope))

    async def read_owner_desk_snapshot(
        self, persona_id: str, *, inbox_limit: int, read_ritual_limits: Callable,
        observatory: bool = False,
    ) -> dict:
        """Project one authorized desk request on one snapshot, without retaining rows.

        The caller supplies the synchronous, owner-scoped ritual query. No external
        activity, rendering or JSON-file reads run inside the database transaction.
        """
        limit = max(1, min(int(inbox_limit), 100))

        def read(conn):
            now = time.time()

            def rows(sql, params, scope="owner_private"):
                return self._decode(self._select_rows(conn, sql, params, scope))

            moods = rows(_MOOD_ROWS, (persona_id,))
            return {
                "mood": moods[0] if moods else {},
                "ritual": read_ritual_limits(conn),
                "arcs": rows(
                    _ARC_ROWS.format(allowed="'public_life','owner_private'"),
                    (persona_id, now), None,
                ),
                "dreams": []
                if observatory
                else rows(_DREAM_ROWS + _DREAM_ORDER, (persona_id, now, 3)),
                "genes": []
                if observatory
                else rows(
                    _GENE_ROWS + " AND suppressed=0 ORDER BY weight DESC, tag LIMIT 24",
                    (persona_id,), "public_life",
                ),
                "objects": rows(_OBJECT_ROWS, (persona_id, 100)),
                "inbox": rows(_INBOX_ROWS, (persona_id, now, limit)),
            }

        return await self.run_readonly(read)

    async def read_turn_view_snapshot(
        self,
        persona_id: str,
        *,
        include_owner_private: bool,
        now: float | None = None,
    ) -> tuple[dict | None, list[dict]]:
        """Read turn-view mood (owner-private only) and active obsessions in one read-only pass."""
        allowed = "'public_life','owner_private'" if include_owner_private else "'public_life'"
        arc_sql = _ARC_ROWS.format(allowed=allowed)

        def read(conn):
            ts = time.time() if now is None else now
            mood_rows = (
                self._decode(self._select_rows(conn, _MOOD_ROWS, (persona_id,), "owner_private"))
                if include_owner_private
                else []
            )
            arcs = self._decode(
                self._select_rows(
                    conn,
                    arc_sql,
                    (persona_id, ts),
                    None if include_owner_private else "public_life",
                )
            )
            return (mood_rows[0] if mood_rows else None), arcs

        return await self.run_readonly(read)

    def _decode(self, rows: list[dict]) -> list[dict]:
        if self.browse_only_ids and rows and "arc_id" in rows[0]:
            rows = [
                row
                for row in rows
                if row.get("stage") != "discovery"
                or row.get("arc_id") not in self.browse_only_ids
            ]
        for row in rows:
            for key, value in list(row.items()):
                if key.endswith("_json") and isinstance(value, str):
                    try:
                        decoded = json.loads(value)
                        if key == "atmosphere_summary_json" and isinstance(decoded, dict):
                            deps = decoded.pop("_deps", None)
                            if isinstance(deps, dict):
                                row["memory_ids"] = list(deps.get("memory_ids") or ())
                                row["memory_refs"] = list(deps.get("memory_refs") or ())
                                if isinstance(deps.get("dream_retry_at"), (float, int)) and isinstance(deps.get("dream_failures"), int):
                                    row["dream_retry_at"] = deps["dream_retry_at"]
                                    row["dream_failures"] = deps["dream_failures"]
                                if isinstance(deps.get("memory_versions"), list):
                                    row["memory_versions"] = list(deps["memory_versions"])
                                if isinstance(deps.get("continuity_keys"), list):
                                    row["continuity_keys"] = list(deps["continuity_keys"])
                                if isinstance(deps.get("continuity_members"), dict):
                                    row["continuity_members"] = dict(deps["continuity_members"])
                                if isinstance(deps.get("domain"), str):
                                    row["digest_domain"] = deps["domain"]
                        row[key] = decoded
                        if key.endswith("_json"):
                            row.setdefault(key[:-5], decoded)
                    except (ValueError, TypeError):
                        row[key] = {}
        return rows

    async def get_mood_state(self, persona_id: str) -> dict | None:
        rows = await self._get(_MOOD_ROWS, (persona_id,), scope="owner_private")
        return rows[0] if rows else None

    @staticmethod
    def _prune_mood_history(conn: sqlite3.Connection, persona_id: str) -> None:
        conn.execute(
            """DELETE FROM mood_history WHERE history_id IN (
                SELECT history_id FROM mood_history
                WHERE persona_id=? AND scope_tag='owner_private'
                ORDER BY last_updated_ts DESC, history_id DESC LIMIT -1 OFFSET ?
            )""",
            (persona_id, _MOOD_HISTORY_CAP),
        )

    def _write_mood_state(self, conn: sqlite3.Connection, state: dict) -> dict:
        values = tuple(state[key] for key in (
            "persona_id", "warmth", "energy", "curiosity", "pout_level",
            "owner_fatigue_est", "restraint_mode", "last_updated_ts", "last_owner_msg_ts",
        )) + ("owner_private",)
        conn.execute(
            """INSERT INTO mood_state (persona_id,warmth,energy,curiosity,pout_level,owner_fatigue_est,
            restraint_mode,last_updated_ts,last_owner_msg_ts,scope_tag) VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(persona_id) DO UPDATE SET warmth=excluded.warmth,energy=excluded.energy,
            curiosity=excluded.curiosity,pout_level=excluded.pout_level,owner_fatigue_est=excluded.owner_fatigue_est,
            restraint_mode=excluded.restraint_mode,last_updated_ts=excluded.last_updated_ts,
            last_owner_msg_ts=excluded.last_owner_msg_ts""",
            values,
        )
        conn.execute(
            """INSERT INTO mood_history (persona_id,warmth,energy,curiosity,pout_level,owner_fatigue_est,
            restraint_mode,last_updated_ts,last_owner_msg_ts,scope_tag) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            values,
        )
        self._prune_mood_history(conn, values[0])
        return state

    async def save_mood_state(self, state: dict) -> dict:
        return await self.run(lambda conn: self._write_mood_state(conn, state))

    async def update_mood_state(
        self,
        persona_id: str,
        update: Callable[[dict | None], dict | None],
        *,
        vitality_event: tuple[str, str, float] | None = None,
    ) -> dict | None:
        """Update a mood from the current row within a single write transaction.

        Args:
            persona_id: Identity of the mood row.
            update: Synchronous transformation, or None return to skip the write.
            vitality_event: Optional (id, kind, applied timestamp) for dedupe.

        Returns:
            The saved state, the current state on replay, or None if no row exists.
        """
        def write(conn):
            row = conn.execute(
                "SELECT * FROM mood_state WHERE persona_id=? AND scope_tag='owner_private'",
                (persona_id,),
            ).fetchone()
            previous = dict(row) if row else None
            if vitality_event is not None:
                event_id, kind, applied_ts = vitality_event
                inserted = conn.execute(
                    """INSERT INTO vitality_event_dedupe (persona_id,event_id,kind,applied_ts)
                    VALUES (?,?,?,?) ON CONFLICT(persona_id,event_id) DO NOTHING""",
                    (persona_id, event_id, kind, applied_ts),
                ).rowcount
                if not inserted:
                    return previous
                conn.execute(
                    """DELETE FROM vitality_event_dedupe WHERE rowid IN (
                        SELECT rowid FROM vitality_event_dedupe WHERE persona_id=?
                        ORDER BY rowid DESC LIMIT -1 OFFSET ?
                    )""",
                    (persona_id, _VITALITY_EVENT_CAP),
                )
            state = update(previous)
            if state is None:
                return previous
            state["persona_id"] = persona_id
            if vitality_event is not None:
                state["scope_tag"] = "owner_private"
            return self._write_mood_state(conn, state)

        return await self.run(write)

    async def get_mood_history(self, persona_id: str, limit: int = 32) -> list[dict]:
        """Return the latest owner-private snapshots in chronological order."""
        rows = await self._get(
            """SELECT * FROM mood_history WHERE persona_id=? AND scope_tag='owner_private'
            ORDER BY last_updated_ts DESC, history_id DESC LIMIT ?""",
            (persona_id, max(0, min(int(limit), _MOOD_HISTORY_CAP))),
            scope="owner_private",
        )
        return rows[::-1]

    async def list_active_obsessions(self, persona_id: str, *, include_owner_private: bool = True, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        allowed = "'public_life'" + (",'owner_private'" if include_owner_private else "")
        rows = await self._get(
            _ARC_ROWS.format(allowed=allowed),
            (persona_id, now),
        )
        return self._decode(rows)

    async def list_aesthetic_genes(self, persona_id: str, *, include_suppressed: bool = False) -> list[dict]:
        sql = _GENE_ROWS
        if not include_suppressed:
            sql += " AND suppressed=0"
        return self._decode(await self._get(sql + " ORDER BY weight DESC, tag", (persona_id,), scope="public_life"))

    async def list_dream_cards(
        self, persona_id: str, *, limit: int = 30, now: float | None = None,
        id_prefix: str | None = None, dream_ids=None,
    ) -> list[dict]:
        now = time.time() if now is None else now
        sql = _DREAM_ROWS
        params = (persona_id, now)
        if dream_ids is not None:
            sql += " AND dream_id IN (SELECT value FROM json_each(?))"
            params += (json.dumps(list(dream_ids)),)
        if id_prefix is not None:
            sql += " AND substr(dream_id, 1, ?) = ? AND created_at <= ?"
            params += (len(id_prefix), id_prefix, now)
        rows = await self._get(
            sql + _DREAM_ORDER,
            (*params, max(1, min(int(limit), 100))), scope="owner_private",
        )
        return self._decode(rows)

    async def get_latest_sleep_digest(self, persona_id: str, domain_hash: str, *, viewer_scope: str = "owner_private", now: float | None = None) -> dict | None:
        if viewer_scope not in {"owner_private", "public_life", "public_group"}:
            return None
        now = time.time() if now is None else now
        rows = await self._get("SELECT * FROM sleep_digests WHERE persona_id=? AND domain_hash=? AND scope_tag=? AND valid_until>?", (persona_id, domain_hash, viewer_scope, now), scope=viewer_scope)
        return self._decode(rows)[0] if rows else None

    async def delete_sleep_digest(
        self, persona_id: str, domain_hash: str, *, viewer_scope: str | None = None
    ) -> int:
        """Delete a cached sleep digest row so revoked fragments cannot be served again."""
        def write(conn):
            if viewer_scope:
                return conn.execute(
                    "DELETE FROM sleep_digests WHERE persona_id=? AND domain_hash=? AND scope_tag=?",
                    (persona_id, domain_hash, viewer_scope),
                ).rowcount
            return conn.execute(
                "DELETE FROM sleep_digests WHERE persona_id=? AND domain_hash=?",
                (persona_id, domain_hash),
            ).rowcount

        return await self.run(write)

    async def list_desk_objects(self, persona_id: str, *, limit: int = 100) -> list[dict]:
        rows = await self._get(_OBJECT_ROWS, (persona_id, max(1, min(int(limit), 500))), scope="owner_private")
        return self._decode(rows)

    async def upsert_desk_object(self, object_id: str, persona_id: str, *, kind: str, title: str = "", payload: dict | None = None, x: float = 0.5, y: float = 0.5, z_index: int = 0, pinned: bool = False, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        payload = payload or {}
        def write(conn):
            conn.execute(
                """INSERT INTO desk_objects VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(object_id) DO UPDATE SET kind=excluded.kind,title=excluded.title,
                payload_json=excluded.payload_json,x=excluded.x,y=excluded.y,z_index=excluded.z_index,
                pinned=excluded.pinned,updated_at=excluded.updated_at WHERE desk_objects.persona_id=excluded.persona_id
                AND desk_objects.scope_tag='owner_private'""",
                (object_id, persona_id, kind, title[:80], json.dumps(payload, ensure_ascii=False), float(x), float(y), int(z_index), int(bool(pinned)), "owner_private", now),
            )
            return {"object_id": object_id, "persona_id": persona_id, "kind": kind, "title": title[:80], "payload": payload, "x": x, "y": y, "z_index": z_index, "pinned": int(bool(pinned)), "scope_tag": "owner_private", "updated_at": now}
        return await self.run(write)

    async def update_desk_object(self, object_id: str, persona_id: str, **changes) -> bool:
        allowed = {"kind", "title", "payload", "x", "y", "z_index", "pinned"}
        values = {key: value for key, value in changes.items() if key in allowed}
        if "payload" in values:
            values["payload_json"] = json.dumps(values.pop("payload") or {}, ensure_ascii=False)
        if "pinned" in values:
            values["pinned"] = int(bool(values["pinned"]))
        if not values:
            return False
        values["updated_at"] = time.time()
        assignments = ",".join(f"{key}=?" for key in values)
        def write(conn):
            return conn.execute(f"UPDATE desk_objects SET {assignments} WHERE object_id=? AND persona_id=? AND scope_tag='owner_private'", (*values.values(), object_id, persona_id)).rowcount > 0
        return await self.run(write)

    async def delete_desk_object(self, object_id: str, persona_id: str) -> bool:
        def remove(conn):
            # The inbox and the life mirror must not outlive a withdrawn source.
            conn.execute(
                "DELETE FROM desk_inbox WHERE item_id=? AND persona_id=? AND scope_tag='owner_private'",
                (object_id, persona_id),
            )
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='life_facts'").fetchone():
                conn.execute(
                    "DELETE FROM life_facts WHERE source_ref=? AND persona_id=? AND kind='desk_note'",
                    (object_id, persona_id),
                )
            return conn.execute(
                "DELETE FROM desk_objects WHERE object_id=? AND persona_id=? AND scope_tag='owner_private'",
                (object_id, persona_id),
            ).rowcount > 0

        return await self.run(remove)

    async def add_desk_inbox(self, item_id: str, persona_id: str, *, sender_role: str, kind: str, content: dict | None = None, now: float | None = None, ttl: float | None = None) -> dict:
        now = time.time() if now is None else now
        ttl = self.TTLS["desk_inbox"] if ttl is None else ttl
        row = {"item_id": item_id, "persona_id": persona_id, "sender_role": sender_role, "kind": kind, "content": content or {}, "scope_tag": "owner_private", "created_at": now, "expires_at": now + ttl}
        await self.run(lambda conn: conn.execute("INSERT OR IGNORE INTO desk_inbox VALUES (?,?,?,?,?,?,?,?,?)", (item_id, persona_id, sender_role, kind, json.dumps(content or {}, ensure_ascii=False), "unread", "owner_private", now, now + ttl)))
        return row

    async def list_desk_inbox(self, persona_id: str, *, limit: int = 50) -> list[dict]:
        params = (persona_id, time.time(), max(1, min(int(limit), 100)))
        rows = await self._submit_io(
            lambda conn: self._select_rows(conn, _INBOX_ROWS, params, "owner_private"),
            "read",
            offload=desk_read,
        )
        return self._decode(rows)

    async def read_owner_private_living_rows(self, persona_id: str, now: float, *, domain_hash=None) -> tuple[list[dict], list[dict]]:
        """Read small, scoped previews without initializing or migrating the store."""
        def read(conn):
            inbox = conn.execute(
                """SELECT item_id,kind,content_json,scope_tag FROM desk_inbox
                WHERE persona_id=? AND scope_tag='owner_private' AND sender_role='owner'
                    AND status='unread' AND kind IN ('note','photo')
                    AND created_at<=? AND expires_at>?
                    AND (? IS NULL OR CASE WHEN json_valid(content_json)
                        THEN json_extract(content_json, '$._desk_domain') END = ?)
                ORDER BY created_at DESC, item_id DESC LIMIT 3""",
                (persona_id, now, now, domain_hash, domain_hash),
            ).fetchall()
            dreams = conn.execute(
                """SELECT title,narrative,scope_tag FROM dream_cards
                WHERE persona_id=? AND scope_tag='owner_private'
                    AND created_at BETWEEN ? AND ? AND expires_at>?
                ORDER BY created_at DESC, dream_id DESC LIMIT 2""",
                (persona_id, now - 7 * 86400, now, now),
            ).fetchall()
            return self._decode([dict(row) for row in inbox]), [dict(row) for row in dreams]

        def read_existing():
            if self.db_path == Path(":memory:"):
                with self._lock:
                    return read(self._conn) if self._conn is not None else ([], [])
            conn = self.readonly_connection()
            if conn is None:
                return [], []
            with closing(conn):
                return read(conn)

        return await asyncio.to_thread(read_existing)

    async def read_owner_private_synergy_rows(self, persona_id: str, now: float, *, domain_hash=None) -> dict[str, list[dict]]:
        """Read cross-component owner-private living context in one read-only pass."""
        empty = {"desk_inbox": [], "dreams": [], "obsessions": [], "group_radar": [], "ambient": [], "recent_music": [], "recent_ritual": []}

        def read(conn):
            desk = conn.execute(
                """SELECT item_id,kind,content_json,scope_tag,created_at FROM desk_inbox
                WHERE persona_id=? AND scope_tag='owner_private' AND sender_role='owner'
                    AND status='unread' AND kind IN ('note','photo')
                    AND created_at<=? AND expires_at>?
                    AND (? IS NULL OR CASE WHEN json_valid(content_json)
                        THEN json_extract(content_json, '$._desk_domain') END = ?)
                ORDER BY created_at DESC, item_id DESC LIMIT 3""",
                (persona_id, now, now, domain_hash, domain_hash),
            ).fetchall()
            dreams = conn.execute(
                """SELECT dream_id,title,narrative,shared_in_dm,created_at,scope_tag FROM dream_cards
                WHERE persona_id=? AND scope_tag='owner_private' AND shared_in_dm=0
                    AND created_at BETWEEN ? AND ? AND expires_at>?
                ORDER BY created_at DESC, dream_id DESC LIMIT 2""",
                (persona_id, now - 36 * 3600, now, now),
            ).fetchall()
            obsessions = conn.execute(
                """SELECT arc_id,topic,stage,intensity,notes_json,scope_tag,stage_updated_at FROM obsession_arcs
                WHERE persona_id=? AND stage NOT IN ('completed','abandoned')
                    AND scope_tag IN ('public_life','owner_private') AND expires_at>?
                ORDER BY stage_updated_at DESC, started_at DESC LIMIT 24""",
                (persona_id, now),
            ).fetchall()
            radar = conn.execute(
                """SELECT event_hash,source_group_id,source_group_name,summary_text,vibe_tag,created_at,scope_tag
                FROM group_radar
                WHERE persona_id=? AND consumed_in_dm=0 AND scope_tag='public_group' AND expires_at>?
                ORDER BY created_at DESC LIMIT 2""",
                (persona_id, now),
            ).fetchall()
            ambient_enabled_row = conn.execute(
                """SELECT value_json FROM ambient_state
                WHERE persona_id=? AND signal_key='ambient_enabled' AND scope_tag='owner_private' AND expires_at>?""",
                (persona_id, now),
            ).fetchone()
            ambient_on = False
            if ambient_enabled_row is not None:
                try:
                    ambient_on = json.loads(ambient_enabled_row[0]).get("enabled") is True
                except (ValueError, TypeError, AttributeError):
                    ambient_on = False
            ambient = []
            if ambient_on:
                ambient_rows = conn.execute(
                    """SELECT signal_key,value_json,source,observed_at,scope_tag FROM ambient_state
                    WHERE persona_id=? AND signal_key IN ('media','foreground','idle','presence')
                        AND scope_tag IN ('owner_private','public_life') AND expires_at>?""",
                    (persona_id, now),
                ).fetchall()
                ambient = self._decode([dict(row) for row in ambient_rows])
            recent_music = conn.execute(
                """SELECT object_id,title,payload_json,updated_at,scope_tag FROM desk_objects
                WHERE persona_id=? AND scope_tag='owner_private' AND kind='music_card'
                    AND updated_at BETWEEN ? AND ?
                    AND (? IS NULL OR CASE WHEN json_valid(payload_json)
                        THEN json_extract(payload_json, '$._desk_domain') END = ?)
                ORDER BY updated_at DESC, object_id DESC LIMIT 3""",
                (persona_id, now - 3 * 3600, now, domain_hash, domain_hash),
            ).fetchall()
            recent_ritual = conn.execute(
                """SELECT object_id,title,payload_json,updated_at,scope_tag FROM desk_objects
                WHERE persona_id=? AND scope_tag='owner_private' AND kind='ritual_card'
                    AND updated_at BETWEEN ? AND ?
                    AND (? IS NULL OR CASE WHEN json_valid(payload_json)
                        THEN json_extract(payload_json, '$._desk_domain') END = ?)
                ORDER BY updated_at DESC, object_id DESC LIMIT 3""",
                (persona_id, now - 3 * 3600, now, domain_hash, domain_hash),
            ).fetchall()
            return {
                "desk_inbox": self._decode([dict(row) for row in desk]),
                "dreams": [dict(row) for row in dreams],
                "obsessions": self._decode([dict(row) for row in obsessions])[:3],
                "group_radar": [dict(row) for row in radar],
                "ambient": ambient,
                "recent_music": self._decode([dict(row) for row in recent_music]),
                "recent_ritual": self._decode([dict(row) for row in recent_ritual]),
            }

        def read_existing():
            if self.db_path == Path(":memory:"):
                with self._lock:
                    return read(self._conn) if self._conn is not None else empty
            conn = self.readonly_connection()
            if conn is None:
                return empty
            with closing(conn):
                return read(conn)

        try:
            return await asyncio.to_thread(read_existing)
        except sqlite3.Error:
            return empty

    async def mark_desk_inbox_discovered(self, item_id: str, persona_id: str) -> bool:
        return await self.run(lambda conn: conn.execute("UPDATE desk_inbox SET status='seen' WHERE item_id=? AND persona_id=? AND status='unread' AND scope_tag='owner_private'", (item_id, persona_id)).rowcount > 0)

    async def get_ambient_state(self, persona_id: str, *, include_public: bool = True, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        scope = "scope_tag IN ('owner_private','public_life')" if include_public else "scope_tag='owner_private'"
        rows = await self._get(f"SELECT * FROM ambient_state WHERE persona_id=? AND expires_at>? AND {scope}", (persona_id, now))
        return self._decode(rows)

    async def set_ambient_enabled(self, persona_id: str, enabled: bool, *, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        def write(conn):
            conn.execute("INSERT INTO ambient_state VALUES (?,?,?,?,?,?,?) ON CONFLICT(persona_id,signal_key) DO UPDATE SET value_json=excluded.value_json,observed_at=excluded.observed_at,expires_at=excluded.expires_at", (persona_id, "ambient_enabled", json.dumps({"enabled": bool(enabled)}), "internal", "owner_private", now, now + 365 * 86400))
            return {"enabled": bool(enabled)}
        return await self.run(write)

    async def record_ambient_signal(self, persona_id: str, signal_key: str, value: dict, *, source: str = "internal", scope_tag: str = "owner_private", now: float | None = None, ttl: float | None = None) -> dict:
        if scope_tag not in {"owner_private", "public_life"}:
            raise ValueError("Invalid ambient scope")
        now = time.time() if now is None else now
        ttl = self.TTLS["ambient_state"] if ttl is None else ttl
        def write(conn):
            conn.execute("INSERT INTO ambient_state VALUES (?,?,?,?,?,?,?) ON CONFLICT(persona_id,signal_key) DO UPDATE SET value_json=excluded.value_json,source=excluded.source,scope_tag=excluded.scope_tag,observed_at=excluded.observed_at,expires_at=excluded.expires_at", (persona_id, signal_key, json.dumps(value, ensure_ascii=False), source, scope_tag, now, now + ttl))
            return {"persona_id": persona_id, "signal_key": signal_key, "value": value}
        return await self.run(write)

    async def get_or_create_ambient_token(self, persona_id: str) -> str:
        import secrets
        def write(conn):
            row = conn.execute("SELECT value_json FROM ambient_state WHERE persona_id=? AND signal_key='ambient_token'", (persona_id,)).fetchone()
            if row:
                try:
                    token = json.loads(row[0]).get("token")
                    if isinstance(token, str) and token:
                        return token
                except (ValueError, AttributeError):
                    pass
            token = secrets.token_urlsafe(32)
            conn.execute("INSERT INTO ambient_state VALUES (?,?,?,?,?,?,?) ON CONFLICT(persona_id,signal_key) DO UPDATE SET value_json=excluded.value_json", (persona_id, "ambient_token", json.dumps({"token": token}), "internal", "owner_private", time.time(), time.time() + 3650 * 86400))
            return token
        return await self.run(write)

    async def list_constellation_rows(self, persona_id: str, *, include_owner_private: bool) -> list[dict]:
        """Read local soul nodes without reaching into the original database."""
        rows = await self._get("SELECT * FROM sleep_digests WHERE persona_id=? AND scope_tag=?", (persona_id, "owner_private" if include_owner_private else "public_life"))
        arcs = await self.list_active_obsessions(persona_id, include_owner_private=include_owner_private)
        return rows + [{"id": arc["arc_id"], "memory_type": "obsession", "scope_tag": arc["scope_tag"], "stage": arc["stage"], "recorded_at": arc["started_at"], "atmosphere_tags": []} for arc in arcs]
