"""Read original chat messages in the current native window."""

import math
import re
from datetime import UTC, date, datetime, time, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, case, func, literal_column, or_, select, text
from sqlalchemy.orm import aliased

from astrbot.core.db.po import SourceHead, SourceRevision

from .authority import CompanionAuthority


def _time_bound(value: str, zone: tzinfo, *, end: bool = False) -> float | None:
    """Parse a Unix or ISO boundary, expanding a date to its local day.

    Args:
        value: Optional numeric timestamp, calendar date, or ISO datetime.
        zone: Timezone for calendar dates and naive datetimes.
        end: Use the final microsecond of a date for an inclusive upper bound.

    Returns:
        Seconds since the Unix epoch, or None for an empty boundary.

    Raises:
        ValueError: The boundary is invalid.
    """
    if not value:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return datetime.combine(
                date.fromisoformat(value), time.max if end else time.min, zone
            ).timestamp()
        try:
            seconds = float(value)
        except ValueError:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=zone)
            seconds = parsed.timestamp()
        if math.isfinite(seconds):
            return seconds
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError("Invalid native history time boundary") from error
    raise ValueError("Invalid native history time boundary")


def _occurrence(value: object) -> tuple[float | None, str | None]:
    """Convert a stored numeric occurrence to its sort key and UTC display time.

    Args:
        value: Timestamp from an authorized native source.

    Returns:
        Unix seconds and ISO time, or two None values for an unknown time.
    """
    if type(value) in (int, float):
        try:
            seconds = float(value)
            if math.isfinite(seconds):
                return seconds, datetime.fromtimestamp(seconds, UTC).isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    return None, None


def _history_json(content):
    return case((func.json_valid(content), content), else_="{}")


def _sql_occurrence(body):
    return case(
        (
            func.json_type(body, "$.occurred_at").in_(("integer", "real")),
            func.json_extract(body, "$.occurred_at"),
        )
    )


def _history_candidates(statement, start, end, include_bot_replies, han_terms):
    """Narrow possible matches before the original per-source authorization."""
    body = _history_json(SourceRevision.content)
    kind = func.json_extract(body, "$.source_kind")
    message = func.json_extract(body, "$.text")
    if start is None and end is None:
        # Exclude rows that cannot appear in a broad text search before decoding
        # attachments. The final match still handles Unicode whitespace.
        statement = statement.where(
            func.json_type(body, "$.text") == "text", func.trim(message) != ""
        )
    if han_terms:
        sender_name = func.json_extract(body, "$.sender_name")
        # Han-only tokens have no case mapping. Keep unusual legacy sender names
        # for the final Python search, which also normalizes other query terms.
        structured_name = func.json_type(body, "$.sender_name").in_(("object", "array"))
        statement = statement.where(
            *(
                or_(
                    func.instr(message, term) > 0,
                    func.instr(sender_name, term) > 0,
                    structured_name,
                )
                for term in han_terms
            )
        )

    native = kind == "platform_message"
    bot_reply = kind == "protocol_accepted"
    origin_id = func.json_extract(body, "$.origin_source.message_id")
    origin_revision = func.json_extract(body, "$.origin_source.revision")
    if start is None and end is None:
        return (
            statement.add_columns(origin_id, origin_revision).where(
                or_(native, bot_reply)
            )
            if include_bot_replies
            else statement.where(native)
        )

    def in_window(occurred):
        conditions = []
        if start is not None:
            conditions.append(occurred >= start)
        if end is not None:
            conditions.append(occurred <= end)
        return and_(*conditions)

    direct_time = in_window(_sql_occurrence(body))
    if not include_bot_replies:
        return statement.where(native, direct_time)
    origin = aliased(SourceRevision)
    # The final filter decides whether a reply uses its own time or
    # its origin's time, and authorizes the origin even outside this window.
    return (
        statement.outerjoin(
            origin,
            and_(
                bot_reply,
                origin.scope == SourceRevision.scope,
                origin.source_id == origin_id,
                origin.revision == origin_revision,
            ),
        )
        .add_columns(origin_id, origin_revision)
        .where(
            or_(
                and_(native, direct_time),
                and_(
                    bot_reply,
                    or_(
                        direct_time,
                        in_window(_sql_occurrence(_history_json(origin.content))),
                    ),
                ),
            )
        )
    )


