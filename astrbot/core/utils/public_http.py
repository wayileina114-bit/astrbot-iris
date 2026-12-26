"""Validate public HTTP targets, including resolved hosts and redirect destinations."""

import asyncio
import ipaddress
import socket
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

import aiohttp
import httpx
from yarl import URL

_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def _is_public_resolved_ip(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    # Allow DNS-only proxy fake-IP (198.18.0.0/15) for local TUN/proxy compatibility.
    if isinstance(address, ipaddress.IPv4Address) and address in _FAKE_IP_NETWORK:
        return True
    return bool(
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


async def _ensure_public_http_target(
    url: str,
    active_client: httpx.AsyncClient | None = None,
    *,
    allow_unresolved: bool = False,
) -> None:
    """Validate that an HTTP target URL and its resolved IPs are public."""
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Original resource HTTP target is invalid") from exc
    hostname = parsed.hostname or ""
    if (
        parsed.scheme not in {"https", "http"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or not _is_public_redirect_host(hostname)
    ):
        raise ValueError("Original resource HTTP target is not public")
    host = hostname.strip().rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
        return
    except ValueError:
        pass
    if isinstance(getattr(active_client, "_transport", None), httpx.MockTransport):
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, None, type=socket.SOCK_STREAM
        )
    except OSError as exc:
        if allow_unresolved:
            return
        raise ValueError("Original resource HTTP host could not be resolved") from exc
    if not infos:
        if allow_unresolved:
            return
        raise ValueError("Original resource HTTP host could not be resolved")
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = sockaddr[0].split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError("Original resource HTTP target is not public") from exc
        if not _is_public_resolved_ip(resolved_ip):
            raise ValueError("Original resource HTTP target is not public")


def _is_public_redirect_host(hostname: str) -> bool:
    host = hostname.strip().rstrip(".").lower()
    if (
        not host
        or host == "localhost"
        or host.endswith((".localhost", ".local", ".internal"))
    ):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." in host
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return bool(
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


class _PublicResolver(aiohttp.ThreadedResolver):
    """Check the actual addresses used by aiohttp, including DNS cache fills."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        records = await super().resolve(host, port, family)
        if not records or not all(
            _is_public_resolved_ip(ipaddress.ip_address(row["host"].split("%")[0]))
            for row in records
        ):
            raise OSError("Non-public HTTP address")
        return records


class _PublicDownloads:
    """Apply the same target policy before every GET and redirect."""

    def __init__(self, direct, operator, proxies, mirror):
        self.direct = direct
        self.operator = operator
        self.proxies = proxies
        self.mirror = mirror

    @asynccontextmanager
    async def get(self, target, *, headers=None, timeout=None, allow_redirects=True):
        """Follow bounded redirects without forwarding credentials or implicit netrc auth.

        Args:
            target: Public download URL or the configured package index.
            headers: Optional user agent for package index compatibility.
            timeout: Request timeout covering all redirect hops.
            allow_redirects: Return the first response when disabled.

        Yields:
            The final response with a bounded lifetime.

        Raises:
            ValueError: Invalid credentials, address, redirect, or proxy.
        """
        url = URL(target)
        agent = {"User-Agent": headers["User-Agent"]} if headers and "User-Agent" in headers else {}
        timeout = timeout or aiohttp.ClientTimeout(total=30)
        mirror = self.mirror
        async with asyncio.timeout(timeout.total):
            for _ in range(10):
                if (
                    url.scheme not in {"https", "http"}
                    or not url.host
                    or url.user is not None
                    or url.password is not None
                ):
                    raise ValueError("Invalid HTTP target")
                trusted = bool(
                    mirror
                    and url.origin() == mirror.origin()
                    and (url.path.rstrip("/") + "/").startswith(mirror.path.rstrip("/") + "/")
                    and ".." not in url.path.split("/")
                    and "\\" not in url.path
                )
                proxy = None
                if not trusted:
                    # A public hop must not grant access back to a private mirror.
                    mirror = None
                    if not _is_public_redirect_host(url.host):
                        raise ValueError("Non-public HTTP target")
                    if not proxy_bypass_environment(url.raw_authority, self.proxies):
                        for configured in (
                            self.proxies.get(url.scheme),
                            self.proxies.get("all"),
                        ):
                            if not configured:
                                continue
                            try:
                                candidate = URL(configured)
                            except ValueError as exc:
                                raise ValueError("Invalid operator proxy") from exc
                            if candidate.scheme in {"http", "https"}:
                                if not candidate.host:
                                    raise ValueError("Invalid operator proxy")
                                proxy = candidate
                                break
                            if (
                                candidate.scheme
                                in {"socks", "socks4", "socks4a", "socks5", "socks5h"}
                                and candidate.host
                            ):
                                continue
                            raise ValueError("Invalid operator proxy")
                        if proxy is not None:
                            # With an HTTP(S) proxy, the proxy resolves the target host.
                            # Check local DNS when available to block known private IPs,
                            # while allowing proxy-only networks without local DNS.
                            await _ensure_public_http_target(
                                str(url), allow_unresolved=True
                            )
                session = self.operator if proxy or trusted else self.direct
                async with session.get(
                    url, headers=agent, timeout=timeout, proxy=proxy, allow_redirects=False,
                ) as response:
                    location = response.headers.get("Location") or response.headers.get("URI")
                    if not allow_redirects or response.status not in {301, 302, 303, 307, 308} or not location:
                        yield response
                        return
                    next_url = url.join(URL(location))
                    if url.scheme == "https" and next_url.scheme != "https":
                        raise ValueError("Insecure HTTP redirect")
                    url = next_url
            raise ValueError("Too many HTTP redirects")


@asynccontextmanager
async def public_http_session(*, ssl=True, use_env_proxy=False, trusted_mirror=None):
    """Use isolated transports for public DNS and operator-selected endpoints.

    Args:
        ssl: Verified TLS settings for both connectors.
        use_env_proxy: Read environment proxies without inheriting netrc credentials.
        trusted_mirror: Exact package index from saved operator configuration.

    Yields:
        A read-only download client that checks each destination.
    """
    proxies = getproxies_environment() if use_env_proxy else {}
    mirror = None
    if trusted_mirror:
        candidate = URL(trusted_mirror)
        if (candidate.scheme in {"http", "https"} and candidate.host
                and candidate.user is None and candidate.password is None
                and not candidate.query_string and not candidate.fragment):
            mirror = candidate
    async with (
        aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=ssl, resolver=_PublicResolver()),
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
        ) as direct,
        aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=ssl),
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
        ) as operator,
    ):
        yield _PublicDownloads(direct, operator, proxies, mirror)
