"""AffectService using shared original-host source and transaction authority."""

import hashlib
import json
import math
import time

from sqlalchemy import delete, select, text, tuple_
from sqlalchemy.exc import OperationalError

from astrbot import logger
from astrbot.core.db.po import (
    CompanionCursor,
    CompanionHead,
    CompanionPendingAffect,
    CompanionRevision,
)

# Minimum advance before persisting the monotonic affect cursor on read paths,
# avoiding a BEGIN IMMEDIATE write-lock upgrade on every chat turn.
AFFECT_CURSOR_MIN_ADVANCE_S = 60.0


class AffectService:
    """Own one interpretation category without a separate store or runtime."""

    def __init__(self, authority):
        self.authority = authority

    async def observe_affect(self, event, prepared, observations):
        """Commit source-bound voluntary emotional judgments without word rules.

        Args:
            event: Current host event and persona.
            prepared: Exact original sources prepared for this generation.
            observations: Optional same-response mood and aftereffect contributions.

        Returns:
            Durable committed, duplicate or stale receipts.

        Raises:
            ValueError: Source, actor, target, revision or numerical value is invalid.
        """
        domain = self.authority.domain(event)
        results = []
        async with self.authority._feedback_transaction(
            event, prepared, observations
        ) as (
            session,
            evidence,
        ):
            running_origin = None
            if prepared.execution is not None:
                exec_head = await session.get(
                    CompanionHead,
                    (domain, "intention", prepared.execution.intent_id),
                )
                exec_record = (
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
                if exec_record is not None:
                    running_origin = json.loads(exec_record.payload).get(
                        "_retained_thought"
                    )
            for item in observations:
                if not isinstance(item, dict) or set(item) - {
                    "source_id",
                    "revision",
                    "actor_id",
                    "target_id",
                    "mood",
                    "aftermath",
                }:
                    raise ValueError("Unknown affect feedback fields")
                identity, revision = item.get("source_id"), item.get("revision", 1)
                if (
                    not isinstance(identity, str)
                    or identity not in evidence
                    or type(revision) is not int
                    or revision < 1
                ):
                    raise ValueError("Invalid affect source or revision")
                head = await session.get(CompanionHead, (domain, "affect", identity))
                if head is None and identity != prepared.current_id:
                    raise ValueError("An old recalled source is not a new occurrence")
                source = await self.authority.sources.read_in_session(
                    session, event, identity, revision=evidence[identity].revision
                )
                if source.get("state") != "available":
                    raise ValueError("Affect source is no longer available")
                if item.get("actor_id", source["sender_id"]) != source["sender_id"]:
                    raise ValueError("Affect actor does not match its actual sender")
                targets = {source["sender_id"], *source["mentions"]}
                targets.update(evidence[identity].action_targets)
                targets.discard("all")
                if not event.get_group_id():
                    targets.add(event.get_self_id())
                for quoted_id in source["reply_to"]:
                    quoted = await self.authority.sources.read_in_session(
                        session, event, quoted_id
                    )
                    if quoted.get("state") == "available":
                        targets.add(quoted["sender_id"])
                target = item.get("target_id")
                if target is not None and (
                    not isinstance(target, str) or target not in targets
                ):
                    raise ValueError("Affect target has no actual attribution")
                occurred_at = source["occurred_at"]
                if type(occurred_at) not in {int, float} or not math.isfinite(
                    occurred_at
                ):
                    raise ValueError("Unknown source occurrence time")
                payload = {
                    "actor_id": source["sender_id"],
                    "target_id": target,
                    "occurred_at": occurred_at,
                    **(
                        {"_retained_thought": running_origin}
                        if running_origin is not None
                        else {}
                    ),
                }
                for name in ("mood", "aftermath"):
                    values = item.get(name, {})
                    if not isinstance(values, dict) or any(
                        not isinstance(key, str)
                        or not key.strip()
                        or (
                            value is not None
                            and (
                                type(value) not in {int, float}
                                or not math.isfinite(value)
                                or not -1 <= value <= 1
                            )
                        )
                        for key, value in values.items()
                    ):
                        raise ValueError("Invalid finite affect contribution")
                    payload[name] = values
                encoded = json.dumps(
                    payload, sort_keys=True, separators=(",", ":"), allow_nan=False
                )
                refs = json.dumps(
                    [{"message_id": identity, "revision": evidence[identity].revision}],
                    separators=(",", ":"),
                )
                if head is not None and revision <= head.revision:
                    if revision == head.revision:
                        previous = await session.get(
                            CompanionRevision, (domain, "affect", identity, revision)
                        )
                        if previous.payload != encoded or previous.source_refs != refs:
                            raise ValueError(
                                "Conflicting affect feedback at one revision"
                            )
                    results.append(
                        {
                            "state": "duplicate"
                            if revision == head.revision
                            else "stale",
                            "source_id": identity,
                            "revision": head.revision,
                        }
                    )
                    continue
                if head is None:
                    # Commit an outbox key with the observation. A crash before
                    # Soul updates must not drop it behind a fixed recall window.
                    if identity == prepared.current_id and payload.get("mood"):
                        from .soul.service import verified_owner_turn_domain

                        if (
                            verified_owner_turn_domain(
                                getattr(self.authority, "context", None),
                                persona_id=event.get_extra("_trace_persona_id"),
                                event=event,
                            )
                            == domain
                        ):
                            session.add(
                                CompanionPendingAffect(
                                    domain=domain,
                                    entry_id=identity,
                                    revision=revision,
                                    created_at=time.time(),
                                )
                            )
                    head = CompanionHead(
                        domain=domain,
                        kind="affect",
                        entry_id=identity,
                        revision=revision,
                    )
                head.revision = revision
                session.add(head)
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="affect",
                        entry_id=identity,
                        revision=revision,
                        payload=encoded,
                        source_refs=refs,
                        created_at=time.time(),
                    )
                )
                await session.flush()
                results.append(
                    {"state": "committed", "source_id": identity, "revision": revision}
                )
        return results

    async def acknowledge_mirror(self, domain, observations):
        """Remove exactly the revisions already reflected or invalidated."""
        if not observations:
            return
        async with self.authority.database.get_db() as session:
            await session.execute(
                delete(CompanionPendingAffect).where(
                    CompanionPendingAffect.domain == domain,
                    tuple_(
                        CompanionPendingAffect.entry_id, CompanionPendingAffect.revision
                    ).in_(observations),
                )
            )
            await session.commit()

    async def affect(self, event, *, now=None):
        """Evolve authorized latest contributions, keeping unknowns and rollback safe.

        Args:
            event: Actual host-selected account, persona and physical window.
            now: Optional controlled evaluation time for deterministic replay.

        Returns:
            One compact temporary projection, never proof of social facts or actions.

        Raises:
            ValueError: The controlled time is invalid.
        """
        domain = self.authority.domain(event)
        now = time.time() if now is None else now
        if type(now) not in {int, float} or not math.isfinite(now):
            raise ValueError("Invalid affect evaluation time")
        needs_cursor_write = False
        cursor_had_row = False
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN"))
            cursor = await session.get(CompanionCursor, (domain, "affect"))
            cursor_had_row = cursor is not None
            has_rows = (
                await session.scalar(
                    select(
                        select(CompanionHead.entry_id)
                        .where(
                            CompanionHead.domain == domain,
                            CompanionHead.kind == "affect",
                            CompanionHead.allowed,
                        )
                        .exists()
                    )
                )
                if cursor is None
                else True
            )
            rows = (
                await self.authority._authorized_records(session, event, "affect")
                if has_rows
                else []
            )
            evaluated = max(now, cursor.evaluated_at if cursor else now)
            values = {"mood": {}, "aftermath": {}}
            refs, contact = [], None
            for head, _record, payload, _refs in rows:
                elapsed = max(0, evaluated - payload["occurred_at"])
                contact = max(contact or payload["occurred_at"], payload["occurred_at"])
                for name, half_life in (("mood", 1800), ("aftermath", 86400)):
                    factor = 2.0 ** (-elapsed / half_life)
                    for dimension, contribution in payload[name].items():
                        values[name].setdefault(dimension, None)
                        if contribution is not None:
                            values[name][dimension] = (
                                values[name][dimension] or 0
                            ) + contribution * factor
                refs.append({"message_id": head.entry_id, "revision": head.revision})
            for dimensions in values.values():
                for name, value in dimensions.items():
                    if value is not None:
                        dimensions[name] = min(1.0, max(-1.0, value))
            current = await self.authority.sources.read_in_session(
                session, event, str(event.message_obj.message_id)
            )
            actual_time = current.get("occurred_at")
            if (
                current.get("state") == "available"
                and current.get("source_kind") != "configured_intention"
                and type(actual_time) in {int, float}
                and math.isfinite(actual_time)
            ):
                contact = max(contact or actual_time, actual_time)
            if cursor is None and rows:
                needs_cursor_write = True
            elif (
                cursor is not None
                and evaluated - cursor.evaluated_at >= AFFECT_CURSOR_MIN_ADVANCE_S
            ):
                needs_cursor_write = True
        if needs_cursor_write:
            try:
                async with self.authority.database.get_db() as session:
                    await session.execute(text("BEGIN IMMEDIATE"))
                    existing = await session.get(CompanionCursor, (domain, "affect"))
                    if existing is None:
                        if not cursor_had_row:
                            session.add(
                                CompanionCursor(
                                    domain=domain,
                                    kind="affect",
                                    evaluated_at=evaluated,
                                )
                            )
                            await session.commit()
                    elif evaluated > existing.evaluated_at:
                        existing.evaluated_at = evaluated
                        session.add(existing)
                        await session.commit()
            except OperationalError as exc:
                logger.warning(
                    "Affect cursor update skipped due to SQLite contention (%s)",
                    type(exc).__name__,
                )
        refs.sort(key=lambda item: (item["message_id"], item["revision"]))
        return {
            "schema": "astrbot_companion_affect.v1",
            **values,
            "relationship": None,
            "evolved_at": evaluated,
            "last_contact_at": contact,
            "policy": "experimental-exponential-v1",
            "source_index": {
                "count": len(refs),
                "sha256": hashlib.sha256(
                    json.dumps(refs, separators=(",", ":")).encode()
                ).hexdigest(),
            },
        }
