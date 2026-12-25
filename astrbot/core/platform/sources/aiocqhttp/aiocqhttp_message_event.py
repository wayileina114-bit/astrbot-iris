import asyncio
import time
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextvars import ContextVar
from itertools import groupby

from aiocqhttp import CQHttp, Event
from aiocqhttp.exceptions import ActionFailed

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import (
    ActionRow,
    At,
    BaseMessageComponent,
    Button,
    File,
    Image,
    Node,
    Nodes,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.api.platform import AstrBotMessage, Group, MessageMember, Platform
from astrbot.core.platform.astr_message_event import (
    outgoing_send_authority,
    response_delivery_event,
    streaming_response_event,
    streaming_response_receipt,
)
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.utils.stream_text import StreamTextBuffer
from astrbot.core.utils.telemetry import bounded_text
from astrbot.core.utils.turn_timing import get_turn_timing

onebot_reply_observer: ContextVar[Callable[[str | None], bool] | None] = ContextVar(
    "onebot_reply_observer", default=None
)

group_reply_receipt: ContextVar[
    "tuple[AiocqhttpMessageEvent, MessageChain | None, bool] | None"
] = ContextVar("onebot_group_reply_receipt", default=None)


class DuplicateGenerationErrorNotice(Exception):
    """The current input already attempted its one technical notification."""


class AiocqhttpMessageEvent(AstrMessageEvent):
    streams_report_receipts = True
    _transport_guard: Callable[[], None] | None = None
    _NON_FRIEND_BLOCK_TTL_SECONDS = 1800.0
    _NON_FRIEND_BLOCK_MAX_ENTRIES = 512
    _non_friend_blocked: OrderedDict[tuple[str, str], float] = OrderedDict()

    @classmethod
    def _is_non_friend_send_error(cls, exc: ActionFailed) -> bool:
        """Detect OneBot/NapCat permanent non-friend private-send rejections."""
        result = getattr(exc, "result", None)
        if not isinstance(result, dict):
            result = getattr(exc, "info", None)
        retcode = (
            result.get("retcode")
            if isinstance(result, dict)
            else getattr(exc, "retcode", None)
        )
        wording = ""
        if isinstance(result, dict):
            wording = f"{result.get('wording', '')} {result.get('message', '')}"
        if not wording.strip():
            wording = str(exc)
        if (
            "请先添加对方为好友" in wording
            or "非好友" in wording
            or "不是好友" in wording
        ):
            return True
        return retcode in (None, 100, 1200) and "result=16" in wording

    @classmethod
    def _remember_non_friend(cls, self_id: str, user_id: str) -> None:
        if not user_id:
            return
        key = (str(self_id or ""), str(user_id))
        now = time.monotonic()
        cls._non_friend_blocked[key] = now + cls._NON_FRIEND_BLOCK_TTL_SECONDS
        cls._non_friend_blocked.move_to_end(key)
        while len(cls._non_friend_blocked) > cls._NON_FRIEND_BLOCK_MAX_ENTRIES:
            cls._non_friend_blocked.popitem(last=False)

    @classmethod
    def _clear_non_friend(cls, self_id: str, user_id: str) -> None:
        if not user_id:
            return
        cls._non_friend_blocked.pop((str(self_id or ""), str(user_id)), None)
        cls._non_friend_blocked.pop(("", str(user_id)), None)

    @classmethod
    def _is_known_non_friend(cls, self_id: str, user_id: str) -> bool:
        if not user_id:
            return False
        now = time.monotonic()
        for key in ((str(self_id or ""), str(user_id)), ("", str(user_id))):
            deadline = cls._non_friend_blocked.get(key)
            if deadline is None:
                continue
            if now < deadline:
                cls._non_friend_blocked.move_to_end(key)
                return True
            cls._non_friend_blocked.pop(key, None)
        return False

    @staticmethod
    def append_acknowledged_parts(received, original, messages) -> None:
        """Preserve accepted text and safe component metadata without copying media."""
        for segment in messages:
            kind, data = segment["type"], segment["data"]
            if kind == "text":
                component = Plain(data["text"])
            elif kind == "at":
                qq = str(data["qq"])
                component = next(
                    (
                        comp
                        for comp in original.chain
                        if isinstance(comp, At) and str(comp.qq) == qq
                    ),
                    None,
                ) or At(qq=qq)
            elif kind == "reply":
                identity = str(data["id"])
                component = next(
                    (
                        comp
                        for comp in original.chain
                        if isinstance(comp, Reply) and str(comp.id) == identity
                    ),
                    None,
                ) or Reply(id=identity)
            else:
                component = Plain(f"[{kind.title()}]")
            received.chain.append(component)

    def __init__(
        self,
        message_str,
        message_obj,
        platform_meta,
        session_id,
        bot: CQHttp,
        *,
        transport_guard: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self.bot = bot
        self._transport_guard = transport_guard

    @classmethod
    def for_platform(
        cls, platform: Platform, message: AstrBotMessage
    ) -> "AiocqhttpMessageEvent":
        """Create an internal event with the live adapter's transport guard.

        Args:
            platform: The verified OneBot route.
            message: The reconstructed or internal message for that route.

        Returns:
            A message event preserving the selected session and transport.
        """
        from .aiocqhttp_platform_adapter import AiocqhttpAdapter

        if isinstance(platform, AiocqhttpAdapter):
            return platform.create_event(message)
        return cls(
            message.message_str,
            message,
            platform.meta(),
            message.session_id,
            platform.bot,
        )

    @staticmethod
    async def _from_segment_to_dict(segment: BaseMessageComponent) -> dict:
        """修复部分字段"""
        if isinstance(segment, Image | Record):
            # For Image and Record segments, we convert them to base64
            bs64 = await segment.convert_to_base64()
            return {
                "type": segment.type.lower(),
                "data": {
                    "file": f"base64://{bs64}",
                },
            }
        if isinstance(segment, File):
            # For File segments, we need to handle the file differently
            d = await segment.to_dict()
            file_val = d.get("data", {}).get("file", "")
            if file_val:
                import pathlib

                try:
                    # 使用 pathlib 处理路径，能更好地处理 Windows/Linux 差异
                    path_obj = pathlib.Path(file_val)
                    # 如果是绝对路径且不包含协议头 (://)，则转换为标准的 file: URI
                    if path_obj.is_absolute() and "://" not in file_val:
                        d["data"]["file"] = path_obj.as_uri()
                except Exception:
                    # 如果不是合法路径（例如已经是特定的特殊字符串），则跳过转换
                    pass
            return d
        if isinstance(segment, Video):
            d = await segment.to_dict()
            return d
        # For other segments, we simply convert them to a dict by calling toDict
        return segment.toDict()

    @staticmethod
    async def _parse_onebot_json(message_chain: MessageChain):
        """解析成 OneBot json 格式"""
        ret = []
        for segment in message_chain.chain:
            if isinstance(segment, At):
                # At 组件后插入一个空格，避免与后续文本粘连
                d = await AiocqhttpMessageEvent._from_segment_to_dict(segment)
                ret.append(d)
                ret.append({"type": "text", "data": {"text": " "}})
            elif isinstance(segment, Plain):
                if not segment.text.strip():
                    continue
                d = await AiocqhttpMessageEvent._from_segment_to_dict(segment)
                ret.append(d)
            elif isinstance(segment, ActionRow | Button):
                # OneBot v11 has no portable button segment. Keep URL actions usable
                # as plain links and make callback degradation explicit.
                lines = []
                if isinstance(segment, ActionRow):
                    buttons = segment.buttons
                    if segment.fallback_text and segment.fallback_text.strip():
                        lines.append(segment.fallback_text.strip())
                else:
                    buttons = [segment]

                for button in buttons:
                    if isinstance(button.action, Button.UrlAction):
                        lines.append(f"{button.label}: {button.action.url}")
                    elif isinstance(button.action, Button.CallbackAction):
                        lines.append(f"[Button unavailable] {button.label}")

                if lines:
                    ret.append(
                        {
                            "type": "text",
                            "data": {"text": "\n".join(lines)},
                        }
                    )
            else:
                d = await AiocqhttpMessageEvent._from_segment_to_dict(segment)
                ret.append(d)
        return ret

    @classmethod
    async def _dispatch_send(
        cls,
        bot: CQHttp,
        event: Event | None,
        is_group: bool,
        session_id: str | None,
        messages: list[dict],
        receipt_callback=None,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ):
        # session_id 必须是纯数字字符串
        session_id_int = (
            int(session_id) if session_id and session_id.isdigit() else None
        )
        routing_params = {}
        if isinstance(event, Event) and event.get("self_id"):
            routing_params["self_id"] = event["self_id"]

        if before_send is not None:
            await before_send()
        if is_group and isinstance(session_id_int, int):
            try:
                receipt = await bot.send_group_msg(
                    group_id=session_id_int,
                    message=messages,
                    **routing_params,
                )
            except ActionFailed as exc:
                result = exc.result if isinstance(exc.result, dict) else {}
                wording = str(result.get("wording", ""))
                if (
                    result.get("retcode") != 100
                    or "result=299" not in wording
                    or "本群每分钟只能发" not in wording
                    or "条消息" not in wording
                ):
                    raise
                logger.warning(
                    "QQ group minute send limit reached; retaining the rejected "
                    "segment for one retry after 60 seconds."
                )
                await asyncio.sleep(60)
                if before_send is not None:
                    await before_send()
                receipt = await bot.send_group_msg(
                    group_id=session_id_int,
                    message=messages,
                    **routing_params,
                )
        elif not is_group and isinstance(session_id_int, int):
            try:
                receipt = await bot.send_private_msg(
                    user_id=session_id_int,
                    message=messages,
                    **routing_params,
                )
            except ActionFailed as exc:
                if cls._is_non_friend_send_error(exc):
                    cls._remember_non_friend(
                        str(routing_params.get("self_id") or ""),
                        str(session_id_int),
                    )
                    logger.warning(
                        "QQ private reply rejected because recipient %s is not a friend; "
                        "aborting reply cleanly.",
                        session_id_int,
                    )
                    raise PlatformSendBlocked(
                        "QQ private reply rejected: recipient is not a friend"
                    ) from exc
                raise
        elif isinstance(event, Event):  # 最后兜底
            try:
                receipt = await bot.send(event=event, message=messages)
            except ActionFailed as exc:
                if not is_group and cls._is_non_friend_send_error(exc):
                    uid = str(
                        session_id
                        or event.get("user_id")
                        or ""
                    )
                    cls._remember_non_friend(
                        str(routing_params.get("self_id") or ""),
                        uid,
                    )
                    logger.warning(
                        "QQ private reply rejected because recipient %s is not a friend; "
                        "aborting reply cleanly.",
                        uid or "unknown",
                    )
                    raise PlatformSendBlocked(
                        "QQ private reply rejected: recipient is not a friend"
                    ) from exc
                raise
        else:
            raise ValueError(
                f"无法发送消息：缺少有效的数字 session_id({session_id}) 或 event({event})",
            )
        if receipt_callback is not None:
            try:
                receipt_callback(receipt, messages)
            except Exception as exc:
                logger.warning(
                    "Delivery source observation failed (%s)", type(exc).__name__
                )
        return receipt

    @classmethod
    async def send_message(
        cls,
        bot: CQHttp,
        message_chain: MessageChain,
        event: Event | None = None,
        is_group: bool = False,
        session_id: str | None = None,
        receipt_callback=None,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """发送消息至 QQ 协议端（aiocqhttp）。

        Args:
            bot (CQHttp): aiocqhttp 机器人实例
            message_chain (MessageChain): 要发送的消息链
            event (Event | None, optional): aiocqhttp 事件对象.
            is_group (bool, optional): 是否为群消息.
            session_id (str | None, optional): 会话 ID（群号或 QQ 号
            receipt_callback: Optional synchronous observer of each acknowledged protocol batch.
            before_send: Optional live authority check after preparation and before
                each protocol attempt, including a known minute-limit retry.

        """
        # 转发消息、文件消息不能和普通消息混在一起发送
        send_one_by_one = any(
            isinstance(seg, Node | Nodes | File) for seg in message_chain.chain
        )
        if not send_one_by_one:
            ret = await cls._parse_onebot_json(message_chain)
            if not ret:
                return
            await cls._dispatch_send(
                bot, event, is_group, session_id, ret, receipt_callback, before_send
            )
            return

        pause_pending = False

        async def before_next_batch():
            nonlocal pause_pending
            if pause_pending:
                pause_pending = False
                await asyncio.sleep(0.5)
            if before_send is not None:
                await before_send()

        for seg in message_chain.chain:
            if isinstance(seg, Node | Nodes):
                # 合并转发消息
                if isinstance(seg, Node):
                    nodes = Nodes([seg])
                    seg = nodes

                payload = await seg.to_dict()

                await before_next_batch()
                if is_group:
                    payload["group_id"] = session_id
                    if isinstance(event, Event) and event.get("self_id"):
                        payload["self_id"] = event["self_id"]
                    receipt = await bot.call_action("send_group_forward_msg", **payload)
                else:
                    payload["user_id"] = session_id
                    if isinstance(event, Event) and event.get("self_id"):
                        payload["self_id"] = event["self_id"]
                    try:
                        receipt = await bot.call_action(
                            "send_private_forward_msg", **payload
                        )
                    except ActionFailed as exc:
                        if cls._is_non_friend_send_error(exc):
                            cls._remember_non_friend(
                                str(payload.get("self_id") or ""),
                                str(session_id or ""),
                            )
                            logger.warning(
                                "QQ private forward reply rejected because recipient %s is not a friend; "
                                "aborting reply cleanly.",
                                session_id or "unknown",
                            )
                            raise PlatformSendBlocked(
                                "QQ private reply rejected: recipient is not a friend"
                            ) from exc
                        raise
                if receipt_callback is not None:
                    try:
                        forward_id = (
                            receipt.get("forward_id")
                            if isinstance(receipt, dict)
                            else None
                        )
                        receipt_callback(
                            receipt, [{"type": "forward", "data": {"id": forward_id}}]
                        )
                    except Exception as exc:
                        logger.warning(
                            "Delivery source observation failed (%s)",
                            type(exc).__name__,
                        )
            elif isinstance(seg, File):
                d = await cls._from_segment_to_dict(seg)
                await cls._dispatch_send(
                    bot,
                    event,
                    is_group,
                    session_id,
                    [d],
                    receipt_callback,
                    before_next_batch,
                )
            else:
                messages = await cls._parse_onebot_json(MessageChain([seg]))
                if not messages:
                    continue
                await cls._dispatch_send(
                    bot,
                    event,
                    is_group,
                    session_id,
                    messages,
                    receipt_callback,
                    before_next_batch,
                )
                pause_pending = True

    async def send(self, message: MessageChain) -> None:
        """发送消息"""
        event = getattr(self.message_obj, "raw_message", None)

        is_group = bool(self.get_group_id())
        session_id = self.get_group_id() if is_group else self.get_sender_id()
        configured = self.get_extra("_companion_configured_action")
        if configured is not None:
            from astrbot.core.companion.configured_actions import ConfiguredActionInput

            if not isinstance(
                configured, ConfiguredActionInput
            ) or not configured.owner.is_current(self, configured):
                raise ValueError("Configured delivery target is no longer authorized")
            # Internal intentions keep the actual bot as sender. Their explicit
            # recipient and account still use the original transport dispatcher.
            session_id = self.get_group_id() if is_group else configured.target_id

        account_id = str(self.get_self_id())
        if account_id.isascii() and account_id.isdecimal() and int(account_id) > 0:
            if isinstance(event, Event):
                if str(event.get("self_id")) != account_id:
                    event = Event({**event, "self_id": int(account_id)})
            elif session_id and session_id.isdigit():
                event = Event({"self_id": int(account_id)})

        self.set_extra("_confirmed_media_delivery",None)
        source_callback = self.get_extra("_source_delivery_callback")
        progress = self.get_extra("llm_reply_progress")
        delivery_kind = message.type
        accepted = False
        in_stream = streaming_response_event.get() is self
        record_fragment = streaming_response_receipt.get() if in_stream else None
        accepted_outline = ""
        outline_truncated = False
        claimed_notice = False

        def report_delivery(receipt, messages):
            nonlocal accepted, accepted_outline, outline_truncated
            if not accepted:
                accepted = True
                self._has_send_oper = True
                if delivery_kind not in {"tool_call", "reasoning"}:
                    self.set_extra(
                        "transport_send_count",
                        int(self.get_extra("transport_send_count") or 0) + 1,
                    )
            payload = receipt if isinstance(receipt, dict) else {}
            if payload.get("retcode") not in (None, 0, "0") or payload.get(
                "status"
            ) not in (None, "ok"):
                payload = {}
            if "message_id" not in payload and isinstance(payload.get("data"), dict):
                payload = payload["data"]
            message_id = payload.get("message_id")
            confirmed = (
                type(message_id) in {str, int}
                and str(message_id).strip() not in {"", "0"}
                and str(message_id).strip() == str(message_id)
            )
            is_reply = in_stream or response_delivery_event.get() is self
            observer = onebot_reply_observer.get() if is_reply else None
            if observer is not None and delivery_kind in {None, "text", "voice"}:
                confirmed = observer(str(message_id) if confirmed else None)
            # A duplicated ID belongs to the first confirmed batch. Never overwrite
            # that source with the body of a later unconfirmed paragraph.
            receipt = payload if confirmed else {}
            if any(part.get("type") in {"record", "file"} for part in messages):
                self.set_extra("_confirmed_media_delivery",str(message_id) if confirmed else None)
            if (
                is_reply
                and confirmed
                and delivery_kind in {None, "text", "voice"}
                and any(
                    part["type"] == "record"
                    or (
                        part["type"] == "text"
                        and bool(part["data"].get("text", "").strip())
                    )
                    for part in messages
                )
            ):
                self.set_extra("_host_conversation_reply_accepted", True)
                if delivery_kind in {None, "text"} and any(
                    part["type"] == "text" for part in messages
                ):
                    ids = self.get_extra("_host_reply_text_ids")
                    if ids is None:
                        ids = []
                        self.set_extra("_host_reply_text_ids", ids)
                    ids.append(str(message_id))
            if isinstance(progress, dict) and delivery_kind in {None, "text"}:
                key = "accepted_parts" if confirmed else "unconfirmed_parts"
                progress[key] = progress.get(key, 0) + 1
                text = " ".join(
                    segment["data"]["text"]
                    for segment in messages
                    if segment["type"] == "text"
                )
                if text.strip():
                    progress.setdefault("sent_text_parts", []).append(text)
            if confirmed and not outline_truncated and (
                not in_stream
                or record_fragment is not None
                and delivery_kind
                not in {"reasoning", "audio_chunk", "tool_call", "agent_stats"}
            ):
                fragment = "".join(
                    segment["data"]["text"]
                    if segment["type"] == "text"
                    else f"[{segment['type']}]"
                    for segment in messages
                )
                if record_fragment is not None:
                    record_fragment(fragment)
                else:
                    outline = "\n".join(filter(None, (accepted_outline, fragment)))
                    accepted_outline = bounded_text(outline, 4096)
                    outline_truncated = accepted_outline != outline
            history = group_reply_receipt.get()
            is_group_model_reply = (
                history is not None
                and history[0] is self
                and (not history[2] or in_stream)
                and delivery_kind
                not in {
                    "reasoning",
                    "tool_call",
                    "agent_stats",
                    "generation_error",
                    "content_blocked",
                }
            )
            if callable(source_callback):
                if is_group_model_reply and message._reply_input_refs:
                    source_callback(
                        receipt,
                        messages,
                        delivery_kind=delivery_kind,
                        reply_inputs=message._reply_input_refs,
                    )
                else:
                    source_callback(receipt, messages, delivery_kind=delivery_kind)
            if confirmed and is_group_model_reply and history is not None and history[1] is not None:
                self.append_acknowledged_parts(history[1], message, messages)

        is_reply_send = (
            in_stream or response_delivery_event.get() is self
        ) and delivery_kind in {None, "text", "voice"}
        obs_timing = get_turn_timing(self) if is_reply_send else None

        async def before_send():
            nonlocal claimed_notice
            guard = self.get_extra("_platform_send_guard")
            if callable(guard):
                await guard()
            authority = outgoing_send_authority.get()
            if callable(authority):
                await authority()
            if self._transport_guard is not None:
                self._transport_guard()
            if delivery_kind == "generation_error" and not claimed_notice:
                claim = self.get_extra("_source_generation_error_claim")
                if self.get_extra("_generation_error_notice_attempted") or (
                    callable(claim) and not claim()
                ):
                    raise DuplicateGenerationErrorNotice
                self.set_extra("_generation_error_notice_attempted", True)
                claimed_notice = True
            if obs_timing is not None and obs_timing.enabled:
                obs_timing.mark_if_absent("t_first_send")

        try:
            await self.send_message(
                bot=self.bot,
                message_chain=message,
                event=event,  # 不强制要求一定是 Event
                is_group=is_group,
                session_id=session_id,
                before_send=before_send,
                receipt_callback=report_delivery,
            )
        except DuplicateGenerationErrorNotice:
            return
        except BaseException:
            if accepted_outline:
                self.trace.record(
                    "response_sent",
                    kind="response",
                    message=accepted_outline,
                    message_type=delivery_kind,
                    partial=True,
                    **({"truncated": True} if outline_truncated else {}),
                )
            callback = self.get_extra("llm_reply_interrupted_callback")
            if callable(callback):
                try:
                    callback("delivery_error")
                except Exception as exc:
                    logger.warning(
                        "Reply interruption receipt failed (%s)", type(exc).__name__
                    )
            raise
        if accepted:
            await super().send(message)

    async def send_streaming(
        self,
        generator: AsyncGenerator,
        use_fallback: bool = False,
    ):
        if not use_fallback:

            async def send_buffered(message: MessageChain | None) -> None:
                if message is None or not message.chain:
                    return
                merged = []
                for is_text, components in groupby(
                    message.chain, key=lambda comp: isinstance(comp, Plain)
                ):
                    if is_text:
                        merged.append(Plain("".join(comp.text for comp in components)))
                    else:
                        merged.extend(components)
                await self.send(message.derive(merged))

            buffer = None
            async for chain in generator:
                if chain.type in {"break", "generation_error"}:
                    await send_buffered(buffer)
                    buffer = None
                    if chain.type == "generation_error":
                        await self.send(chain)
                    continue
                if buffer is None or chain.type == "content_blocked":
                    buffer = chain.derive()
                if chain.chain and chain._reply_input_refs:
                    buffer._reply_input_refs = chain._reply_input_refs
                # Snapshot text before the producer can reuse its frame.
                buffer.chain.extend(
                    Plain(comp.text) if isinstance(comp, Plain) else comp
                    for comp in chain.chain
                )
            await send_buffered(buffer)
            return

        buffer = StreamTextBuffer()
        input_offsets = deque([(0, ())])
        received_chars = sent_chars = 0

        def append_paragraphs(outgoing, parts):
            nonlocal sent_chars
            for part in parts:
                # A separator from a later step can finish an older paragraph.
                last_visible = sent_chars + len(part.rstrip()) - 1
                refs = input_offsets[0][1]
                while len(input_offsets) > 1 and input_offsets[1][0] <= last_visible:
                    input_offsets.popleft()
                    refs = input_offsets[0][1] or refs
                message = MessageChain([Plain(part)])
                message._reply_input_refs = refs
                outgoing.append(message)
                sent_chars += len(part)
                # A consumed separator can end at a different source boundary.
                while len(input_offsets) > 1 and input_offsets[1][0] <= sent_chars:
                    input_offsets.popleft()

        loop = asyncio.get_running_loop()
        last_sent = loop.time() - 0.3
        iterator = generator.__aiter__()
        pending = asyncio.create_task(anext(iterator))
        try:
            while True:
                done, _ = await asyncio.wait({pending})
                finished = False
                chain = None
                if done:
                    try:
                        chain = pending.result()
                    except StopAsyncIteration:
                        finished = True

                outgoing = []
                if getattr(chain, "type", None) == "content_blocked":
                    # A declined generation must not flush its unfinished paragraph.
                    buffer = StreamTextBuffer()
                    sent_chars = received_chars
                    input_offsets = deque([(sent_chars, ())])
                if getattr(chain, "type", None) in {
                    "content_blocked",
                    "generation_error",
                }:
                    if chain.type == "generation_error":
                        append_paragraphs(outgoing, buffer.feed("", final=True))
                    outgoing.append(chain)
                    chain = None
                if finished or getattr(chain, "type", None) == "break":
                    append_paragraphs(outgoing, buffer.feed("", final=True))
                if isinstance(chain, MessageChain):
                    for comp in chain.chain:
                        if isinstance(comp, Plain):
                            refs = chain._reply_input_refs
                            if comp.text and refs != input_offsets[-1][1]:
                                input_offsets.append((received_chars, refs))
                            received_chars += len(comp.text)
                            append_paragraphs(outgoing, buffer.feed(comp.text))
                        else:
                            # Preserve text/media ordering across chunk boundaries.
                            append_paragraphs(outgoing, buffer.feed("", final=True))
                            message = MessageChain([comp])
                            message._reply_input_refs = chain._reply_input_refs
                            outgoing.append(message)
                for message in outgoing:
                    if message.chain and isinstance(message.chain[0], Plain):
                        text = message.chain[0].text.rstrip(" \t\r\n").lstrip("\r\n")
                        if "\n" not in text and not text.startswith(("    ", "\t")):
                            text = text.lstrip(" \t")
                        message.chain[0].text = text
                        if not message.chain[0].text.strip():
                            continue
                    await asyncio.sleep(max(0, 0.3 - (loop.time() - last_sent)))
                    # Transport waiting already counts toward the send interval.
                    last_sent = loop.time()
                    await self.send(message)
                if finished:
                    break
                if done:
                    pending = asyncio.create_task(anext(iterator))
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            if hasattr(iterator, "aclose"):
                await iterator.aclose()

    async def get_group(self, group_id=None, **kwargs):
        """Get OneBot group details while preserving inbound data on failures.

        Args:
            group_id: Optional OneBot group identifier.
            **kwargs: Reserved compatibility arguments.

        Returns:
            Enriched group information, or a basic group when an API is unavailable.
        """
        resolved_group_id = group_id or self.get_group_id()
        if not resolved_group_id:
            return None
        resolved_group_id = str(resolved_group_id)
        api_group_id = (
            int(resolved_group_id) if resolved_group_id.isdigit() else resolved_group_id
        )

        current_group = self.message_obj.group
        group = (
            current_group
            if current_group and current_group.group_id == resolved_group_id
            else Group(group_id=resolved_group_id)
        )

        routing_params = {}
        if getattr(self.message_obj, "self_id", None):
            routing_params["self_id"] = self.message_obj.self_id

        try:
            info = await self.bot.call_action(
                "get_group_info",
                group_id=api_group_id,
                **routing_params,
            )
            if isinstance(info, dict):
                group.group_name = info.get("group_name") or group.group_name
                member_count = info.get("member_count")
                if member_count is not None:
                    try:
                        group.member_count = int(member_count)
                    except (TypeError, ValueError):
                        logger.warning(
                            "[aiocqhttp] Invalid member_count for group %s",
                            resolved_group_id,
                        )
        except Exception as exc:
            logger.warning(
                "[aiocqhttp] Failed to get group information for %s: %s",
                resolved_group_id,
                exc,
            )

        try:
            members = await self.bot.call_action(
                "get_group_member_list",
                group_id=api_group_id,
                **routing_params,
            )
        except Exception as exc:
            logger.warning(
                "[aiocqhttp] Failed to get members for group %s: %s",
                resolved_group_id,
                exc,
            )
            return group
        if not isinstance(members, list):
            return group

        owner_id = None
        admin_ids: list[str] = []
        for member in members:
            if not isinstance(member, dict) or member.get("user_id") is None:
                continue
            if member.get("role") == "owner":
                owner_id = str(member["user_id"])
            if member.get("role") == "admin":
                admin_ids.append(str(member["user_id"]))

        group.group_admins = admin_ids
        group.group_owner = owner_id
        group.members = [
            MessageMember(
                user_id=str(member["user_id"]),
                nickname=member.get("nickname") or member.get("card"),
            )
            for member in members
            if isinstance(member, dict) and member.get("user_id") is not None
        ]
        if group.member_count is None:
            group.member_count = len(group.members)
        return group
