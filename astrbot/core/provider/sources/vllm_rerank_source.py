import json
import time

import aiohttp

from astrbot import logger
from astrbot.core.utils.turn_timing import get_turn_timing

from ..entities import ProviderType, RerankResult
from ..provider import RerankProvider
from ..register import register_provider_adapter


def _connection_trace():
    """Capture connection reuse and connect latency without retaining secrets."""
    trace = aiohttp.TraceConfig()

    async def start(_session, state, _params):
        state.started = time.monotonic()
        state.phase = "dispatch"
        state.reused = False
        state.connected = None
        ctx = getattr(state, "trace_request_ctx", None)
        if isinstance(ctx, dict):
            ctx["phase"] = "dispatch"
            ctx["reused"] = False
            ctx["ready_ms"] = None

    async def connecting(_session, state, _params):
        state.phase = "connect"
        ctx = getattr(state, "trace_request_ctx", None)
        if isinstance(ctx, dict):
            ctx["phase"] = "connect"

    async def queued(_session, state, _params):
        state.phase = "pool"
        ctx = getattr(state, "trace_request_ctx", None)
        if isinstance(ctx, dict):
            ctx["phase"] = "pool"

    async def ready(_session, state, _params):
        state.phase = "headers"
        state.connected = time.monotonic()
        ctx = getattr(state, "trace_request_ctx", None)
        if isinstance(ctx, dict):
            ctx["phase"] = "headers"
            ctx["ready_ms"] = round((state.connected - state.started) * 1000, 2)

    async def reused(session, state, params):
        state.reused = True
        ctx = getattr(state, "trace_request_ctx", None)
        if isinstance(ctx, dict):
            ctx["reused"] = True
        await ready(session, state, params)

    async def exception(_session, state, params):
        elapsed = time.monotonic() - state.started
        failure = getattr(params, "exception", None)
        logger.info(
            "Rerank HTTP phase=%s reused=%s ready_ms=%d elapsed_ms=%d result=%s",
            state.phase,
            state.reused,
            -1
            if state.connected is None
            else round((state.connected - state.started) * 1000),
            round(elapsed * 1000),
            type(failure).__name__ if failure is not None else "error",
        )

    trace.on_request_start.append(start)
    trace.on_connection_queued_start.append(queued)
    trace.on_connection_create_start.append(connecting)
    trace.on_connection_create_end.append(ready)
    trace.on_connection_reuseconn.append(reused)
    trace.on_request_exception.append(exception)
    return trace


