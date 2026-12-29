"""Helpers for transporting portable button callback payloads."""

import asyncio
import atexit
import hashlib
import json
import math
import sqlite3
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path

from astrbot import logger
from astrbot.core.message.components import JSONValue

BUTTON_CALLBACK_PREFIX = "astrbot:"
BUTTON_CACHE_MAX_SIZE = 4096
BUTTON_ACTION_EXPIRED_MESSAGE = (
    "按钮已过期，请重新发起操作。 / This button has expired. Please start again."
)


class ButtonActionExpiredError(ValueError):
    """Indicate an expired callback that should receive an expiry notice."""


class _ButtonCallbackRegistry:
    """Store callback data behind compact, platform-safe tokens."""

    def __init__(self, *, max_cache_size: int = BUTTON_CACHE_MAX_SIZE) -> None:
        self._cache: OrderedDict[
            str, tuple[str, JSONValue | None, float | None]
        ] = OrderedDict()
        self._max_cache_size = max(1, int(max_cache_size))
        self._db_path: Path | None = None
        self._lock = threading.RLock()
        self._configure_lock = threading.Lock()
        self._sync_writes_by_gen: dict[int, int] = {}
        self._sync_writes_cond = threading.Condition(self._lock)
        self._config_generation = 0
        self._pending_writes: dict[
            str, tuple[str, JSONValue | None, float | None]
        ] = {}
        self._writer_executor: ThreadPoolExecutor | None = None
        self._last_write_future: Future[None] | None = None

    def _put_cache(
        self, token: str, entry: tuple[str, JSONValue | None, float | None]
    ) -> None:
        self._cache[token] = entry
        self._cache.move_to_end(token)
        while len(self._cache) > self._max_cache_size:
            self._cache.popitem(last=False)

    def _get_writer(self) -> ThreadPoolExecutor:
        if self._writer_executor is None:
            self._writer_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="button-callback-db",
            )
        return self._writer_executor

    @staticmethod
    def _has_running_event_loop() -> bool:
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    @staticmethod
    def _persist_token_sync(db_path: Path, token: str, payload: str) -> None:
        with (
            closing(sqlite3.connect(db_path, timeout=30)) as connection,
            connection,
        ):
            connection.execute(
                "INSERT INTO button_callbacks(token, payload) VALUES (?, ?) "
                "ON CONFLICT(token) DO UPDATE SET payload = excluded.payload",
                (token, payload),
            )

    def _persist_token_worker(
        self,
        db_path: Path,
        token: str,
        payload: str,
        entry: tuple[str, JSONValue | None, float | None],
        generation: int,
    ) -> None:
        try:
            self._persist_token_sync(db_path, token, payload)
        except Exception:
            logger.exception(
                "Failed to persist button callback token to %s", db_path
            )
        finally:
            with self._lock:
                if (
                    self._config_generation == generation
                    and self._pending_writes.get(token) is entry
                ):
                    self._pending_writes.pop(token, None)

    def flush(self, timeout: float | None = 5.0) -> None:
        """Wait for any background SQLite callback writes to finish."""
        with self._lock:
            fut = self._last_write_future
        if fut is not None:
            fut.result(timeout=timeout)

    def close(self, *, wait: bool = True) -> None:
        """Shut down the background SQLite writer executor cleanly."""
        with self._lock:
            executor = self._writer_executor
            self._writer_executor = None
            self._last_write_future = None
        if executor is not None:
            executor.shutdown(wait=wait)

    def configure(self, db_path: str | Path) -> None:
        """Enable persistent callback lookup using AstrBot's SQLite database.

        Args:
            db_path: Path to the initialized AstrBot SQLite database.
        """
        resolved_path = Path(db_path)
        # Perform SQLite connect + DDL outside self._lock so callers never block
        # behind a 30s SQLite busy timeout.
        with (
            closing(sqlite3.connect(resolved_path, timeout=30)) as connection,
            connection,
        ):
            connection.execute(
                "CREATE TABLE IF NOT EXISTS button_callbacks ("
                "token TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )

        with self._configure_lock:
            with self._lock:
                previous_path = self._db_path
                if previous_path == resolved_path:
                    return
                # Atomically pivot _db_path before draining so no concurrent
                # register() can enqueue additional writes for previous_path.
                pending_fut = self._last_write_future
                previous_gen = self._config_generation
                self._config_generation += 1
                self._db_path = resolved_path
                self._cache.clear()
                self._pending_writes.clear()

            if pending_fut is not None and previous_path is not None:
                try:
                    pending_fut.result(timeout=5.0)
                except TimeoutError:
                    logger.warning(
                        "Timed out waiting for pending button callback write to drain "
                        "while switching database from %s to %s",
                        previous_path,
                        resolved_path,
                    )
                except Exception:
                    logger.warning(
                        "Pending button callback write failed while switching database "
                        "from %s to %s",
                        previous_path,
                        resolved_path,
                        exc_info=True,
                    )
            if previous_path is not None:
                deadline = time.monotonic() + 5.0
                with self._sync_writes_cond:
                    while self._sync_writes_by_gen.get(previous_gen, 0) > 0:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            logger.warning(
                                "Timed out waiting for %d synchronous button callback "
                                "write(s) to drain while switching database from %s to %s",
                                self._sync_writes_by_gen.get(previous_gen, 0),
                                previous_path,
                                resolved_path,
                            )
                            break
                        self._sync_writes_cond.wait(timeout=remaining)

    def register(
        self, action_id: str, data: JSONValue | None, expires_at: float | None = None
    ) -> str:
        """Register one callback payload and return its compact token.

        Args:
            action_id: Stable identifier used to route the click.
            data: Optional JSON-compatible callback context.
            expires_at: Absolute callback deadline, or None if unlimited.

        Returns:
            A URL-safe token including the deadline in its identity.

        Raises:
            ValueError: If the payload is not JSON-compatible or expiry is not finite.
        """
        callback_payload = {"i": action_id, "d": data}
        if expires_at is not None:
            if not math.isfinite(expires_at):
                raise ValueError("Button callback expiry must be finite.")
            callback_payload["e"] = expires_at
        try:
            payload = json.dumps(
                callback_payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("Button callback data must be JSON-compatible.") from exc

        token = hashlib.blake2s(payload.encode("utf-8"), digest_size=16).hexdigest()
        entry = (action_id, deepcopy(data), expires_at)
        offload_db_path: Path | None = None
        sync_db_path: Path | None = None
        with self._lock:
            self._put_cache(token, entry)
            if self._db_path is not None:
                if self._has_running_event_loop():
                    offload_db_path = self._db_path
                    generation = self._config_generation
                    fut = self._get_writer().submit(
                        self._persist_token_worker,
                        offload_db_path,
                        token,
                        payload,
                        entry,
                        generation,
                    )
                    self._pending_writes[token] = entry
                    self._last_write_future = fut
                else:
                    sync_db_path = self._db_path
                    sync_gen = self._config_generation
                    self._sync_writes_by_gen[sync_gen] = (
                        self._sync_writes_by_gen.get(sync_gen, 0) + 1
                    )
        if sync_db_path is not None:
            try:
                self._persist_token_sync(sync_db_path, token, payload)
            finally:
                with self._sync_writes_cond:
                    remaining_sync = self._sync_writes_by_gen.get(sync_gen, 1) - 1
                    if remaining_sync <= 0:
                        self._sync_writes_by_gen.pop(sync_gen, None)
                        self._sync_writes_cond.notify_all()
                    else:
                        self._sync_writes_by_gen[sync_gen] = remaining_sync
        return token

    def _lookup_memory(
        self, token: str
    ) -> tuple[str, JSONValue | None, float | None] | None:
        with self._lock:
            cached = self._cache.get(token)
            if cached is not None:
                self._cache.move_to_end(token)
                return cached
            pending = self._pending_writes.get(token)
            if pending is not None:
                self._put_cache(token, pending)
                return pending
            return None

    def _load_from_db(self, token: str) -> tuple[str, JSONValue | None, float | None]:
        with self._lock:
            db_path = self._db_path
            generation = self._config_generation
        payload = None
        if db_path is not None:
            with closing(sqlite3.connect(db_path, timeout=30)) as connection:
                row = connection.execute(
                    "SELECT payload FROM button_callbacks WHERE token = ?",
                    (token,),
                ).fetchone()
                if row is not None:
                    payload = row[0]

        if payload is None:
            raise ValueError("Unknown AstrBot button callback token.")
        try:
            decoded = json.loads(payload)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid stored button callback payload.") from exc
        if not isinstance(decoded, dict) or not isinstance(decoded.get("i"), str):
            raise ValueError("Invalid stored button callback payload.")
        expires_at = decoded.get("e")
        if expires_at is not None and (
            not isinstance(expires_at, (int, float)) or not math.isfinite(expires_at)
        ):
            raise ValueError("Invalid stored button callback expiry.")
        entry = (decoded["i"], decoded.get("d"), expires_at)
        with self._lock:
            if self._config_generation == generation:
                self._put_cache(token, entry)
        return entry

    @staticmethod
    def _validate_and_unpack(
        cached: tuple[str, JSONValue | None, float | None], *, allow_expired: bool
    ) -> tuple[str, JSONValue | None]:
        if not allow_expired and cached[2] is not None and time.time() >= cached[2]:
            # Retain expiry metadata so repeated clicks also receive a notice.
            raise ButtonActionExpiredError("AstrBot button action has expired.")
        return cached[0], deepcopy(cached[1])

    def resolve(
        self, token: str, *, allow_expired: bool = False
    ) -> tuple[str, JSONValue | None]:
        """Resolve a callback token from memory or persistent storage.

        Args:
            token: Compact callback token returned by register().
            allow_expired: Resolve routing metadata for sending an expiry notice.

        Returns:
            The registered action identifier and callback data.

        Raises:
            ValueError: If the token is unknown, expired, or has an invalid payload.
        """
        cached = self._lookup_memory(token)
        if cached is None:
            cached = self._load_from_db(token)
        return self._validate_and_unpack(cached, allow_expired=allow_expired)

    async def resolve_async(
        self, token: str, *, allow_expired: bool = False
    ) -> tuple[str, JSONValue | None]:
        """Resolve a callback token while offloading SQLite cache misses off-loop."""
        cached = self._lookup_memory(token)
        if cached is None:
            cached = await asyncio.to_thread(self._load_from_db, token)
        return self._validate_and_unpack(cached, allow_expired=allow_expired)


_button_callback_registry = _ButtonCallbackRegistry()
atexit.register(_button_callback_registry.close)


def configure_button_callback_registry(db_path: str | Path) -> None:
    """Enable persistent callback tokens after the core database is initialized.

    Args:
        db_path: Path to AstrBot's SQLite database.
    """
    _button_callback_registry.configure(db_path)


def encode_button_callback(
    action_id: str,
    data: JSONValue | None = None,
    *,
    expires_at: float | None = None,
) -> str:
    """Encode a callback action as a compact opaque token.

    Args:
        action_id: Stable identifier used by plugin code to route the click.
        data: Optional JSON-compatible context returned with the click.
        expires_at: Absolute callback deadline shared by the action row.

    Returns:
        A compact token that does not expose callback data to the IM platform.

    Raises:
        ValueError: If action_id is empty, data is invalid, or expiry is not finite.
    """
    if not action_id:
        raise ValueError("Button action_id cannot be empty.")
    token = _button_callback_registry.register(action_id, data, expires_at)
    return f"{BUTTON_CALLBACK_PREFIX}{token}"


def decode_button_callback(
    payload: str, *, allow_expired: bool = False
) -> tuple[str, JSONValue | None]:
    """Resolve an AstrBot button callback token.

    Args:
        payload: The exact callback value returned by the IM platform.
        allow_expired: Resolve metadata only to route an expiry notice. The inbound
            ButtonInteraction must retain callback_data for pipeline validation.

    Returns:
        The action identifier and its optional JSON data.

    Raises:
        ValueError: If the payload is unknown, invalid, or expired.
    """
    if not payload.startswith(BUTTON_CALLBACK_PREFIX):
        raise ValueError("Not an AstrBot button callback payload.")
    token = payload.removeprefix(BUTTON_CALLBACK_PREFIX)
    if len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
        raise ValueError("Invalid AstrBot button callback token.")
    return _button_callback_registry.resolve(token, allow_expired=allow_expired)


async def decode_button_callback_async(
    payload: str, *, allow_expired: bool = False
) -> tuple[str, JSONValue | None]:
    """Async variant of ``decode_button_callback`` offloading SQLite cache misses."""
    if not payload.startswith(BUTTON_CALLBACK_PREFIX):
        raise ValueError("Not an AstrBot button callback payload.")
    token = payload.removeprefix(BUTTON_CALLBACK_PREFIX)
    if len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
        raise ValueError("Invalid AstrBot button callback token.")
    return await _button_callback_registry.resolve_async(
        token, allow_expired=allow_expired
    )
