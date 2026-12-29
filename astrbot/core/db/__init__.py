import abc
import asyncio
import datetime
import hashlib
import json
import logging
import random
import time
import typing as T
import weakref
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass

from deprecated import deprecated
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from astrbot.core.db.po import (
    ApiKey,
    Attachment,
    ChatUIProject,
    CommandConfig,
    CommandConflict,
    ConversationV2,
    CronJob,
    Persona,
    PersonaFolder,
    PlatformMessageHistory,
    PlatformSession,
    PlatformStat,
    Preference,
    ProviderStat,
    SessionProjectRelation,
    Stats,
    UmoAlias,
    UmoSender,
    WebChatThread,
)
from astrbot.core.sentinels import NOT_GIVEN
from astrbot.core.utils.turn_timing import (
    get_turn_timing,
    record_lock_contention,
    register_write_lock_holder,
    release_write_lock_holder,
)

logger = logging.getLogger(__name__)

# SQLite extended error codes eligible for bounded retry on uncommitted tx.
RETRYABLE_SQLITE_CODES: frozenset[int] = frozenset({5, 6, 261, 262, 517, 518})
_TxT = T.TypeVar("_TxT")


def sqlite_error_code(exc: BaseException) -> int | None:
    """Extract the extended SQLite error code from a DBAPI/SQLAlchemy error."""
    orig = getattr(exc, "orig", exc)
    code = getattr(orig, "sqlite_errorcode", None)
    return int(code) if isinstance(code, int) else None


def session_transaction_invalid(session: T.Any) -> bool:
    """Return True if a session's transaction is deactivated or its connection is invalid.

    Inspects SQLAlchemy transaction state synchronously without calling
    ``await session.connection()``, which itself raises ``PendingRollbackError``
    on a deactivated transaction.
    """
    sync = getattr(session, "sync_session", None)
    if sync is None:
        return False
    get_nested = getattr(sync, "get_nested_transaction", None)
    get_tx = getattr(sync, "get_transaction", None)
    tx = (get_nested() if callable(get_nested) else None) or (
        get_tx() if callable(get_tx) else None
    )
    seen: set[int] = set()
    while tx is not None and id(tx) not in seen:
        seen.add(id(tx))
        if not tx.is_active:
            return True
        for entry in (getattr(tx, "_connections", None) or {}).values():
            conn = entry[0] if isinstance(entry, tuple) and entry else entry
            if getattr(conn, "invalidated", False) or getattr(conn, "closed", False):
                return True
        tx = getattr(tx, "_parent", None)
    return False


def is_retryable_sqlite_error(exc: BaseException) -> bool:
    """Return True when an uncommitted SQLite error is transient lock contention."""
    code = sqlite_error_code(exc)
    if code is not None:
        return code in RETRYABLE_SQLITE_CODES
    msg = str(getattr(exc, "orig", exc)).lower()
    return "database is locked" in msg or "database is busy" in msg


async def run_idempotent_tx(
    session_factory: T.Callable[[], AsyncSession],
    fn: T.Callable[[AsyncSession], T.Awaitable[_TxT]],
    *,
    op_tag: str = "db_tx",
    db_tag: str = "main",
    budget_s: float = 2.0,
    max_attempts: int = 5,
    base_delay_s: float = 0.015,
    immediate: bool = True,
    begin_mode: T.Literal["immediate", "deferred", "write_first"] | None = None,
) -> _TxT:
    """Execute an idempotent uncommitted transaction with bounded retry.

    Always rolls back before retrying so ``SQLITE_BUSY_SNAPSHOT`` (517) starts
    a fresh snapshot on the next attempt. Records active write-lock holders and
    sanitized contention diagnostics into ``turn_timing`` without hitting DB.

    Args:
        session_factory: Callable returning a new ``AsyncSession``.
        fn: Async body receiving the active session. Must be idempotent across
            rollbacks and perform no external side effects.
        op_tag: Static operation label for lock-holder diagnostics.
        db_tag: Logical database label (default ``"main"``).
        budget_s: Total retry wall-time budget in seconds.
        max_attempts: Maximum transaction attempts.
        base_delay_s: Initial exponential backoff delay in seconds.
        immediate: When True (and ``begin_mode`` is None), acquires
            ``BEGIN IMMEDIATE`` before ``fn`` runs.
        begin_mode: Explicit transaction mode: ``"immediate"`` executes
            ``BEGIN IMMEDIATE``, ``"deferred"`` executes ``BEGIN`` (preserving
            consistent read snapshots and ``BUSY_SNAPSHOT`` detection), and
            ``"write_first"`` delegates to ``session.begin()`` for operations
            whose first SQL statement is already a write (avoiding an extra
            aiosqlite/greenlet IPC round-trip while holding the write lock).

    Returns:
        The value returned by ``fn`` on the committed attempt.

    Raises:
        OperationalError: When retry budget/attempts are exhausted or error is
            non-retryable.
    """
    mode = begin_mode or ("immediate" if immediate else "deferred")
    deadline = time.monotonic() + max(0.0, budget_s)
    attempts = max(1, max_attempts)
    task = asyncio.current_task()
    task_name = task.get_name() if task is not None else None
    for attempt in range(attempts):
        t_wait_ns = time.monotonic_ns()
        holder_token: str | None = None
        timing = get_turn_timing()
        try:
            async with session_factory() as session:
                if mode == "write_first":
                    async with session.begin():
                        holder_token = register_write_lock_holder(
                            op_tag, db_tag=db_tag, task_name=task_name
                        )
                        try:
                            return await fn(session)
                        finally:
                            if holder_token is not None:
                                held_ms = release_write_lock_holder(
                                    holder_token, db_tag=db_tag
                                )
                                holder_token = None
                                if timing is not None and held_ms is not None:
                                    timing.record_sql(
                                        op_tag, held_ms, write_lock_hold_ms=held_ms
                                    )
                else:
                    await session.execute(
                        text("BEGIN IMMEDIATE" if mode == "immediate" else "BEGIN")
                    )
                    if mode == "immediate":
                        holder_token = register_write_lock_holder(
                            op_tag, db_tag=db_tag, task_name=task_name
                        )
                    try:
                        result = await fn(session)
                        await session.commit()
                        return result
                    except BaseException:
                        await session.rollback()
                        raise
                    finally:
                        if holder_token is not None:
                            held_ms = release_write_lock_holder(
                                holder_token, db_tag=db_tag
                            )
                            holder_token = None
                            if timing is not None and held_ms is not None:
                                timing.record_sql(
                                    op_tag, held_ms, write_lock_hold_ms=held_ms
                                )
        except OperationalError as exc:
            wait_ms = (time.monotonic_ns() - t_wait_ns) / 1_000_000
            record_lock_contention(exc, op=op_tag, db_tag=db_tag, wait_ms=wait_ms)
            if not is_retryable_sqlite_error(exc) or attempt + 1 >= attempts:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            delay = min(
                remaining,
                base_delay_s * (2**attempt) * (0.7 + 0.6 * random.random()),
            )
            await asyncio.sleep(delay)
        finally:
            if holder_token is not None:
                release_write_lock_holder(holder_token, db_tag=db_tag)
    raise RuntimeError(f"Unreachable retry exhaustion for {op_tag}")


