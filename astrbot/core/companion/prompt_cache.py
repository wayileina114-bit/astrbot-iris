"""Stable provider prefixes and content-free prompt-cache accounting.

The helpers in this module do not own the conversation or its authority checks.
They only separate invariant context from turn-local context, canonicalize tool
JSON, and read provider usage counters (including DeepSeek's cache fields).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonicalize_tool_schemas(
    schemas: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return independent, recursively key-sorted schemas ordered by tool name."""
    result: list[dict[str, Any]] = []

    def canonical(value):
        if isinstance(value, Mapping):
            return {key: canonical(value[key]) for key in sorted(value)}
        if isinstance(value, (list, tuple)):
            return [canonical(item) for item in value]
        return value

    for schema in schemas:
        function = schema.get("function", schema)
        name = function.get("name", "")
        result.append((name if isinstance(name, str) else "", canonical(schema)))
    return [item[1] for item in sorted(result, key=lambda item: item[0])]


@dataclass(frozen=True, slots=True)
class FrozenPrefixBundle:
    system_prompt: str
    canonical_tools: tuple[dict[str, Any], ...] = ()
    prefix_hash: str = field(init=False)

    def __post_init__(self) -> None:
        tools = canonicalize_tool_schemas(self.canonical_tools)
        digest = hashlib.sha256(
            canonical_json([self.system_prompt, tools]).encode("utf-8")
        ).hexdigest()[:16]
        object.__setattr__(self, "canonical_tools", tuple(tools))
        object.__setattr__(self, "prefix_hash", digest)

    @property
    def prefix_chars(self) -> int:
        return len(self.system_prompt)


@dataclass(frozen=True, slots=True)
class DynamicTurnTail:
    text: str = ""

    @property
    def dynamic_chars(self) -> int:
        return len(self.text)

    def __bool__(self) -> bool:
        return bool(self.text)


class PromptPrefixStabilizer:
    """Build byte-stable Zone A and isolated Zone B prompt sections."""

    def build_frozen_prefix(
        self,
        slots: Mapping[str, str | None],
        canonical_tools: Sequence[Mapping[str, Any]],
    ) -> FrozenPrefixBundle:
        # Mapping iteration must not make the provider prefix depend on call-site
        # insertion order. Empty/None optional slots are omitted, not padded.
        prompt = "\n\n".join(
            slots[key] for key in sorted(slots) if isinstance(slots.get(key), str) and slots[key]
        )
        return FrozenPrefixBundle(prompt, tuple(canonical_tools))

    def build_dynamic_tail(
        self,
        *,
        datetime_reminder: str | None = None,
        sender_reminder: str | None = None,
        visual_absence_note: str | None = None,
        life_state_block: str | None = None,
        dossier_ongoing_block: str | None = None,
        continuity_block: str | None = None,
        memory_block: str | None = None,
        evidence_memo: str | None = None,
    ) -> DynamicTurnTail:
        blocks = []
        reminders = [datetime_reminder, sender_reminder]
        if any(isinstance(block, str) and block for block in reminders):
            blocks.append(
                "<system_reminder>\n"
                + "\n".join(block for block in reminders if isinstance(block, str) and block)
                + "\n</system_reminder>"
            )
        blocks.extend(
            block
            for block in (
                visual_absence_note,
                life_state_block,
                dossier_ongoing_block,
                continuity_block,
                memory_block,
                evidence_memo,
            )
            if isinstance(block, str) and block
        )
        return DynamicTurnTail("\n\n".join(blocks))


def measure_canonical_prefix(payload: Mapping[str, Any], frozen: FrozenPrefixBundle | None = None) -> int:
    """Count invariant tool/system/history chars in the actual outgoing payload."""
    total = 0
    tools = payload.get("tools")
    if isinstance(tools, (list, tuple)):
        total += len(canonical_json(canonicalize_tool_schemas(tools)))
    system = payload.get("system_prompt")
    if isinstance(system, str):
        total += len(system)
    else:
        for message in payload.get("messages", ()):
            if not isinstance(message, Mapping) or message.get("role") != "system":
                break
            total += len(canonical_json(message))
    if frozen is not None and not system:
        total += frozen.prefix_chars
    for message in payload.get("messages", ()):
        if not isinstance(message, Mapping):
            break
        role = message.get("role")
        if role == "user":
            break
        if role == "system":
            continue
        total += len(canonical_json(message))
    return total


def _usage_value(usage: Any, *names: str) -> Any:
    for name in names:
        if isinstance(usage, Mapping):
            value = usage.get(name)
        else:
            value = getattr(usage, name, None)
        if value is not None:
            return value
    return None


def extract_cache_usage(usage: Any) -> dict[str, int | bool | None]:
    """Extract bounded cache counters without exposing request content.

    Unknown usage returns ``prefix_cache_hit=None`` rather than claiming a miss.
    Malformed/negative counters are ignored.
    """
    if usage is None:
        return {
            "prefix_cache_hit": None,
            "cached_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
    details = _usage_value(usage, "prompt_tokens_details", "input_tokens_details")
    cached = _usage_value(usage, "cached_tokens")
    if cached is None:
        cached = _usage_value(details, "cached_tokens")
    prompt = _usage_value(usage, "prompt_tokens", "input_tokens")
    completion = _usage_value(usage, "completion_tokens", "output_tokens")

    def counter(value):
        if type(value) is int and value >= 0:
            return value
        return 0

    cached, prompt, completion = map(counter, (cached, prompt, completion))
    raw_cached = (
        _usage_value(details, "cached_tokens")
        if details is not None
        else _usage_value(usage, "cached_tokens")
    )
    known = type(raw_cached) is int and raw_cached >= 0
    return {
        "prefix_cache_hit": cached > 0 if known else None,
        "cached_tokens": cached,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
    }
