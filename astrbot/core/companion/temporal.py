"""Original relative windows with attributed source/occurrence/record times."""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Asia/Shanghai")

_PERIOD_SPECS = (
    (("下午", "午后"), 12, 18, "下午"),
    (("上午",), 6, 12, "上午"),
    (("早上", "清晨", "早晨", "一早", "今早", "今晨", "昨早", "昨晨"), 5, 11, "早上"),
    (("中午", "午间", "今午", "昨午"), 11, 14, "中午"),
    (("傍晚", "黄昏"), 17, 20, "傍晚"),
    (("今晚", "今夜", "晚上", "夜里", "夜晚", "昨晚", "昨夜", "前晚", "前夜"), 18, 24, "晚上"),
)

_BACKGROUND_DATE_RE = re.compile(
    r"(?:今天|今日|现在|此刻|目前|如今)(?:是|为|已经|已是|已经是|都已经是)"
    r"(?:(?:20\d{2}|去年|前年|今年)[-/.年])?"
    r"\d{1,2}[-/.月]\d{1,2}[日号]?(?:了|啦|呢|啊|吧)?"
)

_SCHEDULED_CUE_RE = re.compile(
    r"(?:之前|早先|前两天|昨天|前天|上周|之前说好|早就)?(?:定在|约在|约好|安排在|计划在|原定|定好|说好|改到|提到过要)"
    r"|定在.{0,12}(?:的(?:事|事情|约|约定|安排|计划|活动|会议|任务))"
    r"|约在.{0,12}(?:的(?:事|事情|约|约定|安排|计划|活动|会议|任务))"
)

_PROPOSAL_OR_TALK_QUERY_RE = re.compile(
    r"(?:什么时候|何时|哪天)(?:定下|定好|约好|约的|提出|提的|改的|取消)"
    r"|(?:新约了|刚约了|提出过?|提出了|聊了|聊过|聊的|说了|说过|谈过|讲过|取消了)"
)

_EXECUTION_SCHEDULE_QUERY_RE = re.compile(
    r"(?:有(?:什么|啥|哪些|没有)|看看|查一下|是什么|是啥|还是|还去|改(?:到|成)?哪天).{0,8}(?:安排|计划|约定|日程|行程|待办)"
    r"|(?:安排|计划|约定|日程|行程).{0,6}(?:是什么|是啥|有哪些|有什么|改(?:到|成)?哪天|还在吗|吗|呢)"
    r"|(?:明天|明日|明早|明午|明晚|后天)(?:上午|下午|中午|晚上|早上)?(?:有(?:什么|啥|哪些)|要做什么|要去哪|去哪|见谁|是不是还去|还去)"
)

_FUTURE_RELATIVE_RE = re.compile(r"(?:明早|明晨|明午|明晚|明夜|明天|明日|后天)")

_SCHEDULED_TARGET_PREFIX_RE = re.compile(
    r"(?:定在|约在|约好|安排在|计划在|原定|原定在|定好|说好|改到|改成|改在|推迟到|延期到|排在|提到过要)$"
)

_SCHEDULED_PROPOSAL_SUFFIX_RE = re.compile(
    r"^(?:的|时候)?(?:定在|约在|约好|约了|安排在|计划在|原定|定好|说好|改到|改成|改在|约定|提出|提起|提到)"
)

_COMPARE_CONNECTOR_RE = re.compile(r"(?:和|与|跟|对比|相比|分别|以及|到|至|~|—)")

_DISCRETE_COMPARE_RE = re.compile(r"(?:和|与|跟|对比|相比|分别|以及)")

_QUESTION_CUE_RE = re.compile(
    r"(?:聊了|聊过|聊的|说了|说过|说的|提过|提的|谈过|讲过|问过|做过|定的|约的|发生|记得|还记|什么|啥|哪些|怎么|如何|吗|呢|？|\?)"
)

_TIME_HINT_RE = re.compile(
    r"(?:20\d{2}[-/.年]|(?:去年|前年|今年)\d|\d{1,2}月\d{1,2}[日号]|"
    r"(?:上个?|上一|本|这[个一]?|下个?|下一)?(?:周|星期|礼拜)[一二三四五六日天](?![末期围边年岁转密])|"
    r"(?:大前|前两|前几|头两|前|昨|今|明|后)[天日早晨午晚夜]|"
    r"(?:上个?|上一|本|这[个一]?)[月周]|(?:最近|近|过去)(?:[一二两三四五六七八九十\d]+[天月周]|几天|一个月|一周)|"
    r"上午|下午|午后|早上|清晨|早晨|一早|中午|午间|傍晚|黄昏|晚上|夜里|夜晚)"
)

_WEEKDAY_RE = re.compile(
    r"(上个?|上一|本|这[个一]?|下个?|下一)?(?:周|星期|礼拜)([一二三四五六日天])(?![末期围边年岁转密])"
)
_WEEKDAY_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

_FAST_PATH_MAX_LEN = 4096
_STREAM_CHUNK_SIZE = 8192
_STREAM_CHUNK_OVERLAP = 256
_STREAM_MAX_CLAUSES = 64
_STREAM_CLAUSE_DELIM_RE = re.compile(r"[，,。；;？?！!\r\n]")
_STREAM_TRIGGER_RE = re.compile(
    r"(?:20\d{2}[-/.年]|(?:去年|前年|今年)\d|\d{1,2}月\d{1,2}[日号]|"
    r"(?:上个?|上一|本|这[个一]?|下个?|下一)?(?:周|星期|礼拜)[一二三四五六日天](?![末期围边年岁转密])|"
    r"(?:大前|前两|前几|头两|前|昨|今|明|后)[天日早晨午晚夜]|"
    r"(?:上个?|上一|本|这[个一]?)[月周]|(?:最近|近|过去)(?:[一二两三四五六七八九十\d]+[天月周]|几天|一个月|一周)|"
    r"上午|下午|午后|早上|清晨|早晨|一早|中午|午间|傍晚|黄昏|晚上|夜里|夜晚|"
    r"那天|当天|那时候|当时|哪天|改到|改成|改在|改为|改期|取消|推迟|延期|不是|并非|排除|除了|对比|相比|分别|"
    r"聊了什么|聊过什么|说了什么|说过什么|发生了什么|有什么|有哪些|安排|计划|约定|日程|行程)"
)

_EXPLICIT_YMD_RE = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})[日号]?")
_REL_YEAR_MD_RE = re.compile(r"(去年|前年|今年)(\d{1,2})月(\d{1,2})[日号]?")
_EXPLICIT_MD_RE = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})[日号]")

_NEGATION_PREFIX_RE = re.compile(
    r"(?:不是在?|并非|别看|不要看|不看|先不看|排除|除了|不是说|"
    r"别误会成?|不要误会成?|别当成|不要当成|别搞混成?|别混成|别算成|不算|不用看|别查|不要查|不是指)$"
)

_DOUBLE_NEGATION_PREFIX_RE = re.compile(r"(?:并非不是|并不是不是|不是没|不能不算)$")

_RHETORICAL_PREFIX_RE = re.compile(r"(?:不是说?|难道不是)$")
_RHETORICAL_SUFFIX_RE = re.compile(r"(?:吗|嘛|么|\?|？)$")

_SALIENT_DECISION_RE = re.compile(
    r"(?:改到|改成|改在|改为|改期|取消|不去了|不算了?|推迟|延期|不要插话|不用插话|别插话|别回复|别说话|先别说|"
    r"换成|其实|但是|不过|后来|最后|最终|还是不|已经|不再|并非|不是|改天|另约|原定|定在|约好|约在)"
)

