"""Exact native-history provenance under the existing source authority."""

import asyncio
import copy
import hashlib
import inspect
import json
import re
import secrets
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass, field

from sqlalchemy import case, func, select, text, tuple_

from astrbot.core.agent.message import (
    CheckpointData,
    HistorySourceBinding,
    Message,
    SourceReference,
    TextPart,
)
from astrbot.core.db.po import (
    SourceHead,
    SourceRevision,
)
from astrbot.core.provider.modalities import _HISTORY_IMAGE

from ..source_manager import _UniqueChecksList
from .authority import SourceSnapshotChanged
from .evidence import PreparedCompanionInput, extends_preparation
from .read_cache import CompanionReadCache, ScopeKey
from .soul.service import get_companion_turn_context

MAX_TRACKED_CONVERSATIONS = 256
_MAX_VERIFIED_REF_MEMOS = 64
_MAX_VERIFIED_REFS_PER_MEMO = 8_192
_REQUIRED_GLOBAL_CAS_TRIGGERS = frozenset(
    f"tr_cas_{tbl}_{op}"
    for tbl in (
        "preferences",
        "source_heads",
        "source_revisions",
        "companion_heads",
        "companion_revisions",
        "personas",
        "external_source_heads",
        "external_source_revisions",
        "external_source_observations",
        "external_source_fetches",
        "external_source_grants",
        "external_source_media",
        "companion_vector_jobs",
        "history_summary_parts",
        "history_summary_chunks",
    )
    for op in ("insert", "update", "delete")
)
_REQUIRED_NATIVE_CAS_TRIGGERS = frozenset(
    f"tr_cas_{tbl}_{op}"
    for tbl in ("preferences", "source_heads", "source_revisions", "personas")
    for op in ("insert", "update", "delete")
)
_REQUIRED_REPLAY_CAS_TRIGGERS = _REQUIRED_GLOBAL_CAS_TRIGGERS - frozenset(
    f"tr_cas_companion_vector_jobs_{op}" for op in ("insert", "update", "delete")
)
_SQLITE_IN_CHUNK = 300
_PRIVACY_SCRUB_ACTIONS = frozenset(
    {
        "redact",
        "scrub",
        "revoke",
        "retract",
        "forget",
        "delete",
        "scope_narrow",
        "scope_narrowing",
    }
)


def _lineage_size(value) -> int:
    """Include strong references to immutable citation roots in the cache budget."""
    roots, native, external = value
    seen = set()
    size = 96 * len(native) + 200 * len(external) + 8 * len(roots)
    for node in roots:
        while node is not None and id(node) not in seen:
            seen.add(id(node))
            size += 128 + 96 * len(node._refs) + 200 * len(node._external_refs)
            node = node.base
    return size


@dataclass(slots=True)
class _PreflightHistorySnapshot:
    sqlite_stamp: tuple
    scope: str | None
    persona: str | None
    conversation_id: str | None
    scope_epoch: int
    prepared: object
    replacement: object
    msg_ids: tuple[int, ...]
    binding_ids: tuple[int, ...]
    injected: frozenset
    core: frozenset
    journal: frozenset
    adjacent: frozenset
    group_word_refs: object
    desk_hub_version: object
    references: frozenset
    external: frozenset
    live_external: frozenset
    result: list
    checked: dict
    live_allowed: dict
    external_allowed: dict
    native_authorized: bool
    timeline_verified: object
    binding_permissions: dict = field(default_factory=dict)


@dataclass(slots=True)
class _VerifiedRefMemo:
    """Authority-version-gated positive verdicts for immutable historical refs."""

    native_authority_version: int
    replay_authority_version: int
    native_ok: set[tuple[str, str]] = field(default_factory=set)
    ext_ok: set[SourceReference] = field(default_factory=set)
    timeline_entries: dict[
        tuple[str, str],
        tuple[str, str, str | None, str, float | int, str | None] | None,
    ] = field(default_factory=dict)


@dataclass(slots=True)
class _AuthorityEpochEntry:
    scope: str | None
    persona_id: str | None
    epoch: int
    exposed_native: set[tuple[str, str]]
    exposed_external: set[SourceReference]
    exposed_prefix_keys: tuple[str, ...] = ()
    exposed_injected: set[SourceReference] = field(default_factory=set)


