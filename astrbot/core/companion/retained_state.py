"""Scoped retained bot assessments using original archive and source ownership."""

import hashlib
import json
import math
import re
import time
from datetime import UTC, datetime

from sqlalchemy import func, select, text

from astrbot.core.agent.message import SourceReference
from astrbot.core.db.po import CompanionHead, CompanionRevision
from astrbot.core.instance_memory_files import load_memory_files

from .configured_actions import ConfiguredActions
from .memory_import import _append
from .settings import capability_enabled, memory_scope_enabled
from .social import participant_context
from .soul.service import verified_owner_turn_domain

NAMESPACE = "retained_soul_state"


def _recalled_keepsakes(context, event, prepared, extended):
    """Select archived quotes only for a relevant, verified owner recollection."""
    current = next(
        (
            source
            for source in prepared.sources
            if source.message_id == prepared.current_id
        ),
        None,
    )
    if (
        prepared.execution is not None
        or current is None
        or current.source_kind != "platform_message"
        or current.sender_id != event.get_sender_id()
        or not current.text
        or verified_owner_turn_domain(
            context, persona_id=event.get_extra("_trace_persona_id"), event=event
        )
        != prepared.domain
    ):
        return {}
    query = current.text.strip()
    # Affection or a correction in the live conversation is not itself a
    # request to revive old praise. Preserve the archive for explicit recall.
    recall = re.search(
        r"以前|之前|过去|上次|那次|当时|记得|记不记|回忆|说过|夸过|收藏|剪贴|翻翻",
        query,
    )
    if not recall:
        return {}
    quotes = re.findall(r"""[“「‘"']([^”」’"'\n]{3,80})[”」’"']""", query)
    selected = {}
    for key, cue in (
        ("praise_jar", r"夸(?!张|大|饰)|表扬|称赞|赞美"),
        ("master_scrapbook", r"剪贴|收藏|摘录|留过的话"),
    ):
        if not quotes and not re.search(cue, query):
            continue
        rows = [
            dict(row)
            for row in extended.get(key, ())
            if str(row.get("sender_id") or "") == current.sender_id
            and (not row.get("session") or row["session"] == event.unified_msg_origin)
            and (
                not quotes
                or any(
                    piece in str(row.get("quote") or row.get("text") or "")
                    for piece in quotes
                )
            )
        ]
        if rows:
            selected[key] = sorted(
                rows, key=lambda row: str(row.get("ts") or ""), reverse=True
            )[:2]
    return selected


