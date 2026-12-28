import asyncio
import math
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import TypeVar

import httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
)

from astrbot import logger
from astrbot.core.provider.rate_limit_registry import get_rate_limit_registry
from astrbot.core.utils.config_number import coerce_int_config
from astrbot.core.utils.network_utils import is_connection_error

T = TypeVar("T")

REQUEST_RETRY_ATTEMPTS = 5  # default value
REQUEST_RETRY_WAIT_MIN_S = 0.2
REQUEST_RETRY_WAIT_MAX_S = 30
REQUEST_RETRY_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504, 529}

RATE_LIMIT_COOLDOWN_DEFAULT_S = 300.0
RATE_LIMIT_COOLDOWN_MIN_S = 30.0
RATE_LIMIT_COOLDOWN_MAX_S = 600.0

DAILY_QUOTA_COOLDOWN_DEFAULT_S = 3600.0
DAILY_QUOTA_COOLDOWN_MAX_S = 86400.0

RATE_LIMIT_KIND_RATE_LIMIT = "rate_limit"
RATE_LIMIT_KIND_DAILY_QUOTA = "daily_quota"

# Share the exact same backing dict owned by ProviderRateLimitRegistry so
# ToolLoopAgentRunner, Context.llm_generate, proactive_schedule, and SoulService
# observe one unified 429 cooldown state.
PROVIDER_RATE_LIMIT_UNTIL: dict[str, float] = get_rate_limit_registry()._until
# Tracks (deadline, kind) per provider so stale/manual deadline overwrites never inherit a kind.
_PROVIDER_RATE_LIMIT_KINDS: dict[str, tuple[float, str]] = {}
_CUSTOM_RATE_LIMIT_KINDS: dict[int, dict[str, tuple[float, str]]] = {}

_MAX_ERROR_TEXT_FRAGMENT_CHARS = 8192
_MAX_ERROR_CHAIN_DEPTH = 5

