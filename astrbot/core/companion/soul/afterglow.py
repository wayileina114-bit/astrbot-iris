"""Short-lived owner-scoped cues from explicit conversational signals."""

import math
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass, replace
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from astrbot.core.companion.soul.vitality_events import (
    VitalityEventStore,
    sanitize_label,
)

AFTERGLOW_TTL = 24 * 3600
_ACTIVE_CAP = 2
_DISMISSAL = re.compile(
    r"^\s*(?:别提了|别再提|不要再提|不用再提|不想再聊|别提醒我|不想聊这个|"
    r"don't (?:bring (?:it|that|this) up|mention (?:it|that|this))|drop (?:it|the topic))",
    re.IGNORECASE,
)
_CLOSING = re.compile(
    r"^\s*(?:到此为止|就(?:先)?到这(?:里|儿|吧)|这个话题(?:结束|聊完)了|"
    r"(?:这件事)?(?:已经)?(?:解决|搞定|聊完)了|不用(?:继续|提醒)(?:了|我了)|"
    r"that's (?:settled|resolved|done)|(?:it's|we're) done|topic closed)",
    re.IGNORECASE,
)
_SWITCH = re.compile(
    r"^\s*(?:换(?:个|一个)话题(?:聊)?|不聊这个了|聊点别的|"
    r"(?:let's )?(?:change (?:the )?subject|switch topics))[,，。:：!！\s]*",
    re.IGNORECASE,
)
_FOLLOWUP = re.compile(
    r"^\s*(?:(?:请)?(?:明天|下次|晚点|待会儿?|回头)?(?:再)?提醒我|"
    r"(?:please\s+)?remind me(?:\s+(?:to|about))?\b)\s*[:：,，]?\s*",
    re.IGNORECASE,
)
_OPEN = re.compile(
    r"^\s*(?:(?:我们)?(?:下次|明天|晚点|待会儿?|回头|改天)(?:再(?:聊|讨论|说|谈|继续)|继续(?:聊|讨论|说|谈)?)|"
    r"(?:let's\s+)?(?:continue|revisit|come back to|talk (?:more )?about)\b"
    r"[^.!?\n]{0,80}\b(?:later|tomorrow|next time)\b)",
    re.IGNORECASE,
)
_TONES = {
    "playful": "俏皮",
    "俏皮": "俏皮",
    "curious": "好奇",
    "好奇": "好奇",
    "gentle": "温柔",
    "温柔": "温柔",
    "quiet": "安静",
    "安静": "安静",
    "cheerful": "轻快",
    "轻快": "轻快",
}


@dataclass(frozen=True, slots=True)
class AfterglowCue:
    cue_id: str
    scope_key: str
    persona_id: str
    source_turn_id: str
    source_revision: str | int
    topic_key: str
    kind: str
    cat_tone: str
    safe_hint: str
    status: str
    created_at: float
    expires_at: float
    conversation_id: str = ""
    config_generation: int | None = None

    @property
    def source_ids(self) -> tuple[str, ...]:
        return (self.source_turn_id, self.conversation_id, self.cue_id)


class SourceRevocations:
    def __init__(self):
        self._sources: set[tuple[str, str, str]] = set()

    def revoke_source(self, scope_key: str, persona_id: str, source_id: str) -> None:
        self._sources.add((scope_key, persona_id, source_id))

    def is_revoked(self, scope_key: str, persona_id: str, source_id: str) -> bool:
        return any(key in self._sources for key in (
            (scope_key, persona_id, source_id), ("", "", source_id),
            (scope_key, persona_id, ""),
        ))


@dataclass(frozen=True, slots=True)
class AfterglowSignal:
    topic_key: str
    kind: str
    cat_tone: str
    safe_hint: str


def is_dismissal_text(text: str) -> bool:
    """Recognize an explicit request to drop the subject."""
    return bool(_DISMISSAL.match(text))


def is_topic_closed_text(text: str) -> bool:
    """Recognize explicit closure or an explicit switch to another topic."""
    return bool(_CLOSING.match(text) or _SWITCH.match(text))


def _cue_fact(kind: str, tone: str) -> str:
    """Render a historical observation, including for pre-upgrade stored cues."""
    if kind == "owner_followup":
        return "主人之前提出过后续请求。"
    if kind == "open_topic":
        return "上一轮有一个未完话题。"
    if kind == "cat_tone" and tone in _TONES.values():
        return f"小猫上一轮的语气记录为{tone}。"
    return ""