class FairWriteCoordinator:
    """Bounded priority scheduler for background coalesced & interactive writes.

    Interactive work is dispatched ahead of background batches except when the
    oldest background item reaches ``max_bg_age_ms`` or consecutive interactive
    dispatches hit ``max_consecutive_interactive``, preventing starvation.
    """

    def __init__(
        self,
        flush_bg: T.Callable[[list[T.Any]], T.Awaitable[None]],
        *,
        bg_max_items: int = 512,
        bg_batch_size: int = 8,
        max_bg_age_ms: float = 250.0,
        max_consecutive_interactive: int = 4,
        max_bg_retries: int = 3,
    ) -> None:
        self._flush_bg = flush_bg
        self.bg_max_items = bg_max_items
        self.bg_batch_size = bg_batch_size
        self.max_bg_age_ms = max_bg_age_ms
        self.max_consecutive_interactive = max_consecutive_interactive
        self.max_bg_retries = max(1, int(max_bg_retries))
        self._interactive: deque[
            tuple[T.Callable[[], T.Awaitable[T.Any]], asyncio.Future, int]
        ] = deque()
        self._bg: deque[tuple[T.Any, int, int]] = deque()
        self._wake = asyncio.Event()
        self._closed = False
        self._task: asyncio.Task | None = None
        self._in_flight: int = 0
        self._active_interactive: int = 0
        self._consecutive_interactive = 0
        self.accepted_bg = 0
        self.dropped_bg = 0
        self.committed_bg = 0
        self.failed_bg = 0
        self.permanent_errors = 0
        self.retried_bg = 0
        self.last_error_class: str | None = None
        self.bg_batches = 0
        self.max_bg_age_seen_ms = 0.0

    @contextmanager
    def interactive_scope(self) -> T.Iterator[None]:
        """Mark an active interactive write so fresh background batches yield briefly."""
        self._active_interactive += 1
        try:
            yield
        finally:
            self._active_interactive = max(0, self._active_interactive - 1)

    def _ensure_started(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._run(), name="iris_fair_write_coordinator"
            )

    def _report_metrics(self, interactive_wait_ms: float | None = None) -> None:
        timing = get_turn_timing()
        if timing is None:
            return
        oldest_ms = (
            (time.monotonic_ns() - self._bg[0][1]) / 1_000_000 if self._bg else 0.0
        )
        timing.record_bg_write_metrics(
            bg_queue_depth=len(self._bg),
            bg_oldest_age_ms=round(oldest_ms, 2),
            bg_batches=self.bg_batches,
            bg_dropped=self.dropped_bg,
            interactive_wait_ms=round(interactive_wait_ms, 2)
            if interactive_wait_ms is not None
            else None,
        )

    def enqueue_bg(self, item: T.Any) -> bool:
        """Enqueue a background item without blocking; drop when bounded full."""
        if self._closed or len(self._bg) >= self.bg_max_items:
            self.dropped_bg += 1
            self._report_metrics()
            return False
        self._bg.append((item, time.monotonic_ns(), 0))
        self.accepted_bg += 1
        self._ensure_started()
        self._wake.set()
        self._report_metrics()
        return True

    async def submit_interactive(self, fn: T.Callable[[], T.Awaitable[_TxT]]) -> _TxT:
        """Submit an interactive write ahead of background batches."""
        if self._closed:
            raise RuntimeError("Write coordinator is closed")
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._interactive.append((fn, fut, time.monotonic_ns()))
        self._ensure_started()
        self._wake.set()
        return await fut

    async def flush(self, timeout_s: float = 2.0) -> None:
        """Drain queued and in-flight items up to ``timeout_s`` without raising."""
        if (
            (self._task is None or self._task.done())
            and not self._interactive
            and not self._bg
            and not self._in_flight
        ):
            return
        deadline = time.monotonic() + max(0.0, timeout_s)
        if self._interactive or self._bg:
            self._ensure_started()
        self._wake.set()
        while (
            self._interactive or self._bg or self._in_flight
        ) and time.monotonic() < deadline:
            if (
                self._task is not None
                and self._task.done()
                and not self._in_flight
                and not self._interactive
                and not self._bg
            ):
                break
            await asyncio.sleep(0.005)

    async def close(self, timeout_s: float = 2.0) -> None:
        """Seal admission and join the worker, including transaction cleanup.

        Args:
            timeout_s: Drain budget before cancelling outstanding work.
        """
        self._closed = True
        worker = self._task
        if worker is None:
            return
        try:
            if not worker.done():
                self._wake.set()
                await asyncio.wait_for(asyncio.shield(worker), timeout=timeout_s)
        except (TimeoutError, asyncio.CancelledError) as exc:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            self.last_error_class = type(exc).__name__
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            # Batch isolation may have committed only some rows. Count only
            # accepted writes with no known outcome, and never replay them.
            unresolved = self.accepted_bg - self.committed_bg - self.failed_bg
            self._bg.clear()
            while self._interactive:
                _, future, _ = self._interactive.popleft()
                future.cancel()
            if unresolved:
                self.failed_bg += unresolved
                logger.warning(
                    "Background write shutdown interrupted: unconfirmed=%d error=%s",
                    unresolved,
                    self.last_error_class or "worker_stopped",
                )

    async def _run(self) -> None:
        while not self._closed or self._interactive or self._bg:
            if not self._interactive and not self._bg:
                self._wake.clear()
                if self._closed:
                    break
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=0.05)
                except TimeoutError:
                    if not self._interactive and not self._bg:
                        # A finished task retains its creator's context, including
                        # the full turn. Keep the shutdown join handle if closing.
                        if not self._closed and self._task is asyncio.current_task():
                            self._task = None
                        break
                continue
            pick_bg = False
            if self._bg and not self._interactive:
                oldest_age_ms = (time.monotonic_ns() - self._bg[0][1]) / 1_000_000
                if (
                    self._active_interactive > 0
                    and not self._closed
                    and oldest_age_ms < self.max_bg_age_ms
                ):
                    await asyncio.sleep(0.005)
                    continue
                pick_bg = True
            elif self._bg and self._interactive:
                oldest_age_ms = (time.monotonic_ns() - self._bg[0][1]) / 1_000_000
                if (
                    oldest_age_ms >= self.max_bg_age_ms
                    or self._consecutive_interactive >= self.max_consecutive_interactive
                ):
                    pick_bg = True
            if pick_bg:
                batch_entries: list[tuple[T.Any, int, int]] = []
                while self._bg and len(batch_entries) < self.bg_batch_size:
                    batch_entries.append(self._bg.popleft())
                self._in_flight += 1
                now_ns = time.monotonic_ns()
                max_age = max(
                    (now_ns - enq_ns) / 1_000_000 for _, enq_ns, _ in batch_entries
                )
                self.max_bg_age_seen_ms = max(self.max_bg_age_seen_ms, max_age)
                try:
                    await self._flush_bg([item for item, _, _ in batch_entries])
                    self.committed_bg += len(batch_entries)
                    self.bg_batches += 1
                except Exception as exc:
                    await self._handle_bg_batch_failure(batch_entries, exc)
                finally:
                    self._in_flight -= 1
                self._consecutive_interactive = 0
                self._report_metrics()
                await asyncio.sleep(0)
            else:
                fn, fut, enq_ns = self._interactive.popleft()
                self._in_flight += 1
                try:
                    result = await fn()
                    wait_ms = (time.monotonic_ns() - enq_ns) / 1_000_000
                    self._report_metrics(interactive_wait_ms=wait_ms)
                    if not fut.done():
                        fut.set_result(result)
                except asyncio.CancelledError:
                    fut.cancel()
                    if self._task is not None and self._task.cancelling():
                        raise
                except Exception as exc:
                    if not fut.done():
                        fut.set_exception(exc)
                finally:
                    self._in_flight -= 1
                self._consecutive_interactive += 1

    def _record_bg_failure(
        self,
        exc: Exception,
        *,
        permanent: bool,
        count: int = 1,
    ) -> None:
        exc_cls = type(exc).__name__
        code = sqlite_error_code(exc)
        self.last_error_class = exc_cls
        self.failed_bg += count
        if permanent:
            self.permanent_errors += count
        logger.warning(
            "FairWriteCoordinator dropped %d background write(s): "
            "permanent=%s error=%s sqlite_code=%s",
            count,
            permanent,
            exc_cls,
            code,
        )

    def _requeue_retryable(
        self,
        entry: tuple[T.Any, int, int],
        exc: Exception,
    ) -> None:
        item, enq_ns, attempts = entry
        next_attempt = attempts + 1
        if next_attempt < self.max_bg_retries and len(self._bg) < self.bg_max_items:
            self._bg.append((item, enq_ns, next_attempt))
            self.retried_bg += 1
            return
        if next_attempt >= self.max_bg_retries:
            self._record_bg_failure(exc, permanent=False, count=1)
        else:
            self.dropped_bg += 1
            self.failed_bg += 1

    async def _handle_bg_batch_failure(
        self,
        batch_entries: list[tuple[T.Any, int, int]],
        exc: Exception,
    ) -> None:
        if is_retryable_sqlite_error(exc):
            for entry in batch_entries:
                self._requeue_retryable(entry, exc)
            await asyncio.sleep(0.025)
            return

        # Non-retryable error: isolate per item so one poison pill never
        # blocks or infinitely requeues healthy items in the same batch.
        if len(batch_entries) == 1:
            self._record_bg_failure(exc, permanent=True, count=1)
            return

        for entry in batch_entries:
            item = entry[0]
            try:
                await self._flush_bg([item])
                self.committed_bg += 1
                self.bg_batches += 1
            except Exception as item_exc:
                if is_retryable_sqlite_error(item_exc):
                    self._requeue_retryable(entry, item_exc)
                else:
                    self._record_bg_failure(item_exc, permanent=True, count=1)