_STREAM_RATE_LIMIT_RE = re.compile(
    r"(?i)(?:\bHTTP(?:/\d(?:\.\d)?)?\s+429\b|^429(?:\s*[:\-]|$)"
    r"|\b(?:error code|status(?:[ _]code)?)\s*[:=]\s*429\b"
    r"|\bRESOURCE_EXHAUSTED\b|\btoo many requests\b"
    r"|\brate limit (?:exceeded|reached)\b"
    r"|\byou exceeded your current quota\b|\bquota exceeded for (?:quota )?metric\b)"
)
_MINUTE_LIMIT_RE = re.compile(
    r"(?i)(?:\bper[\s_-]+minute\b|\brpm\b|\btpm\b|requests?perminute|tokens?perminute|每分钟)"
    r"|PerMinute"
)
_DAILY_REMAINING_CLAUSE_RE = re.compile(
    r"(?i)(?:"
    r"(?:daily[\s_-]+(?:free[\s_-]+)?(?:(?:request|token|usage)[\s_-]+)?(?:quota|limit|allowance|cap|requests?|tokens?)|"
    r"\b(?:rpd|tpd)\b)"
    r"\s*(?:[:=]\s*)?"
    r"(?:(?:\d[\d,./\s]*)?(?:remaining|left)|0\s*(?:/\s*\d+|%\s*used?|percent\s+used?|used\b))"
    r"|(?:remaining|left)\s+(?:daily[\s_-]+(?:quota|limit)|rpd|tpd)"
    r"|(?:upgrade|billing|plan)\s+for\s+(?:a\s+)?higher\s+daily[\s_-]+(?:quota|limit)"
    r")"
)
_STRONG_DAILY_EXHAUSTION_RE = re.compile(
    r"(?i)(?:"
    r"quota[\s_-]+exceeded[\s_-]+for[\s_-]+(?:the[\s_-]+)?day"
    r"|daily[\s_-]+(?:free[\s_-]+)?(?:quota|limit|allowance|cap|usage[\s_-]+limit|request[\s_-]+limit|token[\s_-]+limit|requests?|tokens?)"
    r"[\s:_-]*(?:exceeded|exhausted|reached|depleted|hit|used[\s_-]+up)"
    r"|(?:exceeded|exhausted|reached|depleted|hit|out[\s_-]+of)"
    r"[\s:_-]+(?:your[\s_-]+|the[\s_-]+|its[\s_-]+)?daily[\s_-]+"
    r"(?:free[\s_-]+)?(?:quota|limit|allowance|cap|requests?|tokens?|credits?)"
    r"|\b(?:rpd|tpd)\b[\s:_-]*(?:quota[\s_-]+|limit[\s_-]+)?(?:exceeded|exhausted|reached|depleted|hit)"
    r"|(?:exceeded|exhausted|reached|depleted|hit)[\s:_-]+(?:your[\s_-]+|the[\s_-]+|its[\s_-]+)?(?:rpd|tpd)\b"
    r"|(?:今日|每日|当天|当日)(?:免费)?(?:调用)?(?:额度|配额|限额|上限|次数).{0,8}(?:已?用完|已?耗尽|已?达上限|已?超限|超出|不足)"
    r")"
    r"|Generate(?:Content)?(?:InputTokens|Requests)(?:PerModel)?PerDay"
    r"|PerDayPerProject"
)
_EXPLICIT_DAILY_EXHAUSTION_RE = re.compile(
    r"(?i)"
    r"quota[\s_-]+exceeded[\s_-]+for[\s_-]+"
    r"(?:(?:the|quota|api)[\s_-]+)?(?:metric[\s:_-]+)?['\"]?"
    r"[^'\",;\n]{0,60}(?:per[\s_-]+day|requests?perday|tokens?perday)"
)
_DAILY_INDICATOR_RE = re.compile(
    r"(?i)(?:"
    r"\bper[\s_-]+day\b"
    r"|\b(?:requests?|tokens?)[\s_-]+per[\s_-]+day\b"
    r"|requests?perday|tokens?perday"
    r"|quota[\s_-]+exceeded[\s_-]+for[\s_-]+(?:the[\s_-]+)?day"
    r"|daily[\s_-]+(?:free[\s_-]+)?(?:quota|limit|allowance|cap|usage[\s_-]+limit|request[\s_-]+limit|token[\s_-]+limit|credits?)\b"
    r"|daily[\s_-]+(?:requests?|tokens?)[\s_-]+(?:limit|quota|exceeded|exhausted|reached|depleted|hit)"
    r"|(?:exceeded|exhausted|reached|depleted|hit|out[\s_-]+of)[\s_-]+(?:your[\s_-]+|the[\s_-]+|its[\s_-]+)?daily\b"
    r"|\b(?:rpd|tpd)\b"
    r"|(?:今日|每日|当天|当日)(?:免费)?(?:调用)?(?:额度|配额|限额|上限|次数)"
    r"|每天.{0,12}(?:次|额度|配额|限额|上限)"
    r")"
    r"|PerDay"
)
_RETRY_DELAY_FIELD_RE = re.compile(
    r"""(?i)["']?retryDelay["']?\s*[:=]\s*["']?(\d+(?:\.\d+)?)\s*s["']?"""
)
_RESET_IN_RE = re.compile(
    r"(?i)(?:resets?|retry|try\s+again|available|wait)\s+(?:in|after)\s+"
    r"((?:\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?:\s+|,\s*|\s+and\s+)?)+)"
)
_DURATION_PART_RE = re.compile(
    r"(?i)(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)\b"
)
_RESET_AT_ISO_RE = re.compile(
    r"(?i)(?:resets?|retry|try\s+again|available)\s+(?:at|after)\s+"
    r"(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|\s*UTC|\s*GMT|[+-]\d{2}:?\d{2})?)"
)
_RESET_AT_TIME_RE = re.compile(
    r"(?i)(?:resets?|retry|try\s+again|available)\s+(?:at|after)\s+"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?"
    r"(?:\s*(Z|UTC|GMT|[+-]\d{2}:?\d{2}|a\.?m\.?|p\.?m\.?|"
    r"pt|pst|pdt|et|est|edt|ct|cst|cdt|mt|mst|mdt|bst|cet|cest|jst|kst|ist))?"
    r"(?=$|[\s.,;!?)}\]])"
)
_SUPPORTED_TZ_RE = re.compile(r"(?i)^(?:Z|UTC|GMT|[+-]\d{2}:?\d{2})$")


