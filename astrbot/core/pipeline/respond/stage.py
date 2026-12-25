import asyncio
import math
import random
from collections.abc import AsyncGenerator
from contextlib import aclosing

from aiocqhttp.exceptions import ActionFailed

import astrbot.core.message.components as Comp
from astrbot.core import logger
from astrbot.core.message.components import BaseMessageComponent, ComponentType
from astrbot.core.message.message_event_result import (
    MessageChain,
    ResponseSendReceipt,
    ResultContentType,
)
from astrbot.core.platform.astr_message_event import (
    AstrMessageEvent,
    response_delivery_event,
    streaming_response_event,
    streaming_response_receipt,
)
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
    group_reply_receipt,
    onebot_reply_observer,
)
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.star.star_handler import EventType
from astrbot.core.utils.path_util import path_Mapping
from astrbot.core.utils.telemetry import bounded_text
from astrbot.core.utils.turn_timing import get_turn_timing

from ..context import PipelineContext, call_event_hook
from ..stage import Stage, register_stage

DEFAULT_LOG_BASE = 2.6


def _resolve_log_base(value: float | str | None) -> float:
    """Return a log base that math.log accepts, or the documented default."""
    try:
        log_base = float(value)
    except (TypeError, ValueError) as e:
        logger.error(f"Failed to parse the segmented-reply log base: {e}")
        return DEFAULT_LOG_BASE
    if not math.isfinite(log_base) or log_base <= 1:
        # math.log(words, 1) raises ZeroDivisionError and a non-positive base
        # raises ValueError; both escape from _calc_comp_interval before the
        # first send, so the whole reply is dropped.
        logger.error(
            f"Unusable segmented-reply log base: {log_base}, "
            f"using the default {DEFAULT_LOG_BASE} instead.",
        )
        return DEFAULT_LOG_BASE
    return log_base


