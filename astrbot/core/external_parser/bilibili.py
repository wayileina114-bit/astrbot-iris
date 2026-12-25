"""Native Bilibili metadata without a second runtime or implicit account fallback."""

import asyncio
import hashlib
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlencode, urljoin, urlsplit

import httpx

from .links import parser_links

_BILIBILI_VIDEO_OBS_KEYS = (
    "bvid",
    "aid",
    "title",
    "desc",
    "duration",
    "pic",
    "pubdate",
    "ctime",
    "tname",
    "state",
    "rights",
    "stat",
)
_BILIBILI_PAGE_OBS_KEYS = ("cid", "page", "part", "duration", "first_frame")
_BILIBILI_OWNER_OBS_KEYS = ("mid", "name", "face")
_BILIBILI_BANGUMI_OBS_KEYS = (
    "season_id",
    "episode_id",
    "title",
    "evaluate",
    "cover",
    "status",
    "badge",
    "type",
    "rights",
    "stat",
    "rating",
    "newest_ep",
    "publish",
)
_BILIBILI_UP_INFO_OBS_KEYS = ("mid", "uname", "name")
_BILIBILI_BLOATED_OBS_KEYS = frozenset(
    {"ugc_season", "section", "episodes", "seasons"}
)


def trim_bilibili_observation(observation):
    """Whitelist-trim a Bilibili API payload before storing it as an observation.

    Preserves every field consumed by ``ExternalParserService`` (``bvid``,
    ``aid``, ``pages[i].cid``, ``state``, ``rights``) while dropping bloated
    collection fields (``ugc_season``, ``section``, ``episodes``, ``seasons``)
    that accounted for ~89-93% of stored observation bytes.
    """
    if not isinstance(observation, Mapping):
        return observation
    if "pages" in observation and "bvid" in observation and "aid" in observation:
        trimmed = {
            key: observation[key]
            for key in _BILIBILI_VIDEO_OBS_KEYS
            if key in observation
        }
        owner = observation.get("owner")
        if isinstance(owner, Mapping):
            trimmed["owner"] = {
                key: owner[key] for key in _BILIBILI_OWNER_OBS_KEYS if key in owner
            }
        pages = observation.get("pages")
        if isinstance(pages, list):
            trimmed["pages"] = [
                {
                    key: page_item[key]
                    for key in _BILIBILI_PAGE_OBS_KEYS
                    if key in page_item
                }
                if isinstance(page_item, Mapping)
                else page_item
                for page_item in pages
            ]
        return trimmed
    if not ("modules" in observation and "id_str" in observation) and (
        "season_id" in observation
        or "episodes" in observation
        or "section" in observation
        or "seasons" in observation
    ):
        trimmed = {
            key: observation[key]
            for key in _BILIBILI_BANGUMI_OBS_KEYS
            if key in observation
        }
        up_info = observation.get("up_info")
        if isinstance(up_info, Mapping):
            trimmed["up_info"] = {
                key: up_info[key]
                for key in _BILIBILI_UP_INFO_OBS_KEYS
                if key in up_info
            }
        return trimmed
    return {
        key: value
        for key, value in observation.items()
        if key not in _BILIBILI_BLOATED_OBS_KEYS
    }


class BilibiliError(ValueError):
    """A technical source error excluding upstream private messages."""

    @classmethod
    def api(cls, code):
        """Keep bounded numeric status codes without forwarding upstream text."""
        if type(code) is int and -999999 <= code <= 999999:
            return cls(f"bilibili_api_code_{code}")
        return cls("bilibili_invalid_response")


@dataclass(frozen=True)
class StreamSelection:
    """Original equivalent resources, private until complete media preparation."""

    video: tuple[str, ...] = field(default=(), repr=False)
    audio: tuple[str, ...] = field(default=(), repr=False)
    parts: tuple[tuple[str, ...], ...] = field(default=(), repr=False)
    quality: int = 0
    declared_bytes: int = 0