_SALIENT_CLAUSE_SPLIT_RE = re.compile(r"(?<=[。！？!\n；;])")


def _stream_extract_clauses(
    raw_text: str,
    *,
    chunk_size: int = _STREAM_CHUNK_SIZE,
    overlap: int = _STREAM_CHUNK_OVERLAP,
    max_clauses: int = _STREAM_MAX_CLAUSES,
    trigger_re: re.Pattern[str] = _STREAM_TRIGGER_RE,
    radius: int = 200,
) -> tuple[list[tuple[int, int, str]], bool]:
    """Stream over arbitrarily long text with overlapping chunks and exact offset dedup.

    Never joins non-adjacent head/tail fragments into synthetic clauses or dates.
    Returns ``(clauses, partial_coverage)`` where each clause is
    ``(abs_start, abs_end, raw_slice)`` in ascending source-offset order.
    """
    n = len(raw_text)
    if n == 0:
        return [], False
    step = max(1, chunk_size - overlap)
    spans: list[tuple[int, int]] = []
    pos = 0
    while pos < n:
        end = min(n, pos + chunk_size)
        chunk = raw_text[pos:end]
        for match in trigger_re.finditer(chunk):
            m_start = match.start()
            m_end = match.end()
            # Expand to nearest delimiter within bounded radius inside this chunk.
            left_limit = max(0, m_start - radius)
            left_cut = left_limit
            for delim in _STREAM_CLAUSE_DELIM_RE.finditer(chunk, left_limit, m_start):
                left_cut = delim.end()
            right_limit = min(len(chunk), m_end + radius)
            right_delim = _STREAM_CLAUSE_DELIM_RE.search(chunk, m_end, right_limit)
            right_cut = right_delim.end() if right_delim is not None else right_limit
            abs_s = pos + left_cut
            abs_e = pos + right_cut
            if abs_s < abs_e:
                spans.append((abs_s, abs_e))
        if end >= n:
            break
        pos += step

    if not spans:
        return [], False

    spans.sort(key=lambda item: (item[0], item[1]))
    deduped: list[tuple[int, int]] = []
    for s, e in spans:
        if deduped and s < deduped[-1][1]:
            # Only merge overlapping captures of the same sentence/overlap region.
            prev_s, prev_e = deduped[-1]
            if e <= prev_e:
                continue
            gap_text = raw_text[prev_e:e]
            if not _STREAM_CLAUSE_DELIM_RE.search(raw_text[s:prev_e]):
                deduped[-1] = (prev_s, max(prev_e, e))
            elif gap_text.strip():
                deduped.append((prev_e, e))
        else:
            deduped.append((s, e))

    clauses = [
        (s, e, raw_text[s:e])
        for s, e in deduped
        if raw_text[s:e].strip()
    ]
    partial_coverage = False
    if len(clauses) > max_clauses:
        partial_coverage = True
        scored: list[tuple[tuple[int, int, int, int], int]] = []
        total = len(clauses)
        for idx, (_s, _e, text_slice) in enumerate(clauses):
            compact_slice = re.sub(r"\s+", "", text_slice).lower()
            is_q = 1 if (_QUESTION_CUE_RE.search(compact_slice) or "?" in compact_slice or "？" in compact_slice) else 0
            is_neg = 1 if any(k in compact_slice for k in ("不是", "并非", "排除", "除了", "别看", "不看", "不算")) else 0
            is_dec = 1 if _SALIENT_DECISION_RE.search(compact_slice) else 0
            is_edge = 1 if (idx < 2 or idx >= total - 4) else 0
            prio = is_q * 4 + is_neg * 3 + is_dec * 3 + is_edge
            scored.append(((prio, is_q, is_dec + is_neg, idx), idx))
        keep_indices = sorted(
            idx for _key, idx in sorted(scored, reverse=True)[:max_clauses]
        )
        clauses = [clauses[i] for i in keep_indices]
    return clauses, partial_coverage


