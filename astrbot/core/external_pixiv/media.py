"""Prepare an exact selected Pixiv delivery variant through existing host owners."""

import asyncio
import base64
import hashlib
import io
import json
import math
from contextlib import asynccontextmanager
from urllib.parse import urlsplit, urlunsplit

import httpx
from PIL import Image, ImageOps

from astrbot.core.agent.message import SourceReference
from astrbot.core.utils.source_image import ImageInputError, inspect_image

from .service import PIXIV_HEADERS

_HOSTS = frozenset({"i.pximg.net", "i.pixiv.re", "i.pixiv.cat", "proxy.pixivel.moe"})
_CEILING = 50 * 1024 * 1024
_LIFE_IMAGE_MAX_SIDE = 1024
_LIFE_IMAGE_MAX_BYTES = 220 * 1024
_LIFE_IMAGE_JPEG_QUALITY = 85


def _compact_life_image(
    data: bytes | bytearray,
    mime: str,
    *,
    max_side: int = _LIFE_IMAGE_MAX_SIDE,
    max_bytes: int = _LIFE_IMAGE_MAX_BYTES,
    quality: int = _LIFE_IMAGE_JPEG_QUALITY,
) -> tuple[bytes, str]:
    """Shrink oversized Pixiv life reaction images while keeping details clear."""
    raw = bytes(data)
    if mime == "image/gif":
        return raw, mime
    try:
        with Image.open(io.BytesIO(raw)) as source:
            source.load()
            img = ImageOps.exif_transpose(source)
            width, height = img.size
            if len(raw) <= max_bytes and max(width, height) <= max_side:
                return raw, mime
            if max(width, height) > max_side:
                img = img.copy()
                img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            if img.mode in {"RGBA", "LA"} or (
                img.mode == "P" and "transparency" in img.info
            ):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            encoded = buf.getvalue()
            if encoded and len(encoded) < len(raw):
                return encoded, "image/jpeg"
    except Exception:
        pass
    return raw, mime


def _origins(value):
    if isinstance(value, str):
        value = value.splitlines()
    elif not isinstance(value, (tuple, list)):
        return ()
    result = []
    for item in value:
        if not isinstance(item, str):
            continue
        item = item.strip()
        try:
            parsed = urlsplit(item)
            if (
                parsed.scheme.lower() not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
                or "?" in item
                or "#" in item
                or "\\" in parsed.netloc
                or any(c.isspace() for c in parsed.netloc)
            ):
                continue
            port = parsed.port
            host = parsed.hostname.casefold()
            if ":" in host:
                host = f"[{host}]"
            if (parsed.scheme.lower(), port) in {("http", 80), ("https", 443)}:
                port = None
            netloc = host + (f":{port}" if port is not None else "")
            origin = urlunsplit((parsed.scheme.lower(), netloc, "", "", ""))
        except (ValueError, UnicodeError):
            continue
        if origin not in result:
            result.append(origin)
        if len(result) == 5:
            break
    return tuple(result)