def _kind_table_for(
    target: dict[str, float], *, create: bool
) -> dict[str, tuple[float, str]] | None:
    if target is PROVIDER_RATE_LIMIT_UNTIL:
        return _PROVIDER_RATE_LIMIT_KINDS
    tid = id(target)
    table = _CUSTOM_RATE_LIMIT_KINDS.get(tid)
    if table is None and create:
        table = {}
        _CUSTOM_RATE_LIMIT_KINDS[tid] = table
    return table


def _pop_rate_limit_kind(target: dict[str, float], provider_id: str) -> None:
    kinds = _kind_table_for(target, create=False)
    if kinds is None:
        return
    kinds.pop(provider_id, None)
    if target is not PROVIDER_RATE_LIMIT_UNTIL and not kinds:
        _CUSTOM_RATE_LIMIT_KINDS.pop(id(target), None)


def _clear_rate_limit_kinds(target: dict[str, float]) -> None:
    if target is PROVIDER_RATE_LIMIT_UNTIL:
        _PROVIDER_RATE_LIMIT_KINDS.clear()
    else:
        _CUSTOM_RATE_LIMIT_KINDS.pop(id(target), None)


def _append_fragment(parts: list[str], value: object) -> None:
    if value is None or isinstance(value, (bool, int, float)):
        return
    if isinstance(value, bytes):
        try:
            text = value[:_MAX_ERROR_TEXT_FRAGMENT_CHARS].decode("utf-8", errors="ignore")
        except Exception:
            return
    else:
        try:
            text = str(value)
        except Exception:
            return
    text = text.strip()
    if text:
        parts.append(text[:_MAX_ERROR_TEXT_FRAGMENT_CHARS])


def _extract_error_text(error: BaseException) -> str:
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    depth = 0
    while current is not None and id(current) not in seen and depth < _MAX_ERROR_CHAIN_DEPTH:
        seen.add(id(current))
        depth += 1
        _append_fragment(parts, current)
        for attr in ("message", "body", "details", "reason"):
            _append_fragment(parts, getattr(current, attr, None))
        for attr in ("code", "status"):
            val = getattr(current, attr, None)
            if isinstance(val, str):
                _append_fragment(parts, val)
        response = getattr(current, "response", None)
        if response is not None:
            raw_content = getattr(response, "_content", None)
            if isinstance(raw_content, (bytes, bytearray)) and raw_content:
                _append_fragment(parts, bytes(raw_content))
            else:
                try:
                    _append_fragment(parts, getattr(response, "text", None))
                except Exception:
                    pass
        current = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )
    return "\n".join(parts)


def _parse_tz_offset(tz_text: str | None) -> timezone:
    if not tz_text:
        return timezone.utc
    norm = tz_text.strip().upper()
    if norm in {"Z", "UTC", "GMT"}:
        return timezone.utc
    compact = norm.replace(":", "")
    if len(compact) == 5 and compact[0] in "+-" and compact[1:].isdigit():
        sign = 1 if compact[0] == "+" else -1
        hours = int(compact[1:3])
        minutes = int(compact[3:5])
        if hours <= 23 and minutes <= 59:
            return timezone(timedelta(hours=sign * hours, minutes=sign * minutes))
    return timezone.utc


