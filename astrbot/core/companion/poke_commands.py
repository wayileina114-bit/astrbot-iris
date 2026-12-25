"""Explicit poke commands reuse HostPoke without fabricating targets."""

from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .settings import capability_enabled


async def run_poke_command(poke, event, query):
    """Execute explicit poke commands through source-bound action intents."""
    context = poke.context
    if not capability_enabled(getattr(context, "companion_configuration", {}), "poke"):
        return {"state": "permission_denied"}
    if not isinstance(event, AiocqhttpMessageEvent) or getattr(event, "bot", None) is None:
        return {"state": "permission_denied"}
    raw = str(query or "").strip()
    parts = raw.split()
    group = str(event.get_group_id() or "").strip()
    bot_id = str(event.get_self_id() or "").strip()
    if parts and parts[0] in {"所有人", "全体", "all"}:
        if not group or not event.is_admin():
            return {"state": "permission_denied"}
        times = 1
        if len(parts) > 1 and parts[1].isdigit():
            times = int(parts[1])
        try:
            members = await event.bot.get_group_member_list(
                group_id=int(group), self_id=bot_id
            )
        except Exception:
            return {"state": "rejected", "reason": "member_list_unavailable"}
        targets = [
            str(item.get("user_id"))
            for item in (members or [])
            if isinstance(item, dict)
            and item.get("user_id")
            and str(item.get("user_id")) != bot_id
        ]
        outcomes = []
        for target in targets:
            result = await poke.send(event, target, times=times)
            outcomes.append({"target_id": target, **result})
            if result["state"] in {"permission_denied", "unknown"}:
                break
        failed = [result for result in outcomes if result["state"] != "acknowledged"]
        return {
            "state": "acknowledged" if not failed else "partial",
            "targets": outcomes,
        }
    if parts and parts[0] in {"最近", "recent"}:
        if not group or not event.is_admin():
            return {"state": "permission_denied"}
        try:
            history = await event.bot.get_group_msg_history(
                group_id=int(group), self_id=bot_id
            )
        except Exception:
            return {"state": "rejected", "reason": "history_unavailable"}
        messages = history.get("messages", []) if isinstance(history, dict) else []
        seen, targets = set(), []
        for msg in reversed(messages):
            sender = str((msg.get("sender") or {}).get("user_id") or "")
            if sender and sender != bot_id and sender not in seen:
                seen.add(sender)
                targets.append(sender)
            if len(targets) >= 5:
                break
        outcomes = []
        for target in targets:
            result = await poke.send(event, target, times=1)
            outcomes.append({"target_id": target, **result})
            if result["state"] in {"permission_denied", "unknown"}:
                break
        failed = [result for result in outcomes if result["state"] != "acknowledged"]
        return {
            "state": "acknowledged" if not failed else "partial",
            "targets": outcomes,
        }
    mentions = [
        str(seg.qq)
        for seg in event.get_messages()
        if getattr(seg, "type", None) == "At"
        and getattr(seg, "qq", None) not in {None, "", "all"}
    ]
    target = ""
    times = 1
    if mentions:
        target = mentions[0]
        for token in parts:
            if token.isdigit() and int(token) > 0:
                times = int(token)
                break
    elif parts and parts[0].isascii() and parts[0].isdigit():
        target = parts[0]
        if len(parts) > 1 and parts[1].isascii() and parts[1].isdigit():
            times = int(parts[1])
    else:
        target = str(event.get_sender_id() or "").strip()
        if parts and parts[0].isascii() and parts[0].isdigit():
            times = int(parts[0])
    if not target:
        return {"state": "invalid_arguments"}
    return await poke.send(event, target, times=times)
