"""Completed owner-private activities and a single-attempt impulse queue."""

import json
import math
import re
import sqlite3
import time
import unicodedata
from contextlib import closing
from dataclasses import astuple, dataclass
from datetime import date
from pathlib import Path
from uuid import uuid4

from astrbot.core.utils.astrbot_path import get_astrbot_data_path

ALLOWED_FACT_KINDS = frozenset({
    "drawing_done", "music_played", "music_shared", "desk_note", "dream_saved", "life_activity",
    "desk_ritual",
})
LIFE_FACT_KINDS = ALLOWED_FACT_KINDS
FACT_LABELS = {
    "drawing_done": "完成了一幅画",
    "music_played": "听了一首歌",
    "music_shared": "分享了一首歌",
    "desk_note": "收到了主人留下的一张便签",
    "dream_saved": "记下了一张梦境卡",
    "life_activity": "完成了一项生活活动",
    "desk_ritual": "完成了一项书桌仪式",
}
IMPULSE_TTL = 12 * 3600
IMPULSE_COLLAPSE = 90 * 60
IMPULSE_CAP = 8
_URL = re.compile(r"(?i)(?:[a-z][a-z\d+.-]*://|www\.|(?:[\w-]+\.)+[a-z]{2,}(?=[/\s?#]|$))[^\s<>《》。，；]*")
_RAW_PROMPT = re.compile(r"(?i)```|\[(?:system|assistant|user)\]|(?:^|\s)(?:system|assistant|user|prompt|raw[_ ]prompt)\s*[:：]|(?:原始提示词|提示词|系统指令)\s*[:：]")


def sanitize_label(value: str, limit: int = 80) -> str:
    """Bound a display label and remove obvious prompt and link material.

    Args:
        value: Display metadata. Callers should supply labels rather than raw prompts.
        limit: Maximum number of characters to return.

    Returns:
        A single line of cleaned display text.
    """
    if not isinstance(value, str):
        return ""
    value = "".join(
        " " if unicodedata.category(char).startswith("C") else char for char in value
    )
    value = _RAW_PROMPT.split(value, maxsplit=1)[0]
    return " ".join(_URL.sub("", value).split())[:limit].strip()


@dataclass(frozen=True)
class LifeFact:
    event_id: str
    persona_id: str
    occurred_at_utc: float
    kind: str
    source_ref: str
    safe_label: str

    def __post_init__(self):
        if self.kind not in LIFE_FACT_KINDS:
            raise ValueError(f"Unsupported LifeFact kind: {self.kind}")
        if not self.event_id or not self.persona_id or not self.source_ref or not math.isfinite(self.occurred_at_utc):
            raise ValueError("LifeFacts require stable identities and a finite timestamp")
        label = sanitize_label(self.safe_label)
        if not re.search(r"[\u3400-\u9fff]", label):
            label = FACT_LABELS[self.kind]
        object.__setattr__(self, "safe_label", label)


@dataclass(frozen=True)
class Impulse:
    impulse_id: str
    persona_id: str
    kind: str
    safe_label: str
    created_at: float
    state: str = "pending"
    lease_token: str = ""
    attempt_id: str | None = None
    local_date: str | None = None
    delivered_at: float | None = None


