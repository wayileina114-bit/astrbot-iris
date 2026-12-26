import asyncio
import re
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing

from astrbot.core import logger
from astrbot.core.agent.message import Message
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.exceptions import NativeInputRecalled, format_safe_exception
from astrbot.core.message.components import BaseMessageComponent, Json, Plain
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.persona_error_reply import (
    extract_persona_custom_error_message_from_event,
)
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.provider.provider import TTSProvider
from astrbot.core.utils.turn_timing import get_turn_timing

AgentRunner = ToolLoopAgentRunner[AstrAgentContext]


def _should_stop_agent(astr_event) -> bool:
    return astr_event.is_stopped() or bool(astr_event.get_extra("agent_stop_requested"))


def _suppress_companion_error_notice(astr_event) -> bool:
    """Whether a failed turn must stay silent instead of posting a notice.

    A companion reply that already delivered public text has nothing left to
    announce. Posting the persona's error line afterwards reads as a second
    reply and trains the user to ignore real failures, so the notice is
    dropped while the interruption receipt and the log still record it.

    Args:
        astr_event: Current message event.

    Returns:
        True when the event belongs to a companion window that already
        accepted public parts during this turn.
    """
    from astrbot.core.companion.participation import group_admission, poke_admission

    # Passive group/poke turns stay quiet on failure. Direct DMs and direct
    # @bot turns have no such admission and must retain actionable errors.
    if group_admission(astr_event) is not None or poke_admission(astr_event) is not None:
        return True
    if astr_event.get_extra("_companion_hook_owner") is None:
        return False
    progress = astr_event.get_extra("llm_reply_progress")
    if not isinstance(progress, dict):
        return False
    return int(progress.get("accepted_parts") or 0) > 0


def _truncate_tool_result(text: str, limit: int = 70) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return f"{text[: limit - 3]}..."


def _extract_chain_json_data(msg_chain: MessageChain) -> dict | None:
    if not msg_chain.chain:
        return None
    first_comp = msg_chain.chain[0]
    if isinstance(first_comp, Json) and isinstance(first_comp.data, dict):
        return first_comp.data
    return None


def _record_tool_call_name(
    tool_info: dict | None, tool_name_by_call_id: dict[str, str]
) -> None:
    if not isinstance(tool_info, dict):
        return
    tool_call_id = tool_info.get("id")
    tool_name = tool_info.get("name")
    if tool_call_id is None or tool_name is None:
        return
    tool_name_by_call_id[str(tool_call_id)] = str(tool_name)


def _build_tool_call_status_message(tool_info: dict | None) -> str:
    if tool_info:
        return f"🔨 调用工具: {tool_info.get('name', 'unknown')}"
    return "🔨 调用工具..."


def _build_tool_result_status_message(
    msg_chain: MessageChain, tool_name_by_call_id: dict[str, str]
) -> str:
    tool_name = "unknown"
    tool_result = ""

    result_data = _extract_chain_json_data(msg_chain)
    if result_data:
        tool_call_id = result_data.get("id")
        if tool_call_id is not None:
            tool_name = tool_name_by_call_id.pop(str(tool_call_id), "unknown")
        tool_result = str(result_data.get("result", ""))

    if not tool_result:
        tool_result = msg_chain.get_plain_text(with_other_comps_mark=True)
    tool_result = _truncate_tool_result(tool_result, 70)

    status_msg = f"🔨 调用工具: {tool_name}"
    if tool_result:
        status_msg = f"{status_msg}\n📎 返回结果: {tool_result}"
    return status_msg


def _should_buffer_llm_result(
    buffer_intermediate_messages: bool,
    stream_to_general: bool,
    agent_runner: AgentRunner,
) -> bool:
    return (
        buffer_intermediate_messages
        and not stream_to_general
        and not agent_runner.streaming
    )


def _merge_buffered_llm_chains(
    buffered_llm_chains: list[MessageChain],
) -> MessageChain | None:
    if not buffered_llm_chains:
        return None

    merged_chain = MessageChain()
    for chain in buffered_llm_chains:
        merged_chain.chain.extend(chain.chain)
        if chain._reply_input_refs:
            merged_chain._reply_input_refs = chain._reply_input_refs
    buffered_llm_chains.clear()
    return merged_chain


