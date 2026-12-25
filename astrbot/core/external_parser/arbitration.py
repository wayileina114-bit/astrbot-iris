"""Multi-bot group link parser arbitration over OneBot emoji reactions."""

import asyncio
import hashlib
import json

from aiocqhttp.exceptions import ActionFailed, Error as OneBotError

from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform_state import PlatformSendBlocked

_sleep = asyncio.sleep


async def arbitrate(parser, event, settings):
    """Coordinate multi-bot group parsing through OneBot message emoji likes."""
    prepared = await parser._authorized(event)
    if prepared is None:
        return {"state": "permission_denied"}
    enabled = settings.get("arbiter", True)
    if not enabled or not isinstance(event, AiocqhttpMessageEvent):
        return {"state": "selected"}
    if not event.get_group_id():
        return {"state": "selected"}
    original = next(
        (s for s in prepared.sources if s.message_id == prepared.current_id),
        None,
    )
    if original is None:
        return {"state": "permission_denied"}
    source = await parser.sources.read(event, prepared.current_id)
    timestamp = source.get("occurred_at")
    if (
        not isinstance(source, dict)
        or source.get("state") != "available"
        or source.get("revision") != original.revision
        or source.get("source_kind") != "platform_message"
    ):
        return {"state": "permission_denied"}
    message_id = str(prepared.current_id)
    self_id = str(event.get_self_id() or "")
    account = self_id
    msg_time = int(timestamp) if isinstance(timestamp, (int, float)) else 0
    if not message_id or not self_id:
        return {"state": "selected"}

    async def allowed(actual, _request):
        if await parser._authorized(actual) is None:
            return False
        return parser._settings(actual) == settings

    async def fetch(emoji):
        if not await allowed(event, {}):
            raise PermissionError("Parser arbitration permission changed")
        try:
            result = await event.bot.call_action(
                "fetch_emoji_like",
                message_id=int(message_id) if message_id.lstrip("-").isdigit() else message_id,
                emojiId=str(emoji),
                emojiType="1",
                group_id=int(event.get_group_id())
                if str(event.get_group_id()).isdigit()
                else event.get_group_id(),
            )
        except (OneBotError, OSError):
            return None
        values = result.get("emojiLikesList") if isinstance(result, dict) else None
        if not isinstance(values, list):
            return []
        found = []
        for value in values:
            number = value.get("tinyId") if isinstance(value, dict) else None
            if number is not None and str(number).strip():
                found.append(str(number).strip())
        return found

    async def vote(emoji):
        async def perform():
            try:
                await parser.sources.before_send(event)
                await event.bot.call_action(
                    "set_msg_emoji_like",
                    message_id=int(message_id)
                    if message_id.lstrip("-").isdigit()
                    else message_id,
                    self_id=account,
                    emoji_id=emoji,
                    emoji_type="1",
                    set=True,
                )
            except PlatformSendBlocked:
                return {"state": "not_submitted", "reason": "platform_send_blocked"}
            except ActionFailed as error:
                retcode = (
                    error.result.get("retcode")
                    if isinstance(error.result, dict)
                    else None
                )
                return {
                    "state": "rejected",
                    "retcode": retcode if type(retcode) is int else None,
                }
            except (OneBotError, OSError):
                return {"state": "unknown", "retry_allowed": False}
            return {"state": "acknowledged", "protocol_accepted": True}

        return await parser.actions.run(
            event,
            prepared,
            "parser_arbitration",
            {
                "message_id": message_id,
                "emoji_id": emoji,
                "emoji_type": "1",
                "set": True,
            },
            perform,
            authorize=allowed,
        )

    async def compete():
        try:
            initial = await fetch(289)
            if initial is None:
                return {"state": "unknown", "reason": "arbitration_read_unconfirmed"}
            if initial:
                return {
                    "state": "not_selected",
                    "reason": "arbitration_already_started",
                }
            result = await vote(289)
            if result["state"] != "acknowledged":
                return {
                    "state": "not_selected",
                    "reason": "arbitration_vote_" + result["state"],
                }
            await _sleep(1.0)
            participants = await fetch(289)
            if participants is None:
                return {"state": "unknown", "reason": "arbitration_read_unconfirmed"}
            if not participants:
                # Preserve the original acknowledged empty-list visibility fallback.
                return {"state": "selected"}
            participants = sorted(set(participants))
            if len(participants) == 1:
                return {
                    "state": "selected"
                    if participants[0] == self_id
                    else "not_selected"
                }
            start = (msg_time // 60) % len(participants)
            order = participants[start:] + participants[:start]
            for candidate in order:
                if candidate == self_id:
                    result = await vote(124)
                    if result["state"] != "acknowledged":
                        return {
                            "state": "not_selected",
                            "reason": "arbitration_vote_" + result["state"],
                        }
                await _sleep(0.7)
                confirmation = await fetch(124)
                if confirmation is None:
                    return {
                        "state": "unknown",
                        "reason": "arbitration_read_unconfirmed",
                    }
                if confirmation:
                    return {
                        "state": "selected" if candidate == self_id else "not_selected"
                    }
            return {"state": "not_selected", "reason": "arbitration_unconfirmed"}
        except PermissionError:
            return {"state": "permission_denied"}

    scope = parser.sources._scope(event)
    if not isinstance(scope, str) or not scope:
        return {"state": "permission_denied"}
    batch = json.dumps([prepared.domain, message_id], separators=(",", ":"))
    key = (
        "parser_arbitration:"
        + hashlib.sha256(
            json.dumps(
                [scope, message_id, original.revision, self_id],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
    )
    async with parser.reads.scope(batch):
        result = await parser.reads.read(batch, key, compete)
    return result if await allowed(event, {}) else {"state": "permission_denied"}
