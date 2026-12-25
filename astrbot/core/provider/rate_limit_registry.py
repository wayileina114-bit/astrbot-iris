"""Process-level provider 429 / rate-limit cooldown registry."""

from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

DEFAULT_COOLDOWN_S = 300.0
MIN_COOLDOWN_S = 30.0
MAX_COOLDOWN_S = 600.0

_MAX_CAUSE_DEPTH = 16

_RATE_LIMIT_MESSAGE_RE = re.compile(
    r"(?:resource[_\s-]?exhausted|too\s+many\s+requests|rate[_\s-]?limit(?:ed|ing)?|"
    r"quota\s+exceeded|(?:http|status(?:\s+code)?|error(?:\s+code)?|code)[^0-9]{0,12}429\b)",
    re.IGNORECASE,
)
_RETRY_AFTER_TEXT_RE = re.compile(
    r"retry[\s_-]*(?:after|in)\s*[:=]?\s*(\d+(?:\.\d+)?)\s*(?:s|sec|secs|second|seconds)?\b",
    re.IGNORECASE,
)


def _iter_exception_chain(exc: BaseException | None):
    """Yield unique exceptions walking ``__cause__`` and ``__context__``."""
    if exc is None:
        return
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    depth = 0
    while stack and depth < _MAX_CAUSE_DEPTH:
        cur = stack.pop()
        cid = id(cur)
        if cid in seen:
            continue
        seen.add(cid)
        depth += 1
        yield cur
        cause = getattr(cur, "__cause__", None)
        context = getattr(cur, "__context__", None)
        if isinstance(context, BaseException) and id(context) not in seen:
            stack.append(context)
        if isinstance(cause, BaseException) and id(cause) not in seen:
            stack.append(cause)


def _clamp_cooldown(
    seconds: float,
    *,
    min_cooldown_s: float = MIN_COOLDOWN_S,
    max_cooldown_s: float = MAX_COOLDOWN_S,
) -> float:
    return max(min_cooldown_s, min(max_cooldown_s, seconds))


def is_rate_limit_text(text: str | None) -> bool:
    """Return True if an error message string signals HTTP 429 or quota exhaustion."""
    if not isinstance(text, str) or not text:
        return False
    return bool(_RATE_LIMIT_MESSAGE_RE.search(text))


def extract_retry_after_from_text(
    text: str | None,
    *,
    min_cooldown_s: float = MIN_COOLDOWN_S,
    max_cooldown_s: float = MAX_COOLDOWN_S,
) -> float | None:
    """Extract a clamped Retry-After duration in seconds from an error message."""
    if not isinstance(text, str) or not text:
        return None
    match = _RETRY_AFTER_TEXT_RE.search(text)
    if match is None:
        return None
    try:
        seconds = float(match.group(1))
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return _clamp_cooldown(
        seconds, min_cooldown_s=min_cooldown_s, max_cooldown_s=max_cooldown_s
    )


def is_rate_limit_exception(exc: BaseException | None) -> bool:
    """Detect HTTP 429 / RESOURCE_EXHAUSTED / rate-limit errors across exception chains."""
    for cur in _iter_exception_chain(exc):
        for attr in ("status_code", "status"):
            code = getattr(cur, attr, None)
            if code == 429 and not isinstance(code, bool):
                return True
        resp = getattr(cur, "response", None)
        if resp is not None:
            for attr in ("status_code", "status"):
                code = getattr(resp, attr, None)
                if code == 429 and not isinstance(code, bool):
                    return True
        if type(cur).__name__ == "RateLimitError":
            return True
        if getattr(cur, "category", None) == "rate_limited":
            return True
        if is_rate_limit_text(str(cur)):
            return True
    return False


