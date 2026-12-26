"""Owner-scoped time capsules backed by committed life facts."""

import asyncio
import json
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import uuid4
from zoneinfo import ZoneInfo

from astrbot.core.companion.soul.vitality_events import (
    LIFE_FACT_KINDS,
    sanitize_label,
)
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

_REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_OBJECTIVE_FACT_KINDS = LIFE_FACT_KINDS - {"dream_saved"}
# Must exceed desk_mri_api.DESK_REPLY_TIMEOUT (45.0s) so the inner timeout fires first.
_GENERATION_TIMEOUT = 50.0
_ACCEPTED_REQUEST = "reason_code <> 'no_eligible_facts'"
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS desk_time_capsules (
        owner_scope TEXT NOT NULL, persona_id TEXT NOT NULL, capsule_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('sealed','opened','archived')),
        sealed_at REAL NOT NULL, opened_at REAL, archived_at REAL,
        local_week_key TEXT NOT NULL, date_bucket TEXT NOT NULL,
        reflection_text TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (owner_scope, persona_id, capsule_id)
    )""",
    """CREATE TABLE IF NOT EXISTS desk_capsule_sources (
        owner_scope TEXT NOT NULL, persona_id TEXT NOT NULL, capsule_id TEXT NOT NULL,
        source_kind TEXT NOT NULL, source_id TEXT NOT NULL, source_local_date TEXT NOT NULL,
        fact_kind TEXT NOT NULL, label TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (owner_scope, persona_id, capsule_id, source_kind, source_id),
        FOREIGN KEY (owner_scope, persona_id, capsule_id)
            REFERENCES desk_time_capsules (owner_scope, persona_id, capsule_id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS desk_capsule_seal_requests (
        owner_scope TEXT NOT NULL, persona_id TEXT NOT NULL, client_request_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, local_week_key TEXT NOT NULL, tz_name TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','running','sealed','unavailable')),
        capsule_id TEXT, reason_code TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        PRIMARY KEY (owner_scope, persona_id, client_request_id)
    )""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS desk_capsule_weekly_attempt
        ON desk_capsule_seal_requests (owner_scope, persona_id, local_week_key)
        WHERE {_ACCEPTED_REQUEST}""",
)


def _select_facts(
    facts: list[dict], tz: ZoneInfo, owner_scope: str, persona_id: str
) -> list[dict]:
    selected = []
    seen = set()
    for fact in facts:
        if (
            not isinstance(fact, dict)
            or fact.get("committed", True) is not True
            or fact.get("owner_scope", owner_scope) != owner_scope
            or fact.get("persona_id", persona_id) != persona_id
        ):
            continue
        fact_kind = fact.get("fact_kind", fact.get("kind"))
        source_kind = fact.get("source_kind", "life_fact")
        source_id = fact.get("source_id", fact.get("event_id", fact.get("source_ref")))
        if (
            not isinstance(fact_kind, str)
            or fact_kind not in _OBJECTIVE_FACT_KINDS
            or not all(
                isinstance(value, str) and value.strip() and value.isprintable()
                for value in (source_kind, source_id)
            )
        ):
            continue
        identity = (source_kind, source_id)
        if identity in seen:
            continue
        local_date = fact.get(
            "source_local_date", fact.get("date_bucket", fact.get("local_date"))
        )
        try:
            if local_date is None:
                local_date = datetime.fromtimestamp(fact["occurred_at_utc"], tz).date()
            else:
                local_date = date.fromisoformat(local_date)
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            continue
        seen.add(identity)
        selected.append({
            "source_kind": source_kind,
            "source_id": source_id,
            "source_local_date": local_date.isoformat(),
            "fact_kind": fact_kind,
            "label": sanitize_label(fact.get("label", fact.get("safe_label", ""))),
        })
        if len(selected) == 3:
            break
    return selected


def _seal_outcome(row: sqlite3.Row) -> dict:
    payload = {"ok": True, "state": row["state"]}
    if row["state"] == "sealed":
        payload.update(capsule_id=row["capsule_id"], date_bucket=row["date_bucket"])
    elif row["reason_code"]:
        payload["reason_code"] = row["reason_code"]
    return payload


_schema_lock = Lock()
_ready_databases: dict[Path, tuple[int, int, int]] = {}


def _prepare_capsule_store(conn: sqlite3.Connection, path: Path) -> None:
    """Initialize a new or replaced capsule store once, outside business writes.

    Args:
        conn: Writable connection to the capsule database.
        path: File whose identity and schema version guard the initialization cache.
    """
    with _schema_lock:
        path = path.resolve()
        stat = path.stat()
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
        if _ready_databases.get(path) == (stat.st_dev, stat.st_ino, version):
            return
        conn.execute("PRAGMA journal_mode=WAL").fetchone()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                conn.execute(statement)
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
        _ready_databases[path] = (stat.st_dev, stat.st_ino, version)
        if len(_ready_databases) > 64:
            _ready_databases.pop(next(iter(_ready_databases)))


class DeskCapsuleService:
    """Reserve and finalize each seal in separate, short SQLite transactions."""

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path) if db_path is not None else (
            Path(get_astrbot_data_path()) / "companion_soul" / "desk_capsules.db"
        )

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        if write:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.db_path, timeout=5.0)
        else:
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        with closing(connection) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            if write:
                _prepare_capsule_store(conn, self.db_path)
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    @classmethod
    def _live_note_keys(cls, db_path, owner_scope, persona_id):
        """Read scoped, live notes without guessing which database owns them."""
        from astrbot.core.companion.desk_lineage import scoped_desk_items

        from .desk_mri_api import _shared_hub

        try:
            hub = _shared_hub(Path(db_path).resolve().parent)
            state = hub.load_readonly()
            revoked = {
                row["id"]
                for row in state.get("revoked_ids", ())
                if isinstance(row, dict)
            }
            cards = {
                row["id"]: row
                for row in state.get("items", ())
                if isinstance(row, dict)
                and row.get("id")
                and row.get("persona_id") == persona_id
                and row.get("owner_scope") == owner_scope
                and row.get("visibility") == "owner_private"
            }
            live = scoped_desk_items(cards, revoked, hub.source_authority)
            return {
                "desk_note:" + key for key in live if cards[key].get("kind") == "note"
            }
        except (AttributeError, OSError, ValueError, TypeError, KeyError):
            return set()

    @classmethod
    def unavailable_capsules(cls, conn, db_path, owner_scope, persona_id):
        """Read the same authority for listings, direct opens and experience details."""
        if not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='desk_capsule_sources'"
        ).fetchone():
            return set()
        references = conn.execute(
            """SELECT capsule_id, source_id FROM desk_capsule_sources
               WHERE owner_scope=? AND persona_id=? AND fact_kind='desk_note'
                 AND source_id LIKE 'desk_note:%'""",
            (owner_scope,persona_id),
        ).fetchall()
        if not references:
            return set()
        live = cls._live_note_keys(db_path,owner_scope,persona_id)
        return {cid for cid,sid in references if sid not in live}

    def list_capsules(
        self, owner_scope: str, persona_id: str, *, limit: int = 20
    ) -> dict:
        result = {"v": 1, "sealed_count": 0, "envelopes": [], "current_seal_request": None}
        if not self.db_path.exists():
            return result

        scope = (owner_scope, persona_id)
        with self._transaction(write=False) as conn:
            # A reader may see the database file before its first transaction commits.
            if not conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = 'desk_time_capsules'"
            ).fetchone():
                return result
            unavailable = self.unavailable_capsules(conn,self.db_path,*scope)
            result["sealed_count"] = conn.execute(
                """SELECT COUNT(*) FROM desk_time_capsules
                   WHERE owner_scope = ? AND persona_id = ? AND status = 'sealed'""",
                scope,
            ).fetchone()[0]
            result["envelopes"] = [dict(row) for row in conn.execute(
                """SELECT capsule_id, status AS state, date_bucket, opened_at
                   FROM desk_time_capsules
                   WHERE owner_scope = ? AND persona_id = ? AND status <> 'archived'
                   ORDER BY sealed_at DESC, capsule_id DESC LIMIT ?""",
                (*scope, max(0, limit)+len(unavailable)),
            ) if row["capsule_id"] not in unavailable][:max(0,limit)]
            if unavailable:
                result["sealed_count"] -= sum(
                    row[0] in unavailable for row in conn.execute(
                        "SELECT capsule_id FROM desk_time_capsules WHERE owner_scope=? AND persona_id=? AND status='sealed'",
                        scope,
                    )
                )
            request = conn.execute(
                f"""SELECT r.*, c.date_bucket FROM desk_capsule_seal_requests AS r
                    LEFT JOIN desk_time_capsules AS c USING (owner_scope, persona_id, capsule_id)
                    WHERE r.owner_scope = ? AND r.persona_id = ? AND {_ACCEPTED_REQUEST}
                    ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1""",
                scope,
            ).fetchone()
            if request is not None and request["capsule_id"] not in unavailable:
                result["current_seal_request"] = {
                    **_seal_outcome(request),
                    "client_request_id": request["client_request_id"],
                    "local_week_key": request["local_week_key"],
                }
        return result

    async def seal_capsule(
        self,
        owner_scope: str,
        persona_id: str,
        client_request_id: str,
        *,
        eligible_facts: list[dict],
        generate_fn=None,
        tz_name: str = "Asia/Shanghai",
        now_ts: float | None = None,
    ) -> tuple[int, dict]:
        if not isinstance(client_request_id, str) or not _REQUEST_ID.fullmatch(client_request_id):
            return 400, {"ok": False, "error": "invalid_client_request_id"}
        ts = time.time() if now_ts is None else now_ts
        tz = ZoneInfo(tz_name)
        local_date = datetime.fromtimestamp(ts, tz).date()
        week = local_date.isocalendar()
        local_week_key = f"{week.year:04d}-W{week.week:02d}"
        date_bucket = local_date.isoformat()
        selected = _select_facts(eligible_facts, tz, owner_scope, persona_id)
        note_ids = {f["source_id"] for f in selected if f["fact_kind"]=="desk_note" and f["source_id"].startswith("desk_note:")}
        if note_ids:
            allowed = await asyncio.to_thread(self._live_note_keys,self.db_path,owner_scope,persona_id)
            selected = [f for f in selected if f["source_id"] not in note_ids or f["source_id"] in allowed]
            note_ids &= allowed
        identities = sorted((fact["source_kind"], fact["source_id"]) for fact in selected)
        fingerprint = sha256(json.dumps([client_request_id, identities]).encode()).hexdigest()
        scope = (owner_scope, persona_id)
        request_key = (*scope, client_request_id)

        def _reserve_request():
            with self._transaction(write=True) as conn:
                conn.execute(
                    """UPDATE desk_capsule_seal_requests
                       SET state = 'unavailable', reason_code = 'stale_running', updated_at = ?
                       WHERE owner_scope = ? AND persona_id = ? AND state = 'running'
                         AND updated_at < ?""",
                    (ts, *scope, ts - 300.0),
                )
                prior = conn.execute(
                    """SELECT r.*, c.date_bucket FROM desk_capsule_seal_requests AS r
                       LEFT JOIN desk_time_capsules AS c USING (owner_scope, persona_id, capsule_id)
                       WHERE r.owner_scope = ? AND r.persona_id = ? AND r.client_request_id = ?""",
                    request_key,
                ).fetchone()
                if prior is not None:
                    if prior["capsule_id"] in self.unavailable_capsules(conn,self.db_path,*scope):
                        return 404, {"ok":False,"error":"not_found"}
                    if prior["fingerprint"] != fingerprint:
                        return 409, {"ok": False, "error": "request_conflict"}
                    return 200, _seal_outcome(prior)

                if selected and conn.execute(
                    f"""SELECT 1 FROM desk_capsule_seal_requests
                        WHERE owner_scope = ? AND persona_id = ? AND local_week_key = ?
                          AND {_ACCEPTED_REQUEST}""",
                    (*scope, local_week_key),
                ).fetchone():
                    return 429, {
                        "ok": False, "error": "weekly_cap_reached", "local_week_key": local_week_key,
                    }
                state = "running" if selected else "unavailable"
                reason_code = "" if selected else "no_eligible_facts"
                conn.execute(
                    """INSERT INTO desk_capsule_seal_requests
                       (owner_scope, persona_id, client_request_id, fingerprint, local_week_key,
                        tz_name, state, reason_code, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (*request_key, fingerprint, local_week_key, tz_name, state, reason_code, ts, ts),
                )
                return None if selected else (200, {"ok": True, "state": state, "reason_code": reason_code})

        early = await asyncio.to_thread(_reserve_request)
        if early is not None:
            return early

        reflection = None
        try:
            if generate_fn is not None:
                reflection = await asyncio.wait_for(
                    generate_fn([fact.copy() for fact in selected]),
                    timeout=_GENERATION_TIMEOUT,
                )
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(
                asyncio.to_thread(
                    self._finish_unavailable,
                    request_key,
                    time.time() if now_ts is None else ts,
                )
            )
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    break
            if cleanup.done() and not cleanup.cancelled():
                cleanup.exception()
            raise
        except Exception:
            # A provider failure consumes this accepted attempt.
            reflection = None

        finished_at = time.time() if now_ts is None else ts
        if not isinstance(reflection, str) or len(reflection) > 240 or not reflection.strip():
            return await asyncio.to_thread(self._finish_unavailable, request_key, finished_at)

        capsule_id = uuid4().hex
        capsule_key = (*scope, capsule_id)

        def _commit_capsule():
            if note_ids and not note_ids <= self._live_note_keys(self.db_path,*scope):
                return self._finish_unavailable(request_key,finished_at)
            with self._transaction(write=True) as conn:
                cursor = conn.execute(
                    """UPDATE desk_capsule_seal_requests SET state = 'sealed', capsule_id = ?, updated_at = ?
                       WHERE owner_scope = ? AND persona_id = ? AND client_request_id = ?
                         AND state = 'running'""",
                    (capsule_id, finished_at, *request_key),
                )
                if cursor.rowcount != 1:
                    return 200, {
                        "ok": True,
                        "state": "unavailable",
                        "reason_code": "generation_unavailable",
                    }
                conn.execute(
                    """INSERT INTO desk_time_capsules
                       (owner_scope, persona_id, capsule_id, status, sealed_at,
                        local_week_key, date_bucket, reflection_text)
                       VALUES (?, ?, ?, 'sealed', ?, ?, ?, ?)""",
                    (*capsule_key, ts, local_week_key, date_bucket, reflection.strip()),
                )
                conn.executemany(
                    """INSERT INTO desk_capsule_sources
                       (owner_scope, persona_id, capsule_id, source_kind, source_id,
                        source_local_date, fact_kind, label) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    [
                        (*capsule_key, fact["source_kind"], fact["source_id"],
                         fact["source_local_date"], fact["fact_kind"], fact["label"])
                        for fact in selected
                    ],
                )

        unavailable = await asyncio.to_thread(_commit_capsule)
        if unavailable is not None:
            return unavailable
        return 200, {"ok": True, "state": "sealed", "capsule_id": capsule_id, "date_bucket": date_bucket}

    def _finish_unavailable(self, request_key: tuple[str, str, str], ts: float) -> tuple[int, dict]:
        with self._transaction(write=True) as conn:
            conn.execute(
                """UPDATE desk_capsule_seal_requests
                   SET state = 'unavailable', reason_code = 'generation_unavailable', updated_at = ?
                   WHERE owner_scope = ? AND persona_id = ? AND client_request_id = ?
                     AND state = 'running'""",
                (ts, *request_key),
            )
        return 200, {"ok": True, "state": "unavailable", "reason_code": "generation_unavailable"}

    def open_capsule(
        self, owner_scope: str, persona_id: str, capsule_id: str, *, now_ts: float | None = None
    ) -> tuple[int, dict]:
        if not self.db_path.exists():
            return 404, {"ok": False, "error": "not_found"}
        key = (owner_scope, persona_id, capsule_id)
        ts = time.time() if now_ts is None else now_ts
        with self._transaction(write=True) as conn:
            if capsule_id in self.unavailable_capsules(conn,self.db_path,owner_scope,persona_id):
                return 404, {"ok": False, "error": "not_found"}
            conn.execute(
                """UPDATE desk_time_capsules SET status = 'opened', opened_at = ?
                   WHERE owner_scope = ? AND persona_id = ? AND capsule_id = ? AND status = 'sealed'""",
                (ts, *key),
            )
            capsule = conn.execute(
                """SELECT date_bucket, opened_at, reflection_text FROM desk_time_capsules
                   WHERE owner_scope = ? AND persona_id = ? AND capsule_id = ? AND status = 'opened'""",
                key,
            ).fetchone()
            if capsule is None:
                return 404, {"ok": False, "error": "not_found"}
            provenance = [dict(row) for row in conn.execute(
                """SELECT source_local_date AS date_bucket, fact_kind, label FROM desk_capsule_sources
                   WHERE owner_scope = ? AND persona_id = ? AND capsule_id = ? ORDER BY rowid""",
                key,
            )]
        return 200, {"ok": True, "capsule_id": capsule_id, "state": "opened", **dict(capsule), "provenance": provenance}

    def archive_capsule(
        self, owner_scope: str, persona_id: str, capsule_id: str, *, now_ts: float | None = None
    ) -> tuple[int, dict]:
        if not self.db_path.exists():
            return 404, {"ok": False, "error": "not_found"}
        key = (owner_scope, persona_id, capsule_id)
        ts = time.time() if now_ts is None else now_ts
        with self._transaction(write=True) as conn:
            archived = conn.execute(
                """UPDATE desk_time_capsules SET status = 'archived', archived_at = ?, reflection_text = ''
                   WHERE owner_scope = ? AND persona_id = ? AND capsule_id = ?
                     AND status IN ('sealed', 'opened')""",
                (ts, *key),
            ).rowcount
            if archived:
                conn.execute(
                    """DELETE FROM desk_capsule_sources
                       WHERE owner_scope = ? AND persona_id = ? AND capsule_id = ?""",
                    key,
                )
            elif not conn.execute(
                """SELECT 1 FROM desk_time_capsules
                   WHERE owner_scope = ? AND persona_id = ? AND capsule_id = ?""",
                key,
            ).fetchone():
                return 404, {"ok": False, "error": "not_found"}
        return 200, {"ok": True, "capsule_id": capsule_id, "state": "archived"}