def _durable_message_prefix_key(message: Message) -> str:
    """Return a stable identity for the durable portion of one history message.

    Provider-only parts are deliberately omitted.  Non-text content is represented
    by its type and count so volatile media URLs do not invalidate a cache after
    persistence compacts or re-owns those media references.
    """
    content = message.content
    if isinstance(content, list):
        content = [
            (
                ("image_url",)
                if isinstance(part, TextPart) and part.text == _HISTORY_IMAGE
                else (part.type, part.text)
            )
            if isinstance(part, TextPart)
            else (part.type,)
            for part in content
            if not getattr(part, "_no_save", False)
        ]
    elif isinstance(content, CheckpointData):
        content = content.id

    tool_calls = _message_fingerprint_calls(message)
    payload = (
        message.role,
        message.tool_call_id or "",
        tool_calls,
        content,
    )
    encoded = json.dumps(payload, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _message_fingerprint_calls(message):
    """Return ``(id, function name)`` pairs for dict or object tool calls."""
    calls = []
    for tool_call in message.tool_calls or ():
        if isinstance(tool_call, dict):
            function = tool_call.get("function") or {}
            calls.append(
                (
                    tool_call.get("id"),
                    function.get("name")
                    if isinstance(function, dict)
                    else getattr(function, "name", None),
                )
            )
        else:
            calls.append((tool_call.id, tool_call.function.name))
    return calls


def without_private_plan_calls(messages):
    """Drop private calls and their matching results outside the live tool loop."""
    private_ids = set()
    kept = []
    for message in messages:
        if message.role != "tool":
            private_ids.clear()
        if message.role == "assistant" and message.tool_calls:
            calls = _message_fingerprint_calls(message)
            private_ids.update(
                key for key, name in calls if name == "memory_companion_thread"
            )
            if private_ids:
                remaining = [
                    call
                    for call, (key, _) in zip(message.tool_calls, calls)
                    if key not in private_ids
                ]
                if not remaining and not message.content:
                    continue
                message = copy.copy(message)
                message.tool_calls = remaining or None
        if message.role == "tool" and message.tool_call_id in private_ids:
            continue
        kept.append(message)
    return kept


def _drop_stale_group_words(messages, invalid):
    """Omit only transient contact material, leaving unrelated chat and tools intact."""
    if not invalid:
        return messages

    def prune(rows):
        kept = []
        for row in rows:
            if row in invalid:
                continue
            if isinstance(row, dict) and isinstance(row.get("own_group_replies"), list):
                words = [w for w in row["own_group_replies"] if w not in invalid]
                if not words:
                    continue
                row = {**row, "own_group_replies": words}
            kept.append(row)
        return kept

    projected = messages
    for i, message in enumerate(messages):
        content = message.content
        for pos, part in enumerate(content if isinstance(content, list) else [content]):
            if message.role != "tool" and not (
                isinstance(part, TextPart) and part._no_save
            ):
                continue
            raw = part.text if isinstance(part, TextPart) else part
            if not isinstance(raw, str) or "own_words" not in raw:
                continue
            if message.role == "tool":
                try:
                    data = json.loads(raw)
                except ValueError:
                    if '"verified_contacts"' not in raw:
                        continue
                    fresh = "{}"
                else:
                    if not isinstance(data, dict) or not isinstance(
                        data.get("verified_contacts"), list
                    ):
                        continue
                    data["verified_contacts"] = prune(data["verified_contacts"])
                    if not data["verified_contacts"]:
                        data.pop("verified_contacts")
                        data.pop("contact_context", None)
                    fresh = json.dumps(data, ensure_ascii=False)
            else:
                if '"own_group_replies"' not in raw:
                    continue
                prefix, _, body = raw.rpartition("\n")
                try:
                    rows = json.loads(body)
                except ValueError:
                    rows = []
                kept = prune(rows) if isinstance(rows, list) else []
                fresh = (
                    prefix + "\n" + json.dumps(kept, ensure_ascii=False) if kept else ""
                )
            if projected is messages:
                projected = list(messages)
            if projected[i] is message:
                projected[i] = message.model_copy()
                if isinstance(content, list):
                    projected[i].content = list(content)
            if isinstance(content, list):
                projected[i].content[pos] = (
                    part.model_copy(update={"text": fresh})
                    if isinstance(part, TextPart)
                    else fresh
                )
            else:
                projected[i].content = fresh
    return projected


_VERIFIED_CONTACTS_KEY_RE = re.compile(r'"verified_contacts"\s*:')


def _refresh_contact_history(messages):
    """Keep contact evidence live-only without changing the canonical tool exchange."""
    latest = next(
        (i for i in range(len(messages) - 1, -1, -1) if messages[i].role == "user"), 0
    )
    if latest:
        head = messages[:latest]
        prefix = without_private_plan_calls(head)
        if len(prefix) != len(head) or any(
            a is not b for a, b in zip(prefix, head)
        ):
            messages = prefix + messages[latest:]
            latest = len(prefix)
    projected = messages
    call_ids = set()
    for i in range(latest):
        message = messages[i]
        if message.role == "assistant":
            call_ids = {
                key
                for key, name in _message_fingerprint_calls(message)
                if key and name in ("memory_companion_recall", "search_qq_chat_history")
            }
            continue
        if message.role != "tool" or message.tool_call_id not in call_ids:
            continue
        # A result may also carry valid same-window memories. Only discard
        # the transient cross-window projection, which has a different scope.
        content = message.content
        parts = content if isinstance(content, list) else [content]
        for pos, part in enumerate(parts):
            raw = part.text if isinstance(part, TextPart) else part
            if (
                not isinstance(raw, str)
                or '"verified_contacts"' not in raw
                or not raw.lstrip().startswith("{")
                or _VERIFIED_CONTACTS_KEY_RE.search(raw) is None
            ):
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(data, dict) or "verified_contacts" not in data:
                continue
            del data["verified_contacts"]
            data["contact_context"] = (
                "Historical lookup. Recall again for current contacts."
            )
            fresh = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            if projected is messages:
                projected = list(messages)
            if projected[i] is message:
                projected[i] = message.model_copy()
                if isinstance(content, list):
                    projected[i].content = list(content)
            if isinstance(content, list):
                projected[i].content[pos] = (
                    part.model_copy(update={"text": fresh})
                    if isinstance(part, TextPart)
                    else fresh
                )
            else:
                projected[i].content = fresh
    return projected


def filter_history_messages(messages, allowed):
    """Project allowed messages while keeping a tool call and its replies together.

    Args:
        messages: Canonical message sequence.
        allowed: Mutable inclusion flags, one for each message.

    Returns:
        The original sequence or a provider-only filtered view.
    """
    index = 0
    while index < len(messages):
        end = index + 1
        if messages[index].role == "assistant" and messages[index].tool_calls:
            while end < len(messages) and messages[end].role == "tool":
                end += 1
            if not all(allowed[index:end]):
                # A stripped tool call takes every paired reply with it so
                # no orphaned tool result reaches the provider.
                allowed[index:end] = [False] * (end - index)
        index = end
    # A tool reply without a surviving preceding tool call in the same turn
    # is an orphan (legacy context, interleaved denial or sliced window).
    open_calls: set[str] = set()
    for position, message in enumerate(messages):
        if message.role == "assistant" and allowed[position]:
            open_calls = {
                call_id
                for call_id in (call[0] for call in _message_fingerprint_calls(message))
                if call_id
            }
        elif message.role == "tool":
            if not open_calls or (message.tool_call_id or "") not in open_calls:
                allowed[position] = False
        else:
            open_calls = set()
    return (
        messages
        if all(allowed)
        else [message for message, permitted in zip(messages, allowed) if permitted]
    )


class StaleInjectedEvidenceError(ValueError):
    """Raised when an injected optional memory/dossier/core revision changed mid-turn."""


class HistorySources:
    """Bind new records without relabeling legacy context or caching permissions."""

    def __init__(self, authority):
        self.authority = authority
        self.sources = authority.sources
        self.database = authority.database
        self._boot_nonce = secrets.token_hex(3)
        self._authority_epochs: OrderedDict[str, _AuthorityEpochEntry] = OrderedDict()
        self._read_cache = CompanionReadCache(projection_ttl_s=3.0)
        self._verified_ref_memos: OrderedDict[tuple, _VerifiedRefMemo] = OrderedDict()
        self._verified_memo_schemas: OrderedDict[tuple, int] = OrderedDict()
        self._verified_trigger_schema: int | None = None
        self._verified_native_stamp_ok: bool = False
        self._verified_replay_stamp_ok: bool = False

    async def _verified_authority_version(
        self, session
    ) -> tuple[int, int, int, int] | None:
        """Read authority and schema versions from the same SQLite snapshot.

        Args:
            session: Pinned source-validation session.

        Returns:
            ``(global_ver, native_ver, replay_ver, schema_ver)``, or ``None`` if
            reuse cannot be proven. Unmigrated databases without the split stamp
            tables or trigger bodies fall back cleanly to ``global_ver``.
        """
        try:
            row = None
            has_split_tables = True
            try:
                row = (
                    await session.execute(
                        text(
                            "SELECT "
                            "(SELECT version FROM _companion_authority_stamp WHERE id = 1), "
                            "(SELECT version FROM _companion_native_authority_stamp WHERE id = 1), "
                            "(SELECT version FROM _companion_replay_authority_stamp WHERE id = 1), "
                            "(SELECT schema_version FROM pragma_schema_version)"
                        )
                    )
                ).one_or_none()
            except Exception:
                has_split_tables = False
                row = (
                    await session.execute(
                        text(
                            "SELECT version, (SELECT schema_version FROM pragma_schema_version) "
                            "FROM _companion_authority_stamp WHERE id = 1"
                        )
                    )
                ).one_or_none()
            if row is None:
                return None
            if has_split_tables:
                global_ver, raw_native_ver, raw_replay_ver, schema = row
            else:
                global_ver, schema = row
                raw_native_ver = None
                raw_replay_ver = None
            if type(global_ver) is not int or type(schema) is not int:
                return None
            if self._verified_trigger_schema != schema or (
                not has_split_tables
                and (self._verified_native_stamp_ok or self._verified_replay_stamp_ok)
            ):
                trigger_rows = (
                    await session.execute(
                        text(
                            "SELECT name, sql FROM sqlite_master "
                            "WHERE type = 'trigger' AND name LIKE 'tr_cas_%'"
                        )
                    )
                ).all()
                triggers = {name: sql or "" for name, sql in trigger_rows}
                if not _REQUIRED_GLOBAL_CAS_TRIGGERS.issubset(triggers):
                    self._verified_trigger_schema = None
                    self._verified_native_stamp_ok = False
                    self._verified_replay_stamp_ok = False
                    return None
                self._verified_trigger_schema = schema
                self._verified_native_stamp_ok = has_split_tables and all(
                    "_companion_native_authority_stamp" in triggers[name]
                    for name in _REQUIRED_NATIVE_CAS_TRIGGERS
                )
                self._verified_replay_stamp_ok = has_split_tables and all(
                    "_companion_replay_authority_stamp" in triggers[name]
                    for name in _REQUIRED_REPLAY_CAS_TRIGGERS
                )
            eff_native_ver = (
                raw_native_ver
                if (self._verified_native_stamp_ok and type(raw_native_ver) is int)
                else global_ver
            )
            eff_replay_ver = (
                raw_replay_ver
                if (self._verified_replay_stamp_ok and type(raw_replay_ver) is int)
                else global_ver
            )
            return global_ver, eff_native_ver, eff_replay_ver, schema
        except Exception:
            return None

    def _verified_ref_cache_key(
        self,
        event,
        scope: str | None,
        persona: str | None,
        desk_hub_ver: tuple | None,
        ext_policies: dict,
    ) -> tuple | None:
        if not scope or not persona:
            return None
        message_type = event.get_message_type()
        realm = (
            "group"
            if getattr(message_type, "value", message_type) == "GroupMessage"
            else "private"
        )
        ctx = getattr(self.authority, "context", None)
        auth_gen = int(getattr(ctx, "companion_auth_generation", 0) or 0)
        policy_ids = tuple(sorted((ns, id(p)) for ns, p in ext_policies.items()))
        return (
            id(self.database),
            realm,
            scope,
            persona,
            str(event.get_sender_id() or ""),
            str(event.get_self_id() or ""),
            bool(event.get_extra("_companion_history_replay")),
            bool(event.get_extra("_companion_group_replay")),
            bool(event.get_group_id()),
            auth_gen,
            desk_hub_ver,
            policy_ids,
        )

    @staticmethod
    def _callable_accepts_kwarg(fn, name: str) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        if name in params:
            return True
        return any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    def _ext_access_supports_tainted_out(self, fn) -> bool:
        return self._callable_accepts_kwarg(fn, "delivery_tainted_out")

    @staticmethod
    def _extract_timeline_entry(item: object):
        if not isinstance(item, dict):
            return None
        kind = item.get("source_kind")
        if kind not in ("platform_message", "protocol_accepted"):
            return None
        body = item.get("text")
        ts = item.get("occurred_at")
        if not (
            isinstance(body, str)
            and body
            and type(ts) in (float, int)
            and 0 < ts < 253402214400
        ):
            return None
        origin = item.get("origin_source")
        origin_mid = origin.get("message_id") if isinstance(origin, dict) else None
        return (
            kind,
            str(item.get("sender_id")),
            item.get("persona_id"),
            body.strip(),
            ts,
            origin_mid,
        )

    @staticmethod
    def _apply_timeline_entry(event, ref, entry, data: dict) -> None:
        if entry is None:
            return
        kind, sender_id, persona_id, body_stripped, ts, origin_mid = entry
        role = "user" if kind == "platform_message" else "assistant"
        expected_sender = str(
            event.get_sender_id() if role == "user" else event.get_self_id()
        )
        if sender_id != expected_sender:
            return
        if role == "assistant" and persona_id != event.get_extra("_trace_persona_id"):
            return
        data[ref] = (role, body_stripped, ts, origin_mid)

    def _get_verified_ref_memo(
        self,
        cache_key: tuple | None,
        tx_native_ver: int | None,
        tx_replay_ver: int | None,
    ) -> tuple[_VerifiedRefMemo | None, str | None]:
        if cache_key is None or tx_native_ver is None or tx_replay_ver is None:
            return None, "cold"
        memo = self._verified_ref_memos.get(cache_key)
        if memo is None:
            base_key = cache_key[:-1]
            schema = cache_key[-1]
            prev_schema = self._verified_memo_schemas.get(base_key)
            if prev_schema is not None and prev_schema != schema:
                return None, "schema_changed"
            return None, "cold"
        if memo.native_authority_version != tx_native_ver:
            self._verified_ref_memos.pop(cache_key, None)
            return None, "auth_ver"
        miss_reason: str | None = None
        if memo.replay_authority_version != tx_replay_ver:
            memo.ext_ok.clear()
            memo.replay_authority_version = tx_replay_ver
            miss_reason = "replay_auth_ver"
        self._verified_ref_memos.move_to_end(cache_key)
        return memo, miss_reason

    def _update_verified_ref_memo(
        self,
        cache_key: tuple | None,
        tx_native_ver: int | None,
        tx_replay_ver: int | None,
        *,
        native_add: list[tuple[str, str]],
        timeline_add: dict[
            tuple[str, str],
            tuple[str, str, str | None, str, float | int, str | None] | None,
        ],
        ext_add: list[SourceReference],
    ) -> None:
        if cache_key is None or tx_native_ver is None or tx_replay_ver is None:
            return
        if not native_add and not ext_add:
            return
        memo = self._verified_ref_memos.get(cache_key)
        if memo is None or memo.native_authority_version != tx_native_ver:
            memo = _VerifiedRefMemo(
                native_authority_version=tx_native_ver,
                replay_authority_version=tx_replay_ver,
            )
            self._verified_ref_memos[cache_key] = memo
        elif memo.replay_authority_version != tx_replay_ver:
            memo.ext_ok.clear()
            memo.replay_authority_version = tx_replay_ver
        self._verified_ref_memos.move_to_end(cache_key)
        while len(self._verified_ref_memos) > _MAX_VERIFIED_REF_MEMOS:
            self._verified_ref_memos.popitem(last=False)
        base_key = cache_key[:-1]
        self._verified_memo_schemas[base_key] = cache_key[-1]
        self._verified_memo_schemas.move_to_end(base_key)
        while len(self._verified_memo_schemas) > _MAX_VERIFIED_REF_MEMOS:
            self._verified_memo_schemas.popitem(last=False)
        for ref in native_add:
            if len(memo.native_ok) + len(memo.ext_ok) >= _MAX_VERIFIED_REFS_PER_MEMO:
                break
            memo.native_ok.add(ref)
            if ref in timeline_add:
                memo.timeline_entries[ref] = timeline_add[ref]
        for ref in ext_add:
            if len(memo.native_ok) + len(memo.ext_ok) >= _MAX_VERIFIED_REFS_PER_MEMO:
                break
            memo.ext_ok.add(ref)

    def _injected_refs(self, event, prepared):
        """Read exact hook/preparation-bound interpretation dependencies.

        Args:
            event: Actual original current provider/history consumer.
            prepared: Current input retaining the original generation's exact evidence.

        Returns:
            Trusted current injection references. Raw human messages do not
            inherit these references; only consuming generated text does.

        Raises:
            ValueError: The owner/preparation/scope changed after assembly.
        """
        marker = event.get_extra("_companion_injection_sources")
        if marker is None:
            return ()
        if (
            not isinstance(marker, tuple)
            or len(marker) != 3
            or not extends_preparation(prepared, marker[1])
            or marker[0] is not event.get_extra("_companion_hook_owner")
            or not marker[0].active
            or marker[0].context is not self.authority.context
            or getattr(self.authority.context, "companion_hooks", None)
            not in (None, marker[0])
            or not isinstance(marker[2], tuple)
            or any(
                not isinstance(ref, SourceReference)
                or ref.scope != self.sources._scope(event)
                or ref.persona_id != event.get_extra("_trace_persona_id")
                for ref in marker[2]
            )
        ):
            raise ValueError("Injected memory revision owner or input changed")
        return marker[2]

    def _native_injected_refs(self, event, prepared, key):
        marker = event.get_extra(key)
        if (
            isinstance(marker, tuple)
            and len(marker) == 3
            and extends_preparation(prepared, marker[1])
            and marker[0] is event.get_extra("_companion_hook_owner")
            and marker[0].active
            and marker[0].context is self.authority.context
        ):
            return marker[2]
        return ()

    def bind_tail(self, event, messages, *, prefix_length):
        """Attach host-only lineage to new input, tool and assistant records.

        Args:
            event: Actual host event carrying immutable prepared sources.
            messages: Canonical records; their original contents are not changed.
            prefix_length: Runner-owned boundary before this run's new messages.

        Raises:
            ValueError: Source evidence or the trusted boundary is unavailable.
        """
        prepared = event.get_extra("_companion_prepared")
        if (
            not isinstance(prepared, PreparedCompanionInput)
            or prepared.domain != self.authority.domain(event)
            or type(prefix_length) is not int
            or not 0 <= prefix_length <= len(messages)
        ):
            raise ValueError("History source binding needs exact prepared input")
        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        current = tuple(
            (source.message_id, source.revision) for source in prepared.sources
        )
        derived = list(current)
        injected = self._injected_refs(event, prepared)
        for key in ("_companion_core_sources", "_companion_journal_sources", "_companion_adjacent_sources"):
            derived.extend(self._native_injected_refs(event, prepared, key))
        complete, base = True, None
        # Only the suffix after the most recent user input belongs to this turn.
        # Prior-turn assistant/tool records keep their own lineage but cannot
        # become the base of the new generated message.
        suffix_start = max(
            (
                index + 1
                for index, message in enumerate(messages[:prefix_length])
                if message.role == "user"
            ),
            default=0,
        )
        for message in reversed(messages[suffix_start:prefix_length]):
            if message.role == "system" or message._no_save:
                continue
            binding = message._source_binding
            if (
                binding is None
                or binding.scope != scope
                or binding.persona_id != persona
            ):
                complete = False
                continue
            complete = complete and binding.complete
            # A generated record already includes the preceding known lineage.
            # Later silent user turns still contribute their individual sources.
            if message.role in {"assistant", "tool"}:
                base = binding
                break
        input_binding = HistorySourceBinding(scope, persona, current)
        if base is None:
            base = input_binding
        generated_binding = HistorySourceBinding(
            scope,
            persona,
            tuple(sorted(set(derived) - set(base._refs))),
            complete,
            base=base,
        )
        actual_input = event.get_extra("_companion_history_binding")
        if (
            isinstance(actual_input, HistorySourceBinding)
            and actual_input.scope == scope
            and actual_input.persona_id == persona
        ):
            generated_binding = actual_input
            actual_native = set(actual_input.source_refs)
            actual_external = set(actual_input.external_refs)
            base_native = set(base.source_refs)
            base_external = set(base.external_refs)
            # A prior canonical reply is reusable only when the submitted view
            # still contains all of its dependencies, including external revisions.
            if base_native <= actual_native and base_external <= actual_external:
                generated_binding = HistorySourceBinding(
                    scope,
                    persona,
                    tuple(sorted(actual_native - base_native)),
                    actual_input.complete,
                    base=base,
                    external_refs=tuple(
                        ref
                        for ref in actual_input.external_refs
                        if ref not in base_external
                    ),
                )
        extra_refs = tuple(
            ref for ref in injected if ref not in generated_binding.external_refs
        )
        if extra_refs:
            generated_binding = HistorySourceBinding(
                scope,
                persona,
                (),
                generated_binding.complete,
                base=generated_binding,
                external_refs=extra_refs,
            )
        for index in range(prefix_length, len(messages)):
            message = messages[index]
            if message.role == "system" or message._source_binding is not None:
                continue
            inherited = (
                input_binding
                if index == prefix_length and message.role == "user"
                else generated_binding
            )
            explicit = (
                tuple(
                    dict.fromkeys(
                        SourceReference.model_validate(
                            ref.model_dump(exclude={"positions", "video"})
                        )
                        for part in message.content
                        if isinstance(message.content, list)
                        for ref in (*part.source_refs, *part.source_images)
                    )
                )
                if isinstance(message.content, list)
                else ()
            )
            if any(ref.scope != scope or ref.persona_id != persona for ref in explicit):
                raise ValueError("Native evidence source belongs to another domain")
            external = tuple(ref for ref in explicit if ref.namespace != "platform")
            native = tuple(
                sorted(
                    {
                        (ref.source_id, ref.revision)
                        for ref in explicit
                        if ref.namespace == "platform"
                    }
                    - set(inherited.source_refs)
                )
            )
            message._source_binding = (
                HistorySourceBinding(
                    scope,
                    persona,
                    native,
                    complete,
                    base=inherited,
                    external_refs=external,
                )
                if external or native
                else inherited
            )
            if explicit:
                generated_binding = message._source_binding

    async def owner_qq_choices(self, event, history, *, requested=()):
        """Read recent original QQ messages, never model descriptions or unsent drafts.

        Args:
            event: Current verified owner DM reconstructed by the management host.
            history: Canonical JSON from the selected conversation only.
            requested: Exact ID and revision pairs to verify on write, including
                older messages which may have left the recent window.

        Returns:
            Recent choices or the matching messages with verified positions. Paths,
            media content, prompts and internal annotations are not returned.
        """
        from astrbot.core.agent.message import bind_checkpoint_messages

        if event.get_platform_name() != "aiocqhttp" or event.get_group_id():
            return []
        persona = event.get_extra("_trace_persona_id")
        scope = self.sources._scope(event)

        requested = frozenset(requested)

        def candidates():
            # The archive can contain inline media. Only small candidate tuples
            # leave the worker. SourceManager rechecks exact originals in a batch.
            rows = bind_checkpoint_messages(json.loads(history))
            recent = []
            for msg in reversed(rows if requested else rows[-48:]):
                binding = msg._source_binding
                if (
                    msg.role not in {"assistant", "user"}
                    or msg.tool_calls
                    or msg._no_save
                    or binding is None
                    or not binding.complete
                    or binding.scope != scope
                    or binding.persona_id != persona
                ):
                    continue
                keys = binding._refs[-24:]
                if requested:
                    keys = tuple(key for key in keys if key in requested)
                    if not keys:
                        continue
                body = msg.content
                if isinstance(body, list):
                    body = "".join(p.text for p in body if isinstance(p, TextPart))
                if not isinstance(body, str):
                    continue
                recent.append((msg.role, body.strip(), keys))
            return recent

        recent = await asyncio.to_thread(candidates)
        refs = set().union(*(refs for _, _, refs in recent))
        if not refs:
            return []
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            original = await self.sources.read_many_in_session(session, event, refs)
        result = []
        seen = set()
        for role, body, keys in recent:
            assistant = role == "assistant"
            actor = str(event.get_self_id() if assistant else event.get_sender_id())
            kind = "protocol_accepted" if assistant else "platform_message"
            for key in keys:
                record = original.get(key, {})
                if (
                    key in seen
                    or record.get("state") != "available"
                    or record.get("sender_id") != actor
                    or record.get("source_kind", "platform_message") != kind
                    or record.get("revision") != key[1]
                ):
                    continue
                content = str(record.get("text") or "").strip()
                parts = [
                    {"kind": asset["kind"].lower(), "position": asset["position"]}
                    for asset in record.get("assets", ())
                    if isinstance(asset, dict)
                    and str(asset.get("kind", "")).lower()
                    in {"image", "record", "video", "file"}
                    and type(asset.get("position")) is int
                    and asset["position"] >= 0
                ]
                if not content and not parts:
                    continue
                if assistant:
                    text_matches = bool(content) and content == body
                    captionless_media = (
                        not content and bool(parts) and body == "[图片]"
                    )
                    if (
                        record.get("persona_id") != persona
                        or not (text_matches or captionless_media)
                    ):
                        continue
                elif content and content not in body:
                    continue
                result.append(
                    {
                        "source_id": key[0],
                        "revision": key[1],
                        "role": "reply_turn" if assistant else "origin",
                        "text": content,
                        "parts": parts,
                        "occurred_at": record.get("occurred_at"),
                    }
                )
                seen.add(key)
                if len(result) == (len(requested) or 12):
                    return result
        return result

    async def short_response_sources(self, event, contexts):
        """Recover actual private turns for a minimal reply with no quoted ID.

        A history binding describes all inputs. Only a matching visible text
        with the right author and an exact platform receipt is a candidate.
        Never use an unbound draft, or step over an unavailable last turn.
        """
        from astrbot.core.agent.message import bind_recent_checkpoint_messages

        from .evidence import PreparedSource

        if (
            not isinstance(contexts, (list, tuple))
            or not contexts
            or event.get_group_id()
        ):
            return ()
        messages = (
            bind_recent_checkpoint_messages(contexts, limit=6)
            if isinstance(contexts[-1], dict)
            else contexts
        )
        recent = []
        for msg in reversed(messages):
            if not isinstance(msg, Message):
                return ()
            if msg._no_save or msg.role not in {"user", "assistant"} or msg.tool_calls:
                continue
            binding = msg._source_binding
            if (
                not isinstance(binding, HistorySourceBinding)
                or not binding.complete
                or binding.scope != self.sources._scope(event)
                or binding.persona_id != event.get_extra("_trace_persona_id")
            ):
                break
            content = msg.content
            if isinstance(content, list) and all(
                isinstance(p, TextPart) for p in content
            ):
                content = "".join(p.text for p in content)
            if not isinstance(content, str) or not content.strip():
                break
            recent.append((msg.role, binding, content.strip()))
            if len(recent) >= 6:
                break
        if not recent:
            return ()
        refs = set().union(*(b.source_refs for _, b, _ in recent))
        external = set().union(*(b.external_refs for _, b, _ in recent))
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            self.sources.share_source_validation_rows(session)
            bind_call_memo = getattr(self.sources, "_bind_call_memo", None)
            record_timing = getattr(self.sources, "_record_source_graph_timing", None)
            memo_cm = (
                bind_call_memo(session, None)
                if callable(bind_call_memo)
                else nullcontext((None, False))
            )
            with memo_cm as (call_memo, own_memo):
                try:
                    checks = []
                    records = await self.sources.read_many_in_session(
                        session, event, refs, _checks=checks
                    )
                    allowed = await self.sources.external_revision_access_in_session(
                        session, event, external
                    )
                    if not self.sources._authority_current(event, checks):
                        return ()
                finally:
                    if (
                        own_memo
                        and call_memo is not None
                        and callable(record_timing)
                    ):
                        cstats = call_memo["stats"]
                        if (
                            cstats["nodes"]
                            or cstats["ref_occurrences"]
                            or cstats["raw_rows_read"]
                            or cstats["cache_hits"]
                            or cstats["policy_calls"]
                        ):
                            record_timing(event, cstats)
        selected = []
        for role, binding, body in recent:
            if any(
                records.get(ref, {}).get("state") != "available"
                for ref in binding.source_refs
            ) or not all(allowed.get(ref, False) for ref in binding.external_refs):
                break
            actor = (
                event.get_self_id() if role == "assistant" else event.get_sender_id()
            )
            kind = "protocol_accepted" if role == "assistant" else "platform_message"
            candidates = [
                PreparedSource.from_source(ref[0], row)
                for ref in binding._refs
                if (row := records[ref]).get("sender_id") == str(actor)
                and row.get("source_kind", "platform_message") == kind
                and str(row.get("text") or "").strip() == body
            ]
            if len(candidates) != 1:
                break
            selected.append(candidates[0])
        return tuple(reversed(selected))

    async def confirmed_reply_tail(self, event, messages, *, prefix_length):
        """Bind the final QQ assistant turn to actual individual protocol receipts.

        Args:
            event: The conversation event, with tool sends excluded by the adapter.
            messages: Canonical runner context, including the generated draft.
            prefix_length: Immutable boundary preceding this turn.

        Returns:
            The projected history and count of verified QQ text fragments.
            Voice has its own delivery projection.
        """
        if not messages or len(messages) <= prefix_length:
            return messages, 0
        draft = messages[-1]
        if (
            draft.role != "assistant"
            or draft.tool_calls
            or draft._no_save
            or draft._reply_delivery is not None
        ):
            return messages, 0
        output = messages[:-1]
        ids = tuple(dict.fromkeys(event.get_extra("_host_reply_text_ids") or ()))
        binding = draft._source_binding
        if (
            not ids
            or binding is None
            or not callable(event.get_extra("_source_delivery_callback"))
        ):
            return output, 0
        # The source manager serializes this event's writes. Wait for the
        # last acknowledged fragment, then batch-read one authorized snapshot.
        try:
            await self.sources.wait_for_source(event, ids[-1])
            async with self.sources.database.get_db() as session:
                sent = await self.sources.read_many_in_session(
                    session,
                    event,
                    [(mid, None) for mid in ids],
                )
        except Exception as exc:
            from astrbot import logger

            logger.warning(
                "Reply history verification unavailable (%s)", type(exc).__name__
            )
            return output, 0
        for mid in ids:
            source = sent.get((mid, None), {})
            if (
                source.get("state") != "available"
                or source.get("source_kind") != "protocol_accepted"
                or not source.get("revision")
                or not source.get("text")
            ):
                continue
            part = Message(role="assistant", content=[TextPart(text=source["text"])])
            part._source_binding = HistorySourceBinding(
                binding.scope,
                binding.persona_id,
                ((mid, source["revision"]),),
                binding.complete,
                base=binding,
            )
            output.append(part)
        confirmed = len(output) - (len(messages) - 1)
        if confirmed:
            output[-1]._checkpoint_after = draft._checkpoint_after
            output[-1]._cache_boundary = draft._cache_boundary
        return output, confirmed

    def _record_epoch_failure(
        self,
        event,
        conversation_id: str | None,
        scope: str | None,
        persona: str | None,
    ) -> None:
        self._read_cache.invalidate_scope(scope or "unknown")
        if conversation_id is not None:
            existing = self._authority_epochs.get(conversation_id)
            if existing is not None:
                self._authority_epochs[conversation_id] = _AuthorityEpochEntry(
                    scope=scope,
                    persona_id=persona,
                    epoch=existing.epoch + 1,
                    exposed_native=set(),
                    exposed_external=set(),
                    exposed_prefix_keys=(),
                    exposed_injected=set(),
                )
                self._authority_epochs.move_to_end(conversation_id)
        set_extra = getattr(event, "set_extra", None)
        if (
            callable(set_extra)
            and event.get_extra("_companion_agy_authority_epoch") is not None
        ):
            set_extra("_companion_agy_authority_epoch", None)

    @staticmethod
    def _is_summary_pair(messages, index):
        if index + 1 >= len(messages):
            return False
        first, second = messages[index], messages[index + 1]
        return (
            first.role == "user"
            and second.role == "assistant"
            and isinstance(first.content, str)
            and first.content.startswith("[Historical summary:")
            and second.content == "Historical summary received."
        )

    @staticmethod
    def _recent_history_view(messages, *, max_messages=40, window_stride=0):
        """Bound provider provenance work to the actual recent model window.

        Older bindings remain represented by the conversation exposure epoch,
        but scanning an unbounded archived prefix on every provider call causes
        multi-second latency spikes. Denied rows inside this window are still
        projected out fail-closed below. Verified leading historical summary
        pairs are preserved alongside system/developer instructions.
        """
        prefix_end = 0
        while prefix_end < len(messages) and messages[prefix_end].role in {
            "system",
            "developer",
        }:
            prefix_end += 1
        while HistorySources._is_summary_pair(messages, prefix_end):
            prefix_end += 2

        # Preserve leading instructions and verified summary pairs, then keep
        # the newest ``max_messages`` non-system messages while advancing past
        # any truncated leading turn. When ``window_stride > 0``, quantize the
        # slice start to keep ``messages[0]`` stable for prompt prefix caching.
        cap = max(1, int(max_messages))
        stride = max(0, int(window_stride))
        excess = len(messages) - prefix_end - cap
        if excess <= 0:
            window_start = prefix_end
        elif stride > 0:
            window_start = prefix_end + (excess // stride) * stride
        else:
            window_start = prefix_end + excess
        if window_start <= prefix_end:
            if prefix_end > 0:
                return messages
            suffix_start = 0
            while (
                suffix_start < len(messages) and messages[suffix_start].role == "tool"
            ):
                suffix_start += 1
            if suffix_start == 0:
                return messages
            return messages[suffix_start:]

        suffix_start = len(messages)
        while suffix_start > window_start:
            turn_start = suffix_start - 1
            while turn_start >= window_start and messages[turn_start].role != "user":
                turn_start -= 1
            if turn_start < window_start:
                break

            open_calls: set[str] = set()
            for message in messages[turn_start + 1 : suffix_start]:
                if message.role == "assistant" and not open_calls:
                    calls = _message_fingerprint_calls(message)
                    open_calls = {call_id for call_id, _ in calls if call_id}
                    if len(open_calls) != len(calls):
                        break
                elif message.role == "tool" and message.tool_call_id in open_calls:
                    open_calls.remove(message.tool_call_id)
                else:
                    break
            else:
                if not open_calls:
                    suffix_start = turn_start
                    continue
            break

        return messages[:prefix_end] + messages[suffix_start:]

    @staticmethod
    def _history_replay_event(event):
        """Copy the envelope so historical checks cannot mutate the event.

        Every chat (private or group) authorizes replay through this copy. It
        carries ``_companion_history_replay`` so source policies run their
        stricter replay checks, and ``_companion_group_replay`` only for a real
        group so the actor waiver never applies in private chats.
        """
        replay = copy.copy(event)
        replay.__dict__["_extras"] = copy.copy(getattr(event, "_extras", {}))
        replay.__dict__["_extras"]["_companion_history_replay"] = True
        if event.get_group_id():
            replay.__dict__["_extras"]["_companion_group_replay"] = True
        else:
            replay.__dict__["_extras"].pop("_companion_group_replay", None)
        replay.message_obj = copy.copy(event.message_obj)
        if getattr(event.message_obj, "sender", None) is not None:
            replay.message_obj.sender = copy.copy(event.message_obj.sender)
        return replay

    # Historical name kept for callers that only need the group waiver copy.
    _group_replay_event = _history_replay_event

    @staticmethod
    def _replay_revision_order(revision):
        """Compare integer and opaque native revisions without type errors."""
        try:
            return 0, int(revision)
        except (TypeError, ValueError, OverflowError):
            return 1, str(revision)

    @staticmethod
    def _replay_revision_invalidates(payload, *, marker_revision, ref_revision):
        """Backward-compatible alias for the companion payload privacy check."""
        from .memory_references import revision_invalidates

        return revision_invalidates(
            payload,
            marker_revision=marker_revision,
            ref_revision=ref_revision,
        )

    @staticmethod
    def _revision_covers(head_revision, ref_revision):
        """Whether the current head still covers the exact referenced revision.

        Integer revisions are ordered, so an additive head bump keeps the older
        valid revision. Opaque revisions (for example digest revisions) cannot
        be ordered; the exact stored revision, checked separately, is then the
        only proof, so the head must still name it. Mixed kinds never compare.
        """
        head = HistorySources._replay_revision_order(head_revision)
        ref = HistorySources._replay_revision_order(ref_revision)
        if head[0] != ref[0]:
            return False
        return head >= ref if head[0] == 0 else head == ref

    @staticmethod
    def _native_revision_scrubbed(content):
        """Whether one stored native revision is an explicit privacy scrub.

        Ordinary plain text, list-encoded or media payloads are never markers;
        only a JSON object carrying a redaction/scrub privacy marker is.
        """
        if not isinstance(content, str):
            return False
        try:
            body = json.loads(content)
        except ValueError:
            return False
        if not isinstance(body, dict):
            return False
        privacy = body.get("_privacy", body.get("_privacy_tombstone"))
        if not isinstance(privacy, dict):
            return False
        return str(privacy.get("action", "")).casefold() in _PRIVACY_SCRUB_ACTIONS

    async def _replay_sources_available(
        self,
        session,
        references,
        *,
        scope=None,
        domain=None,
        exact_denied=False,
        _out_status: dict[tuple[str, str], bool] | None = None,
    ):
        """Check replay access/privacy for native refs, not exact-revision CAS.

        Missing or denied heads, missing native revisions and explicit native
        privacy scrubs fail closed; additive head bumps preserve older valid
        replies. Normal native messages are accepted. Every lookup is a chunked
        keyed ``IN`` read over the primary keys (<=300 items per batch), never a
        table scan. When ``_out_status`` is provided, per-ref verdicts are filled
        from the same batch snapshot without issuing per-ref fallback SQL.
        """
        if not references:
            return True
        pairs, scopes = set(), set()
        opaque_denied = False
        for ref in references:
            if isinstance(ref, tuple):
                # Persisted HistorySourceBinding._refs are plain ID/revision
                # pairs and carry no scope. Never guess their owning window.
                if len(ref) != 2 or scope is None:
                    return False
                message_id, revision = ref
                ref_scope = scope
            else:
                # Compatibility with in-process object references.
                try:
                    ref_scope = ref.scope
                    message_id, revision = ref.message_id, ref.revision
                except AttributeError:
                    return False
            if (
                not isinstance(ref_scope, str)
                or not ref_scope
                or scope is not None
                and ref_scope != scope
                or not isinstance(message_id, str)
                or not message_id
                or not isinstance(revision, str)
                or not revision
            ):
                return False
            # A failed exact read can only be reconsidered for an older
            # ordered revision. Matching an opaque hash does not authorize
            # transitive sources, withdrawn cards or private tool output.
            if exact_denied and self._replay_revision_order(revision)[0] != 0:
                if _out_status is not None:
                    opaque_denied = True
                    _out_status[(message_id, revision)] = False
                    scopes.add(ref_scope)
                    continue
                return False
            scopes.add(ref_scope)
            pairs.add((message_id, revision))
        if len(scopes) != 1:
            return False
        if not pairs:
            return False if _out_status is not None else True
        scope = scopes.pop()
        message_ids = sorted({message_id for message_id, _ in pairs})
        heads: dict[str, tuple[str | None, bool, bool]] = {}
        for offset in range(0, len(message_ids), _SQLITE_IN_CHUNK):
            batch_ids = message_ids[offset : offset + _SQLITE_IN_CHUNK]
            for row in (
                await session.execute(
                    select(
                        SourceHead.source_id,
                        SourceHead.revision,
                        SourceHead.allowed,
                        SourceHead.conflicted,
                    ).where(
                        SourceHead.scope == scope, SourceHead.source_id.in_(batch_ids)
                    )
                )
            ).all():
                heads[row.source_id] = (
                    row.revision,
                    bool(row.allowed),
                    bool(row.conflicted),
                )
        sorted_triples = sorted(
            (scope, message_id, revision) for message_id, revision in pairs
        )
        stored: set[tuple[str, str]] = set()
        for offset in range(0, len(sorted_triples), _SQLITE_IN_CHUNK):
            batch_triples = sorted_triples[offset : offset + _SQLITE_IN_CHUNK]
            for row in (
                await session.execute(
                    select(SourceRevision.source_id, SourceRevision.revision).where(
                        tuple_(
                            SourceRevision.scope,
                            SourceRevision.source_id,
                            SourceRevision.revision,
                        ).in_(batch_triples)
                    )
                )
            ).all():
                stored.add((row.source_id, row.revision))
        revisions_by_id: dict[str, set[str]] = {}
        per_ref_ok: dict[tuple[str, str], bool] = {}
        candidate_ids: list[str] = []
        for message_id, revision in pairs:
            head = heads.get(message_id)
            ok = (
                head is not None
                and head[1]
                and not head[2]
                and (message_id, revision) in stored
                and not (
                    exact_denied
                    and self._replay_revision_order(head[0])
                    == self._replay_revision_order(revision)
                )
                and self._revision_covers(head[0], revision)
            )
            per_ref_ok[(message_id, revision)] = ok
            if ok:
                candidate_ids.append(message_id)
                revisions_by_id.setdefault(message_id, set()).add(revision)
            elif _out_status is None:
                return False
        if candidate_ids:
            check_ids = sorted(set(candidate_ids))
            decoded_cache = (
                self.sources.source_validation_rows(session, "native_decoded")
                if callable(getattr(self.sources, "source_validation_rows", None))
                else None
            )
            # SQLite and Python disagree on duplicate keys. Only exclude
            # rows that cannot possibly contain a literal or escaped marker.
            privacy_content = case(
                (
                    (func.instr(SourceRevision.content, "privacy") > 0)
                    | (func.instr(SourceRevision.content, r"\u") > 0),
                    SourceRevision.content,
                ),
                else_=None,
            )
            for offset in range(0, len(check_ids), _SQLITE_IN_CHUNK):
                batch_ids = check_ids[offset : offset + _SQLITE_IN_CHUNK]
                for source_id, revision, content in (
                    await session.execute(
                        select(
                            SourceRevision.source_id,
                            SourceRevision.revision,
                            privacy_content,
                        ).where(
                            SourceRevision.scope == scope,
                            SourceRevision.source_id.in_(batch_ids),
                        )
                    )
                ).all():
                    cached_parsed = (
                        decoded_cache.get((scope, source_id, revision))
                        if decoded_cache is not None
                        else None
                    )
                    if cached_parsed is not None and isinstance(cached_parsed[0], dict):
                        privacy = cached_parsed[0].get(
                            "_privacy", cached_parsed[0].get("_privacy_tombstone")
                        )
                        scrubbed = (
                            isinstance(privacy, dict)
                            and str(privacy.get("action", "")).casefold()
                            in _PRIVACY_SCRUB_ACTIONS
                        )
                    elif content is None:
                        scrubbed = False
                    else:
                        # A None or non-dict decoded_cache entry (for example a
                        # privacy tombstone lacking normal message fields) must
                        # always fall back to the raw privacy-scrub check.
                        scrubbed = self._native_revision_scrubbed(content)
                    if scrubbed:
                        for target in revisions_by_id[source_id]:
                            if self._revision_covers(revision, target):
                                per_ref_ok[source_id, target] = False
                                if _out_status is None:
                                    return False
        if _out_status is not None:
            _out_status.update(per_ref_ok)
        return not opaque_denied and all(per_ref_ok.values())

    async def provider_view(
        self,
        event,
        messages,
        *,
        record_exposure=True,
        max_messages=40,
        window_stride=0,
    ):
        """Return a live-validated provider projection, never cached authority.

        Only immutable source graphs may be shared. Even a hit goes through the
        normal transaction, replay, injected-source checks and exposure accounting.
        """
        from astrbot.core.utils.turn_timing import get_turn_timing

        timing = get_turn_timing(event)
        timing_enabled = timing is not None and timing.enabled
        begin_mark = "t_final_verify_begin" if record_exposure else "t_preflight_begin"
        end_mark = "t_final_verify_end" if record_exposure else "t_preflight_end"
        hr_phase = "final_verify" if record_exposure else "preflight"
        hr_start_ns = timing.now_ns() if timing_enabled else 0
        hr_reason = "ok"
        if timing_enabled:
            timing.mark(begin_mark)
        if record_exposure and event.get_extra("_timeline_owner"):
            event.set_extra("_timeline_verified", None)
        try:
            return await self._provider_view_uncached(
                event,
                messages,
                record_exposure=record_exposure,
                max_messages=max_messages,
                window_stride=window_stride,
            )
        except asyncio.CancelledError:
            hr_reason = "cancelled"
            raise
        except Exception as exc:
            hr_reason = type(exc).__name__
            raise
        finally:
            if timing_enabled:
                timing.mark(end_mark)
                try:
                    timing.record_history_replay_phase(
                        hr_phase,
                        hr_start_ns,
                        timing.now_ns(),
                        messages=len(messages),
                        purpose="exposure" if record_exposure else "preflight",
                        reason=hr_reason,
                    )
                except Exception:
                    pass

    def _lineage_inputs(
        self, event, messages, scope, persona, conversation_id, record_exposure
    ):
        """Reuse only exact graph objects. Equal prose can have unrelated grants."""
        from astrbot.core.utils.turn_timing import get_turn_timing

        timing = get_turn_timing(event)
        roots = tuple(message._source_binding for message in messages)

        def matches(cached):
            return (
                cached is not None
                and len(cached[0]) == len(roots)
                and all(
                    a is b and (a is None or type(a) is HistorySourceBinding)
                    for a, b in zip(cached[0], roots, strict=True)
                )
            )

        def is_prefix(cached):
            return (
                cached is not None
                and 0 < len(cached[0]) < len(roots)
                and all(
                    a is b and (a is None or type(a) is HistorySourceBinding)
                    for a, b in zip(cached[0], roots)
                )
                and all(
                    b is None or type(b) is HistorySourceBinding
                    for b in roots[len(cached[0]) :]
                )
            )

        key = None
        epoch = 0
        cached = None
        previous = event.get_extra("_companion_history_lineage")
        graph = (
            previous[2]
            if isinstance(previous, tuple)
            and len(previous) == 3
            and previous[:2] == (scope, persona)
            else None
        )
        if scope and persona and conversation_id:
            message_type = event.get_message_type()
            realm = (
                "group"
                if getattr(message_type, "value", message_type) == "GroupMessage"
                else "private"
            )
            key = ScopeKey(realm, scope, persona, f"lineage:{conversation_id}")
            epoch = self._read_cache.scope_epoch(scope)
            cached = self._read_cache.get_projection(
                key, scope_epoch=epoch, copy_value=False
            )
            if matches(cached):
                if timing is not None and timing.enabled:
                    timing.record_counter("history_cache_hit")
                return cached[1], cached[2]
        if timing is not None and timing.enabled:
            timing.record_counter(
                "history_cache_miss" if key else "history_cache_bypass"
            )
        if not matches(graph):
            base_graph = (
                graph if is_prefix(graph) else cached if is_prefix(cached) else None
            )
            if base_graph is not None:
                prefix_roots, prefix_native, prefix_external = base_graph
                native, external = set(prefix_native), set(prefix_external)
                # Keep prefix_roots alive while walking so id() reuse is impossible.
                seen = {id(node) for node in prefix_roots if node is not None}
                tail = roots[len(prefix_roots) :]
                for binding in tail:
                    while binding is not None and id(binding) not in seen:
                        seen.add(id(binding))
                        if binding.scope != scope or binding.persona_id != persona:
                            break
                        native.update(binding._refs)
                        external.update(binding._external_refs)
                        binding = binding.base
                graph = (roots, frozenset(native), frozenset(external))
                if timing is not None and timing.enabled:
                    timing.record_counter("history_lineage_incremental")
            else:
                native, external, seen = set(), set(), set()
                for binding in roots:
                    while binding is not None and id(binding) not in seen:
                        seen.add(id(binding))
                        if binding.scope != scope or binding.persona_id != persona:
                            break
                        native.update(binding._refs)
                        external.update(binding._external_refs)
                        binding = binding.base
                graph = (roots, frozenset(native), frozenset(external))
            if callable(getattr(event, "set_extra", None)):
                event.set_extra("_companion_history_lineage", (scope, persona, graph))
        elif timing is not None and timing.enabled:
            timing.record_counter("history_lineage_reuse")
        if key:
            self._read_cache.set_projection(
                key, graph, scope_epoch=epoch, copy_value=False, size_fn=_lineage_size
            )
        return graph[1], graph[2]

    async def _provider_view_uncached(
        self,
        event,
        messages,
        *,
        record_exposure=True,
        max_messages=40,
        window_stride=0,
    ):
        """Omit currently denied known sources only from the model-facing list.

        Args:
            event: Active original event with exact prepared source authority.
            messages: Canonical records or an existing provider-only projection.

        Returns:
            The same list when nothing is denied, or an ordered projection of
            original message objects. Unknown legacy lineage is kept as unknown.
            A tool exchange is omitted as a unit when any member loses access.

        Raises:
            ValueError: The current actual input or technical wake grant was revoked.
        """
        prepared = event.get_extra("_companion_prepared")
        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        raw_conversation_id = event.get_extra("_companion_conversation_id")
        conversation_id = (
            raw_conversation_id
            if isinstance(raw_conversation_id, str) and raw_conversation_id
            else None
        )
        existing_epoch = (
            self._authority_epochs.get(conversation_id)
            if conversation_id is not None
            else None
        )
        references, external = set(), set()
        epoch_injected_external = set()
        if (
            existing_epoch is not None
            and existing_epoch.scope == scope
            and existing_epoch.persona_id == persona
        ):
            references.update(existing_epoch.exposed_native)
            external.update(existing_epoch.exposed_external)
            epoch_injected_external.update(existing_epoch.exposed_injected)
        # Slice before walking transitive bindings or running provenance SQL.
        messages = self._recent_history_view(
            messages, max_messages=max_messages, window_stride=window_stride
        )
        try:
            replacement = event.get_extra("_companion_evidence_replacements")
            if (
                isinstance(replacement, tuple)
                and len(replacement) == 3
                and replacement[0] is event.get_extra("_companion_hook_owner")
                and extends_preparation(prepared, replacement[1])
                and replacement[0].active
                and replacement[0].context is self.authority.context
            ):
                projected = []
                for message in messages:
                    if isinstance(message.content, list) and any(
                        isinstance(part, TextPart)
                        and part._no_save
                        and part.text in replacement[2]
                        for part in message.content
                    ):
                        current = copy.copy(message)
                        current.content = [
                            part.model_copy(update={"text": replacement[2][part.text]})
                            if isinstance(part, TextPart)
                            and part._no_save
                            and part.text in replacement[2]
                            else part
                            for part in message.content
                        ]
                        projected.append(current)
                    else:
                        projected.append(message)
                if any(
                    before is not after for before, after in zip(messages, projected)
                ):
                    messages = projected
            injected = set(self._injected_refs(event, prepared))
            external.update(injected)
            core = self._native_injected_refs(
                event, prepared, "_companion_core_sources"
            )
            journal = self._native_injected_refs(
                event, prepared, "_companion_journal_sources"
            )
            adjacent = self._native_injected_refs(event, prepared, "_companion_adjacent_sources")
            references.update(adjacent)
            references.update(core)
            references.update(journal)
            live_external = injected | epoch_injected_external
            turn_ctx = get_companion_turn_context(event, self.authority.context)
            stamp_now = None
            from .vector_index import (
                _authority_commit_stamp,
                _authority_stamp_matches,
            )

            if turn_ctx is not None and not turn_ctx.invalidated:
                stamp_now = _authority_commit_stamp(self.database, scope=scope)
            scope_epoch_now = (
                self._read_cache.scope_epoch(scope)
                if turn_ctx is not None and scope
                else 0
            )
            desk_path = getattr(
                getattr(
                    getattr(self.authority.context, "companion_soul", None),
                    "store",
                    None,
                ),
                "desk_snapshot_path",
                None,
            )
            desk_hub_ver = None
            if desk_path is not None and turn_ctx is not None:
                try:
                    st = desk_path.stat()
                    desk_hub_ver = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                except OSError:
                    desk_hub_ver = None
            ext_policies = getattr(self.sources, "external_source_policies", {}) or {}
            builtin_ext_policies = all(
                self._is_builtin_ext_policy(p) for p in ext_policies.values()
            )
            msg_ids = tuple(id(m) for m in messages)
            binding_ids = tuple(id(m._source_binding) for m in messages)
            group_word_refs = event.get_extra("_companion_group_word_refs")
            snap = (
                turn_ctx.preflight_history
                if turn_ctx is not None and not turn_ctx.invalidated
                else None
            )
            reused_preflight = False
            delivery_checked = False
            tx_global_ver = None
            result = None
            snap_base_valid = (
                isinstance(snap, _PreflightHistorySnapshot)
                and stamp_now is not None
                and _authority_stamp_matches(self.database, snap.sqlite_stamp)
                and snap.scope == scope
                and snap.persona == persona
                and snap.conversation_id == conversation_id
                and snap.scope_epoch == scope_epoch_now
                and snap.prepared is prepared
                and snap.replacement == replacement
                and snap.injected == frozenset(injected)
                and snap.core == frozenset(core)
                and snap.journal == frozenset(journal)
                and snap.adjacent == frozenset(adjacent)
                and snap.group_word_refs == group_word_refs
                and snap.desk_hub_version == desk_hub_ver
                and (
                    existing_epoch is None
                    or (
                        existing_epoch.scope == scope
                        and existing_epoch.persona_id == persona
                        and existing_epoch.exposed_native <= snap.references
                        and existing_epoch.exposed_external <= snap.external
                        and existing_epoch.exposed_injected <= snap.live_external
                    )
                )
            )
            snap_bindings_match = snap_base_valid and all(
                m._source_binding is None
                or (
                    (bp := snap.binding_permissions.get(id(m._source_binding)))
                    is not None
                    and bp[0] is m._source_binding
                )
                for m in messages
            )
            if (
                snap_bindings_match
                and (
                    not (snap.external or external or live_external)
                    or builtin_ext_policies
                )
                and snap.msg_ids == msg_ids
                and snap.binding_ids == binding_ids
            ):
                reused_preflight = True
                result = list(snap.result)
            elif (
                snap_bindings_match
                and (
                    not (snap.external or external or live_external)
                    or builtin_ext_policies
                )
                and references <= snap.references
                and external <= snap.external
                and live_external <= snap.live_external
            ):
                # Message copies from visual.for_messages() or context_manager.process()
                # carry the same already-verified HistorySourceBinding identities.
                # Re-apply filtering to the incoming transformed messages so visual
                # parts and context compaction are preserved without re-running SQL
                # or re-walking _lineage_inputs.
                reused_preflight = True
                reused_allowed = [
                    True
                    if m._source_binding is None
                    else snap.binding_permissions[id(m._source_binding)][1]
                    for m in messages
                ]
                result = _refresh_contact_history(
                    filter_history_messages(messages, reused_allowed)
                )
            else:
                native_inputs, external_inputs = self._lineage_inputs(
                    event, messages, scope, persona, conversation_id, record_exposure
                )
                references.update(native_inputs)
                external.update(external_inputs)
            if reused_preflight:
                checked = snap.checked
                live_allowed = snap.live_allowed
                external_allowed = snap.external_allowed
                if (
                    record_exposure
                    and snap.native_authorized
                    and event.get_extra("_timeline_owner")
                    and snap.timeline_verified is not None
                ):
                    event.set_extra("_timeline_verified", snap.timeline_verified)
                from astrbot.core.utils.turn_timing import get_turn_timing

                _t = get_turn_timing(event)
                if _t is not None and _t.enabled:
                    _t.record_counter("history_preflight_reused", 1)
            # Retry once with the existing serialized check if any source write
            # could have changed the optimistic snapshot, including transitive grants.
            if not reused_preflight:
                allowed, checked, live_allowed, external_allowed = [], {}, {}, {}
                native_authorized = False
                stale_words = ()
                timeline_snapshot = None
                for optimistic in (True, False):
                    allowed, permissions = [], {}
                    try:
                        async with self.authority._feedback_transaction(
                            event,
                            prepared,
                            [],
                            read_only=optimistic,
                            verify_read_snapshot=optimistic,
                        ) as (session, _evidence):
                            # Adapters may yield a lazy session. Tie row sharing to
                            # the transaction actually used for source reads.
                            if not session.in_transaction():
                                await session.execute(text("BEGIN"))
                            if (
                                self.sources.source_validation_rows(session, "native")
                                is None
                            ):
                                self.sources.share_source_validation_rows(session)
                            from .contact_history import invalid_group_words

                            bind_call_memo = getattr(
                                self.sources, "_bind_call_memo", None
                            )
                            record_timing = getattr(
                                self.sources, "_record_source_graph_timing", None
                            )
                            memo_cm = (
                                bind_call_memo(session, None)
                                if callable(bind_call_memo)
                                else nullcontext((None, False))
                            )
                            with memo_cm as (call_memo, own_memo):
                                try:
                                    stale_words = (
                                        await invalid_group_words(
                                            self.authority.context,
                                            session,
                                            event,
                                            prepared,
                                        )
                                        if group_word_refs
                                        else ()
                                    )
                                    native_checks = _UniqueChecksList()
                                    timeline_needed = bool(
                                        event.get_extra("_timeline_owner")
                                    )
                                    # Read split authority versions inside this exact
                                    # BEGIN snapshot so any revocation/policy/persona
                                    # mutation invalidates cross-turn verdicts with
                                    # zero staleness window.
                                    tx_global_ver = None
                                    tx_native_ver = None
                                    tx_replay_ver = None
                                    memo_key: tuple | None = None
                                    memo_entry: _VerifiedRefMemo | None = None
                                    memo_miss_reason: str | None = None
                                    if not builtin_ext_policies:
                                        memo_miss_reason = "custom_policy"
                                    elif stale_words:
                                        memo_miss_reason = "stale_words"
                                    else:
                                        versions = (
                                            await self._verified_authority_version(
                                                session
                                            )
                                        )
                                        if versions is None:
                                            memo_miss_reason = "no_triggers"
                                        else:
                                            (
                                                tx_global_ver,
                                                tx_native_ver,
                                                tx_replay_ver,
                                                schema,
                                            ) = versions
                                            memo_key = self._verified_ref_cache_key(
                                                event,
                                                scope,
                                                persona,
                                                desk_hub_ver,
                                                ext_policies,
                                            )
                                            if memo_key is not None:
                                                memo_key = (*memo_key, schema)
                                                (
                                                    memo_entry,
                                                    memo_miss_reason,
                                                ) = self._get_verified_ref_memo(
                                                    memo_key,
                                                    tx_native_ver,
                                                    tx_replay_ver,
                                                )
                                            else:
                                                memo_miss_reason = "cold"
                                    # Current-turn injected/core/journal/adjacent refs
                                    # are ALWAYS checked fresh against live DB state.
                                    always_live_native = set(core) | set(journal) | set(adjacent)
                                    if prepared is not None:
                                        always_live_native.update(
                                            (s.message_id, s.revision)
                                            for s in prepared.sources
                                        )
                                    cached_native_ok: set[tuple[str, str]] = set()
                                    if memo_entry is not None:
                                        for ref in references:
                                            if (
                                                ref not in always_live_native
                                                and ref in memo_entry.native_ok
                                                and (
                                                    not timeline_needed
                                                    or ref in memo_entry.timeline_entries
                                                )
                                            ):
                                                cached_native_ok.add(ref)
                                    refs_to_read = (
                                        references - cached_native_ok
                                        if cached_native_ok
                                        else references
                                    )
                                    records = (
                                        await self.sources.read_many_in_session(
                                            session,
                                            event,
                                            refs_to_read,
                                            _checks=native_checks,
                                            states_only=True,
                                        )
                                        if refs_to_read
                                        else {}
                                    )
                                    history_external = external - injected
                                    cached_ext_ok: set[SourceReference] = set()
                                    ext_access_fn = self.sources.external_revision_access_in_session
                                    supports_tainted_out = self._ext_access_supports_tainted_out(
                                        ext_access_fn
                                    )
                                    if memo_entry is not None and supports_tainted_out:
                                        cached_ext_ok = {
                                            ref
                                            for ref in history_external
                                            if ref in memo_entry.ext_ok
                                        }
                                    hist_ext_to_check = (
                                        history_external - cached_ext_ok
                                        if cached_ext_ok
                                        else history_external
                                    )
                                    # Merge external row prefetch across live_external
                                    # and history_external so BFS runs once per tx.
                                    prefetch_fn = getattr(
                                        self.sources, "_prefetch_external_rows", None
                                    )
                                    if (
                                        live_external
                                        and hist_ext_to_check
                                        and callable(prefetch_fn)
                                    ):
                                        combined_ext = [
                                            (ref.namespace, ref.source_id, ref.revision)
                                            for ref in (live_external | hist_ext_to_check)
                                            if ref.scope == scope
                                            and ref.persona_id == persona
                                        ]
                                        if combined_ext:
                                            if self._callable_accepts_kwarg(
                                                prefetch_fn, "event"
                                            ):
                                                await prefetch_fn(
                                                    session,
                                                    scope,
                                                    persona,
                                                    combined_ext,
                                                    event=event,
                                                )
                                            else:
                                                await prefetch_fn(
                                                    session,
                                                    scope,
                                                    persona,
                                                    combined_ext,
                                                )
                                    live_allowed = (
                                        await ext_access_fn(
                                            session, event, live_external
                                        )
                                        if live_external
                                        else {}
                                    )
                                    replay_allowed = {
                                        ref: live_allowed[ref]
                                        for ref in injected
                                        if ref in live_allowed
                                    }
                                    for ref in cached_ext_ok:
                                        replay_allowed[ref] = True
                                    # The copied replay event carries the stricter replay
                                    # mode into every source policy for private and group
                                    # chats alike. Its policy is evaluated separately from
                                    # the strict current-event injection check above.
                                    ext_tainted_out: set = set()
                                    checked_hist_ext: dict = {}
                                    if hist_ext_to_check:
                                        replay_event = self._history_replay_event(event)
                                        if supports_tainted_out:
                                            checked_hist_ext = await ext_access_fn(
                                                session,
                                                replay_event,
                                                hist_ext_to_check,
                                                delivery_tainted_out=ext_tainted_out,
                                            )
                                        else:
                                            checked_hist_ext = await ext_access_fn(
                                                session,
                                                replay_event,
                                                hist_ext_to_check,
                                            )
                                        replay_allowed.update(checked_hist_ext)
                                finally:
                                    if (
                                        own_memo
                                        and call_memo is not None
                                        and callable(record_timing)
                                    ):
                                        cstats = call_memo["stats"]
                                        if (
                                            cstats["nodes"]
                                            or cstats["ref_occurrences"]
                                            or cstats["raw_rows_read"]
                                            or cstats["cache_hits"]
                                            or cstats["policy_calls"]
                                        ):
                                            record_timing(event, cstats)
                            delivery_checked = bool(
                                session.info.get("_delivery_check_epoch")
                                or ext_tainted_out
                                or (call_memo or {}).get("native_delivery")
                            )
                            native_replay = {}

                            async def replay_native(refs):
                                refs = tuple(refs)
                                if not refs:
                                    return True
                                if not native_authorized:
                                    return False
                                # Exact current revisions were already fully checked
                                # by read_many_in_session above. Only older additive
                                # revisions need the separate replay/privacy lookup.
                                unresolved = []
                                for ref in refs:
                                    if ref not in native_replay:
                                        if checked.get(ref, False):
                                            native_replay[ref] = True
                                        else:
                                            unresolved.append(ref)
                                if len(unresolved) > 1:
                                    batch_status: dict[tuple[str, str], bool] = {}
                                    await self._replay_sources_available(
                                        session,
                                        unresolved,
                                        scope=scope,
                                        exact_denied=True,
                                        _out_status=batch_status,
                                    )
                                    for ref in unresolved:
                                        native_replay[ref] = batch_status.get(ref, False)
                                elif unresolved:
                                    ref = unresolved[0]
                                    native_replay[
                                        ref
                                    ] = await self._replay_sources_available(
                                        session, (ref,), scope=scope, exact_denied=True
                                    )
                                return all(native_replay.get(ref, False) for ref in refs)
                            external_allowed = replay_allowed
                            if any(
                                not live_allowed.get(ref, False) for ref in injected
                            ):
                                raise StaleInjectedEvidenceError(
                                    "Injected memory revision or source changed before provider submission"
                                )
                            native_authorized = (
                                self.sources._scope(event) == scope
                                and event.get_extra("_trace_persona_id") == persona
                                and self.sources._authority_current(event, native_checks)
                            )
                            checked = {
                                ref: native_authorized
                                and record.get("state") == "available"
                                for ref, record in records.items()
                            }
                            if cached_native_ok:
                                for ref in cached_native_ok:
                                    checked[ref] = native_authorized
                            if any(
                                not checked.get(ref, False)
                                for ref in self._native_injected_refs(
                                    event, prepared, "_companion_core_sources"
                                )
                            ):
                                raise StaleInjectedEvidenceError(
                                    "Core-memory source changed before provider submission"
                                )
                            if adjacent != self._native_injected_refs(
                                event, prepared, "_companion_adjacent_sources"
                            ) or any(not checked.get(ref, False) for ref in adjacent):
                                raise StaleInjectedEvidenceError(
                                    "Adjacent evidence changed before provider submission"
                                )
                            if journal != self._native_injected_refs(
                                event, prepared, "_companion_journal_sources"
                            ) or any(not checked.get(ref, False) for ref in journal):
                                raise ValueError(
                                    "Injected diary or reflection source changed before provider submission"
                                )
                            # Fast positive path only after checking this transaction's
                            # entire dependency closure. Mixed verdicts keep per-node replay.
                            all_live = all(
                                checked.get(ref, False) for ref in native_inputs
                            ) and all(
                                replay_allowed.get(ref, False) for ref in external_inputs
                            )
                            if not all_live and native_authorized:
                                # Batch-resolve all failed native refs across the
                                # window in one chunked SQL pass instead of per node.
                                pending_replay = {
                                    ref
                                    for ref in native_inputs
                                    if not checked.get(ref, False)
                                }
                                if pending_replay:
                                    await replay_native(sorted(pending_replay))
                            for message in messages:
                                binding = message._source_binding
                                if binding is None:
                                    allowed.append(True)
                                    continue
                                permitted = (
                                    binding.scope == scope and binding.persona_id == persona
                                )
                                if permitted and not all_live:
                                    lineage = []
                                    current = binding
                                    while (
                                        current is not None
                                        and id(current) not in permissions
                                    ):
                                        lineage.append(current)
                                        current = current.base
                                    permitted = (
                                        permissions[id(current)]
                                        if current is not None
                                        else True
                                    )
                                    for current in reversed(lineage):
                                        permitted = (
                                            permitted
                                            and await replay_native(current._refs)
                                            and all(
                                                replay_allowed.get(ref, False)
                                                for ref in current._external_refs
                                            )
                                        )
                                        permissions[id(current)] = permitted
                                    permitted = permissions[id(binding)]
                                allowed.append(permitted)
                            if native_authorized and event.get_extra("_timeline_owner"):
                                from .turn_timeline import capture

                                capture(event, session, self.sources, scope, records)
                                if cached_native_ok and memo_entry is not None:
                                    captured_tl = event.get_extra("_timeline_verified")
                                    if (
                                        isinstance(captured_tl, tuple)
                                        and len(captured_tl) == 3
                                    ):
                                        tl_data = dict(captured_tl[2])
                                    else:
                                        tl_data = {}
                                    for ref in cached_native_ok:
                                        self._apply_timeline_entry(
                                            event,
                                            ref,
                                            memo_entry.timeline_entries.get(ref),
                                            tl_data,
                                        )
                                    event.set_extra(
                                        "_timeline_verified",
                                        (
                                            scope,
                                            event.get_extra("_trace_persona_id"),
                                            tl_data,
                                        ),
                                    )
                                timeline_snapshot = event.get_extra("_timeline_verified")
                                if not record_exposure:
                                    event.set_extra("_timeline_verified", None)
                            if (
                                memo_key is not None
                                and tx_native_ver is not None
                                and tx_replay_ver is not None
                                and native_authorized
                                and builtin_ext_policies
                                and not stale_words
                            ):
                                # A native ancestor can depend on live delivery
                                # visibility or external sources even when the
                                # history binding has no explicit external refs.
                                delivery_refs = (call_memo or {}).get(
                                    "native_delivery", ()
                                )
                                ext_dep_refs = (call_memo or {}).get(
                                    "native_ext_deps", ()
                                )
                                native_add = [
                                    ref
                                    for ref, record in records.items()
                                    if ref not in always_live_native
                                    and ref not in delivery_refs
                                    and ref not in ext_dep_refs
                                    and record.get("state") == "available"
                                ]
                                timeline_add: dict = {}
                                if native_add and callable(
                                    getattr(
                                        self.sources, "source_validation_rows", None
                                    )
                                ):
                                    decoded_snap = (
                                        self.sources.source_validation_rows(
                                            session, "native_decoded"
                                        )
                                        or {}
                                    )
                                    for ref in native_add:
                                        parsed = decoded_snap.get((scope, *ref))
                                        if parsed:
                                            timeline_add[ref] = (
                                                self._extract_timeline_entry(parsed[0])
                                            )
                                ext_add = (
                                    [
                                        ref
                                        for ref, ok in checked_hist_ext.items()
                                        if ok
                                        and ref not in ext_tainted_out
                                        and ref not in live_external
                                    ]
                                    if supports_tainted_out and checked_hist_ext
                                    else []
                                )
                                self._update_verified_ref_memo(
                                    memo_key,
                                    tx_native_ver,
                                    tx_replay_ver,
                                    native_add=native_add,
                                    timeline_add=timeline_add,
                                    ext_add=ext_add,
                                )
                            from astrbot.core.utils.turn_timing import get_turn_timing

                            _t = get_turn_timing(event)
                            if _t is not None and _t.enabled:
                                _dag = session.info.get("_ext_dag_stats")
                                if _dag:
                                    if _dag.get("visits"):
                                        _t.record_counter(
                                            "history_ext_dag_visits", _dag["visits"]
                                        )
                                    if _dag.get("memo_hits"):
                                        _t.record_counter(
                                            "history_ext_dag_memo_hits", _dag["memo_hits"]
                                        )
                                _t.record_counter(
                                    "history_native_refs_unique", len(references)
                                )
                                _t.record_counter(
                                    "history_ext_refs_unique",
                                    len(external | live_external),
                                )
                                if cached_native_ok:
                                    _t.record_counter(
                                        "history_verified_native_hits",
                                        len(cached_native_ok),
                                    )
                                if cached_ext_ok:
                                    _t.record_counter(
                                        "history_verified_ext_hits",
                                        len(cached_ext_ok),
                                    )
                                if memo_miss_reason is not None:
                                    _t.record_counter(
                                        f"history_verified_memo_miss_{memo_miss_reason}",
                                        1,
                                    )
                                if ext_tainted_out:
                                    _t.record_counter(
                                        "history_verified_memo_miss_delivery_tainted",
                                        len(ext_tainted_out),
                                    )
                    except SourceSnapshotChanged:
                        if not optimistic:
                            raise
                    else:
                        break
        except Exception:
            if turn_ctx is not None:
                turn_ctx.preflight_history = None
            if callable(getattr(event, "set_extra", None)):
                event.set_extra("_companion_history_lineage", None)
            if record_exposure:
                self._record_epoch_failure(event, conversation_id, scope, persona)
            raise
        if result is None:
            result = _refresh_contact_history(filter_history_messages(messages, allowed))
            result = _drop_stale_group_words(result, stale_words)
            if (
                turn_ctx is not None
                and not turn_ctx.invalidated
                and stamp_now is not None
                and _authority_stamp_matches(self.database, stamp_now)
                and not stale_words
                and not delivery_checked
                and tx_global_ver is not None
                and builtin_ext_policies
            ):
                turn_ctx.preflight_history = _PreflightHistorySnapshot(
                    sqlite_stamp=stamp_now,
                    scope=scope,
                    persona=persona,
                    conversation_id=conversation_id,
                    scope_epoch=scope_epoch_now,
                    prepared=prepared,
                    replacement=replacement,
                    msg_ids=msg_ids,
                    binding_ids=binding_ids,
                    injected=frozenset(injected),
                    core=frozenset(core),
                    journal=frozenset(journal),
                    adjacent=frozenset(adjacent),
                    group_word_refs=group_word_refs,
                    desk_hub_version=desk_hub_ver,
                    references=frozenset(references),
                    external=frozenset(external),
                    live_external=frozenset(live_external),
                    result=list(result),
                    checked=dict(checked),
                    live_allowed=dict(live_allowed),
                    external_allowed=dict(external_allowed),
                    native_authorized=native_authorized,
                    timeline_verified=timeline_snapshot,
                    binding_permissions={
                        id(m._source_binding): (m._source_binding, ok)
                        for m, ok in zip(messages, allowed)
                        if m._source_binding is not None
                    },
                )
        base_native = set(core) | set(adjacent)
        base_native.update(journal)
        # Single binding DAG walk serving both exposure-epoch tracking and
        # _companion_history_binding (system messages skipped for both;
        # _no_save messages excluded only from _companion_history_binding).
        track_epoch = record_exposure and conversation_id is not None
        current_native = set(base_native) if track_epoch else None
        if track_epoch and prepared is not None:
            current_native.update(
                (source.message_id, source.revision) for source in prepared.sources
            )
        current_injected = set(injected) if track_epoch else None
        current_external = set() if track_epoch else None
        refs = set(base_native)
        refs.update(
            (source.message_id, source.revision)
            for source in prepared.sources
            if source.message_id == prepared.current_id
        )
        complete, external = True, set(injected)
        epoch_visited: set[int] = set()
        bind_visited: set[int] = set()
        for message in result:
            if message.role == "system":
                continue
            root = message._source_binding
            if track_epoch and root is not None:
                binding = root
                while binding is not None and id(binding) not in epoch_visited:
                    epoch_visited.add(id(binding))
                    if binding.scope != scope or binding.persona_id != persona:
                        break
                    current_native.update(binding._refs)
                    current_external.update(binding._external_refs)
                    binding = binding.base
            if message._no_save:
                continue
            if root is None:
                complete = False
                continue
            complete = complete and root.complete
            binding = root
            while binding is not None and id(binding) not in bind_visited:
                bind_visited.add(id(binding))
                refs.update(binding._refs)
                external.update(binding._external_refs)
                binding = binding.base
        if track_epoch:
            can_continue = (
                existing_epoch is not None
                and existing_epoch.scope == scope
                and existing_epoch.persona_id == persona
                and all(
                    checked.get(ref, False) for ref in existing_epoch.exposed_native
                )
                and all(
                    live_allowed.get(ref, False)
                    for ref in existing_epoch.exposed_injected
                )
                and all(
                    external_allowed.get(ref, False)
                    for ref in existing_epoch.exposed_external
                )
            )
            if can_continue:
                existing_epoch.exposed_native.update(current_native)
                existing_epoch.exposed_injected.update(current_injected)
                existing_epoch.exposed_external.update(current_external)
                entry = existing_epoch
            else:
                next_epoch = (
                    existing_epoch.epoch + 1 if existing_epoch is not None else 0
                )
                entry = _AuthorityEpochEntry(
                    scope=scope,
                    persona_id=persona,
                    epoch=next_epoch,
                    exposed_native=current_native,
                    exposed_external=current_external,
                    exposed_prefix_keys=(),
                    exposed_injected=current_injected,
                )
                self._authority_epochs[conversation_id] = entry
            self._authority_epochs.move_to_end(conversation_id)
            while len(self._authority_epochs) > MAX_TRACKED_CONVERSATIONS:
                self._authority_epochs.popitem(last=False)
            set_extra = getattr(event, "set_extra", None)
            if callable(set_extra):
                set_extra(
                    "_companion_agy_authority_epoch",
                    f"{self._boot_nonce}-{entry.epoch}",
                )
        if refs:
            event.set_extra(
                "_companion_history_binding",
                HistorySourceBinding(
                    scope,
                    persona,
                    tuple(sorted(refs)),
                    complete,
                    external_refs=tuple(
                        sorted(
                            external,
                            key=lambda ref: (
                                ref.namespace,
                                ref.source_id,
                                ref.revision,
                            ),
                        )
                    ),
                ),
            )
        if any(message._reply_delivery is not None for message in result):
            result = [message.for_delivery_context() for message in result]
        return result

    @staticmethod
    def _is_builtin_ext_policy(policy) -> bool:
        """Return True iff ``policy`` is a built-in ``astrbot.core.*`` callable."""
        owner = getattr(policy, "__self__", None)
        func = getattr(policy, "__func__", None)
        if owner is not None and func is not None:
            owner_mod = getattr(type(owner), "__module__", "") or ""
            func_mod = getattr(func, "__module__", "") or ""
            return owner_mod.startswith("astrbot.core.") and func_mod.startswith(
                "astrbot.core."
            )
        if inspect.isfunction(policy):
            return (getattr(policy, "__module__", "") or "").startswith("astrbot.core.")
        return (getattr(type(policy), "__module__", "") or "").startswith(
            "astrbot.core."
        )

    async def authorized(self, event, binding):
        """Recheck complete source lineage in one current host transaction.

        Args:
            event: Currently selected account/window/persona.
            binding: Stored evidence, never an authorization grant by itself.

        Returns:
            True only if every exact dependency is still currently readable.
        """
        if (
            not isinstance(binding, HistorySourceBinding)
            or not binding.complete
            or binding.scope != self.sources._scope(event)
            or binding.persona_id != event.get_extra("_trace_persona_id")
        ):
            return False
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            self.sources.share_source_validation_rows(session)
            bind_call_memo = getattr(self.sources, "_bind_call_memo", None)
            record_timing = getattr(self.sources, "_record_source_graph_timing", None)
            memo_cm = (
                bind_call_memo(session, None)
                if callable(bind_call_memo)
                else nullcontext((None, False))
            )
            with memo_cm as (call_memo, own_memo):
                try:
                    native_checks = _UniqueChecksList()
                    records = await self.sources.read_many_in_session(
                        session,
                        event,
                        binding.source_refs,
                        _checks=native_checks,
                        states_only=True,
                    )
                    if any(
                        record.get("state") != "available"
                        for record in records.values()
                    ):
                        return False
                    references = binding.external_refs
                    external_allowed = (
                        await self.sources.external_revision_access_in_session(
                            session, event, references
                        )
                    )
                finally:
                    if (
                        own_memo
                        and call_memo is not None
                        and callable(record_timing)
                    ):
                        cstats = call_memo["stats"]
                        if (
                            cstats["nodes"]
                            or cstats["ref_occurrences"]
                            or cstats["raw_rows_read"]
                            or cstats["cache_hits"]
                            or cstats["policy_calls"]
                        ):
                            record_timing(event, cstats)
            return (
                binding.scope == self.sources._scope(event)
                and binding.persona_id == event.get_extra("_trace_persona_id")
                and self.sources._authority_current(event, native_checks)
                and all(external_allowed.get(ref, False) for ref in references)
            )
