"""Immutable runtime-selected evidence for optional main-response feedback."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

COMPANION_EVIDENCE_HEADER = "[Current companion evidence]\n"

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_MEMORY_TYPE_LABELS = {
    "observation": "事实",
    "preference": "偏好",
    "event": "事件",
    "jargon": "黑话",
    "person": "人物",
    "expression": "表达",
    "behavior": "习惯规则",
    "commitment": "约定",
    "open_task": "待办",
    "companion_note": "笔记",
    "self_utterance": "自己曾说过",
    "recent_context": "近期上下文",
}

_GROUP_ROLE_LABELS = {
    "owner": "群主",
    "admin": "管理",
    "member": "群员",
}

_RETAINED_SKIP_KEYS = frozenset(
    {
        "interpretation",
        "historical_persona_identity",
        "original_platform_sources_verified",
        "historical_observation_only",
        "blocks_voluntary_reply",
        "platform_verified",
        "source_message_ids",
    }
)

_STALE_OPERATIONAL_KEYS = frozenset(
    {
        "action_receipts",
        "conversation_choice",
        "social_context",
        "continuity_records",
    }
)
_RETAINED_STALE_DAYS = 7
_RETAINED_LIST_CAPS = {
    "action_receipts": 3,
    "praise_jar": 4,
    "master_scrapbook": 4,
    "bond_memory": 4,
}
_RETAINED_DATE_RE = re.compile(
    r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?"
)


def _compact_line(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(part.strip() for part in str(value).splitlines() if part.strip())


def _is_hash_like(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value.strip()))


def _is_internal_key(key: str) -> bool:
    lowered = key.casefold()
    return (
        key.startswith("_")
        or key in _RETAINED_SKIP_KEYS
        or lowered.endswith(("_sha256", "_digest", "_hash"))
        or lowered in {"sha256", "digest", "source_refs", "source_ref_count"}
    )


def _format_affect_dimensions(value: Any) -> str:
    if isinstance(value, Mapping):
        parts = []
        for name, score in value.items():
            if score is None:
                continue
            if isinstance(score, float):
                parts.append(f"{name}={score:.2f}")
            else:
                parts.append(f"{name}={score}")
        return ", ".join(parts)
    return _compact_line(value)


def _resolve_channel_label(evidence: Mapping[str, Any]) -> str:
    trigger = evidence.get("participation_trigger")
    if trigger == "direct_address":
        return "群聊直呼"
    if trigger == "observed_group_message":
        return "群聊旁听"
    if trigger == "observed_platform_action":
        return "戳一戳"
    participants = evidence.get("participants")
    trigger_kind = (
        participants.get("trigger_kind") if isinstance(participants, Mapping) else None
    )
    if trigger_kind == "platform_action":
        return "戳一戳"
    if trigger_kind == "scheduled_intention":
        return "定时唤醒"
    if trigger_kind == "configured_intention":
        return "定时触发"
    return "私聊"


def _format_platform_note(platform: Any) -> str:
    if isinstance(platform, str):
        return _compact_line(platform)
    if not isinstance(platform, Mapping):
        return ""
    notes = []
    individual = platform.get("individual_mute")
    whole = platform.get("whole_group_mute")
    can_send = platform.get("can_send")
    if isinstance(individual, Mapping) and individual.get("active"):
        notes.append("已被禁言(禁发)")
    elif isinstance(whole, Mapping) and whole.get("active"):
        status = (
            "可发"
            if can_send is True
            else "禁发"
            if can_send is False
            else "权限待确认"
        )
        notes.append(f"全员禁言({status})")
    elif can_send is False:
        notes.append("当前禁发")
    bot_role = platform.get("bot_role")
    if isinstance(bot_role, str) and bot_role.strip():
        role_text = _GROUP_ROLE_LABELS.get(bot_role.strip(), bot_role.strip())
        notes.append(f"机器人群角色={role_text}")
    return ", ".join(notes)


def _format_top_line(evidence: Mapping[str, Any]) -> str:
    parts = []
    today = _compact_line(evidence.get("today"))
    if today:
        parts.append(f"日期 {today}")
    participants = evidence.get("participants")
    has_context_trigger = (
        bool(today)
        or bool(evidence.get("participation_trigger"))
        or isinstance(participants, Mapping)
    )
    if has_context_trigger:
        parts.append(_resolve_channel_label(evidence))
    name_by_id: dict[str, str] = {}
    sources = evidence.get("sources")
    if isinstance(sources, list):
        for src in sources:
            if not isinstance(src, Mapping):
                continue
            sender_id = str(src.get("sender_id") or "").strip()
            sender_name = _compact_line(src.get("sender_name"))
            if sender_id and sender_name and sender_id not in name_by_id:
                name_by_id[sender_id] = sender_name
    if isinstance(participants, Mapping):
        actors = participants.get("actors")
        current_sender = str(participants.get("sender_id") or "").strip()
        self_id = str(participants.get("self_id") or "").strip()
        sender = actors.get(current_sender) if isinstance(actors, Mapping) else None
        if current_sender and current_sender != self_id:
            if isinstance(sender, Mapping) and sender.get("configured_owner") is True:
                parts.append("当前发言者是主人")
            elif (
                isinstance(sender, Mapping) and sender.get("configured_owner") is False
            ):
                parts.append("当前发言者身份=非主人")
        if isinstance(actors, Mapping) and actors:
            ordered_ids = sorted(
                (str(actor_id) for actor_id in actors if str(actor_id).strip()),
                key=lambda actor_id: (
                    0
                    if actor_id == current_sender
                    else 2
                    if actor_id == self_id
                    or (
                        isinstance(actors.get(actor_id), Mapping)
                        and actors[actor_id].get("role") == "self"
                    )
                    else 1,
                    actor_id,
                ),
            )
            actor_tokens = []
            for actor_id in ordered_ids:
                meta = actors.get(actor_id)
                meta_map = meta if isinstance(meta, Mapping) else {}
                name = _compact_line(
                    meta_map.get("nickname") or meta_map.get("name")
                ) or name_by_id.get(actor_id, "")
                tags = []
                if meta_map.get("role") == "self" or (self_id and actor_id == self_id):
                    tags.append("自己")
                else:
                    if (
                        actor_id != current_sender
                        and meta_map.get("configured_owner") is True
                    ):
                        tags.append("主人")
                    group_role = meta_map.get("group_role")
                    if group_role in _GROUP_ROLE_LABELS and group_role != "member":
                        tags.append(_GROUP_ROLE_LABELS[group_role])
                    if current_sender and actor_id == current_sender:
                        tags.append("当前发言")
                if name and tags:
                    actor_tokens.append(f"{name}({actor_id}, {'/'.join(tags)})")
                elif name:
                    actor_tokens.append(f"{name}({actor_id})")
                elif tags:
                    actor_tokens.append(f"{actor_id}({'/'.join(tags)})")
                else:
                    actor_tokens.append(actor_id)
            if actor_tokens:
                parts.append("参与者: " + ", ".join(actor_tokens))
        ambiguous = participants.get("ambiguous_names")
        if isinstance(ambiguous, Mapping) and ambiguous:
            ambig_items = [
                f"{name}={'/'.join(str(item) for item in ids)}"
                for name, ids in ambiguous.items()
                if ids
            ]
            if ambig_items:
                parts.append("重名: " + "; ".join(ambig_items))
    platform_note = _format_platform_note(evidence.get("platform"))
    if platform_note:
        parts.append(f"平台: {platform_note}")
    return " | ".join(parts)


def _format_sources(sources: Any) -> str:
    if not isinstance(sources, list) or not sources:
        return ""
    lines = []
    for item in sources:
        if not isinstance(item, Mapping):
            continue
        mid = _compact_line(item.get("message_id"))
        if not mid:
            continue
        attrs = []
        sender_id = _compact_line(item.get("sender_id"))
        if sender_id:
            attrs.append(f"sender={sender_id}")
        mentions = item.get("mentions")
        if isinstance(mentions, (list, tuple)) and mentions:
            attrs.append("mentions=" + ",".join(str(x) for x in mentions))
        images = item.get("image_positions")
        if isinstance(images, (list, tuple)) and images:
            attrs.append("images=" + ",".join(str(x) for x in images))
        targets = item.get("action_targets")
        if isinstance(targets, (list, tuple)) and targets:
            attrs.append("targets=" + ",".join(str(x) for x in targets))
        if attrs:
            lines.append(f"- #{mid} ({', '.join(attrs)})")
        else:
            lines.append(f"- #{mid}")
    if not lines:
        return ""
    return "当前消息来源\n" + "\n".join(lines)


def _format_core_memory(core_memory: Any) -> str:
    if not isinstance(core_memory, list) or not core_memory:
        return ""
    lines = []
    for block in core_memory:
        if not isinstance(block, Mapping):
            continue
        content = str(block.get("content") or "").strip()
        if not content:
            continue
        label = _compact_line(block.get("label") or block.get("kind")) or "规则"
        if block.get("kind") == "preference":
            label = f"个人偏好 · {label}"
        if "\n" in content:
            indented = "\n  ".join(line.rstrip() for line in content.splitlines())
            lines.append(f"- [{label}] {indented}")
        else:
            lines.append(f"- [{label}] {content}")
    if not lines:
        return ""
    return "长期记录（偏好、约定与规则按各自含义理解）\n" + "\n".join(lines)


def _format_dossier(dossier: Any) -> str:
    if not isinstance(dossier, Mapping):
        return ""
    content = str(dossier.get("content") or "").strip()
    if not content:
        return ""
    rev = dossier.get("revision")
    header = f"人物档案 (rev={rev})" if rev is not None else "人物档案"
    if dossier.get("truncated"):
        header += " [已截断，可调工具读取完整母本]"
    return f"{header}\n{content}"


def _format_status_and_recent(evidence: Mapping[str, Any]) -> str:
    lines = []
    affect = evidence.get("affect")
    if isinstance(affect, Mapping):
        mood = _format_affect_dimensions(affect.get("mood"))
        if mood:
            lines.append(f"- 情绪: {mood}")
        aftermath = _format_affect_dimensions(affect.get("aftermath"))
        if aftermath:
            lines.append(f"- 情绪余韵: {aftermath}")
    elif isinstance(affect, str) and affect.strip():
        lines.append(f"- 情绪: {_compact_line(affect)}")
    for field_name, heading in (("diary", "今日日记"), ("recent_diaries", "近日日记")):
        entries = evidence.get(field_name)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            content = _compact_line(entry.get("content"))
            if not content:
                continue
            day = _compact_line(entry.get("day"))
            title = _compact_line(entry.get("title"))
            if day and title:
                tag = f"{heading}({day}·{title})"
            elif day:
                tag = f"{heading}({day})"
            elif title:
                tag = f"{heading}({title})"
            else:
                tag = heading
            lines.append(f"- {tag}: {content}")
    previous_reflection = evidence.get("previous_reflection")
    if previous_reflection or evidence.get("recent_reflections"):
        lines.append(
            "旧消息只作背景，心念是当时的主观感受。猜测未经证实，打算也可能已经做过。以实际对话为准。"
        )
    if isinstance(previous_reflection, Mapping):
        prev_text = _compact_line(previous_reflection.get("text"))
    else:
        prev_text = _compact_line(previous_reflection)
    if prev_text:
        origin = ""
        if isinstance(previous_reflection, Mapping) and previous_reflection.get(
            "message_id"
        ):
            origin = f"（回应 #{previous_reflection['message_id']} 时）"
        lines.append(f"- 上次心念{origin}: {prev_text}")
    recent_reflections = evidence.get("recent_reflections")
    if isinstance(recent_reflections, list):
        for item in recent_reflections:
            if not isinstance(item, Mapping):
                continue
            text = _compact_line(item.get("text"))
            if not text:
                continue
            stamp = _compact_line(item.get("time"))
            trigger = item.get("trigger")
            if isinstance(trigger, Mapping):
                sender = _compact_line(trigger.get("sender_id"))
                same = trigger.get("same_speaker") is True
                origin = "当前发言者" if same else "另一位群友"
                if trigger.get("role") in ("主人", "非主人"):
                    origin += "/" + trigger["role"]
                excerpt = _compact_line(trigger.get("excerpt")) if same else ""
                detail = f"（旧消息摘录「{excerpt}」）" if excerpt else ""
                lines.append(
                    f"- {stamp} 与{origin}({sender})交流时{detail}，我当时的感受：{text}"
                )
            else:
                label = f"({stamp})" if stamp else ""
                lines.append(f"- 近期心念{label}: {text}")
    if not lines:
        return ""
    return "此刻状态与近况\n" + "\n".join(lines)


def _describe_subject(subject_id: str, participants: Any, sources: Any = None) -> str:
    """Name a memory subject so it cannot be read as the current speaker.

    Args:
        subject_id: Account the stored memory is about.
        participants: Runtime participant view of the current window.
        sources: Current message sources carrying platform sender names.

    Returns:
        The account ID with its known name and owner status appended, or the
        bare ID when the current window knows nothing about that account.
    """
    labels = []
    name = ""
    if isinstance(sources, list):
        for item in sources:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("sender_id") or "").strip() != subject_id:
                continue
            candidate = _compact_line(item.get("sender_name"))
            if candidate:
                name = candidate
                break
    if name:
        labels.append(name)
    if isinstance(participants, Mapping):
        self_id = str(participants.get("self_id") or "").strip()
        actors = participants.get("actors")
        meta = actors.get(subject_id) if isinstance(actors, Mapping) else None
        if (self_id and subject_id == self_id) or (
            isinstance(meta, Mapping) and meta.get("role") == "self"
        ):
            labels.append("自己")
        elif isinstance(meta, Mapping) and meta.get("configured_owner") is True:
            labels.append("主人")
        elif isinstance(meta, Mapping) and meta.get("configured_owner") is False:
            labels.append("非主人")
    if not labels:
        return subject_id
    return f"{subject_id}={'/'.join(labels)}"


def _format_memories(
    memories: Any,
    participants: Any = None,
    sources: Any = None,
    empty_time_window: Any = None,
) -> str:
    if not isinstance(memories, list) or not memories:
        if isinstance(empty_time_window, Mapping) and empty_time_window.get("label"):
            label = _compact_line(empty_time_window.get("label"))
            if label:
                return f"相关记忆\n- （在已验证范围内，时间窗口「{label}」暂无对应记忆记录）"
        return ""
    lines = []
    for row in memories:
        if not isinstance(row, Mapping):
            continue
        content = _compact_line(row.get("content"))
        if not content:
            continue
        raw_type = _compact_line(row.get("memory_type"))
        type_label = _MEMORY_TYPE_LABELS.get(raw_type, raw_type or "记忆")
        title = _compact_line(row.get("title"))
        if raw_type == "companion_note" and title and title not in content:
            content = f"{title}：{content}"
        jargon = row.get("jargon")
        if isinstance(jargon, Mapping):
            term = _compact_line(jargon.get("term"))
            meaning = _compact_line(jargon.get("meaning"))
            if term and meaning and term not in content:
                content = f"{content} [{term}={meaning}]"
        expression = row.get("expression")
        if isinstance(expression, Mapping):
            situation = _compact_line(expression.get("situation"))
            style = _compact_line(expression.get("style"))
            if situation and style and style not in content:
                content = f"{content} [{situation}: {style}]"
        meta = []
        memory_id = _compact_line(row.get("memory_id"))
        if memory_id:
            meta.append(f"id={memory_id}")
        if row.get("revision") is not None:
            meta.append(f"rev={row['revision']}")
        key_name = _compact_line(row.get("behavior_key") or row.get("continuity_key"))
        if key_name:
            meta.append(f"key={key_name}")
        status = _compact_line(row.get("continuity_status"))
        if status:
            meta.append(f"status={status}")
        subject_id = _compact_line(row.get("subject_id"))
        if subject_id:
            meta.append(
                f"subject={_describe_subject(subject_id, participants, sources)}"
            )
        author_id = _compact_line(row.get("author_id"))
        if author_id and author_id != subject_id:
            meta.append(
                f"author={_describe_subject(author_id, participants, sources)}"
            )
        reality_level = _compact_line(row.get("reality_level"))
        if reality_level and reality_level.casefold() != "confirmed":
            meta.append(f"reality={reality_level}")
        revision_kind = _compact_line(row.get("revision_kind"))
        former_claim = _compact_line(row.get("former_claim"))
        if revision_kind == "revision" and former_claim:
            meta.append(f"changed_from={former_claim}")
        elif revision_kind == "correction":
            meta.append("corrected=true")
        source_occurred_on = _compact_line(row.get("source_occurred_on"))
        occurred_at = _compact_line(row.get("occurred_at"))
        recorded_on = _compact_line(row.get("recorded_on"))
        if raw_type == "self_utterance" and row.get("timestamp_source") in {
            "origin_cue_only",
            "missing",
        }:
            meta.append("timestamp_source=" + row["timestamp_source"])
            recorded_on = ""
            source_occurred_on = ""
        if source_occurred_on and source_occurred_on != occurred_at:
            meta.append(f"source_date={source_occurred_on}")
        if occurred_at:
            meta.append(f"occurred={occurred_at}")
        if recorded_on:
            meta.append(f"recorded={recorded_on}")
        visibility = _compact_line(row.get("visibility"))
        if visibility == "cross_window_personal":
            meta.append("跨窗口")
        elif visibility == "shared_personal":
            meta.append("共享")
        if meta:
            lines.append(f"- [{type_label}] {content} ({', '.join(meta)})")
        else:
            lines.append(f"- [{type_label}] {content}")
    if isinstance(empty_time_window, Mapping):
        missing = empty_time_window.get("missing_windows")
        if isinstance(missing, (list, tuple)):
            for m_label in missing:
                clean_lbl = _compact_line(m_label)
                if clean_lbl:
                    lines.append(
                        f"- （在已验证范围内，时间窗口「{clean_lbl}」暂无对应记忆记录）"
                    )
    if not lines:
        return ""
    return "相关记忆\n" + "\n".join(lines)


def _format_intentions_and_wake(evidence: Mapping[str, Any]) -> str:
    lines = []
    wake = evidence.get("technical_wake")
    if isinstance(wake, Mapping) and wake:
        meta = []
        if wake.get("intent_id"):
            meta.append(f"intent_id={wake['intent_id']}")
        if wake.get("due_at") is not None:
            meta.append(f"due_at={wake['due_at']}")
        reason = _compact_line(wake.get("reason"))
        head = f"- [定时唤醒] {reason}" if reason else "- [定时唤醒]"
        if meta:
            head += f" ({', '.join(meta)})"
        lines.append(head)
        for field_name, label in (
            ("source_evidence", "触发原消息"),
            ("memory_review", "待核对旧消息"),
        ):
            entries = wake.get(field_name)
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, Mapping):
                    continue
                mid = _compact_line(item.get("message_id"))
                sid = _compact_line(item.get("sender_id"))
                txt = _compact_line(item.get("text"))
                if sid:
                    lines.append(f"  - {label} #{mid} ({sid}): {txt}")
                else:
                    lines.append(f"  - {label} #{mid}: {txt}")
    woken = evidence.get("message_woken_intentions")
    if isinstance(woken, list):
        for item in woken:
            if not isinstance(item, Mapping):
                continue
            meta = []
            if item.get("intent_id"):
                meta.append(f"intent_id={item['intent_id']}")
            if item.get("revision") is not None:
                meta.append(f"rev={item['revision']}")
            if item.get("state"):
                meta.append(f"state={item['state']}")
            if item.get("key"):
                meta.append(f"key={item['key']}")
            if item.get("due_at") is not None:
                meta.append(f"due_at={item['due_at']}")
            reason = _compact_line(item.get("reason"))
            entry = f"- [消息唤醒] {reason}" if reason else "- [消息唤醒]"
            if meta:
                entry += f" ({', '.join(meta)})"
            lines.append(entry)
    intentions = evidence.get("intentions")
    if isinstance(intentions, list):
        for item in intentions:
            if not isinstance(item, Mapping):
                continue
            state = _compact_line(item.get("state")) or "pending"
            reason = _compact_line(item.get("reason"))
            meta = []
            if item.get("intent_id"):
                meta.append(f"intent_id={item['intent_id']}")
            if item.get("revision") is not None:
                meta.append(f"rev={item['revision']}")
            if item.get("key"):
                meta.append(f"key={item['key']}")
            if item.get("due_at") is not None:
                meta.append(f"due_at={item['due_at']}")
            ops = item.get("allowed_operations")
            if isinstance(ops, (list, tuple)) and ops:
                meta.append("ops=" + "|".join(str(op) for op in ops))
            entry = f"- [{state}] {reason}" if reason else f"- [{state}]"
            if meta:
                entry += f" ({', '.join(meta)})"
            lines.append(entry)
    if not lines:
        return ""
    return "待办与定时提醒\n" + "\n".join(lines)


def _format_message_list(title: str, items: Any) -> str:
    if not isinstance(items, list) or not items:
        return ""
    lines = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        mid = _compact_line(item.get("message_id"))
        txt = _compact_line(item.get("text"))
        if not mid and not txt:
            continue
        sid = _compact_line(item.get("sender_id"))
        if sid:
            lines.append(f"- #{mid} ({sid}): {txt}")
        else:
            lines.append(f"- #{mid}: {txt}")
    if not lines:
        return ""
    return f"{title}\n" + "\n".join(lines)


def _format_interruptions(interruptions: Any) -> str:
    if not isinstance(interruptions, list) or not interruptions:
        return ""
    lines = []
    for item in interruptions:
        if not isinstance(item, Mapping):
            continue
        source_id = _compact_line(item.get("source_id"))
        reasons = item.get("reasons")
        reason_text = (
            ",".join(str(r) for r in reasons if r)
            if isinstance(reasons, (list, tuple))
            else _compact_line(reasons)
        )
        accepted = item.get("protocol_accepted_parts", 0)
        mids = item.get("message_ids")
        mids_text = (
            ",".join(str(m) for m in mids if m)
            if isinstance(mids, (list, tuple)) and mids
            else ""
        )
        details = []
        if reason_text:
            details.append(f"原因={reason_text}")
        if accepted:
            details.append(f"已确认段数={accepted}")
        if mids_text:
            details.append(f"已确认ID={mids_text}")
        gen = item.get("generated_chars")
        if isinstance(gen, int) and gen > 0:
            details.append(f"已生成字数={gen}")
        label = f"消息 #{source_id} 发送中断" if source_id else "先前回复中断"
        if details:
            lines.append(f"- {label} ({', '.join(details)})")
        else:
            lines.append(f"- {label}")
    if not lines:
        return ""
    return "先前发送中断\n" + "\n".join(lines)


def _format_retained_item(item: Any) -> str:
    if isinstance(item, str):
        return "" if _is_hash_like(item) else _compact_line(item)
    if isinstance(item, Mapping):
        text = _compact_line(
            item.get("content")
            or item.get("text")
            or item.get("note")
            or item.get("summary")
            or item.get("reason")
            or item.get("impression")
        )
        attrs = []
        for key, value in item.items():
            if (
                key in {"content", "text", "note", "summary", "reason", "impression"}
                or _is_internal_key(key)
                or value is None
                or value == ""
                or value == []
                or value == {}
                or _is_hash_like(value)
            ):
                continue
            if isinstance(value, Mapping):
                nested = _format_retained_item(value)
                if nested:
                    attrs.append(f"{key}={nested}")
            elif isinstance(value, (list, tuple)):
                vals = [
                    formatted
                    for elem in value
                    if (formatted := _format_retained_item(elem))
                ]
                if vals:
                    attrs.append(f"{key}={'; '.join(vals)}")
            else:
                attrs.append(f"{key}={_compact_line(value)}")
        if text and attrs:
            return f"{text} ({', '.join(attrs)})"
        if text:
            return text
        return ", ".join(attrs)
    if isinstance(item, (list, tuple)):
        vals = [
            formatted for elem in item if (formatted := _format_retained_item(elem))
        ]
        return "; ".join(vals)
    if item is None:
        return ""
    return _compact_line(item)


def _parse_retained_ref_date(today: Any) -> date | None:
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    if isinstance(today, str) and today.strip():
        try:
            return date.fromisoformat(today.strip()[:10])
        except ValueError:
            return None
    return None


def _extract_retained_timestamp(entry: Any) -> tuple[date, float] | None:
    if not isinstance(entry, Mapping):
        return None
    for field_name in ("time", "ts", "updated_at", "returned_at", "created_at", "date"):
        value = entry.get(field_name)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)) and value > 0:
            stamp = float(value)
            return datetime.fromtimestamp(stamp, tz=UTC).astimezone().date(), stamp
        if isinstance(value, str):
            match = _RETAINED_DATE_RE.match(value.strip())
            if match:
                y_s, m_s, d_s, h_s, min_s, s_s = match.groups()
                try:
                    dt = datetime(
                        int(y_s),
                        int(m_s),
                        int(d_s),
                        int(h_s or 0),
                        int(min_s or 0),
                        int(s_s or 0),
                        tzinfo=UTC,
                    )
                except ValueError:
                    continue
                return dt.date(), dt.timestamp()
    return None


def _is_stale_operational_entry(
    key: str, entry: Any, ref_date: date | None
) -> bool:
    if ref_date is None or key not in _STALE_OPERATIONAL_KEYS:
        return False
    parsed = _extract_retained_timestamp(entry)
    if parsed is None:
        return False
    return (ref_date - parsed[0]).days > _RETAINED_STALE_DAYS


def _prune_retained_mapping(
    key: str, mapping: Mapping[str, Any], ref_date: date | None
) -> Mapping[str, Any]:
    if not mapping:
        return {}
    if _is_stale_operational_entry(key, mapping, ref_date):
        return {}
    if ref_date is None or key not in _STALE_OPERATIONAL_KEYS:
        return mapping
    pruned: dict[str, Any] = {}
    for sub_key, sub_value in mapping.items():
        if isinstance(sub_value, Mapping) and _is_stale_operational_entry(
            key, sub_value, ref_date
        ):
            continue
        pruned[sub_key] = sub_value
    return pruned


def _filter_and_cap_retained_entries(
    key: str, entries: list[Any], ref_date: date | None
) -> list[Any]:
    filtered = [
        entry
        for entry in entries
        if not _is_stale_operational_entry(key, entry, ref_date)
    ]
    cap = _RETAINED_LIST_CAPS.get(key)
    if cap is None or len(filtered) <= cap:
        return filtered
    ranked = []
    for idx, entry in enumerate(filtered):
        parsed = _extract_retained_timestamp(entry)
        ranked.append(
            (parsed is not None, parsed[1] if parsed is not None else 0.0, idx)
        )
    ranked.sort(reverse=True)
    keep_indices = sorted(idx for _, _, idx in ranked[:cap])
    return [filtered[idx] for idx in keep_indices]


def _format_retained_state(retained: Any, *, today: Any = None) -> str:
    if not isinstance(retained, Mapping) or not retained:
        return ""
    ref_date = _parse_retained_ref_date(today)
    lines = []
    for field_name, label in (
        ("session_affect", "历史情绪"),
        ("self_affect", "全局历史情绪"),
    ):
        items = retained.get(field_name)
        if isinstance(items, list) and items:
            tokens = []
            for row in items:
                if not isinstance(row, Mapping):
                    continue
                name = _compact_line(row.get("emotion") or row.get("name"))
                val = row.get("value")
                if not name:
                    continue
                if isinstance(val, float):
                    tokens.append(f"{name}={val:.2f}")
                elif val is not None:
                    tokens.append(f"{name}={val}")
                else:
                    tokens.append(name)
            if tokens:
                lines.append(f"- {label}: {', '.join(tokens)}")
    pending = retained.get("pending_reflections")
    if isinstance(pending, list) and pending:
        for row in pending:
            if not isinstance(row, Mapping):
                continue
            content = _compact_line(row.get("content"))
            if not content:
                continue
            meta = []
            for attr_key, out_key in (
                ("id", "id"),
                ("key", "key"),
                ("intent_id", "intent_id"),
                ("expected_revision", "rev"),
                ("scheduled_time", "due_at"),
                ("type", "type"),
            ):
                val = row.get(attr_key)
                if val is not None and val != "":
                    meta.append(f"{out_key}={val}")
            if meta:
                lines.append(f"- 历史待定想法: {content} ({', '.join(meta)})")
            else:
                lines.append(f"- 历史待定想法: {content}")
    handled = {"session_affect", "self_affect", "pending_reflections"}
    labeled_sections = (
        ("identities", "历史身份"),
        ("relationships", "关系印象"),
        ("social_context", "关系印象"),
        ("bond_memory", "羁绊记忆"),
        ("praise_jar", "过去收到的夸奖，仅供回忆"),
        ("master_scrapbook", "过去收藏的话，仅供回忆"),
        ("warm_treasure", "暖心回忆"),
        ("continuity_records", "历史连续记录"),
        ("timeline", "历史时间线"),
        ("conversation_choice", "上次会话状态"),
        ("action_receipts", "历史动作记录"),
        ("friend_intentions", "好友互动记录"),
    )
    for key, label in labeled_sections:
        if key not in retained:
            continue
        handled.add(key)
        value = retained[key]
        if isinstance(value, list):
            for entry in _filter_and_cap_retained_entries(key, value, ref_date):
                formatted = _format_retained_item(entry)
                if formatted:
                    lines.append(f"- {label}: {formatted}")
        elif isinstance(value, Mapping):
            pruned = _prune_retained_mapping(key, value, ref_date)
            if pruned:
                formatted = _format_retained_item(pruned)
                if formatted:
                    lines.append(f"- {label}: {formatted}")
        elif value:
            formatted = _format_retained_item(value)
            if formatted:
                lines.append(f"- {label}: {formatted}")
    for key, value in retained.items():
        if key in handled or _is_internal_key(key):
            continue
        if isinstance(value, list):
            for entry in _filter_and_cap_retained_entries(key, value, ref_date):
                formatted = _format_retained_item(entry)
                if formatted:
                    lines.append(f"- {key}: {formatted}")
        elif isinstance(value, Mapping):
            pruned = _prune_retained_mapping(key, value, ref_date)
            if pruned:
                formatted = _format_retained_item(pruned)
                if formatted:
                    lines.append(f"- {key}: {formatted}")
        else:
            formatted = _format_retained_item(value)
            if formatted:
                lines.append(f"- {key}: {formatted}")
    lines = list(dict.fromkeys(lines))
    if not lines:
        return ""
    return "补充历史背景\n" + "\n".join(lines)


def _format_memory_navigation(fields: Any) -> str:
    if not isinstance(fields, Mapping) or not fields:
        return ""
    return (
        "记忆图谱字段\n"
        "- 可选字段: participants(本轮参与ID), topics(话题标签), key_facts(关键事实), "
        "associations(cue/tag/content/layer: episodic|semantic|abstraction), "
        "occurred_at(事件时间), time_range(start_at/end_at/timezone)"
    )


def _visible_turn_text(message, role):
    """Read plain dialogue only, skipping tool calls, media and internal thoughts."""
    if (
        not isinstance(message, Mapping)
        or message.get("role") != role
        or message.get("tool_calls")
    ):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if not isinstance(part, Mapping):
            return ""
        if part.get("type") == "think":
            continue
        if part.get("type") != "text" or not isinstance(part.get("text"), str):
            return ""
        parts.append(part["text"])
    return "".join(parts).strip()


FRIEND_NOTICE_TEXT = "我们已成功添加为好友，现在可以开始聊天啦"


def _looks_like_friend_notice(text):
    return text.rstrip("~～。！!") == FRIEND_NOTICE_TEXT


def _asked_question(reply):
    return any(line.rstrip().endswith(("?", "？")) for line in reply.splitlines())


def memory_check_context(prepared, sender, bot):
    """Use only an admitted self-quote to disambiguate a short memory check."""
    current = next(
        (s for s in prepared.sources if s.message_id == prepared.current_id), None
    )
    if (
        prepared.execution is not None
        or current is None
        or not sender
        or not bot
        or current.sender_id != sender
        or current.source_kind != "platform_message"
        or not re.search(
            r"记住了?[吗没嘛]|记得[吗没嘛]|还记不记得|记下来[了吗]|真[的地]?记住",
            current.text,
        )
    ):
        return "", ""
    topic = ""
    if len(current.reply_to) == 1:
        topic = next(
            (
                s.text.strip()[:240]
                for s in prepared.sources
                if s.message_id == current.reply_to[0]
                and s.sender_id == bot
                and s.source_kind == "protocol_accepted"
            ),
            "",
        )
    return topic, (
        "对方在确认记忆。历史发言与既有记录反映当时的情况，本轮新增记录以写入回执为准。"
    )


def private_turn_context(current, contexts, *, onebot=False, group=False):
    """Derive temporary cues from the admitted turn and adjacent visible dialogue."""
    if (
        current is None
        or current.source_kind != "platform_message"
        or current.action_targets
    ):
        return ""
    text = current.text.strip()
    if not text or current.image_positions or current.reply_to or current.mentions:
        return ""
    if onebot and _looks_like_friend_notice(text):
        return "这句像平台的加好友提示，可能自动发出。是否为本人输入、双方此前是否认识均未确认。"
    if not isinstance(contexts, (list, tuple)) or not contexts:
        return ""
    # Read only real exchanges. Temporary request rows stay intact for the provider.
    recent = []
    for row in reversed(contexts):
        if isinstance(row, Mapping) and row.get("_no_save") is True:
            continue
        recent.append(row)
        if len(recent) == 4:
            break
    if not recent:
        return ""
    contexts = recent[::-1]
    cues = []
    # A silent welcome leaves just a user row. Only inspect the adjacent exchange.
    last_user = _visible_turn_text(contexts[-1], "user")
    if last_user:
        if onebot and _looks_like_friend_notice(last_user):
            return "上一条像好友通知，可能自动发出。"
        return ""
    if len(contexts) < 2:
        return ""
    previous = _visible_turn_text(contexts[-2], "user")
    reply = _visible_turn_text(contexts[-1], "assistant")
    if not previous or not reply:
        return ""
    if onebot and not group and _looks_like_friend_notice(previous):
        cues.append("上一条像好友通知。你已经先开了口。")
    elif not group and text == previous:
        cues.append("对方重复了上一条消息，原因未知。")
    if not text.strip("？?！!…。.~～ "):
        cues.append("这条只有标点，含义未定。")
    earlier_reply = ""
    if len(contexts) >= 4 and _visible_turn_text(contexts[-4], "user"):
        earlier_reply = _visible_turn_text(contexts[-3], "assistant")
    if (
        earlier_reply
        and "\n\n" in reply
        and "\n\n" in earlier_reply
        and len(previous) < len(reply) // 3
        and len(text) < len(reply) // 3
    ):
        cues.append(
            "你近两轮连续展开了多个段落，近两轮发言都较短。"
            if group
            else "你近两轮连续展开了多个段落，对方两次发言都较短。"
        )
    if _asked_question(reply):
        if _asked_question(earlier_reply):
            cues.append(
                "你已经连续两轮提问了。"
                if group
                else "你已经连续两轮向对方提问了。"
            )
        else:
            cues.append("自己上轮已问过问题。")
    return "".join(cues)


def format_companion_evidence_memo(evidence: Mapping[str, Any]) -> str:
    """Render runtime-selected companion evidence as a concise plain-language memo.

    Always starts with ``"[Current companion evidence]\\n"`` so downstream cache
    layers recognize and strip the temporary evidence tail cleanly.
    """
    if not isinstance(evidence, Mapping):
        return COMPANION_EVIDENCE_HEADER
    sections = [
        _format_top_line(evidence),
        _format_sources(evidence.get("sources")),
        _format_core_memory(evidence.get("core_memory")),
        _format_dossier(evidence.get("dossier")),
        _format_status_and_recent(evidence),
        _format_memories(
            evidence.get("memory"),
            evidence.get("participants"),
            evidence.get("sources"),
            evidence.get("empty_time_window"),
        ),
        _format_intentions_and_wake(evidence),
        _format_message_list(
            "较早消息（仅作背景，以当前消息为准）",
            evidence.get("conversation_resume"),
        ),
        _format_message_list(
            "待回顾旧消息（仅作参考）",
            evidence.get("memory_review"),
        ),
        _format_interruptions(evidence.get("interruptions")),
        _format_retained_state(
            evidence.get("retained_state"), today=evidence.get("today")
        ),
        _format_memory_navigation(evidence.get("memory_navigation_fields")),
        _compact_line(evidence.get("private_turn_context")),
        json.dumps({"shared_stories":evidence["shared_stories"]},ensure_ascii=False,separators=(",",":")) if evidence.get("shared_stories") else "",
        (
            "书桌主人留言 " + json.dumps(evidence["desk_notes"], ensure_ascii=False, separators=(",", ":"))
            if evidence.get("desk_notes") else ""
        ),
    ]
    non_empty = [section for section in sections if section]
    if not non_empty:
        return COMPANION_EVIDENCE_HEADER
    return COMPANION_EVIDENCE_HEADER + "\n\n".join(non_empty)


@dataclass(frozen=True)
class PreparedSource:
    """An exact runtime-selected source actually made available to this generation."""

    message_id: str
    revision: str
    sender_id: str
    mentions: tuple[str, ...]
    text: str = field(repr=False)
    sender_name: str = ""
    action_targets: tuple[str, ...] = ()
    group_role: str | None = None
    source_kind: str = "platform_message"
    image_positions: tuple[int, ...] = ()
    reply_to: tuple[str, ...] = ()
    occurred_at: float | None = None
    media_parts: tuple[tuple[str, int], ...] = ()

    @classmethod
    def from_source(cls, identity, source):
        """Freeze an already authorized source for chat, wake and source tools.

        Args:
            identity: Exact source citation selected by the original host.
            source: Canonical source projection after its current access check.

        Returns:
            Immutable actors, literal mentions and separately attributed targets.

        Raises:
            ValueError: An action source has no authenticated actor or target.
        """
        targets = ()
        if source.get("source_kind") == "platform_action":
            action = source.get("platform_action", {})
            target = action.get("target_id")
            if (
                action.get("kind") != "poke"
                or action.get("actor_id") != source["sender_id"]
                or not isinstance(target, str)
                or not target.isascii()
                or not target.isdigit()
                or int(target) <= 0
            ):
                raise ValueError("Prepared platform action attribution is invalid")
            targets = (target,)
        return cls(
            str(identity),
            source["revision"],
            source["sender_id"],
            tuple(source["mentions"]),
            source["text"],
            source.get("sender_name", ""),
            targets,
            source.get("group_role")
            if isinstance(source.get("group_role"), str)
            and source.get("group_role") in {"owner", "admin", "member"}
            else None,
            source.get("source_kind", "platform_message")
            if isinstance(source.get("source_kind", "platform_message"), str)
            else "unknown",
            media_parts=tuple(
                (asset["kind"].casefold(), asset["position"])
                for asset in source.get("assets", [])
                if isinstance(asset.get("kind"), str) and type(asset.get("position")) is int
            ),
            image_positions=tuple(
                asset["position"]
                for asset in source.get("assets", [])
                if asset["kind"].casefold() == "image"
            ),
            reply_to=tuple(
                str(x) for x in source.get("reply_to", ()) if isinstance(x, str) and x
            ),
            occurred_at=(
                float(source["occurred_at"])
                if isinstance(source.get("occurred_at"), (int, float))
                else None
            ),
        )


@dataclass(frozen=True)
class PreparedCompanionInput:
    """Persona and source authority cannot be supplied by model feedback."""

    domain: str
    current_id: str
    sources: tuple[PreparedSource, ...] = field(repr=False)
    execution: IntentionGrant | None = field(default=None, repr=False)
    _generation: object = field(default_factory=object, repr=False, compare=False)


def extends_preparation(current, previous):
    """Recognize retained exact evidence within one original generation.

    Args:
        current: Current immutable preparation, including actually read sources.
        previous: Preparation captured by an existing native consumer.

    Returns:
        Whether every previous source remains unchanged in the same generation,
        domain, trigger and execution. This is identity/provenance, not a cached
        source permission; consumers still perform their original authorization.
    """
    if not isinstance(current, PreparedCompanionInput) or not isinstance(
        previous, PreparedCompanionInput
    ):
        return False
    if current is previous:
        return True
    if (
        current._generation is not previous._generation
        or current.domain != previous.domain
        or current.current_id != previous.current_id
        or current.execution is not previous.execution
    ):
        return False
    actual = {source.message_id: source for source in current.sources}
    return all(actual.get(source.message_id) == source for source in previous.sources)


@dataclass(frozen=True)
class IntentionGrant:
    """One durable actual execution claim, never a model-authored request field."""

    domain: str
    intent_id: str
    definition_revision: int
    run_token: str = field(repr=False)
    source_refs: tuple[tuple[str, str], ...]
    due_at: float
    reason: str = field(repr=False)