def _parse_text_reset_seconds(text: str) -> float | None:
    if not text:
        return None

    m_retry_delay = _RETRY_DELAY_FIELD_RE.search(text)
    if m_retry_delay:
        try:
            seconds = float(m_retry_delay.group(1))
            if math.isfinite(seconds) and seconds > 0:
                return seconds
        except ValueError:
            pass

    m_rel = _RESET_IN_RE.search(text)
    if m_rel:
        total = 0.0
        matched_any = False
        for num_str, unit_raw in _DURATION_PART_RE.findall(m_rel.group(1)):
            try:
                num = float(num_str)
            except ValueError:
                continue
            unit = unit_raw.lower()
            if unit.startswith("d"):
                total += num * 86400.0
            elif unit.startswith("h"):
                total += num * 3600.0
            elif unit.startswith("m"):
                total += num * 60.0
            else:
                total += num
            matched_any = True
        if matched_any and math.isfinite(total) and total > 0:
            return total

    m_iso = _RESET_AT_ISO_RE.search(text)
    if m_iso:
        raw_dt = m_iso.group(1).strip()
        norm_dt = re.sub(r"\s*(?:UTC|GMT)$", "+00:00", raw_dt, flags=re.IGNORECASE)
        if norm_dt.endswith(("Z", "z")):
            norm_dt = norm_dt[:-1] + "+00:00"
        if " " in norm_dt and "T" not in norm_dt:
            norm_dt = norm_dt.replace(" ", "T", 1)
        try:
            dt = datetime.fromisoformat(norm_dt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            seconds = (dt - datetime.now(timezone.utc)).total_seconds()
            if math.isfinite(seconds) and seconds > 0:
                return seconds
        except (TypeError, ValueError, OverflowError):
            pass

    m_time = _RESET_AT_TIME_RE.search(text)
    if m_time:
        tz_token = m_time.group(4)
        if tz_token and not _SUPPORTED_TZ_RE.match(tz_token):
            return None
        try:
            hh = int(m_time.group(1))
            mm = int(m_time.group(2))
            ss = int(m_time.group(3) or 0)
        except ValueError:
            return None
        if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
            tz = _parse_tz_offset(tz_token)
            now_utc = datetime.now(timezone.utc)
            now_tz = now_utc.astimezone(tz)
            target = now_tz.replace(hour=hh, minute=mm, second=ss, microsecond=0)
            if target <= now_tz:
                target += timedelta(days=1)
            seconds = (target - now_tz).total_seconds()
            if math.isfinite(seconds) and seconds > 0:
                return seconds

    return None


# Keep background outage backoff separate from interactive 429 routing.
_BACKGROUND_FAILURES: dict[str, tuple[int, float]] = {}


class BackgroundProviderError(RuntimeError):
    """A scheduled provider returned an error envelope without an exception."""


class BackgroundProviderCoolingDown(RuntimeError):
    """A scheduled request was deferred without contacting its provider."""


@contextmanager
def background_provider_call(provider_id: str) -> Iterator[None]:
    """Back off repeated server errors without delaying interactive replies.

    Args:
        provider_id: Stable provider identifier shared by background jobs.

    Raises:
        BackgroundProviderCoolingDown: If the most recent failure is still cooling down.
    """
    if not provider_id:
        yield
        return
    now = time.monotonic()
    failures, until = _BACKGROUND_FAILURES.get(provider_id, (0, 0.0))
    if now < until:
        raise BackgroundProviderCoolingDown("Background provider cooldown")
    try:
        yield
    except Exception as exc:
        status = _get_status_code(exc)
        if isinstance(exc, BackgroundProviderError) or (status is not None and 500 <= status <= 599):
            now = time.monotonic()
            failures, until = _BACKGROUND_FAILURES.get(provider_id, (0, 0.0))
            failures = 1 if now - until > 3600 else min(4, failures + 1)
            delay = (15, 60, 300, 900)[failures - 1]
            _BACKGROUND_FAILURES[provider_id] = (failures, now + delay)
        raise
    else:
        _BACKGROUND_FAILURES.pop(provider_id, None)


def is_rate_limit_error(error: BaseException) -> bool:
    """Recognize HTTP 429 and equivalent errors inside a successful SSE response."""
    status_code = _get_status_code(error)
    if status_code == 429 or type(error).__name__ == "RateLimitError":
        return True
    if status_code is not None and status_code != 200:
        return False

    # The SDK raises APIError for an SSE error frame. Its code can be a
    # string, and the frame may carry only a provider-specific diagnostic.
    # Keep this separate from transport status so it cannot add HTTP retries.
    if type(error).__name__ != "APIError":
        return False
    body = getattr(error, "body", None)
    nested = body.get("error") if isinstance(body, dict) else None
    messages = [body, nested]
    limited = False
    for source in (vars(error), body, nested):
        if not isinstance(source, dict):
            continue
        messages.append(source.get("message"))
        for key in ("code", "status", "status_code", "type"):
            value = source.get(key)
            if not isinstance(value, (str, int)):
                continue
            code = str(value).strip().lower()
            if code in {
                "429",
                "resource_exhausted",
                "rate_limit_exceeded",
                "rate_limit_error",
                "too_many_requests",
                "insufficient_quota",
            }:
                limited = True
            elif re.fullmatch(r"[45]\d\d", code):
                return False
    return limited or any(
        _STREAM_RATE_LIMIT_RE.search(message[:_MAX_ERROR_TEXT_FRAGMENT_CHARS])
        for message in messages
        if isinstance(message, str)
    )


def is_daily_quota_exhausted_error(exc: BaseException) -> bool:
    """Return True only when a 429/RESOURCE_EXHAUSTED error explicitly signals daily quota exhaustion."""
    text = _extract_error_text(exc)
    if not text:
        return False
    status_code = _get_status_code(exc)
    is_rate_or_quota = is_rate_limit_error(exc) or (
        status_code is None and "resource_exhausted" in text.lower()
    )
    if not is_rate_or_quota:
        return False

    cleaned = _DAILY_REMAINING_CLAUSE_RE.sub(" ", text)
    if _MINUTE_LIMIT_RE.search(cleaned):
        return bool(_STRONG_DAILY_EXHAUSTION_RE.search(cleaned))
    if _STRONG_DAILY_EXHAUSTION_RE.search(cleaned):
        return True
    if _EXPLICIT_DAILY_EXHAUSTION_RE.search(cleaned):
        return True
    return bool(_DAILY_INDICATOR_RE.search(cleaned))


def parse_retry_after_seconds(
    error: BaseException,
    *,
    min_s: float = 0.0,
    max_s: float = RATE_LIMIT_COOLDOWN_MAX_S,
    allow_daily_window: bool = True,
) -> float | None:
    """Parse HTTP ``Retry-After`` or daily-quota reset hints from an exception."""
    is_daily = allow_daily_window and is_daily_quota_exhausted_error(error)
    effective_max_s = (
        DAILY_QUOTA_COOLDOWN_MAX_S
        if is_daily and max_s == RATE_LIMIT_COOLDOWN_MAX_S
        else max_s
    )

    seconds: float | None = None
    headers = getattr(getattr(error, "response", None), "headers", None)
    if callable(getattr(headers, "get", None)):
        raw = headers.get("retry-after")
        if raw is None:
            raw = headers.get("Retry-After")
        if raw is not None:
            text = str(raw).strip()
            if text:
                try:
                    seconds = float(text)
                except ValueError:
                    try:
                        dt = parsedate_to_datetime(text)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        seconds = (dt - datetime.now(timezone.utc)).total_seconds()
                    except (TypeError, ValueError, OverflowError):
                        seconds = None
                if seconds is not None and (not math.isfinite(seconds) or seconds <= 0):
                    seconds = None

    if seconds is None and is_daily:
        seconds = _parse_text_reset_seconds(_extract_error_text(error))

    if seconds is None or not math.isfinite(seconds) or seconds <= 0:
        return None
    return max(min_s, min(effective_max_s, seconds))


def mark_provider_rate_limited(
    provider_id: str,
    exc: BaseException,
    *,
    default_s: float = RATE_LIMIT_COOLDOWN_DEFAULT_S,
    min_s: float = RATE_LIMIT_COOLDOWN_MIN_S,
    max_s: float = RATE_LIMIT_COOLDOWN_MAX_S,
    daily_default_s: float | None = None,
    daily_max_s: float | None = None,
    table: dict[str, float] | None = None,
) -> float:
    """Record a 429 or daily-quota cooldown deadline for ``provider_id``."""
    if not provider_id or provider_id == "<unknown>":
        return 0.0
    target = PROVIDER_RATE_LIMIT_UNTIL if table is None else table
    if is_daily_quota_exhausted_error(exc):
        effective_max_s = (
            max(max_s, DAILY_QUOTA_COOLDOWN_MAX_S)
            if daily_max_s is None
            else daily_max_s
        )
        effective_default_s = (
            max(default_s, DAILY_QUOTA_COOLDOWN_DEFAULT_S)
            if daily_default_s is None
            else daily_default_s
        )
        effective_default_s = max(min_s, min(effective_max_s, effective_default_s))
        duration = (
            parse_retry_after_seconds(
                exc,
                min_s=min_s,
                max_s=effective_max_s,
                allow_daily_window=True,
            )
            or effective_default_s
        )
        kind = RATE_LIMIT_KIND_DAILY_QUOTA
    else:
        duration = (
            parse_retry_after_seconds(
                exc,
                min_s=min_s,
                max_s=max_s,
                allow_daily_window=False,
            )
            or default_s
        )
        kind = RATE_LIMIT_KIND_RATE_LIMIT
    deadline = time.monotonic() + duration
    target[provider_id] = deadline
    kinds = _kind_table_for(target, create=True)
    if kinds is not None:
        kinds[provider_id] = (deadline, kind)
    return duration


def clear_provider_rate_limit(
    provider_id: str,
    *,
    table: dict[str, float] | None = None,
) -> None:
    """Clear any active 429 cooldown for ``provider_id`` after a successful call."""
    if not provider_id:
        return
    target = PROVIDER_RATE_LIMIT_UNTIL if table is None else table
    target.pop(provider_id, None)
    _pop_rate_limit_kind(target, provider_id)


def clear_all_rate_limit_cooldowns(
    *,
    table: dict[str, float] | None = None,
) -> None:
    """Clear all active 429 cooldowns."""
    target = PROVIDER_RATE_LIMIT_UNTIL if table is None else table
    target.clear()
    _clear_rate_limit_kinds(target)


def provider_rate_limit_remaining(
    provider_id: str,
    *,
    table: dict[str, float] | None = None,
) -> float:
    """Return remaining 429 cooldown seconds for ``provider_id`` (0 if ready)."""
    if not provider_id:
        return 0.0
    target = PROVIDER_RATE_LIMIT_UNTIL if table is None else table
    until = target.get(provider_id, 0.0)
    if until <= 0.0:
        _pop_rate_limit_kind(target, provider_id)
        return 0.0
    remaining = until - time.monotonic()
    if remaining <= 0.0:
        target.pop(provider_id, None)
        _pop_rate_limit_kind(target, provider_id)
        return 0.0
    return remaining


def provider_rate_limit_kind(
    provider_id: str,
    *,
    table: dict[str, float] | None = None,
) -> str | None:
    """Return active cooldown kind (``daily_quota`` / ``rate_limit``) or ``None``."""
    if not provider_id:
        return None
    target = PROVIDER_RATE_LIMIT_UNTIL if table is None else table
    until = target.get(provider_id, 0.0)
    if until <= 0.0:
        _pop_rate_limit_kind(target, provider_id)
        return None
    if until - time.monotonic() <= 0.0:
        target.pop(provider_id, None)
        _pop_rate_limit_kind(target, provider_id)
        return None
    kinds = _kind_table_for(target, create=False)
    entry = kinds.get(provider_id) if kinds is not None else None
    if entry is None:
        return RATE_LIMIT_KIND_RATE_LIMIT
    if entry[0] != until:
        _pop_rate_limit_kind(target, provider_id)
        return RATE_LIMIT_KIND_RATE_LIMIT
    return entry[1]


def order_provider_ids_for_rate_limit(
    provider_ids: list[str],
    *,
    background: bool = False,
    table: dict[str, float] | None = None,
) -> list[str]:
    """Place non-cooled-down providers first while preserving relative order."""
    if len(provider_ids) <= 1:
        return list(provider_ids)
    target = PROVIDER_RATE_LIMIT_UNTIL if table is None else table
    now = time.monotonic()
    for pid in [pid for pid, until in target.items() if until <= now]:
        target.pop(pid, None)
        _pop_rate_limit_kind(target, pid)
    def cooling(pid: str) -> bool:
        return bool(pid) and (
            target.get(pid, 0.0) > now
            or (background and _BACKGROUND_FAILURES.get(pid, (0, 0.0))[1] > now)
        )

    return sorted(provider_ids, key=cooling)


def _retry_wait_seconds(retry_state: RetryCallState) -> float:
    """Honor ``Retry-After`` when present; otherwise apply AWS Full Jitter backoff."""
    error = retry_state.outcome.exception() if retry_state.outcome else None
    return _retry_delay(error, retry_state.attempt_number)


def _retry_delay(error: BaseException | None, attempt_number: int) -> float:
    min_s = float(REQUEST_RETRY_WAIT_MIN_S)
    max_s = float(REQUEST_RETRY_WAIT_MAX_S)
    if max_s <= 0:
        return 0.0
    if error is not None:
        retry_after = parse_retry_after_seconds(
            error, min_s=min_s, max_s=max_s, allow_daily_window=False
        )
        if retry_after is not None:
            return retry_after
    attempt = max(1, min(16, int(attempt_number or 1)))
    cap = min(max_s, max(min_s, float(2 ** (attempt - 1))))
    return random.uniform(0.0, cap)


def _get_status_code(error: BaseException) -> int | None:
    for attr in ("status_code", "status", "code"):
        value = getattr(error, attr, None)
        if isinstance(value, int):
            return value

    response = getattr(error, "response", None)
    if response is not None:
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            return status_code

    return None


def _is_read_timeout_error(error: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = error
    saw_api_timeout = False
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.WriteTimeout)):
            return False
        if isinstance(current, httpx.ReadTimeout):
            return True
        if type(current).__name__ == "APITimeoutError":
            saw_api_timeout = True
        current = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )
    return saw_api_timeout


