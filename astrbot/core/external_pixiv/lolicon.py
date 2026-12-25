"""Original Lolicon API using the host-owned direct transport."""

import asyncio
import math

import httpx

from .protocol import PixivError


class LoliconProtocol:
    """Borrow one client for a single bounded GET without inherited credentials."""

    def __init__(self, client, *, timeout=30, exclude_ai=True):
        if (
            type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or timeout <= 0
            or type(exclude_ai) is not bool
        ):
            raise ValueError("Invalid Lolicon configuration")
        self.client = client
        self.timeout = timeout
        self.exclude_ai = exclude_ai

    async def fetch(self, *, tag="", count=20, aspect_ratio="", r18=0):
        """Fetch and retain one page of original candidate metadata.

        Args:
            tag: Optional original keyword.
            count: Candidate count, clamped to the original range.
            aspect_ratio: Optional original aspect ratio expression.
            r18: The selected window's original 0 or 2 restriction.

        Returns:
            Ordered normalized candidates with detached original metadata.

        Raises:
            ValueError: Invalid arguments.
            PixivError: A bounded source failure without response content.
        """
        if (
            not isinstance(tag, str)
            or type(count) is not int
            or not isinstance(aspect_ratio, str)
            or type(r18) is not int
            or r18 not in (0, 2)
        ):
            raise ValueError("Invalid Lolicon request")
        params = [
            ("r18", str(r18)),
            ("num", str(max(1, min(count, 20)))),
            ("excludeAI", "true" if self.exclude_ai else "false"),
            *(
                ("size", size)
                for size in ("original", "regular", "small", "thumb", "mini")
            ),
        ]
        if tag.strip():
            params.append(("tag", tag.strip()))
        if aspect_ratio:
            params.append(("aspectRatio", aspect_ratio))
        request = httpx.Request(
            "GET",
            "https://api.lolicon.app/setu/v2",
            params=params,
            extensions={"timeout": httpx.Timeout(self.timeout).as_dict()},
        )
        try:
            async with asyncio.timeout(self.timeout):
                response = await self.client.send(
                    request, auth=None, follow_redirects=False
                )
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise PixivError("lolicon_transport_timeout") from None
        except httpx.HTTPError:
            raise PixivError("lolicon_transport_error") from None
        if response.status_code != 200:
            raise PixivError(f"lolicon_http_{response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise PixivError("lolicon_response_invalid") from None
        if (
            not isinstance(payload, dict)
            or payload.get("error")
            or not isinstance(payload.get("data"), list)
        ):
            raise PixivError("lolicon_response_invalid")
        result = []
        for item in payload["data"]:
            if not isinstance(item, dict):
                raise PixivError("lolicon_candidate_invalid")
            pid, page = item.get("pid"), item.get("p", 0)
            if (
                type(pid) not in (str, int)
                or not str(pid).isdigit()
                or int(pid) <= 0
                or type(page) is not int
                or page < 0
            ):
                raise PixivError("lolicon_candidate_invalid")
            urls, tags = item.get("urls") or {}, item.get("tags") or []
            if not isinstance(urls, dict) or not isinstance(tags, list):
                raise PixivError("lolicon_candidate_invalid")
            result.append(
                {
                    "id": f"{pid}:{page}",
                    "pid": str(pid),
                    "page": page,
                    "title": str(item.get("title") or "无标题"),
                    "user": {
                        "id": str(item.get("uid") or ""),
                        "name": str(item.get("author") or ""),
                    },
                    "x_restrict": 1 if item.get("r18") else 0,
                    "width": item.get("width") or 0,
                    "height": item.get("height") or 0,
                    "tags": [{"name": str(tag)} for tag in tags],
                    "ai_type": item.get("aiType", 0),
                    "type": "illust",
                    "meta_single_page": {
                        "original_image_url": str(urls.get("original") or "")
                    },
                    "image_urls": {
                        "large": str(urls.get("regular") or ""),
                        "medium": str(urls.get("small") or ""),
                        "square_medium": str(
                            urls.get("thumb") or urls.get("mini") or ""
                        ),
                    },
                    "_source": "lolicon",
                    "raw": item,
                }
            )
        return result