def _agent_message_result(
    chain: MessageChain,
    content_type: ResultContentType = ResultContentType.LLM_RESULT,
) -> MessageEventResult:
    """Keep the input revisions on the model output being passed to the sender."""
    result = MessageEventResult(chain=chain.chain, result_content_type=content_type)
    result._reply_input_refs = chain._reply_input_refs
    return result


async def run_agent(
    agent_runner: AgentRunner,
    max_step: int = 128,
    show_tool_use: bool = True,
    show_tool_call_result: bool = False,
    stream_to_general: bool = False,
    show_reasoning: bool = False,
    buffer_intermediate_messages: bool = False,
) -> AsyncGenerator[MessageChain | None, None]:
    step_idx = 0
    first_sendable_recorded = False
    _turn_timing = get_turn_timing(agent_runner.run_context.context.event)

    def _mark_first_sendable(chain: MessageChain | None) -> None:
        nonlocal first_sendable_recorded
        if (
            first_sendable_recorded
            or _turn_timing is None
            or not _turn_timing.enabled
            or chain is None
            or chain.type
            in {
                "reasoning",
                "break",
                "tool_call",
                "agent_stats",
                "content_blocked",
                "generation_error",
                "audio_chunk",
            }
        ):
            return
        has_sendable = any(
            (isinstance(c, Plain) and bool(c.text and c.text.strip()))
            or not isinstance(c, Plain)
            for c in (chain.chain or ())
        )
        if has_sendable:
            first_sendable_recorded = True
            _turn_timing.mark_if_absent("t_first_sendable")
    agent_runner._step_budget_max = max_step
    agent_runner._step_budget_used = 0
    agent_runner._step_budget_notified = set()
    astr_event = agent_runner.run_context.context.event
    isolate_autonomous_output = bool(astr_event.get_extra("soul_autonomous_window"))
    tool_name_by_call_id: dict[str, str] = {}
    buffered_llm_chains: list[MessageChain] = []
    can_buffer_llm_result = not isolate_autonomous_output and _should_buffer_llm_result(
        buffer_intermediate_messages,
        stream_to_general,
        agent_runner,
    )
    while step_idx < max_step + 1:
        step_idx += 1

        if step_idx == max_step + 1:
            logger.warning(
                f"Agent reached max steps ({max_step}), forcing a final response."
            )
            if not agent_runner.done():
                # 拔掉所有工具
                if agent_runner.req:
                    agent_runner.req.func_tool = None
                # 注入提示词
                agent_runner.run_context.messages.append(
                    Message(
                        role="user",
                        content=ToolLoopAgentRunner.MAX_STEPS_REACHED_PROMPT,
                    )
                )

        stop_watcher = asyncio.create_task(
            _watch_agent_stop_signal(agent_runner, astr_event),
        )
        pending_autonomous_chains: list[MessageChain] = []
        step_has_tools = False
        step_failed = False
        step_finished = False
        step = agent_runner.step()
        try:
            async for resp in step:
                if _should_stop_agent(astr_event):
                    agent_runner.request_stop()

                if resp.type == "aborted":
                    if can_buffer_llm_result:
                        merged_chain = _merge_buffered_llm_chains(buffered_llm_chains)
                        if merged_chain:
                            astr_event.set_result(_agent_message_result(merged_chain))
                            yield merged_chain
                            astr_event.clear_result()
                    if not stop_watcher.done():
                        stop_watcher.cancel()
                        try:
                            await stop_watcher
                        except asyncio.CancelledError:
                            pass
                    astr_event.set_extra("agent_user_aborted", True)
                    astr_event.set_extra("agent_stop_requested", False)
                    return

                if _should_stop_agent(astr_event):
                    continue

                if resp.type in {"llm_result", "streaming_delta"}:
                    resp.data["chain"]._reply_input_refs = (
                        astr_event.get_extra("_source_group_reply_inputs") or ()
                    )

                if resp.type == "agent_stats":
                    if astr_event.get_platform_name() == "webchat":
                        await astr_event.send(resp.data["chain"])
                    continue

                if resp.type == "tool_call_result":
                    step_has_tools = True
                    pending_autonomous_chains.clear()
                    msg_chain = resp.data["chain"]

                    astr_event.trace.record(
                        "agent_tool_result",
                        tool_result=msg_chain.get_plain_text(
                            with_other_comps_mark=True
                        ),
                    )

                    if msg_chain.type == "tool_direct_result":
                        # tool_direct_result 用于标记 llm tool 需要直接发送给用户的内容
                        await astr_event.send(msg_chain)
                        continue
                    if astr_event.get_platform_id() == "webchat":
                        await astr_event.send(msg_chain)
                    elif show_tool_use and show_tool_call_result:
                        status_msg = _build_tool_result_status_message(
                            msg_chain, tool_name_by_call_id
                        )
                        await astr_event.send(
                            MessageChain(type="tool_call").message(status_msg)
                        )
                    # 对于其他情况，暂时先不处理
                    continue
                elif resp.type == "tool_call":
                    step_has_tools = True
                    pending_autonomous_chains.clear()
                    if agent_runner.streaming and show_tool_use:
                        # 向下游平台发送 "break" 分段信号（空 MessageChain，不携带数据）。
                        # 平台适配器收到后会关闭当前流式消息，并在后续文本到来时创建新消息。
                        # 仅在 show_tool_use 为 True 时才发送：此时紧接着会通过
                        # astr_event.send() 独立发送工具状态消息（如"🔨 调用工具: xxx"），
                        # 需要分段才能保证消息顺序正确。
                        # 若 show_tool_use 为 False，不会有独立消息插入，无需分段。
                        yield MessageChain(chain=[], type="break")

                    tool_info = _extract_chain_json_data(resp.data["chain"])
                    astr_event.trace.record(
                        "agent_tool_call",
                        tool_name=tool_info if tool_info else "unknown",
                    )
                    _record_tool_call_name(tool_info, tool_name_by_call_id)

                    if astr_event.get_platform_name() == "webchat":
                        await astr_event.send(resp.data["chain"])
                    elif show_tool_use:
                        if show_tool_call_result and isinstance(tool_info, dict):
                            # Delay tool status notification until tool_call_result.
                            continue
                        chain = MessageChain(type="tool_call").message(
                            _build_tool_call_status_message(tool_info)
                        )
                        await astr_event.send(chain)
                    continue
                elif resp.type == "llm_result":
                    chain = resp.data["chain"]
                    if chain.type == "reasoning":
                        # For non-streaming mode, we handle reasoning in astrbot/core/astr_agent_hooks.py.
                        # For streaming mode, we yield content immediately when received a reasoning chunk but not in here, see below.
                        continue

                if stream_to_general and resp.type == "streaming_delta":
                    continue

                if resp.type == "err":
                    step_failed = True
                    pending_autonomous_chains.clear()
                    error_chain = (
                        resp.data.get("chain") if isinstance(resp.data, dict) else None
                    )
                    failure_reason = (
                        resp.data.get("failure_reason")
                        if isinstance(resp.data, dict)
                        else None
                    )
                    if hasattr(astr_event, "set_extra"):
                        astr_event.set_extra(
                            "llm_reply_failure_reason",
                            failure_reason
                            if failure_reason
                            in {
                                "content_blocked",
                                "incomplete_stream",
                                "output_limit",
                                "stream_interrupted",
                                "provider_error",
                                "provider_region_unsupported",
                                "agy_agent_error",
                                "invalid_reply_envelope",
                                "voice_delivery_incomplete",
                            }
                            else "content_blocked"
                            if getattr(error_chain, "type", None) == "content_blocked"
                            else "generation_error",
                        )

                if (
                    resp.type == "err"
                    and agent_runner.streaming
                    and not stream_to_general
                ):
                    chain = (
                        resp.data.get("chain") if isinstance(resp.data, dict) else None
                    )
                    if not isinstance(chain, MessageChain):
                        logger.error(
                            "Agent runner returned an error response without a message chain."
                        )
                        chain = MessageChain().message(
                            "Error occurred during AI execution."
                        )
                    if not _suppress_companion_error_notice(astr_event):
                        yield chain
                    continue

                if stream_to_general or not agent_runner.streaming:
                    if isolate_autonomous_output and resp.type == "llm_result":
                        pending_autonomous_chains.append(resp.data["chain"])
                        continue
                    if can_buffer_llm_result and resp.type == "llm_result":
                        buffered_llm_chains.append(resp.data["chain"])
                        continue

                    content_typ = (
                        ResultContentType.LLM_RESULT
                        if resp.type == "llm_result"
                        else ResultContentType.GENERAL_RESULT
                    )
                    astr_event.set_result(
                        _agent_message_result(resp.data["chain"], content_typ)
                    )
                    if content_typ == ResultContentType.LLM_RESULT:
                        _mark_first_sendable(resp.data["chain"])
                    yield resp.data["chain"]
                    astr_event.clear_result()
                elif resp.type == "streaming_delta":
                    chain = resp.data["chain"]
                    if chain.type == "reasoning" and not show_reasoning:
                        # display the reasoning content only when configured
                        continue
                    if (
                        isolate_autonomous_output
                        and resp.data.get("stream_confirmed") is not True
                    ):
                        # Keep internal tool drafts buffered. Explicit public text
                        # already accepted by the participation filter can stream.
                        pending_autonomous_chains.append(chain)
                        continue
                    _mark_first_sendable(resp.data["chain"])
                    yield resp.data["chain"]  # MessageChain

            # Tool-step text is an internal draft. Only a completed reply may
            # cross the autonomous delivery boundary, after its tools/silence
            # decision is known. Preserve the original final chunk order.
            if (
                isolate_autonomous_output
                and agent_runner.done()
                and not step_has_tools
                and not step_failed
                and not _should_stop_agent(astr_event)
                and not astr_event.get_extra("llm_silent_turn")
            ):
                for chain in pending_autonomous_chains:
                    _mark_first_sendable(chain)
                    if stream_to_general or not agent_runner.streaming:
                        astr_event.set_result(_agent_message_result(chain))
                        yield chain
                        astr_event.clear_result()
                    else:
                        yield chain

            if can_buffer_llm_result and agent_runner.done():
                merged_chain = _merge_buffered_llm_chains(buffered_llm_chains)
                if merged_chain:
                    _mark_first_sendable(merged_chain)
                    astr_event.set_result(_agent_message_result(merged_chain))
                    yield merged_chain
                    astr_event.clear_result()

            if not stop_watcher.done():
                stop_watcher.cancel()
                try:
                    await stop_watcher
                except asyncio.CancelledError:
                    pass
            step_finished = True
            if agent_runner.done():
                break

        except NativeInputRecalled:
            step_failed = True
            if hasattr(astr_event, "set_extra"):
                astr_event.set_extra("llm_reply_failure_reason", "source_revoked")
            if hasattr(astr_event, "stop_event"):
                astr_event.stop_event()
            return
        except Exception as e:
            step_failed = True
            if hasattr(astr_event, "set_extra"):
                astr_event.set_extra("llm_reply_failure_reason", "generation_error")
            if "stop_watcher" in locals() and not stop_watcher.done():
                stop_watcher.cancel()
                try:
                    await stop_watcher
                except asyncio.CancelledError:
                    pass
            status_code = getattr(e, "status_code", None) or getattr(
                getattr(e, "response", None), "status_code", None
            )
            logger.error(
                "Error occurred during AI execution: %s%s (%s)",
                type(e).__name__,
                f" (status={status_code})" if status_code is not None else "",
                format_safe_exception(e),
            )

            custom_error_message = extract_persona_custom_error_message_from_event(
                astr_event
            )
            if custom_error_message:
                err_msg = custom_error_message
            else:
                err_msg = "AI 执行过程中发生内部错误，回复未能完成。"

            error_llm_response = LLMResponse(
                role="err",
                completion_text=err_msg,
            )
            try:
                await agent_runner.agent_hooks.on_agent_done(
                    agent_runner.run_context, error_llm_response
                )
            except Exception:
                logger.exception("Error in on_agent_done hook")

            suppressed = _suppress_companion_error_notice(astr_event)
            if suppressed:
                logger.warning(
                    "Companion turn failed after public delivery; notice suppressed."
                )
            elif agent_runner.streaming:
                yield MessageChain(type="generation_error").message(err_msg)
            else:
                astr_event.set_result(MessageEventResult().message(err_msg))
                yield
            return
        finally:
            # Closing delivery must release the current step without advancing it.
            try:
                await step.aclose()
            finally:
                if not stop_watcher.done():
                    stop_watcher.cancel()
                await asyncio.gather(stop_watcher, return_exceptions=True)
                callback = astr_event.get_extra("llm_reply_interrupted_callback")
                budget_exhausted = step_idx == max_step + 1 and not agent_runner.done()
                if (
                    callable(callback)
                    and astr_event.get_extra("llm_reply_failure_reason")
                    != "source_revoked"
                    and (
                        budget_exhausted
                        or astr_event.get_extra("llm_reply_failure_reason") is not None
                    )
                ):
                    callback(
                        "step_budget_exhausted"
                        if budget_exhausted
                        else astr_event.get_extra("llm_reply_failure_reason")
                    )