class RetainedSoulState:
    """Read explicit original-session state without creating human facts or effects."""

    # SourceManager still validates a live origin before checking the archive.
    # The selected archive and state policy are the same for all such origins.
    grant_independent = True

    def __init__(self, context):
        self.context, self.authority, self.sources = (
            context,
            context.companion,
            context.sources,
        )
        self.database = self.sources.database
        self._active, self._closed = False, False
        self._configured = None
        self._commitment_policy = lambda: {
            "enabled": capability_enabled(
                getattr(self.context, "companion_configuration", {}), "memory"
            )
        }

    def initialize(self):
        """Attach this lifecycle's exact source policy and retained-state owner.

        Raises:
            ValueError: This owner is closed or another owner is already attached.
        """
        configured = getattr(self.context, "companion_configured_actions", None)
        if (
            self._closed
            or getattr(self.context, "companion_retained_state", None)
            not in (None, self)
            or self.sources.external_source_policies.get(NAMESPACE) not in (None, self)
            or (
                configured is not None
                and (
                    not isinstance(configured, ConfiguredActions)
                    or configured._closed
                    or configured._policies.get("retained.commitment")
                    not in (None, self._commitment_policy)
                )
            )
        ):
            raise ValueError("Another retained-state owner is attached")
        if configured is not None:
            configured.register("retained.commitment", self._commitment_policy)
            self._configured = configured
        self.context.companion_retained_state = self
        self.sources.external_source_policies[NAMESPACE] = self
        self._active = True

    def _current(self, event=None):
        """Recheck actual owners and current memory activation without a grant cache."""
        hooks = getattr(self.context, "companion_hooks", None)
        return (
            self._active
            and not self._closed
            and self.context.companion is self.authority
            and self.context.sources is self.sources
            and getattr(self.context, "companion_retained_state", None) is self
            and self.sources.external_source_policies.get(NAMESPACE) is self
            and hooks is not None
            and hooks.active
            and hooks.context is self.context
            and (
                event is None
                or event.get_extra("_companion_hook_owner") in (None, hooks)
            )
            and capability_enabled(
                getattr(self.context, "companion_configuration", {}), "memory"
            )
        )

    async def bind(
        self,
        *,
        source_identity,
        domains=None,
        self_domains=(),
        include_extended_state=False,
        expected_previous_digest=None,
    ):
        """Bind exact retained session assessments to trusted current migration targets.

        Args:
            source_identity: Stable original file archive already captured losslessly.
            domains: Exact original UMO to current native six-field domain mapping.
            self_domains: Explicit four-field account/persona bindings for global self
                mood and private friend intention metadata.
            include_extended_state: Whether to project scoped social notes, choices,
                bond memories, owner keepsakes, continuity records and action receipts.
            expected_previous_digest: Previous selected mind-state file SHA256 for
                an edit or retarget. Unrelated diary edits do not change this token.

        Returns:
            Bound/unchanged state and the selected original file digest.

        Raises:
            ValueError: The original state, target, owner or previous digest is invalid.
        """
        if domains is None and isinstance(self_domains, (list, tuple)):
            domains = {}
        if (
            not self._current()
            or not isinstance(domains, dict)
            or not isinstance(self_domains, (list, tuple))
            or type(include_extended_state) is not bool
        ):
            raise ValueError("Retained-state binding owner is unavailable")
        snapshot = await load_memory_files(
            self.database, source_identity=source_identity
        )
        selected = next(
            (file for file in snapshot.files if file.name == "mind_state.json"), None
        )
        if selected is None:
            raise ValueError("Original mind-state file is unavailable")
        original = json.loads(selected.content.decode("utf-8-sig"))
        if not isinstance(original, dict):
            raise ValueError("Original mind-state document is invalid")
        emotions, thoughts = (
            original.get("session_emotions", {}),
            original.get("pending_reflections", []),
        )
        if not isinstance(emotions, dict) or not isinstance(thoughts, list):
            raise ValueError("Original scoped mind-state fields are invalid")
        self_affect = []
        self_targets = {}
        recent_thoughts = original.get("recent_thoughts", [])
        if self_domains:
            self_emotions = original.get("emotions", {})
            emotion_ts = original.get("emotion_ts", {})
            platform_self_ids = original.get("platform_self_ids", {})
            if (
                not isinstance(self_emotions, dict)
                or not isinstance(emotion_ts, dict)
                or not isinstance(recent_thoughts, list)
                or not isinstance(platform_self_ids, dict)
            ):
                raise ValueError("Original self affect fields are invalid")
            for name, stamp in emotion_ts.items():
                if (
                    not isinstance(name, str)
                    or not name
                    or (
                        stamp is not None
                        and (
                            type(stamp) not in (int, float) or not math.isfinite(stamp)
                        )
                    )
                ):
                    raise ValueError("Original self affect time is invalid")
            for name, value in self_emotions.items():
                if (
                    not isinstance(name, str)
                    or not name
                    or type(value) not in (int, float)
                    or not math.isfinite(value)
                    or not 0 <= value <= 1
                ):
                    raise ValueError("Original self affect value is invalid")
                self_affect.append(
                    {
                        "name": name,
                        "original_value": value,
                        "observed_at": emotion_ts.get(name),
                    }
                )
            for self_domain in self_domains:
                if not isinstance(self_domain, str):
                    raise ValueError("Retained self-state target is invalid")
                try:
                    parts = json.loads(self_domain)
                except ValueError as error:
                    raise ValueError("Retained self-state target is invalid") from error
                if (
                    not isinstance(parts, list)
                    or len(parts) != 4
                    or parts[0] != "aiocqhttp"
                    or not all(isinstance(part, str) and part for part in parts)
                ):
                    raise ValueError("Retained self-state target is invalid")
                expected_self = platform_self_ids.get(parts[1])
                if not isinstance(expected_self, str) or expected_self != parts[2]:
                    raise ValueError(
                        "Retained self-state target does not match platform_self_ids"
                    )
                account_key = (parts[0], parts[1], parts[2])
                if (
                    account_key in self_targets
                    and self_targets[account_key] != self_domain
                ):
                    raise ValueError(
                        "Retained self-state cannot bind one account to multiple personas"
                    )
                self_targets[account_key] = self_domain
        if include_extended_state:
            social_map = original.get("social_context", {})
            choice_map = original.get("conversation_choices", {})
            bond_map = original.get("bond_memory", {})
            praise_list = original.get("praise_jar", [])
            scrapbook_list = original.get("master_scrapbook", [])
            warm_map = original.get("warm_treasure_by_session", {})
            continuity_map = original.get("continuity_records", {})
            receipt_map = original.get("action_receipts", {})
            if (
                not isinstance(social_map, dict)
                or not isinstance(choice_map, dict)
                or not isinstance(bond_map, dict)
                or not isinstance(praise_list, list)
                or not isinstance(scrapbook_list, list)
                or not isinstance(warm_map, dict)
                or not isinstance(continuity_map, dict)
                or not isinstance(receipt_map, dict)
            ):
                raise ValueError("Original extended mind-state fields are invalid")
        archive_id = hashlib.sha256(source_identity.encode()).hexdigest()
        archive_domain = json.dumps(
            ["legacy_memory_files", archive_id], separators=(",", ":")
        )
        file_id = hashlib.sha256(
            json.dumps([archive_id, "mind_state.json"], separators=(",", ":")).encode()
        ).hexdigest()
        file_digest = hashlib.sha256(selected.content).hexdigest()
        for scope, domain in domains.items():
            parts = json.loads(domain)
            if (
                len(parts) != 6
                or parts[0] != "aiocqhttp"
                or not all(isinstance(part, str) and part for part in parts)
                or scope != parts[1] + ":" + parts[4] + ":" + parts[5]
            ):
                raise ValueError("Retained-state session differs from native target")
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            root_key = archive_domain, "legacy_memory_files", archive_id
            root = await session.get(CompanionHead, root_key)
            manifest = (
                await session.get(CompanionRevision, (*root_key, root.revision))
                if root and root.allowed
                else None
            )
            if (
                manifest is None
                or json.loads(manifest.payload)["digest"] != snapshot.digest
            ):
                raise ValueError("Original state archive changed during binding")
            reference = next(
                (
                    ref
                    for ref in json.loads(manifest.payload)["files"]
                    if ref["id"] == file_id
                ),
                None,
            )
            if reference is None:
                raise ValueError("Original state file is not current")
            changed = False
            old = (
                await session.execute(
                    select(CompanionHead, CompanionRevision)
                    .join(
                        CompanionRevision,
                        (CompanionHead.domain == CompanionRevision.domain)
                        & (CompanionHead.kind == CompanionRevision.kind)
                        & (CompanionHead.entry_id == CompanionRevision.entry_id)
                        & (CompanionHead.revision == CompanionRevision.revision),
                    )
                    .where(
                        CompanionHead.kind.in_(
                            ("retained_soul_binding", "retained_soul_self_binding")
                        ),
                        CompanionHead.allowed,
                        func.json_extract(CompanionRevision.payload, "$.archive_id")
                        == archive_id,
                    )
                )
            ).all()
            for head, row in old:
                payload = json.loads(row.payload)
                if (
                    head.kind == "retained_soul_binding"
                    and domains.get(payload["original_session"]) == head.domain
                ) or (
                    head.kind == "retained_soul_self_binding"
                    and self_targets.get(tuple(payload["self_account"])) == head.domain
                ):
                    continue
                if expected_previous_digest != payload["file_sha256"]:
                    raise ValueError(
                        "Retained-state retarget requires original file digest"
                    )
                await _append(
                    session,
                    head.domain,
                    head.kind,
                    head.entry_id,
                    payload,
                    allowed=False,
                )
                changed = True
            for scope, domain in domains.items():
                values = emotions.get(scope, {})
                if not isinstance(values, dict):
                    raise ValueError("Original session affect mapping is invalid")
                affect = []
                for name, record in values.items():
                    if (
                        not isinstance(name, str)
                        or not name
                        or not isinstance(record, dict)
                    ):
                        raise ValueError("Original session affect entry is invalid")
                    value, stamp = record.get("value"), record.get("ts")
                    if (
                        type(value) not in (int, float)
                        or not math.isfinite(value)
                        or not 0 <= value <= 1
                    ):
                        raise ValueError("Original session affect value is invalid")
                    if stamp is not None and (
                        type(stamp) not in (int, float) or not math.isfinite(stamp)
                    ):
                        raise ValueError("Original session affect time is invalid")
                    affect.append(
                        {"name": name, "original_value": value, "observed_at": stamp}
                    )
                pending = [
                    row
                    for row in thoughts
                    if isinstance(row, dict)
                    and row.get("session_id") == scope
                    and row.get("status") == "active"
                ]
                data = {"session_affect": affect, "pending_reflections": pending}
                if include_extended_state:
                    peers_raw = social_map.get(scope, {})
                    choice_raw = choice_map.get(scope)
                    warm_until = warm_map.get(scope)
                    receipt_rows = receipt_map.get(scope, [])
                    if (
                        not isinstance(peers_raw, dict)
                        or (choice_raw is not None and not isinstance(choice_raw, dict))
                        or (
                            warm_until is not None
                            and (
                                type(warm_until) not in (int, float)
                                or not math.isfinite(warm_until)
                            )
                        )
                        or not isinstance(receipt_rows, list)
                    ):
                        raise ValueError("Original extended session state is invalid")
                    peers = {}
                    for peer_id, note in peers_raw.items():
                        if (
                            not isinstance(peer_id, str)
                            or not peer_id
                            or not isinstance(note, dict)
                        ):
                            raise ValueError("Original social context entry is invalid")
                        peers[peer_id] = dict(note)
                    choice_entry = (
                        dict(choice_raw) if isinstance(choice_raw, dict) else None
                    )
                    if choice_entry and choice_entry.get("choice") in {"end", "silent"}:
                        sender = str(choice_entry.get("sender_id") or "")
                        if sender.isascii() and sender.isdigit() and int(sender) > 0:
                            peers.setdefault(sender, dict(choice_entry))
                    bonds = []
                    for person, entries in bond_map.items():
                        if not isinstance(person, str) or not isinstance(entries, list):
                            raise ValueError("Original bond memory entry is invalid")
                        for entry in entries:
                            if not isinstance(entry, dict):
                                raise ValueError("Original bond memory row is invalid")
                            if entry.get("session") == scope:
                                bonds.append({"person": person, **entry})
                    praises = [
                        dict(row)
                        for row in praise_list
                        if isinstance(row, dict) and row.get("session") == scope
                    ]
                    scrapbook = [
                        dict(row)
                        for row in scrapbook_list
                        if isinstance(row, dict) and row.get("session") == scope
                    ]
                    continuities = []
                    for record_id, row in continuity_map.items():
                        if not isinstance(row, dict):
                            raise ValueError("Original continuity record is invalid")
                        if row.get("session") == scope:
                            continuities.append(
                                {
                                    "id": row.get("id") or record_id,
                                    **row,
                                }
                            )
                    receipts = []
                    for row in receipt_rows:
                        if not isinstance(row, dict):
                            raise ValueError("Original action receipt entry is invalid")
                        projected = dict(row)
                        projected["platform_acknowledged"] = False
                        receipts.append(projected)
                    data["extended"] = {
                        "social_context": peers,
                        "conversation_choice": choice_entry,
                        "bond_memory": bonds,
                        "praise_jar": praises,
                        "master_scrapbook": scrapbook,
                        "warm_treasure_until": warm_until,
                        "continuity_records": continuities,
                        "action_receipts": receipts,
                    }
                identity = hashlib.sha256(
                    json.dumps([archive_id, scope], separators=(",", ":")).encode()
                ).hexdigest()
                binding = {
                    "archive_id": archive_id,
                    "archive_domain": archive_domain,
                    "file_id": file_id,
                    "file_revision": reference["revision"],
                    "file_sha256": file_digest,
                    "original_session": scope,
                    "data": data,
                }
                head = await session.get(
                    CompanionHead, (domain, "retained_soul_binding", identity)
                )
                previous = (
                    await session.get(
                        CompanionRevision,
                        (domain, "retained_soul_binding", identity, head.revision),
                    )
                    if head
                    else None
                )
                if previous is not None:
                    prior = json.loads(previous.payload)
                    if prior == binding and head.allowed:
                        continue
                    if expected_previous_digest != prior["file_sha256"]:
                        raise ValueError("Retained-state file changed")
                await _append(
                    session, domain, "retained_soul_binding", identity, binding
                )
                changed = True
            for account_key, self_domain in self_targets.items():
                _family, platform_id, self_id = account_key
                friend_seen = {}
                for entry in reversed(recent_thoughts):
                    if (
                        not isinstance(entry, dict)
                        or entry.get("type") != "autonomous_reflection"
                        or entry.get("target_type") != "friend"
                        or entry.get("planning_platform") != platform_id
                        or entry.get("planning_self_id") != self_id
                    ):
                        continue
                    friend_id = str(entry.get("target_id") or "")
                    if (
                        not friend_id.isascii()
                        or not friend_id.isdigit()
                        or int(friend_id) <= 0
                        or friend_id in friend_seen
                    ):
                        continue
                    impulse = entry.get("impulse")
                    friend_seen[friend_id] = (
                        {
                            key: entry[key]
                            for key in (
                                "planned_at",
                                "impulse",
                                "action",
                                "private_sent",
                                "fail_reason",
                            )
                            if key in entry
                        }
                        if isinstance(impulse, str) and impulse
                        else None
                    )
                self_identity = hashlib.sha256(
                    json.dumps(
                        [archive_id, *account_key], separators=(",", ":")
                    ).encode()
                ).hexdigest()
                self_binding = {
                    "archive_id": archive_id,
                    "archive_domain": archive_domain,
                    "file_id": file_id,
                    "file_revision": reference["revision"],
                    "file_sha256": file_digest,
                    "self_account": list(account_key),
                    "data": {
                        "self_affect": self_affect,
                        "friend_intentions": {
                            key: val
                            for key, val in friend_seen.items()
                            if val is not None
                        },
                    },
                }
                self_head = await session.get(
                    CompanionHead,
                    (self_domain, "retained_soul_self_binding", self_identity),
                )
                self_prev = (
                    await session.get(
                        CompanionRevision,
                        (
                            self_domain,
                            "retained_soul_self_binding",
                            self_identity,
                            self_head.revision,
                        ),
                    )
                    if self_head
                    else None
                )
                if self_prev is not None:
                    prior_self = json.loads(self_prev.payload)
                    if prior_self == self_binding and self_head.allowed:
                        continue
                    if expected_previous_digest != prior_self["file_sha256"]:
                        raise ValueError("Retained-state file changed")
                await _append(
                    session,
                    self_domain,
                    "retained_soul_self_binding",
                    self_identity,
                    self_binding,
                )
                changed = True
            if not self._current():
                raise ValueError("Retained-state owner changed during binding")
            await session.commit()
        return {
            "state": "bound" if changed else "unchanged",
            "file_digest": file_digest,
        }

    async def activate_commitments(
        self,
        *,
        source_identity,
        domains=None,
        self_domains=(),
        include_extended_state=False,
        expected_previous_digest=None,
        not_before=None,
    ):
        """Promote untouched active scheduled commitments into durable native jobs.

        Args:
            source_identity: Stable original file archive already captured losslessly.
            domains: Optional original UMO to current six-field domain mapping to bind.
            self_domains: Optional four-field account/persona bindings forwarded on bind.
            include_extended_state: Whether to project extended state when binding.
            expected_previous_digest: Previous mind-state SHA256 when rebinding.
            not_before: Optional epoch cutoff below which unpromoted past-due
                legacy commitments are skipped rather than auto-dispatched.

        Returns:
            Activation summary and per-commitment promotion receipts.

        Raises:
            ValueError: Owners, archive digest, route or commitment fields are invalid.
        """
        scheduler = getattr(self.context, "companion_scheduler", None)
        configured = getattr(self.context, "companion_configured_actions", None)
        if (
            not self._current()
            or scheduler is None
            or getattr(scheduler, "_closed", True)
            or not isinstance(configured, ConfiguredActions)
            or configured._closed
            or not isinstance(source_identity, str)
            or not source_identity.strip()
            or (
                not_before is not None
                and (
                    type(not_before) not in (int, float)
                    or not math.isfinite(not_before)
                )
            )
        ):
            raise ValueError("Retained commitment activation owner is unavailable")
        if domains is not None:
            await self.bind(
                source_identity=source_identity,
                domains=domains,
                self_domains=self_domains,
                include_extended_state=include_extended_state,
                expected_previous_digest=expected_previous_digest,
            )
        snapshot = await load_memory_files(
            self.database, source_identity=source_identity
        )
        if snapshot is None:
            raise ValueError("Original state archive was not captured")
        archive_id = hashlib.sha256(source_identity.encode()).hexdigest()
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            rows = (
                await session.execute(
                    select(CompanionHead, CompanionRevision)
                    .join(
                        CompanionRevision,
                        (CompanionHead.domain == CompanionRevision.domain)
                        & (CompanionHead.kind == CompanionRevision.kind)
                        & (CompanionHead.entry_id == CompanionRevision.entry_id)
                        & (CompanionHead.revision == CompanionRevision.revision),
                    )
                    .where(
                        CompanionHead.kind == "retained_soul_binding",
                        CompanionHead.allowed,
                        func.json_extract(CompanionRevision.payload, "$.archive_id")
                        == archive_id,
                    )
                    .order_by(CompanionHead.domain, CompanionHead.entry_id)
                )
            ).all()
            bindings = []
            for head, row in rows:
                binding = json.loads(row.payload)
                if domains is not None and (
                    domains.get(binding["original_session"]) != head.domain
                ):
                    continue
                if not await self._file_available(session, binding):
                    raise ValueError(
                        "Original state archive changed before commitment activation"
                    )
                bindings.append((head.domain, head.entry_id, head.revision, binding))
        results = []
        promoted = False
        for domain, binding_id, binding_revision, binding in bindings:
            _family, instance, bot, _persona, kind, target = json.loads(domain)
            group_id = target if kind == "GroupMessage" else ""
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN"))
                existing_intent_ids = set(
                    (
                        await session.execute(
                            select(CompanionHead.entry_id)
                            .join(
                                CompanionRevision,
                                (CompanionHead.domain == CompanionRevision.domain)
                                & (CompanionHead.kind == CompanionRevision.kind)
                                & (CompanionHead.entry_id == CompanionRevision.entry_id)
                                & (
                                    CompanionHead.revision == CompanionRevision.revision
                                ),
                            )
                            .where(
                                CompanionHead.domain == domain,
                                CompanionHead.kind == "intention",
                                CompanionHead.allowed,
                                func.json_extract(
                                    CompanionRevision.payload,
                                    "$._retained_thought.binding_id",
                                )
                                == binding_id,
                            )
                        )
                    ).scalars()
                )
            active_ids = set()
            for original in binding["data"]["pending_reflections"]:
                if not isinstance(original, dict):
                    raise ValueError("Retained commitment entry is invalid")
                scheduled_time = original.get("scheduled_time")
                if scheduled_time is None:
                    continue
                if (
                    type(scheduled_time) not in (int, float)
                    or not math.isfinite(scheduled_time)
                    or scheduled_time <= 0
                ):
                    raise ValueError("Retained commitment schedule time is invalid")
                if (
                    not isinstance(original.get("id"), str)
                    or not original["id"]
                    or not isinstance(original.get("content"), str)
                    or not original["content"].strip()
                ):
                    raise ValueError("Retained commitment fields are invalid")
                key = (
                    "retained:"
                    + hashlib.sha256(
                        json.dumps(
                            [
                                binding["archive_id"],
                                binding["original_session"],
                                original["id"],
                            ],
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest()[:48]
                )
                intent_id = (
                    "intent_"
                    + hashlib.sha256(
                        json.dumps([domain, key], separators=(",", ":")).encode()
                    ).hexdigest()[:48]
                )
                occurrence_id = (
                    f"{intent_id}:"
                    + hashlib.sha256(
                        json.dumps(
                            [binding_id, binding_revision, float(scheduled_time)],
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest()[:16]
                )
                if (
                    not_before is not None
                    and float(scheduled_time) < float(not_before)
                    and intent_id not in existing_intent_ids
                ):
                    results.append(
                        {
                            "state": "skipped_past_due",
                            "intent_id": intent_id,
                            "key": key,
                            "due_at": float(scheduled_time),
                            "job_id": None,
                        }
                    )
                    continue
                active_ids.add(intent_id)
                wake_event = await configured.prepare(
                    "retained.commitment",
                    occurrence_id=occurrence_id,
                    scheduled_for=datetime.fromtimestamp(float(scheduled_time), UTC),
                    platform_id=instance,
                    bot_id=bot,
                    group_id=group_id,
                    target_id=target,
                )
                if self.authority.domain(wake_event) != domain:
                    raise ValueError(
                        "Retained commitment domain differs from current target"
                    )
                provenance = {
                    "binding_id": binding_id,
                    "binding_revision": binding_revision,
                    "reflection_id": original["id"],
                    "intent_id": intent_id,
                    "key": key,
                }
                receipt = await self.authority.promote_retained_intent(
                    wake_event,
                    intent_id=intent_id,
                    key=key,
                    due_at=float(scheduled_time),
                    reason=original["content"],
                    provenance=provenance,
                )
                job = await scheduler.arm(wake_event, intent_id)
                if receipt["state"] == "committed":
                    promoted = True
                results.append(
                    {
                        **receipt,
                        "job_id": job.job_id if job is not None else None,
                    }
                )
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN"))
                stale_rows = (
                    await session.execute(
                        select(CompanionHead.entry_id)
                        .join(
                            CompanionRevision,
                            (CompanionHead.domain == CompanionRevision.domain)
                            & (CompanionHead.kind == CompanionRevision.kind)
                            & (CompanionHead.entry_id == CompanionRevision.entry_id)
                            & (CompanionHead.revision == CompanionRevision.revision),
                        )
                        .where(
                            CompanionHead.domain == domain,
                            CompanionHead.kind == "intention",
                            CompanionHead.allowed,
                            func.json_extract(
                                CompanionRevision.payload,
                                "$._retained_thought.binding_id",
                            )
                            == binding_id,
                        )
                    )
                ).scalars()
                stale_ids = [
                    entry_id for entry_id in stale_rows if entry_id not in active_ids
                ]
            for stale_id in stale_ids:
                disarm_event = await configured.prepare(
                    "retained.commitment",
                    occurrence_id=f"{stale_id}:reconcile:{binding_revision}",
                    scheduled_for=datetime.now(UTC),
                    platform_id=instance,
                    bot_id=bot,
                    group_id=group_id,
                    target_id=target,
                )
                await scheduler.arm(disarm_event, stale_id)
        return {
            "state": "activated" if promoted else "unchanged",
            "results": results,
        }

    def _snapshot_rows(self, session, category):
        """Reuse only raw records owned by the active read transaction."""
        reader = getattr(self.sources, "source_validation_rows", None)
        if not callable(reader) or getattr(session, "sync_session", None) is None:
            return None
        return reader(session, category)

    async def _file_available(self, session, binding):
        """Verify live archive manifest membership and selected mind-state SHA256."""
        root_key = (
            binding["archive_domain"],
            "legacy_memory_files",
            binding["archive_id"],
        )
        cache = self._snapshot_rows(session, "retained_archive_rows")

        async def raw_row(model, key):
            if cache is None:
                return await session.get(model, key)
            if (model, key) not in cache:
                cache[model, key] = await session.get(model, key)
            return cache[model, key]

        root = await raw_row(CompanionHead, root_key)
        manifest = (
            await raw_row(CompanionRevision, (*root_key, root.revision))
            if root and root.allowed
            else None
        )
        if (
            manifest is None
            or {"id": binding["file_id"], "revision": binding["file_revision"]}
            not in json.loads(manifest.payload)["files"]
        ):
            return False
        file_key = binding["archive_domain"], "legacy_memory_file", binding["file_id"]
        file = await raw_row(CompanionHead, file_key)
        if (
            file is None
            or not file.allowed
            or file.revision != binding["file_revision"]
        ):
            return False
        digest_key = (*file_key, file.revision)
        if cache is not None and digest_key in cache:
            return cache[digest_key] == binding["file_sha256"]
        digest = (
            await session.execute(
                select(func.json_extract(CompanionRevision.payload, "$.sha256")).where(
                    CompanionRevision.domain == file_key[0],
                    CompanionRevision.kind == file_key[1],
                    CompanionRevision.entry_id == file_key[2],
                    CompanionRevision.revision == file.revision,
                )
            )
        ).scalar_one_or_none()
        if cache is not None:
            cache[digest_key] = digest
        return digest == binding["file_sha256"]

    async def _bound(self, session, event):
        """Read exact current binding and selected-file membership in one transaction."""
        if not self._current(event) or not await memory_scope_enabled(
            session,
            event,
            self.context.companion_configuration.get("memory", {}),
            "recall",
        ):
            return None
        raw = self._snapshot_rows(session, "retained_binding_rows")
        key = (self.authority.domain(event), str(event.unified_msg_origin))
        if raw is not None and key in raw:
            rows = raw[key]
        else:
            rows = (
                await session.execute(
                    select(CompanionHead, CompanionRevision)
                    .join(
                        CompanionRevision,
                        (CompanionHead.domain == CompanionRevision.domain)
                        & (CompanionHead.kind == CompanionRevision.kind)
                        & (CompanionHead.entry_id == CompanionRevision.entry_id)
                        & (CompanionHead.revision == CompanionRevision.revision),
                    )
                    .where(
                        CompanionHead.domain == self.authority.domain(event),
                        CompanionHead.kind == "retained_soul_binding",
                        CompanionHead.allowed,
                        func.json_extract(
                            CompanionRevision.payload, "$.original_session"
                        )
                        == str(event.unified_msg_origin),
                    )
                )
            ).all()
            if raw is not None:
                raw[key] = rows
        if len(rows) != 1:
            return None
        head, row = rows[0]
        binding = json.loads(row.payload)
        if not await self._file_available(session, binding) or not self._current(event):
            return None
        return head, binding

    async def _self_bound(self, session, event, *, verified_binding=None):
        """Read the self binding, sharing file checks within the current transaction."""
        if not self._current(event) or not await memory_scope_enabled(
            session,
            event,
            self.context.companion_configuration.get("memory", {}),
            "recall",
        ):
            return None
        self_domain = json.dumps(
            json.loads(self.authority.domain(event))[:4],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        raw = self._snapshot_rows(session, "retained_binding_rows")
        key = (self_domain, None)
        if raw is not None and key in raw:
            rows = raw[key]
        else:
            rows = (
                await session.execute(
                    select(CompanionHead, CompanionRevision)
                    .join(
                        CompanionRevision,
                        (CompanionHead.domain == CompanionRevision.domain)
                        & (CompanionHead.kind == CompanionRevision.kind)
                        & (CompanionHead.entry_id == CompanionRevision.entry_id)
                        & (CompanionHead.revision == CompanionRevision.revision),
                    )
                    .where(
                        CompanionHead.domain == self_domain,
                        CompanionHead.kind == "retained_soul_self_binding",
                        CompanionHead.allowed,
                    )
                )
            ).all()
            if raw is not None:
                raw[key] = rows
        if len(rows) != 1:
            return None
        head, row = rows[0]
        binding = json.loads(row.payload)
        same_file = verified_binding is not None and all(
            binding[field] == verified_binding[field]
            for field in (
                "archive_domain",
                "archive_id",
                "file_id",
                "file_revision",
                "file_sha256",
            )
        )
        if (
            not same_file and not await self._file_available(session, binding)
        ) or not self._current(event):
            return None
        return head, binding

    def __call__(self, event, source, grant):
        """Keep interpretation permission tied to current exact owners and domain."""
        payload = source["payload"]
        configuration = self._configuration()
        raw_config = getattr(self.context, "companion_configuration", {})
        keepsake_owners = payload.get("owner_keepsake_actors")
        if keepsake_owners:
            settings = raw_config.get("identity")
            values = settings.get("owner_ids", []) if isinstance(settings, dict) else []
            owners = (
                {
                    str(value).strip()
                    for value in values
                    if not isinstance(value, bool)
                    and isinstance(value, (str, int))
                    and str(value).strip().isascii()
                    and str(value).strip().isdigit()
                    and int(str(value).strip()) > 0
                }
                if capability_enabled(raw_config, "identity")
                and isinstance(values, list)
                else set()
            )
            if not set(keepsake_owners) <= owners:
                return False
        return (
            self._current(event)
            and payload.get("source_kind") == "retained_bot_state"
            and payload.get("domain") == self.authority.domain(event)
            and grant.get("_retained_state_configuration", configuration)
            == configuration
        )

    def _configuration(self):
        """Snapshot live settings for call-local checks, without caching permission."""
        configuration = getattr(self.context, "companion_configuration", {})
        return json.dumps(
            {
                "memory": configuration.get("memory", {}),
                "memory_enabled": capability_enabled(configuration, "memory"),
                "identity": configuration.get("identity", {}),
                "identity_enabled": capability_enabled(configuration, "identity"),
            },
            sort_keys=True,
        )

    async def in_session(self, session, event, source, grant):
        """Verify the exact selected current archive projection, never raw JSON flags."""
        if not self(event, source, grant):
            return False
        grant["_retained_state_configuration"] = self._configuration()
        bound = await self._bound(session, event)
        self_bound = await self._self_bound(
            session, event, verified_binding=bound[1] if bound else None
        )
        payload = source["payload"]
        if payload.get("binding_id") is not None:
            if (
                bound is None
                or bound[0].entry_id != payload.get("binding_id")
                or bound[0].revision != payload.get("binding_revision")
                or bound[1]["data"] != payload.get("data")
            ):
                return False
        elif bound is not None:
            return False
        if payload.get("self_binding_id") is not None:
            if (
                self_bound is None
                or self_bound[0].entry_id != payload.get("self_binding_id")
                or self_bound[0].revision != payload.get("self_binding_revision")
                or self_bound[1]["data"] != payload.get("self_data")
            ):
                return False
        elif self_bound is not None:
            return False
        return self(event, source, grant)

    async def _pending_data(self, session, event, bound):
        """Project only unclaimed original thoughts with native correction identities."""
        _head, binding = bound
        domain = self.authority.domain(event)
        pending = []
        for original in binding["data"]["pending_reflections"]:
            if not isinstance(original.get("id"), str) or not original["id"]:
                raise ValueError("Retained thought identity is unavailable")
            key = (
                "retained:"
                + hashlib.sha256(
                    json.dumps(
                        [
                            binding["archive_id"],
                            binding["original_session"],
                            original["id"],
                        ],
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()[:48]
            )
            identity = (
                "intent_"
                + hashlib.sha256(
                    json.dumps([domain, key], separators=(",", ":")).encode()
                ).hexdigest()[:48]
            )
            pending.append(
                {**original, "key": key, "intent_id": identity, "expected_revision": 0}
            )
        claimed = (
            set(
                (
                    await session.execute(
                        select(CompanionHead.entry_id).where(
                            CompanionHead.domain == domain,
                            CompanionHead.kind == "intention",
                            CompanionHead.entry_id.in_(
                                [row["intent_id"] for row in pending]
                            ),
                        )
                    )
                ).scalars()
            )
            if pending
            else set()
        )
        return {
            "session_affect": binding["data"]["session_affect"],
            "pending_reflections": [
                row for row in pending if row["intent_id"] not in claimed
            ],
        }

    async def initial_decision(self, session, event, prepared, identity, key):
        """Authorize a first native correction from the exact consumed old view.

        Args:
            session: Existing original intention write transaction.
            event: Actual current prepared native response owner.
            prepared: Exact source preparation used by this main generation.
            identity: Native intention ID issued in current retained evidence.
            key: Exact original-item native key issued with that ID.

        Returns:
            Private exact retained provenance for the native record.

        Raises:
            ValueError: The item was not consumed or its original view changed.
        """
        refs = self.authority.history._injected_refs(event, prepared)
        for ref in refs:
            if ref.namespace != NAMESPACE:
                continue
            checks = []
            source = await self.sources._read_external_in_session(
                session, event, NAMESPACE, ref.source_id, checks=checks
            )
            if (
                source.get("state") != "available"
                or source.get("revision") != ref.revision
            ):
                continue
            payload = source["payload"]
            if payload.get("binding_id") is None:
                continue
            bound = await self._bound(session, event)
            if (
                bound is None
                or bound[0].entry_id != payload["binding_id"]
                or bound[0].revision != payload["binding_revision"]
            ):
                continue
            data = await self._pending_data(session, event, bound)
            original = next(
                (
                    row
                    for row in data["pending_reflections"]
                    if row["intent_id"] == identity and row["key"] == key
                ),
                None,
            )
            if original is not None and self.sources._authority_current(event, checks):
                return {
                    "binding_id": payload["binding_id"],
                    "binding_revision": payload["binding_revision"],
                    "reflection_id": original["id"],
                    "intent_id": identity,
                    "key": key,
                }
        raise ValueError("Retained thought is not in the current consumed source")

    async def decision_available(self, session, event, provenance):
        """Check native decisions against their exact still-authorized original item.

        Args:
            session: Original read/write transaction before a native use or effect.
            event: Actual native account/window/persona consumer.
            provenance: Private program-created original binding and thought identity.

        Returns:
            Whether the exact original active thought and current binding still exist.
        """
        if not isinstance(provenance, dict):
            return False
        bound = await self._bound(session, event)
        if (
            bound is None
            or bound[0].entry_id != provenance.get("binding_id")
            or bound[0].revision != provenance.get("binding_revision")
        ):
            return False
        return any(
            row.get("id") == provenance.get("reflection_id")
            for row in bound[1]["data"]["pending_reflections"]
        ) and self._current(event)

    async def view(self, event, prepared, *, now=None):
        """Issue one stable source reference and a temporary decayed state view.

        Args:
            event: Actual native current account/window/persona consumer.
            prepared: Original immutable preparation for this request.
            now: Optional controlled evaluation time; never an inferred event time.

        Returns:
            A public temporary interpretation and exact references, or None when
            unbound/disabled. It does not schedule, execute or acknowledge actions.

        Raises:
            ValueError: Actual prepared input, source or finite evaluation time changed.
        """
        if not self._current(event):
            return None
        configuration = self._configuration()
        domain = self.authority.domain(event)
        if prepared.domain != domain:
            raise ValueError("Retained-state input domain changed")
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            bound = await self._bound(session, event)
            data = await self._pending_data(session, event, bound) if bound else None
            self_bound = await self._self_bound(
                session, event, verified_binding=bound[1] if bound else None
            )
            retained_wake = False
            if bound is not None and prepared.execution is not None:
                exec_head = await session.get(
                    CompanionHead,
                    (domain, "intention", prepared.execution.intent_id),
                )
                exec_row = (
                    await session.get(
                        CompanionRevision,
                        (
                            domain,
                            "intention",
                            prepared.execution.intent_id,
                            exec_head.revision,
                        ),
                    )
                    if exec_head and exec_head.allowed
                    else None
                )
                if exec_row is not None:
                    retained_wake = (
                        json.loads(exec_row.payload).get("_retained_thought")
                        is not None
                    )
        if bound is None and self_bound is None:
            return None
        now = time.time() if now is None else now
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ValueError("Invalid retained affect evaluation time")
        affect = []
        for record in bound[1]["data"]["session_affect"] if bound else ():
            stamp = record["observed_at"]
            value = (
                record["original_value"] * 2 ** (-max(0.0, now - stamp) / 1200.0)
                if stamp is not None
                else None
            )
            if value is None or value >= 0.05:
                affect.append({**record, "value": value})
        pending_reflections = data["pending_reflections"] if data else []
        raw_config = getattr(self.context, "companion_configuration", {})
        participants = participant_context(event, prepared, configuration=raw_config)
        prepared_actors = {
            actor_id
            for actor_id, meta in participants["actors"].items()
            if meta.get("role") == "account"
            and actor_id.isascii()
            and actor_id.isdigit()
            and int(actor_id) > 0
        }
        extra_public = {}
        owner_keepsake_actors = set()
        if self_bound is not None:
            self_affect = []
            for record in self_bound[1]["data"]["self_affect"]:
                stamp = record["observed_at"]
                value = (
                    record["original_value"] * 2 ** (-max(0.0, now - stamp) / 1200.0)
                    if stamp is not None
                    else None
                )
                if value is None or value >= 0.05:
                    self_affect.append({**record, "value": value})
            if self_affect:
                extra_public["self_affect"] = self_affect
            domain_parts = json.loads(domain)
            if (
                domain_parts[4] == "FriendMessage"
                and participants["trigger_kind"]
                not in {"configured_intention", "scheduled_intention"}
                and domain_parts[5] in prepared_actors
            ):
                friend_intent = self_bound[1]["data"]["friend_intentions"].get(
                    domain_parts[5]
                )
                if friend_intent:
                    extra_public["private_intention"] = dict(friend_intent)
        if bound is not None and "extended" in bound[1]["data"]:
            extended = bound[1]["data"]["extended"]
            peers = extended["social_context"]
            social_items = [
                {"qq": qq, **peers[qq]} for qq in sorted(prepared_actors) if qq in peers
            ]
            if social_items:
                extra_public["social_context"] = social_items
            choice = extended["conversation_choice"]
            if isinstance(choice, dict):
                choice_sender = str(choice.get("sender_id") or "")
                if (not choice_sender and not prepared_actors) or (
                    choice_sender in prepared_actors
                ):
                    projected_choice = {
                        **choice,
                        "historical_observation_only": True,
                        "blocks_voluntary_reply": False,
                    }
                    if isinstance(projected_choice.get("last_end"), dict):
                        projected_choice["last_end"] = {
                            **projected_choice["last_end"],
                            "platform_verified": False,
                        }
                    extra_public["conversation_choice"] = projected_choice
            bond_items = []
            for entry in extended["bond_memory"]:
                source_actor = str(entry.get("source_id") or "")
                if source_actor:
                    if (
                        source_actor.isascii()
                        and source_actor.isdigit()
                        and int(source_actor) > 0
                        and source_actor in prepared_actors
                    ):
                        bond_items.append(dict(entry))
                else:
                    person_id = str(entry.get("person") or "")
                    if (
                        person_id.isascii()
                        and person_id.isdigit()
                        and int(person_id) > 0
                        and person_id in prepared_actors
                    ):
                        bond_items.append(dict(entry))
            if bond_items:
                extra_public["bond_memory"] = bond_items
            keepsakes = _recalled_keepsakes(self.context, event, prepared, extended)
            if keepsakes:
                extra_public.update(keepsakes)
                owner_keepsake_actors.add(event.get_sender_id())
                warm_until = extended["warm_treasure_until"]
                if warm_until is not None and now < warm_until:
                    extra_public["warm_treasure"] = {
                        "until_at": warm_until,
                        "remaining_seconds": warm_until - now,
                    }
            if extended["continuity_records"]:
                extra_public["continuity_records"] = [
                    dict(row) for row in extended["continuity_records"]
                ]
            if extended["action_receipts"]:
                extra_public["action_receipts"] = [
                    dict(row) for row in extended["action_receipts"]
                ]
        has_public = bool(affect or pending_reflections or extra_public)
        if not has_public and not retained_wake:
            return None
        if self_bound is None and not owner_keepsake_actors:
            head, binding = bound
            payload = {
                "source_kind": "retained_bot_state",
                "domain": domain,
                "binding_id": head.entry_id,
                "binding_revision": head.revision,
                "data": binding["data"],
            }
            identity = hashlib.sha256(
                json.dumps(
                    [domain, head.entry_id, head.revision], separators=(",", ":")
                ).encode()
            ).hexdigest()
        else:
            keepsake_owners = sorted(owner_keepsake_actors)
            payload = {
                "source_kind": "retained_bot_state",
                "domain": domain,
                "binding_id": bound[0].entry_id if bound else None,
                "binding_revision": bound[0].revision if bound else None,
                "data": bound[1]["data"] if bound else None,
                "self_binding_id": self_bound[0].entry_id if self_bound else None,
                "self_binding_revision": self_bound[0].revision if self_bound else None,
                "self_data": self_bound[1]["data"] if self_bound else None,
                **(
                    {"owner_keepsake_actors": keepsake_owners}
                    if keepsake_owners
                    else {}
                ),
            }
            identity = hashlib.sha256(
                json.dumps(
                    [
                        domain,
                        payload["binding_id"],
                        payload["binding_revision"],
                        payload["self_binding_id"],
                        payload["self_binding_revision"],
                        keepsake_owners,
                    ],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        observed = await self.sources.observe_external_source(
            event,
            NAMESPACE,
            identity,
            payload,
            grant_source=prepared.execution.source_refs[0]
            if prepared.execution and prepared.execution.source_refs
            else None,
        )
        current = await self.sources.read_external_source(event, NAMESPACE, identity)
        if (
            current.get("state") != "available"
            or current.get("revision") != observed["revision"]
            or not self._current(event)
            or self.authority.domain(event) != domain
            or self._configuration() != configuration
        ):
            raise ValueError("Retained state changed before current evidence")
        public = {
            "interpretation": "retained_bot_state",
            "historical_persona_identity": "not_recorded",
            "original_platform_sources_verified": False,
            "session_affect": affect,
            "pending_reflections": pending_reflections,
            **extra_public,
        }
        reference = SourceReference(
            scope=self.sources._scope(event),
            persona_id=event.get_extra("_trace_persona_id"),
            namespace=NAMESPACE,
            source_id=identity,
            revision=observed["revision"],
        )
        return (public if has_public else None), (reference,)

    async def close(self):
        """Detach only this interpretation owner, retaining shared native services."""
        self._active, self._closed = False, True
        if self._configured is not None:
            self._configured.unregister("retained.commitment", self._commitment_policy)
            self._configured = None
        if getattr(self.context, "companion_retained_state", None) is self:
            self.context.companion_retained_state = None
        if self.sources.external_source_policies.get(NAMESPACE) is self:
            self.sources.external_source_policies.pop(NAMESPACE)