def select_streams(payload, *, quality, codecs, block_pcdn):
    """Select configured source quality/codecs without discarding multipart data.

    Args:
        payload: Actual playurl data, including DASH or ordered direct parts.
        quality: Retained maximum source quality ID.
        codecs: Retained codec preference order, such as AVC, AV1 and HEV.
        block_pcdn: Prefer non-PCDN equivalents while retaining the original
            last-resort source when the upstream provides no other equivalent.

    Returns:
        Exact original URLs and backups. This performs no download, conversion,
        network call or claim that the video has been understood.

    Raises:
        BilibiliError: No source satisfies actual configuration or has usable URLs.
    """

    def candidates(stream):
        """Normalize one equivalent URL set for video, audio and direct parts."""
        values = [
            stream.get("baseUrl") or stream.get("base_url") or stream.get("url"),
            *(stream.get("backupUrl") or stream.get("backup_url") or []),
        ]
        originals = []
        blocked_hosts = (
            "mcdn.bilivideo.com",
            "mcdn.bilivideo.cn",
            "szbdyd.com",
            "mountaintoys.cn",
            "nexusedgeio.com",
            "ahdohpiechei.com",
        )
        for value in values:
            if not isinstance(value, str):
                continue
            value = "https:" + value if value.startswith("//") else value
            parsed = urlsplit(value)
            if (
                parsed.scheme in {"https", "http"}
                and parsed.hostname
                and not parsed.username
                and not parsed.password
                and value not in originals
            ):
                originals.append(value)
        clean = (
            [
                value
                for value in originals
                if not any(
                    urlsplit(value).hostname == host
                    or urlsplit(value).hostname.endswith("." + host)
                    for host in blocked_hosts
                )
            ]
            if block_pcdn
            else []
        )
        if not originals:
            raise BilibiliError("bilibili_stream_resource_unavailable")
        return tuple(clean or originals)

    if payload.get("durl"):
        parts = sorted(payload["durl"], key=lambda part: int(part.get("order", 1)))
        return StreamSelection(
            parts=tuple(candidates(part) for part in parts),
            quality=int(payload.get("quality") or 0),
            declared_bytes=sum(int(part.get("size") or 0) for part in parts),
        )
    prefixes = {"AVC": ("avc",), "AV1": ("av01", "av1"), "HEV": ("hev", "hvc")}
    choices = []
    dash = payload.get("dash") or {}
    for stream in dash.get("video") or []:
        name = str(stream.get("codecs") or "").lower()
        rank = next(
            (
                index
                for index, codec in enumerate(codecs)
                if name.startswith(prefixes.get(codec, prefixes["AVC"]))
            ),
            None,
        )
        resolution = int(stream.get("id") or 0)
        if rank is not None and 0 < resolution <= quality:
            choices.append(
                (resolution, -rank, int(stream.get("bandwidth") or 0), stream)
            )
    if not choices:
        raise BilibiliError("bilibili_configured_stream_unavailable")
    selected = max(choices, key=lambda item: item[:3])
    audio = max(
        dash.get("audio") or [],
        key=lambda item: int(item.get("bandwidth") or 0),
        default=None,
    )
    return StreamSelection(
        video=candidates(selected[3]),
        audio=candidates(audio) if audio else (),
        quality=selected[0],
    )


