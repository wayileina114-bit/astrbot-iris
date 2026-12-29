import asyncio
import copy
import inspect
import json
import random
import re
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from contextvars import ContextVar
from typing import Any, Literal

import httpx
from openai import (
    AsyncAzureOpenAI,
    AsyncOpenAI,
    ContentFilterFinishReasonError,
    LengthFinishReasonError,
)
from openai._exceptions import NotFoundError
from openai.lib.streaming.chat._completions import ChatCompletionStreamState
from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
from openai.types.completion_usage import CompletionUsage

import astrbot.core.message.components as Comp
from astrbot import logger
from astrbot.api.provider import Provider
from astrbot.core.agent.message import (
    AudioURLPart,
    ContentPart,
    ImageURLPart,
    Message,
    TextPart,
    is_checkpoint_message,
)
from astrbot.core.agent.tool import ToolSet
from astrbot.core.companion.prompt_cache import (
    canonicalize_tool_schemas,
    compute_wire_prefix_fingerprint,
    extract_cache_usage,
)
from astrbot.core.exceptions import EmptyModelOutputError, ProviderContentBlockedError
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.provider.entities import LLMResponse, TokenUsage, ToolCallsResult
from astrbot.core.provider.modalities import temporal_frame_group
from astrbot.core.reply_envelope import has_reply_envelope_prefix
from astrbot.core.utils.config_number import coerce_int_config
from astrbot.core.utils.media_utils import (
    describe_media_ref,
    resolve_media_ref_to_base64_data,
)
from astrbot.core.utils.network_utils import create_proxy_client
from astrbot.core.utils.string_utils import normalize_and_dedupe_strings
from astrbot.core.utils.turn_timing import current_turn_timing, get_turn_timing

from ..headers import build_conversation_headers
from ..register import register_provider_adapter
from .agy_cli_session import (
    AgyCliSessionManager,
    extract_agy_request_meta,
    is_agy_cli_model,
    strip_local_message_flags,
)
from .request_retry import (
    REQUEST_RETRY_ATTEMPTS,
    is_rate_limit_error,
    retry_provider_request,
    wait_for_provider_retry,
)

chat_completion_timing: ContextVar[dict[str, float] | None] = ContextVar(
    "chat_completion_timing", default=None
)

_REASONING_TAG_RE = re.compile(r"<(think|thinking)>(.*?)</\1>", re.DOTALL)
_TRAILING_REASONING_CLOSE_RE = re.compile(r"</(?:think|thinking)>\s*$")
_PRIMITIVE_COPY_TYPES = (str, int, float, bool)


def _cow_copy_value(value: Any) -> Any:
    if value is None or type(value) in _PRIMITIVE_COPY_TYPES:
        return value
    return copy.deepcopy(value)


