"""Exact Pixiv artwork metadata through the original host source authority."""

import asyncio
import base64
import hashlib
import json
import re
from collections.abc import Mapping
from contextlib import AsyncExitStack
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import urlsplit

import httpx
import mcp.types

from astrbot.core import logger
from astrbot.core.agent.message import ImageSourceReference, SourceReference
from astrbot.core.agent.tool_result import HostToolResult
from astrbot.core.companion.life import life_settings
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.utils.shared_reads import SharedReads

from .content import artwork_record
from .policy import PixivSourcePolicy, permits_artwork, window_policy
from .protocol import PixivCredentials, PixivError, PixivProtocol

PIXIV_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.pixiv.net/",
}

_TRANSPORT_URL_KEY_RE = re.compile(r"image_urls|original_image_url|profile_image")


def _redact_transport_urls(value):
    if isinstance(value, dict):
        return {
            key: _redact_transport_urls(item)
            for key, item in value.items()
            if not (isinstance(key, str) and _TRANSPORT_URL_KEY_RE.search(key))
        }
    if isinstance(value, list):
        return [_redact_transport_urls(item) for item in value]
    if isinstance(value, str):
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"} and parsed.hostname in {
            "i.pximg.net",
            "i.pixiv.re",
            "i.pixiv.cat",
            "proxy.pixivel.moe",
        }:
            return ""
    return value


class _PixivState(Exception):
    """A non-cacheable, content-free source outcome."""

    def __init__(self, result):
        super().__init__(str(result))
        self.result = result


