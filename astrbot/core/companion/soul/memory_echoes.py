"""Select occasional callbacks to committed owner-private life facts."""

import math
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock

from astrbot.core.companion.soul.afterglow import (
    is_dismissal_text,
    is_topic_closed_text,
)
from astrbot.core.companion.soul.vitality_events import FACT_LABELS, VitalityEventStore

_DAY = 86400
_REF_COOLDOWN = 7 * _DAY
CARE_MAX_AGE = 7 * _DAY
_CARE_MIN_AGE = _DAY // 2
_CARE_TOPICS = {
    "考试": ("考试", "期末考", "考完", "学校", "复习"),
    "答辩": ("答辩", "论文", "答完"),
    "聚餐": ("聚餐", "聚会", "饭局"),
    "出行": ("出行", "旅行", "出差", "行程"),
    "面试": ("面试", "面完"),
    "演出": ("演出", "表演"),
    "比赛": ("比赛", "参赛", "赛完"),
    "交付": ("交付", "上线", "发布", "交付完", "上线完"),
    "汇报": ("汇报", "报告", "汇报完"),
}
_CARE_EVENT = "|".join(_CARE_TOPICS)
_CARE_EVENT += "|期末考|聚会|旅行|出差|表演|上线|发布"
_CARE_DAY = r"今天|今晚|明天|明早|后天|(?:下|这|本)?(?:周|星期)[一二三四五六日天]"
_CARE_PLAN = re.compile(
    rf"^我\s*(?:(?:很|挺)?期待)?"
    rf"(?P<day>{_CARE_DAY}|最近|近期|过几天|这几天|这两天|很快)\s*"
    rf"(?:早上|上午|中午|下午|晚上)?(?:就|有|个|场|得|要|会|准备|打算|将|去|参加|做|"
    rf"挺期待|很期待|期待|一场|一次|上台|项目|版本)*"
    rf"(?P<event>{_CARE_EVENT})(?=$|[\s，。！!、,.；;]|了|预计|大概|定在|安排在)"
)
_CARE_REJECT = re.compile(
    r"[‘’“”\"'「」『』`<>？?]|(?:台词|转述|听说|说我|他说|她说|开玩笑|玩梗|假如|如果|"
    r"也许|可能|万一|取消|延期|改期|推迟|不再|不去|不参加|不用|不想|不做|不打算|没法|不会|没安排|"
    r"他|她|朋友|同事|家人|头疼|头痛|不舒服|生病|诊断|病|药|医院|手术|私密|隐私|困境|家暴|欠债)"
)
_CARE_END = re.compile(
    r"(?:预计|大概|到)?(早上|上午|中午|下午|晚上)?\s*([0-9]{1,2}|[零一二两三四五六七八九十]{1,3})"
    r"(?:[:：]([0-9]{2})|点(?:([0-9]{1,2})分|(半))?)\s*(?:左右)?(?:结束|考完|做完|完成|收工)"
)
_CARE_YIELD = re.compile(
    r"(?:^\s*/|```|traceback|\b(?:[a-z]*error\s*[:：]|[a-z]*exception\b|stack trace)"
    r"|紧急|急需|排障|故障|告警|宕机|崩溃|报错|堆栈|立刻|立即|马上|务必|救火"
    r"|^\s*(?:(?:请|麻烦)?(?:你)?(?:帮我|给我|替我)|请(?:查|改|修|处理|执行|回答|写|跑)))",
    re.IGNORECASE,
)
_CARE_CLOSED = re.compile(
    r"^\s*(?:我\s*)?(?:今天|昨天)?(?:已经|刚刚?|总算|终于)?\s*"
    r"(?:(?P<event>考试|期末考|答辩|聚餐|聚会|出行|旅行|出差|面试|演出|表演|比赛|交付|上线|发布|汇报)"
    r"\s*(?:已经|刚刚?|总算|终于)?\s*)?"
    r"(?:考完|答完|面完|赛完|交付完|上线完|汇报完|结束|完成|取消|不参加|不去了)了?"
    r"(?=$|[，。！!,.；;\s])"
)
_TAGS = {
    "drawing_done": (
        "画画",
        "绘画",
        "画作",
        "插画",
        "画稿",
        "drawing",
        "painting",
        "illustration",
    ),
    "music_played": ("听歌", "音乐", "首歌", "歌曲", "music", "song", "playlist"),
    "music_shared": ("听歌", "音乐", "首歌", "歌曲", "music", "song", "playlist"),
    "desk_note": ("便签", "留言", "note", "memo"),
    "desk_ritual": ("书桌", "仪式", "desk", "ritual"),
    "life_activity": ("生活活动", "life activity"),
}