def _cow_detach_contexts(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy-on-Write detach message dicts without deep-copying nested multimodal payloads."""
    detached: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            detached.append(msg)
            continue
        copy_msg = dict(msg)
        content = copy_msg.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict)
            and ("_no_save" in part or "_cache_boundary" in part)
            for part in content
        ):
            copy_msg["content"] = [
                dict(part)
                if isinstance(part, dict)
                and ("_no_save" in part or "_cache_boundary" in part)
                else part
                for part in content
            ]
        detached.append(copy_msg)
    return detached


def _callable_accepts_param(fn: Any, param_name: str) -> bool:
    sig = inspect.signature(fn)
    return param_name in sig.parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in sig.parameters.values()
    )


class _FirstByteStream(httpx.AsyncByteStream):
    """Pass-through stream that timestamps the first yielded byte chunk once."""

    __slots__ = ("_inner", "_timing", "_seen")

    def __init__(self, inner: httpx.AsyncByteStream, timing: Any) -> None:
        self._inner = inner
        self._timing = timing
        self._seen = False

    async def __aiter__(self):
        async for chunk in self._inner:
            if not self._seen and chunk:
                self._seen = True
                try:
                    self._timing.mark_if_absent("t_first_byte")
                except Exception:
                    pass
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


def _attach_httpx_timing_hooks(client: Any, *, has_proxy: bool) -> Any:
    """Attach bounded, read-only httpx/httpcore transport milestones when active.

    Zero allocations and a single ContextVar check when turn timing is inactive.
    Never logs URLs, headers, credentials, bodies, or raw error text.
    """
    if not isinstance(client, httpx.AsyncClient):
        return client
    hooks = client.event_hooks
    req_hooks = list(hooks.get("request") or ())
    resp_hooks = list(hooks.get("response") or ())

    async def _on_request(request: httpx.Request) -> None:
        attempt = chat_completion_timing.get()
        if attempt is None:
            return
        obs_timing = current_turn_timing.get()
        if obs_timing is None or not obs_timing.enabled:
            return
        try:
            # HTTP retries within this adapter call supersede earlier headers.
            attempt.pop("ttfb_ms", None)
            attempt.pop("request_sent_ms", None)
            if attempt.get("_http_request_started"):
                reset_attempt = getattr(obs_timing, "reset_transport_attempt", None)
                if callable(reset_attempt):
                    reset_attempt()
            attempt["_http_request_started"] = True
            obs_timing.record_transport_meta(has_proxy=bool(has_proxy))
            pool_begin_ns = obs_timing.mark_if_absent("t_pool_begin")
            if pool_begin_ns is None:
                return
            state = {
                "pool_begin_ns": pool_begin_ns,
                "pool_begin_perf_ns": time.perf_counter_ns(),
                "pool_ready_ns": None,
                "connect_begin_perf_ns": None,
                "tls_begin_perf_ns": None,
                "req_send_begin_perf_ns": None,
                "req_sent_ns": None,
                "headers_wait_perf_ns": None,
                "saw_connect": False,
            }
            existing_trace = request.extensions.get("trace")

            async def _trace(name: str, info: dict[str, Any]) -> None:
                try:
                    if not obs_timing.enabled:
                        return
                    now_ns = obs_timing.now_ns()
                    perf_ns = time.perf_counter_ns()
                    if name == "connection.connect_tcp.started":
                        state["saw_connect"] = True
                        if state["pool_ready_ns"] is None:
                            state["pool_ready_ns"] = now_ns
                            obs_timing.mark_if_absent("t_pool_ready", at_ns=now_ns)
                            obs_timing.record_transport_meta(
                                pool_wait_ms=(perf_ns - state["pool_begin_perf_ns"])
                                / 1e6
                            )
                        state["connect_begin_perf_ns"] = perf_ns
                        obs_timing.mark_if_absent("t_connect_begin", at_ns=now_ns)
                    elif name == "connection.connect_tcp.complete":
                        obs_timing.mark_if_absent("t_connect_end", at_ns=now_ns)
                        if state["connect_begin_perf_ns"] is not None:
                            obs_timing.record_transport(
                                connect_ms=(perf_ns - state["connect_begin_perf_ns"])
                                / 1e6
                            )
                        obs_timing.record_transport_meta(connection_reused=False)
                    elif name == "connection.start_tls.started":
                        state["tls_begin_perf_ns"] = perf_ns
                        obs_timing.mark_if_absent("t_tls_begin", at_ns=now_ns)
                    elif name == "connection.start_tls.complete":
                        obs_timing.mark_if_absent("t_tls_end", at_ns=now_ns)
                        if state["tls_begin_perf_ns"] is not None:
                            obs_timing.record_transport_meta(
                                tls_ms=(perf_ns - state["tls_begin_perf_ns"]) / 1e6
                            )
                    elif name in (
                        "http11.send_request_headers.started",
                        "http2.send_request_headers.started",
                    ):
                        proto = "h2" if name.startswith("http2.") else "http/1.1"
                        obs_timing.record_transport_meta(http_proto=proto)
                        if state["pool_ready_ns"] is None:
                            state["pool_ready_ns"] = now_ns
                            obs_timing.mark_if_absent("t_pool_ready", at_ns=now_ns)
                            obs_timing.record_transport_meta(
                                pool_wait_ms=(perf_ns - state["pool_begin_perf_ns"])
                                / 1e6,
                                connection_reused=not state["saw_connect"],
                            )
                        if state["req_send_begin_perf_ns"] is None:
                            state["req_send_begin_perf_ns"] = perf_ns
                    elif name in (
                        "http11.send_request_body.complete",
                        "http2.send_request_body.complete",
                    ):
                        state["req_sent_ns"] = now_ns
                        obs_timing.mark_if_absent("t_request_sent", at_ns=now_ns)
                        if (started := attempt.get("transport_started")) is not None:
                            attempt["request_sent_ms"] = (
                                time.monotonic() - started
                            ) * 1000
                        if state["req_send_begin_perf_ns"] is not None:
                            obs_timing.record_transport_meta(
                                request_send_ms=(
                                    perf_ns - state["req_send_begin_perf_ns"]
                                )
                                / 1e6
                            )
                    elif name in (
                        "http11.receive_response_headers.started",
                        "http2.receive_response_headers.started",
                    ):
                        if state["req_sent_ns"] is None:
                            state["req_sent_ns"] = now_ns
                            obs_timing.mark_if_absent("t_request_sent", at_ns=now_ns)
                        state["headers_wait_perf_ns"] = perf_ns
                    elif name in (
                        "http11.receive_response_headers.complete",
                        "http2.receive_response_headers.complete",
                    ):
                        obs_timing.mark_if_absent("t_headers", at_ns=now_ns)
                        if state["headers_wait_perf_ns"] is not None:
                            obs_timing.record_transport_meta(
                                headers_wait_ms=(perf_ns - state["headers_wait_perf_ns"])
                                / 1e6,
                                overwrite=True,
                            )
                        if (started := attempt.get("transport_started")) is not None:
                            attempt["ttfb_ms"] = (time.monotonic() - started) * 1000
                except Exception:
                    pass
                if callable(existing_trace):
                    await existing_trace(name, info)

            request.extensions["trace"] = _trace
        except Exception:
            pass

    async def _on_response(response: httpx.Response) -> None:
        attempt = chat_completion_timing.get()
        if attempt is None:
            return
        obs_timing = current_turn_timing.get()
        if obs_timing is None or not obs_timing.enabled:
            return
        try:
            now_ns = obs_timing.now_ns()
            obs_timing.mark_if_absent("t_headers", at_ns=now_ns)
            if (started := attempt.get("transport_started")) is not None:
                attempt.setdefault("ttfb_ms", (time.monotonic() - started) * 1000)
            if (
                obs_timing.get_milestone_ns("t_first_byte") is None
                and isinstance(response.stream, httpx.AsyncByteStream)
            ):
                response.stream = _FirstByteStream(response.stream, obs_timing)
        except Exception:
            pass

    req_hooks.append(_on_request)
    resp_hooks.append(_on_response)
    client.event_hooks = {"request": req_hooks, "response": resp_hooks}
    return client


@register_provider_adapter(
    "openai_chat_completion",
    "OpenAI API Chat Completion 提供商适配器",
)
class ProviderOpenAIOfficial(Provider):
    _ERROR_TEXT_CANDIDATE_MAX_CHARS = 4096
    _AGY_REGION_ERROR = "User location is not supported for the API use."
    _AGY_TERMINATION = "Agent execution terminated due to error."
    _AGY_REGION_DETAIL = f"FAILED_PRECONDITION (code 400): {_AGY_REGION_ERROR}"
    # Normalized like _agy_failure_response renders it. The full sentence keeps
    # streaming prefixes held back until the diagnostic is resolved.
    _AGY_ACCOUNT_DISABLED = (
        "This service has been disabled in this account for violation of "
        "Terms of Service. Please submit an appeal to continue using this "
        "product."
    )
    _AGY_POLICY_PREFIX = (
        "The prompt could not be submitted. The prompt contains sensitive "
        "words that violate Google's [Generative AI Prohibited Use policy]"
        "(https://policies.google.com/terms/generative-ai/use-policy)"
    )
    _AGY_ERROR_TEXT = {
        _AGY_REGION_ERROR: "provider_region_unsupported",
        _AGY_REGION_DETAIL: "provider_region_unsupported",
        f"{_AGY_TERMINATION} {_AGY_REGION_DETAIL}": "provider_region_unsupported",
        _AGY_TERMINATION: "agy_agent_error",
        _AGY_ACCOUNT_DISABLED: "agy_agent_error",
    }
    _AGY_POLICY_HEADERS = (
        _AGY_POLICY_PREFIX,
        f"{_AGY_TERMINATION} {_AGY_POLICY_PREFIX}",
    )

    @classmethod
    def _agy_diagnostic_pending(cls, text: str) -> bool:
        """Whether a partial stream could still become a known AGY diagnostic.

        Args:
            text: Normalized text accumulated so far from the stream.

        Returns:
            True while the text is still a prefix of a recognized diagnostic,
            so it must be held back instead of released as public reply.
        """
        if not text:
            return True
        # A chunk boundary can leave trailing whitespace the keys never carry.
        text = text.strip()
        if not text:
            return True
        return any(value.startswith(text) for value in cls._AGY_ERROR_TEXT) or any(
            header.startswith(text) or text.startswith(f"{header}.")
            for header in cls._AGY_POLICY_HEADERS
        )

    @classmethod
    def _agy_failure_response(cls, *, rendered="", error=None, usage=None):
        """Map only recognized AGY transport diagnostics to a public-safe error.

        Args:
            rendered: Complete standalone upstream diagnostic, if sent as text.
            error: Structured SDK exception from the AGY request, if raised.
            usage: Provider-reported usage for an in-band diagnostic.

        Returns:
            A terminal provider response, or None if no diagnostic was recognized.
        """
        if error is not None:
            if not any(
                cls._AGY_REGION_ERROR.lower() in candidate.lower()
                for candidate in cls._extract_error_text_candidates(error)
            ):
                return None
            reason = "provider_region_unsupported"
            usage = getattr(error, "usage", None)
        else:
            rendered = " ".join(rendered.replace("⚠", " ").split())
            reason = cls._AGY_ERROR_TEXT.get(rendered)
            if reason is None:
                # The appeal link after the sentence may change over time.
                for candidate, candidate_reason in cls._AGY_ERROR_TEXT.items():
                    if rendered.startswith(candidate):
                        reason = candidate_reason
                        break
            if any(
                rendered.startswith(f"{header}.") for header in cls._AGY_POLICY_HEADERS
            ):
                reason = "content_blocked"
            if reason is None:
                return None
        message = {
            "provider_region_unsupported": "当前模型服务不支持此请求来源地区，回复未能完成。",
            "content_blocked": "服务方拒绝了这次生成，回复未能完成。",
            "agy_agent_error": "模型服务中止了本次生成，回复未能完成。",
        }[reason]
        logger.warning("AGY provider terminated the request (%s).", reason)
        return LLMResponse(
            role="err",
            completion_text=message,
            finish_reason=reason,
            usage=usage,
        )

    @classmethod
    def _truncate_error_text_candidate(cls, text: str) -> str:
        if len(text) <= cls._ERROR_TEXT_CANDIDATE_MAX_CHARS:
            return text
        return text[: cls._ERROR_TEXT_CANDIDATE_MAX_CHARS]

    @staticmethod
    def _safe_json_dump(value: Any) -> str | None:
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            return None

    def _get_image_moderation_error_patterns(self) -> list[str]:
        """Return configured moderation patterns (case-insensitive substring match, not regex)."""
        configured = getattr(self, "provider_config", {}).get(
            "image_moderation_error_patterns", []
        )
        patterns: list[str] = []
        if isinstance(configured, str):
            configured = [configured]
        if isinstance(configured, list):
            for pattern in configured:
                if not isinstance(pattern, str):
                    continue
                pattern = pattern.strip()
                if pattern:
                    patterns.append(pattern)
        return patterns

    @staticmethod
    def _extract_error_text_candidates(error: Exception) -> list[str]:
        candidates: list[str] = []

        def _append_candidate(candidate: Any):
            if candidate is None:
                return
            text = str(candidate).strip()
            if not text:
                return
            candidates.append(
                ProviderOpenAIOfficial._truncate_error_text_candidate(text)
            )

        _append_candidate(str(error))

        body = getattr(error, "body", None)
        if isinstance(body, dict):
            err_obj = body.get("error")
            body_text = ProviderOpenAIOfficial._safe_json_dump(
                {"error": err_obj} if isinstance(err_obj, dict) else body
            )
            _append_candidate(body_text)
            if isinstance(err_obj, dict):
                for field in ("message", "type", "code", "param"):
                    value = err_obj.get(field)
                    if value is not None:
                        _append_candidate(value)
        elif isinstance(body, str):
            _append_candidate(body)

        response = getattr(error, "response", None)
        if response is not None:
            response_text = getattr(response, "text", None)
            if isinstance(response_text, str):
                _append_candidate(response_text)

        return normalize_and_dedupe_strings(candidates)

    def _is_content_moderated_upload_error(self, error: Exception) -> bool:
        patterns = [
            pattern.lower() for pattern in self._get_image_moderation_error_patterns()
        ]
        if not patterns:
            return False
        candidates = [
            candidate.lower()
            for candidate in self._extract_error_text_candidates(error)
        ]
        for pattern in patterns:
            if any(pattern in candidate for candidate in candidates):
                return True
        return False

    @staticmethod
    def _context_contains_image(contexts: list[dict]) -> bool:
        for context in contexts:
            content = context.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if isinstance(item, dict) and item.get("type") in {
                    "image_url",
                    "audio_url",
                }:
                    return True
        return False

    async def _image_ref_to_data_url(
        self,
        image_ref: str,
        *,
        mode: Literal["safe", "strict"] = "safe",
    ) -> str | None:
        image_data = await resolve_media_ref_to_base64_data(
            image_ref,
            media_type="image",
            strict=mode == "strict",
        )
        return image_data.to_data_url() if image_data else None

    async def _resolve_image_part(
        self,
        image_url: str,
        *,
        image_detail: str | None = None,
    ) -> dict | None:
        image_data = await self._image_ref_to_data_url(image_url, mode="safe")
        if not image_data:
            logger.warning("图片预处理结果为空，将忽略。")
            return None
        image_payload = {"url": image_data}

        if image_detail:
            image_payload["detail"] = image_detail
        return {
            "type": "image_url",
            "image_url": image_payload,
        }

    def _extract_image_part_info(self, part: dict) -> tuple[str | None, str | None]:
        if not isinstance(part, dict) or part.get("type") != "image_url":
            return None, None

        image_url_data = part.get("image_url")
        if not isinstance(image_url_data, dict):
            logger.warning("图片内容块格式无效，将保留原始内容。")
            return None, None

        url = image_url_data.get("url")
        if not isinstance(url, str) or not url:
            logger.warning("图片内容块缺少有效 URL，将保留原始内容。")
            return None, None

        image_detail = image_url_data.get("detail")
        if not isinstance(image_detail, str):
            image_detail = None
        return url, image_detail

    def _extract_audio_part_info(self, part: dict) -> str | None:
        if not isinstance(part, dict) or part.get("type") != "audio_url":
            return None

        audio_url_data = part.get("audio_url")
        if not isinstance(audio_url_data, dict):
            logger.warning("音频内容块格式无效，将保留原始内容。")
            return None

        url = audio_url_data.get("url")
        if not isinstance(url, str) or not url:
            logger.warning("音频内容块缺少有效路径，将保留原始内容。")
            return None

        return url

    async def _resolve_audio_part(self, audio_ref: str) -> dict | None:
        try:
            audio_data = await resolve_media_ref_to_base64_data(
                audio_ref,
                media_type="audio",
                strict=True,
            )
        except Exception as exc:
            logger.warning("音频预处理失败，将忽略。错误: %s", exc)
            return None

        if not audio_data or not audio_data.format:
            logger.warning("音频预处理结果为空，将忽略。")
            return None

        return {
            "type": "input_audio",
            "input_audio": {
                "data": audio_data.base64_data,
                "format": audio_data.format,
            },
        }

    async def _transform_content_part(
        self,
        part: dict,
        *,
        inline_images: dict[tuple[str, str | None], dict] | None = None,
    ) -> dict:
        if not isinstance(part, dict):
            return part

        if part.get("type") == "image_url":
            url, image_detail = self._extract_image_part_info(part)
            if not url:
                return part

            key = (url, image_detail) if url.startswith("data:") else None
            if key is not None and inline_images is not None and key in inline_images:
                cached = inline_images[key]
                return {**cached, "image_url": cached["image_url"].copy()}

            try:
                resolved_part = await self._resolve_image_part(
                    url, image_detail=image_detail
                )
            except Exception as exc:
                reference = describe_media_ref(url)
                logger.warning(
                    "Image preparation failed for %s (%s): %s; keeping the original reference.",
                    reference,
                    type(exc).__name__,
                    str(exc).replace(url, reference)[:256],
                )
                return part

            if (
                resolved_part is not None
                and key is not None
                and inline_images is not None
            ):
                inline_images[key] = resolved_part
            return resolved_part or part

        if part.get("type") == "audio_url":
            audio_ref = self._extract_audio_part_info(part)
            if not audio_ref:
                return part
            resolved_part = await self._resolve_audio_part(audio_ref)
            return resolved_part or part

        return part

    async def _materialize_message_image_parts(self, message: dict) -> dict:
        """Resolve media and reference repeated inline images within one user turn.

        Args:
            message: Original message, which remains unchanged.

        Returns:
            A new message retaining each image source position and its text.
        """
        content = message.get("content")
        if not isinstance(content, list):
            return {**message}

        new_content = []
        images = {}
        # Identical inline frames still occupy every timeline slot.
        inline_images = {}
        image_count = frame_end = 0
        for offset, part in enumerate(content):
            if offset >= frame_end and (group := temporal_frame_group(content, offset)):
                frame_end, _ = group
            resolved = await self._transform_content_part(
                part, inline_images=inline_images
            )
            if isinstance(resolved, dict) and resolved.get("type") == "image_url":
                reference = resolved.get("image_url")
                if isinstance(reference, dict):
                    url = reference.get("url", "")
                    if (
                        message.get("role") == "user"
                        and isinstance(url, str)
                        and url.startswith("data:image/")
                    ):
                        key = (url, reference.get("detail"))
                        if key in images and offset >= frame_end:
                            resolved = {
                                "type": "text",
                                "text": (
                                    f"【此处图片内容与本条输入直接附带的第 {images[key]} 张图片相同；"
                                    "来源归属仍以此处的消息说明为准。】"
                                ),
                                **{
                                    field: resolved[field]
                                    for field in ("_no_save", "cache_control")
                                    if field in resolved
                                },
                            }
                        else:
                            images.setdefault(key, image_count + 1)
                if resolved.get("type") == "image_url":
                    image_count += 1
            new_content.append(resolved)
        return {**message, "content": new_content}

    async def _materialize_context_image_parts(
        self, context_query: list[dict]
    ) -> list[dict]:
        """Overlap bounded media I/O while preserving the original message order.

        Args:
            context_query: Source messages, which remain unchanged.

        Returns:
            Materialized messages with the same content and ordering as serial I/O.
        """
        result = [None] * len(context_query)
        media_indices = []
        for index, message in enumerate(context_query):
            if self._context_contains_image([message]):
                media_indices.append(index)
            else:
                result[index] = message.copy()
                if isinstance(content := message.get("content"), list):
                    result[index]["content"] = content.copy()
        for start in range(0, len(media_indices), 4):
            batch = media_indices[start : start + 4]
            tasks = [
                asyncio.create_task(
                    self._materialize_message_image_parts(context_query[index])
                )
                for index in batch
            ]
            try:
                resolved = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            for index, message in zip(batch, resolved):
                result[index] = message
        return result

    def _create_http_client(self, provider_config: dict) -> httpx.AsyncClient:
        """创建带代理的 HTTP 客户端"""
        proxy = provider_config.get("proxy", "")
        httpx_module: Any = httpx
        try:
            from openai import _base_client as openai_base_client

            httpx_module = getattr(openai_base_client, "httpx", httpx)
        except ImportError:
            pass
        import sys
        from urllib.parse import urlsplit

        # Local HTTP bridges on Windows can reset idle sockets on keep-alive
        # expiry. Finish the current body/stream normally, then release the
        # socket. Do not touch remote pools, proxies or explicit overrides.
        if sys.platform == "win32" and not proxy:
            url = urlsplit(provider_config.get("api_base") or "")
            headers = getattr(self, "custom_headers", None) or {}
            if (
                url.scheme == "http"
                and url.hostname in {"127.0.0.1", "::1", "localhost"}
                and not any(str(key).lower() == "connection" for key in headers)
            ):
                client = create_proxy_client(
                    "OpenAI",
                    proxy,
                    headers={"Connection": "close"},
                    httpx_module=httpx_module,
                )
                return _attach_httpx_timing_hooks(client, has_proxy=bool(proxy))
        client = create_proxy_client("OpenAI", proxy, httpx_module=httpx_module)
        return _attach_httpx_timing_hooks(client, has_proxy=bool(proxy))

    def __init__(self, provider_config, provider_settings) -> None:
        super().__init__(provider_config, provider_settings)
        self.model_metadata: dict[str, dict] = {}
        self.chosen_api_key = None
        self.api_keys: list = super().get_keys()
        self.chosen_api_key = self.api_keys[0] if len(self.api_keys) > 0 else None
        self.timeout = provider_config.get("timeout", 120)
        self.custom_headers = self.request_headers
        if isinstance(self.timeout, str):
            self.timeout = int(self.timeout)

        if "api_version" in provider_config:
            # Using Azure OpenAI API
            self.client = AsyncAzureOpenAI(
                api_key=self.chosen_api_key,
                api_version=provider_config.get("api_version", None),
                default_headers=self.custom_headers,
                base_url=provider_config.get("api_base") or None,
                timeout=self.timeout,
                # Retry is handled by retry_provider_request(); disable the
                # SDK built-in retry to avoid stacking request attempts.
                max_retries=0,
                http_client=self._create_http_client(provider_config),
            )
        else:
            # Using OpenAI Official API
            self.client = AsyncOpenAI(
                api_key=self.chosen_api_key,
                base_url=provider_config.get("api_base") or None,
                default_headers=self.custom_headers,
                timeout=self.timeout,
                # Retry is handled by retry_provider_request(); disable the
                # SDK built-in retry to avoid stacking request attempts.
                max_retries=0,
                http_client=self._create_http_client(provider_config),
            )

        self.default_params = inspect.signature(
            self.client.chat.completions.create,
        ).parameters.keys()

        model = provider_config.get("model", "unknown")
        self.set_model(model)

        self.reasoning_key = "reasoning_content"
        self._agy_session_manager = AgyCliSessionManager()
        self._cached_query_sig: tuple[Any, bool] = (
            getattr(self._query, "__func__", self._query),
            _callable_accepts_param(self._query, "request_api_key"),
        )
        self._cached_query_stream_sig: tuple[Any, bool] = (
            getattr(self._query_stream, "__func__", self._query_stream),
            _callable_accepts_param(self._query_stream, "request_api_key"),
        )
        self._last_wire_prefix_hashes: dict[str, str] = {}

    def _accepts_request_api_key(self, fn: Any, cache_attr: str) -> bool:
        target = getattr(fn, "__func__", fn)
        cached = getattr(self, cache_attr, None)
        if cached is not None and cached[0] is target:
            return cached[1]
        accepts = _callable_accepts_param(fn, "request_api_key")
        setattr(self, cache_attr, (target, accepts))
        return accepts

    def _canonical_openai_tools(
        self, tools: Any, *, omit_empty_param_field: bool
    ) -> list[dict[str, Any]]:
        if isinstance(tools, ToolSet):
            return tools.openai_schema(
                omit_empty_parameter_field=omit_empty_param_field,
                strip_local_flags=True,
            )
        tool_list = tools.get_func_desc_openai_style(
            omit_empty_parameter_field=omit_empty_param_field,
        )
        if not tool_list:
            return []

        return canonicalize_tool_schemas(
            ToolSet._strip_local_flags_canonical(tool) for tool in tool_list
        )

    def _record_wire_prefix_telemetry(
        self,
        payloads: dict[str, Any],
        conversation_id: str | None,
        obs_timing: Any,
    ) -> None:
        if obs_timing is None or not getattr(obs_timing, "enabled", False):
            return
        try:
            wire_hash, wire_chars = compute_wire_prefix_fingerprint(payloads)
            key = str(conversation_id).strip() if conversation_id is not None else ""
            drift = False
            baseline = True
            if key:
                history = getattr(self, "_last_wire_prefix_hashes", None)
                if history is None:
                    history = {}
                    self._last_wire_prefix_hashes = history
                prev_hash = history.get(key)
                baseline = prev_hash is None
                drift = prev_hash is not None and prev_hash != wire_hash
                if len(history) >= 128 and key not in history:
                    history.pop(next(iter(history)))
                history[key] = wire_hash
            obs_timing.record_transport_meta(
                wire_prefix_hash=wire_hash,
                wire_prefix_chars=wire_chars,
                prefix_hash_drift=drift,
                wire_prefix_baseline=baseline,
                overwrite=True,
            )
        except Exception:
            pass

    @staticmethod
    def _record_cache_usage_telemetry(obs_timing: Any, raw_usage: Any) -> None:
        """Record sanitized prompt-cache token counts on TurnTiming without content."""
        if raw_usage is None or obs_timing is None or not getattr(obs_timing, "enabled", False):
            return
        try:
            values = (
                raw_usage
                if isinstance(raw_usage, dict)
                else raw_usage.model_dump()
                if callable(getattr(raw_usage, "model_dump", None))
                else None
            )
            if not isinstance(values, dict):
                return
            normalized = extract_cache_usage(values)
            cached = normalized["cached_tokens"]
            prompt_tokens = normalized["prompt_tokens"]
            if not prompt_tokens:
                miss_tokens = values.get("prompt_cache_miss_tokens")
                if (
                    isinstance(miss_tokens, int)
                    and not isinstance(miss_tokens, bool)
                    and miss_tokens >= 0
                ):
                    prompt_tokens = cached + miss_tokens
            meta: dict[str, Any] = {}
            if prompt_tokens > 0:
                meta["prompt_tokens"] = prompt_tokens
            cache_hit = normalized["prefix_cache_hit"]
            if cache_hit is not None:
                meta["prefix_cache_hit"] = cache_hit
                meta["cached_tokens"] = cached
            if meta:
                obs_timing.record_transport_meta(overwrite=True, **meta)
        except Exception:
            pass

    @staticmethod
    def _reset_obs_transport_attempt(obs_timing: Any) -> None:
        """Reset stale per-attempt transport marks when retrying on the same turn."""
        if obs_timing is None or not getattr(obs_timing, "enabled", False):
            return
        try:
            reset_attempt = getattr(obs_timing, "reset_transport_attempt", None)
            if callable(reset_attempt):
                reset_attempt()
        except Exception:
            pass

    def _client_for_key(self, key: str | None):
        """Select request-local SDK options while reusing the HTTP connection pool."""
        client = self.client
        if key is None or key == client.api_key:
            return client
        return client.with_options(api_key=key)

    def _get_agy_session_manager(self) -> AgyCliSessionManager:
        mgr = getattr(self, "_agy_session_manager", None)
        if mgr is None:
            mgr = AgyCliSessionManager()
            self._agy_session_manager = mgr
        return mgr

    def _ollama_disable_thinking_enabled(self) -> bool:
        value = self.provider_config.get("ollama_disable_thinking", False)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _apply_provider_specific_request_overrides(
        self,
        payloads: dict[str, Any],
        extra_body: dict[str, Any],
    ) -> None:
        provider = self.provider_config.get("provider")
        model = str(payloads.get("model", "")).lower()

        # NVIDIA's hosted MiniMax M3 endpoint can return empty choices when
        # max_tokens is omitted (#9206). Scope the compatibility default to
        # that model; other NVIDIA models have different token limits.
        if (
            provider == "nvidia"
            and model == "minimaxai/minimax-m3"
            and "max_tokens" not in payloads
            and "max_tokens" not in extra_body
        ):
            payloads["max_tokens"] = 8192

        if provider != "ollama":
            return
        if not self._ollama_disable_thinking_enabled():
            return

        # Ollama's OpenAI-compatible endpoint reliably maps reasoning_effort=none
        # to think=false, while direct think=false passthrough is not stable.
        extra_body.pop("reasoning", None)
        extra_body.pop("think", None)
        extra_body["reasoning_effort"] = "none"

    async def initialize(self) -> None:
        """Resolve unknown model capacity once before accepting chat requests.

        Explicit limits take precedence. Providers without a metadata endpoint
        retain the existing built-in or configured fallback behavior.
        """
        from astrbot.core.utils.llm_metadata import LLM_METADATAS

        if (
            not self.provider_config.get("model")
            or self.provider_config.get("max_context_tokens", 0) > 0
            or self.get_model() in LLM_METADATAS
        ):
            return
        try:
            await asyncio.wait_for(self.get_models(), timeout=5)
        except Exception as exc:
            logger.debug(
                "Model capacity discovery unavailable for %s (%s).",
                self.get_model(),
                type(exc).__name__,
            )

    async def get_models(self):
        try:
            models_str = []
            models = await retry_provider_request(
                "OpenAI",
                lambda: self.client.models.list(),
            )
            models = sorted(models.data, key=lambda x: x.id)
            for model in models:
                models_str.append(model.id)
                dump = getattr(model, "model_dump", None)
                if not callable(dump):
                    continue
                data = dump()
                limits = [
                    value
                    for field in (
                        "max_input_tokens",
                        "context_window",
                        "context_length",
                    )
                    if isinstance(value := data.get(field), int)
                    and not isinstance(value, bool)
                    and value > 0
                ]
                if not limits:
                    continue
                self.model_metadata[model.id] = {
                    field: copy.deepcopy(data[field])
                    for field in ("modalities", "tool_call", "reasoning")
                    if field in data
                }
                self.model_metadata[model.id]["limit"] = {"context": min(limits)}
                if (
                    model.id == self.get_model()
                    and self.provider_config.get("max_context_tokens", 0) <= 0
                ):
                    self.provider_config["max_context_tokens"] = min(limits)
            return models_str
        except NotFoundError as e:
            raise Exception(f"获取模型列表失败：{e}")

    _AUTHORITATIVE_V2_SILENT_ASSISTANT = "[companion:silent]"

    @staticmethod
    def _sanitize_assistant_messages(
        payloads: dict,
        *,
        preserve_silent_assistant: bool = False,
    ) -> None:
        """在请求发送前过滤/规范化空的 assistant 消息。

        严格 API（Moonshot、DeepSeek Reasoner 等）会在 assistant 消息同时缺少
        ``content`` 和 ``tool_calls`` 时返回 400。把 ``""`` / ``None`` / ``[]``
        都视作空内容：无 tool_calls 时整条过滤掉；有 tool_calls 时将 content
        设为 ``None`` 以符合 OpenAI 规范。就地修改 ``payloads["messages"]``。
        """
        messages = payloads.get("messages")
        if not isinstance(messages, list):
            return

        def _is_empty(content: Any) -> bool:
            return content is None or content == "" or content == []

        cleaned: list[Any] = []
        last_idx = len(messages) - 1
        for idx, msg in enumerate(messages):
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                cleaned.append(msg)
                continue

            content = msg.get("content")
            tool_calls = msg.get("tool_calls")
            reasoning_content = msg.get("reasoning_content")

            if _is_empty(content) and not tool_calls:
                if not reasoning_content:
                    # 三者全空，真正的垃圾消息，丢弃
                    logger.debug(
                        f"过滤第 {idx} 条空 assistant 消息 (无 content | tool_calls | reasoning_content)"
                    )
                    continue
                else:
                    # ⭐ 有 reasoning_content 但没有 content 和 tool_calls
                    # 不能丢（推理模型需要 reasoning 历史）
                    # 但 API 要求 content 或 tool_calls 至少有一个
                    # → 设空字符串占位，满足校验
                    msg["content"] = (
                        ProviderOpenAIOfficial._AUTHORITATIVE_V2_SILENT_ASSISTANT
                        if preserve_silent_assistant and idx < last_idx
                        else ""
                    )

            elif _is_empty(content) and tool_calls:
                msg["content"] = None  # 有 tool_calls，按 OpenAI 规范

            cleaned.append(msg)

        # Drop orphaned or duplicate tool messages whose assistant(tool_calls)
        # was removed by context truncation / compression.
        pending_tool_call_ids: set[str] = set()
        final: list = []
        removed_tool_messages = 0
        for msg in cleaned:
            if not isinstance(msg, dict):
                final.append(msg)
                pending_tool_call_ids = set()
                continue
            role = msg.get("role")
            if role == "assistant" and msg.get("tool_calls"):
                pending_tool_call_ids = {
                    tc["id"]
                    for tc in msg["tool_calls"]
                    if isinstance(tc, dict) and "id" in tc
                }
                final.append(msg)
            elif role == "tool":
                tool_call_id = msg.get("tool_call_id")
                if tool_call_id in pending_tool_call_ids:
                    final.append(msg)
                    pending_tool_call_ids.remove(tool_call_id)
                else:
                    removed_tool_messages += 1
            else:
                pending_tool_call_ids = set()
                final.append(msg)
        if removed_tool_messages:
            logger.debug(
                "Filtered %d orphaned or duplicate tool message(s)",
                removed_tool_messages,
            )

        # Repair assistant(tool_calls) messages whose tool responses are incomplete.
        # An interrupted tool run (``_ToolExecutionInterrupted``), a context
        # truncation or a restart in the middle of a tool loop can leave an
        # assistant message carrying ``tool_calls`` without the matching
        # ``role=tool`` messages. Strict providers (DeepSeek, Moonshot, ...)
        # then reject the whole history with 400:
        # "An assistant message with 'tool_calls' must be followed by tool
        #  messages responding to each 'tool_call_id'".
        repaired: list = []
        dropped_assistant = 0
        idx = 0
        total = len(final)
        while idx < total:
            msg = final[idx]
            if not isinstance(msg, dict) or not (
                msg.get("role") == "assistant" and msg.get("tool_calls")
            ):
                repaired.append(msg)
                idx += 1
                continue

            expected_ids = {
                tc.get("id")
                for tc in msg.get("tool_calls") or []
                if isinstance(tc, dict) and tc.get("id")
            }

            # Collect the consecutive tool messages that follow this assistant.
            block: list = []
            nxt = idx + 1
            while nxt < total:
                candidate = final[nxt]
                if isinstance(candidate, dict) and candidate.get("role") == "tool":
                    block.append(candidate)
                    nxt += 1
                    continue
                break

            answered_ids = {
                m.get("tool_call_id")
                for m in block
                if isinstance(m, dict) and m.get("tool_call_id")
            }

            if expected_ids and expected_ids.issubset(answered_ids):
                # Complete pair, keep as is.
                repaired.append(msg)
                repaired.extend(block)
                idx = nxt
                continue

            # If no tool response immediately follows, keep the assistant record.
            # The later tool message may belong to a different turn and has
            # already been removed as an orphan above.  Dropping the assistant
            # here would also erase a valid history entry before the next user
            # turn.
            if not block:
                repaired.append(msg)
                idx += 1
                continue

            # Incomplete: keep the textual part only and drop orphan tool_calls.
            dropped_assistant += 1
            content = msg.get("content")
            reasoning_content = msg.get("reasoning_content")
            if not _is_empty(content):
                repaired.append({"role": "assistant", "content": content})
            elif reasoning_content:
                # Keep reasoning history for reasoning models, content must exist.
                repaired.append(
                    {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": reasoning_content,
                    }
                )
            idx = nxt

        if dropped_assistant:
            logger.warning(
                "Repaired %d assistant message(s) with incomplete tool responses "
                "to avoid invalid tool_calls history",
                dropped_assistant,
            )
        final = repaired

        payloads["messages"] = final

    async def _query(
        self,
        payloads: dict,
        tools: ToolSet | None,
        *,
        request_max_retries: int | None = None,
        request_api_key: str | None = None,
        conversation_id: str | None = None,
        authoritative_agy: bool = False,
        authoritative_epoch: str | None = None,
        authoritative_run_id: str | None = None,
    ) -> LLMResponse:
        source_payloads = payloads
        payloads = dict(payloads)
        if tools:
            model = payloads.get("model", "").lower()
            omit_empty_param_field = "gemini" in model
            canonical_tools = self._canonical_openai_tools(
                tools, omit_empty_param_field=omit_empty_param_field
            )
            if canonical_tools:
                payloads["tools"] = canonical_tools
                payloads["tool_choice"] = payloads.get("tool_choice", "auto")

        # 不在默认参数中的参数放在 extra_body 中
        extra_body = {}
        to_del = []
        for key in payloads:
            if key not in self.default_params:
                extra_body[key] = payloads[key]
                to_del.append(key)
        for key in to_del:
            del payloads[key]

        # 读取并合并 custom_extra_body 配置
        custom_extra_body = self.provider_config.get("custom_extra_body", {})
        if isinstance(custom_extra_body, dict):
            extra_body.update(custom_extra_body)
        self._apply_provider_specific_request_overrides(payloads, extra_body)

        model = payloads.get("model", "").lower()

        self._sanitize_assistant_messages(
            payloads,
            preserve_silent_assistant=bool(authoritative_agy and authoritative_epoch),
        )
        agy_mgr = self._get_agy_session_manager()
        agy_plan = agy_mgr.prepare_request(
            payloads,
            conversation_id=conversation_id,
            authoritative_epoch=authoritative_epoch,
            binding_payloads=source_payloads,
        )

        timing = chat_completion_timing.get()
        obs_timing = get_turn_timing() if timing is not None else None
        if obs_timing is not None and getattr(obs_timing, "enabled", False):
            get_ms = getattr(obs_timing, "get_milestone_ns", None)
            if callable(get_ms) and get_ms("t_headers") is not None:
                self._reset_obs_transport_attempt(obs_timing)
        self._record_wire_prefix_telemetry(payloads, conversation_id, obs_timing)
        wire_ns: int | None = None

        def create_completion():
            nonlocal wire_ns
            headers = build_conversation_headers(
                conversation_id,
                authoritative_agy=authoritative_agy,
                authoritative_epoch=authoritative_epoch,
                authoritative_run_id=authoritative_run_id,
            )
            if timing is not None and "transport_started" not in timing:
                started = time.monotonic()
                timing["transport_started"] = started
                timing["provider_payload_prepare_ms"] = (
                    started - timing["adapter_started"]
                ) * 1000
            if obs_timing is not None and obs_timing.enabled:
                try:
                    now_ns = obs_timing.now_ns()
                    if wire_ns is None:
                        wire_ns = now_ns
                    obs_timing.mark_if_absent("t_wire", at_ns=now_ns)
                except Exception:
                    pass
            return self._client_for_key(request_api_key).chat.completions.create(
                **payloads,
                stream=False,
                extra_body=extra_body,
                extra_headers=headers,
            )

        completion = await retry_provider_request(
            "OpenAI",
            create_completion,
            max_attempts=request_max_retries,
            retry_read_timeouts=False,
            retry_rate_limits=False,
        )
        if timing is not None:
            timing["response_received"] = time.monotonic()

        if not isinstance(completion, ChatCompletion):
            raise Exception(
                f"API 返回的 completion 类型错误：{type(completion)}: {completion}。",
            )

        logger.debug(f"completion: {completion}")

        llm_response = await self._parse_openai_completion(completion, tools)
        if obs_timing is not None and obs_timing.enabled:
            try:
                self._record_cache_usage_telemetry(obs_timing, completion.usage)
                recv_ns = obs_timing.now_ns()
                obs_timing.mark_if_absent("t_first_content", at_ns=recv_ns)
                if llm_response.reasoning_content:
                    obs_timing.mark_if_absent("t_first_reasoning", at_ns=recv_ns)
                if llm_response.tools_call_name:
                    obs_timing.mark_if_absent("t_first_tool", at_ns=recv_ns)
                if llm_response.completion_text:
                    obs_timing.mark_if_absent("t_first_text", at_ns=recv_ns)
                obs_timing.record_transport_meta(
                    sdk_max_retries=0,
                    first_content_kind=(
                        "tool"
                        if llm_response.tools_call_name
                        else "text"
                        if llm_response.completion_text
                        else "reasoning"
                        if llm_response.reasoning_content
                        else None
                    ),
                )
                if wire_ns is not None:
                    if obs_timing.model_response_ms is None:
                        obs_timing.model_response_ms = round(
                            (recv_ns - wire_ns) / 1e6, 3
                        )
            except Exception:
                pass
        if is_agy_cli_model(model) and not llm_response.tools_call_name:
            failure = self._agy_failure_response(
                rendered=llm_response.completion_text or "",
                usage=llm_response.usage,
            )
            if failure is not None:
                return failure
        if agy_plan is not None:
            agy_mgr.commit_response(
                agy_plan,
                completion,
                self._extract_reasoning_content(completion),
            )

        return llm_response

    async def _query_stream(
        self,
        payloads: dict,
        tools: ToolSet | None,
        *,
        request_max_retries: int | None = None,
        request_api_key: str | None = None,
        conversation_id: str | None = None,
        authoritative_agy: bool = False,
        authoritative_epoch: str | None = None,
        authoritative_run_id: str | None = None,
    ) -> AsyncGenerator[LLMResponse, None]:
        """流式查询API，逐步返回结果"""
        source_payloads = payloads
        payloads = dict(payloads)
        if tools:
            model = payloads.get("model", "").lower()
            omit_empty_param_field = "gemini" in model
            canonical_tools = self._canonical_openai_tools(
                tools, omit_empty_param_field=omit_empty_param_field
            )
            if canonical_tools:
                payloads["tools"] = canonical_tools
                payloads["tool_choice"] = payloads.get("tool_choice", "auto")

        # 不在默认参数中的参数放在 extra_body 中
        extra_body = {}

        # 读取并合并 custom_extra_body 配置
        custom_extra_body = self.provider_config.get("custom_extra_body", {})
        if isinstance(custom_extra_body, dict):
            extra_body.update(custom_extra_body)

        to_del = []
        for key in payloads:
            if key not in self.default_params:
                extra_body[key] = payloads[key]
                to_del.append(key)
        for key in to_del:
            del payloads[key]
        self._apply_provider_specific_request_overrides(payloads, extra_body)

        self._sanitize_assistant_messages(
            payloads,
            preserve_silent_assistant=bool(authoritative_agy and authoritative_epoch),
        )
        agy_mgr = self._get_agy_session_manager()
        agy_plan = agy_mgr.prepare_request(
            payloads,
            conversation_id=conversation_id,
            authoritative_epoch=authoritative_epoch,
            binding_payloads=source_payloads,
        )

        timing = chat_completion_timing.get()
        obs_timing = get_turn_timing() if timing is not None else None
        if obs_timing is not None and getattr(obs_timing, "enabled", False):
            get_ms = getattr(obs_timing, "get_milestone_ns", None)
            if callable(get_ms) and get_ms("t_headers") is not None:
                self._reset_obs_transport_attempt(obs_timing)
        self._record_wire_prefix_telemetry(payloads, conversation_id, obs_timing)
        wire_ns: int | None = None
        last_raw_usage: Any = None
        first_event_recorded = False
        first_content_recorded = False
        first_reasoning_recorded = False
        first_tool_recorded = False
        first_text_recorded = False

        def create_stream():
            nonlocal wire_ns
            headers = build_conversation_headers(
                conversation_id,
                authoritative_agy=authoritative_agy,
                authoritative_epoch=authoritative_epoch,
                authoritative_run_id=authoritative_run_id,
            )
            if timing is not None and "transport_started" not in timing:
                started = time.monotonic()
                timing["transport_started"] = started
                timing["provider_payload_prepare_ms"] = (
                    started - timing["adapter_started"]
                ) * 1000
            if obs_timing is not None and obs_timing.enabled:
                try:
                    now_ns = obs_timing.now_ns()
                    if wire_ns is None:
                        wire_ns = now_ns
                    obs_timing.mark_if_absent("t_wire", at_ns=now_ns)
                    obs_timing.record_transport_meta(sdk_max_retries=0)
                except Exception:
                    pass
            return self._client_for_key(request_api_key).chat.completions.create(
                **payloads,
                stream=True,
                extra_body=extra_body,
                extra_headers=headers,
                stream_options={"include_usage": True},
            )

        stream = await retry_provider_request(
            "OpenAI",
            create_stream,
            max_attempts=request_max_retries,
            retry_read_timeouts=False,
            retry_rate_limits=False,
        )

        llm_response = LLMResponse("assistant", is_chunk=True)

        state = ChatCompletionStreamState()
        agy_pending = "" if is_agy_cli_model(payloads.get("model")) else None

        try:
            async with (aclosing(stream) if hasattr(stream, "aclose") else stream):
                async for chunk in stream:
                    if (
                        not first_event_recorded
                        and obs_timing is not None
                        and obs_timing.enabled
                    ):
                        first_event_recorded = True
                        try:
                            obs_timing.mark_if_absent("t_first_event")
                        except Exception:
                            pass
                    choice = chunk.choices[0] if chunk.choices else None
                    delta = choice.delta if choice else None

                    if delta and (dtcs := delta.tool_calls):
                        for idx, tc in enumerate(dtcs):
                            # siliconflow workaround
                            if tc.function and tc.function.arguments:
                                tc.type = "function"
                            # Fix for #6661: Add missing 'index' field to tool_call deltas
                            # Gemini and some OpenAI-compatible proxies omit this field
                            if not hasattr(tc, "index") or tc.index is None:
                                tc.index = idx
                    # 跳过 delta=None 的 chunk，避免 SDK 内部 _convert_initial_chunk_into_snapshot
                    # 第 747 行 choice.delta.to_dict() 抛出 NoneType 错误。
                    # refs: AstrBot#6689 / openai-python#5069 / #5047
                    # 例外：流末尾的 usage chunk（choices=[]，delta=None 但有 usage 数据）
                    # 需要传给 state，否则最终 completion 会丢失 usage 信息
                    if delta is not None or chunk.usage:
                        try:
                            state.handle_chunk(chunk)
                        except Exception as e:
                            logger.error("Saving chunk state error: " + str(e))
                    # logger.debug(f"chunk delta: {delta}")
                    # handle the content delta
                    reasoning = self._extract_reasoning_content(chunk)
                    has_tool_delta = bool(delta and delta.tool_calls)
                    has_text_delta = bool(delta and delta.content)
                    has_first_content = bool(
                        reasoning or has_text_delta or has_tool_delta
                    )
                    if (
                        timing is not None
                        and "first_token_received" not in timing
                        and has_first_content
                    ):
                        timing["first_token_received"] = time.monotonic()
                    if obs_timing is not None and obs_timing.enabled:
                        if has_first_content and not first_content_recorded:
                            first_content_recorded = True
                            try:
                                first_ns = obs_timing.now_ns()
                                obs_timing.mark_if_absent(
                                    "t_first_content", at_ns=first_ns
                                )
                                if wire_ns is not None:
                                    obs_timing.record_transport(
                                        ttft_ms=(first_ns - wire_ns) / 1e6
                                    )
                                content_kind = (
                                    "tool"
                                    if has_tool_delta
                                    else "text"
                                    if has_text_delta
                                    else "reasoning"
                                )
                                obs_timing.record_counter(
                                    f"llm_first_content_{content_kind}"
                                )
                                obs_timing.record_transport_meta(
                                    first_content_kind=content_kind
                                )
                            except Exception:
                                pass
                        if reasoning and not first_reasoning_recorded:
                            first_reasoning_recorded = True
                            obs_timing.mark_if_absent("t_first_reasoning")
                        if has_tool_delta and not first_tool_recorded:
                            first_tool_recorded = True
                            obs_timing.mark_if_absent("t_first_tool")
                        if has_text_delta and not first_text_recorded:
                            first_text_recorded = True
                            obs_timing.mark_if_absent("t_first_text")
                            if timing is not None and "transport_started" in timing:
                                timing["first_text_ms"] = (
                                    time.monotonic() - timing["transport_started"]
                                ) * 1000
                    _y = False
                    llm_response.id = chunk.id
                    llm_response.reasoning_content = None
                    llm_response.result_chain = None
                    llm_response.completion_text = ""
                    if reasoning:
                        llm_response.reasoning_content = reasoning
                        _y = True
                    if delta and delta.content:
                        # Don't strip streaming chunks to preserve spaces between words
                        completion_text = self._normalize_content(
                            delta.content, strip=False
                        )
                        if agy_pending is not None:
                            agy_pending += completion_text
                            possible = " ".join(agy_pending.replace("⚠", " ").split())
                            if len(
                                agy_pending
                            ) <= self._ERROR_TEXT_CANDIDATE_MAX_CHARS and (
                                self._agy_diagnostic_pending(possible)
                            ):
                                completion_text = ""
                            else:
                                completion_text, agy_pending = agy_pending, None
                        if completion_text:
                            llm_response.result_chain = MessageChain(
                                chain=[Comp.Plain(completion_text)],
                            )
                            _y = True
                    if chunk.usage:
                        last_raw_usage = chunk.usage
                        llm_response.usage = self._extract_usage(chunk.usage)
                    elif choice and (choice_usage := getattr(choice, "usage", None)):
                        # Workaround for some providers that only return usage in choices[].usage, e.g. MoonshotAI
                        # See https://github.com/AstrBotDevs/AstrBot/issues/6614
                        last_raw_usage = choice_usage
                        llm_response.usage = self._extract_usage(choice_usage)
                        state.current_completion_snapshot.usage = choice_usage
                    if _y:
                        # Later deltas must not mutate a frame held by the caller.
                        yield copy.copy(llm_response)
        except Exception as exc:
            self._record_cache_usage_telemetry(obs_timing, last_raw_usage)
            if (
                llm_response.usage is not None
                and llm_response.usage.total > 0
                and getattr(exc, "usage", None) is None
            ):
                exc.usage = llm_response.usage  # type: ignore[attr-defined]
            raise

        try:
            try:
                final_completion = state.get_final_completion()
            except (LengthFinishReasonError, ContentFilterFinishReasonError):
                # Preserve the SDK snapshot for truncated and rejected completions.
                # Parsing below retains reported usage and terminal rejection status.
                final_completion = state.current_completion_snapshot
            self._record_cache_usage_telemetry(
                obs_timing,
                getattr(final_completion, "usage", None) or last_raw_usage,
            )
            choices = final_completion.choices or []
            unfinished = bool(choices and choices[0].finish_reason is None)
            if unfinished and choices[0].message.tool_calls:
                yield LLMResponse(
                    role="err",
                    completion_text="生成连接提前结束，工具调用未完成。",
                    finish_reason="incomplete_stream",
                    usage=self._extract_usage(final_completion.usage)
                    if final_completion.usage
                    else None,
                )
                return
            try:
                llm_response = await self._parse_openai_completion(
                    final_completion, tools, preserve_whitespace=True
                )
            except EmptyModelOutputError as exc:
                # A usage-only tail can confirm billing without a final reply.
                usage = exc.usage or llm_response.usage
                if usage is None or usage.total <= 0:
                    raise
                if choices and not unfinished:
                    exc.usage = usage
                    raise
                yield LLMResponse(
                    role="err",
                    completion_text="生成连接提前结束，未取得完整结果。",
                    finish_reason="incomplete_stream",
                    usage=usage,
                )
                return
            if agy_pending and not llm_response.tools_call_name:
                failure = self._agy_failure_response(
                    rendered=llm_response.completion_text or "",
                    usage=llm_response.usage,
                )
                if failure is not None:
                    yield failure
                    return
                yield LLMResponse(
                    role="assistant", is_chunk=True, completion_text=agy_pending
                )
            if unfinished:
                llm_response.finish_reason = "incomplete_stream"
            elif agy_plan is not None:
                agy_mgr.commit_response(
                    agy_plan,
                    final_completion,
                    self._extract_reasoning_content(final_completion),
                )
            yield llm_response
        except ProviderContentBlockedError:
            raise
        except EmptyModelOutputError:
            raise
        except Exception as exc:
            logger.error("OpenAI stream finalization failed (%s).", type(exc).__name__)
            raise

    def _extract_reasoning_content(
        self,
        completion: ChatCompletion | ChatCompletionChunk,
    ) -> str | None:
        """Extract reasoning content from OpenAI ChatCompletion if available."""

        def _get_reasoning_attr(obj: Any) -> str | None:
            fields_set = getattr(obj, "model_fields_set", None)
            if isinstance(fields_set, set) and self.reasoning_key in fields_set:
                attr = getattr(obj, self.reasoning_key, "")
                return "" if attr is None else str(attr)
            attr = getattr(obj, self.reasoning_key, None)
            return None if attr is None else str(attr)

        if not completion.choices:
            return None
        if isinstance(completion, ChatCompletion):
            choice = completion.choices[0]
            reasoning_attr = _get_reasoning_attr(choice.message)
        elif isinstance(completion, ChatCompletionChunk):
            delta = completion.choices[0].delta
            reasoning_attr = _get_reasoning_attr(delta)
        else:
            return None
        return reasoning_attr

    def _extract_usage(self, usage: CompletionUsage | dict) -> TokenUsage:
        """Read OpenAI and DeepSeek cache counters without double counting input.

        Args:
            usage: SDK usage object or the equivalent response dictionary.

        Returns:
            Input split into cached and uncached tokens, plus generated output.
        """
        values = usage if isinstance(usage, dict) else usage.model_dump()
        normalized = extract_cache_usage(values)
        cached = normalized["cached_tokens"]
        prompt_tokens = normalized["prompt_tokens"]
        if not prompt_tokens:
            prompt_tokens = cached + (values.get("prompt_cache_miss_tokens") or 0)
        completion_tokens = normalized["completion_tokens"]
        return TokenUsage(
            input_other=prompt_tokens - cached,
            input_cached=cached,
            output=completion_tokens,
        )

    @staticmethod
    def _normalize_content(raw_content: Any, strip: bool = True) -> str:
        """Normalize content from various formats to plain string.

        Some LLM providers return content as list[dict] format
        like [{'type': 'text', 'text': '...'}] instead of
        plain string. This method handles both formats.

        Args:
            raw_content: The raw content from LLM response, can be str, list, dict, or other.
            strip: Whether to strip whitespace from the result. Set to False for
                   streaming chunks to preserve spaces between words.

        Returns:
            Normalized plain text string.
        """
        # Handle dict format (e.g., {"type": "text", "text": "..."})
        if isinstance(raw_content, dict):
            if "text" in raw_content:
                text_val = raw_content.get("text", "")
                return str(text_val) if text_val is not None else ""
            # For other dict formats, return empty string and log
            logger.warning(f"Unexpected dict format content: {raw_content}")
            return ""

        if isinstance(raw_content, list):
            # Check if this looks like OpenAI content-part format
            # Only process if at least one item has {'type': 'text', 'text': ...} structure
            has_content_part = any(
                isinstance(part, dict) and part.get("type") == "text"
                for part in raw_content
            )
            if has_content_part:
                text_parts = []
                for part in raw_content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        text_val = part.get("text", "")
                        # Coerce to str in case text is null or non-string
                        text_parts.append(str(text_val) if text_val is not None else "")
                return "".join(text_parts)
            # Not content-part format, return string representation
            return str(raw_content)

        if isinstance(raw_content, str):
            content = raw_content.strip() if strip else raw_content
            # Check if the string is a JSON-encoded list (e.g., "[{'type': 'text', ...}]")
            # This can happen when streaming concatenates content that was originally list format
            # Only check if it looks like a complete JSON array (requires strip for check)
            check_content = raw_content.strip()
            if (
                check_content.startswith("[")
                and check_content.endswith("]")
                and len(check_content) < 8192
            ):
                try:
                    # First try standard JSON parsing
                    parsed = json.loads(check_content)
                except json.JSONDecodeError:
                    # If that fails, try parsing as Python literal (handles single quotes)
                    # This is safer than blind replace("'", '"') which corrupts apostrophes
                    try:
                        import ast

                        parsed = ast.literal_eval(check_content)
                    except (ValueError, SyntaxError):
                        parsed = None

                if isinstance(parsed, list):
                    # Only convert if it matches OpenAI content-part schema
                    # i.e., at least one item has {'type': 'text', 'text': ...}
                    has_content_part = any(
                        isinstance(part, dict) and part.get("type") == "text"
                        for part in parsed
                    )
                    if has_content_part:
                        text_parts = []
                        for part in parsed:
                            if isinstance(part, dict) and part.get("type") == "text":
                                text_val = part.get("text", "")
                                # Coerce to str in case text is null or non-string
                                text_parts.append(
                                    str(text_val) if text_val is not None else ""
                                )
                        if text_parts:
                            return "".join(text_parts)
            return content

        # Fallback for other types (int, float, etc.)
        return str(raw_content) if raw_content is not None else ""

    async def _parse_openai_completion(
        self,
        completion: ChatCompletion,
        tools: ToolSet | None,
        *,
        preserve_whitespace: bool = False,
    ) -> LLMResponse:
        """Parse OpenAI ChatCompletion into LLMResponse"""
        llm_response = LLMResponse("assistant")

        # workaround for #9374
        if not completion.choices:
            data = getattr(completion, "data", None)
            if isinstance(data, dict):
                try:
                    completion = ChatCompletion.model_validate(data)
                except (TypeError, ValueError):
                    pass

        usage = self._extract_usage(completion.usage) if completion.usage else None
        if not completion.choices:
            raise EmptyModelOutputError(
                f"OpenAI completion has no choices. response_id={completion.id}",
                usage=usage,
            )
        choice = completion.choices[0]
        llm_response.finish_reason = choice.finish_reason
        llm_response.is_refusal = bool(getattr(choice.message, "refusal", None))

        # parse the text completion
        if choice.message.content is not None:
            completion_text = self._normalize_content(
                choice.message.content, strip=not preserve_whitespace
            )
            # Reply-channel JSON can contain literal reasoning tags in its strings.
            # Only extract provider wrappers from unframed completions.
            if "<" in completion_text and not has_reply_envelope_prefix(
                completion_text
            ):
                # Some compatible providers wrap reasoning in <think> or <thinking> tags.
                # we use regex to remove them, and store then in reasoning_content field
                matches = _REASONING_TAG_RE.findall(completion_text)
                if matches:
                    llm_response.reasoning_content = "\n".join(
                        [match[1].strip() for match in matches],
                    )
                    completion_text = _REASONING_TAG_RE.sub("", completion_text)
                # Also clean up trailing reasoning closing tags from some models.
                completion_text = _TRAILING_REASONING_CLOSE_RE.sub("", completion_text)
            if not preserve_whitespace:
                completion_text = completion_text.strip()
            llm_response.result_chain = MessageChain().message(completion_text)
        elif refusal := getattr(choice.message, "refusal", None):
            refusal_text = self._normalize_content(refusal)
            if refusal_text:
                llm_response.result_chain = MessageChain().message(refusal_text)

        # parse the reasoning content if any
        # the priority is higher than the <think> tag extraction
        reasoning_content = self._extract_reasoning_content(completion)
        if reasoning_content is not None:
            llm_response.reasoning_content = reasoning_content

        # parse tool calls if any
        if choice.message.tool_calls and tools is not None:
            args_ls = []
            func_name_ls = []
            tool_call_ids = []
            tool_call_extra_content_dict = {}
            def field(obj, name):
                return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)

            for tool_call in choice.message.tool_calls:
                try:
                    if isinstance(tool_call, str):
                        tool_call = json.loads(tool_call)
                    if field(tool_call, "type") != "function":
                        continue
                    function = field(tool_call, "function")
                    name = field(function, "name")
                    call_id = field(tool_call, "id")
                    args = field(function, "arguments")
                    if isinstance(args, str):
                        args = json.loads(args or "{}")
                    if args is None:
                        args = {}
                    if (
                        not isinstance(name, str) or not name.strip()
                        or not isinstance(call_id, str) or not call_id.strip()
                        or not isinstance(args, dict)
                    ):
                        raise ValueError
                except (ValueError, TypeError):
                    logger.warning("Ignoring malformed provider tool call")
                    continue
                args_ls.append(args)
                func_name_ls.append(name)
                tool_call_ids.append(call_id)
                extra_content = field(tool_call, "extra_content")
                if extra_content is not None:
                    tool_call_extra_content_dict[call_id] = extra_content

            if func_name_ls:
                llm_response.role = "tool"
            llm_response.tools_call_args = args_ls
            llm_response.tools_call_name = func_name_ls
            llm_response.tools_call_ids = tool_call_ids
            llm_response.tools_call_extra_content = tool_call_extra_content_dict
        # specially handle finish reason
        if choice.finish_reason == "content_filter":
            raise ProviderContentBlockedError(
                "API 返回的 completion 由于内容安全过滤被拒绝(非 AstrBot)。",
                usage=usage,
            )
        has_text_output = bool((llm_response.completion_text or "").strip())
        has_reasoning_output = bool((llm_response.reasoning_content or "").strip())
        if (
            not has_text_output
            and not has_reasoning_output
            and not llm_response.tools_call_args
        ):
            raise EmptyModelOutputError(
                "OpenAI completion has no usable output. "
                f"response_id={completion.id}, finish_reason={choice.finish_reason}",
                usage=usage,
            )

        llm_response.raw_completion = completion
        llm_response.id = completion.id

        llm_response.usage = usage or TokenUsage()

        return llm_response

    def _ensure_message_to_dicts(
        self, messages: list[dict] | list[Message] | None
    ) -> list[dict]:
        normalized = super()._ensure_message_to_dicts(messages)
        originals = (
            message for message in messages or [] if not is_checkpoint_message(message)
        )
        for index, (message, data) in enumerate(zip(originals, normalized)):
            if not isinstance(message, Message):
                continue
            updated = data
            if isinstance(message.content, list) and any(
                getattr(part, "_no_save", False) for part in message.content
            ):
                updated = {
                    **updated,
                    "content": [
                        part.model_dump_for_context() for part in message.content
                    ],
                }
            if message._no_save:
                updated = {**updated, "_no_save": True}
            if message._cache_boundary:
                updated = {**updated, "_cache_boundary": True}
            normalized[index] = updated
        return normalized

    async def _prepare_chat_payload(
        self,
        prompt: str | None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        contexts: list[dict] | list[Message] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
        **kwargs,
    ) -> tuple:
        """准备聊天所需的有效载荷和上下文"""
        if contexts is None:
            contexts = []
        new_record = None
        if prompt is not None:
            new_record = await self.assemble_context(
                prompt or "",
                image_urls,
                audio_urls,
                extra_user_content_parts,
            )
        context_query = _cow_detach_contexts(self._ensure_message_to_dicts(contexts))
        if new_record:
            context_query.append(new_record)
        if system_prompt:
            context_query.insert(0, {"role": "system", "content": system_prompt})

        # tool calls result
        if tool_calls_result:
            if isinstance(tool_calls_result, ToolCallsResult):
                context_query.extend(tool_calls_result.to_openai_messages())
            else:
                for tcr in tool_calls_result:
                    context_query.extend(tcr.to_openai_messages())

        model = model or self.get_model()
        # Authoritative v1 requests without an epoch (such as one-shot cron runs)
        # bypass local wire replay.  Authoritative v2 requests bind local wire
        # continuity to their authority epoch so the stock community agy-cli
        # plugin can hit KV cache across JSON envelopes and temporary evidence
        # while rotating immediately on any revocation, edit, or persona switch.
        agy_meta = None
        authoritative_epoch = kwargs.get("_authoritative_epoch")
        if not kwargs.get("_authoritative_history") or authoritative_epoch:
            agy_meta = extract_agy_request_meta(
                context_query,
                model,
                normalize_history_images=bool(authoritative_epoch),
            )
        strip_local_message_flags(context_query)

        if self._context_contains_image(context_query):
            context_query = await self._materialize_context_image_parts(context_query)

        payloads = {"messages": context_query, "model": model}
        # Keep per-call generation settings separate from internal request metadata.
        reserved = {
            "messages",
            "model",
            "tools",
            "tool_choice",
            "stream",
            "stream_options",
            "extra_body",
            "extra_headers",
            "extra_query",
        }
        payloads.update(
            {
                key: _cow_copy_value(value)
                for key, value in kwargs.items()
                if key in self.default_params and key not in reserved
            }
        )
        request_extra_body = kwargs.get("extra_body")
        if isinstance(request_extra_body, dict):
            payloads.update(
                {key: _cow_copy_value(value) for key, value in request_extra_body.items()}
            )

        self._finally_convert_payload(payloads)
        self._get_agy_session_manager().bind_payload_meta(payloads, agy_meta)

        return payloads, context_query

    def _finally_convert_payload(self, payloads: dict) -> None:
        """Finally convert the payload. Such as think part conversion, tool inject."""
        model = payloads.get("model", "").lower()
        is_gemini = "gemini" in model
        _deepseek_v4_markers = ("deepseek-v4-pro", "deepseek-v4-flash", "deepseek-v4")
        is_deepseek_v4_reasoning = (
            any(marker in model for marker in _deepseek_v4_markers)
            or "api.deepseek.com" in self.client.base_url.host
        )
        # deepseek-chat and deepseek-reasoner now point to V4 models (per official website)

        # MiMo 推理模型（MiMo-V2.5-Pro / MiMo-V2.5 / MiMo-V2-Pro / MiMo-V2-Omni / MiMo-V2-Flash）
        # 要求 assistant 历史消息必须回传 reasoning_content，否则返回 400
        mimo_reasoning_models = {
            "mimo-v2.5-pro",
            "mimo-v2.5",
            "mimo-v2-pro",
            "mimo-v2-omni",
            "mimo-v2-flash",
        }
        is_mimo_reasoning = model in mimo_reasoning_models

        # WorkBuddy's GLM sees current images but omits historical ones. Keep
        # every original image in the latest user turn, linked to its source,
        # instead of changing early media blocks from visible to omitted on
        # the next request. This only changes the detached provider payload.
        messages = payloads.get("messages", [])
        users = [
            index
            for index, message in enumerate(messages)
            if message.get("role") == "user"
        ]
        heading = "【对话图片原件】以下图片引用对应上文的原始消息，按来源排列；历史图片不代表当前发言者重新上传，当前要求以原始发言为准。"
        if (
            model
            in {
                "workbuddy/glm-5.2",
                "workbuddy/glm-5.3",
                "workbuddy/glm-5.3-flash",
            }
            and users
        ):
            current = messages[users[-1]].get("content")
            already_transported = isinstance(current, list) and any(
                part.get("type") == "text" and part.get("text") == heading
                for part in current
            )
            bundle = []
            retained_images = {}
            relocated = list(messages)
            for index in () if already_transported else users:
                content = messages[index].get("content")
                if not isinstance(content, list):
                    continue
                replaced = []
                has_image = False
                image_index = frame_end = 0
                for offset, part in enumerate(content):
                    if offset < frame_end:
                        continue
                    if group := temporal_frame_group(content, offset):
                        frame_end, _ = group
                        frames = content[offset:frame_end]
                        if index == users[-1]:
                            replaced.extend(frames)
                        else:
                            has_image = True
                            reference = f"source_frames_{index + 1}_{image_index + 1}"
                            replaced.append(
                                {
                                    "type": "text",
                                    "text": f"[原始图片帧组引用：{reference}]",
                                }
                            )
                            bundle.append(
                                {
                                    "type": "text",
                                    "text": f"[帧组 {reference} 的原始内容，按时间顺序排列]",
                                }
                            )
                            bundle.extend(frames)
                        image_index += len(frames) - 1
                        continue
                    if part.get("type") != "image_url":
                        replaced.append(part)
                        continue
                    has_image = True
                    image_index += 1
                    reference = f"source_image_{index + 1}_{image_index}"
                    replaced.append(
                        {
                            "type": "text",
                            "text": f"[原始图片引用：{reference}]",
                            **{
                                key: part[key]
                                for key in ("_no_save", "cache_control")
                                if key in part
                            },
                        }
                    )
                    visual = part
                    image_url = part.get("image_url", {})
                    url = image_url.get("url", "")
                    if isinstance(url, str) and url.startswith("data:image/"):
                        image_key = (
                            url,
                            json.dumps(
                                {
                                    key: value
                                    for key, value in image_url.items()
                                    if key != "url"
                                },
                                sort_keys=True,
                            ),
                            json.dumps(
                                {
                                    key: value
                                    for key, value in part.items()
                                    if key
                                    not in {"image_url", "_no_save", "cache_control"}
                                },
                                sort_keys=True,
                            ),
                        )
                        previous_image = retained_images.get(image_key)
                        if previous_image is None:
                            retained_images[image_key] = reference
                        else:
                            # Keep both original source IDs within this image bundle.
                            visual = {
                                "type": "text",
                                "text": f"[图片 {reference} 的原件与本组已提供的图片 {previous_image} 完全相同；各自的来源仍按对应的原始消息理解。]",
                                **{
                                    key: part[key]
                                    for key in ("_no_save", "cache_control")
                                    if key in part
                                },
                            }
                    bundle.extend(
                        [
                            {
                                "type": "text",
                                "text": f"[图片 {reference} 的原始内容；来源是上文标有此引用的消息]",
                            },
                            visual,
                        ]
                    )
                if has_image:
                    relocated[index] = {**messages[index], "content": replaced}
            if bundle:
                latest = relocated[users[-1]]
                content = latest.get("content")
                content = (
                    [{"type": "text", "text": content}]
                    if isinstance(content, str)
                    else list(content or [])
                )
                relocated[users[-1]] = {
                    **latest,
                    "content": [*content, {"type": "text", "text": heading}, *bundle],
                }
                payloads["messages"] = relocated
        for message in payloads.get("messages", []):
            if message.get("role") == "assistant" and isinstance(
                message.get("content"), list
            ):
                reasoning_content = ""
                reasoning_content_present = False
                new_content = []  # not including think part
                for part in message["content"]:
                    if part.get("type") == "think":
                        reasoning_content_present = True
                        reasoning_content += str(part.get("think"))
                    else:
                        new_content.append(part)
                # Some providers (Grok, etc.) reject empty content lists.
                # When all parts were think blocks, fall back to None.
                message["content"] = new_content or None
                if reasoning_content_present:
                    message["reasoning_content"] = reasoning_content

            if (
                message.get("role") == "assistant"
                and is_deepseek_v4_reasoning
                and "reasoning_content" not in message
            ):
                # DeepSeek v4 reasoning models require the field on assistant
                # history messages, even when the reasoning content is empty.
                message["reasoning_content"] = ""

            if (
                message.get("role") == "assistant"
                and is_mimo_reasoning
                and "reasoning_content" not in message
            ):
                # MiMo 推理模型要求 assistant 历史消息回传 reasoning_content，
                # 缺失时 API 返回 400。参见 MiMo 官方文档。
                message["reasoning_content"] = ""

            # Gemini 的 function_response 要求 google.protobuf.Struct（即 JSON 对象），
            # 纯文本会触发 400 Invalid argument，需要包一层 JSON。
            if is_gemini and message.get("role") == "tool":
                content = message.get("content", "")
                if isinstance(content, str):
                    try:
                        json.loads(content)
                    except (json.JSONDecodeError, ValueError):
                        message["content"] = json.dumps(
                            {"result": content}, ensure_ascii=False
                        )

    async def _handle_api_error(
        self,
        e: Exception,
        payloads: dict,
        context_query: list,
        func_tool: ToolSet | None,
        chosen_key: str,
        available_api_keys: list[str],
        retry_cnt: int,
        max_retries: int,
        image_fallback_used: bool = False,
    ) -> tuple:
        """Retry transient failures before output without changing request inputs.

        Args:
            e: Actual provider failure, with no implicit text-only substitute.
            payloads: Original prepared request payload.
            context_query: Complete provider-facing source history.
            func_tool: Original requested tools.
            chosen_key: Key used for the failed request; never logged.
            available_api_keys: Remaining keys from this request's configured set.
            retry_cnt: Number of previous outer attempts.
            max_retries: Total per-request attempt budget.
            image_fallback_used: Existing shared adapter state, passed through.

        Returns:
            Request-local retry state, including the selected key.

        Raises:
            ProviderContentBlockedError: The provider explicitly rejected content.
            Exception: Other upstream failures without deleting request inputs.
        """
        if isinstance(e, ProviderContentBlockedError):
            raise e
        if image_fallback_used:
            raise e
        if self._context_contains_image(payloads.get("messages", [])):
            error_text = "\n".join(self._extract_error_text_candidates(e)).lower()
            if self._is_content_moderated_upload_error(e) or any(
                marker in error_text
                for marker in (
                    "content_moderated",
                    "content-moderated",
                    "invalid_attachment",
                    "invalid attachment",
                )
            ):
                raise ProviderContentBlockedError(
                    "The provider rejected the image input.",
                    usage=getattr(e, "usage", None),
                ) from e
        if retry_cnt + 1 >= max_retries or getattr(getattr(e, "usage", None), "total", 0):
            raise e
        if is_rate_limit_error(e) and len(available_api_keys) > 1:
            available_api_keys = [k for k in available_api_keys if k != chosen_key]
            chosen_key = random.choice(available_api_keys)
            logger.warning("Rate limited, switching to another configured key.")
        else:
            await wait_for_provider_retry(e, attempt=retry_cnt + 1, limit=max_retries)
        return (
            False, chosen_key, available_api_keys, payloads, context_query,
            func_tool, image_fallback_used,
        )

    async def text_chat(
        self,
        prompt=None,
        session_id=None,
        image_urls=None,
        audio_urls=None,
        func_tool=None,
        contexts=None,
        system_prompt=None,
        tool_calls_result=None,
        model=None,
        extra_user_content_parts=None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> LLMResponse:
        conversation_id = kwargs.pop("conversation_id", None)
        payloads, context_query = await self._prepare_chat_payload(
            prompt,
            image_urls,
            audio_urls,
            contexts,
            system_prompt,
            tool_calls_result,
            model=model,
            extra_user_content_parts=extra_user_content_parts,
            **kwargs,
        )
        if func_tool and not func_tool.empty():
            payloads["tool_choice"] = tool_choice

        llm_response = None
        max_retries = coerce_int_config(
            request_max_retries
            if request_max_retries is not None
            else REQUEST_RETRY_ATTEMPTS,
            default=REQUEST_RETRY_ATTEMPTS,
            min_value=1,
            field_name="request_max_retries",
            source="OpenAI",
        )
        available_api_keys = list(dict.fromkeys(self.api_keys)) or [""]
        chosen_key = getattr(self, "_selected_key", None) or random.choice(available_api_keys)
        image_fallback_used = False

        last_exception = None
        retry_cnt = 0
        try:
            for retry_cnt in range(max_retries):
                try:
                    if retry_cnt > 0:
                        _obs = get_turn_timing()
                        if _obs is not None and _obs.enabled:
                            self._reset_obs_transport_attempt(_obs)
                            _obs.record_transport_meta(
                                retry_scope="provider_adapter", overwrite=True
                            )
                    query_kwargs = self._conversation_query_kwargs(
                        conversation_id,
                        payloads.get("model"),
                        kwargs,
                    )
                    if self._accepts_request_api_key(
                        self._query, "_cached_query_sig"
                    ):
                        query_kwargs["request_api_key"] = chosen_key
                    llm_response = await self._query(
                        payloads,
                        func_tool,
                        request_max_retries=1,  # The outer loop owns the attempt budget.
                        **query_kwargs,
                    )
                    break
                except Exception as e:
                    if is_agy_cli_model(payloads.get("model")):
                        failure = self._agy_failure_response(error=e)
                        if failure is not None:
                            return failure
                    last_exception = e
                    (
                        success,
                        chosen_key,
                        available_api_keys,
                        payloads,
                        context_query,
                        func_tool,
                        image_fallback_used,
                    ) = await self._handle_api_error(
                        e,
                        payloads,
                        context_query,
                        func_tool,
                        chosen_key,
                        available_api_keys,
                        retry_cnt,
                        max_retries,
                        image_fallback_used=image_fallback_used,
                    )
                    if success:
                        break
        finally:
            self._get_agy_session_manager().release_payload_meta(payloads)

        if llm_response is None:
            logger.error("Provider request failed after %s attempts.", max_retries)
            if last_exception is None:
                raise RuntimeError("Provider request did not complete")
            raise last_exception
        return llm_response

    @staticmethod
    def _conversation_query_kwargs(
        conversation_id: str | None,
        model: str | None,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        if not conversation_id:
            return {}
        query_kwargs: dict[str, Any] = {"conversation_id": conversation_id}
        if kwargs.get("_authoritative_history") and is_agy_cli_model(model):
            query_kwargs["authoritative_agy"] = True
            if epoch := kwargs.get("_authoritative_epoch"):
                query_kwargs["authoritative_epoch"] = str(epoch)
            elif run_id := kwargs.get("_authoritative_run_id"):
                query_kwargs["authoritative_run_id"] = str(run_id)
        return query_kwargs

    async def text_chat_stream(
        self,
        prompt=None,
        session_id=None,
        image_urls=None,
        audio_urls=None,
        func_tool=None,
        contexts=None,
        system_prompt=None,
        tool_calls_result=None,
        model=None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> AsyncGenerator[LLMResponse, None]:
        """流式对话，与服务商交互并逐步返回结果"""
        stream_started = stream_completed = False
        conversation_id = kwargs.pop("conversation_id", None)
        payloads, context_query = await self._prepare_chat_payload(
            prompt,
            image_urls,
            audio_urls,
            contexts,
            system_prompt,
            tool_calls_result,
            model=model,
            **kwargs,
        )
        if func_tool and not func_tool.empty():
            payloads["tool_choice"] = tool_choice

        max_retries = coerce_int_config(
            request_max_retries
            if request_max_retries is not None
            else REQUEST_RETRY_ATTEMPTS,
            default=REQUEST_RETRY_ATTEMPTS,
            min_value=1,
            field_name="request_max_retries",
            source="OpenAI",
        )
        available_api_keys = list(dict.fromkeys(self.api_keys)) or [""]
        chosen_key = getattr(self, "_selected_key", None) or random.choice(available_api_keys)
        image_fallback_used = False

        last_exception = None
        retry_cnt = 0
        try:
            for retry_cnt in range(max_retries):
                try:
                    if retry_cnt > 0:
                        _obs = get_turn_timing()
                        if _obs is not None and _obs.enabled:
                            self._reset_obs_transport_attempt(_obs)
                            _obs.record_transport_meta(
                                retry_scope="provider_adapter", overwrite=True
                            )
                    query_kwargs = self._conversation_query_kwargs(
                        conversation_id,
                        payloads.get("model"),
                        kwargs,
                    )
                    if self._accepts_request_api_key(
                        self._query_stream, "_cached_query_stream_sig"
                    ):
                        query_kwargs["request_api_key"] = chosen_key
                    async with aclosing(
                        self._query_stream(
                            payloads,
                            func_tool,
                            request_max_retries=1,  # The outer loop owns the attempt budget.
                            **query_kwargs,
                        )
                    ) as stream:
                        async for response in stream:
                            stream_started = True
                            yield response
                    stream_completed = True
                    break
                except Exception as e:
                    if is_agy_cli_model(payloads.get("model")):
                        failure = self._agy_failure_response(error=e)
                        if failure is not None:
                            yield failure
                            return
                    error_usage = getattr(e, "usage", None)
                    if stream_started or (
                        isinstance(error_usage, TokenUsage) and error_usage.total > 0
                    ):
                        raise
                    last_exception = e
                    (
                        success,
                        chosen_key,
                        available_api_keys,
                        payloads,
                        context_query,
                        func_tool,
                        image_fallback_used,
                    ) = await self._handle_api_error(
                        e,
                        payloads,
                        context_query,
                        func_tool,
                        chosen_key,
                        available_api_keys,
                        retry_cnt,
                        max_retries,
                        image_fallback_used=image_fallback_used,
                    )
                    if success:
                        break
        finally:
            self._get_agy_session_manager().release_payload_meta(payloads)

        if not stream_completed:
            logger.error("Provider stream failed after %s attempts.", max_retries)
            if last_exception is None:
                raise RuntimeError("Provider stream did not complete")
            raise last_exception

    def get_current_key(self) -> str:
        return self.client.api_key

    def get_keys(self) -> list[str]:
        return self.api_keys

    def set_key(self, key) -> None:
        self.client = self._client_for_key(key)
        self.chosen_api_key = key
        self._selected_key = key
        if key not in self.api_keys:
            self.api_keys = [*self.api_keys, key]

    async def assemble_context(
        self,
        text: str,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
    ) -> dict:
        """组装成符合 OpenAI 格式的 role 为 user 的消息段"""

        # 构建内容块列表
        content_blocks = []

        # 1. 用户原始发言（OpenAI 建议：用户发言在前）
        if text:
            content_blocks.append({"type": "text", "text": text})
        elif image_urls:
            # 如果没有文本但有图片，添加占位文本
            content_blocks.append({"type": "text", "text": "[Image]"})
        elif audio_urls:
            content_blocks.append({"type": "text", "text": "[Audio]"})
        elif extra_user_content_parts:
            # 如果只有额外内容块，也需要添加占位文本
            content_blocks.append({"type": "text", "text": " "})

        # 2. 额外的内容块（系统提醒、指令等）
        if extra_user_content_parts:
            for part in extra_user_content_parts:
                if isinstance(part, TextPart):
                    block: dict[str, Any] = {"type": "text", "text": part.text}
                elif isinstance(part, ImageURLPart):
                    image_part = await self._resolve_image_part(
                        part.image_url.url,
                    )
                    if not image_part:
                        continue
                    block = image_part
                elif isinstance(part, AudioURLPart):
                    audio_part = await self._resolve_audio_part(part.audio_url.url)
                    if not audio_part:
                        continue
                    block = audio_part
                else:
                    raise ValueError(f"不支持的额外内容块类型: {type(part)}")
                if getattr(part, "_no_save", False):
                    block = {**block, "_no_save": True}
                content_blocks.append(block)

        # 3. 图片内容
        if image_urls:
            for image_url in image_urls:
                image_part = await self._resolve_image_part(image_url)
                if image_part:
                    content_blocks.append(image_part)

        if audio_urls:
            for audio_path in audio_urls:
                audio_part = await self._resolve_audio_part(audio_path)
                if audio_part:
                    content_blocks.append(audio_part)

        # 如果只有主文本且没有额外内容块和图片，返回简单格式以保持向后兼容
        if (
            text
            and not extra_user_content_parts
            and not image_urls
            and not audio_urls
            and len(content_blocks) == 1
            and content_blocks[0]["type"] == "text"
        ):
            return {"role": "user", "content": content_blocks[0]["text"]}

        # 否则返回多模态格式
        return {"role": "user", "content": content_blocks}

    async def encode_image_bs64(self, image_url: str) -> str:
        """将图片转换为 base64"""
        image_data = await self._image_ref_to_data_url(image_url, mode="strict")
        if image_data is None:
            raise RuntimeError(
                f"Failed to encode image data: {describe_media_ref(image_url)}"
            )
        return image_data

    async def terminate(self):
        if self.client:
            await self.client.close()