def _is_retryable_provider_request_error(
    error: BaseException,
    *,
    retry_rate_limits: bool,
    retry_read_timeouts: bool = True,
) -> bool:
    if not retry_read_timeouts and _is_read_timeout_error(error):
        return False

    if is_connection_error(error):
        return True

    error_type_name = type(error).__name__
    if error_type_name in {"APIConnectionError", "APITimeoutError"}:
        return True

    status_code = _get_status_code(error)
    if status_code is None:
        return False

    if status_code == 429 and not retry_rate_limits:
        return False

    return status_code in REQUEST_RETRY_STATUS_CODES or 500 <= status_code <= 599


async def wait_for_provider_retry(
    error: Exception,
    *,
    attempt: int,
    limit: int,
    retry_rate_limits: bool = True,
    retry_read_timeouts: bool = True,
) -> None:
    """Delay a retry within the adapter's single pre-output attempt budget.

    Args:
        error: Provider exception before any response was emitted.
        attempt: One-based count of attempts already made.
        limit: Maximum number of submissions, including the first.
        retry_rate_limits: Whether non-daily HTTP 429 errors may be retried.
        retry_read_timeouts: Whether read timeouts may be retried.

    Raises:
        Exception: The original error for permanent failures or exhausted limits.
    """
    if (
        attempt >= limit
        or getattr(getattr(error, "usage", None), "total", 0)
        or is_daily_quota_exhausted_error(error)
        or not _is_retryable_provider_request_error(
            error,
            retry_rate_limits=retry_rate_limits,
            retry_read_timeouts=retry_read_timeouts,
        )
    ):
        raise error
    delay = _retry_delay(error, attempt)
    logger.warning("Transient provider error (%s), retrying %d/%d in %.2fs",
                   type(error).__name__, attempt + 1, limit, delay)
    await asyncio.sleep(delay)


