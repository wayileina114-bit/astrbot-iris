"""Schedule memory consolidation in the original host's conversation domains."""

import asyncio
import json
import math
import time
from collections.abc import Mapping
from contextlib import suppress
from copy import deepcopy

from sqlalchemy import text

from astrbot import logger
from astrbot.core.exceptions import ProviderNotFoundError
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.sources.request_retry import (
    _is_retryable_provider_request_error,
)

from .authority import _scope_from_domain
from .consolidation import _is_timeout_error, pending_capture_minimum
from .settings import capability_enabled, configured_flag, memory_scope_enabled

try:
    from astrbot.core.provider.rate_limit_registry import (
        get_rate_limit_registry,
        is_rate_limit_exception,
        is_rate_limit_text,
    )
except ImportError:

    class _NoopRateLimitRegistry:
        def mark_rate_limited(
            self, provider_id, cooldown_s=None, retry_after_s=None, exc=None
        ) -> float:
            return 0.0

        def is_cooling_down(self, provider_id) -> bool:
            return False

        def cooldown_remaining(self, provider_id) -> float:
            return 0.0

        def cooldown_until(self, provider_id) -> float:
            return 0.0

        def earliest_ready_provider(self, provider_ids):
            return provider_ids[0] if provider_ids else None

        def clear(self, provider_id=None) -> None:
            return None

    _NOOP_RATE_LIMIT_REGISTRY = _NoopRateLimitRegistry()

    def get_rate_limit_registry():
        return _NOOP_RATE_LIMIT_REGISTRY

    def is_rate_limit_text(text) -> bool:
        if not isinstance(text, str) or not text:
            return False
        lower = text.lower()
        return (
            "429" in lower
            or "rate limit" in lower
            or "rate_limit" in lower
            or "ratelimit" in lower
            or "resource_exhausted" in lower
            or "resourceexhausted" in lower
            or "too many requests" in lower
            or "quota exceeded" in lower
        )

    def is_rate_limit_exception(exc) -> bool:
        if exc is None:
            return False
        seen = set()
        current = exc
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            for attr in ("status_code", "status", "code"):
                if getattr(current, attr, None) == 429:
                    return True
            response = getattr(current, "response", None)
            if response is not None and getattr(response, "status_code", None) == 429:
                return True
            name = type(current).__name__.lower()
            message = str(current).lower()
            if (
                "ratelimit" in name
                or "resourceexhausted" in name
                or is_rate_limit_text(message)
            ):
                return True
            current = getattr(current, "__cause__", None) or getattr(
                current, "__context__", None
            )
        return False


class _RateLimitResponseError(RuntimeError):
    """Raised when a fallback provider returns LLMResponse(role='err') with 429."""

    status_code = 429


_UNKNOWN_PROVIDER_RATE_LIMIT_COOLDOWN_S = 30.0


def _is_rate_limit_result(result: Mapping | None) -> bool:
    """Return True when a consolidation/diary outcome represents a provider 429."""
    if not isinstance(result, Mapping):
        return False
    if result.get("state") == "rate_limited" or result.get("rate_limited"):
        return True
    tokens = [str(result.get("error_type") or "")]
    errors = result.get("errors")
    if isinstance(errors, (list, tuple)):
        tokens.extend(str(item) for item in errors)
    for token in tokens:
        lower = token.lower()
        if (
            "ratelimit" in lower
            or "rate_limit" in lower
            or "rate limit" in lower
            or "resourceexhausted" in lower
            or "resource_exhausted" in lower
            or "429" in lower
        ):
            return True
    return False