@dataclass(frozen=True, slots=True)
class EchoCandidate:
    ref_id: str
    scope_key: str
    persona_id: str
    date_bucket: str
    topic_tags: tuple[str, ...]
    fact_label: str
    provenance: str
    created_at: float
    source_id: str = ""
    config_generation: int | None = None

    @property
    def source_ids(self) -> tuple[str, ...]:
        return (self.ref_id, self.source_id)


@dataclass(frozen=True, slots=True)
class CareEchoCandidate(EchoCandidate):
    event_day: str = ""
    expected_end_ts: float | None = None

    @property
    def expires_at(self) -> float:
        limit = self.created_at + CARE_MAX_AGE
        return limit if self.expected_end_ts is None else min(limit, self.expected_end_ts + 2 * _DAY)


def extract_short_term_care_candidate(
    text: str, *, scope_key: str, persona_id: str, source_id: str,
    local_now: datetime, config_generation: int,
) -> CareEchoCandidate | None:
    """Project an explicit recent first-person plan into fixed topic metadata.

    Args:
        text: Original text from an authorized owner turn.
        scope_key: Verified private scope.
        persona_id: Persona that received the turn.
        source_id: Original native message ID.
        local_now: Observation time in the conversation's local zone.
        config_generation: Owner configuration revision.

    Returns:
        The allowlisted projection, or None for ambiguous or sensitive text.
    """
    text = text.strip()
    if (
        not (scope_key and persona_id and source_id and config_generation >= 0)
        or _CARE_REJECT.search(text) or _CARE_YIELD.search(text)
        or not (plan := _CARE_PLAN.match(text))
    ):
        return None
    label = next(key for key, tags in _CARE_TOPICS.items() if plan["event"] in tags)
    day_text = plan["day"]
    day = local_now.date()
    if day_text[-1] in "一二三四五六日天" and ("周" in day_text or "星期" in day_text):
        weekday = "一二三四五六日".index(day_text[-1].replace("天", "日"))
        offset = weekday - day.weekday()
        if day_text.startswith("下") or (day_text[0] in "周星" and offset < 0):
            offset += 7
        day += timedelta(days=offset)
        if not 0 <= offset < 7:
            return None
    elif day_text in {"明天", "明早", "后天"}:
        day += timedelta(days=2 if day_text == "后天" else 1)
    elif day_text not in {"今天", "今晚"}:
        day = None

    expected_end = None
    if end := _CARE_END.search(text, plan.end()):
        if day is None:
            return None
        period, hour_text, minutes, point_minutes, half = end.groups()
        digits = "零一二三四五六七八九"
        hour_text = hour_text.replace("两", "二")
        if hour_text.isascii():
            hour = int(hour_text)
        elif re.fullmatch(r"[一二]?十[一二三四五六七八九]?", hour_text):
            tens, _, units = hour_text.partition("十")
            hour = (digits.index(tens) if tens else 1) * 10 + (digits.index(units) if units else 0)
        elif hour_text in digits:
            hour = digits.index(hour_text)
        else:
            return None
        minute = int(minutes or point_minutes or ("30" if half else "0"))
        if period in {"中午", "下午", "晚上"} and hour < 12:
            hour += 12
        if hour >= 24 or minute >= 60:
            return None
        expected_end = local_now.replace(
            year=day.year, month=day.month, day=day.day,
            hour=hour, minute=minute, second=0, microsecond=0,
        ).timestamp()
        if expected_end <= local_now.timestamp():
            return None

    event_day = day.isoformat() if day is not None else ""
    date_bucket = local_now.date().isoformat()
    return CareEchoCandidate(
        f"care:{label}:{event_day or date_bucket}", scope_key, persona_id, date_bucket,
        _CARE_TOPICS[label], label, "short_term_care", local_now.timestamp(), source_id,
        config_generation, event_day, expected_end,
    )