def extract_afterglow_cue(
    *, user_text: str, reply_text: str, cat_tone: str = "", now_ts: float
) -> AfterglowSignal | None:
    """Project explicit follow-ups and allowlisted cat tone into fixed cue text."""
    if not math.isfinite(now_ts) or is_dismissal_text(user_text):
        return None
    switch = _SWITCH.match(user_text)
    if _CLOSING.match(user_text) or is_dismissal_text(reply_text):
        return None
    tone = _TONES.get(cat_tone.strip().casefold(), "")
    for text, allow_followup in (
        (user_text[switch.end() :] if switch else user_text, True),
        (reply_text, False),
    ):
        if match := (_FOLLOWUP.match(text) if allow_followup else None):
            kind, subject = (
                "owner_followup",
                text[match.end() :],
            )
        elif match := _OPEN.match(text):
            kind, subject = (
                "open_topic",
                text[match.end() :],
            )
            if not subject.strip() and match.group().isascii():
                subject = match.group()
        else:
            continue
        # Use a stable topic identity while retaining no dialogue text in the projection.
        subject = sanitize_label(re.split(r"[。！？!?\n]", subject, maxsplit=1)[0])
        normalized = re.sub(
            r"[\W_]+", "", unicodedata.normalize("NFKC", subject).casefold()
        )
        topic = sha256(normalized.encode()).hexdigest() if normalized else kind
        return AfterglowSignal(topic, kind, tone, _cue_fact(kind, tone))
    if tone and not switch:
        return AfterglowSignal(
            "cat_tone", "cat_tone", tone, _cue_fact("cat_tone", tone)
        )
    return None