def build_domain_event(context, domain: str) -> AstrMessageEvent:
    """Rebuild the scoped event used for internal consolidation.

    Args:
        context: The original host context and companion authority.
        domain: Canonical key obtained from the host consolidation backlog.

    Returns:
        A synthetic event bound to the same account, persona and window.

    Raises:
        ValueError: The domain is malformed or cannot round-trip through authority.
    """
    if not isinstance(domain, str):
        raise ValueError("Consolidation domain must be a string")
    parts = json.loads(domain)
    if (
        not isinstance(parts, list)
        or len(parts) != 6
        or any(not isinstance(part, str) or not part.strip() for part in parts)
    ):
        raise ValueError("Invalid consolidation domain")
    family, instance, bot_id, persona_id, message_type, target_id = parts
    kind = MessageType(message_type)
    if kind not in {MessageType.FRIEND_MESSAGE, MessageType.GROUP_MESSAGE}:
        raise ValueError("Invalid consolidation message type")

    message = AstrBotMessage()
    message.type = kind
    message.self_id = bot_id
    message.group_id = target_id if kind == MessageType.GROUP_MESSAGE else ""
    message.sender = MessageMember(user_id=target_id, nickname="")
    message.session_id = target_id
    message.message_id = ""
    message.message_str = ""
    message.message = []
    message.raw_message = None
    event = AstrMessageEvent(
        "",
        message,
        PlatformMetadata(name=family, description="", id=instance),
        session_id=target_id,
    )
    event.set_extra("_trace_persona_id", persona_id)
    if context.companion.domain(event) != domain:
        raise ValueError("Consolidation event does not match its domain")
    from .diary import bind_diary_domain_event

    bind_diary_domain_event(event, domain)
    return event


