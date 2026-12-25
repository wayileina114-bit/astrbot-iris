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

from .consolidation import _is_timeout_error
from .settings import capability_enabled, configured_flag, memory_scope_enabled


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
        self._empty_scan_fingerprint: tuple[int, int, int] | None = None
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
            self._empty_scan_fingerprint = None
            self._dirty = True
            self._wakeup.set()

    async def _database_fingerprint(self) -> tuple[int, int, int] | None:
        """Return cheap row-change markers, or None when the database is unavailable."""
        companion = getattr(self.context, "companion", None)
        try:
            authority = getattr(companion, "authority", companion)
            async with authority.database.get_db() as session:
                result = await session.execute(
                    text(
                        "SELECT "
                        "(SELECT COALESCE(MAX(rowid), 0) FROM companion_revisions), "
                        "(SELECT COALESCE(MAX(rowid), 0) FROM source_revisions), "
                        "(SELECT COUNT(*) FROM companion_heads)"
                    )
                )
                companion_revision, source_revision, companion_heads = result.one()
                return companion_revision, source_revision, companion_heads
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
                if scope_fn(event) == domain:
                    return True
            except Exception:
                continue
        return False

    def _is_domain_due(self, entry: dict, cfg: dict, now: float) -> bool:
        state = self._domain_state.get(entry["domain"], {})
        if (state.get("cooldown_until") or 0) > now:
            return False
        pending = entry["pending"]
        if pending >= cfg["trigger_event_count"]:
            return True
        interval = cfg["trigger_interval_minutes"] * 60
        last_success_at = state.get("last_success_at")
        if last_success_at is not None and now - last_success_at < interval:
            return False
        oldest_at = entry["oldest_at"]
        return pending >= min(cfg["min_events"], cfg["trigger_event_count"]) or (
            pending > 0 and oldest_at is not None and now - oldest_at >= interval
        )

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
            current_fp = None
            skip_pending = False
            if domains is None:
                empty_fp = self._empty_scan_fingerprint
                can_skip = not force and not self._dirty and empty_fp is not None
                self._dirty = False
                current_fp = await self._database_fingerprint()
                skip_pending = can_skip and not self._dirty and current_fp == empty_fp
            pending = [] if skip_pending else await companion.consolidator.pending_summary()
            if pending:
                self._empty_scan_fingerprint = None
                self._dirty = True
            elif domains is None and not self._dirty:
                self._empty_scan_fingerprint = current_fp
            now = self._clock()
            due = [
                entry["domain"]
                for entry in pending
                if (domains is None or entry["domain"] in domains)
                and (force or self._is_domain_due(entry, cfg, now))
                and (force or not self._domain_has_active_runner(entry["domain"]))
            ]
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
            if attempted_domains:
                self._empty_scan_fingerprint = None
                self._dirty = True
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
                self._empty_scan_fingerprint = None
                self._dirty = True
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

        transient = False
        try:
            result = await asyncio.wait_for(
                companion.consolidator.write_missing_diary(
                    event,
                    now=now,
                    llm_call=self._llm_call,
                        provider_timeout=cfg["provider_timeout_seconds"],
                ),
                timeout=cfg["provider_timeout_seconds"],
            )
        except ProviderNotFoundError:
            result = {"state": "provider_unavailable"}
        except Exception as exc:
            if _is_timeout_error(exc):
                result = {"state": "timeout"}
                transient = True
            else:
                result = {"state": "error", "error_type": type(exc).__name__}
                transient = _is_retryable_provider_request_error(
                    exc, retry_rate_limits=True
                )
        outcome = result["state"]
        if outcome == "empty":
            return None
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
            state["last_attempt_at"] = self._clock()
            transient = False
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
                        now=self._clock(),
                        llm_call=self._llm_call,
                        provider_timeout=cfg["provider_timeout_seconds"],
                    ),
                    timeout=cfg["provider_timeout_seconds"],
                )
                transient = result.get("retryable", False)
            except ProviderNotFoundError:
                result = {"state": "provider_unavailable", "reviewed_count": 0}
            except Exception as exc:
                if _is_timeout_error(exc):
                    result = {"state": "timeout", "reviewed_count": 0}
                    transient = True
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