async def _watch_agent_stop_signal(agent_runner: AgentRunner, astr_event) -> None:
    while not agent_runner.done():
        if _should_stop_agent(astr_event):
            agent_runner.request_stop()
            return
        await asyncio.sleep(0.5)


async def run_live_agent(
    agent_runner: AgentRunner,
    tts_provider: TTSProvider | None = None,
    max_step: int = 128,
    show_tool_use: bool = True,
    show_tool_call_result: bool = False,
    show_reasoning: bool = False,
    buffer_intermediate_messages: bool = False,
) -> AsyncGenerator[MessageChain | None, None]:
    """Live Mode 的 Agent 运行器，支持流式 TTS

    Args:
        agent_runner: Agent 运行器
        tts_provider: TTS Provider 实例
        max_step: 最大步数
        show_tool_use: 是否显示工具使用
        show_tool_call_result: 是否显示工具返回结果
        show_reasoning: 是否显示推理过程

    Yields:
        MessageChain: 包含文本或音频数据的消息链
    """
    # 如果没有 TTS Provider，直接发送文本
    if not tts_provider:
        async with aclosing(
            run_agent(
                agent_runner,
                max_step=max_step,
                show_tool_use=show_tool_use,
                show_tool_call_result=show_tool_call_result,
                stream_to_general=False,
                show_reasoning=show_reasoning,
                buffer_intermediate_messages=buffer_intermediate_messages,
            )
        ) as chains:
            async for chain in chains:
                yield chain
        return

    support_stream = tts_provider.support_stream()
    if support_stream:
        logger.info("[Live Agent] 使用流式 TTS（原生支持 get_audio_stream）")
    else:
        logger.info(
            f"[Live Agent] 使用 TTS（{tts_provider.meta().type} "
            "使用 get_audio，将按句子分块生成音频）"
        )

    # 统计数据初始化
    tts_start_time = time.time()
    tts_first_frame_time = 0.0
    first_chunk_received = False

    # 创建队列
    text_queue: asyncio.Queue[str | None] = asyncio.Queue()
    # audio_queue stored bytes or (text, bytes)
    audio_queue: asyncio.Queue[bytes | tuple[str, bytes] | None] = asyncio.Queue()

    # 1. 启动 Agent Feeder 任务：负责运行 Agent 并将文本分句喂给 text_queue
    feeder_task = asyncio.create_task(
        _run_agent_feeder(
            agent_runner,
            text_queue,
            max_step,
            show_tool_use,
            show_tool_call_result,
            show_reasoning,
            buffer_intermediate_messages,
        )
    )

    # 2. 启动 TTS 任务：负责从 text_queue 读取文本并生成音频到 audio_queue
    if support_stream:
        tts_task = asyncio.create_task(
            _safe_tts_stream_wrapper(tts_provider, text_queue, audio_queue)
        )
    else:
        tts_task = asyncio.create_task(
            _simulated_stream_tts(
                tts_provider,
                text_queue,
                audio_queue,
            )
        )

    # 3. 主循环：从 audio_queue 读取音频并 yield
    try:
        while True:
            queue_item = await audio_queue.get()

            if queue_item is None:
                break

            text = None
            if isinstance(queue_item, tuple):
                text, audio_data = queue_item
            else:
                audio_data = queue_item

            if not first_chunk_received:
                # 记录首帧延迟（从开始处理到收到第一个音频块）
                tts_first_frame_time = time.time() - tts_start_time
                first_chunk_received = True

            # 将音频数据封装为 MessageChain
            import base64

            audio_b64 = base64.b64encode(audio_data).decode("utf-8")
            comps: list[BaseMessageComponent] = [Plain(audio_b64)]
            if text:
                comps.append(Json(data={"text": text}))
            chain = MessageChain(chain=comps, type="audio_chunk")
            yield chain

    except Exception as e:
        logger.error(f"[Live Agent] 运行时发生错误: {e}", exc_info=True)
    finally:
        # 清理任务
        if not feeder_task.done():
            feeder_task.cancel()
        if not tts_task.done():
            tts_task.cancel()

        await asyncio.gather(feeder_task, tts_task, return_exceptions=True)

    tts_end_time = time.time()

    # 发送 TTS 统计信息
    try:
        astr_event = agent_runner.run_context.context.event
        if astr_event.get_platform_name() == "webchat":
            tts_duration = tts_end_time - tts_start_time
            await astr_event.send(
                MessageChain(
                    type="tts_stats",
                    chain=[
                        Json(
                            data={
                                "tts_total_time": tts_duration,
                                "tts_first_frame_time": tts_first_frame_time,
                                "tts": tts_provider.meta().type,
                                "chat_model": agent_runner.provider.get_model(),
                            }
                        )
                    ],
                )
            )
    except Exception as e:
        logger.error(f"发送 TTS 统计信息失败: {e}")


