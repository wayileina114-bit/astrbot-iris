"""Rapid-fire plain-text framing with FIFO bypass and durable-emission safety."""

from __future__ import annotations

import asyncio
import copy
import inspect
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from astrbot.core.message.components import Plain

REPLAY_TTL_SECONDS = 60.0


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, ""))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


@dataclass(frozen=True, slots=True)
class TurnFramerConfig:
    enabled: bool = True
    debounce_s: float = 1.6
    max_hold_s: float = 4.5
    max_messages: int = 6
    ttl_safety_margin_s: float = 1.0
    command_prefixes: tuple[str, ...] = ("/",)

    def __post_init__(self) -> None:
        if self.debounce_s <= 0 or self.max_hold_s <= 0:
            raise ValueError("Framer durations must be positive")
        if not 2 <= self.max_messages <= 6:
            raise ValueError("max_messages must be between 2 and 6")

    @classmethod
    def from_env(cls) -> "TurnFramerConfig":
        return cls(
            enabled=_env_bool("ASTRBOT_TURN_FRAMER_ENABLED", True),
            debounce_s=_env_float("ASTRBOT_TURN_FRAMER_DEBOUNCE_S", 1.6),
            max_hold_s=_env_float("ASTRBOT_TURN_FRAMER_MAX_HOLD_S", 4.5),
            max_messages=int(os.getenv("ASTRBOT_TURN_FRAMER_MAX_MESSAGES", "6")),
        )


@dataclass(slots=True)
class _BurstBucket:
    key: tuple[str, str, str, str]
    events: list[Any] = field(default_factory=list)
    intent_ids: list[str] = field(default_factory=list)
    first_seen_monotonic: float = 0.0
    timer_task: asyncio.Task[None] | None = None


