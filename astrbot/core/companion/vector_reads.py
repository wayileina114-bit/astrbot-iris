"""Configured original-provider vector computations, not a second model runtime."""

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field

from sqlalchemy import func, literal_column, select

from astrbot import logger
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.exceptions import NumericPreparationPermissionChanged
from astrbot.core.platform.astr_message_event import current_message_event
from astrbot.core.provider.entities import TokenUsage
from astrbot.core.provider.provider import EmbeddingProvider, RerankProvider
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.utils.shared_reads import SharedReads
from astrbot.core.utils.turn_timing import get_turn_timing

from .actions import ActionAuthorizationDenied, HostActions, in_post_settlement_auth
from .evidence import PreparedCompanionInput
from .settings import capability_enabled, configured_flag
from .vector_codec import checked_embedding_receipt
from .vector_index import MemoryVectorIndex


@dataclass(slots=True)
class _EmbeddingWindow:
    deadline: float = math.inf
    timed_out: bool = False


@dataclass(slots=True)
class _EmbeddingAction:
    window: _EmbeddingWindow = field(default_factory=_EmbeddingWindow)


@dataclass(slots=True)
class EmbeddingAttempt:
    """Follow one action and its numeric read without linking waiters."""

    action: _EmbeddingAction = field(default_factory=_EmbeddingAction)

    def provider_timeout(self) -> bool:
        """Snapshot the provider state before any further awaits."""
        window = self.action.window
        return window.timed_out or time.monotonic() >= window.deadline


recall_embedding_attempt = ContextVar("recall_embedding_attempt", default=None)


class _NumericProviderAdmissionChanged(ValueError):
    """The selected numeric provider changed before any external submission."""


try:
    import numpy as np
except Exception:
    np = None


def to_readonly_f32_vector(values):
    """Convert finite nonzero 1D coordinates to a read-only float32 array, or None."""
    if np is None or not values:
        return None
    try:
        arr = np.asarray(values, dtype=np.float32)
    except (TypeError, ValueError):
        return None
    if arr.ndim != 1 or arr.size == 0 or not np.all(np.isfinite(arr)) or not np.any(arr != 0.0):
        return None
    arr = np.ascontiguousarray(arr, dtype=np.float32)
    arr.setflags(write=False)
    return arr


def cosine_scores_f32(matrix_f32, query_values, *, normalized_matrix=None):
    """Compute vectorized float32 cosine similarities; returns None if unavailable/invalid."""
    if np is None or matrix_f32 is None or query_values is None:
        return None
    try:
        mat = normalized_matrix if normalized_matrix is not None else matrix_f32
        if not isinstance(mat, np.ndarray) or mat.ndim != 2 or mat.shape[0] == 0:
            return None
        q = np.asarray(query_values, dtype=np.float32)
        if q.ndim != 1 or q.shape[0] != mat.shape[1] or not np.all(np.isfinite(q)):
            return None
        q_norm = float(np.linalg.norm(q))
        if not q_norm or not math.isfinite(q_norm):
            return None
        q_unit = q / np.float32(q_norm)
        if normalized_matrix is None:
            if not np.all(np.isfinite(mat)):
                return None
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            safe = np.where((norms > 0.0) & np.isfinite(norms), norms, 1.0)
            normed = mat / safe
            zero_mask = (norms[:, 0] <= 0.0) | ~np.isfinite(norms[:, 0])
            if np.any(zero_mask):
                normed[zero_mask] = 0.0
            scores = normed @ q_unit
        else:
            scores = mat @ q_unit
        return np.where(np.isfinite(scores), scores, np.float32("nan"))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class QueryVector:
    """Immutable numeric result; it contains no memory candidates or access grants."""

    provider_id: str
    configuration_hash: str
    values: tuple[float, ...]


def _record_numeric_read(identity, outcome):
    """Count only known mechanical operations, never owner or request identifiers."""
    if not isinstance(identity, tuple) or not identity:
        return
    kind = identity[0]
    if (
        type(kind) is str
        and kind in ("embedding", "rerank")
        and outcome in ("hit", "miss", "join")
    ):
        timing = get_turn_timing()
        if (
            timing is not None
            and timing.enabled
            and not getattr(timing, "sealed", False)
        ):
            timing.record_counter(f"numeric_{kind}_{outcome}")