def care_echo_closure(text: str) -> tuple[str, ...] | None:
    """Return the topics closed by an original owner message, or an empty tuple for all."""
    if _CARE_YIELD.search(text) or re.search(r"[？?]", text):
        return None
    if is_dismissal_text(text) or re.match(r"^\s*别提(?:这个|这件事)", text):
        return ()
    if match := re.match(rf"^\s*(?:我\s*)?(?:已经)?(?:不参加|取消了?)({_CARE_EVENT})了?(?=$|[，。！!,.；;\s])", text):
        return (match[1],)
    if match := _CARE_CLOSED.match(text):
        return (match["event"],) if match["event"] else tuple(
            tag for tag in ("考完", "答完", "面完", "赛完", "交付完", "上线完", "汇报完")
            if tag in match[0]
        )
    if is_topic_closed_text(text) and not re.match(r"^\s*(?:换|不聊|聊点|(?:let's )?change|switch)", text, re.I):
        return ()
    return None


def choose_care_echo(
    candidates: tuple[EchoCandidate, ...], *, current_text: str, now_ts: float,
    scope_key: str, persona_id: str,
) -> CareEchoCandidate | None:
    """Choose a related care echo without changing its exposure budget."""
    if (
        not math.isfinite(now_ts) or _CARE_YIELD.search(current_text)
        or care_echo_closure(current_text) is not None
        or is_topic_closed_text(current_text) or _CARE_REJECT.search(current_text)
        or _CARE_PLAN.match(current_text.strip())
    ):
        return None
    eligible = []
    for item in candidates:
        if not isinstance(item, CareEchoCandidate) or (
            item.scope_key != scope_key or item.persona_id != persona_id
            or not item.created_at + _CARE_MIN_AGE <= now_ts < item.expires_at
            or (item.expected_end_ts is not None and now_ts < item.expected_end_ts)
        ):
            continue
        score = sum(tag in current_text for tag in item.topic_tags)
        if score:
            eligible.append((score, item.created_at, item.ref_id, item))
    return max(eligible, key=lambda match: match[:3])[-1] if eligible else None


def shared_story_score(question, terms, title, body, age):
    """Score an already authorized story without issuing another embedding request."""
    if (
        not 3 * _DAY <= age <= 180 * _DAY
        or is_dismissal_text(question)
        or is_topic_closed_text(question)
        or re.search(
            r"紧急|报错|排障|排查|故障|救命|崩溃|打不开|traceback|debug", question, re.I
        )
    ):
        return 0
    text = (title + " " + body).casefold()
    matches = {term for term in terms if len(term) >= 2 and term in text}
    return len(matches) if len(matches) >= 2 or any(len(t) >= 5 for t in matches) else 0


def build_echo_candidates(
    event_store: VitalityEventStore,
    *,
    scope_key: str,
    persona_id: str,
    now_ts: float,
    min_age_days: float = 2,
    max_age_days: float = 30,
    limit: int = 32,
    config_generation: int | None = None,
) -> list[EchoCandidate]:
    """Project allowlisted fact kinds into the verified owner's scope."""
    if (
        not scope_key
        or not persona_id
        or not math.isfinite(now_ts)
        or not 0 < min_age_days <= max_age_days < math.inf
        or limit <= 0
    ):
        return []
    rows = event_store.list_facts_in_window(
        persona_id,
        start_ts=now_ts - max_age_days * _DAY,
        end_ts=math.nextafter(now_ts - min_age_days * _DAY, math.inf),
        limit=limit,
        # A completed artwork has no owner grant here. Shared copies carry
        # their own revocable authorization in chat and desk evidence.
        for_shared_echo=True,
    )
    return [
        EchoCandidate(
            fact.event_id,
            scope_key,
            persona_id,
            datetime.fromtimestamp(fact.occurred_at_utc, timezone.utc)
            .date()
            .isoformat(),
            _TAGS[fact.kind],
            FACT_LABELS[fact.kind],
            "life_fact",
            fact.occurred_at_utc,
            fact.source_ref,
            config_generation,
        )
        for fact in rows
        if fact.persona_id == persona_id and fact.kind in _TAGS
    ]