def _log_retry(
    provider_label: str,
    retry_state: RetryCallState,
    max_attempts: int,
) -> None:
    error = retry_state.outcome.exception() if retry_state.outcome else None
    logger.warning(
        f"[{provider_label}] Request failed with retryable error; "
        f"retrying ({retry_state.attempt_number + 1}/{max_attempts}): "
        f"{type(error).__name__}"
    )


def _build_retrying(
    provider_label: str,
    *,
    retry_rate_limits: bool,
    retry_read_timeouts: bool = True,
    max_attempts: int | None = None,
) -> AsyncRetrying:
    max_attempts = coerce_int_config(
        max_attempts if max_attempts is not None else REQUEST_RETRY_ATTEMPTS,
        default=REQUEST_RETRY_ATTEMPTS,
        min_value=1,
        field_name="request_max_retries",
        source=provider_label,
    )

    return AsyncRetrying(
        retry=retry_if_exception(
            lambda error: _is_retryable_provider_request_error(
                error,
                retry_rate_limits=retry_rate_limits,
                retry_read_timeouts=retry_read_timeouts,
            )
        ),
        stop=stop_after_attempt(max_attempts),
        wait=_retry_wait_seconds,
        before_sleep=lambda retry_state: _log_retry(
            provider_label,
            retry_state,
            max_attempts,
        ),
        reraise=True,
    )