async def _run_agent_feeder(
    agent_runner: AgentRunner,
    text_queue: asyncio.Queue,
    max_step: int,
    show_tool_use: bool,
    show_tool_call_result: bool,
    show_reasoning: bool,
    buffer_intermediate_messages: bool,
) -> None:
    """运行 Agent 并将文本输出分句放入队列"""
    buffer = ""
    try:
        async with aclosing(
            run_agent(
                agent_runner,
                max_step=max_step,
                show_tool_use=show_tool_use,
                show_tool_call_result=show_tool_call_result,
                stream_to_general=False,
                show_reasoning=show_reasoning,
                buffer_intermediate_messages=buffer_intermediate_messages,
            )
        ) as chains:
            async for chain in chains:
                if chain is None:
                    continue

                # 提取文本
                text = chain.get_plain_text()
                if text:
                    buffer += text

                    # 分句逻辑：匹配标点符号
                    # r"([.。!！?？\n]+)" 会保留分隔符
                    parts = re.split(r"([.。!！?？\n]+)", buffer)

                    if len(parts) > 1:
                        # 处理完整的句子
                        # range step 2 因为 split 后是 [text, delim, text, delim, ...]
                        temp_buffer = ""
                        for i in range(0, len(parts) - 1, 2):
                            sentence = parts[i]
                            delim = parts[i + 1]
                            full_sentence = sentence + delim
                            temp_buffer += full_sentence

                            if len(temp_buffer) >= 10:
                                if temp_buffer.strip():
                                    logger.info(f"[Live Agent Feeder] 分句: {temp_buffer}")
                                    await text_queue.put(temp_buffer)
                                temp_buffer = ""

                        # 更新 buffer 为剩余部分
                        buffer = temp_buffer + parts[-1]

        # 处理剩余 buffer
        if buffer.strip():
            await text_queue.put(buffer)

    except Exception as e:
        logger.error(f"[Live Agent Feeder] Error: {e}", exc_info=True)
    finally:
        # 发送结束信号
        await text_queue.put(None)