class HostPixivService:
    """Own one direct Pixiv transport and exact source namespace for this host."""

    def __init__(self, context, *, transport=None):
        self.context = context
        self.sources = context.sources
        self.companion = context.companion
        self.actions = context.companion_actions
        self.images = context.companion_images
        self.visual = context.companion_visual
        if (
            self.companion.sources is not self.sources
            or self.actions.authority is not self.companion
            or self.images.sources is not self.sources
            or self.visual.context is not context
            or self.visual.images is not self.images
        ):
            raise ValueError("Pixiv requires current host owners")
        self.reads = SharedReads()
        self.client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
            trust_env=False,
        )
        self._policy = PixivSourcePolicy(self)
        self._active = False
        self._closed = False
        self._protocols = {}
        from .candidates import PixivCandidates
        from .commands import PixivCommands
        from .media import PixivDeliveryMedia
        from .selection_state import PixivSelectionState

        self.candidates = PixivCandidates(self)
        self.media = PixivDeliveryMedia(self)
        self.selection = PixivSelectionState(self)
        self.commands = PixivCommands(self)

    @property
    def configuration(self):
        config = getattr(self.context, "companion_configuration", None)
        if not isinstance(config, Mapping) or not isinstance(
            config.get("pixiv"), Mapping
        ):
            raise ValueError("Original Pixiv configuration unavailable")
        return config["pixiv"]

    async def initialize(self):
        """Claim exactly one context owner and the Pixiv source policy."""
        if self._closed:
            raise ValueError("Pixiv owner closed")
        if self._active:
            return
        if (
            getattr(self.context, "companion_pixiv", None) is not None
            or "pixiv" in self.sources.external_source_policies
        ):
            raise ValueError("Another Pixiv owner is active")
        self.configuration
        self.context.companion_pixiv = self
        self.sources.external_source_policies["pixiv"] = self._policy
        self._active = True

    async def explore_for_life(self, tag, *, limit=3):
        """Fetch public artwork metadata and the pixels of each selected page.

        Args:
            tag: Public search term.
            limit: Maximum number of results to browse.

        Returns:
            Attributed results with transient image inputs when available.
        """
        from .lolicon import LoliconProtocol

        def active():
            config = self.context.companion_configuration
            settings = life_settings(config)
            return (
                self._active
                and not self._closed
                and getattr(self.context, "companion_pixiv", None) is self
                and capability_enabled(config, "pixiv")
                and settings["life_enabled"]
                and settings["life_allow_pixiv_explore"]
            )

        if not active():
            return []
        config = self.configuration
        source = config.get("pixiv_source", config)
        runtime = config.get("runtime", config)
        rules = await self.sources.database.get_preference(
            "global", "global", "companion_pixiv_safety"
        )
        global_rules = (
            rules.value.get("val")
            if rules
            else {"custom_terms": [], "blacklisted_illust_ids": []}
        )
        policy = {"general": True, "builtin": True, "terms": (), "ids": ()}
        if not permits_artwork(policy, {"title": tag}, global_rules):
            return []
        exclude_ai = source.get("lolicon_exclude_ai", True)
        timeout = runtime.get("request_timeout", 30)
        clock = asyncio.get_running_loop().time
        deadline = clock() + timeout
        retryable = {
            "lolicon_transport_error",
            "lolicon_transport_timeout",
            "lolicon_http_429",
            "lolicon_http_502",
            "lolicon_http_503",
            "lolicon_http_504",
        }
        last_error = None
        candidates = []
        token = source.get("pixiv_refresh_token", "")
        has_pixiv_token = isinstance(token, str) and bool(token.strip())
        # Keep a separate share of the metadata budget for the official fallback.
        lolicon_deadline = deadline - timeout / 2 if has_pixiv_token else deadline
        for attempt in range(3):
            remaining = lolicon_deadline - clock()
            if remaining <= 0 or not active():
                if last_error is not None:
                    break
                return []
            try:
                candidates = await LoliconProtocol(
                    self.client,
                    timeout=min(remaining, timeout),
                    exclude_ai=exclude_ai,
                ).fetch(tag=tag, count=limit, r18=0)
                last_error = None
                break
            except PixivError as exc:
                last_error = exc
                if str(exc) not in retryable or attempt == 2:
                    break
                remaining = lolicon_deadline - clock()
                if remaining <= 0 or not active():
                    break
                await asyncio.sleep(min(0.5 * (attempt + 1), remaining))
                if lolicon_deadline <= clock() or not active():
                    break
        if not active():
            if last_error is not None:
                raise last_error
            return []
        admitted = [
            row for row in candidates if permits_artwork(policy, row, global_rules)
        ][:limit]
        if not admitted and has_pixiv_token:
            remaining = deadline - clock()
            if remaining > 0 and active():
                credentials = PixivCredentials(refresh_token=token.strip())
                binding = hashlib.sha256(
                    json.dumps(
                        [token.strip(), timeout], separators=(",", ":")
                    ).encode()
                ).hexdigest()
                protocol = self._protocols.get(binding)
                if protocol is None:
                    protocol = PixivProtocol(
                        self.client,
                        credentials=credentials,
                        timeout=timeout,
                    )
                    self._protocols = {binding: protocol}
                try:
                    async with asyncio.timeout(min(remaining, timeout)):
                        pixiv_rows = (
                            await protocol.search(tag, offset=0)
                            if tag.strip()
                            else await protocol.recommended(offset=0)
                        )
                except TimeoutError:
                    raise PixivError("pixiv_transport_timeout") from None
                if not active():
                    return []
                last_error = None
                for row in pixiv_rows:
                    identity = str(row.get("id", ""))
                    if (
                        not re.fullmatch(r"[1-9][0-9]*", identity)
                        or not isinstance(row.get("title"), str)
                        or (
                            exclude_ai
                            and str(row.get("illust_ai_type", 0)) not in {"0", "1"}
                        )
                        or not permits_artwork(policy, row, global_rules)
                    ):
                        continue
                    admitted.append({**row, "pid": identity, "page": 0})
                admitted = admitted[:limit]
        if not admitted and last_error is not None:
            raise last_error
        images = await asyncio.gather(
            *(self.media.life_image(row, timeout=timeout) for row in admitted)
        )
        if not active():
            return []
        results = []
        for row, image in zip(admitted, images, strict=True):
            pid = row["pid"]
            page = row["page"]
            results.append(
                {
                    "pid": pid,
                    "title": row["title"],
                    "author": row.get("user", {}).get("name", ""),
                    "tags": [
                        tag["name"]
                        for tag in row.get("tags", [])
                        if isinstance(tag, dict) and isinstance(tag.get("name"), str)
                    ],
                    "url": f"https://www.pixiv.net/artworks/{pid}",
                    "image_page": page + 1,
                    "image_input": image,
                }
            )
        return results

    def _live(self, event, grant):
        try:
            return (
                self._active
                and not self._closed
                and getattr(self.context, "companion_pixiv", None) is self
                and getattr(self.context, "sources", None) is self.sources
                and getattr(self.context, "companion", None) is self.companion
                and getattr(self.context, "companion_actions", None) is self.actions
                and getattr(self.context, "companion_images", None) is self.images
                and getattr(self.context, "companion_visual", None) is self.visual
                and not self.actions._closed
                and not self.images._closed
                and not self.visual._closed
                and self.sources.external_source_policies.get("pixiv") is self._policy
                and capability_enabled(self.context.companion_configuration, "pixiv")
                and event.get_extra("_companion_configured_action") is None
                and grant.get("persona_id") == event.get_extra("_trace_persona_id")
            )
        except (AttributeError, TypeError, ValueError):
            return False

    async def _authorize(self, event):
        current = await self.sources.read(
            event, str(event.message_obj.message_id or "")
        )
        persona = event.get_extra("_trace_persona_id")
        return (
            isinstance(persona, str)
            and bool(persona)
            and current.get("state") == "available"
            and current.get("sender_id") == event.get_sender_id()
            and self._live(
                event, {"persona_id": persona, "granted_by": event.get_sender_id()}
            )
        )

    @staticmethod
    def _result(
        value, references=(), images=(), image_sources=None, image_resources=None
    ):
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(value, ensure_ascii=False, separators=(",", ":")),
                ),
                *images,
            ],
            content_sources={
                **({0: tuple(references)} if references else {}),
                **(image_sources or {}),
            },
            image_resources=image_resources or {},
        )

    async def read_artwork(self, event, artwork_id, prepare_media=False):
        """Read exact original metadata and optionally prepare authorized original media.

        Args:
            event: The real, currently authorized host event.
            artwork_id: Positive Pixiv artwork ID.
            prepare_media: Prepare original pixels or the configured visual description.

        Returns:
            A native source-referenced result or an explicit unavailable reason.
        """
        if (
            type(artwork_id) not in (int, str)
            or re.fullmatch(r"[0-9]+", str(artwork_id)) is None
            or int(artwork_id) <= 0
            or type(prepare_media) is not bool
        ):
            raise ValueError("Invalid Pixiv artwork request")
        try:
            if not await self._authorize(event):
                return self._result({"state": "permission_denied"})
            config = self.configuration
            source = config.get("pixiv_source", config)
            runtime = config.get("runtime", config)
            policy = window_policy(config, event)
            if policy is None:
                return self._result(
                    {"state": "unavailable", "reason": "pixiv_policy_unavailable"}
                )
            global_rules = None
            if policy["builtin"]:
                rules = await self.sources.database.get_preference(
                    "global", "global", "companion_pixiv_safety"
                )
                global_rules = (
                    rules.value.get("val")
                    if rules is not None and isinstance(rules.value, Mapping)
                    else None
                )
            credentials = PixivCredentials(
                refresh_token=source.get("pixiv_refresh_token", "")
            )
            timeout = runtime.get("request_timeout", 30)
            binding = hashlib.sha256(
                json.dumps(
                    [credentials.refresh_token, timeout], separators=(",", ":")
                ).encode()
            ).hexdigest()
            protocol = self._protocols.get(binding)
            if protocol is None:
                protocol = PixivProtocol(
                    self.client, credentials=credentials, timeout=timeout
                )
                self._protocols = {binding: protocol}
            identity = f"pixiv:{int(artwork_id)}"
            domain = self.companion.domain(event)
            read_key = hashlib.sha256(
                json.dumps(
                    [self.sources._scope(event), identity, binding],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()

            async def fetch_detail():
                if not await self._authorize(event):
                    raise _PixivState({"state": "permission_denied"})
                illust = await protocol.illust_detail(int(artwork_id))
                if not await self._authorize(event):
                    raise _PixivState({"state": "permission_denied"})
                admitted = permits_artwork(policy, illust, global_rules)
                if admitted is None:
                    raise _PixivState(
                        {"state": "unavailable", "reason": "pixiv_policy_unavailable"}
                    )
                if not admitted:
                    raise _PixivState({"state": "permission_denied"})
                record = artwork_record(illust)
                receipt = await self.sources.observe_external_source(
                    event, "pixiv", record["source_id"], record["payload"]
                )
                return receipt["revision"]

            async with self.reads.scope(domain):
                revision = await self.reads.read(domain, read_key, fetch_detail)
            found = await self.sources.read_external_source(event, "pixiv", identity)
            if (
                found.get("state") != "available"
                or found.get("revision") != revision
                or not await self._authorize(event)
            ):
                return self._result({"state": "permission_denied"})
            payload = found["payload"]
            image_positions = [
                position
                for position, asset in enumerate(payload.get("assets", []))
                if isinstance(asset, dict) and asset.get("kind") == "image"
            ]
            reference = SourceReference(
                scope=self.sources._scope(event),
                persona_id=event.get_extra("_trace_persona_id"),
                namespace="pixiv",
                source_id=identity,
                revision=found["revision"],
            )
            text_references = [reference]
            images, image_sources, image_resources = [], {}, {}
            visual_state = None
            if prepare_media and image_positions:
                selected = event.get_extra("selected_provider")
                main = (
                    self.context.get_provider_by_id(selected)
                    if isinstance(selected, str) and selected
                    else await self.context.get_using_provider_async(
                        umo=event.unified_msg_origin
                    )
                )
                if main is None:
                    return self._result(
                        {"state": "unavailable", "reason": "main_provider_unavailable"}
                    )
                provider_config = json.dumps(main.provider_config, sort_keys=True)
                modalities = main.provider_config.get("modalities", [])
                direct = not modalities or "image" in modalities

                async def permitted():
                    if not await self._authorize(event):
                        return False
                    current_selected = event.get_extra("selected_provider")
                    current_main = (
                        self.context.get_provider_by_id(current_selected)
                        if isinstance(current_selected, str) and current_selected
                        else await self.context.get_using_provider_async(
                            umo=event.unified_msg_origin
                        )
                    )
                    if (
                        current_main is not main
                        or json.dumps(main.provider_config, sort_keys=True)
                        != provider_config
                    ):
                        return False
                    current_source = await self.sources.read_external_source(
                        event, "pixiv", identity
                    )
                    return (
                        current_source.get("state") == "available"
                        and current_source.get("revision") == found["revision"]
                    )

                if not await permitted():
                    return self._result({"state": "permission_denied"})
                if direct:
                    for position in image_positions:
                        await self.images.resource(
                            event,
                            identity,
                            found["revision"],
                            position,
                            kind="image",
                            namespace="pixiv",
                            timeout=timeout,
                            client=self.media.client,
                            headers=PIXIV_HEADERS,
                        )
                        image = await self.images.image(
                            event,
                            identity,
                            found["revision"],
                            position,
                            namespace="pixiv",
                            timeout=timeout,
                            client=self.media.client,
                            headers=PIXIV_HEADERS,
                        )
                        if not await permitted():
                            return self._result({"state": "permission_denied"})
                        body, mime, _dimensions = await self.images._disk(
                            self.images._read, image.path, image.sha256
                        )
                        images.append(
                            mcp.types.ImageContent(
                                type="image",
                                data=base64.b64encode(body).decode("ascii"),
                                mimeType=mime,
                            )
                        )
                        image_ref = ImageSourceReference(
                            **reference.model_dump(), positions=(position,)
                        )
                        image_sources[len(images)] = (image_ref,)
                        image_resources[len(images)] = image
                    visual_state = {
                        "state": "original_pixels",
                        "positions": image_positions,
                    }
                else:
                    for position in image_positions:
                        await self.images.resource(
                            event,
                            identity,
                            found["revision"],
                            position,
                            kind="image",
                            namespace="pixiv",
                            timeout=timeout,
                            client=self.media.client,
                            headers=PIXIV_HEADERS,
                        )
                        if not await permitted():
                            return self._result({"state": "permission_denied"})
                    visual_state = await self.visual.describe(
                        event,
                        "pixiv",
                        identity,
                        found["revision"],
                        authorize=permitted,
                    )
                    if not await permitted():
                        return self._result({"state": "permission_denied"})
                    if (
                        isinstance(visual_state, dict)
                        and visual_state.get("state") == "available"
                    ):
                        text_references.append(
                            ImageSourceReference(
                                **reference.model_dump(),
                                positions=tuple(image_positions),
                            )
                        )
            current = await self.sources.read_external_source(event, "pixiv", identity)
            if (
                current.get("state") != "available"
                or current.get("revision") != found["revision"]
                or not await self._authorize(event)
            ):
                return self._result({"state": "permission_denied"})
            # Keep normal external attribution while withholding private transport URLs.
            original = _redact_transport_urls(payload.get("original") or {})
            tags = [
                tag["name"]
                for tag in (original.get("tags") or [])
                if isinstance(tag, dict) and isinstance(tag.get("name"), str)
            ]
            view = {
                "state": "available",
                "source_id": identity,
                "revision": found["revision"],
                "id": str(int(artwork_id)),
                "url": payload.get("url")
                or f"https://www.pixiv.net/artworks/{int(artwork_id)}",
                "title": payload.get("title") or "",
                "text": payload.get("text") or "",
                "author": _redact_transport_urls(payload.get("author") or {}),
                "tags": tags,
                "occurred_at": payload.get("occurred_at"),
                "page_count": len(image_positions),
                "image_positions": image_positions,
                **({"visual": visual_state} if visual_state is not None else {}),
            }
            # Observe public artwork pixels/tags only after source authorization.
            # Missing soul wiring or a disabled store never affects Pixiv reads.
            soul = getattr(self.context, "companion_soul", None)
            persona_id = event.get_extra("_trace_persona_id")
            if soul is not None and persona_id:
                try:
                    await soul.aesthetics.candidate_genes(
                        persona_id=persona_id,
                        source_tags=tags,
                        source_pid=f"pixiv:{int(artwork_id)}",
                    )
                except Exception:
                    pass
            return self._result(
                view,
                references=tuple(text_references),
                images=tuple(images),
                image_sources=image_sources,
                image_resources=image_resources,
            )
        except _PixivState as exc:
            return self._result(exc.result)
        except PermissionError:
            return self._result({"state": "permission_denied"})
        except PixivError as exc:
            return self._result({"state": "unavailable", "reason": str(exc)})
        except (
            AttributeError,
            TypeError,
            ValueError,
            KeyError,
            OSError,
            httpx.HTTPError,
            TimeoutError,
        ) as exc:
            logger.warning("Pixiv query failed (%s)", type(exc).__name__)
            return self._result({"state": "unavailable", "reason": "pixiv_unavailable"})

    async def close(self):
        """Drain owned commands, media, reads and HTTP transport."""
        self._active = False
        self._closed = True
        try:
            async with AsyncExitStack() as closing:
                closing.push_async_callback(self.client.aclose)
                closing.push_async_callback(self.reads.close)
                closing.push_async_callback(self.media.close)
                closing.push_async_callback(self.commands.close)
        finally:
            if self.sources.external_source_policies.get("pixiv") is self._policy:
                self.sources.external_source_policies.pop("pixiv")
            if getattr(self.context, "companion_pixiv", None) is self:
                self.context.companion_pixiv = None