class EchoExposureTracker:
    """Reserve a scoped offer with optional SQLite/SoulStateStore persistence."""

    def __init__(
        self,
        *,
        ready: bool = True,
        store=None,
        db_path: Path | str | None = None,
    ):
        self.ready = ready
        self._lock = Lock()
        self._last_ts = float("-inf")
        self._days: dict[tuple[str, str], str] = {}
        self._refs: dict[tuple[str, str, str], float] = {}
        self._store = None
        self._db_path: Path | None = None
        if store is not None:
            if isinstance(store, (Path, str)):
                self._db_path = Path(store)
            elif callable(getattr(store, "transaction", None)):
                self._store = store
            elif getattr(store, "db_path", None) is not None:
                self._db_path = Path(store.db_path)
            else:
                raise TypeError("EchoExposureTracker store must be a SoulStateStore or SQLite path")
        elif db_path is not None:
            self._db_path = Path(db_path)
        if self._store is not None or self._db_path is not None:
            self._hydrate_persisted()

    @contextmanager
    def _persistence_tx(self, *, read_only: bool = False):
        if self._store is not None:
            with self._store.transaction(read_only=read_only) as conn:
                yield conn
            return
        assert self._db_path is not None
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(
            sqlite3.connect(
                str(self._db_path),
                timeout=5,
                isolation_level=None,
                check_same_thread=False,
            )
        ) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 5000")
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

    def _ensure_tables(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS echo_exposure_days (
                scope_key TEXT NOT NULL,
                persona_id TEXT NOT NULL,
                local_date TEXT NOT NULL,
                last_ts REAL NOT NULL,
                PRIMARY KEY (scope_key, persona_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS echo_exposure_refs (
                scope_key TEXT NOT NULL,
                persona_id TEXT NOT NULL,
                ref_id TEXT NOT NULL,
                seen_ts REAL NOT NULL,
                PRIMARY KEY (scope_key, persona_id, ref_id)
            )
            """
        )

    def _hydrate_persisted(self) -> None:
        with self._persistence_tx(read_only=False) as conn:
            self._ensure_tables(conn)
            for row in conn.execute(
                "SELECT scope_key, persona_id, local_date, last_ts FROM echo_exposure_days"
            ).fetchall():
                scope = (str(row[0]), str(row[1]))
                local_date = str(row[2])
                ts = float(row[3])
                if local_date > self._days.get(scope, ""):
                    self._days[scope] = local_date
                if math.isfinite(ts):
                    self._last_ts = max(self._last_ts, ts)
            for row in conn.execute(
                "SELECT scope_key, persona_id, ref_id, seen_ts FROM echo_exposure_refs"
            ).fetchall():
                ref = (str(row[0]), str(row[1]), str(row[2]))
                ts = float(row[3])
                if math.isfinite(ts):
                    self._refs[ref] = max(ts, self._refs.get(ref, float("-inf")))
                    self._last_ts = max(self._last_ts, ts)

    def _persist_ref(self, scope_key: str, persona_id: str, ref_id: str, seen_ts: float) -> None:
        if self._store is None and self._db_path is None:
            return
        with self._persistence_tx(read_only=False) as conn:
            self._ensure_tables(conn)
            conn.execute(
                "DELETE FROM echo_exposure_refs WHERE (? - seen_ts) >= ?",
                (seen_ts, _REF_COOLDOWN),
            )
            conn.execute(
                """
                INSERT INTO echo_exposure_refs (scope_key, persona_id, ref_id, seen_ts)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope_key, persona_id, ref_id)
                DO UPDATE SET seen_ts = MAX(echo_exposure_refs.seen_ts, excluded.seen_ts)
                """,
                (scope_key, persona_id, ref_id, seen_ts),
            )

    def _persist_reservation(
        self, scope_key: str, persona_id: str, ref_id: str, local_date: str, now_ts: float
    ) -> bool:
        if self._store is None and self._db_path is None:
            return True
        with self._persistence_tx(read_only=False) as conn:
            self._ensure_tables(conn)
            if (
                conn.execute(
                    "SELECT 1 FROM echo_exposure_days WHERE scope_key=? AND persona_id=? AND local_date>=?",
                    (scope_key, persona_id, local_date),
                ).fetchone()
                or conn.execute(
                    "SELECT 1 FROM echo_exposure_refs WHERE scope_key=? AND persona_id=? AND ref_id=? AND seen_ts>?",
                    (scope_key, persona_id, ref_id, now_ts - _REF_COOLDOWN),
                ).fetchone()
            ):
                return False
            conn.execute(
                """
                INSERT INTO echo_exposure_days (scope_key, persona_id, local_date, last_ts)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope_key, persona_id)
                DO UPDATE SET local_date = excluded.local_date, last_ts = excluded.last_ts
                """,
                (scope_key, persona_id, local_date, now_ts),
            )
            conn.execute(
                "DELETE FROM echo_exposure_refs WHERE (? - seen_ts) >= ?",
                (now_ts, _REF_COOLDOWN),
            )
            conn.execute(
                """
                INSERT INTO echo_exposure_refs (scope_key, persona_id, ref_id, seen_ts)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope_key, persona_id, ref_id)
                DO UPDATE SET seen_ts = MAX(echo_exposure_refs.seen_ts, excluded.seen_ts)
                """,
                (scope_key, persona_id, ref_id, now_ts),
            )

        return True

    def is_finished(self, item: CareEchoCandidate, now_ts: float) -> bool:
        """Check the existing reference cooldown for an individual care item."""
        with self._lock:
            ref = (item.scope_key, item.persona_id, item.ref_id)
            return now_ts - self._refs.get(ref, float("-inf")) < _REF_COOLDOWN

    def finish(self, *, scope_key: str, persona_id: str, ref_id: str, now_ts: float) -> None:
        """Settle a reference without charging its scope's daily exposure budget."""
        with self._lock:
            ref = (scope_key, persona_id, ref_id)
            self._refs = {
                key: seen for key, seen in self._refs.items() if now_ts - seen < _REF_COOLDOWN
            }
            seen_ts = max(now_ts, self._refs.get(ref, float("-inf")))
            self._refs[ref] = seen_ts
            self._persist_ref(scope_key, persona_id, ref_id, seen_ts)

    def reserve(
        self,
        *,
        scope_key: str,
        persona_id: str,
        ref_id: str,
        local_date: str,
        now_ts: float,
    ) -> bool:
        """Charge the daily and reference budgets atomically if both are available."""
        try:
            if date.fromisoformat(local_date).isoformat() != local_date:
                return False
        except (TypeError, ValueError):
            return False
        if not (
            self.ready and scope_key and persona_id and ref_id and math.isfinite(now_ts)
        ):
            return False
        if not self._lock.acquire(blocking=False):
            return False
        try:
            scope = (scope_key, persona_id)
            ref = (*scope, ref_id)
            if (
                not self.ready
                or now_ts < self._last_ts
                or local_date <= self._days.get(scope, "")
            ):
                return False
            if now_ts - self._refs.get(ref, float("-inf")) < _REF_COOLDOWN:
                return False
            if not self._persist_reservation(
                scope_key, persona_id, ref_id, local_date, now_ts
            ):
                return False
            self._last_ts = now_ts
            self._days[scope] = local_date
            self._refs = {
                key: seen
                for key, seen in self._refs.items()
                if now_ts - seen < _REF_COOLDOWN
            }
            self._refs[ref] = now_ts
            return True
        finally:
            self._lock.release()


