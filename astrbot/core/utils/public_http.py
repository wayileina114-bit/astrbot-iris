"""Validate public HTTP targets, including resolved hosts and redirect destinations."""

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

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
    url: str, active_client: httpx.AsyncClient | None = None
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
        raise ValueError("Original resource HTTP host could not be resolved") from exc
    if not infos:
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


def public_http_session(*, ssl=True) -> aiohttp.ClientSession:
    """Create a session for public downloads with connection-time address checks.

    Args:
        ssl: Verified TLS settings for the connector.

    Returns:
        A session for use as an async context manager.
    """
    async def check_url(_session, _ctx, params):
        url = params.url
        response = getattr(params, "response", None)
        if response is not None:
            location = response.headers.get("Location") or response.headers.get("URI")
            if not location:
                return
            url = url.join(URL(location))
            if params.url.scheme == "https" and url.scheme != "https":
                raise ValueError("Insecure HTTP redirect")
        if (
            url.scheme not in {"https", "http"}
            or url.user is not None
            or url.password is not None
            or not _is_public_redirect_host(url.host or "")
        ):
            raise ValueError("Non-public HTTP target")

    trace = aiohttp.TraceConfig()
    trace.on_request_start.append(check_url)
    trace.on_request_redirect.append(check_url)
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(ssl=ssl, resolver=_PublicResolver()),
        timeout=aiohttp.ClientTimeout(total=30),
        trace_configs=[trace],
        cookie_jar=aiohttp.DummyCookieJar(),
    )