def _parse_retry_after_value(
    raw: object,
    *,
    min_cooldown_s: float = MIN_COOLDOWN_S,
    max_cooldown_s: float = MAX_COOLDOWN_S,
) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    seconds: float | None = None
    try:
        seconds = float(text)
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            seconds = (dt - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return _clamp_cooldown(
        seconds, min_cooldown_s=min_cooldown_s, max_cooldown_s=max_cooldown_s
    )


def extract_retry_after_seconds(exc: BaseException | None) -> float | None:
    """Extract a clamped Retry-After cooldown duration from an exception chain."""
    for cur in _iter_exception_chain(exc):
        for headers_owner in (getattr(cur, "response", None), cur):
            headers = getattr(headers_owner, "headers", None)
            if callable(getattr(headers, "get", None)):
                raw = headers.get("retry-after") or headers.get("Retry-After")
                parsed = _parse_retry_after_value(raw)
                if parsed is not None:
                    return parsed
        attr_retry = getattr(cur, "retry_after", None)
        if attr_retry is not None:
            parsed = _parse_retry_after_value(attr_retry)
            if parsed is not None:
                return parsed
        text_parsed = extract_retry_after_from_text(str(cur))
        if text_parsed is not None:
            return text_parsed
    return None


class ProviderRateLimitRegistry:
    """Thread-safe and coroutine-safe process-level 429 cooldown registry."""

    def __init__(
        self,
        *,
        default_cooldown_s: float = DEFAULT_COOLDOWN_S,
        min_cooldown_s: float = MIN_COOLDOWN_S,
        max_cooldown_s: float = MAX_COOLDOWN_S,
    ) -> None:
        self.default_cooldown_s = float(default_cooldown_s)
        self.min_cooldown_s = float(min_cooldown_s)
        self.max_cooldown_s = float(max_cooldown_s)
        self._lock = threading.RLock()
        self._until: dict[str, float] = {}

    @staticmethod
    def _normalize_provider_id(provider_id: str | None) -> str:
        pid = str(provider_id or "").strip()
        if not pid or pid == "<unknown>":
            return ""
        return pid

    def _now(self, now: float | None) -> float:
        return time.monotonic() if now is None else float(now)

    def _prune_locked(self, now: float) -> None:
        expired = [pid for pid, until in self._until.items() if until <= now]
        for pid in expired:
            self._until.pop(pid, None)

    def _resolve_duration(
        self,
        *,
        cooldown_s: float | None = None,
        retry_after_s: float | None = None,
        exc: BaseException | None = None,
    ) -> float:
        if retry_after_s is not None and math.isfinite(retry_after_s) and retry_after_s > 0:
            raw = float(retry_after_s)
        elif (parsed := extract_retry_after_seconds(exc)) is not None:
            raw = parsed
        elif cooldown_s is not None and math.isfinite(cooldown_s) and cooldown_s > 0:
            raw = float(cooldown_s)
        else:
            raw = self.default_cooldown_s
        return _clamp_cooldown(
            raw,
            min_cooldown_s=self.min_cooldown_s,
            max_cooldown_s=self.max_cooldown_s,
        )

    def mark_rate_limited(
        self,
        provider_id: str,
        cooldown_s: float | None = None,
        retry_after_s: float | None = None,
        exc: BaseException | None = None,
        *,
        now: float | None = None,
    ) -> float:
        """Mark a provider as cooling down after a 429 and return cooldown seconds."""
        pid = self._normalize_provider_id(provider_id)
        if not pid:
            return 0.0
        duration = self._resolve_duration(
            cooldown_s=cooldown_s,
            retry_after_s=retry_after_s,
            exc=exc,
        )
        ts = self._now(now)
        with self._lock:
            self._prune_locked(ts)
            new_until = ts + duration
            current_until = self._until.get(pid, 0.0)
            self._until[pid] = max(current_until, new_until)
        return duration

    def is_cooling_down(
        self, provider_id: str, *, now: float | None = None
    ) -> bool:
        """Return True when the given provider is currently in 429 cooldown."""
        return self.cooldown_remaining(provider_id, now=now) > 0.0

    def cooldown_remaining(
        self, provider_id: str, *, now: float | None = None
    ) -> float:
        """Return remaining cooldown seconds (0.0 when ready)."""
        pid = self._normalize_provider_id(provider_id)
        if not pid:
            return 0.0
        ts = self._now(now)
        with self._lock:
            until = self._until.get(pid, 0.0)
            if until <= ts:
                self._until.pop(pid, None)
                return 0.0
            return until - ts

    def cooldown_until(
        self, provider_id: str, *, now: float | None = None
    ) -> float:
        """Return monotonic cooldown expiry timestamp (0.0 when ready)."""
        pid = self._normalize_provider_id(provider_id)
        if not pid:
            return 0.0
        ts = self._now(now)
        with self._lock:
            until = self._until.get(pid, 0.0)
            if until <= ts:
                self._until.pop(pid, None)
                return 0.0
            return until

    def earliest_ready_provider(
        self, provider_ids: Sequence[str], *, now: float | None = None
    ) -> str | None:
        """Pick the first non-cooling provider, or the one whose cooldown ends earliest."""
        if not provider_ids:
            return None
        ts = self._now(now)
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw_pid in provider_ids:
            pid = self._normalize_provider_id(raw_pid)
            if pid and pid not in seen:
                seen.add(pid)
                cleaned.append(pid)
        if not cleaned:
            return None
        with self._lock:
            self._prune_locked(ts)
            for pid in cleaned:
                if self._until.get(pid, 0.0) <= ts:
                    return pid
            return min(cleaned, key=lambda pid: self._until.get(pid, 0.0))

    def clear(self, provider_id: str | None = None) -> None:
        """Clear cooldown state for one provider, or all providers when None."""
        with self._lock:
            if provider_id is None:
                self._until.clear()
                return
            pid = self._normalize_provider_id(provider_id)
            if pid:
                self._until.pop(pid, None)


_PROCESS_REGISTRY = ProviderRateLimitRegistry()


def get_rate_limit_registry() -> ProviderRateLimitRegistry:
    """Return the process-level shared ProviderRateLimitRegistry singleton."""
    return _PROCESS_REGISTRY


__all__ = [
    "DEFAULT_COOLDOWN_S",
    "MAX_COOLDOWN_S",
    "MIN_COOLDOWN_S",
    "ProviderRateLimitRegistry",
    "extract_retry_after_from_text",
    "extract_retry_after_seconds",
    "get_rate_limit_registry",
    "is_rate_limit_exception",
    "is_rate_limit_text",
]