@register_provider_adapter(
    "vllm_rerank",
    "VLLM Rerank 适配器",
    provider_type=ProviderType.RERANK,
)
class VLLMRerankProvider(RerankProvider):
    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)
        self.provider_config = provider_config
        self.provider_settings = provider_settings
        self.auth_key = provider_config.get("rerank_api_key", "")
        self.base_url = provider_config.get("rerank_api_base", "http://127.0.0.1:8000")
        self.base_url = self.base_url.rstrip("/")
        self.api_suffix = provider_config.get("rerank_api_suffix", "/v1/rerank")
        if self.api_suffix is None:
            self.api_suffix = "/v1/rerank"
        if self.api_suffix and not self.api_suffix.startswith("/"):
            self.api_suffix = "/" + self.api_suffix
        self.timeout = provider_config.get("timeout", 20)
        self.model = provider_config.get("rerank_model", "BAAI/bge-reranker-base")

        h = self.request_headers.copy()
        if self.auth_key:
            h["Authorization"] = f"Bearer {self.auth_key}"
        connector = aiohttp.TCPConnector(
            limit=16,
            limit_per_host=8,
            keepalive_timeout=120.0,
            enable_cleanup_closed=True,
        )
        self.client = aiohttp.ClientSession(
            connector=connector,
            headers=h,
            trace_configs=[_connection_trace()],
            timeout=aiohttp.ClientTimeout(total=self.timeout),
        )

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int | None = None,
    ) -> list[RerankResult]:
        if not documents:
            return []

        payload = {
            "query": query,
            "documents": documents,
            "model": self.model,
        }
        if top_n is not None:
            payload["top_n"] = top_n
        assert self.client is not None
        rerank_url = f"{self.base_url}{self.api_suffix}"
        timing = get_turn_timing()

        def _now_ns() -> int:
            if timing is not None:
                try:
                    return timing.now_ns()
                except Exception:
                    pass
            return time.monotonic_ns()

        t_start_ns = _now_ns()
        t_headers_ns: int | None = None
        t_body_done_ns: int | None = None
        t_decoded_ns: int | None = None
        status_label = "error"
        phase = "headers"
        request_submitted = False
        response_received = False
        schema_parsed = False
        req_trace: dict = {"phase": "dispatch", "reused": None, "ready_ms": None}
        post_kwargs: dict = {"json": payload}
        if isinstance(self.client, aiohttp.ClientSession):
            post_kwargs["trace_request_ctx"] = req_trace
        try:
            request_submitted = True
            async with self.client.post(
                rerank_url,
                **post_kwargs,
            ) as response:
                t_headers_ns = _now_ns()
                status_label = str(response.status)
                phase = "body"
                response.raise_for_status()
                if callable(getattr(response, "read", None)):
                    raw_body = await response.read()
                    t_body_done_ns = _now_ns()
                    response_received = True
                    phase = "decode"
                    try:
                        response_data = json.loads(raw_body)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        status_label = "contract_violation"
                        raise
                else:
                    response_data = await response.json()
                    t_body_done_ns = _now_ns()
                    response_received = True
                t_decoded_ns = _now_ns()

            phase = "validate"
            if not isinstance(response_data, dict):
                status_label = "contract_violation"
                raise ValueError("Rerank API response must be a JSON object")

            results = response_data.get("results")
            if not isinstance(results, list) or not results:
                status_label = "contract_violation"
                raise ValueError(
                    "Rerank API response must contain a non-empty 'results' list"
                )

            try:
                parsed = [
                    RerankResult(
                        index=result["index"],
                        relevance_score=result["relevance_score"],
                    )
                    for result in results
                ]
            except (KeyError, TypeError) as exc:
                status_label = "contract_violation"
                raise ValueError("Rerank API returned invalid result data") from exc
            # Adapter stage ends at schema parsing only; business validity
            # (bounds, uniqueness, finite numeric scores) is owned by vector_reads.
            schema_parsed = True
            status_label = "schema_parsed"
            return parsed
        except BaseException as exc:
            if status_label != "contract_violation":
                status_label = type(exc).__name__
            raise
        finally:
            t_end_ns = _now_ns()
            headers_ms = (
                (t_headers_ns - t_start_ns) / 1e6 if t_headers_ns is not None else None
            )
            body_ms = (
                (t_body_done_ns - t_headers_ns) / 1e6
                if t_headers_ns is not None and t_body_done_ns is not None
                else None
            )
            decode_ms = (
                (t_decoded_ns - t_body_done_ns) / 1e6
                if t_body_done_ns is not None and t_decoded_ns is not None
                else None
            )
            total_ms = (t_end_ns - t_start_ns) / 1e6
            if timing is not None and timing.enabled:
                try:
                    timing.record_rerank_transport(headers_ms, body_ms)
                    if request_submitted:
                        timing.record_counter("rerank_http_requests")
                    if response_received:
                        timing.record_counter("rerank_response_received")
                    if schema_parsed:
                        timing.record_counter("rerank_schema_parsed")
                    else:
                        timing.record_counter(f"rerank_http_err_{status_label}")
                        timing.record_counter(f"rerank_fail_phase_{phase}")
                    if req_trace.get("reused") is True:
                        timing.record_counter("rerank_conn_reused")
                    elif req_trace.get("reused") is False:
                        timing.record_counter("rerank_conn_new")
                except Exception:
                    pass
            if total_ms >= 500 or not schema_parsed:
                logger.info(
                    "Rerank HTTP phase=%s conn_phase=%s reused=%s ready_ms=%s headers_ms=%d body_ms=%d decode_ms=%d "
                    "elapsed_ms=%d result=%s",
                    phase,
                    req_trace.get("phase"),
                    req_trace.get("reused"),
                    req_trace.get("ready_ms"),
                    -1 if headers_ms is None else round(headers_ms),
                    -1 if body_ms is None else round(body_ms),
                    -1 if decode_ms is None else round(decode_ms),
                    round(total_ms),
                    status_label,
                )

    async def terminate(self) -> None:
        """关闭客户端会话"""
        if self.client:
            await self.client.close()
            self.client = None
