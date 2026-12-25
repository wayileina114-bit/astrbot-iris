"""Recall confirmed bot messages through the original OneBot connection."""

import hashlib
import json
import re
from collections.abc import Mapping

from aiocqhttp.exceptions import ActionFailed
from sqlalchemy import and_, func, literal_column, select

from astrbot import logger
from astrbot.core.db.po import ExternalActionJob, SourceHead, SourceRevision
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.source_manager import SourceObservation

SELF_RECALL_TOOL = {
    "name": "recall_own_message",
    "handler": "recall_own_message",
    "description": "List (omit message_id; before cursor) or recall (exact message_id) bot's sent messages in this QQ chat; don't retry unknowns.",
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {"type": "string", "description": "Sent message ID."},
            "before": {"type": "integer", "description": "next_before cursor."},
        },
        "additionalProperties": False,
    },
}

_PAGE_LIMIT = 10


class OwnMessageRecall:
    """Discover and recall exact bot deliveries without entering other windows."""

    def __init__(self, memory):
        self.memory = memory
        self.context = memory.context

    async def admit(self, session, _event, _prepared, job):
        """Block another submission of the same unresolved or recalled target."""
        request = json.loads(job.request)
        existing = await session.scalar(
            select(ExternalActionJob.job_id)
            .where(
                ExternalActionJob.account == job.account,
                ExternalActionJob.namespace == job.namespace,
                ExternalActionJob.state.in_(["requested", "unknown", "acknowledged"]),
                func.json_extract(ExternalActionJob.request, "$.scope")
                == request["scope"],
                func.json_extract(ExternalActionJob.request, "$.message_id")
                == request["message_id"],
            )
            .limit(1)
        )
        if existing is not None:
            return {
                "state": "not_submitted",
                "reason": "recall_already_submitted",
                "retry_allowed": False,
            }
        return None

    async def settle(self, _session, _job, _receipt):
        """Leave the protocol outcome in the original action ledger."""

    async def run(self, event, message_id="", before=0):
        """List or recall a message in the actual admitted account and window.

        Args:
            event: Actual prepared OneBot event.
            message_id: The exact bot delivery, or empty to list candidates.
            before: Pagination cursor for listing earlier deliveries.

        Returns:
            A scoped candidate page or the actual recall outcome.
        """
        if (
            not isinstance(message_id, str)
            or message_id
            and not re.fullmatch(r"-?[1-9][0-9]{0,18}", message_id)
            or type(before) is not int
            or before < 0
        ):
            return {"state": "invalid_arguments"}
        actions = getattr(self.context, "companion_actions", None)
        if actions is None:
            return {"state": "permission_denied"}
        sources = actions.authority.sources
        if not isinstance(event, AiocqhttpMessageEvent) or getattr(
            event, "bot", None
        ) is None:
            return {"state": "permission_denied"}
        scope = sources._scope(event)
        bot_id = str(event.get_self_id() or "").strip()
        if scope is None or not bot_id:
            return {"state": "permission_denied"}
        try:
            prepared = await self.memory._prepared(event)
        except ValueError:
            return {"state": "permission_denied"}
        domain = prepared.domain

        async def authorized(current_event, _request):
            if (
                not isinstance(current_event, AiocqhttpMessageEvent)
                or getattr(current_event, "bot", None) is None
                or sources._scope(current_event) != scope
                or str(current_event.get_self_id() or "").strip() != bot_id
            ):
                return False
            try:
                current = await self.memory._prepared(current_event)
            except ValueError:
                return False
            return (
                current.domain == domain
                and current.current_id == prepared.current_id
                and current.current_revision == prepared.current_revision
            )

        current_deliveries = (
            select(SourceRevision)
            .join(
                SourceHead,
                and_(
                    SourceHead.scope == SourceRevision.scope,
                    SourceHead.source_id == SourceRevision.source_id,
                    SourceHead.revision == SourceRevision.revision,
                ),
            )
            .where(
                SourceHead.scope == scope,
                SourceHead.allowed.is_(True),
                SourceHead.conflicted.is_(False),
            )
        )
        if not message_id:
            row_id = literal_column("source_revisions.rowid")
            query = (
                select(row_id, SourceRevision.source_id, SourceRevision.revision)
                .join(
                    SourceHead,
                    and_(
                        SourceHead.scope == SourceRevision.scope,
                        SourceHead.source_id == SourceRevision.source_id,
                        SourceHead.revision == SourceRevision.revision,
                    ),
                )
                .where(
                    SourceHead.scope == scope,
                    SourceHead.allowed.is_(True),
                    SourceHead.conflicted.is_(False),
                    func.json_extract(SourceRevision.content, "$.source_kind")
                    == "protocol_accepted",
                    func.json_extract(SourceRevision.content, "$.sender_id") == bot_id,
                )
                .order_by(row_id.desc())
                .limit(_PAGE_LIMIT + 1)
            )
            if before > 0:
                query = query.where(row_id < before)
            if not await authorized(event, None):
                return {"state": "permission_denied"}
            async with sources.database.get_db() as session:
                rows = (await session.execute(query)).all()
                has_more = len(rows) > _PAGE_LIMIT
                page_rows = rows[:_PAGE_LIMIT]
                refs = [(identity, revision) for _, identity, revision in page_rows]
                originals = await sources.read_many_in_session(session, event, refs)
            if not await authorized(event, None):
                return {"state": "permission_denied"}
            messages = []
            for rid, identity, revision in page_rows:
                original = originals.get((identity, revision)) or {}
                if original.get("state") != "available":
                    continue
                text = str(original.get("text") or "").strip()
                assets = original.get("assets") or []
                messages.append(
                    {
                        "message_id": identity,
                        "text": text[:160],
                        "asset_count": len(assets) if isinstance(assets, list) else 0,
                    }
                )
            next_before = page_rows[-1][0] if has_more and page_rows else None
            return {
                "state": "ok",
                "messages": messages,
                "next_before": next_before,
            }

        # Use the immutable outbound receipt even if a separate parent source was recalled.
        async def owned_delivery():
            if not await sources.wait_for_source(event, message_id):
                return False
            async with sources.database.get_db() as session:
                row = (
                    await session.execute(
                        current_deliveries.where(SourceRevision.source_id == message_id)
                    )
                ).scalar_one_or_none()
            if (
                row is None
                or hashlib.sha256(row.content.encode()).hexdigest() != row.revision
            ):
                return False
            try:
                payload = json.loads(row.content)
            except ValueError:
                return False
            return (
                isinstance(payload, Mapping)
                and payload.get("source_kind") == "protocol_accepted"
                and payload.get("sender_id") == bot_id
                and payload.get("message_id") == message_id
            )

        if not await owned_delivery():
            return {"state": "not_submitted", "reason": "delivery_unavailable"}

        async def perform():
            guard = event.get_extra("_platform_send_guard")
            try:
                if callable(guard):
                    await guard()
            except (PlatformSendBlocked, ValueError):
                return {"state": "not_submitted", "reason": "permission_changed"}
            if not await owned_delivery() or not await authorized(event, None):
                return {"state": "not_submitted", "reason": "permission_changed"}
            try:
                await event.bot.call_action(
                    "delete_msg", message_id=int(message_id), self_id=bot_id
                )
            except ActionFailed as exc:
                return {
                    "state": "rejected",
                    "reason": "protocol_rejected",
                    "retcode": getattr(exc, "info", {}).get("retcode")
                    if isinstance(getattr(exc, "info", None), Mapping)
                    else None,
                }
            except Exception:
                return {"state": "unknown", "retry_allowed": False}
            return {"state": "acknowledged", "protocol_accepted": True}

        result = await actions.run(
            event,
            prepared,
            "self_recall",
            {"scope": scope, "message_id": message_id},
            perform,
            authorize=authorized,
            accounting=self,
        )
        if result["state"] == "acknowledged":
            try:
                await sources.record(SourceObservation(scope, message_id, "revoke"))
            except Exception:
                logger.warning(
                    "Confirmed recall could not be reflected in the source ledger"
                )
                return {**result, "source_revoked": False}
            return {**result, "source_revoked": True}
        return result