async def retry_provider_request(
    provider_label: str,
    request_factory: Callable[[], Awaitable[T]],
    *,
    retry_rate_limits: bool = True,
    retry_read_timeouts: bool = True,
    max_attempts: int | None = None,
) -> T:
    retrying = _build_retrying(
        provider_label,
        retry_rate_limits=retry_rate_limits,
        retry_read_timeouts=retry_read_timeouts,
        max_attempts=max_attempts,
    )

    async for attempt in retrying:
        with attempt:
            return await request_factory()

    raise RuntimeError("Provider request retry loop exited unexpectedly.")


@asynccontextmanager
async def retry_provider_request_context(
    provider_label: str,
    context_manager_factory: Callable[[], AbstractAsyncContextManager[T]],
    *,
    retry_rate_limits: bool = True,
    retry_read_timeouts: bool = True,
    max_attempts: int | None = None,
) -> AsyncIterator[T]:
    manager: AbstractAsyncContextManager[T] | None = None

    async def _enter_context() -> T:
        nonlocal manager
        manager = context_manager_factory()
        return await manager.__aenter__()

    value = await retry_provider_request(
        provider_label,
        _enter_context,
        retry_rate_limits=retry_rate_limits,
        retry_read_timeouts=retry_read_timeouts,
        max_attempts=max_attempts,
    )

    if manager is None:
        raise RuntimeError("Provider request context was not created.")

    try:
        yield value
    except BaseException as error:
        if await manager.__aexit__(type(error), error, error.__traceback__):
            return
        raise
    else:
        await manager.__aexit__(None, None, None)