class CompanionVectorReads:
    """Reuse exact computations under original configuration and client lifetimes."""

    def __init__(self, context, *, configuration=None):
        self.context = context
        self.reads = SharedReads(observer=_record_numeric_read)
        self._embedding_consumers = {}
        self._embedding_attempts = {}
        self._rerank_consumers = {}
        self._producers = set()
        self._producer_close = None
        self._closed = False
        self.indexer = MemoryVectorIndex(context, self, configuration=configuration)

    def _route(self, kind):
        """Select the current configured provider without silently switching models.

        Args:
            kind: Embedding or rerank operation.

        Returns:
            Original provider instance, configuration fingerprint, and timeout; None
            when disabled or the explicitly configured provider is unavailable.

        Raises:
            ValueError: Original configuration or provider type is invalid.
            RuntimeError: This lifecycle owner is closed.
        """
        if self._closed:
            raise RuntimeError("Companion vector reads are closed")
        configuration = getattr(self.context, "companion_configuration", {})
        if not capability_enabled(configuration, "memory"):
            return None
        if not isinstance(configuration, Mapping) or not isinstance(
            configuration.get("memory", {}), Mapping
        ):
            raise ValueError("Original memory configuration is unavailable")
        configuration = configuration.get("memory", {})
        retrieval, advanced = (
            configuration.get("retrieval", {}),
            configuration.get("retrieval_advanced", {}),
        )
        if not isinstance(retrieval, Mapping) or not isinstance(advanced, Mapping):
            raise ValueError("Invalid original vector retrieval configuration")
        if kind == "embedding" and not configured_flag(
            configuration, "retrieval", "embedding_enabled", False
        ):
            return None
        mode = retrieval.get("mode", "auto")
        if mode not in {"auto", "basic", "rerank"}:
            raise ValueError("Invalid configured retrieval mode")
        if kind == "rerank" and mode == "basic":
            return None
        selected = retrieval.get(kind + "_provider_id", "")
        if not isinstance(selected, str):
            raise ValueError("Invalid configured vector provider identity")
        selected = selected.strip()
        expected = EmbeddingProvider if kind == "embedding" else RerankProvider
        if selected:
            provider = self.context.get_provider_by_id(selected)
        else:
            if kind == "rerank" and mode != "auto":
                return None
            providers = (
                self.context.get_all_embedding_providers()
                if kind == "embedding"
                else getattr(self.context.provider_manager, "rerank_provider_insts", ())
            )
            provider = next(
                (item for item in providers if isinstance(item, expected)), None
            )
        if provider is None:
            return None
        if not isinstance(provider, expected):
            raise ValueError(
                "Configured vector provider has a different operation type"
            )
        fingerprint = self.provider_fingerprint(provider)
        timeout = advanced.get(
            kind + "_timeout_ms", 5000 if kind == "embedding" else 1200
        )
        if type(timeout) is not int or timeout < 0:
            raise ValueError("Invalid configured vector operation timeout")
        return provider, fingerprint, timeout

    @staticmethod
    def provider_fingerprint(provider):
        """Identify exact original configuration without exposing credentials.

        Args:
            provider: Original registered embedding or rerank provider instance.

        Returns:
            Credential-private configuration/model/header digest used by all
            mechanical consumers, independently of their access policies.
        """
        return hashlib.sha256(
            json.dumps(
                [
                    provider.provider_config,
                    provider.get_model(),
                    getattr(provider, "request_headers", {}),
                ],
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()

    async def _perform(
        self,
        event,
        kind,
        route,
        query,
        documents=(),
        top_n=None,
        *,
        route_reader=None,
        stat_service=None,
        embedding_window=None,
    ):
        """Measure exactly one original request and validate its complete result.

        Args:
            event: Actual current account/window/persona.
            kind: Embedding or rerank operation.
            route: Original instance/configuration snapshot selected before sharing.
            query: Exact original query.
            documents: Exact caller-authorized documents in original order.
            top_n: Requested rerank result count.
            route_reader: Optional trusted live mechanical provider route. The
                caller separately validates its capability/source authorization.
            stat_service: Actual producer's service label for the one usage row.
            embedding_window: Live embedding boundary, excluding local verification.

        Returns:
            Immutable numeric results only, with no permission decision.

        Raises:
            ValueError: Provider changed or returned invalid/incomplete results.
            Exception: Original provider error, without retries or model fallback.
        """
        provider, fingerprint, timeout = route
        current = route_reader() if route_reader else self._route(kind)
        if current is None or current[0] is not provider or current[1] != fingerprint:
            raise _NumericProviderAdmissionChanged(
                "Vector provider changed before request admission"
            )
        started, usage, status = time.time(), None, "error"
        try:
            with_usage = getattr(provider, "get_embedding_with_usage", None)
            if kind == "embedding":
                operation = (
                    with_usage(query)
                    if callable(with_usage)
                    else provider.get_embedding(query)
                )
            else:
                operation = provider.rerank(query, list(documents), top_n=top_n)
            if embedding_window is not None and timeout:
                embedding_window.deadline = time.monotonic() + timeout / 1000
            # Pooled socket callbacks can outlive the numeric request. Keep job
            # and timing context, but leave the chat history with the caller.
            event_token = current_message_event.set(None)
            try:
                result = (
                    await asyncio.wait_for(operation, timeout / 1000)
                    if timeout
                    else await operation
                )
            except TimeoutError:
                if embedding_window is not None:
                    embedding_window.timed_out = True
                raise
            finally:
                current_message_event.reset(event_token)
                if embedding_window is not None:
                    embedding_window.deadline = math.inf
            if kind == "embedding" and callable(with_usage):
                result, usage = result
            current = route_reader() if route_reader else self._route(kind)
            if (
                current is None
                or current[0] is not provider
                or current[1] != fingerprint
            ):
                raise ValueError("Vector provider changed during the request")
            if kind == "embedding":
                if (
                    not isinstance(result, (list, tuple))
                    or not result
                    or any(
                        type(value) not in {int, float} or not math.isfinite(value)
                        for value in result
                    )
                ):
                    raise ValueError("Invalid embedding vector")
                values = tuple(map(float, result))
                if not any(values) or (
                    provider.get_dim() and len(values) != provider.get_dim()
                ):
                    raise ValueError("Embedding vector dimension or norm is invalid")
                result = QueryVector(
                    str(provider.provider_config["id"]), fingerprint, values
                )
            else:
                timing = get_turn_timing(event)
                track_timing = timing is not None and timing.enabled
                values, seen = [], set()
                try:
                    for item in result:
                        if (
                            type(item.index) is not int
                            or not 0 <= item.index < len(documents)
                            or item.index in seen
                            or type(item.relevance_score) not in {int, float}
                            or not math.isfinite(item.relevance_score)
                        ):
                            raise ValueError("Invalid rerank result indices or scores")
                        seen.add(item.index)
                        values.append((item.index, float(item.relevance_score)))
                    expected_min = (
                        len(documents)
                        if top_n is None
                        else min(top_n, len(documents))
                    )
                    if not values or len(values) < expected_min:
                        raise ValueError("Rerank result count mismatch")
                except Exception:
                    if track_timing:
                        try:
                            timing.record_counter("rerank_business_invalid", 1)
                        except Exception:
                            pass
                    raise
                if track_timing:
                    try:
                        timing.record_counter("rerank_business_valid", 1)
                    except Exception:
                        pass
                result = tuple(values)
            status = "completed"
            return result
        finally:
            stats_payload = {
                "token_usage": (usage or TokenUsage()).__dict__.copy(),
                "usage_unknown": usage is None,
                "start_time": started,
                "end_time": time.time(),
                "service": stat_service or "memory_" + kind,
            }
            try:
                enqueue = getattr(self.context._db, "enqueue_provider_stat", None)
                if callable(enqueue):
                    enqueued = enqueue(
                        umo=event.unified_msg_origin,
                        provider_id=str(provider.provider_config["id"]),
                        provider_model=provider.get_model(),
                        agent_type="plugin",
                        status=status,
                        stats=stats_payload,
                    )
                    if not enqueued:
                        logger.warning("Vector provider stats queue full; row dropped")
                else:
                    await self.context._db.insert_provider_stat(
                        umo=event.unified_msg_origin,
                        provider_id=str(provider.provider_config["id"]),
                        provider_model=provider.get_model(),
                        agent_type="plugin",
                        status=status,
                        stats=stats_payload,
                    )
            except Exception as exc:
                logger.warning(
                    "Persist vector provider stats failed (%s)", type(exc).__name__
                )

    async def _preparation(self, event, prepared=None):
        """Read exact native input authority without granting access from a cache.

        Args:
            event: Actual original source-owning consumer.
            prepared: Previously frozen input to recheck, or None to freeze it.

        Returns:
            Current immutable source evidence, including original context sources.

        Raises:
            ValueError: The input, source, owner or selected persona changed.
        """
        authority = self.context.companion
        domain = authority.domain(event)
        if prepared is None:
            prepared = event.get_extra("_companion_prepared")
        if not isinstance(prepared, PreparedCompanionInput):
            grant = event.get_extra("companion_technical_wake")
            original = event.get_extra("provider_request")
            references = getattr(original, "context_source_ids", ())
            prepared = (
                await authority.prepare_wake(event, grant)
                if grant is not None
                else await authority.prepare(
                    event, source_ids=tuple(identity for identity, _ in references)
                )
            )
            revisions = {
                source.message_id: source.revision for source in prepared.sources
            }
            if any(
                revisions.get(identity) != revision for identity, revision in references
            ):
                raise ValueError("Numeric preparation source revision changed")
        if prepared.domain != domain:
            raise ValueError("Numeric preparation source domain changed")
        # Delivery visibility and execution grants can change without a
        # database commit. Reuse raw source rows, never an earlier verdict.
        async with authority._feedback_transaction(
            event, prepared, [], read_only=True, check_all_sources=True
        ):
            pass
        if (
            self._closed
            or authority.domain(event) != domain
            or getattr(self.context, "companion_vectors", self) is not self
        ):
            raise ValueError("Numeric preparation source owner changed")
        return prepared

    async def _prepared_perform(
        self,
        event,
        kind,
        route,
        query,
        documents=(),
        top_n=None,
        *,
        compute,
        authorize,
        consumer_current,
        consumer_waiting,
        route_reader=None,
        prepared=None,
        _on_self_post_verified=None,
        embedding_attempt=None,
    ):
        """Retain numeric preparation in the existing source-bound action ledger.

        Args:
            event: Actual source-owning consumer selected by the shared producer.
            kind: Embedding or rerank preparation.
            route: Exact original provider instance, configuration and timeout.
            query: Complete original input, never persisted in the intent.
            documents: Complete caller-authorized documents in original order.
            top_n: Original requested rerank count.
            compute: Original shared numeric computation, which may already have
                a validated complete in-memory result from an index consumer.
            authorize: Fresh shared-consumer admission check.
            consumer_current: Synchronous final check of the consumers admitted
                before awaited source/receipt reads.
            consumer_waiting: Whether any waiter still needs this exact computation.
            route_reader: Original live route resolver.
            prepared: Already verified source evidence for this exact consumer.
            embedding_attempt: This waiter's observation of a live embedding job.

        Returns:
            Complete immutable numeric results; receipts grant no source access.

        Raises:
            ValueError: Current source, owner or configuration is unavailable.
            RuntimeError: An earlier submission is unresolved or rejected.
            NumericPreparationPermissionChanged: Authorization denied submission.
            Exception: The original provider failed, after its receipt is settled.
        """
        actions = getattr(self.context, "companion_actions", None)
        if actions is None:
            # Standalone numeric utility callers have no native durable owner.
            return await compute()
        if not isinstance(actions, HostActions):
            raise ValueError("Original numeric preparation owner is unavailable")
        authority = self.context.companion
        domain = authority.domain(event)
        if prepared is None:
            prepared = await self._preparation(event)
        scope = authority.sources._scope(event)
        account = json.dumps(
            json.loads(scope)[:3], ensure_ascii=False, separators=(",", ":")
        )
        logical = hashlib.sha256(
            json.dumps(
                [
                    kind,
                    scope,
                    prepared.current_id,
                    next(
                        (
                            source.revision
                            for source in prepared.sources
                            if source.message_id == prepared.current_id
                        ),
                        None,
                    ),
                    query,
                    documents,
                    top_n,
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        provider, signature, _timeout = route
        request = {
            "kind": "source_numeric_preparation_v2",
            "operation": kind,
            "identity": logical,
            "configuration": signature,
        }
        namespace = "numeric_" + kind
        encoded = json.dumps(
            request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        current = route_reader or (lambda: self._route(kind))
        # Bind lookup values, but keep the constant JSON paths visible to SQLite's
        # expression index.
        request_kind = func.json_extract(
            ExternalActionJob.request, literal_column("'$.kind'")
        )
        request_identity = func.json_extract(
            ExternalActionJob.request, literal_column("'$.identity'")
        )
        legacy_input = request_kind == "source_numeric_preparation_v1"
        exact_input = (request_kind == "source_numeric_preparation_v2") & (
            request_identity == logical
        )

        def same_input(job):
            recorded = json.loads(job.request)
            if recorded.get("kind") == "source_numeric_preparation_v2":
                return recorded.get("identity") == logical
            if recorded.get("kind") != "source_numeric_preparation_v1":
                return False
            previous_refs = json.loads(job.source_refs)
            trigger = next(
                (
                    [source.message_id, source.revision]
                    for source in prepared.sources
                    if source.message_id == prepared.current_id
                ),
                None,
            )
            if trigger is not None and trigger not in previous_refs:
                return False
            previous_logical = hashlib.sha256(
                json.dumps(
                    [
                        kind,
                        scope,
                        prepared.current_id,
                        sorted(previous_refs),
                        query,
                        documents,
                        top_n,
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            return recorded.get("identity") == previous_logical

        def denial():
            return (
                False
                if consumer_waiting()
                else ActionAuthorizationDenied.NO_ACTIVE_CONSUMER
            )

        post_check = False

        async def permitted(_event=event, _request=None):
            while (
                not self._closed
                and not actions._closed
                and getattr(self.context, "companion_actions", None) is actions
                and getattr(self.context, "companion_vectors", self) is self
                and authority.domain(event) == domain
                and (_request is None or _request == request)
            ):
                if not await authorize():
                    return denial()
                async with authority._feedback_transaction(
                    event, prepared, [], read_only=True, check_all_sources=True
                ) as (session, _evidence):
                    if previous is None and not post_check and not in_post_settlement_auth():
                        unresolved_base = select(
                            ExternalActionJob.request, ExternalActionJob.source_refs
                        ).where(
                            ExternalActionJob.account == account,
                            ExternalActionJob.namespace == namespace,
                            ExternalActionJob.fingerprint != fingerprint,
                            ExternalActionJob.state.in_(["requested", "unknown"]),
                            func.json_valid(ExternalActionJob.request),
                        )
                        # Split legacy and exact lookups with UNION ALL so SQLite
                        # can satisfy json_valid(request) via ix_numeric_receipt_candidate.
                        unresolved_matches = (
                            unresolved_base.where(legacy_input)
                            .union_all(unresolved_base.where(exact_input))
                            .subquery()
                        )
                        unresolved = await session.execute(select(unresolved_matches))
                        if any(same_input(job) for job in unresolved):
                            return ActionAuthorizationDenied.UNRESOLVED_SUBMISSION
                actual = current()
                if (
                    self._closed
                    or actions._closed
                    or getattr(self.context, "companion_actions", None) is not actions
                    or getattr(self.context, "companion_vectors", self) is not self
                    or authority.domain(event) != domain
                    or actual is None
                    or actual[0] is not provider
                    or actual[1] != signature
                ):
                    return False
                if consumer_current():
                    if post_check and _on_self_post_verified is not None:
                        _on_self_post_verified()
                    return True
                # The selected waiter left during the database read. Another
                # waiter must pass both authorization and the source check.
            return False

        async with authority.database.get_db() as session:
            acknowledged = select(
                ExternalActionJob.job_id,
                ExternalActionJob.request,
                ExternalActionJob.source_refs,
                ExternalActionJob.created_at,
            ).where(
                ExternalActionJob.account == account,
                ExternalActionJob.namespace == namespace,
                ExternalActionJob.state == "acknowledged",
                func.json_valid(ExternalActionJob.request),
                func.json_extract(
                    ExternalActionJob.request, literal_column("'$.configuration'")
                )
                == signature,
            )
            # Separate index lookups for old source lists and exact current identities.
            matches = (
                acknowledged.where(legacy_input)
                .union_all(acknowledged.where(exact_input))
                .subquery()
            )
            candidates = await session.execute(
                select(matches).order_by(matches.c.created_at)
            )
            matched_jobs = [job for job in candidates if same_input(job)]
            if kind == "embedding" and len(matched_jobs) > 1:
                pruned_flags = dict(
                    (
                        await session.execute(
                            select(
                                ExternalActionJob.job_id,
                                func.json_extract(
                                    ExternalActionJob.receipt,
                                    literal_column("'$.pruned'"),
                                ),
                            ).where(
                                ExternalActionJob.job_id.in_(
                                    [job.job_id for job in matched_jobs]
                                ),
                                func.json_valid(ExternalActionJob.receipt),
                            )
                        )
                    ).all()
                )
                previous = next(
                    (
                        job
                        for job in matched_jobs
                        if pruned_flags.get(job.job_id) not in (1, True)
                    ),
                    matched_jobs[0],
                )
            else:
                previous = matched_jobs[0] if matched_jobs else None
            stored_receipt = (
                await session.scalar(
                    select(ExternalActionJob.receipt).where(
                        ExternalActionJob.job_id == previous.job_id
                    )
                )
                if previous is not None
                else None
            )
        receipt = json.loads(stored_receipt) if stored_receipt else None
        if previous is not None and (
            not isinstance(receipt, dict) or receipt.get("state") != "acknowledged"
        ):
            raise ValueError("Invalid stored numeric receipt")
        pruned_receipt = (
            kind == "embedding" and receipt is not None and "pruned" in receipt
        )
        if pruned_receipt:
            checked_embedding_receipt(receipt)
            receipt = None
            previous = None
        failure = None
        if receipt is None:
            # The action owner checks permitted before claiming and before submission.

            def register(task):
                if embedding_attempt is not None:
                    embedding_attempt.action = self._embedding_owner(
                        task, embedding_attempt.action
                    )
                if task not in self._producers:
                    self._producers.add(task)
                    task.add_done_callback(self._producers.discard)
                    active_event_registry.register_background_task(event, task)

            async def perform():
                nonlocal failure
                # The shared-read scope ends with its last waiter. No external
                # computation has started at this point.
                if not consumer_waiting():
                    return {
                        "state": "not_submitted",
                        "reason": ActionAuthorizationDenied.NO_ACTIVE_CONSUMER.value,
                    }
                try:
                    result = await compute()
                except (
                    NumericPreparationPermissionChanged,
                    _NumericProviderAdmissionChanged,
                ):
                    return {
                        "state": "not_submitted",
                        "reason": "permission_changed"
                        if consumer_waiting()
                        else ActionAuthorizationDenied.NO_ACTIVE_CONSUMER.value,
                    }
                except Exception as error:
                    failure = error
                    receipt = {"state": "unknown", "retry_allowed": False}
                    if isinstance(error, TimeoutError) and (
                        embedding_attempt is None
                        or embedding_attempt.provider_timeout()
                    ):
                        receipt["reason"] = "provider_timeout"
                    return receipt
                return {
                    "state": "acknowledged",
                    "values": result.values if kind == "embedding" else result,
                }

            async def recompute_pruned():
                # numeric_embedding is read-only computation; recompute without
                # mutating the archived/pruned action ledger receipt.
                if embedding_attempt is not None:
                    # Each waiter starts its own action, possibly sharing a new read.
                    embedding_attempt.action = _EmbeddingAction()
                auth = await permitted()
                if auth == ActionAuthorizationDenied.UNRESOLVED_SUBMISSION:
                    raise NumericPreparationPermissionChanged(
                        "Numeric preparation has an unresolved submission"
                    )
                if auth is not True:
                    raise NumericPreparationPermissionChanged(
                        "Numeric preparation permission changed"
                    )
                task = asyncio.create_task(perform())
                try:
                    register(task)
                    return await task
                except BaseException:
                    if not task.done():
                        task.cancel()
                    raise

            if pruned_receipt:
                receipt = await recompute_pruned()
            else:
                receipt = await actions.run(
                    event,
                    prepared,
                    namespace,
                    request,
                    perform,
                    authorize=permitted,
                    retry_not_submitted=True,
                    register_task=register,
                )
                if (
                    kind == "embedding"
                    and failure is None
                    and isinstance(receipt, dict)
                    and receipt.get("state") == "acknowledged"
                    and "pruned" in receipt
                ):
                    checked_embedding_receipt(receipt)
                    receipt = await recompute_pruned()
        if failure is not None:
            raise failure
        state = receipt.get("state", "unknown")
        if (
            receipt.get("reason")
            == ActionAuthorizationDenied.UNRESOLVED_SUBMISSION.value
        ):
            raise NumericPreparationPermissionChanged(
                "Numeric preparation has an unresolved submission"
            )
        if state == "permission_denied" or (
            state == "not_submitted"
            and receipt.get("reason")
            in {
                "permission_changed",
                ActionAuthorizationDenied.NO_ACTIVE_CONSUMER.value,
            }
        ):
            raise NumericPreparationPermissionChanged(
                "Numeric preparation permission changed"
            )
        if state != "acknowledged":
            # A second waiter on the same live action has no local failure.
            # Never start a new cooldown from an old stored receipt.
            if (
                state == "unknown"
                and receipt.get("reason") == "provider_timeout"
                and embedding_attempt is not None
                and embedding_attempt.provider_timeout()
            ):
                raise TimeoutError("Shared embedding provider timed out")
            raise RuntimeError("Numeric preparation " + state)
        post_check = True
        if not await permitted():
            raise ValueError("Numeric preparation source or permission changed")
        if kind == "embedding":
            receipt = checked_embedding_receipt(receipt)
        values = receipt.get("values")
        if kind == "embedding":
            if not values or (provider.get_dim() and len(values) != provider.get_dim()):
                raise ValueError("Invalid stored numeric vector")
            return QueryVector(
                str(provider.provider_config["id"]),
                signature,
                tuple(map(float, values)),
            )
        expected_min = (
            len(documents) if top_n is None else min(top_n, len(documents))
        )
        if (
            not isinstance(values, (tuple, list))
            or not values
            or len(values) < expected_min
            or any(
                not isinstance(row, (tuple, list))
                or len(row) != 2
                or type(row[0]) is not int
                or not 0 <= row[0] < len(documents)
                or type(row[1]) not in {int, float}
                or not math.isfinite(row[1])
                for row in values
            )
            or len({row[0] for row in values}) != len(values)
        ):
            raise ValueError("Invalid stored numeric rerank result")
        return tuple((index, float(score)) for index, score in values)

    async def query(
        self, event, query, *, authorize=None, authorize_result=None, durable=True
    ):
        """Reuse only the exact query vector, independently of recall authorization.

        Args:
            event: Actual original session and selected persona.
            query: Complete original search string.
            authorize: Optional trusted current consumer admission check.
            authorize_result: Optional trusted check before returning a query result.
            durable: False only for a native index builder which already owns
                its exact persistent paid-entry intent.

        Returns:
            Immutable QueryVector, or None for disabled/unavailable configuration.
        """

        prepared = (
            await self._preparation(event)
            if durable
            and getattr(self.context, "companion_actions", None) is not None
            and self._route("embedding") is not None
            else None
        )

        async def authorized():
            if (
                self._route("embedding") is None
                or authorize is not None
                and not await authorize()
            ):
                return False
            if prepared is not None:
                await self._preparation(event, prepared)
            return self._route("embedding") is not None

        async def result_authorized():
            if self._route("embedding") is None:
                return False
            if prepared is not None:
                await self._preparation(event, prepared)
            return await authorize_result()

        return await self.embedding_from(
            event,
            query,
            resolve=lambda: self._route("embedding"),
            authorize=authorized,
            authorize_result=result_authorized
            if authorize_result is not None
            else None,
            purpose="memory_embedding",
            durable=durable,
        )

    def _embedding_owner(self, task, state):
        """Share only the state of the exact action or numeric read task."""
        owner = self._embedding_attempts.get(task)
        if owner is not None:
            return owner
        if not task.done():
            self._embedding_attempts[task] = state
            task.add_done_callback(lambda t: self._embedding_attempts.pop(t, None))
        return state

    async def embedding_from(
        self,
        event,
        query,
        *,
        resolve,
        authorize,
        purpose,
        authorize_result=None,
        refresh_id=None,
        durable=False,
    ):
        """Share exact provider work across independently authorized consumers.

        Args:
            event: Actual current account/window/persona, never a tool override.
            query: Complete exact text supplied to the original embedding model.
            resolve: Trusted synchronous capability route returning the original
                provider, configuration fingerprint and timeout, or None.
            authorize: Trusted async source/capability check for this caller.
            purpose: Usage label for whichever valid consumer starts the one
                provider request. Cached numeric results add no second usage row.
            authorize_result: Optional trusted result-consumption check. Durable
                builders can retain a submitted known result after cancellation
                while their admission check still prevents new provider work.
            refresh_id: Trusted explicitly admitted operation identity. It
                separates a deliberate numeric refresh from ordinary cache reuse
                while retaining sharing within the same actual operation.
            durable: Retain source-bound query preparation in original HostActions.
                Index builders retain their existing entry-level owner instead.

        Returns:
            Immutable QueryVector or None for an unavailable initial route.

        Raises:
            ValueError: Input or this caller's authority/route changed.
            RuntimeError: The original lifecycle computation owner is closed.
        """
        domain = self.context.companion.domain(event)
        if refresh_id is not None and (
            not isinstance(refresh_id, str) or not refresh_id
        ):
            raise ValueError(
                "Explicit vector refresh requires an actual operation identity"
            )
        if not isinstance(query, str) or not query.strip():
            raise ValueError("Embedding query must be nonempty original text")
        if (
            not callable(resolve)
            or not callable(authorize)
            or authorize_result is not None
            and not callable(authorize_result)
            or not isinstance(purpose, str)
            or not purpose
        ):
            raise ValueError("Embedding requires actual trusted consumer ownership")
        route = resolve()
        if route is None:
            return None
        if not await authorize():
            raise ValueError("Embedding consumer permission changed")
        provider, fingerprint, timeout = route
        identity = (
            "embedding",
            id(provider),
            id(getattr(provider, "client", None)),
            fingerprint,
            hashlib.sha256(query.encode()).hexdigest(),
            timeout,
        )
        if refresh_id is not None:
            identity += ("explicit_refresh", refresh_id)
        key, waiter = (domain, identity), asyncio.current_task()
        attempt = (
            recall_embedding_attempt.get() if purpose == "memory_embedding" else None
        ) or EmbeddingAttempt()
        self._embedding_consumers.setdefault(key, {})[waiter] = (
            event,
            resolve,
            authorize,
            purpose,
        )

        def current_provider():
            actual = self.context.get_provider_by_id(provider.provider_config["id"])
            return (
                route
                if (
                    not self._closed
                    and actual is provider
                    and self.provider_fingerprint(provider) == fingerprint
                )
                else None
            )

        admitted = ()

        def consumer_current():
            for task, consumer in admitted:
                actual, resolver, _permitted, _service = consumer
                current = resolver()
                if (
                    not task.done()
                    and not task.cancelling()
                    and self._embedding_consumers.get(key, {}).get(task) is consumer
                    and self.context.companion.domain(actual) == domain
                    and current is not None
                    and current[0] is provider
                    and current[1] == fingerprint
                ):
                    return True
            return False

        async def choose():
            nonlocal admitted
            checked = set()
            while pending := [
                (task, consumer)
                for task, consumer in self._embedding_consumers.get(key, {}).items()
                if task not in checked
            ]:
                for task, consumer in pending:
                    checked.add(task)
                    actual, resolver, permitted, service = consumer
                    try:
                        current = resolver()
                        if (
                            task.done()
                            or task.cancelling()
                            or current is None
                            or current[0] is not provider
                            or current[1] != fingerprint
                            or self.context.companion.domain(actual) != domain
                            or not await permitted()
                        ):
                            continue
                        current = resolver()
                        if (
                            task.cancelling()
                            or self._embedding_consumers.get(key, {}).get(task)
                            is not consumer
                            or current is None
                            or current[0] is not provider
                            or current[1] != fingerprint
                            or self.context.companion.domain(actual) != domain
                        ):
                            continue
                    except (ValueError, RuntimeError, OSError):
                        continue
                    admitted = ((task, consumer),)
                    return actual, current, service
            admitted = ()
            return None

        async def authorized():
            return await choose() is not None

        async def generate():
            selected = await choose()
            if selected is None:
                if durable:
                    raise NumericPreparationPermissionChanged(
                        "No current embedding consumer before submission"
                    )
                raise ValueError("No current embedding consumer before submission")
            actual, current, service = selected
            selected_task = admitted[0][0] if admitted else None
            _emb_timing = get_turn_timing(actual)
            _emb_track = _emb_timing is not None and _emb_timing.enabled
            _emb_ns = _emb_timing.now_ns() if _emb_track else 0
            if _emb_track:
                try:
                    _emb_timing.record_counter("recall_embedding_submitted", 1)
                except Exception:
                    pass
            try:
                return await self._perform(
                    actual,
                    "embedding",
                    current,
                    query,
                    route_reader=current_provider,
                    stat_service=service,
                    embedding_window=attempt.action.window,
                )
            finally:
                if _emb_track:
                    try:
                        # U5 fix: never write late producer duration onto a
                        # cancelled, completed, or sealed waiter's TurnTiming.
                        owner_live = (
                            selected_task is None
                            or (not selected_task.done() and not selected_task.cancelling())
                        )
                        if owner_live and not getattr(_emb_timing, "sealed", False):
                            _emb_timing.record_span_duration(
                                "recall_embedding_http", _emb_ns, _emb_timing.now_ns()
                            )
                        else:
                            logger.debug(
                                "Embedding producer settled after waiter exit (elapsed_ms=%d)",
                                round(max(0, _emb_timing.now_ns() - _emb_ns) / 1_000_000),
                            )
                    except Exception:
                        pass

        async def compute():
            action = attempt.action

            def register(task):
                action.window = self._embedding_owner(task, action.window)

            return await self.reads.read(
                domain, identity, generate, register_task=register
            )

        try:
            async with self.reads.scope(domain):
                if durable:
                    result = await self._prepared_perform(
                        event,
                        "embedding",
                        route,
                        query,
                        compute=compute,
                        embedding_attempt=attempt,
                        authorize=authorized,
                        consumer_current=consumer_current,
                        consumer_waiting=lambda: any(
                            not task.done() and not task.cancelling()
                            for task in self._embedding_consumers.get(key, ())
                        ),
                        route_reader=current_provider,
                    )
                else:
                    result = await compute()
            current = resolve()
            if (
                current is None
                or current[0] is not provider
                or current[1] != fingerprint
                or self.context.companion.domain(event) != domain
                or not await (authorize_result or authorize)()
            ):
                raise ValueError(
                    "Vector provider or consumer changed before result consumption"
                )
            current = resolve()
            if (
                current is None
                or current[0] is not provider
                or current[1] != fingerprint
                or self.context.companion.domain(event) != domain
            ):
                raise ValueError("Vector provider changed before result consumption")
            return result
        finally:
            consumers = self._embedding_consumers.get(key)
            if consumers is not None:
                consumers.pop(waiter, None)
                if not consumers:
                    self._embedding_consumers.pop(key, None)

    async def rerank(self, event, query, documents, *, top_n=None, authorize=None):
        """Share numeric ordering for caller-authorized exact documents only.

        Args:
            event: Actual original session and selected persona.
            query: Exact search string.
            documents: Current authorized complete document texts; the caller must
                recheck permission before and after awaiting this computation.
            top_n: Optional requested count.
            authorize: Optional trusted current consumer admission/consumption check.

        Returns:
            Immutable index/score tuples, or None when disabled/unavailable.
        """
        domain = self.context.companion.domain(event)
        if (
            not isinstance(query, str)
            or not isinstance(documents, (list, tuple))
            or any(not isinstance(item, str) for item in documents)
            or (top_n is not None and (type(top_n) is not int or top_n < 1))
        ):
            raise ValueError("Invalid original rerank query or documents")
        documents = tuple(documents)
        route = self._route("rerank")
        if route is None or not documents:
            return None
        started_ns = time.monotonic_ns()
        timing = get_turn_timing(event)
        track_timing = timing is not None and timing.enabled
        prep_ms = None
        submitted_ns = finished_ns = None
        shared_wait = False
        outcome = "error"
        prepared = None
        if getattr(self.context, "companion_actions", None) is not None:
            prep_t0_ns = time.monotonic_ns()
            prepared = await self._preparation(event)
            prep_ms = round((time.monotonic_ns() - prep_t0_ns) / 1_000_000, 2)
            owner = self.context.companion
            original_authorize = authorize

            async def permitted():
                if original_authorize is not None and not await original_authorize():
                    return False
                await self._preparation(event, prepared)
                return True

            authorize = permitted
        provider, fingerprint, _timeout = route
        identity = (
            "rerank",
            id(provider),
            id(getattr(provider, "client", None)),
            fingerprint,
            hashlib.sha256(
                json.dumps(
                    [query, documents, top_n], ensure_ascii=False, separators=(",", ":")
                ).encode()
            ).hexdigest(),
        )
        key, waiter = (domain, identity), asyncio.current_task()
        self._rerank_consumers.setdefault(key, {})[waiter] = (event, authorize)

        admitted = ()
        last_self_check = False
        self_post_verified = False

        def mark_self_post_verified():
            nonlocal self_post_verified
            self_post_verified = last_self_check

        def consumer_current():
            current = self._route("rerank")
            return (
                current is not None
                and current[0] is provider
                and current[1] == fingerprint
                and any(
                    not task.done()
                    and not task.cancelling()
                    and self._rerank_consumers.get(key, {}).get(task) is consumer
                    and self.context.companion.domain(consumer[0]) == domain
                    for task, consumer in admitted
                )
            )

        async def choose(*, ledger_check=False):
            nonlocal admitted, last_self_check
            last_self_check = False
            checked = set()
            while pending := [
                (task, consumer)
                for task, consumer in self._rerank_consumers.get(key, {}).items()
                if task not in checked
            ]:
                for task, consumer in pending:
                    checked.add(task)
                    actual, permitted = consumer
                    consumer_permitted = permitted
                    try:
                        if task.done() or task.cancelling():
                            continue
                        # The action ledger validates this exact prepared input
                        # immediately after admission. Other waiters still need
                        # their own complete source checks.
                        if (
                            ledger_check
                            and task is waiter
                            and actual is event
                            and prepared is not None
                            and self.context.companion is owner
                            and permitted is authorize
                        ):
                            permitted = original_authorize
                        if permitted is not None and not await permitted():
                            continue
                        if (
                            task.cancelling()
                            or self._rerank_consumers.get(key, {}).get(task)
                            is not consumer
                            or self.context.companion.domain(actual) != domain
                        ):
                            continue
                    except (ValueError, RuntimeError, OSError):
                        continue
                    admitted = ((task, consumer),)
                    last_self_check = bool(
                        task is waiter
                        and actual is event
                        and prepared is not None
                        and self.context.companion is owner
                        and consumer_permitted is authorize
                    )
                    return actual
            admitted = ()
            last_self_check = False
            return None

        async def authorized():
            return await choose(ledger_check=True) is not None

        async def generate():
            actual = await choose()
            if actual is None:
                if getattr(self.context, "companion_actions", None) is not None:
                    raise NumericPreparationPermissionChanged(
                        "No current rerank consumer before submission"
                    )
                raise ValueError("No current rerank consumer before submission")
            nonlocal submitted_ns, finished_ns
            submitted_ns = time.monotonic_ns()
            try:
                return await self._perform(
                    actual, "rerank", route, query, documents, top_n
                )
            finally:
                finished_ns = time.monotonic_ns()

        try:
            async with self.reads.scope(domain):
                # Detect waiter reuse when another caller already owns this key.
                shared_wait = len(self._rerank_consumers.get(key, ())) > 1
                result = await self._prepared_perform(
                    event,
                    "rerank",
                    route,
                    query,
                    documents,
                    top_n,
                    compute=lambda: self.reads.read(domain, identity, generate),
                    authorize=authorized,
                    consumer_current=consumer_current,
                    consumer_waiting=lambda: any(
                        not task.done() and not task.cancelling()
                        for task in self._rerank_consumers.get(key, ())
                    ),
                    prepared=prepared,
                    _on_self_post_verified=mark_self_post_verified,
                )
            # Always re-verify this specific waiter's own authority before
            # returning a result; another waiter's admission never grants access.
            # Skip only when _prepared_perform just completed a full post-check
            # for this exact waiter (own authorize + own prepared, no substitute).
            if (
                authorize is not None
                and not (
                    self_post_verified
                    and not waiter.done()
                    and not waiter.cancelling()
                    and self.context.companion is owner
                )
                and not await authorize()
            ):
                outcome = "permission_changed"
                raise ValueError("Rerank consumer changed before result consumption")
            outcome = "ok"
        except NumericPreparationPermissionChanged:
            outcome = "permission_changed"
            raise
        except asyncio.CancelledError:
            outcome = (
                "cancelled_before_submit"
                if submitted_ns is None
                else "cancelled_after_submit"
            )
            raise
        except TimeoutError:
            outcome = "timeout_provider" if submitted_ns is not None else "timeout_prep"
            raise
        except ValueError:
            if outcome == "error":
                outcome = "invalid_result"
            raise
        finally:
            try:
                ended_ns = time.monotonic_ns()
                elapsed_ns = max(0, ended_ns - started_ns)
                total_ms = round(elapsed_ns / 1_000_000)
                submit_at_ms = (
                    -1
                    if submitted_ns is None
                    else round(max(0, submitted_ns - started_ns) / 1_000_000)
                )
                provider_ms = (
                    -1
                    if submitted_ns is None or finished_ns is None
                    else round(max(0, finished_ns - submitted_ns) / 1_000_000)
                )
                if elapsed_ns >= 1_000_000_000:
                    logger.info(
                        "Rerank path documents=%d total_ms=%d submit_at_ms=%d provider_ms=%d outcome=%s",
                        len(documents),
                        total_ms,
                        submit_at_ms,
                        provider_ms,
                        outcome,
                    )
                else:
                    logger.debug(
                        "Rerank path documents=%d total_ms=%d submit_at_ms=%d provider_ms=%d outcome=%s",
                        len(documents),
                        total_ms,
                        submit_at_ms,
                        provider_ms,
                        outcome,
                    )
                if track_timing:
                    timing.record_span_duration(
                        "rerank_call",
                        started_ns,
                        ended_ns,
                        hit_path=outcome,
                        counts={
                            "documents": len(documents),
                            "shared_wait": int(shared_wait),
                            "prep_ms": prep_ms if prep_ms is not None else -1,
                            "submit_at_ms": submit_at_ms,
                            "provider_ms": provider_ms,
                        },
                    )
            except Exception:
                pass
            finally:
                # Always release this waiter slot even if timing or logging raises.
                consumers = self._rerank_consumers.get(key)
                if consumers is not None:
                    consumers.pop(waiter, None)
                    if not consumers:
                        self._rerank_consumers.pop(key, None)
        current = self._route("rerank")
        if (
            current is None
            or current[0] is not provider
            or current[1] != fingerprint
            or self.context.companion.domain(event) != domain
        ):
            raise ValueError("Vector provider changed before result consumption")
        return result

    async def close(self):
        """Drain owned computations without closing original shared provider clients."""
        self._closed = True
        try:
            await self.indexer.close()
        finally:
            try:
                if self._producer_close is None:
                    tasks = tuple(self._producers)
                    for task in tasks:
                        task.cancel()
                    self._producer_close = asyncio.gather(
                        *tasks, return_exceptions=True
                    )
                drain = self._producer_close
                cancelled = False
                while not drain.done():
                    try:
                        await asyncio.shield(drain)
                    except asyncio.CancelledError:
                        cancelled = True
                drain.result()
            finally:
                try:
                    await self.reads.close()
                finally:
                    self._embedding_consumers.clear()
                    self._rerank_consumers.clear()
            if cancelled:
                raise asyncio.CancelledError
