from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest
from openai import APIError

from astrbot.core.provider.sources import request_retry


class RateLimitError(RuntimeError):
    pass


def _http_error(
    status: int,
    message: str = "",
    *,
    headers: dict[str, str] | None = None,
    body_text: str | None = None,
    json_body: dict | None = None,
) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    if json_body is not None:
        response = httpx.Response(status, request=request, headers=headers, json=json_body)
    else:
        response = httpx.Response(
            status,
            request=request,
            headers=headers,
            text=body_text if body_text is not None else message,
        )
    return httpx.HTTPStatusError(message or f"HTTP {status}", request=request, response=response)


@pytest.fixture(autouse=True)
def _isolate_cooldown_state():
    request_retry.clear_all_rate_limit_cooldowns()
    yield
    request_retry.clear_all_rate_limit_cooldowns()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"code": 429}, True),
        ({"code": "429"}, True),
        ({"type": "rate_limit_error"}, True),
        ({"code": "rate_limit_exceeded"}, True),
        ({"status": "RESOURCE_EXHAUSTED"}, True),
        ({"error": {"status_code": "429"}}, True),
        ({"message": "Google AI Studio: You exceeded your current quota."}, True),
        ({"message": "Quota exceeded for metric: requests per minute"}, True),
        ({"message": "Error code: 429"}, True),
        ({"message": "Upstream returned status=429"}, True),
        ("Upstream HTTP 429: Too Many Requests", True),
        ({"message": "Request 429 failed with a network error"}, False),
        ({"message": "Invalid input: 429 tokens", "param": "quota"}, False),
        ({"code": "4290", "message": "Invalid code"}, False),
        ({"message": "Error code: 4290"}, False),
        ({"code": 403, "message": "Quota exceeded for metric: requests"}, False),
        ({"message": "An error occurred during streaming"}, False),
        ({"details": {"request_id": 429}, "input": "RESOURCE_EXHAUSTED"}, False),
        ({"type": [], "code": {}, "error": None}, False),
    ],
)
def test_stream_rate_limit_uses_error_fields_only(body, expected):
    exc = APIError(
        "An error occurred during streaming",
        request=httpx.Request("POST", "https://example.invalid"),
        body=body,
    )
    assert request_retry.is_rate_limit_error(exc) is expected


def test_stream_rate_limit_does_not_override_unrelated_errors():
    for exc in (
        RuntimeError("HTTP 429: Too Many Requests"),
        _http_error(400, "RESOURCE_EXHAUSTED"),
        _http_error(503, "Upstream HTTP 429: Too Many Requests"),
    ):
        assert not request_retry.is_rate_limit_error(exc)


def test_stream_daily_quota_preserves_reset_and_expiry(monkeypatch):
    now = 100.0
    monkeypatch.setattr(request_retry, "time", SimpleNamespace(monotonic=lambda: now))
    exc = APIError(
        "You exceeded your current quota.",
        request=httpx.Request("POST", "https://example.invalid"),
        body={
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {"quotaId": "GenerateRequestsPerDayPerProjectPerModel"},
                {"retryDelay": "7200s"},
            ],
        },
    )
    assert request_retry.is_rate_limit_error(exc)
    assert request_retry.mark_provider_rate_limited("stream", exc) == 7200
    assert request_retry.provider_rate_limit_kind("stream") == "daily_quota"
    now += 7200
    assert request_retry.provider_rate_limit_remaining("stream") == 0
    assert request_retry.provider_rate_limit_kind("stream") is None