class NativeHistoryService:
    """Search authorized native chat messages with exact source citations."""

    def __init__(self, authority: CompanionAuthority):
        self.authority = authority
        self.sources = authority.sources
        self.database = authority.database

    async def search(
        self,
        event,
        *,
        query="",
        start_time="",
        end_time="",
        sender_id="",
        include_bot_replies=True,
        limit=15,
        offset=0,
        order="desc",
        max_text_chars=600,
    ) -> dict:
        """Return a page of authorized messages from the original chat window.

        Args:
            event: Actual host event whose account and window determine access.
            query: Case-insensitive words to match in the text and sender name.
            start_time: Inclusive start of the requested time window.
            end_time: Inclusive end of the requested time window.
            sender_id: Optional exact platform speaker ID.
            include_bot_replies: Include authorized protocol-accepted bot messages.
            limit: Requested page size, capped at 50.
            offset: Requested offset in the filtered, ordered results.
            order: Chronological order, either "asc" or "desc".
            max_text_chars: Maximum number of text characters per returned message.

        Returns:
            A page of native messages, pagination, and exact source references.

        Raises:
            ValueError: The window is unavailable or search arguments are invalid.
        """
        scope = self.sources._scope(event)
        if scope is None:
            raise ValueError("Native history requires an actual account and window")
        if any(
            value is not None and not isinstance(value, str)
            for value in (query, start_time, end_time, sender_id)
        ):
            raise ValueError("Native history filters must be strings")
        if (
            order not in ("asc", "desc")
            or type(limit) is not int
            or limit < 1
            or type(offset) is not int
            or offset < 0
            or type(max_text_chars) is not int
            or max_text_chars < 1
        ):
            raise ValueError("Invalid native history order, page, or text limit")

        limit = min(limit, 50)
        terms = (query or "").lower().split()
        sender_id = (sender_id or "").strip()
        start_time, end_time = (start_time or "").strip(), (end_time or "").strip()
        start_ts, end_ts = None, None
        if start_time or end_time:
            zone = datetime.now().astimezone().tzinfo
            get_config = getattr(self.authority.context, "get_config", None)
            config = (
                get_config(event.unified_msg_origin) if callable(get_config) else None
            )
            configured_zone = config.get("timezone") if config is not None else None
            if isinstance(configured_zone, str) and configured_zone:
                try:
                    zone = ZoneInfo(configured_zone)
                except (ZoneInfoNotFoundError, ValueError):
                    pass
            start_ts = _time_bound(start_time, zone)
            end_ts = _time_bound(end_time, zone, end=True)
            if start_ts is not None and end_ts is not None and start_ts > end_ts:
                raise ValueError("Native history start time must precede end time")

        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            statement = (
                select(
                    SourceHead.source_id,
                    SourceHead.revision,
                    literal_column("source_heads.rowid"),
                )
                .join(
                    SourceRevision,
                    (SourceHead.scope == SourceRevision.scope)
                    & (SourceHead.source_id == SourceRevision.source_id)
                    & (SourceHead.revision == SourceRevision.revision),
                )
                .where(
                    SourceHead.scope == scope,
                    SourceHead.allowed.is_(True),
                    ~SourceHead.conflicted,
                )
            )
            han_terms = tuple(
                term
                for term in dict.fromkeys(terms)
                if re.fullmatch(r"[\u3400-\u4dbf\u4e00-\u9fff]+", term)
            )[:8]
            statement = _history_candidates(
                statement, start_ts, end_ts, include_bot_replies, han_terms
            )
            rows = (await session.execute(statement)).all()
            if self.sources._scope(event) != scope:
                raise ValueError("Native history window changed during read")
            references = [(row[0], row[1]) for row in rows]
            for row in rows:
                if len(row) == 5 and all(isinstance(value, str) for value in row[3:]):
                    references.append((row[3], row[4]))
            authorized = await self.sources.read_many_in_session(
                session, event, list(dict.fromkeys(references))
            )

        if self.sources._scope(event) != scope:
            raise ValueError("Native history window changed during read")
        matches = []
        kinds = {"platform_message"}
        if include_bot_replies:
            kinds.add("protocol_accepted")

        for identity, revision, rowid, *_ in rows:
            payload = authorized[identity, revision]
            if payload["state"] != "available":
                continue
            kind = payload.get("source_kind")
            body = payload.get("text", "")
            if kind not in kinds or not isinstance(body, str) or not body.strip():
                continue
            if sender_id and str(payload.get("sender_id", "")) != sender_id:
                continue
            sender_name = str(payload.get("sender_name", "") or "")
            haystack = (body + " " + sender_name).lower()
            if not all(term in haystack for term in terms):
                continue

            origin_ref = None
            if kind == "protocol_accepted" and payload.get("origin_source") is not None:
                origin = payload["origin_source"]
                origin_ref = (origin["message_id"], origin["revision"])
                if authorized.get(origin_ref, {}).get("state") != "available":
                    continue
            effective_ts, iso_time = _occurrence(payload.get("occurred_at"))
            if effective_ts is None and origin_ref is not None:
                effective_ts, iso_time = _occurrence(
                    authorized[origin_ref].get("occurred_at")
                )
            if (
                start_ts is not None
                and (effective_ts is None or effective_ts < start_ts)
                or end_ts is not None
                and (effective_ts is None or effective_ts > end_ts)
            ):
                continue

            item = {
                "message_id": identity,
                "revision": revision,
                "source_kind": kind,
                "role": "assistant" if kind == "protocol_accepted" else "user",
                "sender_id": str(payload.get("sender_id", "") or ""),
                "sender_name": sender_name,
                "time": iso_time,
                "text": body[:max_text_chars],
            }
            sort_time = effective_ts if effective_ts is not None else -1.0
            matches.append(((sort_time, rowid), item, origin_ref))

        matches.sort(key=lambda match: match[0], reverse=order == "desc")
        messages, references = [], {}
        for _sort_key, item, origin_ref in matches[offset : offset + limit]:
            messages.append(item)
            references[(item["message_id"], item["revision"])] = None
            if origin_ref is not None:
                references[origin_ref] = None
        return {
            "state": "available",
            "messages": messages,
            "total": len(matches),
            "offset": offset,
            "has_more": offset + len(messages) < len(matches),
            "source_refs": [
                {"message_id": identity, "revision": revision}
                for identity, revision in references
            ],
        }