class AfterglowStore(SourceRevocations):
    """Persist scoped cues in the same WAL database as the vitality fact log."""

    _INITIALIZED_DBS: set[tuple[str, int]] = set()

    def __init__(self, db_path: str | Path | None = None):
        super().__init__()
        self.db_path = VitalityEventStore(db_path).db_path

    def _schema_cache_key(self) -> tuple[str, int] | None:
        try:
            st = self.db_path.stat()
            return (str(self.db_path.resolve()), st.st_ino) if st.st_size > 0 else None
        except OSError:
            return None

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path, timeout=5)) as conn:
            conn.execute("PRAGMA busy_timeout = 5000")
            key = self._schema_cache_key()
            if key is not None and key in self._INITIALIZED_DBS:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn
                return
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""CREATE TABLE IF NOT EXISTS vitality_afterglow_cues (
                    cue_id TEXT PRIMARY KEY, owner_scope_key TEXT NOT NULL,
                    persona_id TEXT NOT NULL, source_turn_id TEXT NOT NULL,
                    source_revision NOT NULL, topic_key TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('open_topic','owner_followup','cat_tone')),
                    cat_tone TEXT NOT NULL, safe_hint TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN (
                        'observed','eligible','resolved','expired','revoked'
                    )),
                    created_at REAL NOT NULL, expires_at REAL NOT NULL,
                    UNIQUE(owner_scope_key, persona_id, source_turn_id)
                )""")
                columns = {row[1] for row in conn.execute("PRAGMA table_info(vitality_afterglow_cues)")}
                if "conversation_id" not in columns:
                    conn.execute("ALTER TABLE vitality_afterglow_cues ADD COLUMN conversation_id TEXT NOT NULL DEFAULT ''")
                if "config_generation" not in columns:
                    conn.execute("ALTER TABLE vitality_afterglow_cues ADD COLUMN config_generation INTEGER")
                conn.execute("""CREATE TABLE IF NOT EXISTS vitality_afterglow_turns (
                    owner_scope_key TEXT NOT NULL, persona_id TEXT NOT NULL,
                    source_turn_id TEXT NOT NULL, observed_at REAL NOT NULL,
                    PRIMARY KEY(owner_scope_key, persona_id, source_turn_id)
                )""")
                conn.execute("""CREATE INDEX IF NOT EXISTS idx_vitality_afterglow_turn_time
                    ON vitality_afterglow_turns(owner_scope_key, persona_id, observed_at)""")
                new_key = self._schema_cache_key()
                if new_key is not None:
                    if len(self._INITIALIZED_DBS) > 128:
                        self._INITIALIZED_DBS.clear()
                    self._INITIALIZED_DBS.add(new_key)
                yield conn

    def record_turn_afterglow(
        self,
        scope_key: str,
        persona_id: str,
        *,
        source_turn_id: str,
        source_revision: str | int = "",
        user_text: str,
        reply_text: str,
        cat_tone: str = "",
        now_ts: float,
        ttl_seconds: float = AFTERGLOW_TTL,
        conversation_id: str = "",
        config_generation: int | None = None,
    ) -> AfterglowCue | None:
        """Apply at most one observation per source turn and return a new cue."""
        if not (scope_key and persona_id and source_turn_id and math.isfinite(now_ts)):
            return None
        dismissed = is_dismissal_text(user_text)
        closed = is_topic_closed_text(user_text) or is_topic_closed_text(reply_text)
        signal = extract_afterglow_cue(
            user_text=user_text,
            reply_text=reply_text,
            cat_tone=cat_tone,
            now_ts=now_ts,
        )
        if (
            closed and not _SWITCH.match(user_text)
        ) or not 0 < ttl_seconds <= AFTERGLOW_TTL:
            signal = None
        if not (dismissed or closed or signal):
            return None
        with self._write() as conn:
            if any(self.is_revoked(scope_key, persona_id, source_id) for source_id in (
                source_turn_id, conversation_id,
            )):
                return None
            scope = (scope_key, persona_id)
            latest = conn.execute(
                """SELECT MAX(observed_at) FROM vitality_afterglow_turns
                WHERE owner_scope_key=? AND persona_id=?""",
                scope,
            ).fetchone()[0]
            inserted = conn.execute(
                """INSERT OR IGNORE INTO vitality_afterglow_turns
                VALUES (?,?,?,?)""",
                (*scope, source_turn_id, now_ts),
            ).rowcount
            if not inserted or (latest is not None and now_ts < latest):
                return None
            conn.execute(
                """UPDATE vitality_afterglow_cues SET status='expired'
                WHERE owner_scope_key=? AND persona_id=? AND status='eligible' AND expires_at<=?""",
                (*scope, now_ts),
            )
            if dismissed or closed:
                conn.execute(
                    """UPDATE vitality_afterglow_cues SET status=?
                    WHERE owner_scope_key=? AND persona_id=? AND status='eligible'""",
                    ("revoked" if dismissed else "resolved", *scope),
                )
            if signal is None:
                return None
            conn.execute(
                """UPDATE vitality_afterglow_cues SET status='resolved'
                WHERE owner_scope_key=? AND persona_id=? AND status='eligible' AND topic_key=?""",
                (*scope, signal.topic_key),
            )
            cue = AfterglowCue(
                uuid4().hex,
                scope_key,
                persona_id,
                source_turn_id,
                source_revision,
                signal.topic_key,
                signal.kind,
                signal.cat_tone,
                signal.safe_hint,
                "observed",
                now_ts,
                now_ts + ttl_seconds,
                conversation_id,
                config_generation,
            )
            conn.execute(
                "INSERT INTO vitality_afterglow_cues VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                astuple(cue),
            )
            conn.execute(
                "UPDATE vitality_afterglow_cues SET status='eligible' WHERE cue_id=?",
                (cue.cue_id,),
            )
            conn.execute(
                """UPDATE vitality_afterglow_cues SET status='revoked' WHERE cue_id IN (
                SELECT cue_id FROM vitality_afterglow_cues WHERE owner_scope_key=? AND persona_id=?
                AND status='eligible' ORDER BY kind='cat_tone', created_at DESC, rowid DESC
                LIMIT -1 OFFSET ?)""",
                (*scope, _ACTIVE_CAP),
            )
            status = conn.execute(
                "SELECT status FROM vitality_afterglow_cues WHERE cue_id=?",
                (cue.cue_id,),
            ).fetchone()[0]
            return replace(cue, status=status)

    def list_active(
        self, scope_key: str, persona_id: str, *, now_ts: float
    ) -> list[AfterglowCue]:
        """Read the current scoped eligible cues without creating or updating the database."""
        if not self.db_path.is_file() or not math.isfinite(now_ts):
            return []
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            try:
                rows = conn.execute(
                    """SELECT * FROM vitality_afterglow_cues
                    WHERE owner_scope_key=? AND persona_id=? AND status='eligible'
                    AND created_at<=? AND expires_at>?
                    ORDER BY kind='cat_tone', created_at DESC, rowid DESC LIMIT ?""",
                    (scope_key, persona_id, now_ts, now_ts, _ACTIVE_CAP),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table: vitality_afterglow_cues" not in str(exc):
                    raise
                return []
        return [
            replace(cue, safe_hint=_cue_fact(cue.kind, cue.cat_tone))
            for row in rows if (cue := AfterglowCue(*row))
            and not any(self.is_revoked(scope_key, persona_id, source_id) for source_id in cue.source_ids)
        ]

    def persist_conversation_revocations(self, conversation_ids: tuple[str, ...]) -> None:
        if not self.db_path.is_file():
            return
        with self._write() as conn:
            conn.executemany(
                "UPDATE vitality_afterglow_cues SET status='revoked' WHERE conversation_id=?",
                ((conversation_id,) for conversation_id in conversation_ids),
            )

    def resolve_topic(self, scope_key: str, persona_id: str, topic_key: str) -> int:
        """Resolve the matching topic within the given owner and persona."""
        return self._finish(scope_key, persona_id, "resolved", topic_key=topic_key)

    def dismiss_cue(self, scope_key: str, persona_id: str, cue_id: str) -> int:
        """Revoke a single cue within the given owner and persona."""
        self.revoke_source(scope_key, persona_id, cue_id)
        return self._finish(scope_key, persona_id, "revoked", cue_id=cue_id)

    def revoke_scope(self, scope_key: str, persona_id: str) -> int:
        """Revoke every active cue within the given owner and persona."""
        self.revoke_source(scope_key, persona_id, "")
        return self._finish(scope_key, persona_id, "revoked")

    def _finish(
        self, scope_key, persona_id, status, *, topic_key=None, cue_id=None
    ) -> int:
        if not self.db_path.is_file():
            return 0
        with self._write() as conn:
            return conn.execute(
                """UPDATE vitality_afterglow_cues SET status=?
                WHERE owner_scope_key=? AND persona_id=? AND status='eligible'
                AND (? IS NULL OR topic_key=?) AND (? IS NULL OR cue_id=?)""",
                (status, scope_key, persona_id, topic_key, topic_key, cue_id, cue_id),
            ).rowcount
