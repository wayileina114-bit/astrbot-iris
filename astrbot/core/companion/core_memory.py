"""User-requested private resident blocks in the original source/revision store."""

import hashlib
import json
import time
from collections.abc import Mapping

from sqlalchemy import func

from astrbot.core.db.po import CompanionHead, CompanionRevision

from .settings import capability_enabled, configured_flag

_ALLOWED_KINDS = frozenset(
    {"rule", "boundary", "preference", "profile", "fact", "state"}
)


class CoreMemoryService:
    """Keep explicit stable agreements separate from similarity-based memories."""

    def __init__(self, authority):
        self.authority = authority

    def _policy(self, for_injection):
        """Resolve original live switches and whole-block selection limits.

        Args:
            for_injection: Apply resident limits, independently of tool management.

        Returns:
            Enabled state, maximum blocks, content characters and scan count.

        Raises:
            ValueError: Original configuration or selection limits are invalid.
        """
        configuration = getattr(self.authority.context, "companion_configuration", {})
        if not isinstance(configuration, Mapping):
            raise ValueError("Original core-memory configuration is unavailable")
        memory = configuration.get("memory", {})
        if not isinstance(memory, Mapping):
            raise ValueError("Original core-memory configuration is unavailable")
        core = memory.get("core_memory", {})
        if not isinstance(core, Mapping):
            raise ValueError("Original core-memory configuration is unavailable")
        active = capability_enabled(configuration, "memory") and (
            not for_injection or configured_flag(memory, "core_memory", "enabled")
        )
        if not for_injection:
            return active, 1000, None, 1000
        try:
            limit = max(1, int(core.get("max_blocks", 8)))
            budget = max(0, int(core.get("max_chars", 800)))
            scan = max(20, limit, int(core.get("scan_limit", 200)))
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("Invalid configured core-memory limits") from error
        return active, limit, budget, scan

    async def _read(self, session, event, *, for_injection):
        """Select complete authorized blocks under one original read transaction.

        Args:
            session: Original host database session, including a managing writer.
            event: Current physical private window and selected persona.
            for_injection: Include only enabled blocks within original limits.

        Returns:
            Actual current block revisions with attribution. No content is cut to
            make a partial agreement fit. Disabled blocks remain manageable.
        """
        domain = self.authority.domain(event)
        policy = self._policy(for_injection)
        if not policy[0] or event.get_group_id():
            return []
        records = await self.authority._authorized_records(
            session,
            event,
            "core_memory",
            limit=policy[3],
            order_by=(
                func.json_extract(CompanionRevision.payload, "$.priority").desc(),
                CompanionRevision.created_at.desc(),
                CompanionHead.entry_id,
            ),
        )
        selected, used = [], 0
        for head, _record, payload, refs in records:
            if (
                payload.get("target_id") != json.loads(domain)[-1]
                or for_injection
                and not payload.get("enabled", True)
            ):
                continue
            content = payload["content"]
            if for_injection and used + len(content) > policy[2]:
                continue
            selected.append(
                {
                    "id": head.entry_id,
                    "revision": head.revision,
                    **{
                        key: payload[key]
                        for key in (
                            "label",
                            "content",
                            "kind",
                            "priority",
                            "enabled",
                            "interpretation",
                        )
                    },
                    "source_refs": refs,
                }
            )
            used += len(content)
            if len(selected) >= policy[1]:
                break
        if (
            self.authority.domain(event) != domain
            or self._policy(for_injection) != policy
        ):
            return []
        return selected

    async def blocks(self, event):
        """Read resident blocks without similarity scoring or provider requests.

        Args:
            event: Actual currently selected persona and recipient window.

        Returns:
            Complete priority-ordered source-authorized private agreements.
        """
        async with self.authority.database.get_db() as session:
            return await self._read(session, event, for_injection=True)

    async def manage(
        self,
        event,
        prepared,
        *,
        action,
        label="",
        content="",
        kind="fact",
        priority=50,
        enabled=True,
        expected_revision=None,
    ):
        """Manage the actual current private user's explicitly requested blocks.

        Args:
            event: Original event with a current prepared human trigger.
            prepared: Immutable source evidence from the original main request.
            action: Original list/set/delete choice or documented alias.
            label: Stable short block label, case-insensitive within this domain.
            content: Complete stable agreement; never silently shortened.
            kind: Original rule/boundary/preference/profile/fact/state category.
            priority: Original integer priority, clamped to 0..100.
            enabled: Whether the stored block participates in resident selection.
            expected_revision: Optional trusted CAS revision; omitted by the old
                model schema and resolved atomically by this local writer.

        Returns:
            Actual committed revision, idempotent duplicate or explicit rejection.
            No success is returned before the original transaction commits.

        Raises:
            ValueError: The original input, lifecycle or current permission changed.
        """
        authority, context = self.authority, self.authority.context
        memory = getattr(context, "companion_configuration", {}).get("memory", {})
        if not self._policy(False)[0]:
            return {"ok": False, "code": "disabled"}
        if not configured_flag(memory, "core_memory", "llm_management_enabled"):
            return {"ok": False, "code": "llm_management_disabled"}
        current = next(
            (row for row in prepared.sources if row.message_id == prepared.current_id),
            None,
        )
        if (
            event.get_group_id()
            or prepared.execution is not None
            or current is None
            or current.sender_id != event.get_sender_id()
            or current.sender_id == event.get_self_id()
        ):
            return {"ok": False, "code": "private_scope_required"}
        owner = event.get_extra("_companion_hook_owner")
        domain = authority.domain(event)
        actor = current.sender_id

        def permitted():
            return (
                owner is not None
                and owner.active
                and owner.context is context
                and event.get_extra("_companion_hook_owner") is owner
                and getattr(context, "companion_hooks", None) in (None, owner)
                and context.companion is authority
                and authority.domain(event) == domain
                and event.get_sender_id() == actor
                and not event.get_group_id()
                and self._policy(False)[0]
                and configured_flag(
                    getattr(context, "companion_configuration", {}).get("memory", {}),
                    "core_memory",
                    "llm_management_enabled",
                )
            )

        aliases = {
            "list": "list",
            "get": "list",
            "查看": "list",
            "set": "set",
            "upsert": "set",
            "update": "set",
            "设置": "set",
            "修改": "set",
            "delete": "delete",
            "remove": "delete",
            "删除": "delete",
        }
        action = (
            aliases.get(action.strip().lower()) if isinstance(action, str) else None
        )
        if action is None:
            return {"ok": False, "code": "invalid_action"}
        if action != "list" and (
            not isinstance(label, str) or not label.strip() or len(label.strip()) > 80
        ):
            return {"ok": False, "code": "missing_label"}
        kind_value = "fact"
        priority_value = 50
        if action == "set":
            if (
                not isinstance(content, str)
                or not content.strip()
                or len(content.strip()) > 4000
            ):
                return {"ok": False, "code": "missing_content"}
            if not isinstance(kind, str) or kind.strip().lower() not in _ALLOWED_KINDS:
                return {"ok": False, "code": "invalid_kind"}
            kind_value = kind.strip().lower()
            if type(priority) is bool:
                return {"ok": False, "code": "invalid_priority"}
            try:
                priority_value = max(0, min(100, int(priority)))
            except (TypeError, ValueError, OverflowError):
                return {"ok": False, "code": "invalid_priority"}
            if not isinstance(enabled, bool):
                return {"ok": False, "code": "invalid_enabled"}
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            return {"ok": False, "code": "invalid_expected_revision"}
        if not permitted():
            raise ValueError("Core-memory consumer is no longer current")
        async with authority._feedback_transaction(event, prepared, []) as (
            session,
            evidence,
        ):
            if not permitted():
                raise ValueError("Core-memory permission changed while waiting")
            if action == "list":
                result = {
                    "ok": True,
                    "blocks": await self._read(session, event, for_injection=False),
                }
            else:
                normalized_label = label.strip()
                identity = hashlib.sha256(
                    json.dumps(
                        [domain, "core_memory", actor, normalized_label.casefold()],
                        ensure_ascii=False,
                    ).encode()
                ).hexdigest()
                head = await session.get(
                    CompanionHead, (domain, "core_memory", identity)
                )
                version = head.revision if head is not None else 0
                if expected_revision is not None and version != expected_revision:
                    result = {
                        "ok": False,
                        "code": "revision_conflict",
                        "id": identity,
                        "revision": version,
                    }
                elif action == "delete" and head is None:
                    result = {
                        "ok": False,
                        "code": "not_found",
                        "id": identity,
                        "revision": 0,
                    }
                else:
                    current_row = evidence[prepared.current_id]
                    refs = json.dumps(
                        [
                            {
                                "message_id": current_row.message_id,
                                "revision": current_row.revision,
                            }
                        ],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    payload = (
                        {
                            "label": normalized_label,
                            "content": content.strip(),
                            "kind": kind_value,
                            "priority": priority_value,
                            "enabled": enabled,
                            "target_id": actor,
                            "interpretation": "explicit_user_requested_block",
                        }
                        if action == "set"
                        else {
                            "deleted": True,
                            "label": normalized_label,
                            "target_id": actor,
                            "interpretation": "explicit_user_requested_block",
                        }
                    )
                    encoded = json.dumps(
                        payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    previous = (
                        await session.get(
                            CompanionRevision, (domain, "core_memory", identity, version)
                        )
                        if head is not None
                        else None
                    )
                    duplicate = head is not None and (
                        action == "delete"
                        and not head.allowed
                        or action == "set"
                        and head.allowed
                        and previous is not None
                        and previous.payload == encoded
                        and previous.source_refs == refs
                    )
                    if not duplicate:
                        version += 1
                        head = head or CompanionHead(
                            domain=domain,
                            kind="core_memory",
                            entry_id=identity,
                            revision=version,
                        )
                        head.revision, head.allowed = version, action != "delete"
                        session.add(head)
                        session.add(
                            CompanionRevision(
                                domain=domain,
                                kind="core_memory",
                                entry_id=identity,
                                revision=version,
                                payload=encoded,
                                source_refs=refs,
                                created_at=time.time(),
                            )
                        )
                        await session.flush()
                    result = {
                        "ok": True,
                        "state": "duplicate" if duplicate else "committed",
                        "id": identity,
                        "revision": version,
                    }
            if not permitted():
                raise ValueError("Core-memory permission changed before commit")
        return result
