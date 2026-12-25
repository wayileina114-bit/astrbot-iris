import asyncio
import json
import re
import time
from collections import deque

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

_RATE_LIMIT_WINDOW_S = 10.0
_RATE_LIMIT_MAX_CALLS = 5
_PROFILE_CACHE_TTL_S = 60.0
_PROFILE_CACHE_MAX = 128


def parse_target_id(event: AstrMessageEvent, text: str) -> str:
    """提取目标QQ号，支持纯数字、@消息或默认当前发送者"""
    explicit = (text or "").strip()
    if not explicit:
        for comp in event.get_messages():
            qq_str = str(getattr(comp, "qq", "")).strip()
            if (
                isinstance(comp, Comp.At)
                and qq_str
                and qq_str.lower() != "all"
                and qq_str != str(event.get_self_id())
            ):
                explicit = qq_str
                break
    target = explicit or str(event.get_sender_id())
    if not re.fullmatch(r"[1-9][0-9]{4,10}", target):
        raise ValueError("请输入 5 至 11 位的完整 QQ 号。")
    return target


async def _read_profile(event, target_id):
    client = getattr(event, "bot", None)
    group_id = event.get_group_id()

    async def read_profile_field(action, **params):
        try:
            if "group_id" in params:
                params["group_id"] = int(params["group_id"])
            data = await asyncio.wait_for(
                getattr(client, action)(user_id=int(target_id), no_cache=False, **params),
                timeout=10.0,
            )
        except Exception as exc:
            logger.debug("QQ profile lookup %s failed (%s)", action, type(exc).__name__)
            return {}
        return data if isinstance(data, dict) else {}

    basic, member = {}, {}
    if client is not None:
        stranger = read_profile_field("get_stranger_info")
        if group_id:
            basic, member = await asyncio.gather(
                stranger,
                read_profile_field("get_group_member_info", group_id=group_id),
            )
        else:
            basic = await stranger
    unavailable = []
    if not basic:
        unavailable.append("基础资料")
    if group_id and not member:
        unavailable.append("群资料")
    profile = {
        "qq": target_id,
        "nickname": basic.get("nickname") or member.get("nickname") or "未知",
        "group_card": member.get("card") or "",
        "sex": basic.get("sex") or member.get("sex") or "未知",
        "age": str(basic["age"]) if basic.get("age") is not None else "未知",
        "signature": basic.get("sign")
        or basic.get("signature")
        or basic.get("long_nick")
        or member.get("sign")
        or "",
        "avatar_url": f"https://q1.qlogo.cn/g?b=qq&nk={target_id}&s=640",
    }
    if unavailable:
        profile["notice"] = "、".join(unavailable) + "暂未取得。"
    return profile, member.get("level")


@register(
    "astrbot_plugin_qq_profile_fetcher",
    "Gemini",
    "QQ资料与高清头像获取插件，支持中文指令与大模型LLM工具",
    "v1.0.0",
)
class QQProfileFetcherPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self._call_history: dict[str, deque[float]] = {}
        self._profile_cache: dict[tuple[str, str], tuple[float, dict, object]] = {}

    async def _read_profile_cached(self, event: AstrMessageEvent, target_id: str):
        group_id = str(event.get_group_id() or "")
        key = (group_id, target_id)
        now = time.monotonic()
        cached = self._profile_cache.get(key)
        if cached is not None and now - cached[0] < _PROFILE_CACHE_TTL_S:
            return dict(cached[1]), cached[2]
        profile, level = await _read_profile(event, target_id)
        if "notice" not in profile:
            if len(self._profile_cache) >= _PROFILE_CACHE_MAX and key not in self._profile_cache:
                oldest = min(self._profile_cache, key=lambda k: self._profile_cache[k][0])
                self._profile_cache.pop(oldest, None)
            self._profile_cache[key] = (now, dict(profile), level)
        return profile, level

    def _check_access(self, event: AstrMessageEvent) -> str | None:
        if event.get_platform_name() != "aiocqhttp":
            return "当前平台不支持 QQ 资料查询。"
        sender = str(event.get_sender_id() or event.unified_msg_origin)
        now = time.monotonic()
        bucket = self._call_history.setdefault(sender, deque())
        while bucket and now - bucket[0] > _RATE_LIMIT_WINDOW_S:
            bucket.popleft()
        if len(bucket) >= _RATE_LIMIT_MAX_CALLS:
            return "查询太频繁了，请稍后再试。"
        bucket.append(now)
        if len(self._call_history) > 512:
            expired = [k for k, v in self._call_history.items() if not v or now - v[-1] > _RATE_LIMIT_WINDOW_S]
            for k in expired:
                self._call_history.pop(k, None)
        return None

    @filter.command("查资料", alias={"查名片", "查用户信息", "qq资料"})
    async def cmd_get_profile(self, event: AstrMessageEvent, user: str = ""):
        """获取指定用户的QQ名片、头像与资料"""
        if denied := self._check_access(event):
            yield event.plain_result(denied)
            return
        try:
            target_id = parse_target_id(event, user)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        profile, level = await self._read_profile_cached(event, target_id)
        nickname = profile["nickname"]
        card = profile["group_card"]
        sex, age, sign = profile["sex"], profile["age"], profile["signature"]
        avatar_url = profile["avatar_url"]
        lines = [
            "👤【QQ资料卡片】",
            f"• QQ: {target_id}",
            f"• 昵称: {nickname}",
        ]
        if card:
            lines.append(f"• 本群群名片: {card}")
        if sex and sex != "未知":
            lines.append(f"• 性别: {sex}")
        if age and age != "未知" and age != "0":
            lines.append(f"• 年龄: {age}")
        if level:
            lines.append(f"• 群等级: {level}")
        if sign:
            lines.append(f"• 个性签名: {sign}")
        if "notice" in profile:
            lines.append(profile["notice"])
        text_result = "\n".join(lines)

        yield event.chain_result(
            [Comp.Image.fromURL(avatar_url), Comp.Plain(text_result)]
        )
        event.stop_event()

    @filter.command("查头像", alias={"获取头像", "qq头像"})
    async def cmd_get_avatar(self, event: AstrMessageEvent, user: str = ""):
        """获取指定用户的高清QQ头像"""
        if denied := self._check_access(event):
            yield event.plain_result(denied)
            return
        try:
            target_id = parse_target_id(event, user)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        avatar_url = f"https://q1.qlogo.cn/g?b=qq&nk={target_id}&s=640"

        yield event.chain_result(
            [
                Comp.Image.fromURL(avatar_url),
                Comp.Plain(f"✨ QQ({target_id}) 的高清头像直链：\n{avatar_url}"),
            ]
        )
        event.stop_event()

    @filter.llm_tool(name="get_qq_user_profile")
    async def get_qq_user_profile(
        self, event: AstrMessageEvent, user_id: str = ""
    ) -> str:
        """获取指定 QQ 用户的资料和头像地址。

        Args:
            user_id(string): QQ 号，留空使用当前提问者。
        """
        if denied := self._check_access(event):
            return denied
        target_id = (user_id or "").strip() or str(event.get_sender_id())
        if not re.fullmatch(r"[1-9][0-9]{4,10}", target_id):
            return "请输入 5 至 11 位的完整 QQ 号。"
        profile, level = await self._read_profile_cached(event, target_id)
        if level:
            profile["group_level"] = str(level)
        return json.dumps(profile, ensure_ascii=False)