@register_stage
class RespondStage(Stage):
    # 组件类型到其非空判断函数的映射
    _component_validators = {
        Comp.Plain: lambda comp: bool(
            comp.text and comp.text.strip(),
        ),  # 纯文本消息需要strip
        Comp.Face: lambda comp: comp.id is not None,  # QQ表情
        Comp.Record: lambda comp: bool(comp.file),  # 语音
        Comp.Video: lambda comp: bool(comp.file),  # 视频
        Comp.At: lambda comp: bool(comp.qq) or bool(comp.name),  # @
        Comp.Image: lambda comp: bool(comp.file),  # 图片
        Comp.Reply: lambda comp: bool(comp.id) and comp.sender_id is not None,  # 回复
        Comp.Poke: lambda comp: comp.target_id() is not None,  # 戳一戳
        Comp.Node: lambda comp: bool(comp.content),  # 转发节点
        Comp.Nodes: lambda comp: bool(comp.nodes),  # 多个转发节点
        Comp.File: lambda comp: bool(comp.file_ or comp.url),
        Comp.Json: lambda comp: bool(comp.data),  # Json 卡片
        Comp.Button: lambda _: True,
        Comp.ActionRow: lambda comp: bool(
            comp.buttons or (comp.fallback_text or "").strip()
        ),
        Comp.Share: lambda comp: bool(comp.url) or bool(comp.title),
        Comp.Music: lambda comp: (
            (comp.id and comp._type and comp._type != "custom")
            or (comp._type == "custom" and comp.url and comp.audio and comp.title)
        ),  # 音乐分享
        Comp.Forward: lambda comp: bool(comp.id),  # 合并转发
        Comp.Location: lambda comp: bool(
            comp.lat is not None and comp.lon is not None
        ),  # 位置
        Comp.Contact: lambda comp: bool(comp._type and comp.id),  # 推荐好友 or 群
        Comp.Shake: lambda _: True,  # 窗口抖动（戳一戳）
        Comp.Dice: lambda _: True,  # 掷骰子魔法表情
        Comp.RPS: lambda _: True,  # 猜拳魔法表情
        Comp.Unknown: lambda comp: bool(comp.text and comp.text.strip()),
    }

    async def initialize(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        self.config = ctx.astrbot_config
        self.platform_settings: dict = self.config.get("platform_settings", {})

        self.reply_with_mention = ctx.astrbot_config["platform_settings"][
            "reply_with_mention"
        ]
        self.reply_with_quote = ctx.astrbot_config["platform_settings"][
            "reply_with_quote"
        ]

        # 分段回复
        self.enable_seg: bool = ctx.astrbot_config["platform_settings"][
            "segmented_reply"
        ]["enable"]
        self.only_llm_result = ctx.astrbot_config["platform_settings"][
            "segmented_reply"
        ]["only_llm_result"]

        self.interval_method = ctx.astrbot_config["platform_settings"][
            "segmented_reply"
        ]["interval_method"]
        self.log_base = _resolve_log_base(
            ctx.astrbot_config["platform_settings"]["segmented_reply"]["log_base"],
        )
        self.interval = [1.5, 3.5]
        if self.enable_seg:
            interval_str = self.platform_settings["segmented_reply"].get("interval")
            try:
                if not isinstance(interval_str, str):
                    raise ValueError("expected a comma-separated minimum and maximum")
                start, end = map(float, interval_str.split(","))
                if not all(
                    math.isfinite(value) and value >= 0 for value in (start, end)
                ):
                    raise ValueError("intervals must be finite and non-negative")
                self.interval = [start, end]
            except ValueError as exc:
                logger.error("Failed to parse the segmented-reply interval: %s", exc)
            logger.info(f"Segmented-reply interval: {self.interval}")

    async def _word_cnt(self, text: str) -> int:
        """分段回复 统计字数"""
        if all(ord(c) < 128 for c in text):
            word_count = len(text.split())
        else:
            word_count = len([c for c in text if c.isalnum()])
        return word_count

    async def _calc_comp_interval(self, comp: BaseMessageComponent) -> float:
        """分段回复 计算间隔时间"""
        if self.interval_method == "log":
            if isinstance(comp, Comp.Plain):
                wc = await self._word_cnt(comp.text)
                i = math.log(wc + 1, self.log_base)
                return random.uniform(i, i + 0.5)
            return random.uniform(1, 1.75)
        # random
        return random.uniform(self.interval[0], self.interval[1])

    async def _is_empty_message_chain(self, chain: list[BaseMessageComponent]) -> bool:
        """检查消息链是否为空

        Args:
            chain (list[BaseMessageComponent]): 包含消息对象的列表

        """
        if not chain:
            return True

        for comp in chain:
            comp_type = type(comp)

            # 检查组件类型是否在字典中
            if comp_type in self._component_validators:
                if self._component_validators[comp_type](comp):
                    return False

        # 如果所有组件都为空
        return True

    def is_seg_reply_required(self, event: AstrMessageEvent) -> bool:
        """检查是否需要分段回复"""
        if not self.enable_seg:
            return False

        if (result := event.get_result()) is None:
            return False
        if self.only_llm_result and not result.is_model_result():
            return False

        if event.get_platform_name() in [
            "qq_official_webhook",
            "weixin_official_account",
            "dingtalk",
        ]:
            return False

        return True

    def _extract_comp(
        self,
        raw_chain: list[BaseMessageComponent],
        extract_types: set[ComponentType],
        modify_raw_chain: bool = True,
    ):
        extracted = []
        if modify_raw_chain:
            remaining = []
            for comp in raw_chain:
                if comp.type in extract_types:
                    extracted.append(comp)
                else:
                    remaining.append(comp)
            raw_chain[:] = remaining
        else:
            extracted = [comp for comp in raw_chain if comp.type in extract_types]

        return extracted

    async def process(
        self,
        event: AstrMessageEvent,
    ) -> None | AsyncGenerator[None, None]:
        result = event.get_result()
        if (
            not isinstance(event, AiocqhttpMessageEvent)
            or event.get_message_type() != MessageType.GROUP_MESSAGE
            or result is None
            or result.result_content_type
            not in {
                ResultContentType.LLM_RESULT,
                ResultContentType.STREAMING_RESULT,
            }
        ):
            return await self._deliver(event)
        settings = getattr(self, "config", {}).get("provider_ltm_settings", {})
        history = (
            MessageChain()
            if settings.get("group_message_history_enable", False)
            else None
        )
        token = group_reply_receipt.set(
            (
                event,
                history,
                result.result_content_type == ResultContentType.STREAMING_RESULT,
            )
        )
        try:
            return await self._deliver(event)
        finally:
            group_reply_receipt.reset(token)
            if history is not None and history.chain:
                try:
                    max_messages = max(
                        1, int(settings.get("group_message_history_max_cnt", 700))
                    )
                except (TypeError, ValueError):
                    max_messages = 700
                try:
                    await self.ctx.plugin_manager.context.message_history_manager.insert_message_chain(
                        platform_id=event.get_platform_id(),
                        user_id=event.unified_msg_origin,
                        message_chain=history,
                        role="bot",
                        sender_id=event.get_self_id() or "bot",
                        sender_name="bot",
                        max_messages=max_messages,
                    )
                except Exception as exc:
                    logger.warning(
                        "Could not record acknowledged OneBot reply (%s)",
                        type(exc).__name__,
                    )

    async def _deliver(
        self,
        event: AstrMessageEvent,
    ) -> None | AsyncGenerator[None, None]:
        result = event.get_result()
        if result is None:
            return
        if event.get_extra("_streaming_finished", False):
            # prevent some plugin make result content type to LLM_RESULT after streaming finished, lead to send again
            return
        if result.result_content_type == ResultContentType.STREAMING_FINISH:
            event.set_extra("_streaming_finished", True)
            return
        if (
            not result.chain
            and result.result_content_type != ResultContentType.STREAMING_RESULT
        ):
            # 空消息链没有任何可发内容，直接返回，不打日志、也不触发 after_message_sent
            return
        sent_plain_texts = event.get_extra(
            "_send_message_to_user_current_session_plain_texts",
            [],
        )
        result_plain_text = result.get_plain_text().strip()
        if (
            result_plain_text
            and isinstance(sent_plain_texts, list)
            and result_plain_text in sent_plain_texts
            and all(
                comp.type
                in {
                    ComponentType.Plain,
                    ComponentType.Reply,
                    ComponentType.At,
                }
                for comp in result.chain
            )
        ):
            logger.info(
                "send_message_to_user already delivered the same text in this session, skip respond stage to avoid duplicate reply.",
            )
            return

        logger.info(
            f"Prepare to send - {event.get_sender_name()}/{event.get_sender_id()}: {event._outline_chain(result.chain)}",
            extra={"category": "user_chat"},
        )
        # Each QQ send can emit zero, one or many independently acknowledged batches.
        qq_reply = isinstance(
            event, AiocqhttpMessageEvent
        ) and result.result_content_type in {
            ResultContentType.STREAMING_RESULT,
            ResultContentType.LLM_RESULT,
        }
        confirmed_ids = set()
        unconfirmed_sends = 0
        obs_timing = get_turn_timing(event)

        def on_batch(message_id: str | None) -> bool:
            nonlocal unconfirmed_sends
            if message_id is None or message_id in confirmed_ids:
                unconfirmed_sends += 1
                if obs_timing is not None and obs_timing.enabled:
                    try:
                        obs_timing.record_delivery(unconfirmed_parts=1)
                    except Exception:
                        pass
                return False
            confirmed_ids.add(message_id)
            if obs_timing is not None and obs_timing.enabled:
                try:
                    obs_timing.record_delivery(accepted_parts=1)
                except Exception:
                    pass
            return True

        if result.result_content_type == ResultContentType.STREAMING_RESULT:
            if result.async_stream is None:
                logger.warning("async_stream is empty; skipping delivery.")
                return
            # 流式结果直接交付平台适配器处理
            realtime_segmenting = (
                self.config.get("provider_settings", {}).get(
                    "unsupported_streaming_strategy",
                    "realtime_segmenting",
                )
                == "realtime_segmenting"
            )
            logger.info(f"Applying streaming output ({event.get_platform_id()}).")
            stream = result.async_stream
            stream_outline: list[str] = []
            outline_bytes = 0
            outline_truncated = False
            from_receipts = event.streams_report_receipts

            def record_fragment(fragment: str) -> None:
                nonlocal outline_bytes, outline_truncated
                if not fragment:
                    return
                if from_receipts and stream_outline:
                    fragment = "\n" + fragment
                remaining = 4096 - outline_bytes
                if remaining >= 16:
                    preview = bounded_text(fragment, remaining)
                    stream_outline.append(preview)
                    outline_bytes += len(preview.encode())
                    outline_truncated |= preview != fragment
                else:
                    outline_truncated = True

            async def traced_stream() -> AsyncGenerator[MessageChain, None]:
                """Collect response outlines as the platform consumes the stream.

                Yields:
                    Original message chunks for platform delivery.
                """
                iterator = stream.__aiter__()
                while True:
                    # Tool/plugin sends during generation are independent responses.
                    generation_token = streaming_response_event.set(None)
                    try:
                        chain = await iterator.__anext__()
                    except StopAsyncIteration:
                        break
                    finally:
                        streaming_response_event.reset(generation_token)
                    if not from_receipts and chain.type not in {
                        "break",
                        "reasoning",
                        "audio_chunk",
                        "tool_call",
                        "agent_stats",
                    }:
                        record_fragment(event._outline_chain(chain.chain))
                    yield chain

            # Adapter chunks and protocol closing frames share one final trace.
            stream_token = streaming_response_event.set(event)
            receipt_token = streaming_response_receipt.set(
                record_fragment if from_receipts else None
            )
            completed = False
            observer_token = onebot_reply_observer.set(on_batch if qq_reply else None)
            try:
                async with aclosing(stream), aclosing(traced_stream()) as outgoing:
                    await event.send_streaming(outgoing, realtime_segmenting)
                completed = True
            except PlatformSendBlocked:
                event.set_extra("_streaming_finished", True)
                logger.info("Platform guard blocked the remaining reply.")
            except ActionFailed as exc:
                event.set_extra("_streaming_finished", True)
                logger.warning(
                    "Streaming reply send failed (ActionFailed, retcode=%s)",
                    getattr(exc, "retcode", "unknown"),
                )
            finally:
                onebot_reply_observer.reset(observer_token)
                streaming_response_receipt.reset(receipt_token)
                streaming_response_event.reset(stream_token)
                stream_accepted = 1 if (
                    completed
                    or event.get_extra("_host_conversation_reply_accepted") is True
                ) else 0
                stream_failed = 0 if completed else 1
                event.set_extra(
                    "_host_response_send_receipt",
                    ResponseSendReceipt(
                        getattr(
                            getattr(getattr(self, "ctx", None), "plugin_manager", None),
                            "context",
                            None,
                        ),
                        result,
                        len(confirmed_ids) if qq_reply else stream_accepted,
                        stream_failed,
                        unconfirmed_sends,
                    ),
                )
                outline = "".join(stream_outline)
                if outline.strip() and (completed or from_receipts):
                    event.trace.record(
                        "response_sent",
                        kind="response",
                        message=outline,
                        streaming=True,
                        **({"truncated": True} if outline_truncated else {}),
                        **({"partial": True} if not completed else {}),
                    )
            return
        async def send_reply(chain: MessageChain) -> None:
            """Attribute only the selected conversational result to this send."""
            if result.result_content_type != ResultContentType.LLM_RESULT:
                await event.send(chain)
                return
            token = response_delivery_event.set(event)
            observer_token = onebot_reply_observer.set(on_batch if qq_reply else None)
            try:
                await event.send(chain)
            finally:
                onebot_reply_observer.reset(observer_token)
                response_delivery_event.reset(token)

        accepted_sends = failed_sends = 0
        if len(result.chain) > 0:
            # 检查路径映射
            if mappings := self.platform_settings.get("path_mapping", []):
                for idx, component in enumerate(result.chain):
                    if isinstance(component, Comp.File) and component.file:
                        # 支持 File 消息段的路径映射。
                        component.file = path_Mapping(mappings, component.file)
                        result.chain[idx] = component

            # 检查消息链是否为空
            try:
                if await self._is_empty_message_chain(result.chain):
                    logger.info("The message is empty; skipping the respond stage.")
                    return
            except Exception as e:
                logger.warning(f"Empty-content validation failed: {e}")

            # 将 Plain 为空的消息段移除
            result.chain = [
                comp
                for comp in result.chain
                if not (
                    isinstance(comp, Comp.Plain)
                    and (not comp.text or not comp.text.strip())
                )
            ]

            # 发送消息链
            # Record 需要强制单独发送
            need_separately = {ComponentType.Record}
            if self.is_seg_reply_required(event):
                header_comps = self._extract_comp(
                    result.chain,
                    {ComponentType.Reply, ComponentType.At},
                    modify_raw_chain=True,
                )
                if not result.chain or len(result.chain) == 0:
                    # may fix #2670
                    logger.warning(
                        "The effective message chain is empty; skipping the respond "
                        f"stage. header_chain: {header_comps}, "
                        f"actual_chain: {result.chain}",
                    )
                    return
                for comp in result.chain:
                    i = await self._calc_comp_interval(comp)
                    await asyncio.sleep(i)
                    try:
                        if comp.type in need_separately:
                            await send_reply(result.derive([comp]))
                        else:
                            await send_reply(result.derive([*header_comps, comp]))
                            header_comps.clear()
                        accepted_sends += 1
                    except PlatformSendBlocked:
                        failed_sends += 1
                        logger.info("Platform guard blocked the remaining reply.")
                        break
                    except Exception as e:
                        failed_sends += 1
                        logger.error(
                            "Failed to send the message chain (%s)", type(e).__name__
                        )
            else:
                if all(
                    comp.type in {ComponentType.Reply, ComponentType.At}
                    for comp in result.chain
                ):
                    # may fix #2670
                    logger.warning(
                        "The message chain contains only Reply and At segments; "
                        f"skipping the respond stage. chain: {result.chain}",
                    )
                    return
                sep_comps = self._extract_comp(
                    result.chain,
                    need_separately,
                    modify_raw_chain=True,
                )
                for comp in sep_comps:
                    chain = result.derive([comp])
                    try:
                        await send_reply(chain)
                        accepted_sends += 1
                    except PlatformSendBlocked:
                        failed_sends += 1
                        logger.info("Platform guard blocked the remaining reply.")
                        break
                    except Exception as e:
                        failed_sends += 1
                        logger.error(
                            "Failed to send the message chain (%s)", type(e).__name__
                        )
                else:
                    if result.chain:
                        chain = result.derive(result.chain)
                        try:
                            await send_reply(chain)
                            accepted_sends += 1
                        except PlatformSendBlocked:
                            failed_sends += 1
                            logger.info("Platform guard blocked the remaining reply.")
                        except Exception as e:
                            failed_sends += 1
                            logger.error(
                                "Failed to send the message chain (%s)",
                                type(e).__name__,
                            )

        event.set_extra(
            "_host_response_send_receipt",
            ResponseSendReceipt(
                getattr(
                    getattr(getattr(self, "ctx", None), "plugin_manager", None),
                    "context",
                    None,
                ),
                result,
                len(confirmed_ids) if qq_reply else accepted_sends,
                failed_sends,
                unconfirmed_sends,
            ),
        )
        history_token = group_reply_receipt.set(None)
        try:
            if await call_event_hook(event, EventType.OnAfterMessageSentEvent):
                return
        finally:
            group_reply_receipt.reset(history_token)

        event.clear_result()
