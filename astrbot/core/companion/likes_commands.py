"""Literal profile-like, subscription and admin-list commands."""

import re
from collections.abc import Mapping

from astrbot.core.message.components import Image, Plain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .settings import capability_enabled

_LIKE_CMD_RE = re.compile(r"^/?赞(?:我|(\d{5,15}))?\s*$")


async def _reply_text(event, text):
    await event.send(event.plain_result(text))


async def run_like_command(likes, event):
    """Handle literal /赞 commands through HostLikes."""
    context = likes.context
    if not capability_enabled(getattr(context, "companion_configuration", {}), "likes"):
        return {"state": "permission_denied", "results": []}
    text = (event.message_str or "").strip()
    mentions = [
        str(seg.qq)
        for seg in event.get_messages()
        if getattr(seg, "type", None) == "At"
        and getattr(seg, "qq", None) not in {None, "", "all"}
    ]
    targets = []
    self_id = str(event.get_self_id())
    target_mentions = [m for m in dict.fromkeys(mentions) if m != self_id]
    if target_mentions:
        # Mentions are targets only for standalone `/赞`; ordinary prose such
        # as `赞同 @小明` must never trigger likes.
        if not re.fullmatch(r"^/?赞\s*$", text):
            return {"state": "invalid_target", "results": []}
        targets.extend(target_mentions)
    else:
        match = _LIKE_CMD_RE.fullmatch(text)
        if match is None:
            return {"state": "ignored", "results": []}
        targets.append(match.group(1) or "self")
    results = []
    for target in targets:
        result = await likes.send(event, target)
        results.append({"target": target, **result})
        count = result.get("confirmed", 0)
        if result["state"] == "acknowledged":
            await _reply_text(event, f"已送出 {count} 赞。")
        elif result["state"] == "already_liked":
            await _reply_text(event, "今天已经给这个名片点过赞啦。")
        elif result["state"] in {"unknown", "requested"}:
            await _reply_text(event, "点赞回执未确认，暂不重复提交。")
        elif result["state"] in {"partial", "rejected"}:
            ops = result.get("operations") or []
            if ops and ops[-1].get("reason") == "profile_like_quota":
                if count > 0:
                    await _reply_text(
                        event,
                        f"已送出 {count} 赞，后续请求已达今日上限（QQ 返回好友名片点赞已达上限）。",
                    )
                else:
                    await _reply_text(
                        event,
                        "今日名片点赞已达上限啦（QQ 返回好友名片点赞已达上限）。",
                    )
            elif count > 0:
                await _reply_text(event, f"已送出 {count} 赞，剩余请求未成功。")
            else:
                await _reply_text(event, "平台拒绝了本次点赞请求。")
    return {"state": "completed", "results": results}


async def run_subscription_command(likes, daily, event):
    """Handle /订阅点赞, /取消订阅点赞 and /订阅点赞列表 commands."""
    if likes is None:
        return {"state": "permission_denied"}
    raw = (event.message_str or "").strip().lstrip("/")
    if raw.startswith("取消订阅点赞"):
        operation = "unsubscribe"
    elif raw.startswith("订阅点赞列表"):
        operation = "list"
    else:
        operation = "subscribe"
    result = await likes.subscription(event, operation)
    state = result.get("state")
    if state == "available" and operation == "list":
        users = result.get("subscribed_users") or []
        body = "当前订阅点赞列表：\n" + ("\n".join(users) if users else "（空）")
        await _reply_text(event, body)
    elif state in {"committed", "subscribed", "unsubscribed"}:
        if daily is not None:
            try:
                await daily.reconcile()
            except Exception:
                pass
        await _reply_text(
            event,
            "已为你开启每日名片点赞订阅。"
            if operation == "subscribe"
            else "已为你取消每日名片点赞订阅。",
        )
    elif state == "already_subscribed":
        await _reply_text(event, "你已经在每日点赞订阅列表中了。")
    elif state == "not_subscribed":
        await _reply_text(event, "你当前不在每日点赞订阅列表中。")
    elif state == "permission_denied":
        await _reply_text(event, "当前无法管理点赞订阅。")
    else:
        await _reply_text(event, "点赞订阅未能完成更新，请稍后再试。")
    return result


async def run_profile_list_command(likes, event, render):
    """Read this actual bot's profile likes under the retained admin permission.

    Args:
        likes: Active HostLikes owner.
        event: Actual original administrator event.
        render: Plugin text_to_image helper.
    """
    if likes is None or not event.is_admin():
        return {"state": "permission_denied"}
    if not isinstance(event, AiocqhttpMessageEvent) or getattr(event, "bot", None) is None:
        return {"state": "permission_denied"}
    try:
        data = await event.bot.get_profile_like(self_id=str(event.get_self_id()))
    except Exception:
        await _reply_text(event, "暂时无法读取名片点赞列表。")
        return {"state": "rejected"}
    if not event.is_admin():
        return {"state": "permission_denied"}
    entries = []
    if isinstance(data, Mapping):
        vote_info = data.get("voteInfo") or data.get("favoriteInfo") or data
        raw_list = (
            vote_info.get("userInfos")
            if isinstance(vote_info, Mapping)
            else None
        )
        if isinstance(raw_list, list):
            entries = raw_list
    elif isinstance(data, list):
        entries = data
    lines = ["名片点赞记录："]
    for row in entries[:30]:
        if not isinstance(row, Mapping):
            continue
        uid = row.get("uin") or row.get("user_id") or ""
        nick = row.get("nick") or row.get("nickname") or ""
        cnt = row.get("count") or row.get("latestTime") or ""
        lines.append(f"- {nick} ({uid}) {cnt}".strip())
    if len(lines) == 1:
        lines.append("暂无记录。")
    text = "\n".join(lines)
    if not event.is_admin():
        return {"state": "permission_denied"}
    try:
        image_url = await render(text)
        if image_url:
            await event.send(event.chain_result([Image.fromURL(image_url)]))
        else:
            await _reply_text(event, text)
    except Exception:
        await _reply_text(event, text)
    return {"state": "available", "count": len(entries)}
