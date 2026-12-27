"""Source-bound external effect ownership using the original host database."""

import asyncio
import copy
import hashlib
import json
import time
import uuid
from contextvars import ContextVar
from enum import Enum

from sqlalchemy import select, text, update

from astrbot.core import logger
from astrbot.core.db import run_idempotent_tx
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.utils.owned_media import compact_media_descriptor
from astrbot.core.utils.turn_timing import (
    get_turn_timing,
    register_write_lock_holder,
    release_write_lock_holder,
)

from .evidence import PreparedCompanionInput

_in_post_settlement_auth: ContextVar[bool] = ContextVar(
    "companion_actions_post_settlement_auth", default=False
)


def in_post_settlement_auth() -> bool:
    """Return True while HostActions.run verifies an already-settled receipt."""
    return _in_post_settlement_auth.get()


class ActionAuthorizationDenied(Enum):
    """A denied trusted authorization with a technical receipt reason."""

    NO_ACTIVE_CONSUMER = "no_active_consumer"
    UNRESOLVED_SUBMISSION = "unresolved_submission"

    def __bool__(self) -> bool:
        return False


def _permission_denied(authorization):
    receipt = {"state": "permission_denied"}
    if isinstance(authorization, ActionAuthorizationDenied):
        receipt["reason"] = authorization.value
    return receipt


