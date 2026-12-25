"""Host-owned Pixiv command and natural-language trigger execution."""

import asyncio
import hashlib
import json
import re
import time

from astrbot.core.companion.authority import PreparedCompanionInput
from astrbot.core.companion.command_input import prepare_command_input
from astrbot.core.message.components import At, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform_state import PlatformSendBlocked

from .candidates import source_record
from .delivery import deliver_pixiv
from .protocol import PixivError

_NATURAL_KEYWORDS = r"(?:涩图|色图|美图|插画|壁纸|二次元图)"
AUTO_TRIGGER_PATTERN = (
    r"(?:(?:给|帮)(?:我|主人))?(?:来|发|找|搜|看|给)"
    r"(?:我|主人)?(?:点|些)?"
    r"(?:(?:[一两二三四五六七八九十]|\d+)?(?:份|张|幅|个|点|些))?"
    r"[^\n]{0,20}?" + _NATURAL_KEYWORDS
)
_NATURAL_RE = re.compile(
    r"(?:^|[\s，,。！？!?~～])"
    r"(?:(?:给|帮)(?:我|主人))?"
    r"(?P<verb>来|发|找|搜|看|给)"
    r"(?P<recipient>我|主人)?"
    r"(?P<soft>点|些)?"
    r"(?:(?P<count>[一两二三四五六七八九十]|\d+)(?P<unit>份|张|幅|个)|(?P<bare_unit>份|张|幅|个|点|些))?"
    r"(?P<tag>[^\n，,。！？!?~～]{0,20}?)"
    + _NATURAL_KEYWORDS
    + r"(?:$|[\s，,。！？!?~～啦呀吧啊呢哦嘛哈呗鸭喵]|看看)"
)
_DRAWING_INTENT_RE = re.compile(
    r"(?:(?<![插漫动原壁版油水铅简素])画|绘制|生图|生成|自拍|重画|再画|涂鸦|作画)"
)
_NATURAL_NEGATION_RE = re.compile(
    r"(?:不要|别|不许|不能|禁止|停止|不准|不想|不用|没|未)\s*(?:再|去|给|帮)?(?:我|主人)?(?:来|发|找|搜|看|给)"
)
_NATURAL_NON_REQUEST_RE = re.compile(
    r"(?:发了|看了|看完|发完|给了|找了|搜了|这张|那张|这几张|那几张|刚才|刚刚|上一|上次|之前|以前|截图)"
)
_CN_NUM = {
    "一": 1,
    "两": 2,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def _parse_query(query, *, natural=False, max_count=5):
    text = str(query or "").strip()
    limit = max(1, min(int(max_count or 5), 20))
    count = 1
    aspect_ratio = ""
    if natural:
        if (
            not text
            or len(text) > 48
            or _DRAWING_INTENT_RE.search(text)
            or _NATURAL_NEGATION_RE.search(text)
            or _NATURAL_NON_REQUEST_RE.search(text)
        ):
            return None
        matched = _NATURAL_RE.search(text)
        if not matched:
            return None
        verb = matched.group("verb")
        recipient = matched.group("recipient")
        soft = matched.group("soft")
        raw_count = matched.group("count")
        unit = matched.group("unit") or matched.group("bare_unit")
        if verb == "给" and not (recipient or soft or raw_count or unit):
            return None
        if raw_count:
            count = _CN_NUM.get(raw_count) or int(raw_count)
        tag = (matched.group("tag") or "").strip(" 的点些张份幅个")
        return {"tag": tag, "count": max(1, min(count, limit)), "aspect_ratio": ""}
    tokens = text.split()
    tag_parts = []
    for token in tokens:
        if token.isdigit() and count == 1 and not tag_parts:
            count = int(token)
        elif token.isdigit() and token == tokens[-1] and len(tokens) > 1:
            count = int(token)
        elif token in {"横图", "landscape"}:
            aspect_ratio = "gt1"
        elif token in {"竖图", "portrait"}:
            aspect_ratio = "lt1"
        elif token in {"方图", "square"}:
            aspect_ratio = "eq1"
        else:
            tag_parts.append(token)
    return {
        "tag": " ".join(tag_parts).strip(),
        "count": max(1, min(count, limit)),
        "aspect_ratio": aspect_ratio,
    }


def parse_natural_pixiv_query(query, *, max_count=5):
    """Parse an optional natural-language Pixiv request without side effects."""
    return _parse_query(query, natural=True, max_count=max_count)


_CAT_REQUEST_PREFIX_RE = re.compile(r"^\s*(?:极光猫猫杰米妮|杰米妮|猫猫|小猫|猫)\s*")
_CAT_REQUEST_ADDRESS_RE = re.compile(
    _CAT_REQUEST_PREFIX_RE.pattern + r"(?:来|发|给|帮|我要|我想|想要)"
)


def should_auto_trigger_pixiv(event) -> bool:
    """Pure Pixiv auto-trigger gate for Batch B wiring.

    Groups require an actual address to the bot/cat or an explicit request;
    @someone-else is never an address. Private direct chats remain eligible.
    Drawing requests belong exclusively to the drawing pipeline.
    """
    from astrbot.core.companion.participation import addresses_cat

    text = (event.message_str or "").strip()
    if not text or _DRAWING_INTENT_RE.search(text) or _NATURAL_NEGATION_RE.search(text):
        return False
    # Remove only an explicit leading cat address before parsing the request;
    # the address is permission to reply, not a Pixiv search tag.
    request_text = _CAT_REQUEST_PREFIX_RE.sub("", text, count=1).strip()
    if _parse_query(request_text or text, natural=True) is None:
        return False
    bot_id = str(event.get_self_id())
    mentions = {
        str(item.qq)
        for item in event.get_messages()
        if isinstance(item, At) and item.qq not in {None, "", "all"}
    }
    if event.get_group_id():
        if mentions - {bot_id}:
            return False
        if not (
            bot_id in mentions
            or bool(getattr(event, "is_at_or_wake_command", False))
            or addresses_cat(text)
            # `猫猫来点涩图` / `小猫发张壁纸` are direct cat addresses;
            # participation.addresses_cat deliberately only recognizes short
            # calls/interactions, not arbitrary leading cat-name requests.
            or bool(_CAT_REQUEST_ADDRESS_RE.match(text))
        ):
            return False
    return True


class PixivAutoTriggerFilter:
    """CustomFilter adapter with the same pure gate as the command helper."""

    def filter(self, event) -> bool:
        return should_auto_trigger_pixiv(event)


class PixivCommands:
    """Own command work while reusing existing durable host effects and resources."""

    def __init__(self, service):
        self.service = service
        self._closed = False
        self._closing = None
        self._tasks = set()
        self._rate_limits = {}

    async def run(self, event, query, *, natural=False):
        """Execute one explicit or natural Pixiv image command."""
        service = self.service
        if self._closed:
            return {"state": "unavailable", "reason": "pixiv_closed"}
        prepared = event.get_extra("_companion_prepared")
        if (
            not isinstance(prepared, PreparedCompanionInput)
            or prepared.domain != service.companion.domain(event)
            or not await service._authorize(event)
        ):
            return {"state": "permission_denied"}
        try:
            snapshot = dict(service.configuration)
            config = json.dumps(
                snapshot, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            )
        except (TypeError, ValueError):
            return {"state": "unavailable", "reason": "pixiv_config_unavailable"}
        source = snapshot.get("pixiv_source", snapshot)
        runtime = snapshot.get("runtime", snapshot)
        max_count = source.get("max_count", 5)
        parsed = _parse_query(query, natural=natural, max_count=max_count)
        if parsed is None:
            return {"state": "not_matched"}
        rate_seconds = max(0, int(runtime.get("rate_limit_seconds", 3) or 0))
        sender_key = (service.sources._scope(event), str(event.get_sender_id() or ""))
        now = time.monotonic()
        if rate_seconds > 0:
            last = self._rate_limits.get(sender_key)
            if last is not None and now - last < rate_seconds:
                return {"state": "rate_limited", "retry_after": rate_seconds - (now - last)}
            self._rate_limits[sender_key] = now
        config_hash = hashlib.sha256(config.encode()).hexdigest()
        request = {
            "tag": parsed["tag"],
            "count": parsed["count"],
            "aspect_ratio": parsed["aspect_ratio"],
            "natural": bool(natural),
            "configuration": config_hash,
        }

        async def allowed(cur_event, _req=None):
            if self._closed:
                return False
            cur_prepared = cur_event.get_extra("_companion_prepared")
            if (
                cur_prepared is not prepared
                or service.companion.domain(cur_event) != prepared.domain
            ):
                return False
            if not await service._authorize(cur_event):
                return False
            cur_config = json.dumps(
                dict(service.configuration),
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            return hashlib.sha256(cur_config.encode()).hexdigest() == config_hash

        origin_source = next(
            (
                s
                for s in prepared.sources
                if s.message_id == prepared.current_id
            ),
            prepared.sources[0] if prepared.sources else None,
        )
        origin_id = origin_source.message_id if origin_source is not None else prepared.current_id
        origin_revision = origin_source.revision if origin_source is not None else "0"

        async def perform():
            job_id = service.actions.current_job_id or hashlib.sha256(
                f"{prepared.domain}:{prepared.current_id}:{config_hash}".encode()
            ).hexdigest()
            settings = dict(service.configuration)
            pixiv_token = settings.get("pixiv_source", settings).get(
                "pixiv_refresh_token"
            )
            has_token = isinstance(pixiv_token, str) and bool(pixiv_token.strip())
            target_count = parsed["count"]
            collected = []
            delivery_items = []
            skip_source = None
            reason = "no_candidates"
            max_batches = 4
            for batch_id in range(max_batches):
                if len(collected) >= target_count:
                    break
                if not await allowed(event):
                    reason = "permission_changed"
                    break
                offset = 0
                if has_token and skip_source != "pixiv":
                    cursor_key = (
                        f"pixiv:search:{parsed['tag'].casefold()}"
                        if parsed["tag"]
                        else "pixiv:recommended"
                    )
                    cursor_info = await service.selection.read_cursor(
                        event, cursor_key, prepared=prepared
                    )
                    if cursor_info.get("state") == "available":
                        offset = cursor_info["offset"]
                page = await service.candidates.acquire(
                    event,
                    tag=parsed["tag"],
                    count=max(target_count * 2, 5),
                    offset=offset,
                    aspect_ratio=parsed["aspect_ratio"],
                    batch_id=batch_id,
                    skip_source=skip_source,
                )
                page_state = page.get("state")
                if page_state == "permission_denied":
                    reason = "permission_changed"
                    break
                if page_state != "available":
                    reason = page.get("reason") or page_state or "no_candidates"
                    break
                source_key = page["source_key"]
                candidates = page.get("candidates") or []
                if source_key.startswith("pixiv:") and page.get("raw_count", 0) > 0:
                    await service.selection.advance_cursor(
                        event,
                        source_key,
                        offset + int(page["raw_count"]),
                        prepared=prepared,
                    )
                had_media_success = False
                for candidate in candidates:
                    if len(collected) >= target_count:
                        break
                    if not await allowed(event):
                        reason = "permission_changed"
                        break
                    try:
                        record = source_record(candidate)
                    except PixivError:
                        continue
                    item_id = record["source_id"]
                    claim = await service.selection.claim(
                        event,
                        prepared,
                        job_id,
                        item_id,
                        source_key=source_key,
                        origin_id=origin_id,
                        origin_revision=origin_revision,
                        configuration=config_hash,
                    )
                    if claim.get("state") != "claimed":
                        continue
                    settled_early = False
                    try:
                        receipt = await service.sources.observe_external_source(
                            event, "pixiv", record["source_id"], record["payload"]
                        )
                        media = await service.media.prepare(
                            event, record["source_id"], receipt["revision"]
                        )
                        if media.get("state") != "available":
                            await service.selection.settle(
                                event,
                                prepared,
                                job_id,
                                item_id,
                                "failed",
                                force_release=True,
                            )
                            settled_early = True
                            if media.get("state") == "permission_denied":
                                reason = "permission_changed"
                                break
                            continue
                        had_media_success = True
                        collected.append(
                            {
                                "id": str(
                                    candidate.get("pid")
                                    or candidate.get("id")
                                    or item_id
                                ),
                                "claim_id": item_id,
                                "title": record["payload"].get("title") or "",
                                "resource": media["resource"],
                                "citation": media["citation"],
                                "quality": media["quality"],
                            }
                        )
                        settled_early = True
                    except BaseException:
                        if not settled_early:
                            await asyncio.shield(
                                service.selection.settle(
                                    event,
                                    prepared,
                                    job_id,
                                    item_id,
                                    "failed",
                                    force_release=True,
                                )
                            )
                        raise
                if reason == "permission_changed":
                    break
                if not had_media_success and skip_source is None:
                    src_name = source_key.split(":", 1)[0]
                    if src_name in {"pixiv", "lolicon"}:
                        skip_source = src_name
            if not collected:
                return {"state": "not_submitted", "reason": reason, "items": []}
            if not await allowed(event):
                for item in collected:
                    await service.selection.settle(
                        event,
                        prepared,
                        job_id,
                        item["claim_id"],
                        "not_submitted",
                        force_release=True,
                    )
                return {
                    "state": "not_submitted",
                    "reason": "permission_changed",
                    "items": [],
                }
            try:
                sending = asyncio.create_task(
                    deliver_pixiv(
                        service,
                        event,
                        prepared,
                        collected,
                        authorize=lambda: allowed(event),
                    )
                )
                self._tasks.add(sending)
                sending.add_done_callback(self._tasks.discard)
                outcome = await asyncio.shield(sending)
                delivery_status = outcome.get("delivery_status") or (
                    "unknown" if outcome.get("state") == "unknown" else "not_submitted"
                )
                for item in collected:
                    delivery_items.append(
                        {
                            "item_id": item["claim_id"],
                            "state": delivery_status,
                            "reason": outcome.get("reason"),
                            "retcode": outcome.get("retcode"),
                        }
                    )
                    await service.selection.settle(
                        event,
                        prepared,
                        job_id,
                        item["claim_id"],
                        delivery_status,
                        force_release=True,
                    )
            except BaseException as exc:
                if not isinstance(exc, Exception):
                    for item in collected:
                        await asyncio.shield(
                            service.selection.settle(
                                event,
                                prepared,
                                job_id,
                                item["claim_id"],
                                "unknown",
                                force_release=True,
                            )
                        )
                    raise
                info = getattr(exc, "result", None)
                retcode = info.get("retcode") if isinstance(info, dict) else None
                for item in collected:
                    delivery_items.append(
                        {
                            "item_id": item["claim_id"],
                            "state": "unknown",
                            "reason": type(exc).__name__,
                            "retcode": retcode if type(retcode) is int else None,
                        }
                    )
                    await service.selection.settle(
                        event,
                        prepared,
                        job_id,
                        item["claim_id"],
                        "unknown",
                        force_release=True,
                    )
            delivered = any(
                item["state"] in {"confirmed", "accepted", "timed_out"}
                for item in delivery_items
            )
            uncertain = any(item["state"] == "unknown" for item in delivery_items)
            return {
                "state": "unknown"
                if uncertain
                else "acknowledged"
                if delivered
                else "not_submitted",
                "items": delivery_items,
                "reason": next(
                    (item.get("reason") for item in delivery_items if item.get("reason")),
                    None,
                ),
            }

        task = asyncio.create_task(
            service.actions.run(
                event,
                prepared,
                "pixiv_command",
                request,
                perform,
                authorize=allowed,
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await task

    async def close(self):
        """Stop admitting new Pixiv commands and drain in-flight tasks."""
        self._closed = True
        if self._closing is None:
            self._closing = asyncio.create_task(self._drain())
        while not self._closing.done():
            await asyncio.shield(self._closing)

    async def _drain(self):
        while self._tasks:
            pending = tuple(self._tasks)
            await asyncio.gather(*pending, return_exceptions=True)


async def run_pixiv_command(service, event, query, *, natural=False):
    """Prepare command source authority and run a Pixiv image request."""
    if service is None or service._closed:
        return {"state": "unavailable"}
    prepared = event.get_extra("_companion_prepared")
    if prepared is None:
        await prepare_command_input(service.context, event)
        prepared = event.get_extra("_companion_prepared")
    if (
        not isinstance(prepared, PreparedCompanionInput)
        or service.companion.domain(event) != prepared.domain
    ):
        return {"state": "permission_denied"}
    result = await service.commands.run(event, query, natural=natural)
    if result.get("state") in {"permission_denied", "not_matched", "unavailable"}:
        return result
    if result.get("state") == "unknown":
        return result
    if not natural and result.get("state") in {"not_submitted", "rate_limited"}:
        notice = (
            "请求太快啦，请稍后再试。"
            if result.get("state") == "rate_limited"
            else "暂时没有找到可发送的图片。"
        )
        try:
            guard = event.get_extra("_platform_send_guard")
            if callable(guard):
                await guard()
            prepared = event.get_extra("_companion_prepared")
            if (
                isinstance(prepared, PreparedCompanionInput)
                and service.companion.domain(event) == prepared.domain
                and await service._authorize(event)
            ):
                await event.send(MessageChain([Plain(notice)]))
        except (PlatformSendBlocked, PermissionError, Exception):
            pass
    return result