class HostConsolidationSchedule:
    """Own the background review task and independent cooldowns per domain."""

    def __init__(
        self, context, *, clock=time.time, poll_interval_seconds=60.0, llm_call=None
    ):
        self.context = context
        self._clock = clock
        self._poll_interval = max(1.0, float(poll_interval_seconds))
        self._llm_call = llm_call
        self._closed = False
        self._active = False
        self._task: asyncio.Task | None = None
        self._wakeup = asyncio.Event()
        self._run_lock = asyncio.Lock()
        self._domain_state: dict[str, dict] = {}
        self._idle_scan: tuple[tuple, float] | None = None
        self._dirty = True

    @property
    def active(self) -> bool:
        return self._active and not self._closed

    def _summary_config(self) -> dict:
        configuration = getattr(self.context, "companion_configuration", None) or {}
        memory = (
            configuration.get("memory", {})
            if isinstance(configuration, Mapping)
            else {}
        )
        if not isinstance(memory, Mapping):
            memory = {}
        summary = memory.get("memory_summary", {})
        try:
            enabled = capability_enabled(configuration, "memory") and configured_flag(
                memory, "memory_summary", "enabled", False
            )
        except ValueError:
            enabled = False
        if not isinstance(summary, Mapping):
            summary = {}
        limits = {
            "min_events": (20, 1, None),
            "trigger_event_count": (20, 1, None),
            "trigger_interval_minutes": (60.0, 1.0, None),
            "max_events_per_summary": (40, 1, 50),
            "max_input_chars": (6000, 500, 20000),
            "provider_timeout_seconds": (180.0, 5.0, None),
            "transient_retry_cooldown_minutes": (10.0, 0.0, None),
            "non_transient_retry_cooldown_minutes": (30.0, 0.0, None),
            "max_concurrent_calls": (1, 1, None),
        }
        result = {"enabled": enabled}
        for key, (default, minimum, maximum) in limits.items():
            value = summary.get(key, default)
            try:
                parsed = default if isinstance(value, bool) else type(default)(value)
            except (TypeError, ValueError, OverflowError):
                parsed = default
            if isinstance(parsed, float) and not math.isfinite(parsed):
                parsed = default
            parsed = max(parsed, minimum)
            result[key] = min(parsed, maximum) if maximum is not None else parsed
        return result

    async def initialize(self) -> None:
        """Start the host-owned background task once.

        Raises:
            ValueError: This schedule has already been closed.
        """
        if self._closed:
            raise ValueError("Companion consolidation schedule is closed")
        if self.active:
            return
        self._active = True
        self._task = asyncio.create_task(
            self._loop(), name="companion-consolidation-schedule"
        )

    async def close(self) -> None:
        """Cancel the background task and wait for its in-flight work to unwind."""
        self._closed = True
        self._active = False
        self._wakeup.set()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def notify_activity(self, domain: str | None = None) -> None:
        """Coalesce activity hints into one background backlog check.

        Args:
            domain: Optional originating domain. A wake checks the full backlog.
        """
        if not self._closed:
            self._idle_scan = None
            self._dirty = True
            self._wakeup.set()

    async def _database_fingerprint(self) -> tuple[int, int, int] | None:
        """Return cheap row-change markers, or None when the database is unavailable."""
        companion = getattr(self.context, "companion", None)
        try:
            authority = getattr(companion, "authority", companion)
            async with authority.database.get_db() as session:
                # The authority triggers cover reviews, revocations and source
                # changes, but deliberately exclude the append-only input journal.
                # A group observation simply settles an unsubmitted acceptance.
                # Only ignore that exact transition. A completed predecessor,
                # missing history or any other kind must invalidate the scan.
                # Bound the tail walk so a burst cannot turn every idle tick
                # into an unbounded JSON scan. Both stamps remain mandatory.
                result = await session.execute(
                    text("""
                        WITH tip AS (
                            SELECT COALESCE(MAX(rowid), 0) AS last_id
                            FROM companion_revisions
                        )
                        SELECT COALESCE((
                            SELECT MAX(r.rowid) FROM companion_revisions AS r
                            WHERE r.rowid > tip.last_id - 64
                            AND CASE
                                WHEN r.kind = 'accepted_input' AND r.revision > 1
                                AND json_extract(r.payload, '$.state') = 'observed'
                                AND json_extract(r.payload, '$.admission_kind') = 'group'
                                AND json_extract(r.payload, '$.transport_state') = 'not_submitted'
                                AND EXISTS (
                                    SELECT 1 FROM companion_revisions AS prev
                                    WHERE prev.domain = r.domain AND prev.kind = r.kind
                                    AND prev.entry_id = r.entry_id
                                    AND prev.revision = r.revision - 1
                                    AND json_extract(prev.payload, '$.state') = 'accepted'
                                    AND json_extract(prev.payload, '$.admission_kind') = 'group'
                                ) THEN 0 ELSE 1 END
                        ), tip.last_id),
                        (SELECT version FROM _companion_authority_stamp WHERE id = 1),
                        (SELECT version FROM _companion_scope_stamp WHERE scope = '__all__')
                        FROM tip
                    """)
                )
                revision, authority_version, source_version = result.one()
                if authority_version is None or source_version is None:
                    return None
                return revision, authority_version, source_version
        except Exception as exc:
            logger.debug(
                "Companion backlog fingerprint unavailable (%s)", type(exc).__name__
            )
            return None

    def _domain_has_active_runner(self, domain: str) -> bool:
        sources = getattr(self.context, "sources", None)
        scope_fn = getattr(sources, "_scope", None)
        if not callable(scope_fn):
            return False
        target_scope = _scope_from_domain(domain)
        if target_scope is None:
            return False
        try:
            from astrbot.core.pipeline.process_stage.follow_up import (
                _ACTIVE_AGENT_RUNNERS,
            )
        except Exception:
            return False
        for runner in list(_ACTIVE_AGENT_RUNNERS.values()):
            event = getattr(
                getattr(getattr(runner, "run_context", None), "context", None),
                "event",
                None,
            )
            if event is None:
                continue
            try:
                if scope_fn(event) == target_scope:
                    return True
            except Exception:
                continue
        return False

    async def _resolve_domain_provider_ids(self, event) -> list[str]:
        consolidator = getattr(getattr(self.context, "companion", None), "consolidator", None)
        resolver = getattr(consolidator, "_resolve_provider_ids", None)
        if not callable(resolver):
            return []
        try:
            resolved = await resolver(event)
        except Exception:
            return []
        if not isinstance(resolved, (list, tuple)):
            return []
        return [str(pid) for pid in resolved if isinstance(pid, str) and pid]

    def _build_fallback_llm_call(
        self, event, provider_ids: list[str], cfg: dict, registry
    ):
        llm_generate = getattr(self.context, "llm_generate", None)
        if not callable(llm_generate):
            return None
        ready_ids = [pid for pid in provider_ids if not registry.is_cooling_down(pid)]
        if not ready_ids:
            return None

        async def _call(system_prompt: str, user_prompt: str) -> str:
            last_exc = None
            for pid in ready_ids:
                if registry.is_cooling_down(pid):
                    continue
                try:
                    response = await llm_generate(
                        chat_provider_id=pid,
                        umo=event.unified_msg_origin,
                        contexts=[],
                        system_prompt=system_prompt,
                        prompt=user_prompt,
                        stream=False,
                        request_max_retries=1,
                        request_timeout=cfg["provider_timeout_seconds"],
                    )
                    if getattr(response, "role", None) == "err":
                        err_text = str(getattr(response, "completion_text", "") or "")
                        finish_reason = str(
                            getattr(response, "finish_reason", "") or ""
                        ).lower()
                        if finish_reason == "rate_limited" or is_rate_limit_text(
                            err_text
                        ):
                            err = _RateLimitResponseError(
                                err_text or f"Provider {pid} returned 429"
                            )
                            registry.mark_rate_limited(pid, exc=err)
                            last_exc = err
                            continue
                        raise RuntimeError(
                            err_text or f"Fallback provider {pid} returned error response"
                        )
                    return getattr(response, "completion_text", "") or ""
                except Exception as exc:
                    last_exc = exc
                    if is_rate_limit_exception(exc):
                        registry.mark_rate_limited(pid, exc=exc)
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("All fallback consolidation providers are cooling down")

        return _call

    @staticmethod
    def _min_cooldown_remaining(provider_ids: list[str], registry) -> float:
        remaining = [
            float(registry.cooldown_remaining(pid))
            for pid in provider_ids
            if registry.is_cooling_down(pid)
        ]
        return min(remaining) if remaining else 0.0

    def _domain_due_at(self, entry: dict, cfg: dict) -> float:
        """Compute the earliest eligible time under unchanged backlog and settings.

        Args:
            entry: One domain's live pending summary.
            cfg: Current scheduling thresholds.

        Returns:
            The absolute deadline, or infinity when only new activity can qualify.
        """
        state = self._domain_state.get(entry["domain"], {})
        deadline = state.get("cooldown_until") or 0.0
        pending = entry["pending"]
        if pending >= cfg["trigger_event_count"]:
            return deadline
        interval = cfg["trigger_interval_minutes"] * 60
        last_success_at = state.get("last_success_at")
        if last_success_at is not None:
            deadline = max(deadline, last_success_at + interval)
        if pending < cfg["min_events"]:
            if pending <= 0 or entry["oldest_at"] is None:
                return math.inf
            deadline = max(deadline, entry["oldest_at"] + interval)
        return deadline

    async def _due_domains(
        self, cfg: dict, domains: set[str] | None, force: bool
    ) -> tuple[list[str], float]:
        """Skip only scans known to have no eligible domains yet.

        Args:
            cfg: Current scheduling thresholds.
            domains: Optional filter for a manual run.
            force: Whether to bypass all scheduling gates.

        Returns:
            Freshly eligible domains and the tick time for independent diary checks.
        """
        key = None
        if domains is None and not force:
            # Clear before either await so an intervening notification wins.
            self._dirty = False
            fingerprint = await self._database_fingerprint()
            if fingerprint is not None:
                key = (
                    fingerprint,
                    pending_capture_minimum(self.context.companion_configuration),
                    cfg["min_events"],
                    cfg["trigger_event_count"],
                    cfg["trigger_interval_minutes"],
                )
                if self._idle_scan is not None and self._idle_scan[0] == key:
                    now = self._clock()
                    if now < self._idle_scan[1]:
                        return [], now

        self._idle_scan = None
        pending = await self.context.companion.consolidator.pending_summary()
        now = self._clock()
        next_due = math.inf
        due = []
        for entry in pending:
            domain = entry["domain"]
            if domains is not None and domain not in domains:
                continue
            if force:
                due.append(domain)
                continue
            deadline = self._domain_due_at(entry, cfg)
            next_due = min(next_due, deadline)
            if deadline <= now and not self._domain_has_active_runner(domain):
                due.append(domain)
        # A busy runner can disappear before the next tick, without a DB write.
        if key is not None and not self._dirty and now < next_due:
            self._idle_scan = (key, next_due)
        return due, now

    async def run_once(
        self,
        *,
        domains: set[str] | None = None,
        force: bool = False,
        max_batches_per_domain: int = 1,
    ) -> list[dict]:
        """Check the backlog and run eligible domains within one serialized tick.

        Args:
            domains: Optional filter of canonical companion domains.
            force: Bypass scheduling switches, thresholds and cooldowns for this tick.
            max_batches_per_domain: Maximum batches to attempt in each eligible domain.

        Returns:
            An outcome for every domain with an attempted batch.
        """
        async with self._run_lock:
            cfg = self._summary_config()
            if (
                self._closed
                or max_batches_per_domain < 1
                or (not force and not cfg["enabled"])
            ):
                return []
            companion = self.context.companion
            due, now = await self._due_domains(cfg, domains, force)
            outcomes = []
            attempted_domains = set(due)
            concurrency = cfg["max_concurrent_calls"]
            for offset in range(0, len(due), concurrency):
                if self._closed:
                    break
                batch = await asyncio.gather(
                    *(
                        self._run_domain(domain, cfg, max_batches_per_domain)
                        for domain in due[offset : offset + concurrency]
                    )
                )
                outcomes.extend(outcome for outcome in batch if outcome is not None)
            if not self._closed:
                diary_unattempted_domains = {
                    outcome["domain"]
                    for outcome in outcomes
                    if outcome.get("state") == "empty"
                    and not any(
                        batch_result.get("diary") or batch_result.get("diary_skipped")
                        for batch_result in outcome.get("batches", ())
                    )
                }
                owner_domains = await companion.journal.find_owner_diary_domains()
                diary_due = [
                    domain
                    for domain in owner_domains
                    if (
                        domain not in attempted_domains
                        or domain in diary_unattempted_domains
                    )
                    and (domains is None or domain in domains)
                    and (force or self._is_diary_due(domain, now))
                ]
                for offset in range(0, len(diary_due), concurrency):
                    if self._closed:
                        break
                    diary_batch = await asyncio.gather(
                        *(
                            self._run_missing_diary(domain, cfg, now=now)
                            for domain in diary_due[offset : offset + concurrency]
                        )
                    )
                    outcomes.extend(
                        outcome for outcome in diary_batch if outcome is not None
                    )
            if outcomes:
                self._idle_scan = None
            return outcomes

    @staticmethod
    def _backoff_cooldown_minutes(base_minutes: float, consecutive_failures: int) -> float:
        """Apply bounded exponential backoff so stuck or quota-exhausted domains do not spin."""
        base = float(base_minutes)
        if base <= 0:
            return 0.0
        exponent = min(max(int(consecutive_failures) - 1, 0), 4)
        return min(base * (2**exponent), 240.0)

    def _is_diary_due(self, domain: str, now: float) -> bool:
        state = self._domain_state.get(domain, {})
        if (state.get("cooldown_until") or 0) > now:
            return False
        return (state.get("diary_cooldown_until") or 0) <= now

    async def _run_missing_diary(
        self, domain: str, cfg: dict, *, now: float
    ) -> dict | None:
        companion = self.context.companion
        configuration = getattr(self.context, "companion_configuration", None) or {}
        try:
            event = build_domain_event(self.context, domain)
            async with companion.database.get_db() as session:
                allowed = await memory_scope_enabled(
                    session, event, configuration.get("memory", {}), "capture"
                ) and await memory_scope_enabled(
                    session, event, configuration.get("memory", {}), "recall"
                )
        except Exception as exc:
            logger.warning(
                "Companion diary scope check failed (%s)", type(exc).__name__
            )
            return None
        if self._closed or not allowed:
            return None

        registry = get_rate_limit_registry()
        provider_ids = (
            await self._resolve_domain_provider_ids(event)
            if self._llm_call is None
            else []
        )
        state = self._domain_state.setdefault(
            domain,
            {
                "last_success_at": None,
                "last_attempt_at": None,
                "cooldown_until": None,
                "diary_cooldown_until": None,
                "consecutive_failures": 0,
                "last_result": None,
            },
        )
        if provider_ids and all(registry.is_cooling_down(pid) for pid in provider_ids):
            wait_s = self._min_cooldown_remaining(provider_ids, registry)
            result = {"state": "rate_limited", "cooldown_remaining_s": wait_s}
            state["last_attempt_at"] = now
            state["last_result"] = deepcopy(result)
            state["diary_cooldown_until"] = now + wait_s
            return {"domain": domain, "batches": [result], "state": "rate_limited"}

        transient = False
        rate_limited = False
        rate_limit_exc: BaseException | None = None
        effective_llm_call = self._llm_call
        if (
            effective_llm_call is None
            and provider_ids
            and registry.is_cooling_down(provider_ids[0])
        ):
            effective_llm_call = self._build_fallback_llm_call(
                event, provider_ids, cfg, registry
            )
        try:
            result = await asyncio.wait_for(
                companion.consolidator.write_missing_diary(
                    event,
                    now=now,
                    llm_call=effective_llm_call,
                    provider_timeout=cfg["provider_timeout_seconds"],
                ),
                timeout=cfg["provider_timeout_seconds"],
            )
            rate_limited = _is_rate_limit_result(result)
        except ProviderNotFoundError:
            result = {"state": "provider_unavailable"}
        except Exception as exc:
            if _is_timeout_error(exc):
                result = {"state": "timeout"}
                transient = True
            elif is_rate_limit_exception(exc):
                result = {
                    "state": "rate_limited",
                    "error_type": type(exc).__name__,
                }
                transient = True
                rate_limited = True
                rate_limit_exc = exc
            else:
                result = {"state": "error", "error_type": type(exc).__name__}
                transient = _is_retryable_provider_request_error(
                    exc, retry_rate_limits=True
                )
        outcome = result["state"]
        if outcome == "empty":
            return None
        finished_at = self._clock()
        state["last_attempt_at"] = now
        state["last_result"] = deepcopy(result)
        if outcome == "completed":
            state["consecutive_failures"] = 0
            state["diary_cooldown_until"] = None
            state["last_success_at"] = finished_at
            logger.info("Companion diary written for %s", result.get("day"))
        elif outcome == "skipped":
            state["diary_cooldown_until"] = (
                finished_at + cfg["non_transient_retry_cooldown_minutes"] * 60
            )
            logger.info(
                "Companion diary skipped for %s (thin material)", result.get("day")
            )
        elif rate_limited:
            failed_pid = result.get("provider_id")
            if isinstance(failed_pid, str) and failed_pid:
                registry.mark_rate_limited(failed_pid, exc=rate_limit_exc)
            elif provider_ids:
                for pid in provider_ids:
                    if not registry.is_cooling_down(pid):
                        registry.mark_rate_limited(pid, exc=rate_limit_exc)
                        break
            if provider_ids and all(
                registry.is_cooling_down(pid) for pid in provider_ids
            ):
                wait_s = self._min_cooldown_remaining(provider_ids, registry)
                state["diary_cooldown_until"] = finished_at + wait_s
                logger.warning(
                    "Companion diary backfill rate-limited on all providers; aligned cooldown %.1fs",
                    wait_s,
                )
            elif not provider_ids:
                state["diary_cooldown_until"] = (
                    finished_at + _UNKNOWN_PROVIDER_RATE_LIMIT_COOLDOWN_S
                )
                logger.warning(
                    "Companion diary backfill hit 429 with unknown provider list; applying %.1fs guard cooldown",
                    _UNKNOWN_PROVIDER_RATE_LIMIT_COOLDOWN_S,
                )
            else:
                state["diary_cooldown_until"] = None
                logger.warning(
                    "Companion diary backfill hit single-provider 429; keeping domain failures=%d for fallback",
                    state["consecutive_failures"],
                )
        else:
            cooldown_key = (
                "transient_retry_cooldown_minutes"
                if transient
                else "non_transient_retry_cooldown_minutes"
            )
            state["consecutive_failures"] += 1
            cooldown_minutes = self._backoff_cooldown_minutes(
                cfg[cooldown_key], state["consecutive_failures"]
            )
            state["diary_cooldown_until"] = finished_at + cooldown_minutes * 60
            logger.warning(
                "Companion diary backfill ended with %s; retry cooldown %.1f minutes (failures=%d)",
                outcome,
                cooldown_minutes,
                state["consecutive_failures"],
            )
        return {"domain": domain, "batches": [result], "state": outcome}

    async def _run_domain(
        self, domain: str, cfg: dict, max_batches: int
    ) -> dict | None:
        companion = self.context.companion
        configuration = getattr(self.context, "companion_configuration", None) or {}
        try:
            event = build_domain_event(self.context, domain)
            async with companion.database.get_db() as session:
                allowed = await memory_scope_enabled(
                    session, event, configuration.get("memory", {}), "capture"
                ) and await memory_scope_enabled(
                    session, event, configuration.get("memory", {}), "recall"
                )
        except Exception as exc:
            logger.warning(
                "Companion consolidation scope check failed (%s)", type(exc).__name__
            )
            return None
        if self._closed or not allowed:
            return None

        registry = get_rate_limit_registry()
        provider_ids = (
            await self._resolve_domain_provider_ids(event)
            if self._llm_call is None
            else []
        )
        state = self._domain_state.setdefault(
            domain,
            {
                "last_success_at": None,
                "last_attempt_at": None,
                "cooldown_until": None,
                "consecutive_failures": 0,
                "last_result": None,
            },
        )
        batches = []
        for _ in range(max_batches):
            if self._closed:
                break
            now = self._clock()
            state["last_attempt_at"] = now
            if provider_ids and all(
                registry.is_cooling_down(pid) for pid in provider_ids
            ):
                wait_s = self._min_cooldown_remaining(provider_ids, registry)
                result = {
                    "state": "rate_limited",
                    "reviewed_count": 0,
                    "cooldown_remaining_s": wait_s,
                }
                batches.append(result)
                state["last_result"] = deepcopy(result)
                state["cooldown_until"] = now + wait_s
                break
            transient = False
            rate_limited = False
            rate_limit_exc: BaseException | None = None
            tried_fallback = False
            effective_llm_call = self._llm_call
            if (
                effective_llm_call is None
                and provider_ids
                and registry.is_cooling_down(provider_ids[0])
            ):
                effective_llm_call = self._build_fallback_llm_call(
                    event, provider_ids, cfg, registry
                )
                tried_fallback = effective_llm_call is not None
            try:
                result = await asyncio.wait_for(
                    companion.consolidator.consolidate(
                        event,
                        batch_size=cfg["max_events_per_summary"],
                        max_chars=cfg["max_input_chars"],
                        # Review the newest unreviewed turns first: recent exchanges
                        # carry the durable facts worth remembering, while a long
                        # backlog of old small talk would otherwise starve them.
                        order="newest",
                        all_speakers=True,
                        update_dossier=True,
                        now=now,
                        llm_call=effective_llm_call,
                        provider_timeout=cfg["provider_timeout_seconds"],
                    ),
                    timeout=cfg["provider_timeout_seconds"],
                )
                transient = result.get("retryable", False)
                rate_limited = _is_rate_limit_result(result)
            except ProviderNotFoundError:
                result = {"state": "provider_unavailable", "reviewed_count": 0}
            except Exception as exc:
                if _is_timeout_error(exc):
                    result = {"state": "timeout", "reviewed_count": 0}
                    transient = True
                elif is_rate_limit_exception(exc):
                    result = {
                        "state": "rate_limited",
                        "error_type": type(exc).__name__,
                        "reviewed_count": 0,
                    }
                    transient = True
                    rate_limited = True
                    rate_limit_exc = exc
                else:
                    result = {
                        "state": "error",
                        "error_type": type(exc).__name__,
                        "reviewed_count": 0,
                    }
                    transient = _is_retryable_provider_request_error(
                        exc, retry_rate_limits=True
                    )
            if rate_limited:
                failed_pid = result.get("provider_id")
                if isinstance(failed_pid, str) and failed_pid:
                    registry.mark_rate_limited(failed_pid, exc=rate_limit_exc)
                elif provider_ids:
                    for pid in provider_ids:
                        if not registry.is_cooling_down(pid):
                            registry.mark_rate_limited(pid, exc=rate_limit_exc)
                            break
                if (
                    self._llm_call is None
                    and not tried_fallback
                    and provider_ids
                    and any(not registry.is_cooling_down(pid) for pid in provider_ids)
                ):
                    fallback_call = self._build_fallback_llm_call(
                        event, provider_ids, cfg, registry
                    )
                    if fallback_call is not None:
                        tried_fallback = True
                        rate_limited = False
                        rate_limit_exc = None
                        transient = False
                        try:
                            result = await asyncio.wait_for(
                                companion.consolidator.consolidate(
                                    event,
                                    batch_size=cfg["max_events_per_summary"],
                                    max_chars=cfg["max_input_chars"],
                                    order="newest",
                                    all_speakers=True,
                                    update_dossier=True,
                                    now=self._clock(),
                                    llm_call=fallback_call,
                                    provider_timeout=cfg["provider_timeout_seconds"],
                                ),
                                timeout=cfg["provider_timeout_seconds"],
                            )
                            transient = result.get("retryable", False)
                            rate_limited = _is_rate_limit_result(result)
                        except ProviderNotFoundError:
                            result = {
                                "state": "provider_unavailable",
                                "reviewed_count": 0,
                            }
                        except Exception as exc:
                            if _is_timeout_error(exc):
                                result = {"state": "timeout", "reviewed_count": 0}
                                transient = True
                            elif is_rate_limit_exception(exc):
                                result = {
                                    "state": "rate_limited",
                                    "error_type": type(exc).__name__,
                                    "reviewed_count": 0,
                                }
                                transient = True
                                rate_limited = True
                                rate_limit_exc = exc
                            else:
                                result = {
                                    "state": "error",
                                    "error_type": type(exc).__name__,
                                    "reviewed_count": 0,
                                }
                                transient = _is_retryable_provider_request_error(
                                    exc, retry_rate_limits=True
                                )
            batches.append(result)
            state["last_result"] = deepcopy(result)
            finished_at = self._clock()
            outcome = result["state"]
            zero_progress = (
                outcome == "completed"
                and int(result.get("batch_size") or 0) > 0
                and int(result.get("reviewed_count") or 0) == 0
            )
            if outcome in {"completed", "empty"} and not zero_progress:
                if outcome == "completed":
                    state["consecutive_failures"] = 0
                state["cooldown_until"] = None
                if result.get("diary_skipped"):
                    state["diary_cooldown_until"] = (
                        finished_at + cfg["non_transient_retry_cooldown_minutes"] * 60
                    )
                elif result.get("diary"):
                    state["diary_cooldown_until"] = None
                if outcome == "empty":
                    break
                state["last_success_at"] = finished_at
                logger.info(
                    "Companion consolidation committed %s new review marker(s)",
                    result.get("reviewed_count", 0),
                )
            elif rate_limited:
                if provider_ids and all(
                    registry.is_cooling_down(pid) for pid in provider_ids
                ):
                    wait_s = self._min_cooldown_remaining(provider_ids, registry)
                    state["cooldown_until"] = finished_at + wait_s
                    logger.warning(
                        "Companion consolidation rate-limited on all providers; aligned cooldown %.1fs",
                        wait_s,
                    )
                elif not provider_ids:
                    state["cooldown_until"] = (
                        finished_at + _UNKNOWN_PROVIDER_RATE_LIMIT_COOLDOWN_S
                    )
                    logger.warning(
                        "Companion consolidation hit 429 with unknown provider list; applying %.1fs guard cooldown",
                        _UNKNOWN_PROVIDER_RATE_LIMIT_COOLDOWN_S,
                    )
                else:
                    state["cooldown_until"] = None
                    logger.warning(
                        "Companion consolidation hit provider 429; keeping domain failures=%d",
                        state["consecutive_failures"],
                    )
                break
            else:
                effective_outcome = "no_progress" if zero_progress else outcome
                cooldown_key = (
                    "transient_retry_cooldown_minutes"
                    if transient and not zero_progress
                    else "non_transient_retry_cooldown_minutes"
                )
                state["consecutive_failures"] += 1
                cooldown_minutes = self._backoff_cooldown_minutes(
                    cfg[cooldown_key], state["consecutive_failures"]
                )
                state["cooldown_until"] = finished_at + cooldown_minutes * 60
                logger.warning(
                    "Companion consolidation ended with %s; retry cooldown %.1f minutes (failures=%d)",
                    effective_outcome,
                    cooldown_minutes,
                    state["consecutive_failures"],
                )
                break
        final_state = (
            "no_progress"
            if batches
            and batches[-1]["state"] == "completed"
            and int(batches[-1].get("batch_size") or 0) > 0
            and int(batches[-1].get("reviewed_count") or 0) == 0
            else batches[-1]["state"]
        )
        return {"domain": domain, "batches": batches, "state": final_state}

    async def _loop(self) -> None:
        while not self._closed:
            with suppress(asyncio.TimeoutError, TimeoutError):
                await asyncio.wait_for(self._wakeup.wait(), timeout=self._poll_interval)
            self._wakeup.clear()
            try:
                await self.run_once()
            except Exception as exc:
                logger.warning(
                    "Companion consolidation tick failed (%s)", type(exc).__name__
                )

    def status(self) -> dict:
        """Return a detached snapshot of live settings and per-domain outcomes."""
        return {
            "active": self.active,
            "enabled": self._summary_config()["enabled"],
            "domains": deepcopy(self._domain_state),
        }
