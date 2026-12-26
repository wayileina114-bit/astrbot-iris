"""Complete Douyin share-page projection using original host parser ownership."""

import asyncio
import json
import re
import time
from collections.abc import Mapping
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from astrbot.core.external_parser.cookies import CookieSnapshot
from astrbot.core.external_parser.page_state import PageStateError, read_page_state
from astrbot.core.utils.public_http import _ensure_public_http_target


class DouyinError(ValueError):
    """A bounded technical source failure without private response data."""


class DouyinProtocol:
    """Borrow the parser's scoped client, credentials and complete-page reader."""

    def __init__(self, client, *, headers=None, timeout=15, credentials=None):
        self.client, self.timeout, self.credentials = client, timeout, credentials
        self._anonymous, self._anonymous_lock = None, asyncio.Lock()
        self.headers = httpx.Headers(
            {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148",
                "Accept": "text/html,application/xhtml+xml",
                "Referer": "https://www.iesdouyin.com/",
            }
        )
        if headers is not None:
            if not isinstance(headers, Mapping):
                raise ValueError("Parser headers must be an object")
            self.headers.update(headers)

    async def posts(self, url):
        """Read exact original video/note data through bounded site redirects.

        Args:
            url: Actual Douyin, mobile/share, curated or short-share URL.

        Returns:
            A native source preserving original content, identities and media order.

        Raises:
            DouyinError: Target, complete page or actual source identity is invalid.
            CancelledError: Original reader closes the borrowed HTTP response.
        """

        def target(current):
            parsed = urlsplit(current)
            host = (parsed.hostname or "").lower()
            if (
                parsed.scheme not in {"http", "https"}
                or parsed.username
                or parsed.password
                or parsed.port not in {None, 80, 443}
            ):
                raise ValueError("Invalid Douyin target")
            if host in {"v.douyin.com", "jx.douyin.com"}:
                if re.fullmatch(r"/[A-Za-z0-9_-]+/?", parsed.path) is None:
                    raise ValueError("Invalid Douyin short target")
                return current, None, False
            if host in {"douyin.com", "www.douyin.com"}:
                match = re.fullmatch(r"/(video|note)/([0-9]+)/?", parsed.path)
            elif host in {"iesdouyin.com", "www.iesdouyin.com", "m.douyin.com"}:
                match = re.fullmatch(
                    r"/(?:share/)?(video|note|slides)/([0-9]+)/?", parsed.path
                )
            elif host == "jingxuan.douyin.com":
                modal = parse_qs(parsed.query).get("modal_id")
                if modal and re.fullmatch(r"[0-9]+", modal[0]):
                    canonical = f"https://www.iesdouyin.com/share/video/{modal[0]}/"
                    return canonical, modal[0], False
                raise ValueError("Invalid Douyin curated target")
            else:
                raise ValueError("Invalid Douyin host")
            if match is None:
                raise ValueError("Invalid Douyin source")
            kind = "note" if match[1] in {"note", "slides"} else "video"
            identity = match[2]
            canonical = f"https://www.iesdouyin.com/share/{kind}/{identity}/"
            return canonical, identity, host in {"douyin.com", "www.douyin.com"}

        creds = await self._site_credentials(url)
        try:
            document, identity = await read_page_state(
                self.client,
                url,
                target=target,
                assignment="window._ROUTER_DATA",
                headers=self.headers,
                credentials=creds,
                timeout=self.timeout,
            )
        except PageStateError as error:
            raise DouyinError("douyin_" + str(error)) from None
        return await self._project(document, identity)

    async def _fetch_json(self, url, credentials):
        headers = httpx.Headers(self.headers)
        headers["Accept"] = "application/json, text/plain, */*"
        request = self.client.build_request(
            "GET", url, headers=headers, timeout=self.timeout
        )
        request.headers.pop("cookie", None)
        request.headers.pop("authorization", None)
        if credentials is not None and (cookie := credentials.header(url)):
            request.headers["Cookie"] = cookie
        response = await self.client.send(
            request, stream=True, follow_redirects=False, auth=None
        )
        try:
            if response.status_code != 200:
                raise DouyinError(f"douyin_http_{response.status_code}")
            body = await response.aread()
            try:
                return json.loads(body.decode("utf-8"))
            except (ValueError, TypeError, RecursionError):
                raise DouyinError("douyin_json_invalid") from None
        finally:
            await response.aclose()

    async def _probe_video(self, token, referer):
        if not isinstance(token, str) or not token.strip():
            return None
        current = str(
            httpx.URL(
                "https://aweme.snssdk.com/aweme/v1/play/",
                params={"video_id": token.strip(), "ratio": "1080p", "line": "0"},
            )
        )
        for _ in range(4):
            headers = httpx.Headers(self.headers)
            headers["Referer"] = referer
            headers["Range"] = "bytes=0-0"
            try:
                request = self.client.build_request(
                    "GET", current, headers=headers, timeout=self.timeout
                )
                response = await self.client.send(
                    request, stream=True, follow_redirects=False, auth=None
                )
                try:
                    if response.status_code in {301, 302, 303, 307, 308} and response.headers.get("location"):
                        current = urljoin(current, response.headers["location"])
                        continue
                    if response.status_code in {200, 206}:
                        matched = re.search(
                            r"/([0-9]+)\s*$", response.headers.get("content-range", "")
                        )
                        size_str = (
                            matched.group(1)
                            if matched
                            else response.headers.get("content-length", "0")
                        )
                        if int(size_str or 0) > 0:
                            return current
                    return None
                finally:
                    await response.aclose()
            except (httpx.HTTPError, ValueError):
                return None
        return None

    async def _site_credentials(self, canonical):
        if self.credentials is not None and self.credentials.header(canonical):
            return self.credentials
        async with self._anonymous_lock:
            now = time.monotonic()
            if self._anonymous is not None and now - self._anonymous[0] < 1800:
                return self._anonymous[1]
            try:
                headers = httpx.Headers(self.headers)
                headers["Content-Type"] = "application/json"
                request = self.client.build_request(
                    "POST",
                    "https://ttwid.bytedance.com/ttwid/union/register/",
                    headers=headers,
                    json={
                        "region": "cn",
                        "aid": 1768,
                        "needFid": False,
                        "service": "www.ixigua.com",
                        "migrate_info": {"ticket": "", "source": "node"},
                        "cbUrlProtocol": "https",
                        "union": True,
                    },
                    timeout=self.timeout,
                )
                for key in ("cookie", "authorization", "proxy-authorization"):
                    request.headers.pop(key, None)
                response = await self.client.send(
                    request, follow_redirects=False, auth=None
                )
                token = None
                for raw_cookie in response.headers.get_list("set-cookie"):
                    try:
                        parsed = SimpleCookie()
                        parsed.load(raw_cookie)
                        morsel = parsed.get("ttwid")
                        if morsel is not None and morsel.value:
                            token = morsel.value
                            break
                    except (ValueError, CookieError):
                        continue
                if token is None:
                    result = response.json()
                    if not isinstance(result, dict) or result.get("status_code", 0) != 0:
                        return self.credentials
                    callback = result.get("redirect_url")
                    if isinstance(callback, str) and callback.startswith("https://"):
                        target = urlsplit(callback)
                        host = (target.hostname or "").lower()
                        if target.port not in (None, 443) or not any(
                            host == domain or host.endswith("." + domain)
                            for domain in ("bytedance.com", "ixigua.com", "douyin.com")
                        ):
                            return self.credentials
                        await _ensure_public_http_target(callback, self.client)
                        cb_request = self.client.build_request("GET", callback, timeout=self.timeout)
                        for key in ("cookie", "authorization", "proxy-authorization"):
                            cb_request.headers.pop(key, None)
                        cb_resp = await self.client.send(
                            cb_request, follow_redirects=False, auth=None
                        )
                        for raw_cookie in cb_resp.headers.get_list("set-cookie"):
                            try:
                                parsed = SimpleCookie()
                                parsed.load(raw_cookie)
                                morsel = parsed.get("ttwid")
                                if morsel is not None and morsel.value:
                                    token = morsel.value
                                    break
                            except (ValueError, CookieError):
                                continue
                if token:
                    snap = CookieSnapshot.from_pairs(
                        "douyin",
                        [("ttwid", token)],
                        allowed_hosts=("douyin.com", "iesdouyin.com"),
                    )
                    self._anonymous = (now, snap)
                    return snap
            except (httpx.HTTPError, ValueError, CookieError):
                pass
            return self.credentials

    async def _project(self, document, identity):
        try:
            loader = document.get("loaderData") if isinstance(document, dict) else None
            if not isinstance(loader, dict):
                raise DouyinError("douyin_loader_missing")
            candidates = []
            for page in ("video_(id)/page", "note_(id)/page", "slides_(id)/page"):
                value = loader.get(page)
                if not isinstance(value, dict):
                    continue
                res = value.get("videoInfoRes")
                if isinstance(res, dict) and isinstance(res.get("item_list"), list):
                    candidates.extend(
                        item for item in res["item_list"] if isinstance(item, dict)
                    )
            exact = [
                item for item in candidates if str(item.get("aweme_id")) == identity
            ]
            if len(exact) == 1:
                item = exact[0]
            elif len(candidates) == 1 and candidates[0].get("aweme_id") is None:
                item = candidates[0]
            else:
                raise DouyinError("douyin_item_unavailable")
            author = item.get("author") or {}
            name, author_id = author["nickname"], author.get("uid")
            if not isinstance(name, str) or not name:
                raise DouyinError("douyin_author_invalid")
            desc = item.get("desc")
            if not isinstance(desc, str):
                desc = ""
            assets = []
            images = item.get("images") or []
            if not isinstance(images, list):
                raise DouyinError("douyin_images_invalid")
            for image in images:
                if not isinstance(image, dict):
                    continue
                if image.get("video") is not None:
                    live_play = (image["video"].get("play_addr") or {}).get("url_list") or []
                    live_urls = [u for u in live_play if isinstance(u, str) and u.startswith(("http://", "https://"))]
                    if live_urls:
                        entry = {"kind": "video", "uri": live_urls[0]}
                        if len(live_urls) > 1:
                            entry["backup_uris"] = live_urls[1:]
                        assets.append(entry)
                        continue
                urls = [u for u in (image.get("url_list") or []) if isinstance(u, str) and u.startswith(("http://", "https://"))]
                if urls:
                    entry = {"kind": "image", "uri": urls[0]}
                    if len(urls) > 1:
                        entry["backup_uris"] = urls[1:]
                    assets.append(entry)
            if not images and item.get("video") is not None:
                play = item["video"].get("play_addr") or {}
                if play.get("url_list"):
                    raw_urls = [
                        u.replace("playwm", "play")
                        for u in play["url_list"]
                        if isinstance(u, str) and u.startswith(("http://", "https://"))
                    ]
                    if raw_urls:
                        entry = {"kind": "video", "uri": raw_urls[0]}
                        if len(raw_urls) > 1:
                            entry["backup_uris"] = raw_urls[1:]
                        assets.append(entry)
                elif not play.get("uri"):
                    raise DouyinError("douyin_video_unavailable")
            timestamp = item.get("create_time")
            canonical_url = f"https://www.douyin.com/video/{identity}"
            if not images and item.get("video"):
                play = item["video"].get("play_addr") or {}
                token = play.get("uri")
                if not token and assets:
                    for asset in assets:
                        values = parse_qs(urlsplit(asset["uri"]).query).get("video_id")
                        if values:
                            token = values[0]
                            break
                if token and not assets:
                    probed = await self._probe_video(token, canonical_url)
                    if probed:
                        assets.append({"kind": "video", "uri": probed})
            for asset in assets:
                for uri in (asset["uri"], *asset.get("backup_uris", [])):
                    parsed = urlsplit(uri)
                    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                        raise DouyinError("douyin_media_invalid")
            return [
                {
                    "source_id": "douyin:" + identity,
                    "repost_id": None,
                    "payload": {
                        "source_kind": "parsed_post",
                        "site": "douyin",
                        "url": canonical_url,
                        "title": None,
                        "text": desc,
                        "author": {
                            "platform": "douyin",
                            "user_id": str(author_id) if author_id is not None else None,
                            "name": name,
                            "identity_state": "known" if author_id is not None else "unavailable",
                        },
                        "occurred_at": int(timestamp) if type(timestamp) is int else None,
                        "assets": assets,
                        "original": document,
                    },
                }
            ]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            if isinstance(error, DouyinError):
                raise
            raise DouyinError("douyin_post_incomplete") from None
