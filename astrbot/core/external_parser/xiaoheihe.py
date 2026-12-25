"""Original Xiaoheihe BBS and game-topic protocol under host parser ownership."""

import asyncio
from collections.abc import Mapping
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlsplit

import httpx

from .xiaoheihe_content import project_link_post
from .xiaoheihe_game import extract_game_page, project_game_post
from .xiaoheihe_signing import signed_query


def _load_bootstrap() -> dict:
    path = Path(__file__).resolve().parents[1] / "resources/xiaoheihe_bootstrap.json"
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf8"))
            if isinstance(loaded, dict):
                return loaded
        except (OSError, ValueError):
            pass
    return {
        "os_type": "web",
        "x_app": "heybox_website",
        "x_client_type": "web",
        "version": "999.0.4",
    }


_BOOTSTRAP = _load_bootstrap()


class XiaoheiheError(ValueError):
    """Bounded technical Xiaoheihe failure without private response content."""


class XiaoheiheProtocol:
    """Fetch Xiaoheihe BBS links and game topic pages with bounded signing."""

    def __init__(
        self, client, *, headers=None, timeout=15, credentials=None, options=None
    ):
        self.client, self.timeout, self.credentials = client, timeout, credentials
        self.options = dict(options) if isinstance(options, Mapping) else {}
        self._anonymous_token = None
        self._anonymous_lock = asyncio.Lock()
        self.headers = httpx.Headers(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://www.xiaoheihe.cn/",
            }
        )
        if headers is not None:
            if not isinstance(headers, Mapping):
                raise ValueError("Parser headers must be an object")
            self.headers.update(headers)

    async def _json(self, url, *, params=None, body=None, anonymous_token=None):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in {
            "api.xiaoheihe.cn",
            "www.xiaoheihe.cn",
        }:
            raise XiaoheiheError("xiaoheihe_target_invalid")
        headers = httpx.Headers(self.headers)
        query = dict(_BOOTSTRAP)
        if isinstance(params, Mapping):
            query.update(params)
        if anonymous_token:
            query.setdefault("x_device_id", anonymous_token)
        signed = signed_query(parsed.path, timestamp=int(time.time()), extra=query)
        method = "POST" if body is not None else "GET"
        request = self.client.build_request(
            method,
            url,
            params=signed,
            json=body if body is not None else None,
            headers=headers,
            timeout=self.timeout,
        )
        request.headers.pop("cookie", None)
        request.headers.pop("authorization", None)
        if self.credentials is not None and (cookie := self.credentials.header(url)):
            request.headers["Cookie"] = cookie
        try:
            response = await self.client.send(
                request, follow_redirects=False, auth=None
            )
            if response.status_code != 200:
                raise XiaoheiheError(f"xiaoheihe_http_{response.status_code}")
            payload = response.json()
            if not isinstance(payload, dict):
                raise XiaoheiheError("xiaoheihe_json_invalid")
            return payload
        except (httpx.HTTPError, ValueError, TypeError, RecursionError) as error:
            if isinstance(error, XiaoheiheError):
                raise
            raise XiaoheiheError("xiaoheihe_transport_error") from None

    async def _request_context(self):
        if self._anonymous_token:
            return self._anonymous_token
        async with self._anonymous_lock:
            if self._anonymous_token:
                return self._anonymous_token
            try:
                response = await self._json(
                    "https://api.xiaoheihe.cn/account/guest_device/"
                )
                device = (response.get("detail") or {}).get("deviceId")
                if isinstance(device, str) and device.strip():
                    self._anonymous_token = device.strip()
            except XiaoheiheError:
                pass
            return self._anonymous_token

    async def posts(self, url):
        """Read one Xiaoheihe BBS post or game topic page.

        Args:
            url: Original BBS web/share target; no arbitrary endpoint is accepted.
        """
        target = urlsplit(str(url or ""))
        host = (target.hostname or "").lower()
        if target.scheme not in {"http", "https"} or host not in {
            "www.xiaoheihe.cn",
            "xiaoheihe.cn",
            "api.xiaoheihe.cn",
        }:
            raise XiaoheiheError("xiaoheihe_target_invalid")
        game_match = re.fullmatch(
            r"/app/topic/game/([a-z0-9_-]+)/([0-9]+)/?", target.path
        )
        if game_match:
            return [await self._game(game_match[2], game_match[1])]
        query = parse_qs(target.query, keep_blank_values=True)
        if host == "api.xiaoheihe.cn" and "appid" in query:
            ids, kinds = query.get("appid", []), query.get("game_type", [])
            if ids and re.fullmatch(r"[0-9]+", ids[0]):
                gtype = kinds[0] if kinds and kinds[0] else "pc"
                return [await self._game(ids[0], gtype)]
        link_match = re.fullmatch(r"/app/bbs/link/([0-9]+)/?", target.path)
        link_id = link_match[1] if link_match else None
        if link_id is None:
            candidates = parse_qs(target.query, keep_blank_values=True).get(
                "link_id", []
            )
            if candidates and re.fullmatch(r"[0-9]+", candidates[0]):
                link_id = candidates[0]
        if not link_id:
            raise XiaoheiheError("xiaoheihe_target_invalid")
        token = await self._request_context()
        try:
            response = await self._json(
                "https://api.xiaoheihe.cn/bbs/app/link/tree",
                params={"link_id": link_id},
                anonymous_token=token,
            )
            if response.get("status") != "ok" or not isinstance(
                response.get("result"), dict
            ):
                raise XiaoheiheError("xiaoheihe_post_unavailable")
            link = response["result"].get("link")
            record = project_link_post(
                link,
                original=response,
                use_original_image=bool(self.options.get("use_original_image")),
            )
            return [record]
        except (AttributeError, TypeError, ValueError) as error:
            if isinstance(error, XiaoheiheError):
                raise
            raise XiaoheiheError("xiaoheihe_post_incomplete") from None

    async def _game(self, identity, game_type):
        url = f"https://www.xiaoheihe.cn/app/topic/game/{game_type}/{identity}"
        headers = httpx.Headers(self.headers)
        headers["Accept"] = "text/html,application/xhtml+xml"
        request = self.client.build_request(
            "GET", url, headers=headers, timeout=self.timeout
        )
        request.headers.pop("cookie", None)
        request.headers.pop("authorization", None)
        if self.credentials is not None and (cookie := self.credentials.header(url)):
            request.headers["Cookie"] = cookie
        try:
            response = await self.client.send(
                request, follow_redirects=False, auth=None
            )
            if (
                response.status_code != 200
                or "html" not in response.headers.get("content-type", "").lower()
            ):
                raise XiaoheiheError(f"xiaoheihe_game_http_{response.status_code}")
            html_text = response.text
            game, fallback_media = extract_game_page(html_text, str(identity), str(game_type))
            if not isinstance(game, dict):
                raise XiaoheiheError("xiaoheihe_game_unavailable")
            steam = game.get("steam_appid", identity if game_type == "pc" else None)
            intro_response = None
            if steam is not None:
                try:
                    token = await self._request_context()
                    intro_response = await self._json(
                        "https://api.xiaoheihe.cn/game/get_game_detail/",
                        params={"appid": str(steam)},
                        anonymous_token=token,
                    )
                except XiaoheiheError:
                    intro_response = None
            return project_game_post(
                game,
                str(identity),
                str(game_type),
                intro_response=intro_response,
                page=html_text,
                fallback_media=fallback_media,
            )
        except (
            httpx.HTTPError,
            AttributeError,
            TypeError,
            ValueError,
        ) as error:
            if isinstance(error, XiaoheiheError):
                raise
            raise XiaoheiheError("xiaoheihe_game_failed") from None
