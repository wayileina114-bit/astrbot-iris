"""Instance-owned Bilibili login shared by the parser and music UI."""

import hashlib
import json
import os
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from astrbot.core.source_images import SourceImages

_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


class AccountError(RuntimeError):
    """Base error for account operations safe to surface to an administrator."""


class CredentialStoreError(AccountError):
    """Raised when the credential file cannot be decoded or persisted."""


@dataclass(frozen=True, slots=True)
class AccountProfile:
    """Non-sensitive Bilibili account metadata displayed in the WebUI."""

    display_name: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {"display_name": self.display_name}


@dataclass(frozen=True, slots=True)
class AccountCredentials:
    """Persisted Bilibili credentials; cookies are intentionally omitted from repr."""

    cookies: Mapping[str, str] = field(repr=False)
    profile: AccountProfile = field(default_factory=AccountProfile)
    saved_at: float = 0.0


def _normalise_message(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace("\x00", "")
    return text[:240] or None


def _normalise_profile(
    value: AccountProfile | Mapping[str, Any] | None,
) -> AccountProfile:
    if isinstance(value, AccountProfile):
        display_name = value.display_name
    elif isinstance(value, Mapping):
        display_name = value.get("display_name") or value.get("nickname")
    else:
        display_name = getattr(value, "display_name", None)
    return AccountProfile(display_name=_normalise_message(display_name))


def _normalise_cookies(value: Mapping[str, str] | None) -> dict[str, str]:
    """Validate a cookie map before it can later become an HTTP header."""
    if not isinstance(value, Mapping):
        return {}
    cookies: dict[str, str] = {}
    for raw_name, raw_value in value.items():
        if not isinstance(raw_name, str) or not isinstance(raw_value, str):
            continue
        name = raw_name.strip()
        cookie = raw_value.strip()
        if (
            not name
            or not cookie
            or len(name) > 256
            or len(cookie) > 8192
            or "\x00" in cookie
            or "\r" in name
            or "\n" in name
            or "\r" in cookie
            or "\n" in cookie
            or ";" in cookie
            or not _COOKIE_NAME_RE.fullmatch(name)
        ):
            continue
        cookies[name] = cookie
    return cookies


def _encode_credentials(record: AccountCredentials | None) -> bytes:
    payload: dict[str, object] = {"version": 1}
    if record is not None:
        payload["bilibili"] = {
            "cookies": dict(record.cookies),
            "profile": record.profile.as_dict(),
            "saved_at": record.saved_at,
        }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def _decode_credentials(raw: bytes) -> AccountCredentials | None:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CredentialStoreError("账号凭证文件无法读取") from exc
    if not isinstance(payload, Mapping) or payload.get("version") != 1:
        raise CredentialStoreError("账号凭证文件格式不受支持")

    raw_record = payload.get("bilibili")
    if raw_record is None:
        return None
    if not isinstance(raw_record, Mapping):
        raise CredentialStoreError("账号凭证文件格式不正确")
    cookies = _normalise_cookies(raw_record.get("cookies"))
    if not cookies.get("SESSDATA"):
        raise CredentialStoreError("B 站登录信息不完整")
    saved_at = raw_record.get("saved_at")
    return AccountCredentials(
        cookies=cookies,
        profile=_normalise_profile(raw_record.get("profile")),
        saved_at=float(saved_at) if isinstance(saved_at, (int, float)) else 0.0,
    )


class CredentialStore:
    """One credential snapshot and serialized file commits for one AstrBot instance."""

    def __init__(self, path: str | Path, *, legacy=None) -> None:
        self.path = Path(path)
        self._legacy = legacy
        self._lock = threading.Lock()
        self.current: AccountCredentials | None = None
        self.version: str | None = None
        self.storage_error = False

    def _read(self) -> tuple[bytes | None, str | None]:
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise CredentialStoreError("账号凭证路径无效")
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            if self._legacy is None:
                return None, None
            record = self._legacy()
            if record is None:
                return None, None
            raw = _encode_credentials(record)
        return raw, hashlib.sha256(raw).hexdigest()

    def _load_sync(self):
        with self._lock:
            try:
                raw, version = self._read()
                self.version = version
                self.current = _decode_credentials(raw) if raw is not None else None
                self.storage_error = False
            except (OSError, ValueError, CredentialStoreError) as exc:
                self.current = None
                self.storage_error = True
                raise CredentialStoreError("账号凭证文件无法读取") from exc
            return self.current

    async def load(self) -> AccountCredentials | None:
        return await SourceImages._disk(self._load_sync)

    async def save(
        self,
        record: AccountCredentials | None,
        *,
        expected: str | None = None,
        guard: Callable[[], bool] | None = None,
    ) -> bool:
        """Commit one login or logout without racing an older QR scan.

        Args:
            record: Validated credentials, or None to persist a signed-out state.
            expected: Snapshot version when the guarded login began.
            guard: Live authority check for a login. Logout is unconditional.

        Returns:
            False if the login was superseded or lost its authority.
        """
        payload = _encode_credentials(record)
        if record is None:
            # Keep a tombstone even when already signed out. A pending QR must
            # never restore an old session or fall back to legacy parser files.
            payload = json.dumps({"version": 1, "logout": uuid4().hex}).encode()
        checked = _decode_credentials(payload)
        return await SourceImages._disk(
            self._write_sync, payload, checked, expected, guard
        )

    def _write_sync(self, payload, checked, expected, guard):
        with self._lock:
            temporary = self.path.with_name(f".{uuid4().hex}.tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.is_symlink() or self.path.parent.is_symlink():
                    raise CredentialStoreError("账号凭证路径无效")
                if guard is not None and (not guard() or self._read()[1] != expected):
                    return False
                descriptor = os.open(
                    temporary,
                    os.O_CREAT | os.O_WRONLY | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o600,
                )
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                if guard is not None and (self._read()[1] != expected or not guard()):
                    return False
                try:
                    os.replace(temporary, self.path)
                except PermissionError:
                    if not self.path.is_file() or self.path.read_bytes() != payload:
                        raise
                self.current = checked
                self.version = hashlib.sha256(payload).hexdigest()
                self.storage_error = False
                return True
            except (OSError, ValueError) as exc:
                raise CredentialStoreError("账号凭证文件无法保存") from exc
            finally:
                temporary.unlink(missing_ok=True)