@pytest.mark.parametrize(
    "exc",
    [
        _http_error(429, "Daily quota exceeded"),
        _http_error(429, "You exceeded your requests per day limit"),
        _http_error(429, "Rate limit hit: RPD exceeded"),
        _http_error(429, "Quota exceeded for the day"),
        _http_error(429, "daily limit reached"),
        _http_error(429, "今日额度已用完，请明天再试"),
        _http_error(429, "每日额度耗尽"),
        _http_error(429, "免费版每天最多调用20次"),
        _http_error(
            429,
            "RESOURCE_EXHAUSTED",
            json_body={
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": "Quota exceeded for quota metric 'Generate Content API requests per day'",
                    "details": [
                        {
                            "violations": [
                                {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}
                            ]
                        }
                    ],
                }
            },
        ),
        RateLimitError("Exceeded daily token limit"),
        RuntimeError("RESOURCE_EXHAUSTED: daily_quota_exceeded"),
    ],
)
def test_is_daily_quota_exhausted_error_true_cases(exc):
    assert request_retry.is_daily_quota_exhausted_error(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        _http_error(429, "Too Many Requests"),
        _http_error(429, "rate limit exceeded"),
        _http_error(429, "RPM limit exceeded"),
        _http_error(429, "TPM limit exceeded"),
        _http_error(429, "Requests per minute exceeded"),
        _http_error(
            429,
            "RESOURCE_EXHAUSTED",
            json_body={
                "error": {
                    "status": "RESOURCE_EXHAUSTED",
                    "message": "Quota exceeded for quota metric 'Generate Content API requests per minute'",
                    "details": [
                        {
                            "violations": [
                                {"quotaId": "GenerateRequestsPerMinutePerProjectPerModel"}
                            ]
                        }
                    ],
                }
            },
        ),
        _http_error(429, "RPM limit reached. Daily limit is 1000 requests."),
        _http_error(429, "Rate limit exceeded (RPD remaining: 18)"),
        _http_error(429, "Per-minute limit hit; upgrade for higher daily quota"),
        _http_error(429, "Quota exceeded for metric 'tokens per minute', 1000000 per day"),
        _http_error(
            429,
            "Quota exceeded for metric 'requests per minute', limit 1500 per day",
            headers={"Retry-After": "10"},
        ),
        _http_error(429, "Quota exceeded for metric RPM limit 100/m 1000/d"),
        _http_error(429, "RPM limit exceeded. daily requests 0/1000"),
        _http_error(429, "Rate limit exceeded (RPM). Daily requests: 0 used"),
        _http_error(429, "Rate limit exceeded; daily token limit 0/1000000"),
        _http_error(429, "Rate limit exceeded; daily limit 0% used"),
        _http_error(429, "Rate limit exceeded; daily limit 0/1000"),
        _http_error(429, "RESOURCE_EXHAUSTED"),
        _http_error(400, "Invalid prompt mentioning daily quota"),
        _http_error(500, "Internal error while checking daily limit"),
        RuntimeError("daily limit docs lookup failed"),
    ],
)
def test_is_daily_quota_exhausted_error_false_cases(exc):
    assert request_retry.is_daily_quota_exhausted_error(exc) is False


def test_is_daily_quota_exhausted_error_handles_unreadable_stream_response():
    class _UnreadResponse:
        status_code = 429
        headers = {}
        _content = None

        @property
        def text(self):
            raise httpx.ResponseNotRead()

    err = RateLimitError("Too Many Requests")
    err.response = _UnreadResponse()
    assert request_retry.is_daily_quota_exhausted_error(err) is False


def test_daily_quota_cooldown_default_and_retry_after_header(monkeypatch):
    clock = 1000.0
    monkeypatch.setattr(request_retry, "time", SimpleNamespace(monotonic=lambda: clock))

    # No reset hint -> falls back to 3600s and records daily_quota kind.
    no_reset = _http_error(429, "Daily quota exceeded")
    dur = request_retry.mark_provider_rate_limited("prov-daily", no_reset)
    assert dur == request_retry.DAILY_QUOTA_COOLDOWN_DEFAULT_S
    assert request_retry.provider_rate_limit_remaining("prov-daily") == 3600.0
    assert request_retry.provider_rate_limit_kind("prov-daily") == "daily_quota"

    # Caller passing standard short defaults (as ToolLoopAgentRunner does) still gets daily window.
    custom_table: dict[str, float] = {}
    hdr_exc = _http_error(429, "Daily limit reached", headers={"Retry-After": "14400"})
    dur2 = request_retry.mark_provider_rate_limited(
        "prov-daily",
        hdr_exc,
        default_s=300.0,
        min_s=30.0,
        max_s=600.0,
        table=custom_table,
    )
    assert dur2 == 14400.0
    assert request_retry.provider_rate_limit_kind("prov-daily", table=custom_table) == "daily_quota"

    # Very large Retry-After caps at 86400s.
    huge_exc = _http_error(429, "RPD exhausted", headers={"Retry-After": "200000"})
    assert request_retry.parse_retry_after_seconds(huge_exc) == 86400.0
    assert request_retry.mark_provider_rate_limited("prov-cap", huge_exc) == 86400.0

    # HTTP-date Retry-After parses long daily reset cleanly.
    future = datetime.now(timezone.utc) + timedelta(hours=5)
    date_exc = _http_error(
        429,
        "Daily quota exhausted",
        headers={"Retry-After": format_datetime(future, usegmt=True)},
    )
    parsed = request_retry.parse_retry_after_seconds(date_exc)
    assert parsed is not None
    assert 5 * 3600 - 10 <= parsed <= 5 * 3600 + 10