async def _safe_tts_stream_wrapper(
    tts_provider: TTSProvider,
    text_queue: asyncio.Queue[str | None],
    audio_queue: "asyncio.Queue[bytes | tuple[str, bytes] | None]",
) -> None:
    """包装原生流式 TTS 确保异常处理和队列关闭"""
    try:
        await tts_provider.get_audio_stream(text_queue, audio_queue)
    except Exception as e:
        logger.error(f"[Live TTS Stream] Error: {e}", exc_info=True)
    finally:
        await audio_queue.put(None)


async def _simulated_stream_tts(
    tts_provider: TTSProvider,
    text_queue: asyncio.Queue[str | None],
    audio_queue: "asyncio.Queue[bytes | tuple[str, bytes] | None]",
) -> None:
    """模拟流式 TTS 分句生成音频.

    Args:
        tts_provider: Provider used to synthesize audio files.
        text_queue: Text chunks to synthesize. ``None`` ends the worker.
        audio_queue: Synthesized audio bytes output queue.
    """

    try:
        while True:
            text = await text_queue.get()
            if text is None:
                break

            try:
                audio_path = await tts_provider.get_audio(text)

                if audio_path:
                    with open(audio_path, "rb") as f:
                        audio_data = f.read()
                    await audio_queue.put((text, audio_data))
            except Exception as e:
                logger.error(
                    f"[Live TTS Simulated] Error processing text '{text[:20]}...': {e}"
                )
                # 继续处理下一句

    except Exception as e:
        logger.error(f"[Live TTS Simulated] Critical Error: {e}", exc_info=True)
    finally:
        await audio_queue.put(None)