def _url(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = urlsplit(value)
        return bool(
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and parsed.port != 0
            and not any(c.isspace() for c in parsed.netloc)
            and "\\" not in parsed.netloc
        )
    except (ValueError, UnicodeError):
        return False


def _pixiv_cdn(parsed):
    """Return the canonical Pixiv CDN URL for a known mirror's rendition."""
    if (
        parsed.hostname in _HOSTS
        and parsed.hostname != "i.pximg.net"
        and (
            parsed.path.startswith(
                ("/img-original/", "/img-master/", "/custom-thumb/", "/c/")
            )
        )
    ):
        return urlunsplit(("https", "i.pximg.net", parsed.path, parsed.query, ""))
    return None


def _selected(payload, source_id, quality):
    raw = payload.get("original")
    if not isinstance(raw, dict) or payload.get("dependencies"):
        return None
    if raw.get("_source") == "lolicon":
        pid, page = raw.get("pid"), raw.get("page")
        if (
            type(pid) not in (str, int)
            or not str(pid).isdigit()
            or int(pid) <= 0
            or type(page) is not int
            or page < 0
            or raw.get("id") != f"{pid}:{page}"
            or source_id != f"lolicon:{pid}:{page}"
        ):
            return None
    else:
        identity = raw.get("id")
        if (
            type(identity) not in (str, int)
            or not str(identity).isdigit()
            or int(identity) <= 0
            or source_id != f"pixiv:{identity}"
        ):
            return None
    pages = raw.get("meta_pages") or []
    first = pages[0] if isinstance(pages, list) and pages else {}
    first_urls = first.get("image_urls") if isinstance(first, dict) else {}
    first_urls = first_urls if isinstance(first_urls, dict) else {}
    single = raw.get("meta_single_page") or {}
    single = single if isinstance(single, dict) else {}
    urls = raw.get("image_urls") or {}
    urls = urls if isinstance(urls, dict) else {}
    if quality == "original":
        value = (
            single.get("original_image_url")
            or urls.get("original")
            or first_urls.get("original")
        )
    else:
        value = urls.get(quality) or first_urls.get(quality)
    return value if _url(value) else None


class _MediaClient:
    """Borrow the owner's pool while constructing a credential-free request."""

    def __init__(self, client):
        self.client = client

    @asynccontextmanager
    async def stream(self, method, url, *, timeout, headers):
        request = httpx.Request(
            method,
            url,
            headers=headers,
            extensions={"timeout": httpx.Timeout(timeout).as_dict()},
        )
        async with asyncio.timeout(timeout):
            response = await self.client.send(
                request, stream=True, auth=None, follow_redirects=False
            )
            try:
                yield response
            finally:
                await response.aclose()


def _verify_image(path):
    """Match the original send route, including valid animated image files."""
    with Image.open(path) as image:
        image.verify()


class PixivDeliveryMedia:
    """Borrow an active Pixiv owner; never accept a caller-selected URL or raw candidate."""

    def __init__(self, service):
        self.service = service
        self.client = _MediaClient(service.client)
        self._closed = False

    async def close(self):
        """Drain media transfers before the owning service closes its pooled client."""
        self._closed = True
        await self.service.images.release_client(self.client)

    async def life_image(self, candidate, *, timeout):
        """Read one public artwork page for the autonomous life reaction.

        Args:
            candidate: Policy-admitted metadata from Lolicon or Pixiv.
            timeout: Time allowed across all available variants.

        Returns:
            A validated inline image for this request, or an empty string.
        """
        originals = candidate.get("meta_single_page") or {}
        sizes = candidate.get("image_urls") or {}
        meta_pages = candidate.get("meta_pages") or []
        first_page_urls = (
            meta_pages[0].get("image_urls")
            if isinstance(meta_pages, list)
            and meta_pages
            and isinstance(meta_pages[0], dict)
            and isinstance(meta_pages[0].get("image_urls"), dict)
            else {}
        )
        if first_page_urls:
            sizes = first_page_urls
            original = sizes.get("original")
        else:
            original = originals.get("original_image_url") or sizes.get("original")
        preferred = (sizes.get("large"), original)
        small = sizes.get("medium")
        urls = []
        for url in dict.fromkeys((*preferred, small)):
            if not _url(url):
                continue
            parsed = urlsplit(url)
            if (
                parsed.scheme == "https"
                and parsed.hostname in _HOSTS
                and parsed.port in {None, 443}
            ):
                urls.append(url)
        if not urls or self._closed:
            return ""

        maximum = 5 * 1024 * 1024
        clock = asyncio.get_running_loop().time
        deadline = clock() + min(timeout, 15)

        async def download(url, remaining):
            if self._closed or remaining <= 0:
                return ""
            try:
                async with self.client.stream(
                    "GET", url, timeout=remaining, headers=PIXIV_HEADERS
                ) as response:
                    response.raise_for_status()
                    data = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        if len(data) + len(chunk) > maximum:
                            break
                        data.extend(chunk)
                    else:
                        mime, _ = await asyncio.to_thread(inspect_image, data)
                        compact_bytes, compact_mime = await asyncio.to_thread(
                            _compact_life_image, data, mime
                        )
                        if not self._closed:
                            return f"data:{compact_mime};base64,{base64.b64encode(compact_bytes).decode('ascii')}"
            except (
                httpx.HTTPError,
                OSError,
                TimeoutError,
                ValueError,
                Image.DecompressionBombError,
            ):
                pass
            return ""

        async def listed_variants():
            for url in urls:
                remaining = deadline - clock()
                if url == small and small not in preferred:
                    # Slow large variants must leave time for the same-page preview.
                    remaining = max(remaining, min(timeout, 8))
                if image := await download(url, remaining):
                    return image
            return ""

        direct = _pixiv_cdn(urlsplit(urls[0]))
        if direct is None:
            return await listed_variants()

        # Both routes start from the same Pixiv page and rendition. A stall on
        # one host must not delay a valid response from the other.
        transfers = (
            asyncio.create_task(listed_variants()),
            asyncio.create_task(download(direct, deadline - clock())),
        )
        try:
            for transfer in asyncio.as_completed(transfers):
                if image := await transfer:
                    return image
            return ""
        finally:
            for transfer in transfers:
                if not transfer.done():
                    transfer.cancel()
            await asyncio.gather(*transfers, return_exceptions=True)

    async def prepare(self, event, source_id, revision):
        """Return owned selected pixels and a variant citation, or an explicit state.

        ``source_id`` and ``revision`` must identify a currently authorized native
        Pixiv/Lolicon source published by the caller's candidate owner. Current
        quality, limits, routes and timeout always come from the real host config.
        """
        service = self.service
        if (
            self._closed
            or not isinstance(source_id, str)
            or not source_id
            or not isinstance(revision, str)
            or not revision
        ):
            return {"state": "permission_denied"}
        try:
            config = json.dumps(
                dict(service.configuration),
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            parsed = json.loads(config)
            settings, runtime = (
                parsed.get("pixiv_source", parsed),
                parsed.get("runtime", parsed),
            )
            if not isinstance(settings, dict) or not isinstance(runtime, dict):
                raise ValueError
            quality = settings.get("image_quality", "original")
            limit = settings.get("auto_downgrade_original_mb", 10.0)
            timeout = runtime.get("request_timeout", 30.0)
            if (
                quality not in {"original", "large", "medium"}
                or type(limit) not in (int, float)
                or not math.isfinite(limit)
                or type(timeout) not in (int, float)
                or not math.isfinite(timeout)
                or timeout <= 0
            ):
                raise ValueError
            limit = max(0.0, min(float(limit), 25.0))
            maximum = (
                min(_CEILING, max(1, int(limit * 1024 * 1024))) if limit else _CEILING
            )
            domain, sender = service.companion.domain(event), event.get_sender_id()
            origin, persona = (
                str(event.message_obj.message_id or ""),
                event.get_extra("_trace_persona_id"),
            )

            async def permitted(variant_id=None, variant_revision=None):
                if self._closed or not await service._authorize(event):
                    return False
                if variant_id is not None:
                    variant = await service.sources.read_external_source(
                        event, "pixiv", variant_id
                    )
                    if (
                        variant.get("state") != "available"
                        or variant.get("revision") != variant_revision
                    ):
                        return False
                current = await service.sources.read_external_source(
                    event, "pixiv", source_id
                )
                if (
                    self._closed
                    or not service._live(
                        event, {"persona_id": persona, "granted_by": sender}
                    )
                    or service.companion.domain(event) != domain
                    or event.get_sender_id() != sender
                    or str(event.message_obj.message_id or "") != origin
                    or event.get_extra("_trace_persona_id") != persona
                    or json.dumps(
                        dict(service.configuration),
                        sort_keys=True,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    != config
                ):
                    return False
                return (
                    current.get("state") == "available"
                    and current.get("revision") == revision
                )

            if not await permitted():
                return {"state": "permission_denied"}
            parent = await service.sources.read_external_source(
                event, "pixiv", source_id
            )
            payload = parent["payload"]
            selected = _selected(payload, source_id, quality)
            if selected is None:
                return {"state": "candidate_failed", "reason": "quality_unavailable"}
            parsed_url = urlsplit(selected)
            routes = []
            if (
                payload["original"].get("_source") == "lolicon"
                and parsed_url.hostname.casefold() in _HOSTS
            ):
                for origin_url in _origins(
                    settings.get("lolicon_image_proxy_origins", "")
                ):
                    proxy = urlsplit(origin_url)
                    routes.append(
                        urlunsplit(
                            (
                                proxy.scheme,
                                proxy.netloc,
                                parsed_url.path,
                                parsed_url.query,
                                parsed_url.fragment,
                            )
                        )
                    )
                if direct := _pixiv_cdn(parsed_url):
                    routes.append(direct)
            routes = tuple(dict.fromkeys([*routes, selected]))
            key = (
                "delivery-media",
                origin,
                sender,
                persona,
                source_id,
                revision,
                config,
            )

            async def acquire():
                clock = asyncio.get_running_loop().time
                deadline = clock() + timeout
                for index, route in enumerate(routes):
                    if not await permitted():
                        raise PermissionError
                    suffix = hashlib.sha256(
                        json.dumps(
                            [source_id, revision, quality, route], separators=(",", ":")
                        ).encode()
                    ).hexdigest()
                    variant_id = "delivery:" + suffix
                    variant = {
                        "source_kind": "pixiv_delivery_variant",
                        "site": payload.get("site", "pixiv"),
                        "provider": "lolicon"
                        if payload["original"].get("_source") == "lolicon"
                        else "pixiv",
                        "original": payload["original"],
                        "quality": quality,
                        "assets": [
                            {
                                "kind": "image",
                                "uri": route,
                                "page": payload["original"].get("page", 0),
                            }
                        ],
                        "dependencies": [
                            {
                                "namespace": "pixiv",
                                "source_id": source_id,
                                "revision": revision,
                            }
                        ],
                    }
                    receipt = await service.sources.observe_external_source(
                        event, "pixiv", variant_id, variant
                    )
                    remaining = deadline - clock()
                    if remaining <= 0:
                        break
                    route_timeout = remaining / (len(routes) - index)
                    try:
                        resource = await service.images.resource(
                            event,
                            variant_id,
                            receipt["revision"],
                            0,
                            kind="image",
                            namespace="pixiv",
                            timeout=route_timeout,
                            max_bytes=maximum,
                            client=self.client,
                            headers=PIXIV_HEADERS,
                            attempts=1,
                        )
                        try:
                            image = await service.images.image(
                                event,
                                variant_id,
                                receipt["revision"],
                                0,
                                namespace="pixiv",
                                timeout=route_timeout,
                                client=self.client,
                                headers=PIXIV_HEADERS,
                                attempts=1,
                            )
                        except ImageInputError:
                            await service.images._disk(_verify_image, resource.path)
                            image = None
                    except (ValueError, OSError, httpx.HTTPError, TimeoutError) as exc:
                        if "allowance" in str(exc):
                            raise ValueError("size_limit") from None
                        continue
                    return resource, image, variant_id, receipt["revision"]
                raise ValueError("download_failed")

            try:
                async with service.reads.scope(domain):
                    value = await service.reads.read(domain, key, acquire)
                resource, image, variant_id, variant_revision = value
            except ValueError as exc:
                if not await permitted():
                    return {"state": "permission_denied"}
                return {
                    "state": "candidate_failed",
                    "reason": "size_limit"
                    if str(exc) == "size_limit"
                    else "download_failed",
                }
            try:
                # A shared descriptor is not proof that its owned complete file
                # still exists or retains the admitted bytes on this reuse.
                await service.images._disk(
                    service.images._resource_info,
                    resource.path,
                    resource.sha256,
                    maximum,
                )
            except (OSError, ValueError):
                service.reads.invalidate(domain, key, expected=value)
                if not await permitted():
                    return {"state": "permission_denied"}
                return {"state": "candidate_failed", "reason": "resource_unavailable"}
            if not await permitted(variant_id, variant_revision):
                return {"state": "permission_denied"}
            citation = SourceReference(
                scope=service.sources._scope(event),
                persona_id=persona,
                namespace="pixiv",
                source_id=variant_id,
                revision=variant_revision,
            )
            return {
                "state": "available",
                "resource": resource,
                "image": image,
                "citation": citation,
                "quality": quality,
            }
        except (PermissionError, RuntimeError):
            return {"state": "permission_denied"}
        except (AttributeError, TypeError, ValueError, KeyError, httpx.HTTPError):
            return {"state": "unavailable", "reason": "pixiv_media_unavailable"}
