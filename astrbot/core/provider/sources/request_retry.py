import asyncio
import math
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from datetime import datetime, timezone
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

# Share the exact same backing dict owned by ProviderRateLimitRegistry so
# ToolLoopAgentRunner, Context.llm_generate, proactive_schedule, and SoulService
# observe one unified 429 cooldown state.
PROVIDER_RATE_LIMIT_UNTIL: dict[str, float] = get_rate_limit_registry()._until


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
    """Return True when ``error`` represents an HTTP 429 / RateLimitError."""
    status_code = _get_status_code(error)
    return status_code == 429 or type(error).__name__ == "RateLimitError"


def parse_retry_after_seconds(
    error: BaseException,
    *,
    min_s: float = 0.0,
    max_s: float = RATE_LIMIT_COOLDOWN_MAX_S,
) -> float | None:
    """Parse HTTP ``Retry-After`` delay-seconds or HTTP-date from an exception."""
    headers = getattr(getattr(error, "response", None), "headers", None)
    if not callable(getattr(headers, "get", None)):
        return None
    raw = headers.get("retry-after")
    if raw is None:
        raw = headers.get("Retry-After")
    if raw is None:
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
    return max(min_s, min(max_s, seconds))


def mark_provider_rate_limited(
    provider_id: str,
    exc: BaseException,
    *,
    default_s: float = RATE_LIMIT_COOLDOWN_DEFAULT_S,
    min_s: float = RATE_LIMIT_COOLDOWN_MIN_S,
    max_s: float = RATE_LIMIT_COOLDOWN_MAX_S,
    table: dict[str, float] | None = None,
) -> float:
    """Record a 429 cooldown deadline for ``provider_id`` in the shared table."""
    if not provider_id or provider_id == "<unknown>":
        return 0.0
    target = PROVIDER_RATE_LIMIT_UNTIL if table is None else table
    duration = parse_retry_after_seconds(exc, min_s=min_s, max_s=max_s) or default_s
    target[provider_id] = time.monotonic() + duration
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


def clear_all_rate_limit_cooldowns(
    *,
    table: dict[str, float] | None = None,
) -> None:
    """Clear all active 429 cooldowns."""
    target = PROVIDER_RATE_LIMIT_UNTIL if table is None else table
    target.clear()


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
        return 0.0
    remaining = until - time.monotonic()
    if remaining <= 0.0:
        target.pop(provider_id, None)
        return 0.0
    return remaining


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
        retry_after = parse_retry_after_seconds(error, min_s=min_s, max_s=max_s)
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
    error: Exception, *, attempt: int, limit: int
) -> None:
    """Delay a retry within the adapter's single pre-output attempt budget.

    Args:
        error: Provider exception before any response was emitted.
        attempt: One-based count of attempts already made.
        limit: Maximum number of submissions, including the first.

    Raises:
        Exception: The original error for permanent failures or exhausted limits.
    """
    if (
        attempt >= limit
        or getattr(getattr(error, "usage", None), "total", 0)
        or not _is_retryable_provider_request_error(error, retry_rate_limits=True)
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
