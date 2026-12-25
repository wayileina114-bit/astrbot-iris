"""Bounded, content-free comparisons of actual provider request prefixes."""

import asyncio
import hashlib
import json
import threading
import time
from collections import OrderedDict
from pathlib import Path

_write_lock = threading.Lock()


def _fingerprint(value, *, ordered=False):
    """Hash canonical content while ignoring transport-only cache markers.

    Args:
        value: JSON-compatible provider content.
        ordered: Retain JSON key order for wire-structure comparisons.

    Returns:
        A SHA256 digest and serialized character count, never the content.
    """

    def clean(item):
        if isinstance(item, dict):
            return {
                k: clean(v)
                for k, v in item.items()
                if k not in {"cache_control", "_no_save"}
            }
        if isinstance(item, list):
            return [clean(v) for v in item]
        return item

    encoded = json.dumps(
        clean(value), sort_keys=not ordered, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode()).hexdigest(), len(encoded)


class PromptCacheProbe:
    """Compare requests within each provider conversation without storing text."""

    def __init__(self, path: Path):
        self.path = path
        self.previous = OrderedDict()

    def begin(self, payload, extra_body, conversation_id):
        """Snapshot the effective wire payload before a request starts.

        Args:
            payload: Prepared provider payload after message sanitation.
            extra_body: SDK overrides applied to the payload.
            conversation_id: Trusted native conversation identifier, if present.

        Returns:
            Diagnostic metadata to associate with final usage.
        """
        effective = {**payload, **extra_body}
        scope = _fingerprint([effective.get("model"), conversation_id or "unscoped"])[0]
        messages = effective.get("messages") or []
        tail = messages[-1] if messages else {}
        tail_content = tail.get("content") or []
        tail_text = (
            tail_content
            if isinstance(tail_content, str)
            else next(
                (
                    block.get("text") or ""
                    for block in tail_content
                    if isinstance(block, dict) and block.get("type") == "text"
                ),
                "",
            )
        )
        current = {
            "at": time.time(),
            "system": _fingerprint(effective.get("system")),
            "tools": _fingerprint(effective.get("tools")),
            "options": _fingerprint(
                {
                    k: v
                    for k, v in effective.items()
                    if k not in {"system", "tools", "messages"}
                }
            ),
            "messages": [_fingerprint(message) for message in messages],
            "ordered_system": _fingerprint(effective.get("system"), ordered=True),
            "ordered_tools": _fingerprint(effective.get("tools"), ordered=True),
            "ordered_messages": [
                _fingerprint(message, ordered=True) for message in messages
            ],
            "content_blocks": [
                [
                    _fingerprint(block, ordered=True)
                    for block in (
                        [{"type": "text", "text": message["content"]}]
                        if isinstance(message.get("content"), str)
                        else message.get("content") or []
                    )
                ]
                for message in messages
            ],
            "tail_role": tail.get("role"),
            "tail_text_chunks": [
                (
                    len(tail_text[index : index + 4096]),
                    hashlib.sha256(tail_text[index : index + 4096].encode()).digest(),
                )
                for index in range(0, len(tail_text), 4096)
            ],
        }
        previous = self.previous.pop(scope, None)
        self.previous[scope] = current
        while len(self.previous) > 64:
            self.previous.popitem(last=False)
        common = 0
        ordered_common = 0
        if previous:
            for before, after in zip(previous["messages"], current["messages"]):
                if before != after:
                    break
                common += 1
            for before, after in zip(
                previous["ordered_messages"], current["ordered_messages"]
            ):
                if before != after:
                    break
                ordered_common += 1
        common_blocks = 0
        shared_tail_text = 0
        if previous and previous["tail_role"] == current["tail_role"]:
            for before, after in zip(
                previous["tail_text_chunks"], current["tail_text_chunks"]
            ):
                if before != after:
                    break
                shared_tail_text += after[0]
        if previous and common < min(len(previous["messages"]), len(messages)):
            for before, after in zip(
                previous["content_blocks"][common], current["content_blocks"][common]
            ):
                if before != after:
                    break
                common_blocks += 1
        sizes = {
            "history_text_chars": 0,
            "current_text_chars": 0,
            "timeline_chars": 0,
            "memory_chars": 0,
            "learning_chars": 0,
            "thinking_chars": 0,
            "tool_result_chars": 0,
            "image_encoded_chars": 0,
            "image_count": 0,
            "duplicate_image_count": 0,
        }
        image_hashes = set()
        for index, message in enumerate(messages):
            content = message.get("content") or []
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            pending = list(content)
            while pending:
                block = pending.pop()
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    result = block.get("content") or ""
                    if isinstance(result, str):
                        sizes["tool_result_chars"] += len(result)
                    elif isinstance(result, list):
                        sizes["tool_result_chars"] += sum(
                            len(part.get("text") or "")
                            for part in result
                            if isinstance(part, dict) and part.get("type") == "text"
                        )
                        pending.extend(result)
                elif block.get("type") == "thinking":
                    sizes["thinking_chars"] += len(block.get("thinking") or "")
                elif block.get("type") == "text":
                    value = block.get("text") or ""
                    field = (
                        "current_text_chars"
                        if index == len(messages) - 1
                        else "history_text_chars"
                    )
                    sizes[field] += len(value)
                    if any(
                        label in value
                        for label in (
                            "【本会话近期原始时间线】",
                            "【本会话历史原始资料；",
                            "【后续补充的原始记录；",
                        )
                    ):
                        sizes["timeline_chars"] += len(value)
                    if "<MemoryCompanion-Context>" in value:
                        sizes["memory_chars"] += len(value)
                    if "【你可修正的B站学习记录" in value:
                        sizes["learning_chars"] += len(value)
                elif block.get("type") == "image":
                    source = block.get("source") or {}
                    data = source.get("data") or source.get("url") or ""
                    sizes["image_count"] += 1
                    sizes["image_encoded_chars"] += len(data)
                    digest = hashlib.sha256(data.encode()).digest()
                    if digest in image_hashes:
                        sizes["duplicate_image_count"] += 1
                    image_hashes.add(digest)
        record = {
            "composition": sizes,
            "at": current["at"],
            "scope": scope[:20],
            "baseline": previous is None,
            "previous_at": previous["at"] if previous else None,
            "gap_s": round(current["at"] - previous["at"], 3) if previous else None,
            "system_hash": current["system"][0],
            "system_chars": current["system"][1],
            "tools_hash": current["tools"][0],
            "tools_chars": current["tools"][1],
            "system_changed": previous is not None
            and previous["system"] != current["system"],
            "tools_changed": previous is not None
            and previous["tools"] != current["tools"],
            "options_changed": previous is not None
            and previous["options"] != current["options"],
            "messages": len(messages),
            "common_messages": common,
            "common_content_blocks": common_blocks,
            "tail_first_text_chars": len(tail_text),
            "tail_first_text_shared_chars_floor": shared_tail_text,
            "common_content_chars": sum(
                size for _, size in current["content_blocks"][common][:common_blocks]
            )
            if common < len(messages)
            else 0,
            "ordered_common_messages": ordered_common,
            "ordered_system_changed": previous is not None
            and previous["ordered_system"] != current["ordered_system"],
            "ordered_tools_changed": previous is not None
            and previous["ordered_tools"] != current["ordered_tools"],
            "cache_breakpoints": [
                [section, message_index, block_index, block["cache_control"]]
                for section, message_index, blocks in [
                    ("system", -1, effective.get("system") or []),
                    ("tools", -1, effective.get("tools") or []),
                    *[
                        ("messages", i, m.get("content") or [])
                        for i, m in enumerate(messages)
                    ],
                ]
                for block_index, block in enumerate(blocks)
                if isinstance(block, dict) and "cache_control" in block
            ],
            "common_message_chars": sum(
                size for _, size in current["messages"][:common]
            ),
            "message_chars": sum(size for _, size in current["messages"]),
        }
        return record

    def _append_record(self, record: dict) -> None:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with _write_lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line)

    async def finish(self, record, usage=None, *, error=None):
        """Record final token usage alongside the prefix comparison metadata."""
        if not isinstance(record, dict):
            return
        entry = {
            **record,
            "duration_s": round(
                max(0.0, time.time() - record.get("at", time.time())), 3
            ),
            "input_other": getattr(usage, "input_other", None)
            if usage is not None
            else None,
            "input_cached": usage.input_cached if usage is not None else None,
            "output": getattr(usage, "output", None) if usage is not None else None,
            **({"error": type(error).__name__} if error is not None else {}),
        }
        try:
            await asyncio.to_thread(self._append_record, entry)
        except OSError:
            pass
