"""Scoped, immutable site cookie snapshots for native parser protocols."""

import hashlib
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from astrbot.core.bilibili_account import (
    AccountCredentials,
    AccountProfile,
    CredentialStore,
    CredentialStoreError,
    _normalise_cookies,
)
from astrbot.core.source_images import SourceImages
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path


def _domain_matches(host: str, domain: str) -> bool:
    host = host.lower().rstrip(".")
    domain = domain.lower().strip()
    if not host or not domain:
        return False
    if domain.startswith("."):
        bare = domain[1:]
        return host == bare or host.endswith("." + bare)
    return host == domain


def _path_matches(req_path: str, cookie_path: str) -> bool:
    cookie_path = cookie_path or "/"
    req_path = req_path or "/"
    if req_path == cookie_path:
        return True
    if not req_path.startswith(cookie_path):
        return False
    return cookie_path.endswith("/") or req_path[len(cookie_path)] == "/"


@dataclass(frozen=True)
class CookieSnapshot:
    """Immutable site credential snapshot without leaking secret values in repr."""

    fingerprint: str
    entries: tuple[tuple[str, str, bool, int, str, str], ...] = field(
        default=(), repr=False
    )

    @classmethod
    def from_pairs(
        cls,
        site: str,
        pairs,
        *,
        allowed_hosts: tuple[str, ...] = (),
    ) -> "CookieSnapshot":
        """Construct an immutable CookieSnapshot from (name, value) pairs."""
        hosts = tuple(
            h.strip().lower() for h in allowed_hosts if isinstance(h, str) and h.strip()
        ) or ("",)
        rows = []
        for host in hosts:
            domain = host if not host or host.startswith(".") else f".{host}"
            for name, value in pairs:
                key = str(name).strip()
                if key:
                    rows.append((domain, "/", False, 0, key, str(value).strip()))
        identity = json.dumps([site, rows], ensure_ascii=False, separators=(",", ":"))
        return cls(hashlib.sha256(identity.encode()).hexdigest(), tuple(rows))

    def header(self, url: str) -> str:
        """Render the matching Cookie header for one target URL."""
        if not self.entries:
            return ""
        parsed = urlsplit(str(url))
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        is_https = parsed.scheme.lower() == "https"
        now = time.time()
        pairs = []
        seen = set()
        for domain, cpath, secure, expires, name, value in self.entries:
            if not name or name in seen:
                continue
            if secure and not is_https:
                continue
            if expires and expires > 0 and expires < now:
                continue
            if domain and not _domain_matches(host, domain):
                continue
            if not _path_matches(path, cpath):
                continue
            seen.add(name)
            pairs.append(f"{name}={value}")
        return "; ".join(pairs)