def select_echo_candidate(
    candidates,
    *,
    current_text: str,
    now_ts: float,
    local_date: str,
    scope_key: str,
    persona_id: str,
    tracker: EchoExposureTracker | None,
) -> EchoCandidate | None:
    """Rank scoped fact callbacks by tag overlap, recency, and stable reference ID."""
    if (
        tracker is None
        or not tracker.ready
        or not math.isfinite(now_ts)
        or is_dismissal_text(current_text)
        or is_topic_closed_text(current_text)
    ):
        return None
    text = re.sub(r"\s+", " ", current_text.casefold())
    scored = []
    for candidate in candidates:
        if (
            candidate.scope_key != scope_key
            or candidate.persona_id != persona_id
            or candidate.provenance != "life_fact"
            or not candidate.created_at < now_ts
        ):
            continue
        score = 0
        for tag in set(candidate.topic_tags):
            tag = tag.casefold()
            if tag and (
                re.search(rf"\b{re.escape(tag)}\b", text, re.ASCII)
                if tag.isascii()
                else tag in text
            ):
                score += 1
        if score:
            scored.append((-score, -candidate.created_at, candidate.ref_id, candidate))
    for _, _, _, candidate in sorted(scored, key=lambda match: match[:3]):
        if tracker.reserve(
            scope_key=scope_key,
            persona_id=persona_id,
            ref_id=candidate.ref_id,
            local_date=local_date,
            now_ts=now_ts,
        ):
            return candidate
    return None