def extract_salient_excerpt(
    text: str,
    max_chars: int,
    *,
    preserve_dates: bool = True,
    preserve_decisions: bool = True,
) -> str:
    """Bounded fact-preserving excerpt retaining head, salient mid-text dates/corrections, and tail."""
    raw = str(text or "")
    if max_chars <= 0:
        return ""
    if len(raw) <= max_chars:
        return raw
    if max_chars <= 24:
        return raw[:max_chars]

    if len(raw) > 32768:
        stream_clauses, _ = _stream_extract_clauses(
            raw,
            chunk_size=16384,
            overlap=256,
            max_clauses=96,
            radius=240,
        )
        clauses = stream_clauses
    else:
        clauses = []
        pos = 0
        for part in _SALIENT_CLAUSE_SPLIT_RE.split(raw):
            if not part:
                continue
            end = pos + len(part)
            clauses.append((pos, end, part))
            pos = end

    salient_indices: list[tuple[int, int]] = []
    for idx, (_s, _e, clause) in enumerate(clauses):
        prio = 0
        if preserve_dates and _TIME_HINT_RE.search(clause):
            prio += 2
        if preserve_decisions and _SALIENT_DECISION_RE.search(clause):
            prio += 3
        if prio > 0:
            salient_indices.append((prio, idx))

    if not salient_indices:
        head_n = max(1, max_chars // 2 - 1)
        tail_n = max(1, max_chars - head_n - 1)
        return raw[:head_n].rstrip() + "…" + raw[-tail_n:].lstrip()

    selected_spans: list[tuple[int, int]] = []
    used = 0
    salient_budget = max(int(max_chars * 0.65), min(max_chars - 16, 120))
    salient_chosen: list[tuple[int, int]] = []
    for _prio, idx in sorted(salient_indices, key=lambda x: (x[0], x[1]), reverse=True):
        s, e, clause = clauses[idx]
        if e - s > salient_budget:
            m = (
                (_SALIENT_DECISION_RE.search(clause) if preserve_decisions else None)
                or (_TIME_HINT_RE.search(clause) if preserve_dates else None)
            )
            if m is not None:
                win_half = max(12, salient_budget // 2)
                sub_s = max(0, m.start() - win_half)
                sub_e = min(len(clause), m.end() + win_half)
                s, e = s + sub_s, s + sub_e
            else:
                e = s + salient_budget
        if any(cs <= s and e <= ce for cs, ce in salient_chosen):
            continue
        cost = (e - s) + (1 if salient_chosen else 0)
        if used + cost > salient_budget:
            continue
        salient_chosen.append((s, e))
        used += cost

    selected_spans.extend(salient_chosen)

    rem = max_chars - used - (len(selected_spans) + 2)
    if rem >= 16:
        head_budget = max(8, rem // 2)
        tail_budget = max(8, rem - head_budget)
        selected_spans.append((0, min(len(raw), head_budget)))
        selected_spans.append((max(0, len(raw) - tail_budget), len(raw)))
    elif rem >= 8:
        selected_spans.append((0, min(len(raw), rem)))

    selected_spans.sort(key=lambda sp: (sp[0], sp[1]))
    merged: list[tuple[int, int]] = []
    for s, e in selected_spans:
        if s >= e:
            continue
        if merged and s <= merged[-1][1] + 2:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    pieces = [raw[s:e].strip() for s, e in merged if raw[s:e].strip()]
    out = "…".join(pieces)
    if len(out) > max_chars:
        out = out[: max_chars - 1].rstrip() + "…"
    return out

_SUMMARY_MARKERS = (
    "怎么样",
    "如何",
    "总结",
    "概括",
    "回顾",
    "发生了什么",
    "发生过什么",
    "聊了什么",
    "聊过什么",
    "聊了啥",
    "聊过啥",
    "说了什么",
    "说过什么",
    "说了啥",
    "说过啥",
    "提过什么",
    "提出了什么",
    "提出什么",
    "谈过什么",
    "讲了什么",
    "讲过什么",
    "问了什么",
    "问过什么",
    "做了什么",
    "做过什么",
    "有什么",
    "有哪些",
    "过得",
    "状态",
    "近况",
    "我最近",
    "最近我",
)

_EXPLICIT_CONSTRAINT_MARKERS = (
    "之前", "以后", "之后", "以前", "以来", "那天", "当天",
    "几点", "时间点", "时间段", "那段时间", "这段时间", "记录",
    "聊过", "说过", "提过", "做过",
    "发生了什么", "聊了什么", "说了什么", "聊了啥", "说了啥", "有什么", "有哪些",
)

_TODAY_CASUAL_SOURCES = frozenset(
    {"today", "today_morning", "today_noon", "today_evening"}
)


@dataclass(frozen=True)
class MemoryTimeRange:
    """An attributed half-open event/source/record interval, never proof of fact."""

    start: float
    end: float
    basis: str


def _coerce_tz(tz, default=LOCAL_TZ):
    """Resolve an explicit timezone override without silently guessing location."""
    if tz is None:
        return default
    if isinstance(tz, str):
        cleaned = tz.strip()
        if not cleaned:
            return default
        return ZoneInfo(cleaned)
    return tz


def timestamp(value, *, zone=UTC, tz=None):
    """Parse explicit stored times consistently without inventing an occurrence.

    Args:
        value: Actual numeric timestamp or ISO date/time; boolean is not a time.
        zone: Explicit timezone applied only to naive ISO values.
        tz: Optional timezone override taking precedence over ``zone`` when provided.

    Returns:
        Finite Unix seconds, or None for missing/invalid/unknown values.
    """
    if type(value) in (int, float):
        return float(value) if math.isfinite(value) else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        effective_zone = _coerce_tz(tz, zone) if tz is not None else zone
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return (
            parsed.replace(tzinfo=effective_zone) if parsed.tzinfo is None else parsed
        ).timestamp()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def memory_time_ranges(payload, recorded_at, *, source_times=(), tz=None):
    """Separate interpreted occurrence from observed, explanation, source, and creation times.

    Args:
        payload: Complete stored memory interpretation with optional occurrence.
        recorded_at: Actual revision creation timestamp, retained with distinct basis.
        source_times: Frozen original timestamps, never current event replacements.
        tz: Optional conversation timezone override applied to naive ISO values when
            ``time_range.timezone`` is absent.

    Returns:
        Tuple of attributed ``MemoryTimeRange`` entries keeping distinct basis tags
        (``interpreted_range``, ``interpreted_occurrence``, ``observed_at``,
        ``explanation_effective_at``, legacy validity bounds if present,
        ``source_message``, and ``record_created``). Invalid explicit occurrence
        or span remains unknown instead of silently becoming a new event at
        creation time. No model/classifier is involved.
    """
    payload = payload if isinstance(payload, Mapping) else {}
    ranges = []
    span = payload.get("time_range", {})
    span = span if isinstance(span, Mapping) else {}
    try:
        if span.get("timezone"):
            zone = ZoneInfo(span["timezone"])
        elif tz is not None:
            zone = _coerce_tz(tz, LOCAL_TZ)
        else:
            zone = UTC
    except (KeyError, TypeError, ValueError):
        return ()
    explicit_span = bool(span.get("start_at") or span.get("end_at"))
    if explicit_span:
        left, right = (
            timestamp(span.get("start_at"), zone=zone),
            timestamp(span.get("end_at"), zone=zone),
        )
        left = right if left is None else left
        right = left if right is None else right
        if left is not None and right is not None:
            ranges.append(
                MemoryTimeRange(
                    left, right if right > left else left + 86400, "interpreted_range"
                )
            )
    occurrence = payload.get("occurred_at")
    has_explicit_occurrence = occurrence is not None and occurrence != ""
    point = timestamp(occurrence, zone=zone)
    if point is not None:
        ranges.append(MemoryTimeRange(point, point + 1, "interpreted_occurrence"))
    if (explicit_span or has_explicit_occurrence) and not ranges:
        return ()

    observed = payload.get("observed_at")
    if observed is not None and observed != "":
        obs_point = timestamp(observed, zone=zone)
        if obs_point is not None:
            ranges.append(MemoryTimeRange(obs_point, obs_point + 1, "observed_at"))

    effective = payload.get("explanation_effective_at")
    if effective is not None and effective != "":
        eff_point = timestamp(effective, zone=zone)
        if eff_point is not None:
            ranges.append(
                MemoryTimeRange(eff_point, eff_point + 1, "explanation_effective_at")
            )

    legacy = payload.get("_legacy_import")
    if legacy:
        legacy_map = legacy if isinstance(legacy, Mapping) else {}
        raw_vf = legacy_map.get("valid_from")
        if raw_vf is None or raw_vf == "":
            raw_vf = payload.get("valid_from")
        raw_vt = legacy_map.get("valid_to")
        if raw_vt is None or raw_vt == "":
            raw_vt = payload.get("valid_to")
        vf = timestamp(raw_vf, zone=zone)
        vt = timestamp(raw_vt, zone=zone)
        if vf is not None and vt is not None and vt > vf:
            ranges.append(MemoryTimeRange(vf, vt, "legacy_validity"))
        elif vf is not None:
            ranges.append(MemoryTimeRange(vf, vf + 1, "legacy_valid_from"))
        elif vt is not None:
            ranges.append(MemoryTimeRange(vt, vt + 1, "legacy_valid_to"))

    for source in source_times:
        src_point = timestamp(source, zone=zone)
        if src_point is not None:
            ranges.append(MemoryTimeRange(src_point, src_point + 1, "source_message"))

    rec_point = timestamp(recorded_at, zone=zone)
    if rec_point is not None:
        ranges.append(MemoryTimeRange(rec_point, rec_point + 1, "record_created"))
    return tuple(dict.fromkeys(ranges))


def timeline_time_range(occurred_at, *, zone=UTC):
    """Evaluate legacy timeline occurrence strictly without creation fallback.

    Args:
        occurred_at: Explicit stored timeline occurrence timestamp or ISO string.
        zone: Timezone applied only when a valid ISO value omits an offset.

    Returns:
        One attributed occurrence interval, or empty when missing or invalid.
    """
    point = timestamp(occurred_at, zone=zone)
    if point is None:
        return ()
    return (MemoryTimeRange(point, point + 1, "retained_timeline_occurrence"),)


def overlaps_time_window(ranges, intent, *, bases=None):
    """Check actual interval overlap before result page selection.

    Args:
        ranges: Attributed memory time intervals, possibly empty if unknown.
        intent: Original parsed explicit half-open temporal query window.
        bases: Optional iterable of allowed ``MemoryTimeRange.basis`` tags.

    Returns:
        True for ordinary untimed queries or at least one actual interval overlap.
    """
    if not intent.active:
        return True
    active_ranges = (
        tuple(value for value in ranges if value.basis in bases)
        if bases is not None
        else ranges
    )
    intervals = intent.windows or ((intent.start_at, intent.end_at),)
    for raw_start, raw_end in intervals:
        start, end = timestamp(raw_start), timestamp(raw_end)
        if (
            start is not None
            and end is not None
            and any(value.start < end and value.end > start for value in active_ranges)
        ):
            return True
    return False


@dataclass(frozen=True)
class TemporalContextEntry:
    """Priority-tagged authorized context entry used for temporal anchor resolution."""

    source_kind: str
    text: str
    message_id: str = ""
    turn_index: int = 0
    occurred_at: float | None = None


_CONTEXT_SOURCE_PRIORITY = {
    "quote": 3,
    "prepared_source": 2,
    "history": 1,
}


@dataclass(frozen=True)
class TimeIntent:
    """Explicit original half-open time window, separate from remembered facts."""

    active: bool = False
    label: str = ""
    start_at: str = ""
    end_at: str = ""
    display_start: str = ""
    display_end: str = ""
    summary_like: bool = False
    source: str = ""
    target_mode: str = "recorded"
    windows: tuple[tuple[str, str], ...] = ()
    window_labels: tuple[str, ...] = ()
    excluded_days: tuple[str, ...] = ()
    context_source: str = ""
    partial_coverage: bool = False

    @property
    def display_range(self):
        """Return the original inclusive local date label of an active window."""
        return (
            ""
            if not self.active
            else self.display_start
            if self.display_start == self.display_end
            else f"{self.display_start} 至 {self.display_end}"
        )


def _match_period(fragment):
    matches = []
    for markers, start_hour, end_hour, period_label in _PERIOD_SPECS:
        for marker in markers:
            pos = fragment.find(marker)
            while pos >= 0:
                matches.append((pos, pos + len(marker), start_hour, end_hour, period_label))
                pos = fragment.find(marker, pos + len(marker))
    if not matches:
        return None
    matches.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    pos, end_pos, start_hour, end_hour, period_label = matches[0]
    tail = fragment[end_pos:]
    if tail and tail[0] in ("到", "至", "-", "~", "—"):
        for m2_pos, _m2_end, _sh2, eh2, label2 in matches[1:]:
            if m2_pos == end_pos + 1 and eh2 > start_hour:
                return pos, start_hour, max(end_hour, eh2), f"{period_label}到{label2}"
    return pos, start_hour, end_hour, period_label


def _build_window(
    start,
    end,
    *,
    label,
    source,
    summary,
    target_mode="recorded",
    windows=(),
    window_labels=(),
    excluded_days=(),
    context_source="",
    partial_coverage=False,
):
    last_included = (end - timedelta(microseconds=1)) if end > start else start
    return TimeIntent(
        active=True,
        label=label,
        start_at=start.astimezone(UTC).isoformat(timespec="seconds"),
        end_at=end.astimezone(UTC).isoformat(timespec="seconds"),
        display_start=start.date().isoformat(),
        display_end=last_included.date().isoformat(),
        summary_like=summary,
        source=source,
        target_mode=target_mode,
        windows=tuple(windows),
        window_labels=tuple(window_labels),
        excluded_days=tuple(sorted(set(excluded_days))),
        context_source=context_source,
        partial_coverage=bool(partial_coverage),
    )


def extract_mentioned_windows(
    text, *, now=None, allow_future=True, exclude_proposal_dates=False, tz=None
):
    """Extract all explicit/relative date windows mentioned anywhere in text."""
    raw_text = str(text or "").strip()
    if not raw_text:
        return ()
    active_tz = _coerce_tz(tz, LOCAL_TZ)
    current = now or datetime.now(active_tz)
    if current.tzinfo is None:
        current = current.replace(tzinfo=active_tz)
    today = current.astimezone(active_tz).replace(hour=0, minute=0, second=0, microsecond=0)
    if len(raw_text) <= _FAST_PATH_MAX_LEN:
        compact = re.sub(r"\s+", "", raw_text).lower()
        clauses = [c for c in re.split(r"[，,。；;？?！!\n]+", compact) if c]
    else:
        streamed, _ = _stream_extract_clauses(raw_text)
        clauses = []
        for _s, _e, chunk_clause in streamed:
            compact_chunk = re.sub(r"\s+", "", chunk_clause).lower()
            for part in re.split(r"[，,。；;？?！!\n]+", compact_chunk):
                if part:
                    clauses.append(part)
    found_windows = []
    for clause in clauses:
        for mention in _collect_clause_mentions(clause, today, allow_future=allow_future):
            if exclude_proposal_dates and _mention_target_role(clause, mention, True) == -1:
                continue
            found_windows.append((mention["start"].timestamp(), mention["end"].timestamp()))
    return tuple(dict.fromkeys(found_windows))


def _bounded_head_tail(text_str: str, *, max_len: int, head_len: int) -> str:
    """Preserve both head and tail slices of oversized text so head dates never vanish."""
    if len(text_str) <= max_len:
        return text_str
    tail_len = max(0, max_len - head_len)
    return text_str[:head_len] + "\n" + text_str[-tail_len:]


def _collect_clause_mentions(clause, today, *, allow_future=False):
    """Extract all explicit date/window mentions from one compact clause."""
    if not clause or not _TIME_HINT_RE.search(clause):
        return []
    active_tz = today.tzinfo or LOCAL_TZ
    mentions = []
    masked = clause
    bg_spans = [m.span() for m in _BACKGROUND_DATE_RE.finditer(clause)]

    def _in_bg(pos):
        return any(lo <= pos < hi for lo, hi in bg_spans)

    # 1. Explicit YYYY-MM-DD / YYYY年M月D日
    occupied = []
    for match in _EXPLICIT_YMD_RE.finditer(masked):
        if _in_bg(match.start()):
            occupied.append(match.span())
            continue
        try:
            day_start = datetime(int(match[1]), int(match[2]), int(match[3]), tzinfo=active_tz)
        except ValueError:
            continue
        occupied.append(match.span())
        mentions.append(
            {
                "pos": match.start(),
                "end_pos": match.end(),
                "start": day_start,
                "end": day_start + timedelta(days=1),
                "source": "explicit_date",
                "label": day_start.date().isoformat(),
                "single_day": True,
                "has_period": False,
                "specificity": 4,
            }
        )

    # 2. Explicit 去年/前年/今年 M月D日
    for match in _REL_YEAR_MD_RE.finditer(masked):
        if _in_bg(match.start()) or any(lo <= match.start() < hi for lo, hi in occupied):
            continue
        year_offset = {"去年": -1, "前年": -2, "今年": 0}[match[1]]
        try:
            day_start = datetime(
                today.year + year_offset, int(match[2]), int(match[3]), tzinfo=active_tz
            )
        except ValueError:
            continue
        occupied.append(match.span())
        mentions.append(
            {
                "pos": match.start(),
                "end_pos": match.end(),
                "start": day_start,
                "end": day_start + timedelta(days=1),
                "source": "explicit_date",
                "label": day_start.date().isoformat(),
                "single_day": True,
                "has_period": False,
                "specificity": 4,
            }
        )

    # 3. Explicit M月D日 / M月D号 (cross-year rollback unless future dates allowed)
    for match in _EXPLICIT_MD_RE.finditer(masked):
        if _in_bg(match.start()) or any(lo <= match.start() < hi for lo, hi in occupied):
            continue
        month, day = int(match[1]), int(match[2])
        candidate = None
        if allow_future:
            for year in (today.year, today.year + 1):
                try:
                    dt = datetime(year, month, day, tzinfo=active_tz)
                except ValueError:
                    continue
                if year == today.year and dt < today - timedelta(days=180):
                    continue
                candidate = dt
                break
        if candidate is None:
            for year in (today.year, today.year - 1):
                try:
                    dt = datetime(year, month, day, tzinfo=active_tz)
                except ValueError:
                    continue
                if not allow_future and year == today.year and dt > today + timedelta(days=7):
                    continue
                candidate = dt
                break
        if candidate is None:
            continue
        occupied.append(match.span())
        mentions.append(
            {
                "pos": match.start(),
                "end_pos": match.end(),
                "start": candidate,
                "end": candidate + timedelta(days=1),
                "source": "explicit_month_day",
                "label": candidate.date().isoformat(),
                "single_day": True,
                "has_period": False,
                "specificity": 4,
            }
        )

    # 4. Explicit weekday mentions (e.g. "周五", "本周六", "上周五", "下周三")
    monday = today - timedelta(days=today.weekday())
    for match in _WEEKDAY_RE.finditer(masked):
        if _in_bg(match.start()) or any(lo < match.end() and match.start() < hi for lo, hi in occupied):
            continue
        prefix = match.group(1) or ""
        wd = _WEEKDAY_MAP[match.group(2)]
        if prefix.startswith("上"):
            target_day = monday - timedelta(days=7) + timedelta(days=wd)
            src_name = "previous_weekday"
        elif prefix.startswith("下"):
            target_day = monday + timedelta(days=7) + timedelta(days=wd)
            src_name = "next_weekday"
        elif prefix.startswith(("本", "这")):
            target_day = monday + timedelta(days=wd)
            src_name = "current_weekday"
        else:
            cand = monday + timedelta(days=wd)
            if allow_future:
                target_day = cand if cand >= today else cand + timedelta(days=7)
            else:
                target_day = cand if cand <= today else cand - timedelta(days=7)
            src_name = "weekday"
        occupied.append(match.span())
        mentions.append(
            {
                "pos": match.start(),
                "end_pos": match.end(),
                "start": target_day,
                "end": target_day + timedelta(days=1),
                "source": src_name,
                "label": target_day.date().isoformat(),
                "single_day": True,
                "has_period": False,
                "specificity": 4,
            }
        )

    # 5. Relative day / sub-day shorthand / week / month markers
    first_month = today.replace(day=1)
    relative_specs = [
        (("大前天晚上", "大前天夜里"), today - timedelta(days=3) + timedelta(hours=18), today - timedelta(days=2), "three_days_ago_evening", "大前天晚上", False, True, 3),
        (("大前天", "前天的前一天", "前天的头一天"), today - timedelta(days=3), today - timedelta(days=2), "three_days_ago", "大前天", True, False, 3),
        (("昨天的前一天", "昨日的前一天", "昨天的头一天"), today - timedelta(days=2), today - timedelta(days=1), "day_before_yesterday", "前天", True, False, 3),
        (("前两天", "前几天", "头两天"), today - timedelta(days=3), today, "recent_prior_days", "前两天", False, False, 2),
        (("前晚", "前夜", "前天晚上", "前天夜里"), today - timedelta(days=2) + timedelta(hours=18), today - timedelta(days=1), "day_before_yesterday_evening", "前晚", False, True, 3),
        (("前天",), today - timedelta(days=2), today - timedelta(days=1), "day_before_yesterday", "前天", True, False, 3),
        (("昨晚", "昨天晚上", "昨日晚上", "昨天夜里", "昨日夜里", "昨夜"), today - timedelta(hours=6), today, "previous_evening", "昨晚", False, True, 3),
        (("昨早", "昨晨", "昨天早上", "昨日早上"), today - timedelta(days=1) + timedelta(hours=5), today - timedelta(days=1) + timedelta(hours=11), "previous_morning", "昨早", False, True, 3),
        (("昨午", "昨天中午", "昨日中午"), today - timedelta(days=1) + timedelta(hours=11), today - timedelta(days=1) + timedelta(hours=14), "previous_noon", "昨午", False, True, 3),
        (("昨天", "昨日"), today - timedelta(days=1), today, "yesterday", "昨天", True, False, 3),
        (("今早", "今晨", "今天早上", "今日早上", "今天清晨"), today + timedelta(hours=5), today + timedelta(hours=11), "today_morning", "今早", False, True, 3),
        (("今午", "今天中午", "今日中午"), today + timedelta(hours=11), today + timedelta(hours=14), "today_noon", "今午", False, True, 3),
        (("今晚", "今夜", "今天晚上", "今日晚上", "今天夜里"), today + timedelta(hours=18), today + timedelta(days=1), "today_evening", "今晚", False, True, 3),
        (("今天", "今日"), today, today + timedelta(days=1), "today", "今天", True, False, 2),
        (("上个月", "上月"), (first_month - timedelta(days=1)).replace(day=1), first_month, "previous_month", "上个月", False, False, 2),
        (("这个月", "本月", "这月"), first_month, today + timedelta(days=1), "current_month", "本月", False, False, 2),
        (("最近一个月", "近一个月", "过去一个月"), today - timedelta(days=30), today + timedelta(days=1), "recent_month", "最近一个月", False, False, 2),
        (("上周", "上一周"), monday - timedelta(days=7), monday, "previous_week", "上周", False, False, 2),
        (("本周", "这周", "这一周"), monday, today + timedelta(days=1), "current_week", "本周", False, False, 2),
        (("最近一周", "近一周", "过去一周", "最近7天", "最近七天", "过去7天", "过去七天"), today - timedelta(days=7), today + timedelta(days=1), "recent_week", "最近一周", False, False, 2),
    ]
    if allow_future:
        relative_specs[0:0] = [
            (("明早", "明晨", "明天早上", "明日早上"), today + timedelta(days=1) + timedelta(hours=5), today + timedelta(days=1) + timedelta(hours=11), "tomorrow_morning", "明早", False, True, 3),
            (("明午", "明天中午", "明日中午"), today + timedelta(days=1) + timedelta(hours=11), today + timedelta(days=1) + timedelta(hours=14), "tomorrow_noon", "明午", False, True, 3),
            (("明晚", "明夜", "明天晚上", "明日晚上"), today + timedelta(days=1) + timedelta(hours=18), today + timedelta(days=2), "tomorrow_evening", "明晚", False, True, 3),
            (("明天", "明日"), today + timedelta(days=1), today + timedelta(days=2), "tomorrow", "明天", True, False, 3),
            (("后天",), today + timedelta(days=2), today + timedelta(days=3), "day_after_tomorrow", "后天", True, False, 3),
        ]
    for markers, start, end, source, label, single_day, has_period, specificity in relative_specs:
        for marker in markers:
            pos = masked.find(marker)
            while pos >= 0:
                span = (pos, pos + len(marker))
                if not _in_bg(pos) and not any(lo < span[1] and span[0] < hi for lo, hi in occupied):
                    occupied.append(span)
                    mentions.append(
                        {
                            "pos": pos,
                            "end_pos": span[1],
                            "start": start,
                            "end": end,
                            "source": source,
                            "label": label,
                            "single_day": single_day,
                            "has_period": has_period,
                            "specificity": specificity,
                        }
                    )
                pos = masked.find(marker, pos + len(marker))

    # Apply adjacent/clause-local sub-day narrowing to single-day mentions
    for item in mentions:
        if not item["single_day"] or item["has_period"]:
            continue
        after = masked[item["end_pos"] : item["end_pos"] + 8]
        p = _match_period(after)
        if p is not None and p[0] <= 3:
            p_pos, sh, eh, plabel = p
            item["start"] = item["start"] + timedelta(hours=sh)
            item["end"] = item["start"] + timedelta(hours=eh - sh)
            item["end_pos"] = item["end_pos"] + p_pos + len(plabel)
            item["label"] = f"{item['label']}{plabel}"
            item["has_period"] = True

    # Annotate negation / rhetorical confirmation polarity for every mention
    for item in mentions:
        before = masked[max(0, item["pos"] - 10) : item["pos"]]
        after_full = masked[item["end_pos"] :]
        is_double_neg = bool(_DOUBLE_NEGATION_PREFIX_RE.search(before))
        is_neg = (not is_double_neg) and bool(_NEGATION_PREFIX_RE.search(before))
        is_rhet = is_neg and bool(_RHETORICAL_PREFIX_RE.search(before)) and bool(
            _RHETORICAL_SUFFIX_RE.search(after_full)
        )
        item["negated"] = is_neg
        item["rhetorical"] = is_rhet

    mentions.sort(key=lambda m: m["pos"])
    return mentions


def _extract_anchor_from_text(
    raw_text, today, *, allow_future=False, excluded_days=frozenset()
):
    """Scan full authorized text (streamed when oversized) for a non-negated single-day anchor."""
    text_str = str(raw_text or "").strip()
    if not text_str:
        return None
    if len(text_str) <= _FAST_PATH_MAX_LEN:
        if not _TIME_HINT_RE.search(text_str):
            return None
        compact_ctx = re.sub(r"\s+", "", text_str).lower()
        if not compact_ctx:
            return None
        clauses = [c for c in re.split(r"[，,。；;？?！!\n]+", compact_ctx) if c]
    else:
        streamed, _ = _stream_extract_clauses(text_str)
        if not streamed:
            return None
        clauses = []
        for _s, _e, chunk_clause in streamed:
            compact_chunk = re.sub(r"\s+", "", chunk_clause).lower()
            for part in re.split(r"[，,。；;？?！!\n]+", compact_chunk):
                if part:
                    clauses.append(part)
    for clause in reversed(clauses):
        if not _TIME_HINT_RE.search(clause):
            continue
        found = [
            m
            for m in _collect_clause_mentions(clause, today, allow_future=allow_future)
            if (
                m["single_day"]
                or (
                    m.get("has_period")
                    and (m["end"] - m["start"]).total_seconds() <= 86400
                )
            )
            and not m.get("negated")
        ]
        for pick in reversed(found):
            day_base = pick["start"].replace(hour=0, minute=0, second=0, microsecond=0)
            if day_base.date().isoformat() in excluded_days:
                continue
            period_bounds = None
            if pick.get("has_period"):
                sh = int((pick["start"] - day_base).total_seconds() // 3600)
                eh = int((pick["end"] - day_base).total_seconds() // 3600)
                if 0 <= sh < eh <= 24:
                    period_bounds = (sh, eh, pick["label"])
            return (
                day_base,
                pick["source"],
                pick["label"].rstrip("早上午中下傍晚夜到"),
                period_bounds,
            )
    return None


def _resolve_context_anchor_day(
    context_text, today, *, excluded_days=frozenset(), tz=None
):
    """Extract a single-day anchor with strict priority: quote > prepared_source > history.

    Each entry carrying a valid ``occurred_at`` timestamp evaluates relative expressions
    ("今天", "昨天", "明早") against that original message's local calendar date rather
    than the current turn's clock.
    """
    if not context_text:
        return None
    active_tz = _coerce_tz(tz, today.tzinfo or LOCAL_TZ)
    if isinstance(context_text, (list, tuple)):
        normalized = []
        for idx, item in enumerate(context_text):
            occ = None
            item_tz_raw = None
            if isinstance(item, TemporalContextEntry):
                kind = item.source_kind or "context"
                body = item.text
                turn_idx = item.turn_index if item.turn_index else idx
                occ = item.occurred_at
            elif isinstance(item, Mapping):
                kind = str(item.get("source_kind") or "context")
                body = str(item.get("text") or "")
                turn_idx = int(item.get("turn_index", idx))
                occ = item.get("occurred_at")
                item_tz_raw = item.get("timezone") or item.get("tz")
            else:
                kind = "context"
                body = str(item or "")
                turn_idx = idx
            if body.strip():
                normalized.append(
                    (
                        _CONTEXT_SOURCE_PRIORITY.get(kind, 0),
                        turn_idx,
                        idx,
                        kind,
                        body,
                        occ,
                        item_tz_raw,
                    )
                )
        # Highest source priority first; within same priority, newest turn first.
        normalized.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
        for _prio, _tidx, _idx, kind, body, occ, item_tz_raw in normalized:
            entry_tz = active_tz
            if item_tz_raw is not None:
                try:
                    entry_tz = _coerce_tz(item_tz_raw, active_tz)
                except (KeyError, TypeError, ValueError):
                    entry_tz = active_tz
            entry_today = today
            allow_fut = False
            occ_ts = timestamp(occ, zone=entry_tz) if occ is not None else None
            if occ_ts is not None and 0 < occ_ts < 253402214400:
                entry_today = datetime.fromtimestamp(occ_ts, entry_tz).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                allow_fut = True
            anchor = _extract_anchor_from_text(
                body,
                entry_today,
                allow_future=allow_fut,
                excluded_days=excluded_days,
            )
            if anchor is not None:
                return (*anchor, kind)
        return None
    anchor = _extract_anchor_from_text(
        context_text, today, excluded_days=excluded_days
    )
    if anchor is not None:
        return (*anchor, "context")
    return None


def _mention_target_role(clause, mention, scheduled_mode):
    """Score whether a mention is the target time (+2) or proposal day (-1)."""
    if not scheduled_mode:
        return 0
    before = clause[max(0, mention["pos"] - 6) : mention["pos"]]
    after = clause[mention["end_pos"] : mention["end_pos"] + 6]
    if _SCHEDULED_TARGET_PREFIX_RE.search(before):
        return 2
    if _SCHEDULED_PROPOSAL_SUFFIX_RE.search(after):
        return -1
    return 0


def parse_time_intent(
    text, *, now=None, context_text=None, allow_future=False, tz=None
):
    """Resolve explicit relative/calendar windows without model work.

    Args:
        text: Actual retrieval query, using the original 1000-character boundary.
        now: Trusted optional clock for deterministic replay; naive means local.
        context_text: Optional prior-turn or quoted context for bare periods
            (e.g. "下午我们聊了什么" following a mention of Dec 13).
        allow_future: Allow future calendar/relative dates (e.g. parsing
            scheduled commitment target times).
        tz: Optional conversation timezone (``ZoneInfo`` or IANA name),
            defaulting to ``LOCAL_TZ``.

    Returns:
        An inactive intent for ordinary text, or the exact UTC half-open interval
        and inclusive local display range. Distinguishes background framing dates
        from target event dates, and scheduled/planned queries from recorded ones.
    """
    raw_text = str(text or "").strip()
    if not raw_text:
        return TimeIntent()

    partial_coverage = False
    if len(raw_text) <= _FAST_PATH_MAX_LEN:
        lines = [re.sub(r"\s+", "", line).lower() for line in raw_text.splitlines() if line.strip()]
        if not lines:
            return TimeIntent()
        compact = "".join(lines)
        clauses = []
        for line in lines:
            for part in re.split(r"[，,。；;？?！!]+", line):
                if part:
                    clauses.append(part)
    else:
        streamed, partial_coverage = _stream_extract_clauses(raw_text)
        if not streamed:
            return TimeIntent()
        clauses = []
        for _s, _e, chunk_clause in streamed:
            compact_chunk = re.sub(r"\s+", "", chunk_clause).lower()
            for part in re.split(r"[，,。；;？?！!\n]+", compact_chunk):
                if part:
                    clauses.append(part)
        if not clauses:
            return TimeIntent(partial_coverage=partial_coverage)
        compact = "\n".join(clauses)
    inferred_context = context_text

    active_tz = _coerce_tz(tz, LOCAL_TZ)
    current = now or datetime.now(active_tz)
    if current.tzinfo is None:
        current = current.replace(tzinfo=active_tz)
    current_local = current.astimezone(active_tz)
    today = current_local.replace(hour=0, minute=0, second=0, microsecond=0)

    explicit_constraint = any(marker in compact for marker in _EXPLICIT_CONSTRAINT_MARKERS)
    summary = any(
        marker in compact
        for marker in _SUMMARY_MARKERS
        if marker != "过得"
    ) or ("过得" in compact and "时间过得" not in compact and "日子过得真快" not in compact)
    explicit_scheduled = bool(_SCHEDULED_CUE_RE.search(compact))
    proposal_or_talk = bool(_PROPOSAL_OR_TALK_QUERY_RE.search(compact))
    exec_schedule_query = bool(_EXECUTION_SCHEDULE_QUERY_RE.search(compact))
    has_future_rel = bool(_FUTURE_RELATIVE_RE.search(compact))
    if explicit_scheduled:
        target_mode = "scheduled"
    elif proposal_or_talk:
        target_mode = "recorded"
    elif exec_schedule_query or has_future_rel:
        target_mode = "scheduled"
    else:
        target_mode = "recorded"
    scheduled_mode = target_mode == "scheduled"
    future_dates = bool(allow_future or scheduled_mode or has_future_rel)

    raw_clause_mentions = [
        _collect_clause_mentions(clause, today, allow_future=future_dates)
        for clause in clauses
    ]
    has_any_positive_mention = any(
        not m.get("negated")
        for mentions in raw_clause_mentions
        for m in mentions
    )
    excluded_days: set[str] = set()
    clause_entries = []
    bare_period_clauses = []
    last_single_day_anchor = None
    first_non_question_anchor = None
    for idx, (clause, all_found) in enumerate(zip(clauses, raw_clause_mentions)):
        found = []
        for m in all_found:
            if m.get("negated"):
                # Keep a single-date rhetorical confirmation ("不是说12月16日见吗？")
                # when no competing affirmative date exists in the utterance.
                if not has_any_positive_mention and m.get("rhetorical"):
                    found.append(m)
                elif m["single_day"]:
                    excluded_days.add(m["start"].date().isoformat())
            else:
                found.append(m)
        has_q = bool(_QUESTION_CUE_RE.search(clause))
        if found:
            for m in found:
                m["target_role"] = _mention_target_role(clause, m, scheduled_mode)
            clause_entries.append(
                {
                    "idx": idx,
                    "clause": clause,
                    "has_question": has_q,
                    "mentions": found,
                }
            )
            single_days = [m for m in found if m["single_day"]]
            if single_days:
                anchor_m = single_days[-1]
                anchor_tuple = (
                    anchor_m["start"].replace(hour=0, minute=0, second=0, microsecond=0),
                    anchor_m["source"],
                    anchor_m["label"].rstrip("早上午中下傍晚夜到"),
                )
                last_single_day_anchor = anchor_tuple
                if not has_q and first_non_question_anchor is None:
                    first_non_question_anchor = anchor_tuple
        else:
            bare_p = _match_period(clause) if _TIME_HINT_RE.search(clause) else None
            if bare_p is not None:
                if last_single_day_anchor is not None and (
                    has_q or summary or explicit_constraint
                ):
                    _, sh, eh, plabel = bare_p
                    day_base, a_source, a_label = last_single_day_anchor
                    clause_entries.append(
                        {
                            "idx": idx,
                            "clause": clause,
                            "has_question": has_q,
                            "mentions": [
                                {
                                    "pos": bare_p[0],
                                    "end_pos": bare_p[0] + len(plabel),
                                    "start": day_base + timedelta(hours=sh),
                                    "end": day_base + timedelta(hours=eh),
                                    "source": a_source,
                                    "label": f"{a_label}{plabel}",
                                    "single_day": True,
                                    "has_period": True,
                                    "specificity": 4,
                                    "target_role": 0,
                                }
                            ],
                        }
                    )
                else:
                    bare_period_clauses.append((idx, clause, has_q, bare_p))

    # If a leading bare-period question clause (e.g. "下午聊的那个呢\n12月13日约定")
    # is followed by a non-question quoted date anchor, bind the bare period to it.
    if bare_period_clauses and first_non_question_anchor is not None:
        day_base, a_source, a_label = first_non_question_anchor
        for idx, clause, has_q, bare_p in bare_period_clauses:
            if has_q or summary or explicit_constraint:
                _, sh, eh, plabel = bare_p
                clause_entries.append(
                    {
                        "idx": idx,
                        "clause": clause,
                        "has_question": True,
                        "mentions": [
                            {
                                "pos": bare_p[0],
                                "end_pos": bare_p[0] + len(plabel),
                                "start": day_base + timedelta(hours=sh),
                                "end": day_base + timedelta(hours=eh),
                                "source": f"context_{a_source}",
                                "label": f"{a_label}{plabel}",
                                "single_day": True,
                                "has_period": True,
                                "specificity": 5,
                                "target_role": 0,
                            }
                        ],
                    }
                )

    selected = None
    if clause_entries:
        best_entry = max(
            clause_entries,
            key=lambda e: (
                max(m["target_role"] for m in e["mentions"]) if scheduled_mode else 0,
                1 if e["has_question"] else 0,
                max(m["specificity"] for m in e["mentions"]),
                e["idx"],
            ),
        )
        # Check for explicit two-date comparison/range span only within relevant
        # (non-background) clauses so background framing clauses never widen the window.
        if not scheduled_mode:
            span_mentions = None
            span_clause_text = best_entry["clause"]
            best_distinct = list(
                dict.fromkeys((m["start"], m["end"]) for m in best_entry["mentions"])
            )
            if len(best_distinct) >= 2 and _COMPARE_CONNECTOR_RE.search(best_entry["clause"]):
                span_mentions = best_entry["mentions"]
            elif any(k in compact for k in ("对比", "相比", "分别")):
                q_entries = [e for e in clause_entries if e["has_question"]] or clause_entries
                q_mentions = [m for e in q_entries for m in e["mentions"]]
                q_distinct = list(dict.fromkeys((m["start"], m["end"]) for m in q_mentions))
                if len(q_distinct) >= 2:
                    span_mentions = q_mentions
                    span_clause_text = compact
            if span_mentions:
                is_discrete = bool(_DISCRETE_COMPARE_RE.search(span_clause_text))
                if is_discrete:
                    # Distribute a shared period qualifier across period-less single-day
                    # mentions in discrete comparisons (e.g. "12月13日和12月16日下午分别聊了什么"
                    # or "12月13日和12月16日两天都只看下午，分别聊了什么").
                    adjusted = [dict(m) for m in span_mentions]
                    single_items = [m for m in adjusted if m["single_day"]]
                    with_period = [m for m in single_items if m["has_period"]]
                    without_period = [m for m in single_items if not m["has_period"]]
                    if without_period:
                        shared_period = None
                        if len(with_period) == 1:
                            p_item = with_period[0]
                            p_day = p_item["start"].replace(
                                hour=0, minute=0, second=0, microsecond=0
                            )
                            sh = int((p_item["start"] - p_day).total_seconds() // 3600)
                            eh = int((p_item["end"] - p_day).total_seconds() // 3600)
                            if 0 <= sh < eh <= 24:
                                plabel = p_item["label"][len(p_item["label"].rstrip("早上午中下傍晚夜到")) :]
                                shared_period = (sh, eh, plabel)
                        elif not with_period:
                            last_end = max(m["end_pos"] for m in single_items)
                            tail_for_period = span_clause_text[last_end:]
                            p_tail = _match_period(tail_for_period)
                            if p_tail is not None:
                                _, sh, eh, plabel = p_tail
                                shared_period = (sh, eh, plabel)
                        if shared_period is not None:
                            sh, eh, plabel = shared_period
                            for m in without_period:
                                base_day = m["start"].replace(
                                    hour=0, minute=0, second=0, microsecond=0
                                )
                                m["start"] = base_day + timedelta(hours=sh)
                                m["end"] = base_day + timedelta(hours=eh)
                                m["label"] = f"{m['label']}{plabel}"
                                m["has_period"] = True
                    span_start = min(m["start"] for m in adjusted)
                    span_end = max(m["end"] for m in adjusted)
                    discrete_pairs = list(
                        dict.fromkeys(
                            (
                                (
                                    m["start"].astimezone(UTC).isoformat(timespec="seconds"),
                                    m["end"].astimezone(UTC).isoformat(timespec="seconds"),
                                ),
                                m["label"],
                            )
                            for m in adjusted
                        )
                    )
                    discrete_windows = tuple(w for w, _lbl in discrete_pairs)
                    discrete_window_labels = tuple(lbl for _w, lbl in discrete_pairs)
                    discrete_label = " 与 ".join(
                        dict.fromkeys(m["label"] for m in adjusted)
                    )
                    selected = (
                        span_start,
                        span_end,
                        "multi_date_discrete",
                        discrete_label,
                        True,
                        discrete_windows,
                        discrete_window_labels,
                    )
                else:
                    span_start = min(m["start"] for m in span_mentions)
                    span_end = max(m["end"] for m in span_mentions)
                    selected = (
                        span_start,
                        span_end,
                        "multi_date_span",
                        f"{span_start.date().isoformat()} 至 {(span_end - timedelta(microseconds=1)).date().isoformat()}",
                        True,
                        (),
                    )

        if selected is None:
            best_mention = max(
                best_entry["mentions"],
                key=lambda m: (
                    m["target_role"] if scheduled_mode else 0,
                    m["specificity"],
                    1 if m["has_period"] else 0,
                    m["pos"],
                ),
            )
            selected = (
                best_mention["start"],
                best_mention["end"],
                best_mention["source"],
                best_mention["label"],
                best_mention["has_period"],
                (),
            )

    # Numeric/recent-days fallback when no explicit calendar/relative day matched
    if selected is None:
        numeric = re.search(r"(?:最近|过去|近)(\d{1,2})天", compact)
        han = re.search(r"(?:最近|过去|近)([一二两三四五六七八九十])天", compact)
        days = (
            max(1, min(60, int(numeric[1])))
            if numeric
            else (
                {
                    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
                    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
                }.get(han[1], 0)
                if han
                else 0
            )
        )
        if days:
            selected = (
                today - timedelta(days=days),
                today + timedelta(days=1),
                f"recent_{days}_days",
                f"最近 {days} 天",
                False,
                (),
            )
        elif any(marker in compact for marker in ("这几天", "最近几天", "近几天")):
            selected = (
                today - timedelta(days=3),
                today + timedelta(days=1),
                "recent_few_days",
                "最近几天",
                False,
                (),
            )
        elif "最近" in compact and summary:
            selected = (
                today - timedelta(days=7),
                today + timedelta(days=1),
                "recent_default_summary",
                "最近",
                False,
                (),
            )

    # Bare period handling ("下午我们聊了什么", "早上聊了啥"):
    # Bind to contextual anchor date first; only bind to today when it's a genuine
    # retrospective recall query and that period has already started today.
    has_recall_intent = (
        summary
        or explicit_constraint
        or scheduled_mode
        or bool(_QUESTION_CUE_RE.search(compact))
    )
    if selected is None:
        bare = _match_period(compact) if _TIME_HINT_RE.search(compact) else None
        if bare is not None:
            _, sh, eh, plabel = bare
            ctx_anchor = _resolve_context_anchor_day(
                inferred_context,
                today,
                excluded_days=frozenset(excluded_days),
                tz=active_tz,
            )
            if ctx_anchor is not None and has_recall_intent:
                day_base, ctx_source, ctx_label, _period_bounds, ctx_kind = ctx_anchor
                p_start = day_base + timedelta(hours=sh)
                p_end = day_base + timedelta(hours=eh)
                return _build_window(
                    p_start,
                    p_end,
                    label=f"{ctx_label}{plabel}",
                    source=f"context_{ctx_source}",
                    summary=summary,
                    target_mode=target_mode,
                    excluded_days=excluded_days,
                    context_source=ctx_kind,
                    partial_coverage=partial_coverage,
                )
            if (
                (summary or scheduled_mode)
                and current_local.hour >= sh
                and today.date().isoformat() not in excluded_days
            ):
                p_start = today + timedelta(hours=sh)
                p_end = today + timedelta(hours=eh)
                return _build_window(
                    p_start,
                    p_end,
                    label=f"今天{plabel}",
                    source="bare_period_today",
                    summary=summary,
                    target_mode=target_mode,
                    excluded_days=excluded_days,
                    context_source="explicit_query",
                    partial_coverage=partial_coverage,
                )
            return TimeIntent(
                summary_like=summary,
                target_mode=target_mode,
                excluded_days=tuple(sorted(excluded_days)),
                partial_coverage=partial_coverage,
            )

        # Fallback: if primary line refers to "那天/那次/当时" with a quoted context date
        if inferred_context and any(m in compact for m in ("那天", "当天", "那时候", "当时", "哪天")):
            ctx_anchor = _resolve_context_anchor_day(
                inferred_context,
                today,
                excluded_days=frozenset(excluded_days),
                tz=active_tz,
            )
            if ctx_anchor is not None:
                day_base, ctx_source, ctx_label, period_bounds, ctx_kind = ctx_anchor
                if period_bounds is not None:
                    sh, eh, full_label = period_bounds
                    return _build_window(
                        day_base + timedelta(hours=sh),
                        day_base + timedelta(hours=eh),
                        label=full_label,
                        source=f"context_{ctx_source}",
                        summary=summary,
                        target_mode=target_mode,
                        excluded_days=excluded_days,
                        context_source=ctx_kind,
                        partial_coverage=partial_coverage,
                    )
                return _build_window(
                    day_base,
                    day_base + timedelta(days=1),
                    label=ctx_label,
                    source=f"context_{ctx_source}",
                    summary=summary,
                    target_mode=target_mode,
                    excluded_days=excluded_days,
                    context_source=ctx_kind,
                    partial_coverage=partial_coverage,
                )
        return TimeIntent(
            summary_like=summary,
            target_mode=target_mode,
            excluded_days=tuple(sorted(excluded_days)),
            partial_coverage=partial_coverage,
        )

    if len(selected) == 7:
        start, end, source, label, has_period, selected_windows, selected_window_labels = selected
    else:
        start, end, source, label, has_period, selected_windows = selected
        selected_window_labels = ()
    if source in _TODAY_CASUAL_SOURCES and not allow_future and not has_recall_intent:
        # Casual mentions ("今天猫咪很可爱", "今早好", "今天下午猫咪很可爱") are not retrieval constraints.
        return TimeIntent(
            summary_like=summary,
            target_mode=target_mode,
            excluded_days=tuple(sorted(excluded_days)),
            partial_coverage=partial_coverage,
        )

    return _build_window(
        start,
        end,
        label=label,
        source=source,
        summary=summary,
        target_mode=target_mode,
        windows=selected_windows,
        window_labels=selected_window_labels,
        excluded_days=excluded_days,
        context_source="explicit_query",
        partial_coverage=partial_coverage,
    )