def test_daily_quota_text_reset_parsing(monkeypatch):
    fixed_now = datetime(2026, 12, 28, 14, 0, 0, tzinfo=timezone.utc)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(request_retry, "datetime", _FixedDateTime)

    # Relative duration: reset in Xh Ym
    rel_exc = _http_error(429, "Daily quota exceeded. Quota will reset in 2h 30m.")
    assert request_retry.parse_retry_after_seconds(rel_exc) == 9000.0

    # RetryInfo retryDelay field
    json_exc = _http_error(
        429,
        "RESOURCE_EXHAUSTED",
        json_body={
            "error": {
                "status": "RESOURCE_EXHAUSTED",
                "message": "Quota exceeded for requests per day",
                "details": [{"retryDelay": "7200s"}],
            }
        },
    )
    assert request_retry.parse_retry_after_seconds(json_exc) == 7200.0

    # ISO-8601 timestamp
    iso_exc = _http_error(429, "Daily limit reached; resets at 2026-12-28T20:00:00Z.")
    assert request_retry.parse_retry_after_seconds(iso_exc) == 6 * 3600.0

    # HH:MM later the same day
    hhmm_same_day = _http_error(429, "Daily quota exceeded, resets at 16:00 UTC")
    assert request_retry.parse_retry_after_seconds(hhmm_same_day) == 2 * 3600.0

    # HH:MM already passed today -> rolls over to tomorrow
    hhmm_next_day = _http_error(429, "Daily quota exceeded, resets at 08:00 UTC")
    assert request_retry.parse_retry_after_seconds(hhmm_next_day) == 18 * 3600.0

    # Ambiguous AM/PM or unsupported timezone abbreviations return None (fallback to 3600s).
    ampm_exc = _http_error(429, "Daily quota exceeded, resets at 4:00 PM UTC")
    assert request_retry.parse_retry_after_seconds(ampm_exc) is None
    assert request_retry.mark_provider_rate_limited("prov-ampm", ampm_exc) == 3600.0
    pst_exc = _http_error(429, "Daily quota exceeded, resets at 16:00 PST")
    assert request_retry.parse_retry_after_seconds(pst_exc) is None

    # Request retry delay helper MUST NOT sleep for hours on daily quota errors.
    assert request_retry._retry_delay(rel_exc, attempt_number=1) <= request_retry.REQUEST_RETRY_WAIT_MAX_S
    huge_hdr_daily = _http_error(429, "RPD exhausted", headers={"Retry-After": "14400"})
    assert request_retry._retry_delay(huge_hdr_daily, attempt_number=1) == request_retry.REQUEST_RETRY_WAIT_MAX_S


def test_normal_429_preserves_short_cooldown_and_kind(monkeypatch):
    clock = 500.0
    monkeypatch.setattr(request_retry, "time", SimpleNamespace(monotonic=lambda: clock))

    # Ambiguous 429 without Retry-After uses default 300s and rate_limit kind.
    plain = _http_error(429, "Too Many Requests")
    assert request_retry.mark_provider_rate_limited("prov-rpm", plain) == 300.0
    assert request_retry.provider_rate_limit_kind("prov-rpm") == "rate_limit"

    # High Retry-After on normal 429 still clamps to max_s=600s.
    high = _http_error(429, "RPM limit exceeded", headers={"Retry-After": "3600"})
    assert request_retry.parse_retry_after_seconds(high) == 600.0
    assert request_retry.mark_provider_rate_limited("prov-rpm-high", high) == 600.0
    assert request_retry.provider_rate_limit_kind("prov-rpm-high") == "rate_limit"

    # Low Retry-After clamps to min_s=30s.
    low = _http_error(429, "rate limit exceeded", headers={"Retry-After": "5"})
    assert request_retry.mark_provider_rate_limited("prov-rpm-low", low) == 30.0

    # Text reset hint on a non-daily 429 does NOT expand cooldown.
    text_rpm = _http_error(429, "RPM limit exceeded, reset in 2h")
    assert request_retry.parse_retry_after_seconds(text_rpm) is None
    assert request_retry.mark_provider_rate_limited("prov-rpm-text", text_rpm) == 300.0


