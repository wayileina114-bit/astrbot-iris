"""Original Xiaohongshu note projection using the host parser's page-state reader."""

from collections.abc import Mapping
import re
from urllib.parse import urlsplit

import httpx

from .page_state import PageStateError, read_page_state


class XhsError(ValueError):
    """Bounded Xiaohongshu source failure without private response content."""


class XhsProtocol:
    """Borrow the parser's scoped client, credentials and page-state reader."""

    def __init__(self, client, *, headers=None, timeout=15, credentials=None):
        self.client, self.timeout, self.credentials = client, timeout, credentials
        self.headers = httpx.Headers(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml",
                "Referer": "https://www.xiaohongshu.com/",
            }
        )
        if headers is not None:
            if not isinstance(headers, Mapping):
                raise ValueError("Parser headers must be an object")
            self.headers.update(headers)

    async def posts(self, url):
        """Read one Xiaohongshu note through fixed public share/note hosts."""

        def target(current):
            parsed = urlsplit(current)
            host = (parsed.hostname or "").lower()
            if (
                parsed.scheme not in {"http", "https"}
                or parsed.username
                or parsed.password
                or parsed.port not in {None, 80, 443}
            ):
                raise ValueError("Invalid Xiaohongshu target")
            if host in {"xhslink.com", "www.xhslink.com", "xhslink.cn", "www.xhslink.cn"}:
                if re.fullmatch(r"/[A-Za-z0-9/_-]+", parsed.path) is None:
                    raise ValueError("Invalid Xiaohongshu short target")
                return current, None, False
            if host in {"xiaohongshu.com", "www.xiaohongshu.com"}:
                match = re.fullmatch(
                    r"/(?:explore|discovery/item|user/profile/[^/]+)/([0-9a-fA-F]{16,32})/?",
                    parsed.path,
                )
                if match is None:
                    raise ValueError("Invalid Xiaohongshu note path")
                return current, match[1], True
            raise ValueError("Invalid Xiaohongshu host")

        try:
            document, identity = await read_page_state(
                self.client,
                url,
                target=target,
                assignment="window.__INITIAL_STATE__",
                headers=self.headers,
                credentials=self.credentials,
                timeout=self.timeout,
            )
        except PageStateError as error:
            raise XhsError("xhs_" + str(error)) from None
        return self._project(document, identity)

    @staticmethod
    def _project(document, identity):
        try:
            note = (
                document.get("note", {})
                .get("noteDetailMap", {})
                .get(identity, {})
                .get("note")
            )
            if not isinstance(note, dict) or not note:
                note = document.get("noteData", {}).get("data", {}).get("noteData")
            if not isinstance(note, dict) or not note:
                raise XhsError("xhs_note_unavailable")
            actual = note.get("noteId") or note.get("id")
            if actual is not None and str(actual) != str(identity):
                raise XhsError("xhs_note_identity_mismatch")
            title, body, user = note.get("title"), note.get("desc"), note.get("user")
            if not isinstance(user, dict):
                raise XhsError("xhs_author_invalid")
            name = user.get("nickname", user.get("nickName"))
            if not isinstance(name, str) or not name:
                raise XhsError("xhs_author_invalid")
            author_id = user.get("userId", user.get("id"))
            assets = []
            if note.get("type") == "video":
                streams = (note.get("video") or {}).get("media", {}).get("stream", {})
                selected = []
                if isinstance(streams, dict):
                    for codec in ("h264", "h265", "av1"):
                        if streams.get(codec):
                            selected = streams.get(codec)
                            break
                if isinstance(selected, list) and selected and isinstance(selected[0], dict):
                    master = selected[0].get("masterUrl")
                    backups = selected[0].get("backupUrls")
                    urls = [
                        u
                        for u in [master, *(backups if isinstance(backups, list) else [])]
                        if isinstance(u, str) and u
                    ]
                    if urls:
                        entry = {"kind": "video", "uri": urls[0]}
                        if len(urls) > 1:
                            entry["backup_uris"] = urls[1:]
                        assets.append(entry)
            else:
                images = note.get("imageList", [])
                if not isinstance(images, list):
                    raise XhsError("xhs_images_invalid")
                for image in images:
                    if not isinstance(image, dict):
                        continue
                    urls = []
                    for key in ("urlDefault", "urlPre", "url"):
                        if image.get(key) and isinstance(image.get(key), str):
                            urls.append(image[key])
                    for info in image.get("infoList") or []:
                        if isinstance(info, dict) and isinstance(info.get("url"), str) and info["url"]:
                            if info["url"] not in urls:
                                urls.append(info["url"])
                    if urls:
                        entry = {"kind": "image", "uri": urls[0]}
                        if len(urls) > 1:
                            entry["backup_uris"] = urls[1:]
                        assets.append(entry)
            for asset in assets:
                for uri in (asset["uri"], *asset.get("backup_uris", [])):
                    parsed = urlsplit(uri)
                    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                        raise XhsError("xhs_media_invalid")
            timestamp = note.get("time")
            occurred_at = (
                timestamp / 1000
                if isinstance(timestamp, int) and not isinstance(timestamp, bool) and timestamp > 10**11
                else timestamp
                if isinstance(timestamp, int) and not isinstance(timestamp, bool)
                else None
            )
            return [
                {
                    "source_id": "xhs:" + str(identity),
                    "repost_id": None,
                    "payload": {
                        "source_kind": "parsed_post",
                        "site": "xhs",
                        "url": "https://www.xiaohongshu.com/explore/" + str(identity),
                        "title": title if isinstance(title, str) and title else None,
                        "text": body if isinstance(body, str) else "",
                        "author": {
                            "platform": "xhs",
                            "user_id": str(author_id) if author_id is not None else None,
                            "name": name,
                            "identity_state": "known" if author_id is not None else "unavailable",
                        },
                        "occurred_at": occurred_at,
                        "assets": assets,
                        "original": document,
                    },
                }
            ]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            if isinstance(error, XhsError):
                raise
            raise XhsError("xhs_note_incomplete") from None