class TurnFramer:
    """Buffer only same-sender plain text; never buffer commands or media.

    ``emit_fn`` must return ``False`` for an unavailable/Full queue. In that case
    the original bucket remains intact and no completion is acknowledged here.
    """

    def __init__(
        self,
        config: TurnFramerConfig,
        emit_fn: Callable[[Any], Awaitable[bool] | bool],
    ) -> None:
        self.config = config
        self._emit_fn = emit_fn
        self._buckets: dict[tuple[str, str, str, str], _BurstBucket] = {}
        self._closed = False
        self._flushing: set[tuple[str, str, str, str]] = set()

    @staticmethod
    def _text(event: Any) -> str:
        getter = getattr(event, "get_message_str", None)
        text = getter() if callable(getter) else getattr(event, "message_str", "")
        return text if isinstance(text, str) else ""

    @classmethod
    def _plain_only(cls, event: Any) -> bool:
        message = getattr(event, "message_obj", None)
        parts = getattr(message, "message", None)
        if parts is None:
            return bool(cls._text(event).strip())
        if isinstance(parts, str):
            return bool(parts.strip())
        try:
            parts = list(parts)
        except TypeError:
            return False
        return bool(parts) and all(isinstance(part, Plain) or isinstance(part, str) for part in parts)

    @staticmethod
    def _key(event: Any) -> tuple[str, str, str, str]:
        origin = getattr(event, "unified_msg_origin", "")
        if isinstance(origin, str) and origin:
            # Keep all four components, including sender, to avoid cross-user merges.
            parts = origin.split(":")
            if len(parts) >= 3:
                return parts[0], parts[1], ":".join(parts[2:-1]), parts[-1]
            return origin, "", "", str(getattr(event, "get_sender_id", lambda: "")())
        message = getattr(event, "message_obj", None)
        platform = str(getattr(event, "get_platform_name", lambda: "")())
        conversation = str(getattr(message, "group_id", "") or getattr(event, "get_session_id", lambda: "")())
        return platform, str(getattr(message, "self_id", "")), conversation, str(getattr(event, "get_sender_id", lambda: "")())

    def should_bypass(
        self,
        event: Any,
        *,
        admission_kind: str,
        submitted_at: float | None,
        now: float,
    ) -> bool:
        if self._closed or not self.config.enabled or not self._plain_only(event):
            return True
        text = self._text(event).lstrip()
        if any(text.startswith(prefix) for prefix in self.config.command_prefixes if prefix):
            return True
        if admission_kind == "passive_replay":
            return True
        if submitted_at is not None:
            remaining = REPLAY_TTL_SECONDS - (now - submitted_at)
            if remaining < self.config.max_hold_s + self.config.ttl_safety_margin_s:
                return True
        extra = getattr(event, "extra", {}) or {}
        control_names = ("control", "admin", "tool_callback", "callback", "command")
        if any(
            value
            for name, value in extra.items()
            if isinstance(name, str)
            and any(marker in name.lower() for marker in control_names)
        ):
            return True
        return False

    def _cancel_timer(self, bucket: _BurstBucket) -> None:
        if bucket.timer_task is not None:
            bucket.timer_task.cancel()
            bucket.timer_task = None

    def _schedule(self, bucket: _BurstBucket, delay: float) -> None:
        self._cancel_timer(bucket)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        bucket.timer_task = loop.create_task(self._timer(bucket.key, delay))

    async def _timer(self, key: tuple[str, str, str, str], delay: float) -> None:
        try:
            await asyncio.sleep(max(0.0, delay))
            await self.flush_key(key)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A failed flush leaves the durable bucket available for a later
            # submission/shutdown; telemetry must never break input dispatch.
            return

    async def _emit(self, event: Any) -> bool:
        result = self._emit_fn(event)
        if inspect.isawaitable(result):
            result = await result
        return result is not False

    @staticmethod
    def _merge(events: list[Any], intent_ids: list[str]) -> Any:
        latest = events[-1]
        merged = copy.copy(latest)
        message = copy.copy(getattr(latest, "message_obj", None))
        text = "\n".join(TurnFramer._text(event) for event in events)
        try:
            message.message = [Plain(text)]
            message.message_str = text
        except (AttributeError, TypeError):
            pass
        try:
            merged.message_obj = message
        except (AttributeError, TypeError):
            pass
        try:
            merged.message_str = text
        except (AttributeError, TypeError):
            pass
        extra: dict[str, Any] = {}
        for event in events:
            extra.update(dict(getattr(event, "extra", {}) or {}))
        extra["coalesced_count"] = len(events)
        extra["coalesced_intent_ids"] = tuple(intent_ids)
        extra["_turn_framed"] = True
        try:
            merged.extra = extra
            merged.set_extra("coalesced_count", len(events))
            merged.set_extra("coalesced_intent_ids", tuple(intent_ids))
            merged.set_extra("_turn_framed", True)
        except AttributeError:
            pass
        return merged

    async def flush_key(self, key: tuple[str, str, str, str]) -> bool:
        if key in self._flushing:
            return False
        bucket = self._buckets.get(key)
        if bucket is None or not bucket.events:
            return True
        self._flushing.add(key)
        try:
            self._cancel_timer(bucket)
            event = self._merge(bucket.events, bucket.intent_ids)
            if not await self._emit(event):
                return False
            self._buckets.pop(key, None)
            return True
        finally:
            self._flushing.discard(key)

    async def submit(
        self,
        event: Any,
        *,
        intent_id: str,
        admission_kind: str,
        submitted_at: float | None = None,
    ) -> bool:
        if self._closed:
            return False
        key = self._key(event)
        now = time.time()
        if self.should_bypass(
            event,
            admission_kind=admission_kind,
            submitted_at=submitted_at,
            now=now,
        ):
            # FIFO: flush this sender's earlier text before the instant event.
            if key in self._buckets and not await self.flush_key(key):
                return False
            return await self._emit(event)
        monotonic = time.monotonic()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _BurstBucket(key, first_seen_monotonic=monotonic)
            self._buckets[key] = bucket
        bucket.events.append(event)
        bucket.intent_ids.append(intent_id)
        if len(bucket.events) >= self.config.max_messages:
            return await self.flush_key(key)
        elapsed = monotonic - bucket.first_seen_monotonic
        hold_remaining = self.config.max_hold_s - elapsed
        if hold_remaining <= 0:
            return await self.flush_key(key)
        self._schedule(bucket, min(self.config.debounce_s, hold_remaining))
        return True

    async def shutdown(self) -> None:
        """Stop timers and emit each pending burst once, without dropping failures."""
        self._closed = True
        for bucket in self._buckets.values():
            self._cancel_timer(bucket)
        for key in list(self._buckets):
            await self.flush_key(key)