def test_clear_expiry_and_ordering_keep_kind_consistent(monkeypatch):
    clock = 100.0
    monkeypatch.setattr(request_retry, "time", SimpleNamespace(monotonic=lambda: clock))

    daily = _http_error(429, "Daily quota exceeded", headers={"Retry-After": "3600"})
    rpm = _http_error(429, "Too Many Requests", headers={"Retry-After": "60"})
    request_retry.mark_provider_rate_limited("a-daily", daily)
    request_retry.mark_provider_rate_limited("b-rpm", rpm)

    assert request_retry.order_provider_ids_for_rate_limit(["a-daily", "b-rpm", "c-ok"]) == [
        "c-ok",
        "a-daily",
        "b-rpm",
    ]
    assert request_retry.provider_rate_limit_kind("unknown-prov") is None

    # Success clears both deadline and kind immediately.
    request_retry.clear_provider_rate_limit("a-daily")
    assert request_retry.provider_rate_limit_remaining("a-daily") == 0.0
    assert request_retry.provider_rate_limit_kind("a-daily") is None
    assert request_retry.order_provider_ids_for_rate_limit(["b-rpm", "a-daily", "c-ok"]) == [
        "a-daily",
        "c-ok",
        "b-rpm",
    ]

    # Expiry via order_provider_ids_for_rate_limit and kind query cleans both tables.
    request_retry.mark_provider_rate_limited("d-daily", daily)
    clock += 61.0
    assert request_retry.order_provider_ids_for_rate_limit(["b-rpm", "d-daily"]) == [
        "b-rpm",
        "d-daily",
    ]
    assert request_retry.provider_rate_limit_kind("b-rpm") is None
    assert request_retry.provider_rate_limit_kind("d-daily") == "daily_quota"

    clock += 4000.0
    assert request_retry.provider_rate_limit_kind("d-daily") is None
    assert request_retry.provider_rate_limit_remaining("d-daily") == 0.0

    # Custom table cleanup & stale manual overwrite protection.
    custom_table: dict[str, float] = {}
    request_retry.mark_provider_rate_limited("p", daily, table=custom_table)
    assert request_retry.provider_rate_limit_kind("p", table=custom_table) == "daily_quota"
    custom_table.clear()
    custom_table["p"] = clock + 120.0
    assert request_retry.provider_rate_limit_kind("p", table=custom_table) == "rate_limit"
    request_retry.clear_all_rate_limit_cooldowns(table=custom_table)
    assert request_retry.provider_rate_limit_kind("p", table=custom_table) is None


@pytest.mark.asyncio
async def test_wait_for_provider_retry_blocks_daily_quota_and_honors_flags(monkeypatch):
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(request_retry.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0.0)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0.01)

    class Transient502Error(RuntimeError):
        status_code = 502

    rpm_429 = _http_error(429, "RPM limit exceeded")
    daily_429 = _http_error(429, "Daily quota exceeded")
    read_timeout = httpx.ReadTimeout("timed out reading body")

    # Daily quota exhaustion never retries in-place, even with default or explicit retry_rate_limits=True.
    for retry_flag in (None, True):
        kwargs = {} if retry_flag is None else {"retry_rate_limits": retry_flag}
        with pytest.raises(httpx.HTTPStatusError):
            await request_retry.wait_for_provider_retry(
                daily_429, attempt=1, limit=5, **kwargs
            )
    assert sleeps == []

    # Ordinary RPM 429 preserves default retry contract, and opts out when retry_rate_limits=False.
    await request_retry.wait_for_provider_retry(rpm_429, attempt=1, limit=5)
    assert len(sleeps) == 1
    with pytest.raises(httpx.HTTPStatusError):
        await request_retry.wait_for_provider_retry(
            rpm_429, attempt=1, limit=5, retry_rate_limits=False
        )
    assert len(sleeps) == 1

    # ReadTimeout preserves default retry contract, and opts out when retry_read_timeouts=False.
    await request_retry.wait_for_provider_retry(read_timeout, attempt=1, limit=5)
    assert len(sleeps) == 2
    with pytest.raises(httpx.ReadTimeout):
        await request_retry.wait_for_provider_retry(
            read_timeout, attempt=1, limit=5, retry_read_timeouts=False
        )
    assert len(sleeps) == 2

    # ConnectTimeout and transient 502 remain retryable.
    for err in (
        httpx.ConnectTimeout("connect timed out"),
        Transient502Error("download attachment: upstream 502"),
    ):
        await request_retry.wait_for_provider_retry(err, attempt=1, limit=5)
    assert len(sleeps) == 4
