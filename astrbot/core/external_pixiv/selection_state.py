"""Durable source-scoped Pixiv claims and cursors in the existing host database."""

import hashlib
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select, text

from astrbot.core.companion.authority import PreparedCompanionInput
from astrbot.core.db.po import PixivDeliveryClaim, PixivPageCursor

_BEIJING = ZoneInfo("Asia/Shanghai")
_CURSOR_TTL_SECONDS = 1800.0

_DEDUPE_STATES = frozenset(
    {
        "claimed",
        "confirmed",
        "accepted",
        "timed_out",
        "unknown",
    }
)
_TERMINAL_STATES = frozenset({"confirmed", "accepted", "timed_out", "unknown"})
_SETTLE_STATES = frozenset(
    {"confirmed", "accepted", "timed_out", "not_submitted", "rejected", "failed", "unknown"}
)


def _valid_source_key(source_key):
    if not isinstance(source_key, str) or not source_key:
        return False
    source, separator, rest = source_key.partition(":")
    if source not in {"pixiv", "lolicon"} or not separator:
        return False
    if (source, rest) in {
        ("pixiv", "recommended"),
        ("lolicon", "random"),
    }:
        return True
    mode, sep2, query = rest.partition(":")
    return mode == "search" and sep2 == ":" and bool(query.strip())


def _retention_days(configuration):
    dedupe = configuration.get("content_dedupe", configuration)
    if not isinstance(dedupe, dict):
        raise ValueError("Pixiv retention invalid")
    days = dedupe.get("dedupe_days", 1)
    if type(days) is not int or days < 0 or days > 7:
        raise ValueError("Pixiv retention invalid")
    return days


