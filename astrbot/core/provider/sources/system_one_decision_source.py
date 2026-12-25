from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

from astrbot import logger
from astrbot.core.utils.network_utils import log_connection_failure
from astrbot.core.utils.turn_timing import get_turn_timing

from ..entities import (
    DecisionAnswer,
    DecisionBooleanAnswer,
    DecisionChoiceAnswer,
    DecisionChoiceQuestion,
    DecisionError,
    DecisionQuestion,
    DecisionScoreAnswer,
    DecisionScoreQuestion,
    DecisionState,
    ProviderType,
)
from ..provider import DecisionProvider
from ..register import register_provider_adapter
from .request_retry import retry_provider_request

_DEFAULT_TOTAL_TIMEOUT = 5.0
_DEFAULT_MAX_CONCURRENCY = 4
_RESPONSE_SUMMARY_CHARS = 500


def _summarize_response(value: Any) -> str:
    summary = json.dumps(value, ensure_ascii=False, default=str)
    if len(summary) <= _RESPONSE_SUMMARY_CHARS:
        return summary
    return f"{summary[: _RESPONSE_SUMMARY_CHARS - 3]}..."


@register_provider_adapter(
    "system_one_decision",
    "System One / Jev decision provider",
    provider_type=ProviderType.DECISION,
)
class SystemOneDecisionProvider(DecisionProvider):
    """System One compatible provider for structured decisions."""

    def __init__(
        self,
        provider_config: dict,
        provider_settings: dict,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(provider_config, provider_settings)
        raw_base_url = str(provider_config.get("api_base") or "").strip()
        exact_endpoint = raw_base_url.endswith("/")
        base_url = raw_base_url.rstrip("/")
        if not base_url:
            raise ValueError("System One decision provider requires api_base")
        self.base_url = (
            base_url
            if exact_endpoint or base_url.endswith("/systemone")
            else f"{base_url}/systemone"
        )
        self.model = str(provider_config.get("model") or "jev-latest")
        self.api_key = provider_config.get("key", "")
        if not isinstance(self.api_key, str):
            raise ValueError("System One API key must be a string")
        headers = dict(self.request_headers)
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        self.proxy = str(provider_config.get("proxy") or "").strip() or None
        self.timeout = float(provider_config.get("timeout", 2))
        self.total_timeout = float(
            provider_config.get("total_timeout", _DEFAULT_TOTAL_TIMEOUT)
        )
        if self.total_timeout <= 0:
            raise ValueError("total_timeout must be greater than 0")
        self.max_concurrency = int(
            provider_config.get("max_concurrency", _DEFAULT_MAX_CONCURRENCY)
        )
        if self.max_concurrency <= 0:
            raise ValueError("max_concurrency must be greater than 0")
        self.request_semaphore = asyncio.Semaphore(self.max_concurrency)
        self.client = httpx.AsyncClient(
            timeout=self.timeout,
            proxy=self.proxy,
            transport=transport,
            headers=headers,
        )
        self.set_model(self.model)

    async def ask(
        self,
        questions: Mapping[str, DecisionQuestion],
        state: DecisionState | None = None,
        *,
        request_max_retries: int = 0,
        timeout: float | None = None,
        pre_submit_check=None,
    ) -> Mapping[str, DecisionAnswer]:
        """Answer multiple questions through one System One request.

        Args:
            questions: Question heads keyed by caller-defined identifiers.
            state: Context forwarded to the model as the request state.
            request_max_retries: Number of retries after the initial request.
            timeout: Optional caller total timeout cap in seconds.

        Returns:
            Validated answers keyed by the same identifiers as ``questions``.

        Raises:
            ValueError: A question is empty or its criteria are unusable.
            DecisionError: The request fails or the response violates the
                decision contract.
        """
        if not questions:
            raise ValueError("questions must not be empty")

        timing = get_turn_timing()
        http_attempts = 0
        response_received = False
        valid_business_result = False
        outcome_status = "not_submitted"
        attempt_error: BaseException | None = None

        def _now_ns() -> int:
            if timing is not None:
                try:
                    return timing.now_ns()
                except Exception:
                    pass
            return time.monotonic_ns()

        def _safe_timing(fn) -> None:
            if timing is None or not timing.enabled:
                return
            try:
                fn()
            except Exception:
                pass

        req_start_ns = _now_ns()

        def _record_decision_outcome() -> None:
            _safe_timing(
                lambda: timing.record_counter("decision_http_attempts", http_attempts)
            )
            if http_attempts == 0:
                _safe_timing(lambda: timing.record_counter("decision_not_submitted"))
            if response_received:
                _safe_timing(
                    lambda: timing.record_counter("decision_response_received")
                )
            if valid_business_result:
                _safe_timing(lambda: timing.record_counter("decision_valid_result"))
            if http_attempts == 0:
                hit_path = "not_submitted"
            elif valid_business_result:
                hit_path = "valid_business_result"
            elif response_received:
                hit_path = "response_received_invalid"
            else:
                hit_path = "http_submitted"
            _safe_timing(
                lambda: timing.record_attempt(
                    kind="decision",
                    attempt_no=http_attempts,
                    mode="non_streaming",
                    status=outcome_status,
                    duration_ms=(_now_ns() - req_start_ns) / 1e6,
                    hit_path=hit_path,
                    error=attempt_error,
                )
            )

        effective_total_timeout = self.total_timeout
        if timeout is not None:
            effective_total_timeout = min(self.total_timeout, float(timeout))
            if not math.isfinite(effective_total_timeout) or effective_total_timeout <= 0:
                err = DecisionError(
                    "System One request budget already exhausted before submit",
                    category="timeout",
                    retryable=False,
                    may_have_submitted=False,
                )
                attempt_error = err
                _record_decision_outcome()
                raise err
        deadline_mono = time.monotonic() + effective_total_timeout
        safe_endpoint = urlsplit(self.base_url)._replace(query="", fragment="").geturl()

        payload_questions: dict[str, dict[str, Any]] = {}
        for head, question in questions.items():
            instructions = question.instructions.strip()
            if not instructions:
                raise ValueError(f"question {head} must not be empty")
            if isinstance(question, DecisionChoiceQuestion):
                if len(question.criteria) < 2:
                    raise ValueError(
                        f"question {head} requires at least two criteria entries"
                    )
                payload_questions[head] = {
                    "type": "choice",
                    "instructions": instructions,
                    "criteria": dict(question.criteria),
                }
            elif isinstance(question, DecisionScoreQuestion):
                if (
                    not isinstance(question.criteria, list)
                    or not 2 <= len(question.criteria) <= 10
                    or not all(
                        isinstance(level, str) and level.strip()
                        for level in question.criteria
                    )
                ):
                    raise ValueError(
                        f"question {head} requires 2 to 10 non-empty criteria entries"
                    )
                payload_questions[head] = {
                    "type": "score",
                    "instructions": instructions,
                    "criteria": list(question.criteria),
                }
            else:
                payload_questions[head] = {
                    "type": "noul",
                    "instructions": instructions,
                }

        try:

            async def _post() -> Any:
                nonlocal http_attempts, response_received
                from ..decision import verify_submission

                check_start_ns = _now_ns()
                await verify_submission(pre_submit_check)
                pre_submit_ns = _now_ns()
                _safe_timing(
                    lambda: timing.record_span_duration(
                        "decision_pre_submit_check", check_start_ns, pre_submit_ns
                    )
                )
                remaining = deadline_mono - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("System One deadline reached before post")
                post_kwargs: dict[str, Any] = {
                    "json": {
                        "model": self.model,
                        "state": {} if state is None else state,
                        "questions": payload_questions,
                    }
                }
                if timeout is not None and remaining < self.timeout:
                    post_kwargs["timeout"] = remaining
                http_attempts += 1
                response = await self.client.post(
                    self.base_url,
                    **post_kwargs,
                )
                response_received = True
                response.raise_for_status()
                return response.json()

            async def _request() -> Any:
                slot_wait_start_ns = _now_ns()
                async with self.request_semaphore:
                    slot_acquired_ns = _now_ns()
                    _safe_timing(
                        lambda: timing.record_span_duration(
                            "decision_slot_wait", slot_wait_start_ns, slot_acquired_ns
                        )
                    )
                    if deadline_mono - time.monotonic() <= 0:
                        raise TimeoutError(
                            "System One deadline reached waiting for slot"
                        )
                    return await retry_provider_request(
                        "System One Decision",
                        _post,
                        max_attempts=request_max_retries + 1,
                    )

            try:
                remaining = max(0.0, deadline_mono - time.monotonic())
                if remaining <= 0:
                    raise TimeoutError("System One deadline reached")
                body = await asyncio.wait_for(_request(), timeout=remaining)
            except asyncio.CancelledError as exc:
                outcome_status = "cancelled" if http_attempts > 0 else "not_submitted"
                attempt_error = exc
                raise
            except TimeoutError as exc:
                outcome_status = "timeout" if http_attempts > 0 else "not_submitted"
                attempt_error = exc
                logger.warning(
                    f"[System One Decision] Total request timed out after "
                    f"{effective_total_timeout:g}s"
                )
                raise DecisionError(
                    f"System One total request timed out after {effective_total_timeout:g}s",
                    category="timeout",
                    retryable=True,
                    may_have_submitted=http_attempts > 0,
                ) from exc
            except httpx.TimeoutException as exc:
                outcome_status = "timeout"
                attempt_error = exc
                log_connection_failure("System One Decision", exc, self.proxy)
                may_submit = not isinstance(
                    exc, (httpx.ConnectTimeout, httpx.PoolTimeout)
                )
                raise DecisionError(
                    f"System One attempt timed out after {self.timeout:g}s",
                    category="timeout",
                    retryable=True,
                    may_have_submitted=may_submit,
                ) from exc
            except httpx.HTTPStatusError as exc:
                status_code = int(exc.response.status_code)
                outcome_status = f"http_{status_code}"
                attempt_error = exc
                logger.error(
                    f"[System One Decision] HTTP {status_code} from {safe_endpoint}"
                )
                if status_code in (401, 403):
                    category, retryable = "auth_denied", False
                elif status_code == 429:
                    category, retryable = "rate_limited", False
                elif 500 <= status_code <= 599:
                    category, retryable = "upstream_unavailable", True
                else:
                    category, retryable = "client_rejected", False
                raise DecisionError(
                    f"System One endpoint returned HTTP {status_code}",
                    category=category,
                    status_code=status_code,
                    retryable=retryable,
                    may_have_submitted=True,
                ) from exc
            except httpx.RequestError as exc:
                outcome_status = "transport_error"
                attempt_error = exc
                log_connection_failure("System One Decision", exc, self.proxy)
                raise DecisionError(
                    "System One request failed: unable to connect (check network or proxy)",
                    category="transport_error",
                    retryable=True,
                    may_have_submitted=False,
                ) from exc
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                outcome_status = "contract_violation"
                attempt_error = exc
                logger.error(
                    f"[System One Decision] Invalid JSON or text encoding from "
                    f"{safe_endpoint}: {type(exc).__name__}"
                )
                raise DecisionError(
                    "System One endpoint returned invalid JSON or text encoding",
                    category="contract_violation",
                    retryable=False,
                    may_have_submitted=True,
                ) from exc
            except DecisionError as exc:
                outcome_status = (
                    "not_submitted" if http_attempts == 0 else (exc.category or "error")
                )
                attempt_error = exc
                raise

            raw_answers = body.get("answers") if isinstance(body, Mapping) else None
            if not isinstance(raw_answers, Mapping):
                outcome_status = "contract_violation"
                summary = _summarize_response(body)
                logger.warning(f"[System One Decision] Invalid response: {summary}")
                err = DecisionError(
                    f"System One endpoint returned an invalid response: {summary}",
                    category="contract_violation",
                    retryable=False,
                    may_have_submitted=True,
                )
                attempt_error = err
                raise err

            answers: dict[str, DecisionAnswer] = {}
            for head, question in questions.items():
                raw_answer = raw_answers.get(head)
                if not isinstance(raw_answer, Mapping):
                    outcome_status = "contract_violation"
                    summary = _summarize_response(raw_answers)
                    logger.warning(
                        f"[System One Decision] Missing answer for {head}: {summary}"
                    )
                    err = DecisionError(
                        f"System One endpoint returned no answer for {head}: {summary}",
                        category="contract_violation",
                        retryable=False,
                        may_have_submitted=True,
                    )
                    attempt_error = err
                    raise err

                if isinstance(question, DecisionScoreQuestion):
                    score = raw_answer.get("score")
                    probabilities = raw_answer.get("probabilities")
                    confidence = raw_answer.get("confidence")
                    legend = raw_answer.get("legend")
                    expected_legend = {
                        str(index): level
                        for index, level in enumerate(question.criteria)
                    }
                    valid_score = (
                        isinstance(score, (int, float))
                        and not isinstance(score, bool)
                        and math.isfinite(score)
                        and 0 <= score <= len(question.criteria) - 1
                    )
                    valid_probabilities = isinstance(probabilities, Mapping) and all(
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and math.isfinite(value)
                        and 0 <= value <= 1
                        for value in [confidence, *probabilities.values()]
                    )
                    if not (
                        valid_score
                        and valid_probabilities
                        and isinstance(legend, Mapping)
                        and dict(legend) == expected_legend
                        and set(probabilities) == set(expected_legend)
                        and math.isclose(sum(probabilities.values()), 1.0)
                    ):
                        outcome_status = "contract_violation"
                        summary = _summarize_response(raw_answer)
                        logger.warning(
                            f"[System One Decision] Invalid score answer for {head}: {summary}"
                        )
                        err = DecisionError(
                            f"System One endpoint returned an invalid score answer "
                            f"for {head}: {summary}",
                            category="contract_violation",
                            retryable=False,
                            may_have_submitted=True,
                        )
                        attempt_error = err
                        raise err
                    answers[head] = DecisionScoreAnswer(
                        probabilities={
                            level: float(probability)
                            for level, probability in probabilities.items()
                        },
                        confidence=float(confidence),
                        score=float(score),
                        legend=dict(legend),
                    )
                    continue

                if isinstance(question, DecisionChoiceQuestion):
                    choice = raw_answer.get("choice")
                    probabilities = raw_answer.get("probabilities")
                    confidence = raw_answer.get("confidence")
                    valid_numbers = isinstance(
                        confidence, (int, float)
                    ) and not isinstance(confidence, bool)
                    if isinstance(probabilities, Mapping) and valid_numbers:
                        numbers = [*probabilities.values(), confidence]
                        valid_numbers = all(
                            isinstance(value, (int, float))
                            and not isinstance(value, bool)
                            and math.isfinite(value)
                            and 0 <= value <= 1
                            for value in numbers
                        )
                    if not (
                        isinstance(choice, str)
                        and isinstance(probabilities, Mapping)
                        and valid_numbers
                        and set(probabilities) == set(question.criteria)
                        and choice in question.criteria
                        and math.isclose(sum(probabilities.values()), 1.0)
                        and math.isclose(
                            probabilities[choice], max(probabilities.values())
                        )
                    ):
                        outcome_status = "contract_violation"
                        summary = _summarize_response(raw_answer)
                        logger.warning(
                            f"[System One Decision] Invalid choice answer for "
                            f"{head}: {summary}"
                        )
                        err = DecisionError(
                            f"System One endpoint returned an invalid choice answer "
                            f"for {head}: {summary}",
                            category="contract_violation",
                            retryable=False,
                            may_have_submitted=True,
                        )
                        attempt_error = err
                        raise err
                    answers[head] = DecisionChoiceAnswer(
                        choice=choice,
                        probability=float(probabilities[choice]),
                        probabilities={
                            option_id: float(probability)
                            for option_id, probability in probabilities.items()
                        },
                        confidence=float(confidence),
                    )
                    continue

                probability = raw_answer.get("noul")
                if not (
                    isinstance(probability, (int, float))
                    and not isinstance(probability, bool)
                    and math.isfinite(probability)
                    and 0 <= probability <= 1
                ):
                    outcome_status = "contract_violation"
                    summary = _summarize_response(raw_answer)
                    logger.warning(
                        f"[System One Decision] Invalid boolean answer for "
                        f"{head}: {summary}"
                    )
                    err = DecisionError(
                        f"System One endpoint returned an invalid boolean answer "
                        f"for {head}: {summary}",
                        category="contract_violation",
                        retryable=False,
                        may_have_submitted=True,
                    )
                    attempt_error = err
                    raise err
                answers[head] = DecisionBooleanAnswer(probability=float(probability))

            valid_business_result = True
            outcome_status = "valid_business_result"
            return answers
        finally:
            _record_decision_outcome()

    async def terminate(self) -> None:
        """Close the HTTP client."""
        await self.client.aclose()
