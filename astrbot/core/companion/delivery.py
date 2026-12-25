"""ReplyContinuity using shared original-host source and transaction authority."""

import json
import time

from astrbot.core.db.po import CompanionHead, CompanionRevision


class ReplyContinuity:
    """Own one interpretation category without a separate store or runtime."""

    def __init__(self, authority):
        self.authority = authority

    async def record_interruption(self, event, prepared, reason):
        """Persist a technical interruption using host signals and actual acknowledgements.

        Args:
            event: Original event carrying program-owned generation and send progress.
            prepared: Exact current source and host-selected persona preparation.
            reason: Technical reason supplied by the host, never a model guess.

        Returns:
            A durable committed or duplicate technical receipt.

        Raises:
            ValueError: The reason, source or ownership is invalid.
        """
        if reason not in {
            "delivery_error",
            "generation_error",
            "content_blocked",
            "incomplete_stream",
            "output_limit",
            "stream_interrupted",
            "provider_error",
            "provider_region_unsupported",
            "agy_agent_error",
            "invalid_reply_envelope",
            "voice_delivery_incomplete",
            "cancelled",
            "step_limit",
            "stream_closed",
        }:
            raise ValueError("Unknown host interruption signal")
        domain = self.authority.domain(event)
        progress = event.get_extra("llm_reply_progress") or {}
        generated = progress.get("generated_chars", 0)
        if type(generated) is not int or generated < 0:
            generated = 0
        ids, unidentified = set(), 0
        for receipt in event.get_extra("source_deliveries") or []:
            if receipt.get("state") != "protocol_accepted" or receipt.get(
                "delivery_kind"
            ) not in {None, "text", "voice"}:
                continue
            identity = receipt.get("message_id")
            if isinstance(identity, str) and identity and identity != "0":
                ids.add(identity)
            else:
                unidentified += 1
        identity = prepared.current_id
        async with self.authority._feedback_transaction(event, prepared, []) as (
            session,
            evidence,
        ):
            head = await session.get(CompanionHead, (domain, "interruption", identity))
            previous = (
                await session.get(
                    CompanionRevision, (domain, "interruption", identity, head.revision)
                )
                if head
                else None
            )
            old = json.loads(previous.payload) if previous else {}
            ids.update(old.get("message_ids", []))
            unidentified = max(unidentified, old.get("unidentified_accepted_parts", 0))
            payload = {
                "state": "reply_interrupted",
                "reasons": sorted({reason, *old.get("reasons", [])}),
                "generated_chars": max(generated, old.get("generated_chars", 0)),
                "message_ids": sorted(ids),
                "protocol_accepted_parts": len(ids) + unidentified,
                "unidentified_accepted_parts": unidentified,
                "recipient_delivery_confirmed": False,
            }
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            if previous is not None and previous.payload == encoded:
                return {"state": "duplicate", "revision": head.revision}
            revision = head.revision + 1 if head else 1
            if head is None:
                head = CompanionHead(
                    domain=domain,
                    kind="interruption",
                    entry_id=identity,
                    revision=revision,
                )
            head.revision = revision
            session.add(head)
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="interruption",
                    entry_id=identity,
                    revision=revision,
                    payload=encoded,
                    source_refs=json.dumps(
                        [
                            {"message_id": message_id, "revision": revision}
                            for message_id, revision in prepared.execution.source_refs
                        ]
                        if prepared.execution is not None
                        else [
                            {
                                "message_id": identity,
                                "revision": evidence[identity].revision,
                            }
                        ],
                        separators=(",", ":"),
                    ),
                    created_at=time.time(),
                )
            )
        return {"state": "committed", "revision": revision}

    async def interruptions(self, event, *, limit=3):
        """Read recent technical interruptions, distinct from chosen silence.

        Args:
            event: Actual current host-selected persona and physical window.
            limit: Maximum number of recent receipts in this local page.

        Returns:
            Technical outcomes with accepted source IDs and explicit visibility limits.

        Raises:
            ValueError: Page size is invalid.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid interruption page size")
        async with self.authority.database.get_db() as session:
            records = await self.authority._authorized_records(
                session, event, "interruption"
            )
            records.sort(
                key=lambda item: (item[1].created_at, item[0].entry_id), reverse=True
            )
            return [
                {"source_id": head.entry_id, "revision": head.revision, **payload}
                for head, _record, payload, _refs in records[:limit]
            ]