def _active_days(days, *, now=None):
    if days <= 0:
        return ()
    current = (
        datetime.fromtimestamp(now, tz=_BEIJING)
        if now is not None
        else datetime.now(_BEIJING)
    )
    return tuple(
        (current - timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range(days)
    )


def _config_digest(configuration):
    config = json.dumps(
        dict(configuration),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(config.encode()).hexdigest()


class PixivSelectionState:
    """Own durable SQLite deduplication claims and page cursors for Pixiv."""

    def __init__(self, service):
        self.service = service

    def _valid_prepared(self, event, prepared):
        return (
            isinstance(prepared, PreparedCompanionInput)
            and prepared.domain == self.service.companion.domain(event)
        )

    async def claim(
        self,
        event,
        prepared,
        request_id,
        item_id,
        *,
        source_key,
        origin_id,
        origin_revision,
        configuration=None,
    ):
        """Atomically claim one candidate artwork for this scope and source key."""
        if (
            not isinstance(request_id, str)
            or not request_id
            or not isinstance(item_id, str)
            or not item_id
            or not _valid_source_key(source_key)
            or not isinstance(origin_id, str)
            or not origin_id
            or not isinstance(origin_revision, str)
            or not origin_revision
        ):
            raise ValueError("Candidate identity or retention invalid")
        if (
            not self._valid_prepared(event, prepared)
            or not await self.service._authorize(event)
        ):
            return {"state": "permission_denied"}
        try:
            raw_config = dict(self.service.configuration)
            days = _retention_days(raw_config)
            config_hash = (
                configuration
                if isinstance(configuration, str) and configuration
                else _config_digest(raw_config)
            )
        except ValueError:
            raise
        scope = self.service.sources._scope(event)
        sender_id = str(event.get_sender_id() or "")
        domain = prepared.domain
        now = time.time()
        today = datetime.fromtimestamp(now, tz=_BEIJING).strftime("%Y-%m-%d")
        active_window = set(_active_days(days, now=now))

        async def insert_claim(session):
            if days == 0:
                await session.execute(
                    delete(PixivDeliveryClaim).where(
                        PixivDeliveryClaim.scope == scope,
                        PixivDeliveryClaim.state != "claimed",
                    )
                )
            else:
                await session.execute(
                    delete(PixivDeliveryClaim).where(
                        PixivDeliveryClaim.scope == scope,
                        PixivDeliveryClaim.day.notin_(active_window),
                        PixivDeliveryClaim.state != "claimed",
                    )
                )
                duplicate = (
                    await session.execute(
                        select(PixivDeliveryClaim).where(
                            PixivDeliveryClaim.scope == scope,
                            PixivDeliveryClaim.source_key == source_key,
                            PixivDeliveryClaim.item_id == item_id,
                            PixivDeliveryClaim.day.in_(active_window),
                            PixivDeliveryClaim.state.in_(_DEDUPE_STATES),
                        )
                    )
                ).scalars().first()
                if duplicate is not None:
                    return {"state": "duplicate"}
            existing = await session.get(
                PixivDeliveryClaim, (scope, request_id, item_id)
            )
            if existing is not None:
                if existing.state in _DEDUPE_STATES:
                    return {"state": "duplicate"}
                existing.source_key = source_key
                existing.origin_id = origin_id
                existing.origin_revision = origin_revision
                existing.sender_id = sender_id
                existing.domain = domain
                existing.configuration = config_hash
                existing.day = today
                existing.state = "claimed"
                existing.updated_at = now
                session.add(existing)
            else:
                session.add(
                    PixivDeliveryClaim(
                        scope=scope,
                        request_id=request_id,
                        item_id=item_id,
                        source_key=source_key,
                        origin_id=origin_id,
                        origin_revision=origin_revision,
                        sender_id=sender_id,
                        domain=domain,
                        configuration=config_hash,
                        day=today,
                        state="claimed",
                        updated_at=now,
                    )
                )
            return {"state": "claimed"}

        if not await self.service._authorize(event):
            return {"state": "permission_denied"}
        async with self.service.sources.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            result = await insert_claim(session)
            await session.commit()
            return result

    async def settle(
        self,
        event,
        prepared,
        request_id,
        item_id,
        state,
        *,
        session=None,
        force_release: bool = False,
    ):
        """Record final delivery evidence for an existing Pixiv claim."""
        if (
            not isinstance(request_id, str)
            or not request_id
            or not isinstance(item_id, str)
            or not item_id
            or state not in _SETTLE_STATES
        ):
            raise ValueError("Invalid Pixiv settlement request")
        if not self._valid_prepared(event, prepared) or (
            not force_release and not await self.service._authorize(event)
        ):
            return {"state": "permission_denied"}
        scope = self.service.sources._scope(event)
        now = time.time()

        async def update(db_session):
            row = await db_session.get(
                PixivDeliveryClaim, (scope, request_id, item_id)
            )
            if row is None:
                return {"state": "missing"}
            if row.state in _TERMINAL_STATES and state not in {
                "confirmed",
                "accepted",
                "timed_out",
                "unknown",
            }:
                return {"state": row.state}
            row.state = state
            row.updated_at = now
            db_session.add(row)
            return {"state": row.state}

        if session is not None:
            return await update(session)
        async with self.service.sources.database.get_db() as db_session:
            await db_session.execute(text("BEGIN IMMEDIATE"))
            result = await update(db_session)
            await db_session.commit()
            return result

    async def read_cursor(self, event, source_key, *, prepared=None):
        """Read the current non-expired page offset for one scoped source key."""
        if not _valid_source_key(source_key):
            raise ValueError("Invalid Pixiv source key")
        resolved = (
            prepared if prepared is not None else event.get_extra("_companion_prepared")
        )
        if (
            not self._valid_prepared(event, resolved)
            or not await self.service._authorize(event)
        ):
            return {"state": "permission_denied"}
        scope = self.service.sources._scope(event)
        now = time.time()
        async with self.service.sources.database.get_db() as session:
            row = await session.get(PixivPageCursor, (scope, source_key))
            if row is None:
                return {"state": "available", "offset": 0}
            if now - float(row.updated_at or 0.0) > _CURSOR_TTL_SECONDS:
                return {"state": "available", "offset": 0}
            return {"state": "available", "offset": max(0, int(row.offset or 0))}

    async def advance_cursor(self, event, source_key, offset, *, prepared=None):
        """Persist the updated page offset for one scoped source key."""
        if not _valid_source_key(source_key) or type(offset) is not int or offset < 0:
            raise ValueError("Invalid Pixiv page cursor")
        resolved = (
            prepared if prepared is not None else event.get_extra("_companion_prepared")
        )
        if (
            not self._valid_prepared(event, resolved)
            or not await self.service._authorize(event)
        ):
            return {"state": "permission_denied"}
        scope = self.service.sources._scope(event)
        now = time.time()
        async with self.service.sources.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            row = await session.get(PixivPageCursor, (scope, source_key))
            if row is None:
                row = PixivPageCursor(
                    scope=scope,
                    source_key=source_key,
                    offset=offset,
                    updated_at=now,
                )
            else:
                row.offset = offset
                row.updated_at = now
            session.add(row)
            await session.commit()
        return {"state": "available", "offset": offset}
