"""Original Kuaishou photo/video data under the host parser's shared ownership."""

import re
from collections.abc import Mapping
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .page_state import PageStateError, read_page_state


class KuaishouError(ValueError):
    """A technical source failure without private response content or locators."""


class KuaishouProtocol:
    """Keep complete source data while borrowing the current site client."""

    def __init__(self, client, *, headers=None, timeout=15, credentials=None):
        self.client, self.timeout, self.credentials = client, timeout, credentials
        self.headers = httpx.Headers(
            {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148",
                "Accept": "text/html,application/xhtml+xml",
                "Referer": "https://v.kuaishou.com/",
            }
        )
        if headers is not None:
            if not isinstance(headers, Mapping):
                raise ValueError("Parser headers must be an object")
            self.headers.update(headers)

    async def posts(self, url):
        """Read a complete original source through its fixed public share hosts.

        Args:
            url: Actual original short-video, photo or share URL.

        Returns:
            One native parser source with original media order and full page data.

        Raises:
            KuaishouError: Target, identity, transport or complete content is invalid.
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
                raise ValueError("Invalid Kuaishou target")
            match = None
            if host in {"www.kuaishou.com", "kuaishou.com"}:
                match = re.fullmatch(r"/short-video/([A-Za-z0-9_-]+)/?", parsed.path)
            elif (
                host in {"v.m.chenzhongtech.com", "chenzhongtech.com"}
                or re.fullmatch(r"[a-z0-9-]+\.m\.chenzhongtech\.com", host) is not None
            ):
                match = re.fullmatch(
                    r"/fw/(?:photo|long-video)/([A-Za-z0-9_-]+)/?", parsed.path
                )
                if match:
                    current = urlunsplit(parsed._replace(path="/fw/photo/" + match[1]))
            elif (
                host != "v.kuaishou.com"
                or re.fullmatch(r"/[A-Za-z0-9_.-]+/?", parsed.path) is None
            ):
                raise ValueError("Invalid Kuaishou share target")
            if match is None and host != "v.kuaishou.com":
                raise ValueError("Invalid Kuaishou source")
            return (
                current,
                match[1] if match else None,
                host in {"www.kuaishou.com", "kuaishou.com"},
            )

        try:
            document, identity = await read_page_state(
                self.client,
                url,
                target=target,
                assignment="window.INIT_STATE",
                headers=self.headers,
                credentials=self.credentials,
                timeout=self.timeout,
            )
        except PageStateError as error:
            raise KuaishouError("kuaishou_" + str(error)) from None
        return self._project(document, identity)

    @staticmethod
    def _project(document, identity):
        """Bind one actual photo to complete original video and album resources.

        Args:
            document: Complete original structured page data.
            identity: Exact photo identity established by the requested page.

        Returns:
            One original native source; unknown author IDs remain explicitly unknown.

        Raises:
            KuaishouError: Source identity, author or declared media is malformed.
        """
        try:
            candidates = []
            queue = [(document, 0)]
            visited_nodes = 0
            while queue and visited_nodes < 512:
                node, depth = queue.pop(0)
                visited_nodes += 1
                if not isinstance(node, dict):
                    continue
                photo_obj = node.get("photo")
                if isinstance(photo_obj, dict):
                    candidates.append(photo_obj)
                if depth < 4:
                    for val in node.values():
                        if isinstance(val, dict):
                            queue.append((val, depth + 1))
            exact = [
                photo
                for photo in candidates
                if str(photo.get("id", photo.get("photoId"))) == identity
            ]
            if len(exact) == 1:
                photo = exact[0]
            elif len(candidates) == 1 and not (
                candidates[0].get("id") or candidates[0].get("photoId")
            ):
                photo = candidates[0]
            else:
                raise KuaishouError("kuaishou_photo_identity_unavailable")
            caption, name = photo.get("caption"), photo.get("userName")
            if not isinstance(caption, str) or not isinstance(name, str):
                raise KuaishouError("kuaishou_photo_incomplete")
            author_id = photo.get("userId", photo.get("user_id"))
            if author_id is not None and (
                isinstance(author_id, bool)
                or not isinstance(author_id, (str, int))
                or not str(author_id)
            ):
                raise KuaishouError("kuaishou_author_invalid")
            streams = photo.get("mainMvUrls", [])
            if not isinstance(streams, list):
                raise KuaishouError("kuaishou_video_invalid")
            assets, videos = [], [item["url"] for item in streams if item.get("url")]
            if videos:
                assets.append({"kind": "video", "uri": videos[0]})
                if len(videos) > 1:
                    assets[-1]["backup_uris"] = videos[1:]
            atlas = photo.get("ext_params", {}).get("atlas", {})
            cdns = atlas.get("cdnList", [])
            routes = atlas.get("list", [])
            if not isinstance(cdns, list) or not isinstance(routes, list):
                raise KuaishouError("kuaishou_album_invalid")
            if routes and not cdns:
                raise KuaishouError("kuaishou_album_unavailable")
            for route in routes:
                if not isinstance(route, str) or not route:
                    raise KuaishouError("kuaishou_image_invalid")
                urls = []
                for cdn in cdns:
                    base = cdn["cdn"]
                    if not isinstance(base, str) or not base:
                        raise KuaishouError("kuaishou_image_invalid")
                    if not base.startswith(("http://", "https://")):
                        base = "https://" + base
                    urls.append(urljoin(base.rstrip("/") + "/", route.lstrip("/")))
                assets.append({"kind": "image", "uri": urls[0]})
                if len(urls) > 1:
                    assets[-1]["backup_uris"] = urls[1:]
            for asset in assets:
                for uri in (asset["uri"], *asset.get("backup_uris", [])):
                    if (
                        not isinstance(uri, str)
                        or urlsplit(uri).scheme not in {"http", "https"}
                        or not urlsplit(uri).hostname
                    ):
                        raise KuaishouError("kuaishou_media_invalid")
            timestamp = photo.get("timestamp")
            return [
                {
                    "source_id": "kuaishou:" + identity,
                    "repost_id": None,
                    "payload": {
                        "source_kind": "parsed_post",
                        "site": "kuaishou",
                        "url": "https://www.kuaishou.com/short-video/" + identity,
                        "title": None,
                        "text": caption,
                        "author": {
                            "platform": "kuaishou",
                            "user_id": str(author_id)
                            if author_id is not None
                            else None,
                            "name": name,
                            "identity_state": "known"
                            if author_id is not None
                            else "unavailable",
                        },
                        "occurred_at": timestamp / 1000
                        if type(timestamp) is int
                        else None,
                        "assets": assets,
                        "original": document,
                    },
                }
            ]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            if isinstance(error, KuaishouError):
                raise
            raise KuaishouError("kuaishou_photo_incomplete") from None
