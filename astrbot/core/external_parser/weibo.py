"""Original Weibo status projection using the host parser's shared transport."""

from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import json
from urllib.parse import urlsplit

import httpx


class WeiboError(ValueError):
    """Bounded technical Weibo failure without private response data."""


class _WeiboTextExtractor(HTMLParser):
    """Convert Weibo status HTML into plain text preserving emoji alt text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "br":
            self._parts.append("\n")
        if tag == "img" and values.get("alt"):
            self._parts.append(str(values["alt"]))
        if tag == "a" and isinstance(values.get("href"), str):
            return

    def handle_endtag(self, tag):
        if tag in {"p", "div"}:
            self._parts.append("\n")

    def handle_data(self, data):
        self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts).strip()


def _html_to_text(raw: str) -> str:
    parser = _WeiboTextExtractor()
    parser.feed(raw or "")
    parser.close()
    return parser.text()


def _parse_created_at(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return parsedate_to_datetime(value.strip()).timestamp()
        except (TypeError, ValueError):
            return None
    return None


class WeiboProtocol:
    """Fetch complete Weibo status and retweeted status through m.weibo.cn."""

    def __init__(self, client, *, headers=None, timeout=15, credentials=None):
        self.client = client
        self.credentials = credentials
        self.timeout = timeout
        self.headers = httpx.Headers(
            {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148",
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://m.weibo.cn/",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        if headers is not None:
            if not isinstance(headers, Mapping):
                raise ValueError("Parser headers must be an object")
            self.headers.update(headers)

    async def _json(self, endpoint, identifier):
        if endpoint not in {"show", "extend"} or not isinstance(identifier, str) or not identifier:
            raise WeiboError("weibo_target_invalid")
        url = f"https://m.weibo.cn/statuses/{endpoint}?id={identifier}"
        headers = httpx.Headers(self.headers)
        headers["Referer"] = f"https://m.weibo.cn/detail/{identifier}"
        site_cookie = headers.get("cookie")
        if self.credentials is not None:
            cred_cookie = self.credentials.header(url)
            if cred_cookie:
                site_cookie = cred_cookie
        request = self.client.build_request(
            "GET",
            url,
            headers=headers,
            timeout=self.timeout,
        )
        request.headers.pop("cookie", None)
        request.headers.pop("authorization", None)
        if site_cookie:
            request.headers["Cookie"] = site_cookie
        try:
            response = await self.client.send(
                request, follow_redirects=False, auth=None
            )
        except httpx.HTTPError:
            raise WeiboError("weibo_transport_error") from None
        if response.status_code != 200:
            raise WeiboError(f"weibo_http_{response.status_code}")
        if "application/json" not in response.headers.get("content-type", "").lower():
            raise WeiboError("weibo_content_type_invalid")
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            raise WeiboError("weibo_json_invalid") from None
        if (
            not isinstance(payload, dict)
            or payload.get("ok") != 1
            or not isinstance(payload.get("data"), dict)
        ):
            raise WeiboError("weibo_status_unavailable")
        return payload["data"]

    async def status(self, identifier):
        """Read status plus expanded longText on both root and retweeted status."""
        root = await self._json("show", str(identifier))
        current = root
        depth = 0
        while isinstance(current, dict) and depth < 4:
            depth += 1
            long_text = current.get("longText")
            complete = (
                long_text.get("longTextContent")
                if isinstance(long_text, dict)
                else None
            )
            if current.get("isLongText") and not complete:
                source_id = (
                    current.get("idstr") or current.get("id") or current.get("bid")
                )
                if source_id:
                    try:
                        extended = await self._json("extend", str(source_id))
                        full_text = extended.get("longTextContent")
                        if isinstance(full_text, str) and full_text:
                            current["longText"] = {"longTextContent": full_text}
                    except WeiboError:
                        pass
            current = current.get("retweeted_status")
        return root

    async def posts(self, identifier):
        """Project a Weibo status and its retweeted chain into canonical parser posts."""
        root = await self.status(identifier)
        records = []
        current = root
        seen: set[str] = set()
        while isinstance(current, dict) and len(records) < 4:
            identity = current.get("idstr") or current.get("id") or current.get("bid")
            if identity is None or not str(identity):
                raise WeiboError("weibo_identity_unavailable")
            identity_str = str(identity)
            if identity_str in seen:
                break
            seen.add(identity_str)
            user = current.get("user") or {}
            user_id = user.get("idstr") or user.get("id")
            name = user.get("screen_name")
            if not isinstance(name, str) or not name:
                name = "微博用户"
            long_text = current.get("longText") or {}
            text = long_text.get("longTextContent") or current.get("text")
            plain = _html_to_text(text if isinstance(text, str) else "")
            assets = []
            page = current.get("page_info") or {}
            urls = page.get("urls") or {}
            if isinstance(urls, dict):
                video_urls = [
                    urls[key]
                    for key in ("mp4_720p_mp4", "mp4_hd_mp4", "mp4_ld_mp4", "stream_url_hd", "stream_url")
                    if urls.get(key)
                    and isinstance(urls[key], str)
                    and urlsplit(urls[key]).scheme in {"http", "https"}
                ]
                if video_urls:
                    entry = {"kind": "video", "uri": video_urls[0]}
                    if len(video_urls) > 1:
                        entry["backup_uris"] = video_urls[1:]
                    assets.append(entry)
            for picture in current.get("pics") or []:
                if not isinstance(picture, dict):
                    continue
                original = picture.get("large") or {}
                uri = original.get("url") or picture.get("url")
                if isinstance(uri, str) and urlsplit(uri).scheme in {"http", "https"}:
                    assets.append({"kind": "image", "uri": uri})
            bid = current.get("bid") or str(identity)
            retweet = current.get("retweeted_status")
            repost_id = None
            if isinstance(retweet, dict):
                rt_id = retweet.get("idstr") or retweet.get("id") or retweet.get("bid")
                if rt_id:
                    repost_id = f"weibo:{rt_id}"
            records.append(
                {
                    "source_id": f"weibo:{identity_str}",
                    "repost_id": repost_id,
                    "payload": {
                        "source_kind": "parsed_post",
                        "site": "weibo",
                        "url": f"https://m.weibo.cn/detail/{bid}",
                        "title": page.get("title") if isinstance(page.get("title"), str) else None,
                        "text": plain,
                        "author": {
                            "platform": "weibo",
                            "user_id": str(user_id) if user_id is not None else None,
                            "name": name,
                            "identity_state": "known" if user_id is not None else "unavailable",
                        },
                        "occurred_at": _parse_created_at(current.get("created_at")),
                        "assets": assets,
                        "original": current,
                    },
                }
            )
            current = retweet
        if not records:
            raise WeiboError("weibo_status_unavailable")
        return records