class VitalityEventStore:
    """Give each operation its own connection, sharing the Soul DB in WAL mode."""

    _INITIALIZED_DBS: set[tuple[str, int]] = set()

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path) if db_path is not None else (
            Path(get_astrbot_data_path()) / "companion_soul" / "soul_state.db"
        )

    def _schema_cache_key(self) -> tuple[str, int] | None:
        try:
            st = self.db_path.stat()
            return (str(self.db_path.resolve()), st.st_ino) if st.st_size > 0 else None
        except OSError:
            return None

    def _connect(self, *, write=False):
        if not write:
            conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            conn.execute("PRAGMA busy_timeout = 5000")
            return conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5)
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            key = self._schema_cache_key()
            if key is not None and key in self._INITIALIZED_DBS:
                return conn
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""CREATE TABLE IF NOT EXISTS life_facts (
                    event_id TEXT NOT NULL, persona_id TEXT NOT NULL,
                    occurred_at_utc REAL NOT NULL, kind TEXT NOT NULL,
                    source_ref TEXT NOT NULL, safe_label TEXT NOT NULL,
                    PRIMARY KEY (persona_id, event_id)
                )""")
                conn.execute("""CREATE INDEX IF NOT EXISTS idx_life_facts_day
                    ON life_facts (persona_id, occurred_at_utc, event_id)""")
                self._ensure_impulse_schema(conn)
                self._ensure_share_receipt_schema(conn)
                conn.execute("""CREATE TABLE IF NOT EXISTS vitality_artwork_bindings (
                    persona_id TEXT NOT NULL, impulse_id TEXT NOT NULL,
                    owner_domain_hash TEXT NOT NULL, sha256 TEXT NOT NULL,
                    desk_caption TEXT, local_result TEXT, PRIMARY KEY (persona_id, impulse_id)
                )""")
            new_key = self._schema_cache_key()
            if new_key is not None:
                if len(self._INITIALIZED_DBS) > 128:
                    self._INITIALIZED_DBS.clear()
                self._INITIALIZED_DBS.add(new_key)
        except BaseException:
            conn.close()
            raise
        return conn

    @staticmethod
    def _ensure_impulse_schema(conn):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(vitality_impulses)")}
        if "attempt_id" in columns:
            return
        if columns:
            conn.execute("ALTER TABLE vitality_impulses RENAME TO vitality_impulses_legacy")
        conn.execute("""CREATE TABLE vitality_impulses (
            impulse_id TEXT NOT NULL, persona_id TEXT NOT NULL,
            kind TEXT NOT NULL, safe_label TEXT NOT NULL, created_at REAL NOT NULL,
            state TEXT NOT NULL CHECK (state IN (
                'pending','leased','attempting','delivered','uncertain','expired','void'
            )),
            lease_token TEXT NOT NULL, attempt_id TEXT, local_date TEXT, delivered_at REAL,
            PRIMARY KEY (persona_id, impulse_id)
        )""")
        if columns:
            conn.execute("""INSERT INTO vitality_impulses
                (impulse_id, persona_id, kind, safe_label, created_at, state, lease_token)
                SELECT impulse_id, persona_id, kind, safe_label, created_at, state, lease_token
                FROM vitality_impulses_legacy""")
            conn.execute("DROP TABLE vitality_impulses_legacy")
        conn.execute("""CREATE INDEX idx_vitality_impulses_queue
            ON vitality_impulses (persona_id, created_at, impulse_id)""")
        conn.execute("""CREATE INDEX idx_vitality_impulses_budget
            ON vitality_impulses (persona_id, local_date, state)""")

    def record_fact(self, fact: LifeFact) -> bool:
        with closing(self._connect(write=True)) as conn, conn:
            return conn.execute(
                "INSERT INTO life_facts VALUES (?,?,?,?,?,?) ON CONFLICT(persona_id,event_id) DO NOTHING",
                astuple(fact),
            ).rowcount == 1

    def record_shareable_fact(self, fact: LifeFact) -> None:
        self.record_fact(fact)
        self.enqueue_impulse(
            Impulse(fact.event_id, fact.persona_id, fact.kind, FACT_LABELS[fact.kind], fact.occurred_at_utc),
            now_ts=fact.occurred_at_utc,
        )

    def record_artwork_fact(
        self, fact: LifeFact, *, owner_domain_hash: str, sha256: str
    ) -> None:
        """Bind the finished original before its optional sharing impulse becomes visible."""
        if (
            not owner_domain_hash
            or not re.fullmatch("[a-f0-9]{64}", sha256)
            or fact.kind != "drawing_done"
            or fact.event_id != f"life:{fact.source_ref}:drawing_done"
        ):
            raise ValueError("Invalid completed artwork")
        with closing(self._connect(write=True)) as conn, conn:
            if (
                conn.execute(
                    "INSERT INTO life_facts VALUES (?,?,?,?,?,?) ON CONFLICT(persona_id,event_id) DO NOTHING",
                    astuple(fact),
                ).rowcount
                != 1
            ):
                return
            conn.execute(
                """INSERT INTO vitality_artwork_bindings
                (persona_id,impulse_id,owner_domain_hash,sha256) VALUES(?,?,?,?)""",
                (fact.persona_id, fact.event_id, owner_domain_hash, sha256),
            )
        self.enqueue_impulse(
            Impulse(
                fact.event_id,
                fact.persona_id,
                fact.kind,
                FACT_LABELS[fact.kind],
                fact.occurred_at_utc,
            ),
            now_ts=fact.occurred_at_utc,
            collapse=False,
        )

    def private_keeps(self, persona, owner_hash):
        """Return only the current owner's confirmed local choices."""
        if not self.db_path.is_file() or not owner_hash:
            return set()
        try:
            with closing(self._connect()) as conn:
                return {
                    row[0]
                    for row in conn.execute(
                        """SELECT f.source_ref FROM vitality_artwork_bindings a
                    JOIN life_facts f ON f.persona_id=a.persona_id AND f.event_id=a.impulse_id
                    WHERE a.persona_id=? AND a.owner_domain_hash=? AND a.local_result='keep'
                    ORDER BY f.occurred_at_utc DESC LIMIT 28""",
                        (persona, owner_hash),
                    )
                }
        except sqlite3.OperationalError:
            return set()

    def artwork_binding(self, lease: Impulse):
        """Return the original binding only for a live, unspent artwork lease."""
        if not lease.lease_token or not lease.impulse_id.startswith("life:"):
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT f.source_ref, a.owner_domain_hash, a.sha256, a.desk_caption
                FROM vitality_artwork_bindings AS a
                JOIN life_facts AS f ON f.persona_id=a.persona_id AND f.event_id=a.impulse_id
                JOIN vitality_impulses AS i USING (persona_id,impulse_id)
                WHERE a.persona_id=? AND a.impulse_id=? AND i.kind='drawing_done'
                AND i.state='leased' AND i.lease_token=? AND i.attempt_id IS NULL""",
                (lease.persona_id, lease.impulse_id, lease.lease_token),
            ).fetchone()
        return row

    def choose_local_artwork(
        self, lease: Impulse, *, choice: str, caption: str = ""
    ) -> bool:
        """Commit a local choice without claiming QQ delivery or spending an attempt."""
        if choice not in {"keep", "desk", "placed"}:
            return False
        with closing(self._connect(write=True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            bind = (lease.persona_id, lease.impulse_id, lease.lease_token)
            current = conn.execute(
                """SELECT a.desk_caption FROM vitality_artwork_bindings AS a
                JOIN vitality_impulses AS i USING (persona_id,impulse_id)
                WHERE i.persona_id=? AND i.impulse_id=? AND i.lease_token=?
                AND i.kind='drawing_done' AND i.state='leased' AND i.attempt_id IS NULL""",
                bind,
            ).fetchone()
            if current is None:
                return False
            if choice == "desk":
                if current[0] is not None:
                    return current[0] == caption
                # A crash after this point can retry only the same desk card.
                conn.execute(
                    """UPDATE vitality_artwork_bindings SET desk_caption=?
                    WHERE persona_id=? AND impulse_id=?""",
                    (caption, *bind[:2]),
                )
                return True
            if (choice == "placed") != (current[0] is not None):
                return False
            # The transport queue records a voided QQ request. Local receipts
            # remain distinct, without migrating its existing CHECK constraint.
            conn.execute(
                """UPDATE vitality_artwork_bindings SET local_result=?, desk_caption=NULL
                WHERE persona_id=? AND impulse_id=?""",
                ("desk" if choice == "placed" else "keep", *bind[:2]),
            )
            conn.execute(
                """UPDATE vitality_impulses SET state='void', lease_token=''
                WHERE persona_id=? AND impulse_id=? AND lease_token=? AND state='leased'""",
                bind,
            )
            return True

    def get_fact_label(self, persona_id: str, event_id: str) -> str:
        """Read the sanitized display label for one persisted fact, or empty string."""
        if not persona_id or not event_id or not self.db_path.is_file():
            return ""
        with closing(self._connect()) as conn:
            try:
                row = conn.execute(
                    "SELECT safe_label FROM life_facts WHERE persona_id=? AND event_id=? LIMIT 1",
                    (persona_id, event_id),
                ).fetchone()
            except sqlite3.OperationalError:
                return ""
        if not row or not isinstance(row[0], str):
            return ""
        return sanitize_label(row[0])

    def list_day_facts(self, persona_id, start_ts, end_ts, limit=6) -> list[LifeFact]:
        if limit <= 0 or not self.db_path.is_file():
            return []
        with closing(self._connect()) as conn:
            try:
                rows = conn.execute(
                    """SELECT * FROM life_facts WHERE persona_id=?
                    AND occurred_at_utc>=? AND occurred_at_utc<?
                    ORDER BY occurred_at_utc, event_id LIMIT ?""",
                    (persona_id, start_ts, end_ts, limit),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table: life_facts" not in str(exc):
                    raise
                return []
        return [LifeFact(*row) for row in rows]

    def list_facts_in_window(
        self,
        persona_id: str,
        *,
        start_ts: float,
        end_ts: float,
        limit: int = 32,
        exclude_kinds: tuple[str, ...] = ("dream_saved",),
        for_shared_echo: bool = False,
    ) -> list[LifeFact]:
        """Read committed facts in [start_ts, end_ts), newest first."""
        kinds = sorted(ALLOWED_FACT_KINDS.difference(exclude_kinds))
        if not kinds or limit <= 0 or not start_ts < end_ts or not self.db_path.is_file():
            return []
        placeholders = ",".join("?" for _ in kinds)
        with closing(self._connect()) as conn:
            try:
                rows = conn.execute(
                    f"""SELECT * FROM life_facts WHERE persona_id=?
                    AND occurred_at_utc>=? AND occurred_at_utc<?
                    AND kind IN ({placeholders})
                    AND (? = 0 OR kind != 'drawing_done' OR event_id NOT LIKE 'life:%')
                    ORDER BY occurred_at_utc DESC, event_id LIMIT ?""",
                    (persona_id, start_ts, end_ts, *kinds, int(for_shared_echo), limit),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table: life_facts" not in str(exc):
                    raise
                return []
        return [LifeFact(*row) for row in rows]

    def enqueue_impulse(
        self,
        impulse: Impulse,
        *,
        now_ts: float | None = None,
        collapse: bool = True,
    ) -> bool:
        now = time.time() if now_ts is None else now_ts
        if not impulse.persona_id or not impulse.impulse_id or not impulse.kind or not math.isfinite(impulse.created_at):
            raise ValueError("Impulses require stable identities and a finite timestamp")
        if not now - IMPULSE_TTL < impulse.created_at <= now:
            return False
        with closing(self._connect(write=True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_unattempted(conn, impulse.persona_id, now)
            if (
                impulse.kind == "dream_saved"
                and impulse.impulse_id.startswith("dream:")
                and conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dream_cards'"
                ).fetchone()
                and conn.execute(
                    """SELECT 1 FROM dream_cards
                    WHERE persona_id=? AND dream_id=? AND shared_in_dm=1""",
                    (impulse.persona_id, impulse.impulse_id.removeprefix("dream:")),
                ).fetchone()
            ):
                return False
            collapse_sql = (
                """
                AND NOT EXISTS (SELECT 1 FROM vitality_impulses WHERE persona_id=?
                    AND kind=? AND abs(created_at-?) < ?)"""
                if collapse
                else ""
            )
            params = (
                impulse.impulse_id,
                impulse.persona_id,
                impulse.kind,
                sanitize_label(impulse.safe_label),
                impulse.created_at,
                impulse.persona_id,
                IMPULSE_CAP,
            )
            if collapse:
                params += (
                    impulse.persona_id,
                    impulse.kind,
                    impulse.created_at,
                    IMPULSE_COLLAPSE,
                )
            return conn.execute(
                f"""INSERT INTO vitality_impulses
                    (impulse_id, persona_id, kind, safe_label, created_at, state, lease_token)
                SELECT ?,?,?,?,?,'pending',''
                WHERE (SELECT count(*) FROM vitality_impulses WHERE persona_id=?
                    AND state IN ('pending','leased','attempting')) < ?{collapse_sql}
                ON CONFLICT(persona_id,impulse_id) DO NOTHING""",
                params,
            ).rowcount == 1

    @staticmethod
    def _expire_unattempted(conn, persona_id, now_ts):
        conn.execute(
            """UPDATE vitality_impulses SET state='expired', lease_token=''
            WHERE persona_id=? AND state IN ('pending','leased') AND created_at<=?""",
            (persona_id, now_ts - IMPULSE_TTL),
        )

    @staticmethod
    def _attempt_used(conn, persona_id, local_date):
        return conn.execute(
            """SELECT 1 FROM vitality_impulses WHERE persona_id=? AND local_date=?
            AND state IN ('attempting','delivered','uncertain') LIMIT 1""",
            (persona_id, local_date),
        ).fetchone() is not None

    def claim_next_impulse(
        self,
        persona_id: str,
        *,
        now_ts: float | None = None,
        local_date: str | None = None,
        dream_prefix: str | None = None,
        owner_domain_hash: str | None = None,
        local_artwork_only: bool = False,
    ) -> Impulse | None:
        """Lease the oldest candidate, with an optional atomic owner-share budget check."""
        if local_date is not None and date.fromisoformat(local_date).isoformat() != local_date:
            raise ValueError("Expected local_date in YYYY-MM-DD format")
        now = time.time() if now_ts is None else now_ts
        with closing(self._connect(write=True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_unattempted(conn, persona_id, now)
            if local_artwork_only and not owner_domain_hash:
                return None
            if not local_artwork_only and local_date is not None and self._attempt_used(conn, persona_id, local_date):
                return None
            row = conn.execute(
                """UPDATE vitality_impulses SET state='leased', lease_token=?
                WHERE persona_id=? AND impulse_id=(SELECT impulse_id FROM vitality_impulses
                    WHERE persona_id=? AND state='pending' AND created_at<=?
                    AND (?=0 OR (kind='drawing_done' AND EXISTS (
                        SELECT 1 FROM vitality_artwork_bindings AS b
                        WHERE b.persona_id=vitality_impulses.persona_id
                        AND b.impulse_id=vitality_impulses.impulse_id
                        AND b.owner_domain_hash=? AND b.local_result IS NULL
                    )))
                    AND (? IS NULL OR kind!='dream_saved' OR substr(impulse_id,1,?)=?)
                    AND (? IS NULL OR NOT EXISTS (
                        SELECT 1 FROM vitality_artwork_bindings AS a
                        WHERE a.persona_id=vitality_impulses.persona_id
                        AND a.impulse_id=vitality_impulses.impulse_id AND a.owner_domain_hash!=?
                    ))
                    ORDER BY created_at, impulse_id LIMIT 1)
                AND (? IS NULL OR NOT EXISTS (SELECT 1 FROM vitality_impulses
                    WHERE persona_id=? AND state='leased'))
                RETURNING *""",
                (
                    uuid4().hex,
                    persona_id,
                    persona_id,
                    now,
                    int(local_artwork_only),
                    owner_domain_hash,
                    dream_prefix,
                    len(dream_prefix or ""),
                    dream_prefix,
                    owner_domain_hash,
                    owner_domain_hash,
                    local_date,
                    persona_id,
                ),
            ).fetchone()
        return Impulse(*row) if row else None

    def begin_attempt(
        self, persona_id: str, event_id: str, lease_token: str, attempt_id: str,
        local_date: str, now_ts: float,
    ) -> bool:
        """Persist the budget charge before authorizing transmission."""
        if date.fromisoformat(local_date).isoformat() != local_date:
            raise ValueError("Expected local_date in YYYY-MM-DD format")
        if not attempt_id:
            raise ValueError("An impulse attempt requires an attempt ID")
        with closing(self._connect(write=True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_unattempted(conn, persona_id, now_ts)
            if self._attempt_used(conn, persona_id, local_date):
                return False
            return conn.execute(
                """UPDATE vitality_impulses SET state='attempting', attempt_id=?, local_date=?
                WHERE persona_id=? AND impulse_id=? AND state='leased' AND lease_token=?
                AND created_at<=?""",
                (attempt_id, local_date, persona_id, event_id, lease_token, now_ts),
            ).rowcount == 1

    def recover_interrupted_attempts(self, persona_id: str, now_ts: float) -> int:
        """Resolve interrupted sends before starting a new consumer."""
        if not self.db_path.is_file():
            return 0
        with closing(self._connect(write=True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_unattempted(conn, persona_id, now_ts)
            # A lease has no transport side effects until begin_attempt commits.
            released = conn.execute(
                """UPDATE vitality_impulses SET state='pending', lease_token=''
                WHERE persona_id=? AND state='leased' AND attempt_id IS NULL""",
                (persona_id,),
            ).rowcount
            # A crash can occur after OneBot's receipt was persisted, before
            # the separate attempt settlement. Never downgrade that evidence.
            confirmed = conn.execute(
                """UPDATE vitality_impulses AS i
                SET state='delivered', lease_token='', delivered_at=r.created_at
                FROM vitality_share_receipts AS r
                WHERE i.persona_id=? AND i.state='attempting'
                AND r.persona_id=i.persona_id AND r.delivery_intent_id=i.impulse_id
                AND r.status='accepted' AND TRIM(r.protocol_message_id)<>''""",
                (persona_id,),
            ).rowcount
            uncertain = conn.execute(
                """UPDATE vitality_impulses SET state='uncertain', lease_token=''
                WHERE persona_id=? AND state='attempting'""",
                (persona_id,),
            ).rowcount
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dream_cards'"
            ).fetchone():
                conn.execute(
                    """UPDATE dream_cards SET shared_in_dm=1
                    WHERE persona_id=? AND shared_in_dm=0 AND scope_tag='owner_private'
                    AND EXISTS (SELECT 1 FROM vitality_impulses AS i
                        WHERE i.persona_id=dream_cards.persona_id
                        AND i.impulse_id='dream:' || dream_cards.dream_id
                        AND i.kind='dream_saved' AND i.state='delivered')""",
                    (persona_id,),
                )
            return released + confirmed + uncertain

    def mark_delivered(self, lease: Impulse, *, now_ts: float | None = None) -> bool:
        return self._finish_impulse(lease, "delivered", time.time() if now_ts is None else now_ts)

    def release_unsubmitted(self, lease: Impulse, *, obsolete: bool) -> bool:
        """Release only the exact attempt stopped before entering the adapter."""
        with closing(self._connect(write=True)) as conn, conn:
            return (
                conn.execute(
                    """UPDATE vitality_impulses SET state=?, lease_token='', attempt_id=NULL, local_date=NULL
                   WHERE persona_id=? AND impulse_id=? AND state='attempting' AND lease_token=?""",
                    (
                        "void" if obsolete else "pending",
                        lease.persona_id,
                        lease.impulse_id,
                        lease.lease_token,
                    ),
                ).rowcount
                == 1
            )

    def mark_uncertain(self, lease: Impulse) -> bool:
        return self._finish_impulse(lease, "uncertain", None)

    @staticmethod
    def _ensure_share_receipt_schema(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS vitality_share_receipts (
            persona_id TEXT NOT NULL,
            delivery_intent_id TEXT NOT NULL,
            dm_scope TEXT NOT NULL,
            protocol_message_id TEXT NOT NULL DEFAULT '',
            target_cid TEXT NOT NULL DEFAULT '',
            umo TEXT NOT NULL DEFAULT '',
            text_out TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'accepted',
            history_recorded INTEGER NOT NULL DEFAULT 0,
            history_status TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (persona_id, delivery_intent_id)
        )""")
        if not any(
            row[1] == "origin_refs"
            for row in conn.execute("PRAGMA table_info(vitality_share_receipts)")
        ):
            conn.execute(
                "ALTER TABLE vitality_share_receipts ADD COLUMN origin_refs TEXT NOT NULL DEFAULT '[]'"
            )
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_vitality_share_receipts_proto
            ON vitality_share_receipts (dm_scope, protocol_message_id)""")

    def record_share_receipt(
        self,
        persona_id: str,
        delivery_intent_id: str,
        *,
        dm_scope: str,
        protocol_message_id: str,
        target_cid: str,
        umo: str,
        text_out: str,
        origin_refs=(),
        withdrawal_refs=(),
        image_sha256: str = "",
        now_ts: float | None = None,
    ) -> bool:
        """Persist an idempotent receipt binding a delivered share to its original conversation."""
        if not persona_id or not delivery_intent_id or not dm_scope:
            return False
        now = time.time() if now_ts is None else now_ts
        with closing(self._connect(write=True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """INSERT INTO vitality_share_receipts (
                    persona_id, delivery_intent_id, dm_scope, protocol_message_id,
                    target_cid, umo, text_out, status, history_recorded, history_status,
                    created_at, updated_at, origin_refs
                ) VALUES (?,?,?,?,?,?,?,'accepted',0,'',?,?,?)
                ON CONFLICT(persona_id, delivery_intent_id) DO NOTHING""",
                (
                    persona_id,
                    delivery_intent_id,
                    dm_scope,
                    protocol_message_id or "",
                    target_cid or "",
                    umo or "",
                    text_out or "",
                    now,
                    now,
                    json.dumps(
                        {
                            "native": origin_refs,
                            "withdrawal": withdrawal_refs,
                            **({"image_sha256": image_sha256} if image_sha256 else {}),
                        },
                        separators=(",", ":"),
                    ),
                ),
            )
            return cur.rowcount == 1

    @staticmethod
    def _decode_receipt(row):
        """Recover receipt dependencies consistently, including pre-migration rows.

        Args:
            row: An accepted receipt from any lookup path.

        Returns:
            Receipt with typed source references, independent of its lookup key.
        """
        result = dict(row)
        result["history_recorded"] = bool(row["history_recorded"])
        refs = json.loads(result.get("origin_refs", "[]"))
        if isinstance(refs, list):
            refs = {"native": refs, "withdrawal": []}
        result["origin_refs"] = refs["native"]
        result["withdrawal_refs"] = refs["withdrawal"]
        if refs.get("image_sha256"):
            result["image_sha256"] = refs["image_sha256"]
        return result

    def get_share_receipt(
        self, persona_id: str, delivery_intent_id: str
    ) -> dict[str, object] | None:
        if not self.db_path.is_file() or not persona_id or not delivery_intent_id:
            return None
        try:
            with closing(self._connect(write=False)) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    """SELECT * FROM vitality_share_receipts
                       WHERE persona_id=? AND delivery_intent_id=?""",
                    (persona_id, delivery_intent_id),
                ).fetchone()
        except sqlite3.Error:
            return None
        if not row:
            return None
        return self._decode_receipt(row)

    def get_share_receipt_by_protocol_id(
        self, dm_scope: str, protocol_message_id: str
    ) -> dict[str, object] | None:
        if not self.db_path.is_file() or not dm_scope or not protocol_message_id:
            return None
        try:
            with closing(self._connect(write=False)) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    """SELECT * FROM vitality_share_receipts
                       WHERE dm_scope=? AND protocol_message_id=?
                       ORDER BY created_at ASC LIMIT 1""",
                    (dm_scope, protocol_message_id),
                ).fetchone()
        except sqlite3.Error:
            return None
        if not row:
            return None
        return self._decode_receipt(row)

    def mark_share_receipt_history(
        self,
        persona_id: str,
        delivery_intent_id: str,
        *,
        recorded: bool,
        target_cid: str = "",
        history_status: str = "",
        now_ts: float | None = None,
    ) -> bool:
        if not persona_id or not delivery_intent_id:
            return False
        now = time.time() if now_ts is None else now_ts
        with closing(self._connect(write=True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if target_cid:
                cur = conn.execute(
                    """UPDATE vitality_share_receipts
                       SET history_recorded=?, target_cid=CASE WHEN target_cid='' THEN ? ELSE target_cid END,
                           history_status=?, updated_at=?
                       WHERE persona_id=? AND delivery_intent_id=?""",
                    (int(bool(recorded)), target_cid, history_status or "", now, persona_id, delivery_intent_id),
                )
            else:
                cur = conn.execute(
                    """UPDATE vitality_share_receipts
                       SET history_recorded=?, history_status=?, updated_at=?
                       WHERE persona_id=? AND delivery_intent_id=?""",
                    (int(bool(recorded)), history_status or "", now, persona_id, delivery_intent_id),
                )
            return cur.rowcount == 1

    def list_unrecorded_share_receipts(self, persona_id: str) -> list[dict[str, object]]:
        if not self.db_path.is_file() or not persona_id:
            return []
        try:
            with closing(self._connect(write=False)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """SELECT * FROM vitality_share_receipts
                       WHERE persona_id=? AND history_recorded=0
                       ORDER BY created_at ASC""",
                    (persona_id,),
                ).fetchall()
        except sqlite3.Error:
            return []
        return [self._decode_receipt(row) for row in rows]

    def _finish_impulse(self, lease: Impulse, state: str, delivered_at: float | None) -> bool:
        with closing(self._connect(write=True)) as conn, conn:
            return conn.execute(
                """UPDATE vitality_impulses SET state=?, delivered_at=?, lease_token=''
                WHERE persona_id=? AND impulse_id=? AND state='attempting' AND lease_token=?""",
                (state, delivered_at, lease.persona_id, lease.impulse_id, lease.lease_token),
            ).rowcount == 1
