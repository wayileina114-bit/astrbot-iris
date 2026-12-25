"""Retained Pixiv App API with a borrowed, host-owned HTTP transport."""

import asyncio
import hashlib
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx


class PixivError(ValueError):
    """A bounded source failure without upstream response text or credentials."""


@dataclass(frozen=True)
class PixivCredentials:
    """Explicit source credentials; no fields appear in representations.

    Args:
        refresh_token: Existing user-configured source refresh token.
        client_id: Retained public SDK application identifier.
        client_secret: Retained public SDK application credential.
        hash_secret: Retained public SDK request-signing salt.
    """

    # Public application constants retain the installed SDK protocol defaults.
    # The user refresh token is always explicit and never loaded from the environment.
    refresh_token: str = field(repr=False)
    client_id: str = field(default="MOBrBDS8blbauoSck0ZfDbtuzpyT", repr=False)
    client_secret: str = field(
        default="lsACyCD94FhDUtGTXi3QzcFE2uU1hqtDaKeqrdwj", repr=False
    )
    hash_secret: str = field(
        default="28c1fdd170a5204386cb1313c7077b34f83e4aaf4aa829ce78c231e05b0bae2c",
        repr=False,
    )


class PixivProtocol:
    """Read the existing App API without owning clients, downloads or storage.

    Args:
        client: Borrowed host-owned HTTP client, routed directly as the old SDK
            by its owner; Lolicon image proxies never apply to this client.
        credentials: Explicit original Pixiv source credentials.
        timeout: Total timeout for a login or read, including login-lock waits
            and authentication needed by that read.
    """

    def __init__(self, client, *, credentials, timeout=30):
        if (
            not isinstance(credentials, PixivCredentials)
            or any(
                not isinstance(value, str) or not value.strip()
                for value in (
                    credentials.refresh_token,
                    credentials.client_id,
                    credentials.client_secret,
                    credentials.hash_secret,
                )
            )
            or type(timeout) not in {int, float}
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Invalid Pixiv credentials or timeout")
        self.client = client
        self.credentials = credentials
        self.timeout = timeout
        self._access_token = ""
        self._expires_at = 0.0
        self._login_lock = asyncio.Lock()

    async def _json(self, method, url, *, headers, params=None, data=None):
        """Send one exact request without ambient cookies, auth or redirects.

        Args:
            method: Retained GET or refresh-token POST method.
            url: Program-selected original API endpoint.
            headers: Explicit endpoint headers; client defaults are not copied.
            params: Complete query for the selected read.
            data: Original OAuth form, only for the original OAuth endpoint.

        Returns:
            Original JSON object, or None for an actual detail HTTP 404.

        Raises:
            PixivError: Transport, status, JSON or upstream failure, without retry.
        """
        request = httpx.Request(
            method,
            url,
            headers=headers,
            params=params,
            data=data,
            extensions={"timeout": httpx.Timeout(self.timeout).as_dict()},
        )
        try:
            response = await self.client.send(
                request, auth=None, follow_redirects=False
            )
        except httpx.TimeoutException:
            raise PixivError("pixiv_transport_timeout") from None
        except httpx.HTTPError:
            raise PixivError("pixiv_transport_error") from None
        if (
            response.status_code == 404
            and url == "https://app-api.pixiv.net/v1/illust/detail"
        ):
            return None
        if response.status_code != 200:
            raise PixivError("pixiv_http_" + str(response.status_code))
        if "application/json" not in response.headers.get("content-type", "").lower():
            raise PixivError("pixiv_response_not_json")
        try:
            payload = response.json()
        except ValueError:
            raise PixivError("pixiv_invalid_json") from None
        if not isinstance(payload, dict) or "error" in payload:
            raise PixivError("pixiv_source_unavailable")
        return payload

    async def ensure_logged_in(self, *, _deadline=None):
        """Acquire one shared token with the retained 3000-second refresh window.

        Args:
            _deadline: Internal monotonic deadline shared with a containing read.

        Returns:
            Current access token. The configured refresh token remains unchanged,
            matching the old wrapper's fresh SDK instance on each refresh.

        Raises:
            PixivError: One login attempt failed or omitted an access token.
        """
        deadline = (
            asyncio.get_running_loop().time() + self.timeout
            if _deadline is None
            else _deadline
        )
        try:
            async with asyncio.timeout_at(deadline), self._login_lock:
                now = time.monotonic()
                if self._access_token and now < self._expires_at:
                    return self._access_token
                local_time = datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00"
                )
                token = await self._json(
                    "POST",
                    "https://oauth.secure.pixiv.net/auth/token",
                    headers={
                        "User-Agent": "PixivAndroidApp/5.0.234 (Android 11; Pixel 5)",
                        "X-Client-Time": local_time,
                        "X-Client-Hash": hashlib.md5(
                            (local_time + self.credentials.hash_secret).encode("utf-8")
                        ).hexdigest(),
                    },
                    data={
                        "get_secure_url": 1,
                        "client_id": self.credentials.client_id,
                        "client_secret": self.credentials.client_secret,
                        "grant_type": "refresh_token",
                        "refresh_token": self.credentials.refresh_token,
                    },
                )
                body = token.get("response")
                access = body.get("access_token") if isinstance(body, dict) else None
                if not isinstance(access, str) or not access.strip():
                    raise PixivError("pixiv_access_token_missing")
                self._access_token = access
                self._expires_at = now + 3000.0
                return access
        except asyncio.TimeoutError:
            raise PixivError("pixiv_transport_timeout") from None

    async def _read(self, route, params):
        """Read an original route using explicit source authentication.

        Args:
            route: Program-selected App API suffix.
            params: Original endpoint query.

        Returns:
            Complete original envelope, or None for detail HTTP 404.

        Raises:
            PixivError: Login or the selected read failed.
        """
        deadline = asyncio.get_running_loop().time() + self.timeout
        token = await self.ensure_logged_in(_deadline=deadline)
        try:
            async with asyncio.timeout_at(deadline):
                return await self._json(
                    "GET",
                    "https://app-api.pixiv.net/v1/" + route,
                    headers={
                        "App-OS": "ios",
                        "App-OS-Version": "12.2",
                        "App-Version": "7.6.2",
                        "User-Agent": "PixivIOSApp/7.6.2 (iOS 12.2; iPhone9,1)",
                        "Authorization": "Bearer " + token,
                    },
                    params=params,
                )
        except asyncio.TimeoutError:
            raise PixivError("pixiv_transport_timeout") from None

    async def search(self, tag, offset=0):
        """Read one original keyword-search page, preserving every artwork.

        Args:
            tag: Original keyword; no trimming, translation or rewriting occurs.
            offset: Original nonnegative pagination offset.

        Returns:
            All original artwork objects in source order, including duplicates.

        Raises:
            ValueError: Keyword or offset is invalid before any authentication.
            PixivError: Login, transport or source result failed.
        """
        if (
            not isinstance(tag, str)
            or not tag.strip()
            or type(offset) is not int
            or offset < 0
        ):
            raise ValueError("Invalid Pixiv search arguments")
        payload = await self._read(
            "search/illust",
            {
                "word": tag,
                "search_target": "partial_match_for_tags",
                "sort": "date_desc",
                "filter": "for_ios",
                "offset": offset,
            },
        )
        items = payload.get("illusts")
        if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
            raise PixivError("pixiv_artworks_missing")
        return items

    async def recommended(self, offset=0):
        """Read one original recommended page for the existing random flow.

        Args:
            offset: Original nonnegative pagination offset.

        Returns:
            All original artwork objects in source order.

        Raises:
            ValueError: Offset is invalid before any authentication.
            PixivError: Login, transport or source result failed.
        """
        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid Pixiv recommendation offset")
        payload = await self._read(
            "illust/recommended",
            {
                "content_type": "illust",
                "include_ranking_label": "true",
                "filter": "for_ios",
                "offset": offset,
            },
        )
        items = payload.get("illusts")
        if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
            raise PixivError("pixiv_artworks_missing")
        return items

    async def illust_detail(self, illust_id):
        """Read the original numeric artwork, without treating errors as absence.

        Args:
            illust_id: Positive original artwork integer or decimal string.

        Returns:
            Complete artwork object, or None for an absent detail or real 404.

        Raises:
            ValueError: ID is invalid before any authentication.
            PixivError: Login, transport or the requested artwork identity failed.
        """
        if (
            type(illust_id) not in {str, int}
            or re.fullmatch(r"[0-9]+", str(illust_id)) is None
            or int(illust_id) <= 0
        ):
            raise ValueError("Invalid Pixiv artwork ID")
        payload = await self._read("illust/detail", {"illust_id": illust_id})
        if payload is None:
            return None
        item = payload.get("illust")
        if item is not None and not isinstance(item, dict):
            raise PixivError("pixiv_artwork_invalid")
        if item is not None:
            identity = item.get("id")
            if (
                type(identity) not in {str, int}
                or re.fullmatch(r"[0-9]+", str(identity)) is None
                or int(identity) != int(illust_id)
            ):
                raise PixivError("pixiv_artwork_identity_invalid")
        return item