@dataclass
class BaseDatabase(abc.ABC):
    """数据库基类"""

    DATABASE_URL = ""

    def __init__(self) -> None:
        # SQLite only supports a single writer at a time.  Without a busy
        # timeout the driver raises "database is locked" instantly when a
        # second write is attempted.  Setting timeout=30 tells SQLite to
        # wait up to 30 s for the lock, which is enough to ride out brief
        # write bursts from concurrent agent/metrics/session operations.
        is_sqlite = "sqlite" in self.DATABASE_URL
        connect_args = {"timeout": 30} if is_sqlite else {}
        pool_options = {}
        if self.DATABASE_URL.startswith("sqlite+aiosqlite:"):
            url = make_url(self.DATABASE_URL)
            if (
                url.database not in (None, "", ":memory:")
                and url.query.get("mode") != "memory"
            ):
                # Preserve SQLAlchemy's 5 + 10 concurrency ceiling, but reuse
                # file workers after parallel conversation reads. Connections
                # are still opened lazily. In-memory databases keep StaticPool.
                pool_options = {"pool_size": 15, "max_overflow": 0}
        self.engine = create_async_engine(
            self.DATABASE_URL,
            echo=False,
            future=True,
            connect_args=connect_args,
            **pool_options,
        )
        if is_sqlite:

            @event.listens_for(self.engine.sync_engine, "connect")
            def configure_sqlite_connection(dbapi_connection, _connection_record):
                cursor = dbapi_connection.cursor()
                try:
                    cursor.execute("PRAGMA busy_timeout=30000")
                    cursor.execute("PRAGMA synchronous=NORMAL")
                    cursor.execute("PRAGMA temp_store=MEMORY")
                    cursor.execute("PRAGMA cache_size=-8000")
                finally:
                    cursor.close()

                def _iris_blake2b(val):
                    if val is None:
                        return None
                    if isinstance(val, (bytes, bytearray, memoryview)):
                        return hashlib.blake2b(val, digest_size=16).hexdigest()
                    data = val.encode("utf-8") if isinstance(val, str) else bytes(val)
                    return hashlib.blake2b(data, digest_size=16).hexdigest()

                try:
                    dbapi_connection.create_function(
                        "iris_blake2b", 1, _iris_blake2b, deterministic=True
                    )
                    self._has_blake2b_udf = True
                except Exception:
                    self._has_blake2b_udf = False

            @event.listens_for(self.engine.sync_engine, "handle_error")
            def close_cancelled_cursor(exception_context):
                """Release a live SQLite cursor before cancellation closes its connection.

                A cancelled buffered SELECT can leave its underlying cursor alive
                in the exception traceback. SQLite retains that statement's write
                transaction even after close() until the cursor is finalized.
                SQLAlchemy skips normal cursor cleanup when treating cancellation
                as a disconnect, so release it before connection invalidation.

                Args:
                    exception_context: The owning engine's actual failed execution.
                """
                if isinstance(
                    exception_context.original_exception, asyncio.CancelledError
                ):
                    cursor = getattr(
                        exception_context.execution_context, "cursor", None
                    )
                    if cursor is not None:
                        cursor.close()

        self.AsyncSessionLocal = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        self._init_locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Lock
        ] = weakref.WeakKeyDictionary()
        self._has_blake2b_udf = False
        self._sqlite_is_utf8 = False

    async def initialize(self) -> None:
        """初始化数据库连接"""

    @asynccontextmanager
    async def get_db(self) -> T.AsyncGenerator[AsyncSession, None]:
        """Get a database session."""
        if not self.inited:
            loop = asyncio.get_running_loop()
            lock = self._init_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._init_locks[loop] = lock
            async with lock:
                if not self.inited:
                    await self.initialize()
                    self.inited = True
        async with self.AsyncSessionLocal() as session:
            yield session

    def enqueue_provider_stat(
        self,
        *,
        umo: str,
        provider_id: str,
        provider_model: str | None = None,
        conversation_id: str | None = None,
        status: str = "completed",
        stats: dict | None = None,
        agent_type: str = "internal",
    ) -> bool:
        """Queue a provider stat write without blocking the caller.

        Subclasses backed by ``FairWriteCoordinator`` override this to coalesce
        background inserts. Returns False when dropped or unsupported.
        """
        return False

    async def flush_background_writes(self, timeout_s: float = 2.0) -> None:
        """Drain any pending coalesced background writes."""

    async def close(self, timeout_s: float = 2.0) -> None:
        """Flush pending background writes and dispose the database engine."""
        await self.flush_background_writes(timeout_s=timeout_s)
        await self.engine.dispose()
        return None

    @deprecated(version="4.0.0", reason="Use get_platform_stats instead")
    @abc.abstractmethod
    def get_base_stats(self, offset_sec: int = 86400) -> Stats:
        """获取基础统计数据"""
        raise NotImplementedError

    @deprecated(version="4.0.0", reason="Use get_platform_stats instead")
    @abc.abstractmethod
    def get_total_message_count(self) -> int:
        """获取总消息数"""
        raise NotImplementedError

    @deprecated(version="4.0.0", reason="Use get_platform_stats instead")
    @abc.abstractmethod
    def get_grouped_base_stats(self, offset_sec: int = 86400) -> Stats:
        """获取基础统计数据(合并)"""
        raise NotImplementedError

    # New methods in v4.0.0

    @abc.abstractmethod
    async def insert_platform_stats(
        self,
        platform_id: str,
        platform_type: str,
        count: int = 1,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        """Insert a new platform statistic record."""
        ...

    @abc.abstractmethod
    async def count_platform_stats(self) -> int:
        """Count the number of platform statistics records."""
        ...

    @abc.abstractmethod
    async def get_platform_stats(self, offset_sec: int = 86400) -> list[PlatformStat]:
        """Get platform statistics within the specified offset in seconds and group by platform_id."""
        ...

    @abc.abstractmethod
    async def insert_provider_stat(
        self,
        *,
        umo: str,
        provider_id: str,
        provider_model: str | None = None,
        conversation_id: str | None = None,
        status: str = "completed",
        stats: dict | None = None,
        agent_type: str = "internal",
    ) -> ProviderStat:
        """Insert a per-response provider stat record."""
        ...

    @abc.abstractmethod
    async def get_conversations(
        self,
        user_id: str | None = None,
        platform_id: str | None = None,
    ) -> list[ConversationV2]:
        """Get all conversations for a specific user and platform_id(optional).

        content is not included in the result.
        """
        ...

    @abc.abstractmethod
    async def get_conversation_by_id(self, cid: str) -> ConversationV2:
        """Get a specific conversation by its ID."""
        ...

    async def get_conversation_with_history_json(
        self, cid: str, *, include_history: bool = True
    ) -> tuple[ConversationV2, str] | None:
        """Read conversation metadata and optionally its serialized history."""
        conversation = await self.get_conversation_by_id(cid)
        if conversation is None:
            return None
        return conversation, json.dumps(
            conversation.content or []
        ) if include_history else "[]"

    @abc.abstractmethod
    async def get_all_conversations(
        self,
        page: int = 1,
        page_size: int = 20,
    ) -> list[ConversationV2]:
        """Get all conversations with pagination."""
        ...

    @abc.abstractmethod
    async def get_filtered_conversations(
        self,
        page: int = 1,
        page_size: int = 20,
        platform_ids: list[str] | None = None,
        search_query: str = "",
        include_history: bool = True,
        **kwargs,
    ) -> tuple[list[ConversationV2], int]:
        """Filter conversations by platform IDs and search text.

        Args:
            page: Page number.
            page_size: Number of items per page.
            platform_ids: Platform IDs to include, if any.
            search_query: Search text, if any.
            include_history: Whether to load the full history for returned rows.
            **kwargs: Additional filters supported by the database backend.
        """
        ...

    @abc.abstractmethod
    async def get_conversation_platform_ids(self) -> list[str]:
        """Return distinct platform IDs referenced by conversation history.

        Returns:
            Sorted platform IDs that have at least one conversation.
        """
        ...

    @abc.abstractmethod
    async def create_conversation(
        self,
        user_id: str,
        platform_id: str,
        content: list[dict] | None = None,
        title: str | None = None,
        persona_id: str | None = None,
        cid: str | None = None,
        created_at: datetime.datetime | None = None,
        updated_at: datetime.datetime | None = None,
    ) -> ConversationV2:
        """Create a new conversation."""
        ...

    @abc.abstractmethod
    async def update_conversation(
        self,
        cid: str,
        title: str | None = None,
        persona_id: str | None = None,
        content: list[dict] | None = None,
        token_usage: int | None = None,
        *,
        return_record: bool = True,
    ) -> ConversationV2 | None:
        """Update a conversation's metadata or history.

        Args:
            cid: Conversation identifier.
            title: New conversation title, if supplied.
            persona_id: New persona identifier, if supplied.
            content: New conversation history, if supplied.
            token_usage: New context token count, if supplied.
            return_record: Whether to reload and return the updated record.

        Returns:
            Updated conversation record when ``return_record`` is true, else None.
        """
        ...

    @abc.abstractmethod
    async def delete_conversation(self, cid: str) -> None:
        """Delete a conversation by its ID."""
        ...

    @abc.abstractmethod
    async def delete_conversations_by_user_id(self, user_id: str) -> None:
        """Delete all conversations for a specific user."""
        ...

    @abc.abstractmethod
    async def insert_platform_message_history(
        self,
        platform_id: str,
        user_id: str,
        content: dict,
        sender_id: str | None = None,
        sender_name: str | None = None,
        llm_checkpoint_id: str | None = None,
        max_messages: int | None = None,
    ) -> PlatformMessageHistory:
        """Insert a new platform message history record."""
        ...

    @abc.abstractmethod
    async def update_platform_message_history(
        self,
        message_id: int,
        content: dict | None = None,
        llm_checkpoint_id: str | None = None,
    ) -> None:
        """Update a platform message history record."""
        ...

    @abc.abstractmethod
    async def delete_platform_message_history_by_id(self, message_id: int) -> None:
        """Delete a platform message history record by its ID."""
        ...

    @abc.abstractmethod
    async def delete_platform_message_offset(
        self,
        platform_id: str,
        user_id: str,
        offset_sec: int = 86400,
    ) -> None:
        """Delete platform message history records newer than the specified offset."""
        ...

    @abc.abstractmethod
    async def get_platform_message_history(
        self,
        platform_id: str,
        user_id: str,
        page: int = 1,
        page_size: int = 20,
    ) -> list[PlatformMessageHistory]:
        """Get platform message history for a specific user."""
        ...

    @abc.abstractmethod
    async def count_platform_message_history(
        self,
        platform_id: str,
        user_id: str,
    ) -> int:
        """Count platform message history records for a scope.

        Args:
            platform_id: Platform identifier used to partition history.
            user_id: Platform user or session identifier.

        Returns:
            Number of records belonging to the platform/user scope.
        """
        ...

    @abc.abstractmethod
    async def get_platform_message_history_by_id(
        self,
        message_id: int,
    ) -> PlatformMessageHistory | None:
        """Get a platform message history record by its ID."""
        ...

    @abc.abstractmethod
    async def create_webchat_thread(
        self,
        creator: str,
        parent_session_id: str,
        parent_message_id: int,
        base_checkpoint_id: str,
        selected_text: str,
    ) -> WebChatThread:
        """Create a WebChat side thread."""
        ...

    @abc.abstractmethod
    async def get_webchat_thread_by_id(
        self,
        thread_id: str,
    ) -> WebChatThread | None:
        """Get a WebChat side thread by thread_id."""
        ...

    @abc.abstractmethod
    async def get_webchat_threads_by_parent_session(
        self,
        parent_session_id: str,
        creator: str | None = None,
    ) -> list[WebChatThread]:
        """Get side threads for a parent WebChat session."""
        ...

    @abc.abstractmethod
    async def get_webchat_thread_by_parent_message_and_text(
        self,
        parent_session_id: str,
        parent_message_id: int,
        selected_text: str,
        creator: str | None = None,
    ) -> WebChatThread | None:
        """Get an existing side thread for the same selected text."""
        ...

    @abc.abstractmethod
    async def delete_webchat_thread(self, thread_id: str) -> None:
        """Delete a WebChat side thread."""
        ...

    @abc.abstractmethod
    async def delete_webchat_threads_by_parent_session(
        self,
        parent_session_id: str,
    ) -> list[str]:
        """Delete side threads for a parent WebChat session."""
        ...

    @abc.abstractmethod
    async def delete_webchat_threads_by_parent_message_ids(
        self,
        parent_session_id: str,
        parent_message_ids: list[int],
    ) -> list[str]:
        """Delete side threads linked to parent message IDs."""
        ...

    @abc.abstractmethod
    async def insert_attachment(
        self,
        path: str,
        type: str,
        mime_type: str,
    ):
        """Insert a new attachment record."""
        ...

    @abc.abstractmethod
    async def get_attachment_by_id(self, attachment_id: str) -> Attachment:
        """Get an attachment by its ID."""
        ...

    @abc.abstractmethod
    async def get_attachments(self, attachment_ids: list[str]) -> list[Attachment]:
        """Get multiple attachments by their IDs."""
        ...

    @abc.abstractmethod
    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment by its ID.

        Returns True if the attachment was deleted, False if it was not found.
        """
        ...

    @abc.abstractmethod
    async def delete_attachments(self, attachment_ids: list[str]) -> int:
        """Delete multiple attachments by their IDs.

        Returns the number of attachments deleted.
        """
        ...

    @abc.abstractmethod
    async def create_api_key(
        self,
        name: str,
        key_hash: str,
        key_prefix: str,
        scopes: list[str] | None,
        created_by: str,
        expires_at: datetime.datetime | None = None,
    ) -> ApiKey:
        """Create a new API key record."""
        ...

    @abc.abstractmethod
    async def list_api_keys(self) -> list[ApiKey]:
        """List all API keys."""
        ...

    @abc.abstractmethod
    async def get_api_key_by_id(self, key_id: str) -> ApiKey | None:
        """Get an API key by key_id."""
        ...

    @abc.abstractmethod
    async def get_active_api_key_by_hash(self, key_hash: str) -> ApiKey | None:
        """Get an active API key by hash (not revoked, not expired)."""
        ...

    @abc.abstractmethod
    async def touch_api_key(self, key_id: str) -> None:
        """Update last_used_at of an API key."""
        ...

    @abc.abstractmethod
    async def revoke_api_key(self, key_id: str) -> bool:
        """Revoke an API key.

        Returns True when the key exists and is updated.
        """
        ...

    @abc.abstractmethod
    async def delete_api_key(self, key_id: str) -> bool:
        """Delete an API key.

        Returns True when the key exists and is deleted.
        """
        ...

    @abc.abstractmethod
    async def insert_persona(
        self,
        persona_id: str,
        system_prompt: str,
        begin_dialogs: list[str] | None = None,
        tools: list[str] | None = None,
        skills: list[str] | None = None,
        custom_error_message: str | None = None,
        folder_id: str | None = None,
        sort_order: int = 0,
    ) -> Persona:
        """Insert a new persona record.

        Args:
            persona_id: Unique identifier for the persona
            system_prompt: System prompt for the persona
            begin_dialogs: Optional list of initial dialog strings
            tools: Optional list of tool names (None means all tools, [] means no tools)
            skills: Optional list of skill names (None means all skills, [] means no skills)
            custom_error_message: Optional persona-level fallback error message
            folder_id: Optional folder ID to place the persona in (None means root)
            sort_order: Sort order within the folder (default 0)
        """
        ...

    @abc.abstractmethod
    async def get_persona_by_id(self, persona_id: str) -> Persona:
        """Get a persona by its ID."""
        ...

    @abc.abstractmethod
    async def get_personas(self) -> list[Persona]:
        """Get all personas for a specific bot."""
        ...

    @abc.abstractmethod
    async def update_persona(
        self,
        persona_id: str,
        system_prompt: str | None = None,
        begin_dialogs: list[str] | None = None,
        tools: list[str] | None | object = NOT_GIVEN,
        skills: list[str] | None | object = NOT_GIVEN,
        custom_error_message: str | None | object = NOT_GIVEN,
    ) -> Persona | None:
        """Update a persona record.

        Args:
            persona_id: Persona ID to update.
            system_prompt: Optional replacement system prompt.
            begin_dialogs: Optional replacement begin dialogs.
            tools: Tool names, None for all tools, or NOT_GIVEN to leave unchanged.
            skills: Skill names, None for all skills, or NOT_GIVEN to leave unchanged.
            custom_error_message: Custom fallback message, None to clear, or NOT_GIVEN to leave unchanged.

        Returns:
            Updated persona, or None when no fields were updated.
        """
        ...

    @abc.abstractmethod
    async def delete_persona(self, persona_id: str) -> None:
        """Delete a persona by its ID."""
        ...

    # ====
    # Persona Folder Management
    # ====

    @abc.abstractmethod
    async def insert_persona_folder(
        self,
        name: str,
        parent_id: str | None = None,
        description: str | None = None,
        sort_order: int = 0,
    ) -> PersonaFolder:
        """Insert a new persona folder."""
        ...

    @abc.abstractmethod
    async def get_persona_folder_by_id(self, folder_id: str) -> PersonaFolder | None:
        """Get a persona folder by its folder_id."""
        ...

    @abc.abstractmethod
    async def get_persona_folders(
        self, parent_id: str | None = None
    ) -> list[PersonaFolder]:
        """Get all persona folders, optionally filtered by parent_id."""
        ...

    @abc.abstractmethod
    async def get_all_persona_folders(self) -> list[PersonaFolder]:
        """Get all persona folders."""
        ...

    @abc.abstractmethod
    async def update_persona_folder(
        self,
        folder_id: str,
        name: str | None = None,
        parent_id: T.Any = None,
        description: T.Any = None,
        sort_order: int | None = None,
    ) -> PersonaFolder | None:
        """Update a persona folder."""
        ...

    @abc.abstractmethod
    async def delete_persona_folder(self, folder_id: str) -> None:
        """Delete a persona folder by its folder_id."""
        ...

    @abc.abstractmethod
    async def move_persona_to_folder(
        self, persona_id: str, folder_id: str | None
    ) -> Persona | None:
        """Move a persona to a folder (or root if folder_id is None)."""
        ...

    @abc.abstractmethod
    async def get_personas_by_folder(
        self, folder_id: str | None = None
    ) -> list[Persona]:
        """Get all personas in a specific folder."""
        ...

    @abc.abstractmethod
    async def batch_update_sort_order(
        self,
        items: list[dict],
    ) -> None:
        """Batch update sort_order for personas and/or folders.

        Args:
            items: List of dicts with keys:
                - id: The persona_id or folder_id
                - type: Either "persona" or "folder"
                - sort_order: The new sort_order value
        """
        ...

    @abc.abstractmethod
    async def insert_preference_or_update(
        self,
        scope: str,
        scope_id: str,
        key: str,
        value: dict,
    ) -> Preference:
        """Insert a new preference record."""
        ...

    @abc.abstractmethod
    async def get_preference(self, scope: str, scope_id: str, key: str) -> Preference:
        """Get a preference by scope ID and key."""
        ...

    @abc.abstractmethod
    async def get_preferences(
        self,
        scope: str | None = None,
        scope_id: str | None = None,
        key: str | None = None,
    ) -> list[Preference]:
        """Get preferences, optionally filtered by scope, scope ID, or key."""
        ...

    @abc.abstractmethod
    async def remove_preference(self, scope: str, scope_id: str, key: str) -> None:
        """Remove a preference by scope ID and key."""
        ...

    @abc.abstractmethod
    async def clear_preferences(self, scope: str, scope_id: str) -> None:
        """Clear all preferences for a specific scope ID."""
        ...

    @abc.abstractmethod
    async def get_command_configs(self) -> list[CommandConfig]:
        """Get all stored command configurations."""
        ...

    @abc.abstractmethod
    async def get_command_config(self, handler_full_name: str) -> CommandConfig | None:
        """Fetch a single command configuration by handler."""
        ...

    @abc.abstractmethod
    async def upsert_command_config(
        self,
        handler_full_name: str,
        plugin_name: str,
        module_path: str,
        original_command: str,
        *,
        resolved_command: str | None = None,
        enabled: bool | None = None,
        keep_original_alias: bool | None = None,
        conflict_key: str | None = None,
        resolution_strategy: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_managed: bool | None = None,
    ) -> CommandConfig:
        """Create or update a command configuration."""
        ...

    @abc.abstractmethod
    async def delete_command_config(self, handler_full_name: str) -> None:
        """Delete a single command configuration."""
        ...

    @abc.abstractmethod
    async def delete_command_configs(self, handler_full_names: list[str]) -> None:
        """Bulk delete command configurations."""
        ...

    @abc.abstractmethod
    async def list_command_conflicts(
        self,
        status: str | None = None,
    ) -> list[CommandConflict]:
        """List recorded command conflict entries."""
        ...

    @abc.abstractmethod
    async def upsert_command_conflict(
        self,
        conflict_key: str,
        handler_full_name: str,
        plugin_name: str,
        *,
        status: str | None = None,
        resolution: str | None = None,
        resolved_command: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_generated: bool | None = None,
    ) -> CommandConflict:
        """Create or update a conflict record."""
        ...

    @abc.abstractmethod
    async def delete_command_conflicts(self, ids: list[int]) -> None:
        """Delete conflict records."""
        ...

    # @abc.abstractmethod
    # async def insert_llm_message(
    #     self,
    #     cid: str,
    #     role: str,
    #     content: list,
    #     tool_calls: list = None,
    #     tool_call_id: str = None,
    #     parent_id: str = None,
    # ) -> LLMMessage:
    #     """Insert a new LLM message into the conversation."""
    #     ...

    # @abc.abstractmethod
    # async def get_llm_messages(self, cid: str) -> list[LLMMessage]:
    #     """Get all LLM messages for a specific conversation."""
    #     ...

    @abc.abstractmethod
    async def get_session_conversations(
        self,
        page: int = 1,
        page_size: int = 20,
        search_query: str | None = None,
        platform: str | None = None,
    ) -> tuple[list[dict], int]:
        """Get paginated session conversations with joined conversation and persona details, support search and platform filter."""
        ...

    # ====
    # Cron Job Management
    # ====

    @abc.abstractmethod
    async def create_cron_job(
        self,
        name: str,
        job_type: str,
        cron_expression: str | None,
        *,
        timezone: str | None = None,
        payload: dict | None = None,
        description: str | None = None,
        enabled: bool = True,
        persistent: bool = True,
        run_once: bool = False,
        status: str | None = None,
        job_id: str | None = None,
    ) -> CronJob:
        """Create and persist a cron job definition."""
        ...

    @abc.abstractmethod
    async def update_cron_job(
        self,
        job_id: str,
        *,
        name: str | None = None,
        cron_expression: str | None = None,
        timezone: str | None = None,
        payload: dict | None = None,
        description: str | None = None,
        enabled: bool | None = None,
        persistent: bool | None = None,
        run_once: bool | None = None,
        status: str | None = None,
        next_run_time: datetime.datetime | None = None,
        last_run_at: datetime.datetime | None = None,
        last_error: str | None = None,
    ) -> CronJob | None:
        """Update fields of a cron job by job_id."""
        ...

    @abc.abstractmethod
    async def delete_cron_job(self, job_id: str) -> None:
        """Delete a cron job by its public job_id."""
        ...

    @abc.abstractmethod
    async def get_cron_job(self, job_id: str) -> CronJob | None:
        """Fetch a cron job by job_id."""
        ...

    @abc.abstractmethod
    async def list_cron_jobs(self, job_type: str | None = None) -> list[CronJob]:
        """List cron jobs, optionally filtered by job_type."""
        ...

    # ====
    # Platform Session Management
    # ====

    @abc.abstractmethod
    async def create_platform_session(
        self,
        creator: str,
        platform_id: str = "webchat",
        session_id: str | None = None,
        display_name: str | None = None,
        is_group: int = 0,
    ) -> PlatformSession:
        """Create a new Platform session."""
        ...

    @abc.abstractmethod
    async def get_platform_session_by_id(
        self, session_id: str
    ) -> PlatformSession | None:
        """Get a Platform session by its ID."""
        ...

    @abc.abstractmethod
    async def get_platform_sessions_by_ids(
        self, session_ids: list[str]
    ) -> list[PlatformSession]:
        """Get platform sessions by IDs."""
        ...

    @abc.abstractmethod
    async def get_platform_sessions_by_creator(
        self,
        creator: str,
        platform_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> list[dict]:
        """Get all Platform sessions for a specific creator (username) and optionally platform.

        Returns a list of dicts containing session info and project info (if session belongs to a project).
        """
        ...

    @abc.abstractmethod
    async def get_platform_sessions_by_creator_paginated(
        self,
        creator: str,
        platform_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
        exclude_project_sessions: bool = False,
    ) -> tuple[list[dict], int]:
        """Get paginated platform sessions and total count for a creator.

        Returns:
            tuple[list[dict], int]: (sessions_with_project_info, total_count)
        """
        ...

    @abc.abstractmethod
    async def update_platform_session(
        self,
        session_id: str,
        display_name: str | None = None,
    ) -> None:
        """Update a Platform session's updated_at timestamp and optionally display_name."""
        ...

    @abc.abstractmethod
    async def delete_platform_session(self, session_id: str) -> None:
        """Delete a Platform session by its ID."""
        ...

    # ====
    # UMO Alias Management
    # ====

    @abc.abstractmethod
    async def upsert_umo_alias(
        self,
        umo: str,
        creator_sender_id: str,
        auto_name: str | None,
        user_alias: str | None,
    ) -> UmoAlias:
        """Create or update the display alias metadata for a UMO."""
        ...

    @abc.abstractmethod
    async def upsert_umo_auto_name(
        self,
        umo: str,
        creator_sender_id: str,
        auto_name: str,
    ) -> None:
        """Create or update only the automatically discovered UMO name.

        Args:
            umo: Unified message origin to name.
            creator_sender_id: Sender that first caused the UMO to be recorded.
            auto_name: Name discovered from the inbound platform message.
        """
        ...

    @abc.abstractmethod
    async def get_umo_alias(self, umo: str) -> UmoAlias | None:
        """Get alias metadata for one UMO."""
        ...

    @abc.abstractmethod
    async def get_umo_aliases(self, umos: list[str] | None = None) -> list[UmoAlias]:
        """Get alias metadata, optionally restricted to the given UMO list."""
        ...

    # ====
    # UMO Sender Management
    # ====

    @abc.abstractmethod
    async def upsert_umo_sender(
        self, umo: str, sender_id: str, sender_name: str
    ) -> None:
        """Persist a sender's latest nonempty name within a session.

        Args:
            umo: Unified message origin containing the sender.
            sender_id: Sender identifier reported by the platform.
            sender_name: Display name, or an empty string if unavailable.
        """
        ...

    @abc.abstractmethod
    async def get_umo_senders(
        self,
        search: str = "",
        limit: int = 50,
        sender_ids: list[str] | None = None,
        offset: int = 0,
    ) -> list[tuple[UmoSender, UmoAlias | None]]:
        """Search senders with optional session alias metadata.

        Args:
            search: Substring matched against sender and session names or IDs.
            limit: Maximum number of results to return.
            sender_ids: Resolve the latest record per exact sender ID when provided.
            offset: Number of deduplicated results to skip.

        Returns:
            Latest matching sender and optional alias pairs per platform and
            sender ID, most recently updated first. Exact ID resolution returns
            one record per ID instead.
        """
        ...

    # ====
    # ChatUI Project Management
    # ====

    @abc.abstractmethod
    async def create_chatui_project(
        self,
        creator: str,
        title: str,
        emoji: str | None = "📁",
        description: str | None = None,
        workspace_type: str = "session",
        workspace_path: str | None = None,
    ) -> ChatUIProject:
        """Create a new ChatUI project."""
        ...

    @abc.abstractmethod
    async def get_chatui_project_by_id(self, project_id: str) -> ChatUIProject | None:
        """Get a ChatUI project by its ID."""
        ...

    @abc.abstractmethod
    async def get_chatui_projects_by_creator(
        self,
        creator: str,
        page: int = 1,
        page_size: int = 100,
    ) -> list[ChatUIProject]:
        """Get all ChatUI projects for a specific creator."""
        ...

    @abc.abstractmethod
    async def update_chatui_project(
        self,
        project_id: str,
        title: str | None = None,
        emoji: str | None = None,
        description: str | None = None,
        workspace_type: str | None = None,
        workspace_path: str | None = None,
    ) -> None:
        """Update a ChatUI project."""
        ...

    @abc.abstractmethod
    async def delete_chatui_project(self, project_id: str) -> None:
        """Delete a ChatUI project by its ID."""
        ...

    @abc.abstractmethod
    async def add_session_to_project(
        self,
        session_id: str,
        project_id: str,
    ) -> SessionProjectRelation:
        """Add a session to a project."""
        ...

    @abc.abstractmethod
    async def remove_session_from_project(self, session_id: str) -> None:
        """Remove a session from its project."""
        ...

    @abc.abstractmethod
    async def get_project_sessions(
        self,
        project_id: str,
        page: int = 1,
        page_size: int = 100,
    ) -> list[PlatformSession]:
        """Get all sessions in a project."""
        ...

    @abc.abstractmethod
    async def get_project_by_session(
        self, session_id: str, creator: str
    ) -> ChatUIProject | None:
        """Get the project that a session belongs to."""
        ...
