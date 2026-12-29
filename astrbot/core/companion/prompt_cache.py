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
    """Serialize ``value`` deterministically; raises ``TypeError`` on non-JSON objects."""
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


def _normalize_prefix_message(message: Any) -> Mapping[str, Any] | None:
    if isinstance(message, Mapping):
        return message
    role = getattr(message, "role", None)
    if not isinstance(role, str):
        return None
    model_dump = getattr(message, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump()
        if isinstance(dumped, Mapping):
            return dumped
    return {"role": role, "content": getattr(message, "content", None)}


def _extract_prefix_components(
    payload: Mapping[str, Any],
    frozen: FrozenPrefixBundle | None = None,
) -> tuple[list[dict[str, Any]], str | None, list[Mapping[str, Any]]]:
    """Extract canonical tools, explicit system prompt, and pre-user prefix messages.

    Supports both wire-level OpenAI payloads (``tools`` + ``messages``) and
    runner-level provider kwargs (``func_tool`` + ``contexts``).
    """
    raw_tools = payload.get("tools")
    tools: list[dict[str, Any]] = []
    if isinstance(raw_tools, (list, tuple)) and raw_tools:
        tools = canonicalize_tool_schemas(raw_tools)
    else:
        func_tool = payload.get("func_tool")
        if func_tool is not None:
            openai_schema = getattr(func_tool, "openai_schema", None)
            if callable(openai_schema):
                model = str(payload.get("model") or "").lower()
                omit_empty = "gemini" in model
                try:
                    raw_desc = openai_schema(
                        omit_empty_parameter_field=omit_empty,
                        strip_local_flags=True,
                    )
                except TypeError:
                    raw_desc = openai_schema(omit_empty_parameter_field=omit_empty)
                if isinstance(raw_desc, (list, tuple)) and raw_desc:
                    tools = canonicalize_tool_schemas(raw_desc)
            else:
                legacy_schema = getattr(func_tool, "get_func_desc_openai_style", None)
                if callable(legacy_schema):
                    raw_desc = legacy_schema()
                    if isinstance(raw_desc, (list, tuple)) and raw_desc:
                        tools = canonicalize_tool_schemas(raw_desc)

    system = payload.get("system_prompt")
    system_str = system if isinstance(system, str) and system else None

    seq = payload.get("messages")
    if seq is None:
        seq = payload.get("contexts")
    prefix_messages: list[Mapping[str, Any]] = []
    if isinstance(seq, (list, tuple)):
        for raw_msg in seq:
            msg = _normalize_prefix_message(raw_msg)
            if msg is None:
                break
            role = msg.get("role")
            if role == "user":
                break
            prefix_messages.append(msg)
    return tools, system_str, prefix_messages


def measure_canonical_prefix(
    payload: Mapping[str, Any], frozen: FrozenPrefixBundle | None = None
) -> int:
    """Count invariant tool/system/history chars in the actual outgoing payload.

    Notes:
        - Non-JSON-serializable values (such as raw ``bytes``) raise
          ``TypeError`` from :func:`canonical_json`; optional telemetry callers
          must guard invocations with ``try/except``.
        - Explicit ``system_prompt`` and leading ``system`` messages are counted
          independently without deduplication when both are supplied together.
    """
    tools, system_str, prefix_messages = _extract_prefix_components(payload, frozen)
    total = 0
    if tools:
        total += len(canonical_json(tools))
    has_system_msg = any(msg.get("role") == "system" for msg in prefix_messages)
    if system_str is not None:
        total += len(system_str)
    elif not has_system_msg and frozen is not None:
        total += frozen.prefix_chars
    for msg in prefix_messages:
        total += len(canonical_json(msg))
    return total


def compute_wire_prefix_fingerprint(payload: Mapping[str, Any]) -> tuple[str, int]:
    """Compute a content-free ``(sha256_hex_16, prefix_chars)`` for an outgoing payload.

    Never returns or logs any private prompt text. Raises ``TypeError`` if the
    payload contains non-JSON-serializable values; callers doing optional
    telemetry should isolate exceptions.
    """
    tools, system_str, prefix_messages = _extract_prefix_components(payload)
    encoded = canonical_json([tools, system_str or "", prefix_messages])
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
    chars = (
        (len(canonical_json(tools)) if tools else 0)
        + (len(system_str) if system_str else 0)
        + sum(len(canonical_json(msg)) for msg in prefix_messages)
    )
    return digest, chars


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
