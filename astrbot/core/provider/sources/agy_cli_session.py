from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from openai.types.chat.chat_completion import ChatCompletion

from astrbot.core.provider.modalities import _HISTORY_IMAGE, history_visual_attachments
from astrbot.core.reply_envelope import EnvelopeError, ReplyEnvelope

SESSION_TTL_SECONDS = 5.5 * 3600
MAX_SESSIONS = 128
MAX_PAYLOAD_BINDINGS = 256
_THINK_TAG_RE = re.compile(r"<(think|thinking)>.*?</\1>", re.DOTALL)
_WS_RE = re.compile(r"\s+")
_HISTORY_VISUAL_PRESENT_FP = "history-visual-present:" + hashlib.sha256(
    json.dumps({"type": "image_url", "state": "present"}, ensure_ascii=False, sort_keys=True).encode("utf-8")
).hexdigest()
_HISTORY_VISUAL_PLACEHOLDER_FP = "history-visual-placeholder:" + hashlib.sha256(
    json.dumps({"type": "image_url", "state": "placeholder"}, ensure_ascii=False, sort_keys=True).encode("utf-8")
).hexdigest()


def _part_fp_compatible(sent_fp: str, incoming_fp: str) -> bool:
    """Allow visual->placeholder downgrade once sent, but force bootstrap on placeholder->visual upgrade."""
    if sent_fp == incoming_fp:
        return True
    return (
        sent_fp == _HISTORY_VISUAL_PRESENT_FP
        and incoming_fp == _HISTORY_VISUAL_PLACEHOLDER_FP
    )


def _user_part_prefix_matches(
    sent_fps: tuple[str, ...], incoming_fps: tuple[str, ...]
) -> bool:
    if len(incoming_fps) < len(sent_fps):
        return False
    return all(
        _part_fp_compatible(sent_fp, incoming_fp)
        for sent_fp, incoming_fp in zip(sent_fps, incoming_fps)
    )


def is_agy_cli_model(model: str | None) -> bool:
    """Return whether the target model routes through Magpie agy-cli bridge."""
    return str(model or "").strip().lower().startswith("agy-cli/")


def strip_local_message_flags(messages: list[dict[str, Any]]) -> None:
    """Strip request-local _no_save and _cache_boundary flags in-place."""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        msg.pop("_no_save", None)
        msg.pop("_cache_boundary", None)
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    part.pop("_no_save", None)
                    part.pop("_cache_boundary", None)