class HostActions:
    """Own action intents and tasks without another tool loop, scheduler or provider."""

    def __init__(self, authority):
        self.authority = authority
        self.database = authority.database
        self._tasks = {}
        self._closed = False
        self._closing = None
        self._recovered = False
        self._recovery_lock = asyncio.Lock()
        self._current_job = ContextVar("host_action_job", default=None)

    @property
    def current_job_id(self):
        """Return this task's actual durable effect claim, without granting access."""
        return self._current_job.get()

    def _account(self, event) -> str:
        """Derive the canonical account scope JSON prefix for an event."""
        scope = self.authority.sources._scope(event)
        return json.dumps(
            json.loads(scope)[:3], ensure_ascii=False, separators=(",", ":")
        )

    async def recover(self):
        """Mark pre-owner submissions uncertain without executing any external action."""
        async with self._recovery_lock:
            if self._recovered:
                return
            try:

                async def _recover_tx(session):
                    await session.execute(
                        update(ExternalActionJob)
                        .where(ExternalActionJob.state == "requested")
                        .values(state="unknown", updated_at=time.time())
                    )

                await run_idempotent_tx(
                    self.database.AsyncSessionLocal,
                    _recover_tx,
                    op_tag="actions_recover",
                    budget_s=2.0,
                    max_attempts=5,
                )
            except Exception as exc:
                self._recovered = False
                logger.warning("HostActions recover failed (%s)", type(exc).__name__)
                raise
            self._recovered = True

    async def run(
        self,
        event,
        prepared,
        namespace,
        request,
        perform,
        *,
        authorize,
        accounting=None,
        retry_not_submitted=False,
        register_task=None,
    ):
        """Execute one actual intent at most once, with fresh consumer authorization.

        Args:
            event: Original host event owning the current source and persona.
            prepared: Immutable current input admitted by the source authority.
            namespace: Program-selected capability family.
            request: Complete exact business request, excluding model tool-call IDs.
            perform: Trusted zero-argument effect returning an explicit technical receipt.
            authorize: Trusted async capability policy, checked before and after work.
            accounting: Optional trusted local admit/settle callbacks. They use the
                original intent transactions and must not call external services.
            retry_not_submitted: Trusted opt-in for this exact unaccounted intent
                only after a durable receipt proves it was never submitted.
            register_task: Optional trusted synchronous lifecycle registration for
                the real producer, including its durable-admission awaits.

        Returns:
            An independent acknowledged/rejected/unknown receipt or access denial.

        Raises:
            ValueError: Namespace, request or host scope is invalid.
            RuntimeError: This lifecycle owner is closed.
            CancelledError: This waiter was cancelled; the effect owner is isolated.
        """
        if self._closed:
            raise RuntimeError("External action owner is closed")
        if (
            not isinstance(prepared, PreparedCompanionInput)
            or prepared.domain != self.authority.domain(event)
            or not isinstance(namespace, str)
            or not namespace
            or not isinstance(request, dict)
            or not request
            or not callable(perform)
            or not callable(authorize)
            or register_task is not None
            and not callable(register_task)
            or type(retry_not_submitted) is not bool
            or retry_not_submitted
            and accounting is not None
            or accounting is not None
            and (
                not callable(getattr(accounting, "admit", None))
                or not callable(getattr(accounting, "settle", None))
            )
        ):
            raise ValueError("Invalid external action request")
        encoded = json.dumps(
            request,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        request = json.loads(encoded)
        authorization = await authorize(event, request)
        if not authorization:
            return _permission_denied(authorization)
        if self._closed:
            raise RuntimeError("External action owner is closed")
        account = self._account(event)
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        identity = [
            account,
            namespace,
            prepared.domain,
            prepared.current_id,
            fingerprint,
        ]
        configured = event.get_extra("_companion_configured_action")
        if configured is not None:
            from .configured_actions import ConfiguredActionInput

            if isinstance(
                configured, ConfiguredActionInput
            ) and configured.owner.is_current(event, configured):
                # A persona switch cannot repeat an already submitted timer effect.
                identity = [
                    account,
                    namespace,
                    [
                        "configured",
                        configured.namespace,
                        configured.occurrence_id,
                        configured.scope,
                        configured.target_id,
                    ],
                    fingerprint,
                ]
        job_id = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        task = self._tasks.get(job_id)
        if task is None:
            task = asyncio.create_task(
                self._perform(
                    event,
                    prepared,
                    namespace,
                    account,
                    job_id,
                    fingerprint,
                    encoded,
                    perform,
                    authorize,
                    accounting,
                    retry_not_submitted,
                )
            )
            self._tasks[job_id] = task

            def finished(result):
                if self._tasks.get(job_id) is result:
                    self._tasks.pop(job_id, None)
                if not result.cancelled():
                    result.exception()

            task.add_done_callback(finished)
        if register_task is not None:
            register_task(task)
        result_id = await asyncio.shield(task)
        timing = get_turn_timing(event)
        track_timing = (
            namespace == "numeric_rerank" and timing is not None and timing.enabled
        )
        post_t0 = time.perf_counter_ns() if track_timing else 0
        auth_ms = -1.0
        status_ms = -1.0
        try:
            if result_id is None:
                return {"state": "permission_denied"}
            auth_t0 = time.perf_counter_ns() if track_timing else 0
            post_token = _in_post_settlement_auth.set(True)
            try:
                authorization = await authorize(event, request)
            finally:
                _in_post_settlement_auth.reset(post_token)
            if track_timing:
                auth_ms = round(max(0, time.perf_counter_ns() - auth_t0) / 1_000_000, 2)
            if not authorization:
                return _permission_denied(authorization)
            if not self._recovered:
                await self.recover()
            status_t0 = time.perf_counter_ns() if track_timing else 0
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN"))
                if getattr(session, "sync_session", None) is not None:
                    share = getattr(
                        self.authority.sources, "share_source_validation_rows", None
                    )
                    if callable(share):
                        share(session)
                result = await self._status_in_session(
                    session, event, result_id, for_run=True
                )
            if track_timing:
                status_ms = round(
                    max(0, time.perf_counter_ns() - status_t0) / 1_000_000, 2
                )
            if result.get("state") == "unavailable":
                result = {"state": "permission_denied"}
            return result
        finally:
            if track_timing:
                try:
                    timing.record_rerank_local(
                        "post_check", post_t0, time.perf_counter_ns()
                    )
                    timing.record_rerank_local("authorization", duration_ms=auth_ms)
                    timing.record_rerank_local("status", duration_ms=status_ms)
                except Exception:
                    pass

    async def _perform(
        self,
        event,
        prepared,
        namespace,
        account,
        job_id,
        fingerprint,
        encoded,
        perform,
        authorize,
        accounting,
        retry_not_submitted,
    ):
        """Commit a claim, release the database, execute once and settle actual evidence.

        Args:
            event: Actual current original event.
            prepared: Admitted source-bound input.
            namespace: Program-selected action family.
            account: Actual transport/instance/bot scope.
            job_id: Stable current intent identity.
            fingerprint: Exact canonical business-request hash.
            encoded: Private canonical request persisted with the intent.
            perform: Trusted effect callable with no implicit retry.
            authorize: Current feature policy, checked before external admission.
            accounting: Optional local resource accounting in these same transactions.
            retry_not_submitted: Reclaim only an exact definitely unsubmitted intent.

        Returns:
            The durable job ID or None when the current input was withdrawn.
        """
        await self.recover()
        token = uuid.uuid4().hex
        try:
            claim_token = register_write_lock_holder("actions_claim")
            try:
                async with self.authority._feedback_transaction(
                    event, prepared, []
                ) as (
                    session,
                    _evidence,
                ):
                    if self._closed:
                        return None
                    existing = await session.get(ExternalActionJob, job_id)
                    if existing is not None and (
                        not retry_not_submitted
                        or existing.state != "not_submitted"
                        or existing.account != account
                        or existing.namespace != namespace
                        or existing.domain != prepared.domain
                        or existing.fingerprint != fingerprint
                        or existing.request != encoded
                    ):
                        return existing.job_id
                    uncertain = (
                        (
                            await session.execute(
                                select(ExternalActionJob)
                                .where(
                                    ExternalActionJob.account == account,
                                    ExternalActionJob.namespace == namespace,
                                    ExternalActionJob.fingerprint == fingerprint,
                                    ExternalActionJob.state.in_(
                                        ["requested", "unknown"]
                                    ),
                                )
                                .order_by(ExternalActionJob.created_at)
                            )
                        )
                        .scalars()
                        .first()
                    )
                    if uncertain is not None:
                        return uncertain.job_id
                    now = time.time()
                    job = existing or ExternalActionJob(
                        job_id=job_id,
                        parent_job_id=self.current_job_id,
                        account=account,
                        namespace=namespace,
                        domain=prepared.domain,
                        fingerprint=fingerprint,
                        source_refs=json.dumps(
                            [
                                [source.message_id, source.revision]
                                for source in prepared.sources
                            ]
                        ),
                        request=encoded,
                        claim_token=token,
                        state="requested",
                        created_at=now,
                        updated_at=now,
                    )
                    if existing is not None:
                        job.claim_token = token
                        job.state, job.receipt = "requested", None
                        job.updated_at = now
                        job.source_refs = json.dumps(
                            [
                                [source.message_id, source.revision]
                                for source in prepared.sources
                            ]
                        )
                    if accounting is not None:
                        denial = await accounting.admit(session, event, prepared, job)
                        if denial is not None:
                            if (
                                not isinstance(denial, dict)
                                or denial.get("state") != "not_submitted"
                            ):
                                raise ValueError(
                                    "Local action accounting admission is invalid"
                                )
                            job.state = "not_submitted"
                            job.receipt = json.dumps(
                                denial,
                                ensure_ascii=False,
                                separators=(",", ":"),
                                allow_nan=False,
                            )
                            session.add(job)
                            return job_id
                    session.add(job)
            finally:
                release_write_lock_holder(claim_token)
        except ValueError:
            return None
        receipt = {"state": "unknown", "retry_allowed": False}
        encoded_receipt: str | None = None
        cancelled = False
        perform_started = False
        try:
            authorized = not self._closed and await authorize(
                event, json.loads(encoded)
            )
            if not authorized or self._closed:
                receipt = {"state": "not_submitted", "reason": "permission_changed"}
            else:
                active = self._current_job.set(job_id)
                try:
                    perform_started = True
                    outcome = await perform()
                finally:
                    self._current_job.reset(active)
                if isinstance(outcome, dict) and outcome.get("state") in {
                    "acknowledged",
                    "rejected",
                    "not_submitted",
                    "unknown",
                }:
                    receipt = copy.deepcopy(outcome)
                    encoded_receipt = json.dumps(
                        receipt,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                    if receipt["state"] == "unknown":
                        receipt["retry_allowed"] = False
                        encoded_receipt = None
                    if namespace in {"image_generation", "image_generation_item"}:
                        creation = receipt.get("creation")
                        resources = (
                            creation.get("resources") if isinstance(creation, dict) else None
                        )
                        if isinstance(resources, list):
                            encoded_receipt = None
                            try:
                                creation["resources"] = await asyncio.to_thread(
                                    lambda: [compact_media_descriptor(item) for item in resources]
                                )
                            except asyncio.CancelledError:
                                # The original acknowledged receipt is still complete.
                                cancelled = True
                            except Exception as exc:
                                # Compaction is optional. Never turn a confirmed
                                # submission into an unknown, quota-bearing action.
                                logger.warning(
                                    "Retaining original media receipt after compaction failed (%s)",
                                    type(exc).__name__,
                                )
        except BaseException as exc:
            encoded_receipt = None
            receipt = (
                {"state": "unknown", "retry_allowed": False}
                if perform_started
                else {"state": "not_submitted", "reason": "authorization_unavailable"}
            )
            if isinstance(exc, asyncio.CancelledError):
                cancelled = True
            elif not isinstance(exc, Exception):
                raise
        finally:
            async def _settle_job() -> None:
                async def _settle_tx(session) -> None:
                    job = await session.get(ExternalActionJob, job_id)
                    if job is None or job.claim_token != token or job.state != "requested":
                        raise ValueError("External action claim changed before settlement")
                    if accounting is not None:
                        await accounting.settle(session, job, receipt)
                    job.state = receipt["state"]
                    job.receipt = (
                        encoded_receipt
                        if encoded_receipt is not None and accounting is None
                        else json.dumps(
                            receipt,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            allow_nan=False,
                        )
                    )
                    job.updated_at = time.time()

                await run_idempotent_tx(
                    self.database.AsyncSessionLocal,
                    _settle_tx,
                    op_tag="actions_settle",
                    budget_s=2.0,
                    max_attempts=6,
                )

            if namespace == "numeric_rerank":
                settle_timing = get_turn_timing(event)
                settle_t0 = time.perf_counter_ns()
            else:
                settle_timing = None
            settlement = asyncio.create_task(_settle_job())
            try:
                await asyncio.shield(settlement)
            except asyncio.CancelledError:
                await asyncio.shield(settlement)
                cancelled = True
            if settle_timing is not None and settle_timing.enabled:
                try:
                    settle_timing.record_rerank_local(
                        "settle", settle_t0, time.perf_counter_ns()
                    )
                except Exception:
                    pass
        if cancelled:
            raise asyncio.CancelledError
        return job_id

    async def _status_in_session(
        self,
        session,
        event,
        job_id,
        *,
        namespace=None,
        for_run=False,
    ):
        """Read and verify one job inside an already-open read-only transaction."""
        domain = self.authority.domain(event)
        job = await session.get(ExternalActionJob, job_id)
        if job is None:
            return (
                {"state": "unknown", "retry_allowed": False}
                if for_run
                else {"state": "unavailable"}
            )
        if job.domain != domain:
            if for_run:
                return {
                    "state": "unknown"
                    if job.state in {"requested", "unknown"}
                    else "existing_action",
                    "retry_allowed": False,
                }
            return {"state": "unavailable"}
        if namespace is not None and job.namespace != namespace:
            return {"state": "unavailable"}
        if for_run and self._closed:
            return {"state": "permission_denied"}
        refs = [tuple(ref) for ref in json.loads(job.source_refs)]
        if refs:
            sources = await self.authority.sources.read_many_in_session(
                session, event, refs, states_only=True
            )
            if any(sources.get(ref, {}).get("state") != "available" for ref in refs):
                return {"state": "unavailable"}
        try:
            result = (
                json.loads(job.receipt)
                if job.receipt
                else {"state": job.state, "retry_allowed": False}
            )
            if not isinstance(result, dict):
                return {"state": "unknown", "retry_allowed": False}
            if job.namespace == "numeric_embedding":
                if job.state == "acknowledged":
                    from .vector_codec import checked_embedding_receipt

                    result = checked_embedding_receipt(result)
                elif result.get("state") != job.state or any(
                    field in result for field in ("values", "values_f32", "pruned")
                ):
                    return {"state": "unknown", "retry_allowed": False}
        except (TypeError, ValueError, RecursionError):
            return {"state": "unknown", "retry_allowed": False}
        result["job_id"] = job.job_id
        return result

    async def status(self, event, job_id, *, namespace=None):
        """Read an exact same-domain receipt with current original-source checks.

        Args:
            event: Actual current event; the consumer also applies its feature policy.
            job_id: An actual job citation, never a selector for another window.
            namespace: Optional program-selected capability filter for a scoped tool.

        Returns:
            A detached technical receipt, or unavailable without private metadata.
        """
        if self._closed or not isinstance(job_id, str) or not job_id:
            return {"state": "unavailable"}
        await self.recover()
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            if getattr(session, "sync_session", None) is not None:
                share = getattr(
                    self.authority.sources, "share_source_validation_rows", None
                )
                if callable(share):
                    share(session)
            return await self._status_in_session(
                session, event, job_id, namespace=namespace
            )

    async def close(self):
        """Drain owned effects and durable settlement before propagating cancellation."""
        if self._closing is None:
            self._closed = True
            tasks = tuple(self._tasks.values())
            for task in tasks:
                task.cancel()
            self._closing = asyncio.gather(*tasks, return_exceptions=True)
        cancelled = False
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                cancelled = True
        self._closing.result()
        self._tasks.clear()
        if cancelled:
            raise asyncio.CancelledError