class ParserCookies:
    """Manage read-only cookie snapshots and atomic Bilibili QR credential saves."""

    SITES = frozenset({"bilibili", "weibo", "douyin", "kuaishou", "xhs", "xiaoheihe"})

    def __init__(self, root=None, *, context=None):
        data = Path(get_astrbot_plugin_data_path())
        self.root = (
            Path(root) if root is not None else data / "astrbot_plugin_parser/cookies"
        )
        self._context = context
        self._explicit = None
        account_dir = (
            self.root if root is not None else data / "astrbot_plugin_listen_music"
        )
        self.account = CredentialStore(
            account_dir / "accounts.json", legacy=self._legacy_account
        )

    @classmethod
    def for_context(cls, context):
        """Share one account across plugin startup order and hot reloads."""
        owner = getattr(context, "_instance_parser_cookies", None)
        if not isinstance(owner, cls):
            owner = cls(context=context)
            context._instance_parser_cookies = owner
        return owner

    def _legacy_account(self):
        """Use old parser login sources only before the first shared login or logout."""
        configuration = getattr(self._context, "companion_configuration", {})
        settings = (
            configuration.get("parser", {})
            if isinstance(configuration, Mapping)
            else {}
        )
        explicit = next(
            (
                item.get("cookies")
                for item in settings.get("parsers_template", ())
                if isinstance(item, Mapping)
                and item.get("__template_key") == "bilibili"
            ),
            self._explicit,
        )
        snapshot = self._snapshot("bilibili", explicit)
        header = snapshot.header("https://api.bilibili.com/x/web-interface/nav")
        pairs = (item.partition("=") for item in header.split("; "))
        values = _normalise_cookies(
            {
                name: value
                for name, _, value in pairs
                if name in {"SESSDATA", "bili_jct", "DedeUserID"}
            }
        )
        if not values.get("SESSDATA"):
            return None
        return AccountCredentials(values, AccountProfile())

    async def bilibili_version(self):
        """Capture the account version before starting an administrator QR login."""
        await self.account.load()
        return self.account.version

    async def save_bilibili(self, credentials, *, expected, guard):
        """Publish a confirmed parser login through the same store as the music UI."""
        if (
            not isinstance(credentials, dict)
            or not credentials.get("SESSDATA")
            or set(credentials)
            - {"SESSDATA", "bili_jct", "DedeUserID", "ac_time_value"}
            or _normalise_cookies(credentials) != credentials
            or not callable(guard)
        ):
            raise ValueError("Complete original Bilibili credentials are required")
        return await self.account.save(
            AccountCredentials(dict(credentials), AccountProfile(), time.time()),
            expected=expected,
            guard=guard,
        )

    async def snapshot(self, site, explicit):
        """Read a scoped, immutable credential snapshot for a single site."""
        if site != "bilibili":
            return await SourceImages._disk(self._snapshot, site, explicit)
        self._explicit = explicit
        try:
            record = await self.account.load()
        except CredentialStoreError:
            raise ValueError("bilibili_account_unavailable") from None
        cookies = record.cookies if record else {}
        rows = tuple(
            (".bilibili.com", "/", True, 0, name, cookies[name])
            for name in ("SESSDATA", "bili_jct", "DedeUserID")
            if cookies.get(name)
        )
        digest = hashlib.sha256(json.dumps([site, rows]).encode()).hexdigest()
        return CookieSnapshot(digest, rows)

    def _snapshot(self, site, explicit):
        """Parse one fixed complete configuration without persisting normalized data."""
        if (
            site not in self.SITES
            or explicit is not None
            and not isinstance(explicit, str)
        ):
            raise ValueError("Parser credential configuration is invalid")
        value, mode = explicit or "", "text"
        if not value:
            path = self.root / (site + "_cookies.txt")
            if site == "bilibili" and (self.root / "bilibili_credential.json").exists():
                path, mode = self.root / "bilibili_credential.json", "json"
            if path.exists():
                if not path.resolve().is_relative_to(self.root.resolve()):
                    raise ValueError(
                        "Parser credential file escaped its configuration root"
                    )
                try:
                    before = path.stat()
                    value = path.read_bytes().decode("utf-8-sig")
                    after = path.stat()
                except (OSError, UnicodeError):
                    raise ValueError("Parser credential file is unavailable") from None
                if (before.st_ino, before.st_size, before.st_mtime_ns) != (
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                ):
                    raise ValueError("Parser credential file changed during reading")
        rows = []
        if mode == "json":
            try:
                document = json.loads(value)
            except ValueError:
                raise ValueError("Parser credential JSON is invalid") from None
            if not isinstance(document, dict):
                raise ValueError("Parser credential JSON is invalid")
            aliases = {
                "sessdata": "SESSDATA",
                "dedeuserid": "DedeUserID",
                "bili_jct": "bili_jct",
            }
            for name, content in document.items():
                canonical = aliases.get(name.lower(), name)
                if canonical in document and canonical != name:
                    continue
                if not isinstance(content, (str, int)) or isinstance(content, bool):
                    raise ValueError("Parser credential value is invalid")
                rows.append((".bilibili.com", "/", True, 0, canonical, str(content)))
        else:
            candidates = []
            for line in value.splitlines():
                line = line.lstrip()
                if line.startswith("#HttpOnly_"):
                    line = line.removeprefix("#HttpOnly_")
                if not line or line.startswith("#"):
                    continue
                fields = line.split("\t")
                if len(fields) != 7:
                    continue
                domain, _flag, cpath, secure_raw, exp_raw, name, content = fields
                try:
                    expires = int(exp_raw) if exp_raw else 0
                except ValueError:
                    expires = 0
                candidates.append(
                    (
                        domain.strip(),
                        cpath.strip() or "/",
                        secure_raw.strip().upper() == "TRUE",
                        expires,
                        name.strip(),
                        content.strip(),
                    )
                )
            if candidates:
                rows.extend(candidates)
            elif value.strip():
                default_domain = {
                    "bilibili": ".bilibili.com",
                    "weibo": ".weibo.cn",
                    "douyin": ".douyin.com",
                    "kuaishou": ".kuaishou.com",
                    "xhs": ".xiaohongshu.com",
                    "xiaoheihe": ".xiaoheihe.cn",
                }.get(site, "")
                for piece in value.split(";"):
                    piece = piece.strip()
                    if "=" not in piece:
                        continue
                    name, content = piece.split("=", 1)
                    name = name.strip()
                    if name:
                        rows.append(
                            (default_domain, "/", False, 0, name, content.strip())
                        )
        identity = json.dumps([site, rows], ensure_ascii=False, separators=(",", ":"))
        return CookieSnapshot(
            hashlib.sha256(identity.encode()).hexdigest(), tuple(rows)
        )