def _part_fingerprint(
    part: dict[str, Any],
    *,
    normalize_history_images: bool = False,
) -> str:
    ptype = str(part.get("type") or "")
    if ptype == "text":
        text = str(part.get("text") or "")
        if normalize_history_images and text == _HISTORY_IMAGE:
            return _HISTORY_VISUAL_PLACEHOLDER_FP
        payload = {"type": "text", "text": text}
    elif ptype == "image_url":
        if normalize_history_images:
            return _HISTORY_VISUAL_PRESENT_FP
        img = part.get("image_url")
        url = img.get("url", "") if isinstance(img, dict) else str(img or "")
        payload = {
            "type": "image_url",
            "sha256": hashlib.sha256(str(url).encode("utf-8")).hexdigest(),
        }
    else:
        cleaned = {
            k: v
            for k, v in part.items()
            if k not in {"_no_save", "_cache_boundary", "cache_control"}
        }
        payload = cleaned
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _message_text_preview(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _normalize_system_identity(system_messages: list[dict[str, Any]]) -> str:
    texts = [_message_text_preview(m) for m in system_messages]
    joined = "\n\n".join(t for t in texts if t.strip())
    return _WS_RE.sub("", joined)


@dataclass(frozen=True)
class _UserOrdinalMeta:
    user_ordinal: int
    is_ephemeral: bool
    durable_part_fps: tuple[str, ...]
    durable_part_indices: tuple[int, ...]


@dataclass(frozen=True)
class _EphemeralNonUserMeta:
    preceding_user_ordinal: int
    role: str
    text_fp: str


@dataclass
class AgyRequestMeta:
    user_metas: list[_UserOrdinalMeta]
    ephemeral_non_users: list[_EphemeralNonUserMeta]
    boundary_fp: str


def _is_silent_reply_envelope(visible: str) -> bool:
    """Return whether visible assistant text is a valid silent or empty reply envelope."""
    if not visible or "{" not in visible:
        return False
    envelope = ReplyEnvelope()
    try:
        events = [*envelope.feed(visible), *envelope.finish()]
    except EnvelopeError:
        return False
    choice: str | None = None
    public_parts: list[str] = []
    for item in events:
        if item.kind == "decision":
            choice = item.choice
        elif item.kind == "text" and item.text:
            public_parts.append(item.text)
    return choice in {"silent", "wait", "end"} and not "".join(public_parts).strip()


def extract_agy_request_meta(
    raw_messages: list[dict[str, Any]],
    model: str | None,
    *,
    normalize_history_images: bool = False,
) -> AgyRequestMeta | None:
    """Snapshot durable vs ephemeral structure before request-local flags are stripped."""
    if not is_agy_cli_model(model):
        return None

    user_metas: list[_UserOrdinalMeta] = []
    ephemeral_non_users: list[_EphemeralNonUserMeta] = []
    boundary_hashes: list[str] = []

    reborn_remaining = 0
    user_ordinal = 0
    for msg in raw_messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        if role == "system":
            continue

        preview = _message_text_preview(msg)
        if role == "user" and "<reborn_route " in preview:
            reborn_remaining = 4

        is_ephemeral = bool(msg.get("_no_save")) or reborn_remaining > 0
        if reborn_remaining > 0:
            reborn_remaining -= 1

        has_boundary = bool(msg.get("_cache_boundary"))
        content = msg.get("content")
        if isinstance(content, list):
            has_boundary = has_boundary or any(
                isinstance(p, dict) and bool(p.get("_cache_boundary")) for p in content
            )
        if has_boundary:
            boundary_hashes.append(
                hashlib.sha256(f"{role}:{preview}".encode()).hexdigest()
            )

        if role == "user":
            fps: list[str] = []
            indices: list[int] = []
            if isinstance(content, str):
                fps.append(
                    _part_fingerprint(
                        {"type": "text", "text": content},
                        normalize_history_images=normalize_history_images,
                    )
                )
                indices.append(0)
            elif isinstance(content, list):
                attachment_spans = (
                    {
                        start: end
                        for start, end, _kind in history_visual_attachments(content)
                    }
                    if normalize_history_images
                    else {}
                )
                idx = 0
                while idx < len(content):
                    if idx in attachment_spans:
                        span_end = attachment_spans[idx]
                        if not any(
                            isinstance(p, dict) and p.get("_no_save")
                            for p in content[idx:span_end]
                        ):
                            fps.append(_HISTORY_VISUAL_PRESENT_FP)
                            indices.append(idx)
                        idx = span_end
                        continue
                    part = content[idx]
                    if isinstance(part, dict) and not part.get("_no_save"):
                        fps.append(
                            _part_fingerprint(
                                part,
                                normalize_history_images=normalize_history_images,
                            )
                        )
                        indices.append(idx)
                    idx += 1
            user_metas.append(
                _UserOrdinalMeta(
                    user_ordinal=user_ordinal,
                    is_ephemeral=is_ephemeral,
                    durable_part_fps=tuple(fps),
                    durable_part_indices=tuple(indices),
                )
            )
            user_ordinal += 1
        elif is_ephemeral:
            text_fp = hashlib.sha256(preview.encode("utf-8")).hexdigest()
            ephemeral_non_users.append(
                _EphemeralNonUserMeta(
                    preceding_user_ordinal=user_ordinal,
                    role=role,
                    text_fp=text_fp,
                )
            )

    boundary_fp = "|".join(boundary_hashes)
    return AgyRequestMeta(
        user_metas=user_metas,
        ephemeral_non_users=ephemeral_non_users,
        boundary_fp=boundary_fp,
    )


@dataclass
class _RollbackSnapshot:
    wire_history: tuple[dict[str, Any], ...]
    confirmed_user_parts: list[tuple[str, ...]]
    last_turn_user_parts: list[tuple[str, ...]]
    delivered_anchored_fps: set[str]
    boundary_fp: str
    turn_count: int
    last_was_silent: bool


@dataclass
class _SessionEntry:
    system_norm: str
    # Session-owned prefix. Requests always receive separate dictionaries.
    wire_history: tuple[dict[str, Any], ...]
    confirmed_user_parts: list[tuple[str, ...]]
    last_turn_user_parts: list[tuple[str, ...]]
    delivered_anchored_fps: set[str] = field(default_factory=set)
    pending_tool_call_ids: list[str] = field(default_factory=list)
    rollback_snapshot: _RollbackSnapshot | None = None
    boundary_fp: str = ""
    turn_count: int = 0
    last_was_silent: bool = False
    last_used_mono: float = field(default_factory=time.monotonic)


@dataclass
class AgyPreparedPlan:
    session_key: tuple[str, str, str, str]
    system_norm: str
    wire_non_system_sent: list[dict[str, Any]]
    next_confirmed_user_parts: list[tuple[str, ...]]
    next_last_turn_user_parts: list[tuple[str, ...]]
    next_delivered_anchored_fps: set[str]
    rollback_snapshot: _RollbackSnapshot | None
    boundary_fp: str
    next_turn_count: int


@dataclass
class _PayloadBinding:
    meta: AgyRequestMeta
    sanitized_template: list[dict[str, Any]] | None = None


def build_raw_assistant_wire_message(
    completion: ChatCompletion,
    reasoning_content: str | None,
) -> tuple[dict[str, Any] | None, list[str], bool]:
    """Build uncleaned OpenAI wire assistant message matching agy-bridge's expectedMessages."""
    if not completion.choices:
        return None, [], False
    choice_msg = completion.choices[0].message
    raw_content = choice_msg.content
    tcs_raw = choice_msg.tool_calls or []
    tool_calls: list[dict[str, Any]] = []
    pending_ids: list[str] = []
    for tc in tcs_raw:
        fn = getattr(tc, "function", None)
        fn_name = getattr(fn, "name", None) if fn is not None else None
        if not fn_name:
            continue
        tc_id = str(getattr(tc, "id", "") or "")
        raw_args = getattr(fn, "arguments", None)
        args_str = raw_args if isinstance(raw_args, str) and raw_args != "" else "{}"
        tool_calls.append(
            {
                "id": tc_id,
                "type": "function",
                "function": {"name": fn_name, "arguments": args_str},
            }
        )
        if tc_id:
            pending_ids.append(tc_id)

    content_empty = raw_content is None or raw_content == "" or raw_content == []
    if content_empty and not tool_calls:
        if not reasoning_content:
            return None, [], True
        wire_msg: dict[str, Any] = {
            "role": "assistant",
            "content": "",
            "reasoning_content": reasoning_content,
        }
        return wire_msg, [], True

    wire_msg = {
        "role": "assistant",
        "content": None if (content_empty and tool_calls) else raw_content,
    }
    if reasoning_content is not None:
        wire_msg["reasoning_content"] = reasoning_content
    if tool_calls:
        wire_msg["tool_calls"] = tool_calls

    raw_text = raw_content if isinstance(raw_content, str) else ""
    visible = _THINK_TAG_RE.sub("", raw_text).strip()
    is_silent = not pending_ids and (
        not visible
        or "<participation:silent>" in visible
        or _is_silent_reply_envelope(visible)
    )
    return wire_msg, pending_ids, is_silent


def _prepend_parts_to_user_message(
    user_msg: dict[str, Any],
    extra_parts: list[dict[str, Any]],
) -> dict[str, Any]:
    if not extra_parts:
        return user_msg
    content = user_msg.get("content")
    if isinstance(content, str):
        merged = [*copy.deepcopy(extra_parts), {"type": "text", "text": content}]
    elif isinstance(content, list):
        merged = [*copy.deepcopy(extra_parts), *copy.deepcopy(content)]
    else:
        merged = copy.deepcopy(extra_parts)
    return {**user_msg, "content": merged}


def _extract_anchored_suffix_parts(
    wire_user_msg: dict[str, Any],
    user_meta: _UserOrdinalMeta,
    base_len: int,
    delivered_fps: set[str],
) -> tuple[list[dict[str, Any]], set[str]]:
    """Extract newly anchored content blocks appended after base_len on a historical user message."""
    if len(user_meta.durable_part_fps) <= base_len:
        return [], set()
    content = wire_user_msg.get("content")
    if not isinstance(content, list):
        return [], set()
    new_parts: list[dict[str, Any]] = []
    new_fps: set[str] = set()
    for pos in range(base_len, len(user_meta.durable_part_fps)):
        fp = user_meta.durable_part_fps[pos]
        if fp in delivered_fps or fp in new_fps:
            continue
        wire_idx = user_meta.durable_part_indices[pos]
        if 0 <= wire_idx < len(content) and isinstance(content[wire_idx], dict):
            new_parts.append(copy.deepcopy(content[wire_idx]))
            new_fps.add(fp)
    return new_parts, new_fps


class AgyCliSessionManager:
    """Maintains per-conversation wire history continuity for Magpie agy-cli sessions."""

    def __init__(self) -> None:
        self._sessions: OrderedDict[tuple[str, str, str, str], _SessionEntry] = (
            OrderedDict()
        )
        self._payload_bindings: OrderedDict[int, _PayloadBinding] = OrderedDict()

    def bind_payload_meta(
        self, payloads: dict[str, Any], meta: AgyRequestMeta | None
    ) -> None:
        if meta is None:
            return
        key = id(payloads)
        self._payload_bindings.pop(key, None)
        self._payload_bindings[key] = _PayloadBinding(meta=meta)
        while len(self._payload_bindings) > MAX_PAYLOAD_BINDINGS:
            self._payload_bindings.popitem(last=False)

    def release_payload_meta(self, payloads: dict[str, Any]) -> None:
        self._payload_bindings.pop(id(payloads), None)

    def _evict_expired(self, now: float) -> None:
        expired = [
            k
            for k, entry in self._sessions.items()
            if now - entry.last_used_mono > SESSION_TTL_SECONDS
        ]
        for k in expired:
            self._sessions.pop(k, None)

    @staticmethod
    def _annotate_sanitized_messages(
        non_system: list[dict[str, Any]],
        meta: AgyRequestMeta,
    ) -> tuple[list[bool], dict[int, int]]:
        """Return (is_ephemeral_flags, user_ordinal_to_msg_index) over non_system messages."""
        is_ephemeral = [False] * len(non_system)
        user_ord_to_idx: dict[int, int] = {}
        pending_ephemeral_by_ord: dict[int, list[_EphemeralNonUserMeta]] = {}
        for item in meta.ephemeral_non_users:
            pending_ephemeral_by_ord.setdefault(item.preceding_user_ordinal, []).append(
                item
            )

        cur_user_ord = 0
        for idx, msg in enumerate(non_system):
            role = str(msg.get("role") or "")
            if role == "user":
                if cur_user_ord < len(meta.user_metas):
                    um = meta.user_metas[cur_user_ord]
                    is_ephemeral[idx] = um.is_ephemeral
                    user_ord_to_idx[cur_user_ord] = idx
                cur_user_ord += 1
            else:
                candidates = pending_ephemeral_by_ord.get(cur_user_ord)
                if candidates:
                    text_fp = hashlib.sha256(
                        _message_text_preview(msg).encode("utf-8")
                    ).hexdigest()
                    for c_idx, cand in enumerate(candidates):
                        if cand.role == role and cand.text_fp == text_fp:
                            is_ephemeral[idx] = True
                            candidates.pop(c_idx)
                            break
        return is_ephemeral, user_ord_to_idx

    def prepare_request(
        self,
        payloads: dict[str, Any],
        *,
        conversation_id: str | None,
        authoritative_epoch: str | None = None,
        binding_payloads: dict[str, Any] | None = None,
    ) -> AgyPreparedPlan | None:
        model = str(payloads.get("model") or "")
        if not conversation_id or not is_agy_cli_model(model):
            return None

        binding = self._payload_bindings.get(
            id(binding_payloads if binding_payloads is not None else payloads)
        )
        if binding is None:
            return None
        if binding.sanitized_template is None:
            binding.sanitized_template = copy.deepcopy(payloads.get("messages") or [])
        else:
            payloads["messages"] = copy.deepcopy(binding.sanitized_template)

        messages: list[dict[str, Any]] = payloads.get("messages") or []
        if not messages:
            return None

        sys_end = 0
        while sys_end < len(messages) and messages[sys_end].get("role") == "system":
            sys_end += 1
        system_msgs = messages[:sys_end]
        non_system = messages[sys_end:]
        if not non_system:
            return None

        system_norm = _normalize_system_identity(system_msgs)
        cid_key = str(conversation_id)
        epoch_token = str(authoritative_epoch or "")
        if epoch_token:
            stale_keys = [
                key
                for key in self._sessions
                if key[0] == cid_key and key[1] != epoch_token
            ]
            for key in stale_keys:
                self._sessions.pop(key, None)
        session_key = (
            cid_key,
            epoch_token,
            system_norm,
            model.strip().lower(),
        )
        now = time.monotonic()
        self._evict_expired(now)

        meta = binding.meta
        is_ephemeral, user_ord_to_idx = self._annotate_sanitized_messages(
            non_system, meta
        )
        durable_users = [
            um
            for um in meta.user_metas
            if not um.is_ephemeral and um.user_ordinal in user_ord_to_idx
        ]

        entry = self._sessions.get(session_key)

        # 1. Check active tool-call continuation / terminal-tool steer
        if entry is not None and entry.pending_tool_call_ids:
            pending_set = set(entry.pending_tool_call_ids)
            match_assistant_idx: int | None = None
            for idx in range(len(non_system) - 1, -1, -1):
                msg = non_system[idx]
                if msg.get("role") != "assistant" or not msg.get("tool_calls"):
                    continue
                ids = [
                    str(tc.get("id") or "")
                    for tc in (msg.get("tool_calls") or [])
                    if isinstance(tc, dict)
                ]
                if ids == entry.pending_tool_call_ids:
                    match_assistant_idx = idx
                    break

            if (
                match_assistant_idx is not None
                and entry.boundary_fp == meta.boundary_fp
            ):
                after_slice = [
                    copy.deepcopy(non_system[i])
                    for i in range(match_assistant_idx + 1, len(non_system))
                    if not is_ephemeral[i]
                ]
                answered = {
                    str(m.get("tool_call_id") or "")
                    for m in after_slice
                    if m.get("role") == "tool"
                }
                if pending_set.issubset(answered) and after_slice:
                    prefix_ok = len(durable_users) >= len(
                        entry.confirmed_user_parts
                    ) and all(
                        _user_part_prefix_matches(
                            entry.confirmed_user_parts[k],
                            durable_users[k].durable_part_fps,
                        )
                        for k in range(len(entry.confirmed_user_parts))
                    )
                    if prefix_ok:
                        new_anchored_parts: list[dict[str, Any]] = []
                        new_anchored_fps: set[str] = set()
                        has_tail_user = any(
                            m.get("role") == "user" for m in after_slice
                        )
                        if has_tail_user:
                            for k, base_fps in enumerate(entry.confirmed_user_parts):
                                u_meta = durable_users[k]
                                u_wire = non_system[
                                    user_ord_to_idx[u_meta.user_ordinal]
                                ]
                                parts_k, fps_k = _extract_anchored_suffix_parts(
                                    u_wire,
                                    u_meta,
                                    len(base_fps),
                                    entry.delivered_anchored_fps | new_anchored_fps,
                                )
                                new_anchored_parts.extend(parts_k)
                                new_anchored_fps.update(fps_k)
                            if new_anchored_parts:
                                for i, m in enumerate(after_slice):
                                    if m.get("role") == "user":
                                        after_slice[i] = _prepend_parts_to_user_message(
                                            m, new_anchored_parts
                                        )
                                        break

                        rewritten_non_sys = [
                            *copy.deepcopy(entry.wire_history),
                            *after_slice,
                        ]
                        payloads["messages"] = [*system_msgs, *rewritten_non_sys]

                        tail_durable_users = [
                            um.durable_part_fps
                            for um in durable_users
                            if user_ord_to_idx[um.user_ordinal] > match_assistant_idx
                        ]
                        if has_tail_user and any(
                            user_ord_to_idx[um.user_ordinal] > match_assistant_idx
                            and user_ord_to_idx[um.user_ordinal] == len(non_system) - 1
                            for um in durable_users
                        ):
                            next_confirmed = [
                                *entry.confirmed_user_parts,
                                *entry.last_turn_user_parts,
                                *tail_durable_users[:-1],
                            ]
                            next_last = tail_durable_users[-1:]
                        else:
                            next_confirmed = list(entry.confirmed_user_parts)
                            next_last = [
                                *entry.last_turn_user_parts,
                                *tail_durable_users,
                            ]

                        return AgyPreparedPlan(
                            session_key=session_key,
                            system_norm=system_norm,
                            wire_non_system_sent=rewritten_non_sys,
                            next_confirmed_user_parts=next_confirmed,
                            next_last_turn_user_parts=next_last,
                            next_delivered_anchored_fps=entry.delivered_anchored_fps
                            | new_anchored_fps,
                            rollback_snapshot=entry.rollback_snapshot,
                            boundary_fp=meta.boundary_fp,
                            next_turn_count=entry.turn_count + 1,
                        )

            # Unanswered pending tool call from an aborted turn -> roll back to pre-turn snapshot
            if entry.rollback_snapshot is not None:
                snap = entry.rollback_snapshot
                entry = _SessionEntry(
                    system_norm=system_norm,
                    wire_history=snap.wire_history,
                    confirmed_user_parts=list(snap.confirmed_user_parts),
                    last_turn_user_parts=list(snap.last_turn_user_parts),
                    delivered_anchored_fps=set(snap.delivered_anchored_fps),
                    pending_tool_call_ids=[],
                    rollback_snapshot=None,
                    boundary_fp=snap.boundary_fp,
                    turn_count=snap.turn_count,
                    last_was_silent=True,
                    last_used_mono=now,
                )
                self._sessions[session_key] = entry
            else:
                self._sessions.pop(session_key, None)
                entry = None

        # 2. Cross-turn session continuation
        if (
            entry is not None
            and not entry.pending_tool_call_ids
            and entry.boundary_fp == meta.boundary_fp
            and durable_users
            and non_system[-1].get("role") == "user"
            and not is_ephemeral[-1]
        ):
            prior_users = durable_users[:-1]
            cur_user = durable_users[-1]

            is_reset = (
                entry.turn_count >= 1
                and not entry.last_was_silent
                and len(prior_users) == 0
                and len(entry.last_turn_user_parts) > 0
            )
            prefix_matches = (
                not is_reset
                and len(prior_users) >= len(entry.confirmed_user_parts)
                and all(
                    _user_part_prefix_matches(
                        entry.confirmed_user_parts[k],
                        prior_users[k].durable_part_fps,
                    )
                    for k in range(len(entry.confirmed_user_parts))
                )
            )
            if prefix_matches:
                rem = prior_users[len(entry.confirmed_user_parts) :]
                last_len = len(entry.last_turn_user_parts)
                last_persisted = (
                    last_len > 0
                    and len(rem) >= last_len
                    and all(
                        _user_part_prefix_matches(
                            entry.last_turn_user_parts[j],
                            rem[j].durable_part_fps,
                        )
                        for j in range(last_len)
                    )
                )
                if last_persisted or entry.last_was_silent or last_len == 0:
                    consumed_rem = last_len if last_persisted else 0
                    already_sent_prior = prior_users[
                        : len(entry.confirmed_user_parts) + consumed_rem
                    ]
                    already_sent_base_fps: list[tuple[str, ...]] = [
                        *entry.confirmed_user_parts,
                        *(entry.last_turn_user_parts if last_persisted else []),
                    ]
                    unseen_prior_users = rem[consumed_rem:]

                    new_anchored_parts = []
                    new_anchored_fps = set()
                    for u_meta, base_fps in zip(
                        already_sent_prior, already_sent_base_fps
                    ):
                        u_wire = non_system[user_ord_to_idx[u_meta.user_ordinal]]
                        parts_k, fps_k = _extract_anchored_suffix_parts(
                            u_wire,
                            u_meta,
                            len(base_fps),
                            entry.delivered_anchored_fps | new_anchored_fps,
                        )
                        new_anchored_parts.extend(parts_k)
                        new_anchored_fps.update(fps_k)

                    tail_msgs: list[dict[str, Any]] = [
                        copy.deepcopy(non_system[user_ord_to_idx[u.user_ordinal]])
                        for u in unseen_prior_users
                    ]
                    cur_wire = copy.deepcopy(
                        non_system[user_ord_to_idx[cur_user.user_ordinal]]
                    )
                    tail_msgs.append(cur_wire)
                    if new_anchored_parts:
                        tail_msgs[0] = _prepend_parts_to_user_message(
                            tail_msgs[0], new_anchored_parts
                        )

                    rewritten_non_sys = [
                        *copy.deepcopy(entry.wire_history),
                        *tail_msgs,
                    ]
                    payloads["messages"] = [*system_msgs, *rewritten_non_sys]

                    next_confirmed = [
                        *already_sent_base_fps,
                        *[u.durable_part_fps for u in unseen_prior_users],
                    ]
                    rollback = _RollbackSnapshot(
                        wire_history=entry.wire_history,
                        confirmed_user_parts=list(entry.confirmed_user_parts),
                        last_turn_user_parts=list(entry.last_turn_user_parts),
                        delivered_anchored_fps=set(entry.delivered_anchored_fps),
                        boundary_fp=entry.boundary_fp,
                        turn_count=entry.turn_count,
                        last_was_silent=entry.last_was_silent,
                    )
                    return AgyPreparedPlan(
                        session_key=session_key,
                        system_norm=system_norm,
                        wire_non_system_sent=rewritten_non_sys,
                        next_confirmed_user_parts=next_confirmed,
                        next_last_turn_user_parts=[cur_user.durable_part_fps],
                        next_delivered_anchored_fps=entry.delivered_anchored_fps
                        | new_anchored_fps,
                        rollback_snapshot=rollback,
                        boundary_fp=meta.boundary_fp,
                        next_turn_count=entry.turn_count + 1,
                    )

        # 3. Fresh bootstrap (cold start, /reset, or post-compaction)
        self._sessions.pop(session_key, None)
        if (
            durable_users
            and non_system[-1].get("role") == "user"
            and not is_ephemeral[-1]
        ):
            prior_fps = [u.durable_part_fps for u in durable_users[:-1]]
            last_fps = [durable_users[-1].durable_part_fps]
        else:
            prior_fps = [u.durable_part_fps for u in durable_users]
            last_fps = []

        return AgyPreparedPlan(
            session_key=session_key,
            system_norm=system_norm,
            wire_non_system_sent=copy.deepcopy(non_system),
            next_confirmed_user_parts=prior_fps,
            next_last_turn_user_parts=last_fps,
            next_delivered_anchored_fps=set(),
            rollback_snapshot=None,
            boundary_fp=meta.boundary_fp,
            next_turn_count=1,
        )

    def commit_response(
        self,
        plan: AgyPreparedPlan | None,
        completion: ChatCompletion,
        reasoning_content: str | None,
    ) -> None:
        if plan is None:
            return
        raw_assistant, pending_ids, is_silent = build_raw_assistant_wire_message(
            completion, reasoning_content
        )
        if raw_assistant is None:
            return

        entry = _SessionEntry(
            system_norm=plan.system_norm,
            wire_history=(*copy.deepcopy(plan.wire_non_system_sent), raw_assistant),
            confirmed_user_parts=list(plan.next_confirmed_user_parts),
            last_turn_user_parts=list(plan.next_last_turn_user_parts),
            delivered_anchored_fps=set(plan.next_delivered_anchored_fps),
            pending_tool_call_ids=pending_ids,
            rollback_snapshot=plan.rollback_snapshot if pending_ids else None,
            boundary_fp=plan.boundary_fp,
            turn_count=plan.next_turn_count,
            last_was_silent=is_silent,
            last_used_mono=time.monotonic(),
        )
        self._sessions.pop(plan.session_key, None)
        self._sessions[plan.session_key] = entry
        while len(self._sessions) > MAX_SESSIONS:
            self._sessions.popitem(last=False)