class BilibiliProtocol:
    """Borrow the actual site's transport and retained explicit request settings."""

    def __init__(self, client, *, headers=None, timeout=15, credentials=None):
        self.client, self.timeout = client, timeout
        self.credentials = credentials
        self._signing_lock = asyncio.Lock()
        self._mixin, self._mixin_until = None, 0
        self.headers = httpx.Headers(
            {
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://www.bilibili.com/",
                "Origin": "https://www.bilibili.com",
                "Accept": "application/json",
            }
        )
        if headers is not None:
            self.headers.update(headers)

    async def resolve_link(self, url):
        """Resolve at most three recognized short-link hops to an exact video part.

        Args:
            url: Explicit Bilibili short link selected by the source classifier.

        Returns:
            Canonical video identity and the actual selected part. Only recognized
            short-link hosts are fetched; account credentials are never forwarded.

        Raises:
            BilibiliError: Unsupported, cyclic, ambiguous or unavailable redirect.
        """
        current, visited = url, set()
        for _hop in range(4):
            if not isinstance(current, str) or not re.fullmatch(
                r"https?://[^\s<>\"']+", current
            ):
                raise BilibiliError("bilibili_short_link_target_unavailable")
            links = parser_links(current)
            if len(links) != 1 or links[0].site != "bilibili":
                raise BilibiliError("bilibili_short_link_target_unavailable")
            link = links[0]
            if not link.short:
                return link
            if link.url in visited or len(visited) >= 3:
                break
            visited.add(link.url)
            request = self.client.build_request("GET", link.url, timeout=self.timeout)
            request.headers = httpx.Headers(
                {
                    "Host": request.url.netloc.decode("ascii"),
                    "User-Agent": self.headers["User-Agent"],
                }
            )
            try:
                response = await self.client.send(
                    request, follow_redirects=False, stream=True
                )
                try:
                    target = response.headers.get("location")
                    if 500 <= response.status_code < 600:
                        raise BilibiliError(
                            "bilibili_http_" + str(response.status_code)
                        )
                    if (
                        response.status_code not in {301, 302, 303, 307, 308}
                        or not target
                    ):
                        raise BilibiliError("bilibili_short_link_redirect_unavailable")
                    current = urljoin(link.url, target)
                finally:
                    await response.aclose()
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                raise BilibiliError(
                    "bilibili_short_link_transport_error_" + type(exc).__name__.lower()
                ) from None
        raise BilibiliError("bilibili_short_link_redirect_limit")

    async def _json(self, endpoint, parameters):
        """Read one fixed native endpoint with the exact retained site credentials.

        Args:
            endpoint: Program-selected metadata, public signing or playurl route.
            parameters: Complete actual source request; never an arbitrary URL.

        Returns:
            Complete response object. Endpoint callers interpret actual API codes.

        Raises:
            BilibiliError: The transport, response JSON or endpoint is unavailable.
        """
        if endpoint not in {
            "/x/web-interface/view",
            "/x/web-interface/nav",
            "/x/player/wbi/playurl",
            "/pgc/view/web/season",
            "/pgc/player/web/v2/playurl",
            "/x/polymer/web-dynamic/v1/detail",
        }:
            raise BilibiliError("bilibili_endpoint_unavailable")
        request = self.client.build_request(
            "GET",
            "https://api.bilibili.com" + endpoint,
            params=parameters,
            headers=self.headers,
            timeout=self.timeout,
        )
        request.headers.pop("authorization", None)
        request.headers.pop("cookie", None)
        cookie = (
            self.credentials.header(str(request.url))
            if self.credentials is not None
            else self.headers.get("cookie")
        )
        if cookie:
            request.headers["Cookie"] = cookie
        try:
            response = await self.client.send(request, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise BilibiliError(
                "bilibili_transport_error_" + type(exc).__name__.lower()
            ) from None
        if response.status_code != 200:
            raise BilibiliError("bilibili_http_" + str(response.status_code))
        try:
            value = response.json()
        except ValueError:
            raise BilibiliError("bilibili_invalid_json") from None
        if not isinstance(value, dict):
            raise BilibiliError("bilibili_invalid_json")
        return value

    async def video(self, identifier, *, page=1):
        """Read the exact selected part without rounding or wrapping page numbers.

        Args:
            identifier: Explicit BV/av source identity, not a supplied API URL.
            page: Actual one-based selected part. Booleans and fractional values
                cannot silently change the requested source.

        Returns:
            Complete attributed source metadata and the untouched original API
            data. Media remains explicitly unprepared until stream selection and
            complete resource acquisition run; a title is not pixel evidence.

        Raises:
            BilibiliError: Invalid identity, unavailable part/author, invalid data
                or transport failure. No alternate account or endpoint is tried.
        """
        if not isinstance(identifier, str) or type(page) is not int or page < 1:
            raise BilibiliError("bilibili_invalid_source")
        if re.fullmatch(r"BV[A-Za-z0-9]{10}", identifier):
            parameters = {"bvid": identifier}
        elif re.fullmatch(r"av[1-9][0-9]*", identifier):
            parameters = {"aid": identifier[2:]}
        else:
            raise BilibiliError("bilibili_invalid_source")
        value = await self._json("/x/web-interface/view", parameters)
        if value.get("code") != 0:
            raise BilibiliError.api(value.get("code"))
        if not isinstance(value.get("data"), dict):
            raise BilibiliError("bilibili_source_unavailable")
        data = value["data"]
        pages = data.get("pages")
        if (
            not isinstance(pages, list)
            or page > len(pages)
            or not isinstance(pages[page - 1], dict)
        ):
            raise BilibiliError("bilibili_part_unavailable")
        part = pages[page - 1]
        author = data.get("owner") or {}
        bvid, aid, cid = data.get("bvid"), data.get("aid"), part.get("cid")
        if (
            not isinstance(bvid, str)
            or re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid) is None
            or type(aid) is not int
            or aid <= 0
            or type(cid) is not int
            or cid <= 0
            or type(author.get("mid")) is not int
            or author["mid"] <= 0
            or not isinstance(author.get("name"), str)
            or not isinstance(data.get("title"), str)
            or not isinstance(data.get("desc"), str)
        ):
            raise BilibiliError("bilibili_source_identity_missing")
        if (
            "bvid" in parameters
            and bvid != parameters["bvid"]
            or "aid" in parameters
            and str(aid) != parameters["aid"]
        ):
            raise BilibiliError("bilibili_source_identity_changed")
        duration = part.get("duration", data.get("duration"))
        if (
            type(duration) not in (float, int)
            or not math.isfinite(duration)
            or duration < 0
        ):
            raise BilibiliError("bilibili_duration_unavailable")
        title = data["title"]
        if len(pages) > 1:
            title += " | " + str(part.get("part") or f"P{page}")
        return {
            "source_id": f"bilibili:{bvid}:{cid}",
            "payload": {
                "source_kind": "parsed_post",
                "site": "bilibili",
                "author": {
                    "platform": "bilibili",
                    "user_id": str(author["mid"]),
                    "name": author["name"],
                },
                "title": title,
                "text": data["desc"],
                "url": f"https://www.bilibili.com/video/{bvid}"
                + (f"?p={page}" if page != 1 else ""),
                "page": page,
                "duration": duration,
                "cover": part.get("first_frame") or data.get("pic"),
                "assets": [],
                "media_state": "streams_not_prepared",
                "original": trim_bilibili_observation(data),
            },
        }

    async def bangumi(self, identifier):
        """Read the requested licensed episode or first main episode of a season.

        Args:
            identifier: An exact ep or ss identity from a recognized Bilibili URL.

        Returns:
            An original episode record with its canonical link and playback identity.
        """
        if not isinstance(identifier, str) or not re.fullmatch(
            r"(ep|ss)[1-9][0-9]*", identifier
        ):
            raise BilibiliError("bilibili_invalid_episode")
        episode_link = identifier.startswith("ep")
        wanted = int(identifier[2:])
        value = await self._json(
            "/pgc/view/web/season", {"ep_id" if episode_link else "season_id": wanted}
        )
        series = value.get("result")
        if value.get("code") != 0:
            raise BilibiliError.api(value.get("code"))
        if not isinstance(series, dict):
            raise BilibiliError("bilibili_episode_unavailable")
        episodes = [
            item for item in series.get("episodes", []) if isinstance(item, dict)
        ]
        if episode_link:
            for section in series.get("section") or []:
                if isinstance(section, dict):
                    episodes.extend(
                        item
                        for item in section.get("episodes", [])
                        if isinstance(item, dict)
                    )
            episode = next(
                (item for item in episodes if item.get("id") == wanted), None
            )
        else:
            episode = (
                episodes[0] if series.get("season_id") == wanted and episodes else None
            )
        if not episode:
            raise BilibiliError("bilibili_episode_identity_missing")
        epid, cid, duration = (
            episode.get("id"),
            episode.get("cid"),
            episode.get("duration"),
        )
        if (
            any(type(part) is not int or part < 1 for part in (epid, cid))
            or type(duration) not in (int, float)
            or not math.isfinite(duration)
            or duration <= 0
        ):
            raise BilibiliError("bilibili_episode_identity_missing")
        title = " ".join(
            str(part)
            for part in (
                series.get("title"),
                episode.get("title"),
                episode.get("long_title"),
            )
            if part
        )
        publisher = series.get("up_info") or {}
        if not isinstance(publisher, dict):
            publisher = {}
        return {
            "source_id": f"bilibili:ep{epid}:{cid}",
            "payload": {
                "source_kind": "parsed_post",
                "site": "bilibili",
                "author": {
                    "platform": "bilibili",
                    "user_id": str(publisher.get("mid") or ""),
                    "name": str(
                        publisher.get("uname") or publisher.get("name") or "未标注"
                    ),
                },
                "title": title or f"番剧分集 ep{epid}",
                "text": str(series.get("evaluate") or ""),
                "url": f"https://www.bilibili.com/bangumi/play/ep{epid}",
                "page": 1,
                "duration": duration / 1000,
                "cover": episode.get("cover") or series.get("cover"),
                "assets": [],
                "media_state": "streams_not_prepared",
                "selection": {"episode_id": epid, "cid": cid},
                "membership_required": episode.get("badge")
                in ("会员", "大会员", "会员专享"),
                "original": trim_bilibili_observation(series),
            },
        }

    @staticmethod
    def _normalize_dynamic_image(uri):
        if not isinstance(uri, str):
            return None
        raw = uri.strip()
        if not raw:
            return None
        if raw.startswith("//"):
            raw = "https:" + raw
        parsed = urlsplit(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        return raw

    async def dynamic(self, identifier):
        """Read one Bilibili opus or dynamic post from the public web-dynamic endpoint.

        Args:
            identifier: Numeric dynamic/opus identity from a recognized Bilibili URL.

        Returns:
            One original parsed_post record with text, author, and image assets.
        """
        if not isinstance(identifier, str) or not re.fullmatch(
            r"[1-9][0-9]*", identifier
        ):
            raise BilibiliError("bilibili_invalid_dynamic")
        value = await self._json(
            "/x/polymer/web-dynamic/v1/detail",
            {"id": identifier, "features": "itemOpusStyle"},
        )
        if value.get("code") != 0:
            raise BilibiliError.api(value.get("code"))
        data = value.get("data")
        item = data.get("item") if isinstance(data, dict) else None
        if not isinstance(item, dict):
            raise BilibiliError("bilibili_dynamic_unavailable")
        id_str = str(item.get("id_str") or identifier)
        if not re.fullmatch(r"[1-9][0-9]*", id_str):
            raise BilibiliError("bilibili_dynamic_identity_invalid")
        modules = item.get("modules")
        if not isinstance(modules, dict):
            raise BilibiliError("bilibili_dynamic_unavailable")
        author_mod = modules.get("module_author")
        if not isinstance(author_mod, dict):
            author_mod = {}
        author_mid = author_mod.get("mid")
        author_name = str(author_mod.get("name") or "").strip() or "未标注"
        pub_ts = author_mod.get("pub_ts")

        def _extract_body(target_modules):
            dyn = target_modules.get("module_dynamic")
            if not isinstance(dyn, dict):
                return None, "", []
            desc = dyn.get("desc")
            desc_text = (
                str(desc.get("text") or "").strip() if isinstance(desc, dict) else ""
            )
            major = dyn.get("major")
            title_text = None
            body_text = desc_text
            images = []
            if isinstance(major, dict):
                opus = major.get("opus")
                if isinstance(opus, dict):
                    raw_title = str(opus.get("title") or "").strip()
                    if raw_title:
                        title_text = raw_title
                    summary = opus.get("summary")
                    opus_text = (
                        str(summary.get("text") or "").strip()
                        if isinstance(summary, dict)
                        else ""
                    )
                    if opus_text:
                        body_text = opus_text
                    for pic in opus.get("pics") or []:
                        if isinstance(pic, dict):
                            uri = self._normalize_dynamic_image(pic.get("url"))
                            if uri:
                                images.append({"kind": "image", "uri": uri})
                draw = major.get("draw")
                if not images and isinstance(draw, dict):
                    for pic in draw.get("items") or []:
                        if isinstance(pic, dict):
                            uri = self._normalize_dynamic_image(pic.get("src"))
                            if uri:
                                images.append({"kind": "image", "uri": uri})
                archive = major.get("archive")
                if isinstance(archive, dict):
                    arch_title = str(archive.get("title") or "").strip()
                    if arch_title and not title_text:
                        title_text = arch_title
                    if not body_text:
                        body_text = str(archive.get("desc") or "").strip()
                    if not images:
                        cover = self._normalize_dynamic_image(archive.get("cover"))
                        if cover:
                            images.append({"kind": "image", "uri": cover})
                article = major.get("article")
                if isinstance(article, dict):
                    art_title = str(article.get("title") or "").strip()
                    if art_title and not title_text:
                        title_text = art_title
                    if not body_text:
                        body_text = str(article.get("desc") or "").strip()
                    if not images:
                        for cover in article.get("covers") or []:
                            uri = self._normalize_dynamic_image(cover)
                            if uri:
                                images.append({"kind": "image", "uri": uri})
            return title_text, body_text, images

        title, text, assets = _extract_body(modules)
        orig = item.get("orig")
        if isinstance(orig, dict) and isinstance(orig.get("modules"), dict):
            orig_author = (orig["modules"].get("module_author") or {}).get("name")
            orig_title, orig_text, orig_assets = _extract_body(orig["modules"])
            parts = [part for part in (text,) if part]
            orig_prefix = f"转发 @{orig_author}：" if orig_author else "转发内容："
            orig_body = "\n".join(part for part in (orig_title, orig_text) if part)
            if orig_body:
                parts.append(orig_prefix + orig_body)
            text = "\n".join(parts)
            if not assets and orig_assets:
                assets = orig_assets
        if not title and not text and not assets:
            raise BilibiliError("bilibili_dynamic_incomplete")
        return {
            "source_id": f"bilibili:opus:{id_str}",
            "payload": {
                "source_kind": "parsed_post",
                "site": "bilibili",
                "entity": {"kind": "dynamic"},
                "author": {
                    "platform": "bilibili",
                    "user_id": str(author_mid)
                    if isinstance(author_mid, (int, str))
                    and not isinstance(author_mid, bool)
                    and str(author_mid)
                    else None,
                    "name": author_name,
                },
                "title": title,
                "text": text,
                "url": f"https://www.bilibili.com/opus/{id_str}",
                "occurred_at": pub_ts if type(pub_ts) is int and pub_ts > 0 else None,
                "assets": assets,
                "original": item,
            },
        }

    async def _episode_streams(self, video, selection, quality, codecs, block_pcdn):
        """Select original streams only when the episode is fully available."""
        epid, cid = selection.get("episode_id"), selection.get("cid")
        if (
            any(type(part) is not int or part < 1 for part in (epid, cid))
            or video["source_id"] != f"bilibili:ep{epid}:{cid}"
        ):
            raise BilibiliError("bilibili_episode_identity_changed")
        value = await self._json(
            "/pgc/player/web/v2/playurl",
            {
                "ep_id": epid,
                "qn": quality,
                "fnval": 4048,
                "fourk": 1,
                "otype": "json",
                "from_client": "BROWSER",
                "is_main_page": "false",
                "need_fragment": "false",
                "web_location": 1315873,
            },
        )
        result = value.get("result")
        if value.get("code") != 0:
            raise BilibiliError.api(value.get("code"))
        if not isinstance(result, dict):
            raise BilibiliError("bilibili_episode_missing_playback")
        playback = result.get("video_info", result)
        if not isinstance(playback, dict):
            raise BilibiliError("bilibili_episode_missing_playback")
        if playback.get("code", 0) != 0:
            raise BilibiliError.api(playback.get("code"))
        if any(
            data.get(flag)
            for data in (result, playback)
            for flag in ("is_drm", "drm_tech_type")
        ):
            raise BilibiliError("bilibili_drm_protected")
        if any(data.get("is_preview") for data in (result, playback)):
            if video["payload"].get("membership_required"):
                if self.credentials is not None and not self.credentials.header(
                    "https://api.bilibili.com/pgc/player/web/v2/playurl"
                ):
                    raise BilibiliError("bilibili_member_preview_guest")
                raise BilibiliError("bilibili_member_preview")
            raise BilibiliError("bilibili_preview_only")
        played = playback.get("timelength")
        if type(played) not in (int, float) or not math.isfinite(played) or played <= 0:
            raise BilibiliError("bilibili_duration_unavailable")
        if played < video["payload"]["duration"] * 950:
            raise BilibiliError("bilibili_episode_incomplete")
        if not playback.get("dash") and not playback.get("durl"):
            raise BilibiliError("bilibili_streams_unavailable")
        return select_streams(
            playback, quality=quality, codecs=codecs, block_pcdn=block_pcdn
        )

    async def streams(self, video, *, quality, codecs, block_pcdn, max_duration):
        """Resolve original streams with bounded public-key recovery.

        Args:
            video: Actual metadata result returned for the selected original part.
            quality: Retained configured maximum quality ID.
            codecs: Retained original codec preference order.
            block_pcdn: Original preference for non-PCDN equivalent sources.
            max_duration: Configured duration allowance in seconds, or None for
                size-limited video delivery.

        Returns:
            Complete original stream selection. Public signing keys are shared by
            this actual protocol owner; signing never invokes a model or login.

        Raises:
            BilibiliError: Invalid selected source, duration excess, missing stream
                or actual transport failure. Only a stale-key API code refreshes
                public material once; timeout does not replay an HTTP request.
        """
        payload = video["payload"]
        if max_duration is not None and (
            not math.isfinite(max_duration) or payload["duration"] > max_duration
        ):
            raise BilibiliError("bilibili_duration_exceeds_allowance")
        selection = payload.get("selection")
        if isinstance(selection, dict) and "episode_id" in selection:
            return await self._episode_streams(
                video, selection, quality, codecs, block_pcdn
            )
        if selection is None:
            original = payload["original"]
            part = original["pages"][payload["page"] - 1]
            selection = {
                "bvid": original["bvid"],
                "aid": original["aid"],
                "cid": part["cid"],
                "page": payload["page"],
            }
        if (
            not isinstance(selection, dict)
            or not isinstance(selection.get("bvid"), str)
            or re.fullmatch(r"BV[A-Za-z0-9]{10}", selection["bvid"]) is None
            or any(
                type(selection.get(key)) is not int or selection[key] < 1
                for key in ("aid", "cid", "page")
            )
            or selection["page"] != payload["page"]
            or video["source_id"] != f"bilibili:{selection['bvid']}:{selection['cid']}"
        ):
            raise BilibiliError("bilibili_selected_part_changed")
        for attempt in range(2):
            async with self._signing_lock:
                if self._mixin is None or time.monotonic() >= self._mixin_until:
                    public = await self._json("/x/web-interface/nav", {})
                    keys = (public.get("data") or {}).get("wbi_img") or {}
                    parts = [
                        urlsplit(keys.get(name, ""))
                        .path.rsplit("/", 1)[-1]
                        .split(".")[0]
                        for name in ("img_url", "sub_url")
                    ]
                    combined = "".join(parts)
                    if re.fullmatch(r"[A-Fa-f0-9]{64}", combined) is None:
                        raise BilibiliError("bilibili_public_signing_unavailable")
                    order = (
                        46,
                        47,
                        18,
                        2,
                        53,
                        8,
                        23,
                        32,
                        15,
                        50,
                        10,
                        31,
                        58,
                        3,
                        45,
                        35,
                        27,
                        43,
                        5,
                        49,
                        33,
                        9,
                        42,
                        19,
                        29,
                        28,
                        14,
                        39,
                        12,
                        38,
                        41,
                        13,
                        37,
                        48,
                        7,
                        16,
                        24,
                        55,
                        40,
                        61,
                        26,
                        17,
                        0,
                        1,
                        60,
                        51,
                        30,
                        4,
                        22,
                        25,
                        54,
                        21,
                        56,
                        59,
                        6,
                        63,
                        57,
                        62,
                        11,
                        36,
                        20,
                        34,
                        44,
                        52,
                    )
                    self._mixin = "".join(combined[index] for index in order)[:32]
                    self._mixin_until = time.monotonic() + 3600
                used = self._mixin
            parameters = {
                "avid": selection["aid"],
                "bvid": selection["bvid"],
                "cid": selection["cid"],
                "qn": quality,
                "fnval": 4048,
                "fnver": 0,
                "fourk": 1,
                "otype": "json",
                "web_location": 1315873,
                "wts": int(time.time()),
            }
            parameters["w_rid"] = hashlib.md5(
                (urlencode(sorted(parameters.items())) + used).encode()
            ).hexdigest()
            response = await self._json("/x/player/wbi/playurl", parameters)
            if response.get("code") == -403 and attempt == 0:
                async with self._signing_lock:
                    if self._mixin == used:
                        self._mixin = None
                continue
            if response.get("code") != 0:
                raise BilibiliError.api(response.get("code"))
            if not isinstance(response.get("data"), dict):
                raise BilibiliError("bilibili_streams_unavailable")
            if response["data"].get("is_drm") or response["data"].get("drm_tech_type"):
                raise BilibiliError("bilibili_drm_protected")
            if response["data"].get("is_preview"):
                raise BilibiliError("bilibili_preview_only")
            return select_streams(
                response["data"], quality=quality, codecs=codecs, block_pcdn=block_pcdn
            )
        raise BilibiliError("bilibili_signing_recovery_failed")
