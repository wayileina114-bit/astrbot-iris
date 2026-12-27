"""Native site reads and media delivery under original AstrBot ownership."""

import asyncio
import copy
import hashlib
import json
import re
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path

import httpx
from aiocqhttp import Event
from aiocqhttp.exceptions import ActionFailed

from astrbot.core import logger
from astrbot.core.companion.command_input import prepare_command_input
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.participation import addresses_cat
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.message.components import (
    At,
    File,
    Image,
    Json,
    Node,
    Nodes,
    Plain,
    Record,
    Reply,
    Share,
    Video,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.parsing_tasks import ParseTaskRegistry
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.source_images import ResourceSizeError
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.utils.shared_reads import SharedReads
from astrbot.core.utils.source_media_probe import probe_media

from .arbitration import arbitrate
from .bilibili import BilibiliError, BilibiliProtocol
from .bilibili_media import BilibiliMedia
from .cards import prepare_parser_card
from .cookies import ParserCookies
from .douyin import DouyinError, DouyinProtocol
from .failures import failure_message, media_error_code
from .hls_media import HlsMedia
from .kuaishou import KuaishouError, KuaishouProtocol
from .links import parser_card_links, parser_links
from .login import BilibiliLogin
from .presentation import parser_delivery_plan, parser_parts
from .weibo import WeiboError, WeiboProtocol
from .xhs import XhsError, XhsProtocol
from .xiaoheihe import XiaoheiheError, XiaoheiheProtocol

SITE_PROTOCOLS = {
    "xiaoheihe": XiaoheiheProtocol,
    "douyin": DouyinProtocol,
    "bilibili": BilibiliProtocol,
    "weibo": WeiboProtocol,
    "xhs": XhsProtocol,
    "kuaishou": KuaishouProtocol,
}
SITE_NAMES = {
    "bilibili": "B站",
    "weibo": "微博",
    "xhs": "小红书",
    "kuaishou": "快手",
    "douyin": "抖音",
    "xiaoheihe": "小黑盒",
}
SILENT_VIDEO_MAX_BYTES = 128 * 1024 * 1024


def _is_private_chat(event) -> bool:
    check = getattr(event, "is_private_chat", None)
    if callable(check):
        return bool(check())
    get_group_id = getattr(event, "get_group_id", None)
    if callable(get_group_id):
        return not bool(get_group_id())
    return False


class HostParser:
    """Own site tasks while borrowing host sources, resources and action receipts."""

    def __init__(self, context, *, transport=None):
        self.context, self.sources = context, context.sources
        self.actions, self.images = context.companion_actions, context.companion_images
        self.hooks = context.companion_hooks
        self.jobs, self.reads = ParseTaskRegistry(), SharedReads()
        self._transport, self._clients = transport, {}
        self._active, self._closed, self._closing = False, False, None
        self._policy = self._allowed
        self._background = set()
        self._protocols = {}
        self._debounce = {}
        self.cookies = ParserCookies.for_context(context)
        self.login = BilibiliLogin(self)
        self.bilibili_media = BilibiliMedia(self)
        self.hls_media = HlsMedia(self)

    def initialize(self):
        """Claim exactly one native parser namespace without a second runtime."""
        if self._closed:
            raise ValueError("Native parser owner is closed")
        if self._active:
            return
        if (
            getattr(self.context, "companion_parser", None) is not None
            or "parser" in self.sources.external_source_policies
        ):
            raise ValueError("Another native parser owner is attached")
        self.context.companion_parser = self
        self.sources.external_source_policies["parser"] = self._policy
        self._active = True

    def _settings(self, event):
        """Read live configuration; no permission or credential result is cached.

        Args:
            event: Actual account/window owning this independent task.

        Returns:
            Detached retained parser settings, or None when this scope is disabled.
        """
        config = getattr(self.context, "companion_configuration", {})
        settings = config.get("parser")
        if (
            not self._active
            or self._closed
            or getattr(self.context, "companion_parser", None) is not self
            or self.sources.external_source_policies.get("parser") is not self._policy
            or not capability_enabled(config, "parser")
            or not isinstance(settings, Mapping)
        ):
            return None
        origin = str(event.unified_msg_origin)
        if (
            settings.get("whitelist")
            and origin not in settings["whitelist"]
            or origin in settings.get("blacklist", [])
        ):
            return None
        return copy.deepcopy(dict(settings))

    async def _route(self, settings, site_name):
        """Share retained site options, pooled proxy transport and native protocol.

        Args:
            settings: Detached current host parser configuration.
            site_name: Actual site selected by the common source classifier.

        Returns:
            Site options, protocol, borrowed client and explicit request headers,
            or None when this site is disabled. No network work occurs here.
        """
        if not isinstance(settings, Mapping):
            return None
        options = next(
            (
                item
                for item in settings.get("parsers_template", [])
                if item.get("__template_key") == site_name
                and item.get("enable", True) is True
            ),
            None,
        )
        if options is None or site_name not in SITE_PROTOCOLS:
            return None
        proxy = settings.get("proxy") if options.get("use_proxy") else None
        trust_env = options.get("use_proxy") is not False
        browser = site_name == "xiaoheihe"
        client_key = ("chrome131" if browser else "standard", proxy, trust_env)
        if client_key not in self._clients:
            transport = self._transport
            if browser and transport is None:
                from .curl_transport import CurlTransport

                transport = CurlTransport(proxy=proxy, trust_env=trust_env)
            self._clients[client_key] = httpx.AsyncClient(
                transport=transport,
                proxy=None if browser else proxy,
                follow_redirects=False,
                trust_env=trust_env,
                cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
            )
        headers = (
            {}
            if site_name in {"xhs", "kuaishou", "douyin", "xiaoheihe"}
            else {"User-Agent": "Mozilla/5.0"}
        )
        explicit = options.get("cookies")
        credentials = await self.cookies.snapshot(site_name, explicit)
        if site_name == "bilibili":
            # Drop cached clients' old credential snapshots after logout or a switch.
            for cached in tuple(self._protocols):
                if cached[0] == site_name and cached[2] != credentials.fingerprint:
                    del self._protocols[cached]
        timeout = settings.get("common_timeout", 15)
        key = (site_name, client_key, credentials.fingerprint, timeout)
        if browser:
            key += (json.dumps(options, sort_keys=True, separators=(",", ":")),)
        if key not in self._protocols:
            protocol = SITE_PROTOCOLS[site_name]
            self._protocols[key] = protocol(
                self._clients[client_key],
                headers=headers,
                timeout=timeout,
                credentials=credentials,
                **({"options": options} if browser else {}),
            )
        selected = self._protocols[key]
        if site_name in {"xhs", "kuaishou", "douyin", "xiaoheihe"}:
            headers = dict(selected.headers)
        return options, selected, self._clients[client_key], headers

    def _allowed(self, event, source, grant):
        """Recheck site activation and actual selected persona for every source read."""
        settings = self._settings(event)
        site = source.get("payload", {}).get("site")
        return (
            settings is not None
            and grant.get("persona_id") == event.get_extra("_trace_persona_id")
            and source.get("namespace") == "parser"
            and any(
                item.get("__template_key") == site and item.get("enable", True) is True
                for item in settings.get("parsers_template", [])
            )
        )

    async def _authorized(self, event):
        """Validate the actual prepared source after asynchronous preparation.

        Args:
            event: Actual original message or current technical execution.

        Returns:
            Current frozen evidence, or None after disable, withdrawal or reload.
        """
        prepared = event.get_extra("_companion_prepared")
        if (
            self._settings(event) is None
            or self.actions._closed
            or self.images._closed
            or getattr(self.context, "companion_hooks", None) is not self.hooks
            or not self.hooks.active
            or event.get_extra("_companion_hook_owner") is not self.hooks
            or event.get_extra("agent_stop_requested")
            or not isinstance(prepared, PreparedCompanionInput)
        ):
            return None
        try:
            async with self.context.companion._feedback_transaction(
                event, prepared, []
            ) as (session, _evidence):
                if quote := event.get_extra("_parser_quote_source"):
                    quoted = await self.sources.read_in_session(
                        session, event, quote[0], revision=quote[1]
                    )
                    if quoted.get("state") != "available":
                        return None
        except ValueError:
            return None
        return (
            prepared
            if (
                self._settings(event) is not None
                and self.hooks.active
                and getattr(self.context, "companion_hooks", None) is self.hooks
                and not event.get_extra("agent_stop_requested")
            )
            else None
        )

    async def read(self, event, url):
        """Read and bind complete site posts, without a model or public send.

        Args:
            event: Source-bound original event and its selected persona.
            url: Explicit supported post URL; redirects never change site authority.

        Returns:
            Exact private source citations; URI-bearing raw metadata is kept in the
            original external ledger, outside tool/public text.
        """
        prepared = await self._authorized(event)
        if prepared is None:
            return {"state": "permission_denied"}
        links = parser_links(url) if isinstance(url, str) else []
        if len(links) != 1:
            return {"state": "unsupported"}
        link = links[0]
        settings = self._settings(event)
        route = await self._route(settings, link.site)
        if (
            route is None
            or self._settings(event) != settings
            or await self._authorized(event) is None
        ):
            return {"state": "permission_denied"}
        options, protocol, _client, _headers = route
        encoded = json.dumps(
            settings, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        batch = json.dumps(
            [prepared.domain, prepared.current_id], separators=(",", ":")
        )
        identity = hashlib.sha256(
            (encoded + link.url + protocol.credentials.fingerprint).encode()
        ).hexdigest()
        acquisition_key = f"{link.site}:{link.identifier}:{link.page}"

        async def acquire():
            active_event_registry.register_background_task(
                event, asyncio.current_task()
            )
            generation = await self.sources.reserve_external_fetch(
                event, "parser", acquisition_key
            )
            if link.site == "bilibili":
                for attempt in range(2):
                    try:
                        selected = (
                            await protocol.resolve_link(link.url)
                            if link.short
                            else link
                        )
                        record = (
                            await protocol.bangumi(selected.identifier)
                            if selected.mode == "bangumi"
                            else await protocol.dynamic(selected.identifier)
                            if selected.mode == "dynamic"
                            else await protocol.video(
                                selected.identifier, page=selected.page
                            )
                        )
                        break
                    except BilibiliError as error:
                        if attempt or not re.fullmatch(
                            r"bilibili_(?:http_5\d\d|(?:short_link_)?transport_error_(?:connecterror|connecttimeout|readerror|readtimeout|remoteprotocolerror))",
                            str(error),
                        ):
                            raise
                        await asyncio.sleep(0.25)
                        if (
                            self._settings(event) != settings
                            or await self._authorized(event) is None
                        ):
                            raise
                        current_route = await self._route(settings, link.site)
                        if (
                            current_route is None
                            or current_route[1].credentials.fingerprint
                            != protocol.credentials.fingerprint
                        ):
                            raise
                records = [{**record, "repost_id": None}]
            else:
                records = await protocol.posts(
                    link.identifier if link.site == "weibo" else link.url
                )
            return json.dumps(
                {"generation": generation, "records": records},
                ensure_ascii=False,
                separators=(",", ":"),
            )

        try:
            async with self.reads.scope(batch):
                loaded = json.loads(await self.reads.read(batch, identity, acquire))
                generation, records = loaded["generation"], loaded["records"]
        except (
            WeiboError,
            BilibiliError,
            XhsError,
            KuaishouError,
            DouyinError,
            XiaoheiheError,
        ) as exc:
            error_code = str(exc)
            if isinstance(exc, BilibiliError):
                error_code = media_error_code(exc)
            elif not re.fullmatch(
                rf"{re.escape(link.site)}_[a-z0-9_]{{1,100}}", error_code
            ):
                error_code = type(exc).__name__
            logger.warning(
                "Parser metadata acquisition failed (site=%s, code=%s)",
                link.site,
                error_code,
            )
            return {
                "state": "unavailable",
                "reason": "site_read_failed",
                "error_code": error_code,
                "retry_allowed": False,
            }
        if await self._authorized(event) is None or self._settings(event) != settings:
            return {"state": "permission_denied"}
        current_route = await self._route(settings, link.site)
        if (
            current_route is None
            or current_route[1].credentials.fingerprint
            != protocol.credentials.fingerprint
        ):
            return {"state": "permission_denied"}
        references = {}
        origin = prepared.execution.source_refs[0] if prepared.execution else None
        for record in reversed(records):
            payload = record["payload"]
            observation = payload.pop("original", None)
            if payload["site"] == "bilibili":
                from .bilibili import trim_bilibili_observation

                if "selection" not in payload:
                    part = observation["pages"][payload["page"] - 1]
                    payload["selection"] = {
                        "bvid": observation["bvid"],
                        "aid": observation["aid"],
                        "cid": part["cid"],
                        "page": payload["page"],
                    }
                    payload["availability"] = {
                        key: observation[key]
                        for key in ("state", "rights")
                        if key in observation
                    }
                observation = trim_bilibili_observation(observation)
            child = record["repost_id"]
            if child:
                payload["dependencies"] = [references[child]]
            observed_write = await self.sources.observe_external_source(
                event,
                "parser",
                record["source_id"],
                payload,
                grant_source=origin,
                observation=observation,
                acquisition_key=acquisition_key,
                acquisition_generation=generation,
            )
            if observed_write.get("state") == "stale":
                return {
                    "state": "stale",
                    "retry_allowed": False,
                }
            observed = await self.sources.read_external_source(
                event, "parser", record["source_id"]
            )
            if observed.get("state") != "available":
                return {"state": "permission_denied"}
            references[record["source_id"]] = {
                "namespace": "parser",
                "source_id": record["source_id"],
                "revision": observed["revision"],
            }
        return {
            "state": "available",
            "url": records[0]["payload"]["url"],
            "sources": [references[record["source_id"]] for record in records],
            "_credential_fingerprints": {link.site: protocol.credentials.fingerprint},
            **({"delivery_mode": "audio"} if link.mode == "audio" else {}),
        }

    async def parse_and_send(self, event, url):
        """Share automatic/tool jobs and actual original-protocol public deliveries.

        Args:
            event: Actual prepared message; no main model session lock is acquired.
            url: Supported original post URL from automatic or explicit tool entry.

        Returns:
            Complete actual delivery receipts. Unknown sends are never success and
            never trigger automatic resubmission or a second model request.
        """
        prepared = await self._authorized(event)
        if prepared is None:
            return {"state": "permission_denied"}
        identity = json.dumps(
            [
                prepared.domain,
                prepared.current_id,
                url,
                event.get_extra("_parser_automatic_owner") is self,
            ],
            separators=(",", ":"),
        )
        scope = self.sources._scope(event)
        waiter = self.jobs.submit(scope, identity, lambda: self._deliver(event, url))
        active_event_registry.register_background_task(
            event, self.jobs.tasks[(scope, identity)]
        )
        try:
            result = await waiter
        except (ValueError, OSError, httpx.HTTPError) as error:
            code = media_error_code(error)
            logger.warning("Parser preparation failed (code=%s)", code)
            result = {
                "state": "unavailable",
                "reason": "media_unavailable",
                "error_code": code,
                "retry_allowed": False,
            }
        if result.get("state") == "unavailable":
            result = {
                **result,
                "message": failure_message(
                    result.get("reason"), result.get("error_code")
                ),
            }
        return result

    def media_max_bytes(self, event, settings):
        maximum = int(settings.get("source_max_size", 300))
        if event.get_extra("_parser_automatic_owner") is self:
            maximum = min(maximum, int(settings.get("auto_download_max_size", 300)))
        return max(1, maximum) * 1024 * 1024

    async def temporary_artifact(self, stack, materialize, authorize):
        if not await authorize():
            raise ValueError("Parser artifact access is unavailable")
        path = await materialize()
        stack.push_async_callback(
            self.images._disk, lambda: path.unlink(missing_ok=True)
        )
        resource = await self.images._disk(self.images._resource_info, path)
        if not await authorize():
            raise ValueError("Parser artifact access changed")
        return resource

    def embedded_links(self, components, *, quoted=False, depth=0):
        if depth >= 5:
            return []
        links = []
        for item in (components or [])[:100]:
            if isinstance(item, Json):
                links.extend(parser_card_links(item.data)[:1])
            elif isinstance(item, Share):
                links.extend(parser_links(item.url))
            elif isinstance(item, Plain) and (
                quoted or item.text.lstrip().startswith("[合并转发历史")
            ):
                links.extend(parser_links(item.text))
            elif isinstance(item, (Node, Nodes)):
                nested = item.content if isinstance(item, Node) else item.nodes
                links.extend(self.embedded_links(nested, quoted=True, depth=depth + 1))
        return list(dict.fromkeys(links))

    async def quoted_links(self, event):
        for item in event.get_messages():
            if not isinstance(item, Reply):
                continue
            source = await self.sources.read(event, str(item.id))
            if source.get("state") != "available":
                continue
            links = self.embedded_links(item.chain, quoted=True)
            links = links or parser_links(item.message_str or "")
            if links:
                event.set_extra(
                    "_parser_quote_source", (str(item.id), source["revision"])
                )
                return links
        return []

    async def observe(self, event):
        """Admit automatic parsing without occupying the original chat queue.

        Args:
            event: Actual original host event after plugin/window filtering.

        Returns:
            Whether a supported source was scheduled. Normal surrounding chat is
            left to its original main model; a bare supported link is parser-owned.
        """
        settings = self._settings(event)
        if settings is None:
            return False
        components = event.get_messages()
        mentions = {str(item.qq) for item in components if isinstance(item, At)}
        replies = [item for item in components if isinstance(item, Reply)]
        text = event.message_str or ""
        if re.match(r"^/?下载链接(?:\s|$)", text.strip()):
            return False
        explicit = bool(
            replies
            and re.search(r"下载(?:这|它|原|视频|一下|吧|给|发|[\s。！!,.，]|$)", text)
            and not re.search(r"(?:不要|不用|别|不必)\s*下载", text)
        )
        if (
            _is_private_chat(event)
            and not explicit
            and settings.get("enable_private_auto_parse", False) is not True
        ):
            return False
        addressed = addresses_cat(text)
        quoted_authors = {str(item.sender_id) for item in replies if item.sender_id}
        if (
            mentions
            and str(event.get_self_id()) not in mentions
            and "qq_official" not in mentions
            and not ((explicit or addressed) and mentions <= quoted_authors)
        ):
            return False
        links = parser_links(text) or self.embedded_links(components)
        # Reply extraction is opt-in. Addressing/@ must not bypass the
        # setting; only an explicit download request may extract a quoted URL.
        if not links and (
            explicit
            or (
                settings.get("enable_reply_parse")
                and (str(event.get_self_id()) in mentions or addressed)
            )
        ):
            links = await self.quoted_links(event)
            if len(links) != 1:
                return False
        if explicit and len(links) != 1:
            return False
        if not links:
            return False
        # Resolve credentials inside the delivery task so a storage error can
        # follow the same failure-notice path as other acquisition errors.
        enabled = {
            item.get("__template_key")
            for item in settings.get("parsers_template", [])
            if isinstance(item, Mapping) and item.get("enable", True) is True
        }
        link = next(
            (
                item
                for item in links
                if item.site in SITE_PROTOCOLS and item.site in enabled
            ),
            None,
        )
        if link is None:
            return False
        url = (
            f"bm{link.identifier}" + (f" {link.page}" if link.page != 1 else "")
            if link.mode == "audio"
            else link.url
        )
        if (
            explicit
            or not text.strip()
            or re.fullmatch(
                r"https?://\S+|(?:(?:bm)?BV[A-Za-z0-9]{10}|av[1-9][0-9]*)(?:\s+[1-9][0-9]*)?|(?:aweme_id[=:/\s]+|aweme/)?[0-9]{19}",
                text.strip(),
            )
        ):
            event.should_call_llm(True)
        interval = settings.get("debounce_interval", 0)
        try:
            interval = max(0.0, float(interval))
        except (TypeError, ValueError):
            interval = 0.0
        scope = self.sources._scope(event)
        debounce_key = (scope, url)
        now = time.monotonic()
        for identity, expires in tuple(self._debounce.items()):
            if expires <= now:
                self._debounce.pop(identity, None)
        if explicit:
            interval = 0.0
        if interval and self._debounce.get(debounce_key, 0.0) > now:
            return False
        delivery = copy.copy(event)
        delivery.message_obj = copy.copy(event.message_obj)
        delivery.message_obj.sender = copy.copy(event.message_obj.sender)
        delivery.message_obj.message = list(event.get_messages())
        delivery._extras = dict(event.get_extra())
        delivery._result, delivery._temporary_local_files = None, []
        if not explicit:
            delivery.set_extra("_parser_automatic_owner", self)

        async def run():
            active_event_registry.register_background_task(
                delivery, asyncio.current_task()
            )
            if self._settings(delivery) is None:
                return {"state": "permission_denied"}
            if await prepare_command_input(self.context, delivery) is None:
                return {"state": "unavailable"}
            if (
                not explicit
                and settings.get("arbiter", True) is not False
                and not delivery.is_private_chat()
            ):
                contest = await arbitrate(self, delivery, settings)
                if contest["state"] != "selected":
                    return contest
            result = await self.parse_and_send(delivery, url)
            if result.get("state") == "acknowledged" and interval:
                self._debounce[debounce_key] = time.monotonic() + interval
            partial_rejection = result.get("state") == "rejected" and any(
                item["state"] == "acknowledged" for item in result.get("deliveries", ())
            )
            deferred = result.get("download_deferred", False)
            if result.get("state") == "unavailable" or partial_rejection or deferred:
                receipt = await self._failure_notice(
                    delivery,
                    url,
                    partial_rejection=partial_rejection,
                    deferred=deferred,
                    reason=result.get("reason"),
                    error_code=result.get("error_code"),
                )
                if receipt is not None:
                    return {**result, "failure_notice": receipt}
            return result

        task = asyncio.create_task(run())
        self._background.add(task)

        def finished(done):
            self._background.discard(done)
            if not done.cancelled():
                failure = done.exception()
                if failure is not None:
                    origin = failure.__traceback__
                    while origin is not None and origin.tb_next is not None:
                        origin = origin.tb_next
                    location = ""
                    if origin is not None:
                        code = origin.tb_frame.f_code
                        location = f" at {Path(code.co_filename).name}:{code.co_name}:{origin.tb_lineno}"
                    logger.error(
                        "Automatic parser task failed (%s%s)",
                        type(failure).__name__,
                        location,
                    )

        task.add_done_callback(finished)
        waiter = asyncio.shield(task)

        def observe_waiter(done):
            # Automatic parsing normally has no caller awaiting this handle.
            if not done.cancelled():
                done.exception()

        waiter.add_done_callback(observe_waiter)
        event.set_extra("parser_auto_job", {"link": url, "task": waiter})
        return True

    async def private_video_links(self, event):
        """Return enabled external links in a private chat for silent video recognition."""
        if not _is_private_chat(event):
            return []
        settings = self._settings(event)
        if settings is None or settings.get("enable_private_auto_parse", False) is True:
            return []
        text = event.message_str or ""
        stripped = text.strip()
        if re.match(r"^/?下载链接(?:\s|$)", stripped):
            return []
        if (
            re.search(r"下载(?:这|它|原|视频|一下|吧|给|发|[\s。！!,.，]|$)", stripped)
            and not re.search(r"(?:不要|不用|别|不必)\s*下载", stripped)
            and not re.search(r"看|讲|说|内容|总结|啥|什么|评价|分析", stripped)
        ):
            return []
        components = event.get_messages()
        links = parser_links(text) or self.embedded_links(components)
        if not links:
            links = await self.quoted_links(event)
        if not links:
            return []
        enabled = {
            item.get("__template_key")
            for item in settings.get("parsers_template", [])
            if isinstance(item, Mapping) and item.get("enable", True) is True
        }
        return [
            item
            for item in links
            if item.site in SITE_PROTOCOLS
            and item.site in enabled
            and item.mode != "audio"
        ]

    async def prepare_silent_video(self, event, url):
        """Silently prepare an external link's video for native vision/audio without sending QQ cards.

        Args:
            event: Actual prepared private-chat event.
            url: Supported external post/video URL extracted from the message or card.

        Returns:
            Dict with state ``available`` (carrying parser namespace/source_id/revision/position
            and safe post metadata), ``no_video`` (non-video post metadata), or ``unavailable``.
        """
        settings = self._settings(event)
        if settings is None:
            return {"state": "unavailable", "reason": "permission_denied"}
        prepared = await self._authorized(event)
        if (
            prepared is None
            and event.get_extra("_companion_hook_owner") is None
            and event.get_extra("_companion_prepared") is None
            and callable(getattr(self.hooks, "prepare_action", None))
        ):
            try:
                await self.hooks.prepare_action(event)
            except ValueError:
                return {"state": "unavailable", "reason": "permission_denied"}
            prepared = await self._authorized(event)
        if prepared is None:
            return {"state": "unavailable", "reason": "permission_denied"}
        view = await self.read(event, url)
        if view.get("state") != "available":
            return {
                "state": "unavailable",
                "reason": view.get("reason", "site_read_failed"),
                "error_code": view.get("error_code"),
            }
        references = view.get("sources") or []
        if not references:
            return {"state": "unavailable", "reason": "site_read_failed"}
        ref = references[0]
        record = await self.sources.read_external_source(
            event, "parser", ref["source_id"]
        )
        if (
            record.get("state") != "available"
            or record["revision"] != ref["revision"]
        ):
            return {"state": "unavailable", "reason": "permission_denied"}
        post = record["payload"]
        site = post.get("site") or ""
        metadata = {
            "site": site,
            "site_name": SITE_NAMES.get(site, site),
            "title": post.get("title") or "",
            "author": (post.get("author") or {}).get("name") or "",
            "text": (post.get("text") or "")[:500],
            "url": post.get("url") or view.get("url") or url,
        }
        is_bilibili_dynamic = (
            post.get("entity", {}).get("kind") == "dynamic"
            or "/opus/" in str(post.get("url", ""))
        )
        is_bilibili_video = (
            site == "bilibili"
            and not is_bilibili_dynamic
            and view.get("delivery_mode") != "audio"
        )
        video_position = None
        if not is_bilibili_video:
            for idx, asset in enumerate(post.get("assets") or ()):
                if str(asset.get("kind", "")).casefold() == "video":
                    video_position = idx
                    break
        if not is_bilibili_video and video_position is None:
            return {
                "state": "no_video",
                "post_ref": ref,
                "metadata": metadata,
            }
        route = await self._route(settings, site)
        if route is None:
            return {
                "state": "unavailable",
                "reason": "permission_denied",
                "post_ref": ref,
                "metadata": metadata,
            }
        _options, protocol, transport, headers = route
        headers = dict(headers)
        attempts = int(settings.get("download_retry_times", 2)) + 1
        timeout = settings.get("download_timeout", 280)
        max_bytes = min(self.media_max_bytes(event, settings), SILENT_VIDEO_MAX_BYTES)
        try:
            if is_bilibili_video:
                _owned, derived = await self.bilibili_media.prepare(
                    event,
                    ref,
                    post,
                    settings,
                    route=route,
                    files=None,
                    max_bytes=max_bytes,
                )
                if derived is None:
                    raise ValueError("Bilibili media preparation returned no source")
                target_source_id = derived["source_id"]
                target_revision = derived["revision"]
                target_position = 0
            else:
                asset = post["assets"][video_position]
                cookie = protocol.credentials.header(asset["uri"])
                if cookie:
                    headers["Cookie"] = cookie
                owned = await self.images.resource(
                    event,
                    ref["source_id"],
                    ref["revision"],
                    video_position,
                    kind="video",
                    namespace="parser",
                    timeout=timeout,
                    max_bytes=max_bytes,
                    client=transport,
                    headers=headers,
                    attempts=attempts,
                    max_redirects=3,
                )
                assembled = await self.hls_media.prepare(
                    event,
                    ref,
                    post,
                    video_position,
                    settings,
                    owned,
                    files=None,
                    max_bytes=max_bytes,
                )
                if assembled is not None:
                    _owned, derived = assembled
                    if derived is None:
                        raise ValueError("HLS media preparation returned no source")
                    target_source_id = derived["source_id"]
                    target_revision = derived["revision"]
                    target_position = 0
                else:
                    target_source_id = ref["source_id"]
                    target_revision = ref["revision"]
                    target_position = video_position
        except (ValueError, OSError, httpx.HTTPError) as error:
            code = media_error_code(error)
            logger.warning(
                "Silent parser video preparation failed (site=%s, code=%s)",
                site,
                code,
            )
            return {
                "state": "unavailable",
                "reason": "media_unavailable",
                "error_code": code,
                "post_ref": ref,
                "metadata": metadata,
            }
        return {
            "state": "available",
            "namespace": "parser",
            "source_id": target_source_id,
            "revision": target_revision,
            "position": target_position,
            "post_ref": ref,
            "metadata": metadata,
        }

    async def _deliver(self, event, url):
        """Prepare full source media and keep each actual protocol outcome distinct.

        Args:
            event: Actual admitted destination and frozen input.
            url: Original source URL for this shared task.

        Returns:
            Actual partial/unknown/acknowledged result and exact source citations.
        """
        view = await self.read(event, url)
        if view["state"] != "available":
            return view
        settings = self._settings(event)
        prepared = await self._authorized(event)
        if settings is None or prepared is None:
            return {"state": "permission_denied"}
        try:
            interval = max(0.0, float(settings.get("debounce_interval", 0)))
        except (TypeError, ValueError):
            interval = 0.0
        if event.get_extra("_parser_automatic_owner") is not self or not interval:
            return await self._deliver_view(event, view, settings)
        scope = self.sources._scope(event)
        identity = (
            "parser-auto-resource:"
            + hashlib.sha256(
                json.dumps(
                    [
                        prepared.domain,
                        view["sources"],
                        view.get("_credential_fingerprints"),
                        view.get("delivery_mode", "video"),
                        settings,
                    ],
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        )
        key = (scope, identity)

        async def deliver():
            expires = self._debounce.get(key, 0.0)
            if expires > time.monotonic():
                self._debounce[(scope, url)] = expires
                return {"state": "debounced", "sources": view["sources"]}
            result = await self._deliver_view(event, view, settings)
            if result.get("state") == "acknowledged":
                self._debounce[key] = time.monotonic() + interval
            return result

        waiter = self.jobs.submit(scope, identity, deliver)
        active_event_registry.register_background_task(event, self.jobs.tasks[key])
        result = await waiter
        if self._settings(event) != settings or await self._authorized(event) is None:
            return {"state": "permission_denied"}
        for reference in view["sources"]:
            current = await self.sources.read_external_source(
                event, "parser", reference["source_id"]
            )
            if (
                current.get("state") != "available"
                or current["revision"] != reference["revision"]
            ):
                return {"state": "permission_denied"}
        return result

    async def _deliver_view(self, event, view, presentation_settings):
        """Deliver one complete resolved view through the original send owners.

        Args:
            event: Actual admitted source and destination, also used for live checks.
            view: Exact resolved source revisions and selected media mode.
            presentation_settings: Retained settings captured for this delivery.

        Returns:
            Actual protocol outcomes for all intended preview and media batches.
        """
        references, posts = view["sources"], []
        for reference in references:
            record = await self.sources.read_external_source(
                event, "parser", reference["source_id"]
            )
            if (
                record.get("state") != "available"
                or record["revision"] != reference["revision"]
            ):
                return {"state": "permission_denied"}
            posts.append(record["payload"])
        if self._settings(event) != presentation_settings:
            return {"state": "permission_denied"}
        presentation_posts = (
            [{**post, "media_mode": "audio"} for post in posts]
            if view.get("delivery_mode") == "audio"
            else posts
        )
        text, parts = parser_parts(
            references, presentation_posts, presentation_settings, SITE_NAMES
        )
        if len(posts) == 1 and posts[0].get("site") == "bilibili":
            identity = references[0]["source_id"]
            selection = posts[0].get("selection")
            if (
                isinstance(selection, dict)
                and selection.get("episode_id")
                or identity.startswith("bilibili:ep")
                or "/bangumi/play/ep" in str(posts[0].get("url", ""))
            ):
                if not any(
                    item[0] == identity
                    and isinstance(item[2], dict)
                    and item[2].get("kind") == "bilibili_video"
                    for item in parts
                ):
                    parts.append((identity, None, {"kind": "bilibili_video"}))
        logger.info(
            "Parser delivery plan site=%s source=%s parts=%s",
            posts[0].get("site") if posts else "",
            references[0].get("source_id") if references else "",
            [
                asset.get("kind") if isinstance(asset, dict) else None
                for _, _, asset in parts
            ],
        )
        groups = [(parts, None)]
        if all(post["site"] == "xiaoheihe" for post in posts):
            primary = [
                part for part in parts if part[2] is None or part[2]["kind"] != "video"
            ]
            videos = [
                part
                for part in parts
                if part[2] is not None and part[2]["kind"] == "video"
            ]
            groups = [(primary, None)] if len(primary) > 1 else []
            for part in videos:
                preview = (
                    presentation_settings.get("single_heavy_render_card", False) is True
                    or not groups
                )
                groups.append(([*(parts[:1] if preview else []), part], False))
            if not groups:
                groups = [(primary, None)]
        receipts = []
        deferred = False
        for group_id, (group, override) in enumerate(groups):
            async with AsyncExitStack() as files:
                result = await self._deliver_parts(
                    event,
                    view,
                    posts,
                    presentation_settings,
                    text,
                    group,
                    group_id,
                    override,
                    files
                    if presentation_settings.get("cleanup_after_send", True)
                    else None,
                )
            receipts.extend(result.get("deliveries", []))
            if result["state"] != "acknowledged":
                return {**result, "deliveries": receipts}
            deferred |= result.get("download_deferred", False)
        return {
            "state": "acknowledged",
            "deliveries": receipts,
            "sources": references,
            **({"download_deferred": True} if deferred else {}),
        }

    async def _deliver_parts(
        self,
        event,
        view,
        posts,
        presentation_settings,
        text,
        parts,
        group_id,
        override,
        files,
    ):
        """Prepare and settle one original source send group using shared owners.

        Args:
            event: Actual admitted destination and selected persona.
            view: Complete parser metadata and shared exact derived-source references.
            posts: Frozen original post projections, never synthetic chat messages.
            presentation_settings: Detached configuration chosen before preparation.
            text: Complete ordinary metadata preview.
            parts: Ordered source content in this original send group.
            group_id: Stable ordinal distinguishing standalone group previews.
            override: Original explicit per-group merge choice, or None for threshold.
            files: Lifetimes of this send's temporary media, or None for retention.

        Returns:
            Actual acknowledged, denied, unavailable or unknown group outcome.
        """
        references = view["sources"]
        plan = parser_delivery_plan(
            parts, presentation_settings, force_merge_override=override
        )
        card_text = "\n\n".join(
            ("转发原文\n" if index else "")
            + f"{post['author']['name']}（{SITE_NAMES.get(post['site'], post['site'])}:{post['author']['user_id'] or '身份未知'}）\n"
            + ((post.get("title") + "\n") if post.get("title") else "")
            + post["text"]
            + "\n"
            + post["url"]
            for index, post in enumerate(posts)
        )
        receipts = []
        deferred = False
        automatic = event.get_extra("_parser_automatic_owner") is self
        credential_fingerprints = dict(view.get("_credential_fingerprints", {}))
        forward_components, preview_images = [], []

        async def allowed(actual, _request):
            if (
                self._settings(actual) != presentation_settings
                or await self._authorized(actual) is None
            ):
                return False
            for site, fingerprint in credential_fingerprints.items():
                route = await self._route(presentation_settings, site)
                if route is None or route[1].credentials.fingerprint != fingerprint:
                    return False
            for reference in references:
                current = await self.sources.read_external_source(
                    actual, "parser", reference["source_id"]
                )
                if (
                    current.get("state") != "available"
                    or current["revision"] != reference["revision"]
                ):
                    return False
            return (
                self._settings(actual) == presentation_settings
                and self.hooks.active
                and not actual.get_extra("agent_stop_requested")
            )

        for identity, position, asset in parts:
            prepared = await self._authorized(event)
            if self._settings(event) != presentation_settings or prepared is None:
                return {
                    "state": "permission_denied",
                    "deliveries": receipts,
                    "sources": references,
                }
            settings = self._settings(event)
            try:
                if asset is None:
                    if plan["force_merge"]:
                        continue
                    card = (
                        await prepare_parser_card(
                            self,
                            event,
                            card_text,
                            references,
                            presentation_settings,
                            files=files,
                        )
                        if plan["preview_card"]
                        else None
                    )
                    segment = (
                        Image.fromFileSystem(str(card.path))
                        if card is not None
                        else Plain(text)
                    )
                elif asset["kind"] == "text":
                    segment = Plain(asset["text"])
                else:
                    ref = next(
                        reference
                        for reference in references
                        if reference["source_id"] == identity
                    )
                    post = next(
                        record
                        for reference, record in zip(view["sources"], posts)
                        if reference["source_id"] == identity
                    )
                    route = await self._route(settings, post["site"])
                    if route is None:
                        return {
                            "state": "permission_denied",
                            "deliveries": receipts,
                            "sources": references,
                        }
                    site, protocol, transport, headers = route
                    credential_fingerprint = protocol.credentials.fingerprint
                    if (
                        post["site"] in credential_fingerprints
                        and credential_fingerprints[post["site"]]
                        != credential_fingerprint
                    ):
                        if post["site"] == "bilibili":
                            raise BilibiliError("bilibili_account_changed")
                        return {
                            "state": "permission_denied",
                            "deliveries": receipts,
                            "sources": references,
                        }
                    credential_fingerprints[post["site"]] = credential_fingerprint
                    headers = dict(headers)
                    if asset["kind"] not in {"bilibili_video", "bilibili_audio"}:
                        cookie = protocol.credentials.header(asset["uri"])
                        if cookie:
                            headers["Cookie"] = cookie
                    attempts = int(settings.get("download_retry_times", 2)) + 1
                    if asset["kind"] == "bilibili_video":
                        owned, derived = await self.bilibili_media.prepare(
                            event, ref, post, settings, route=route, files=files
                        )
                        if derived is not None and derived not in references:
                            references.append(derived)
                        segment = Video.fromFileSystem(str(owned.path))
                    elif asset["kind"] == "bilibili_audio":
                        owned, derived = await self.bilibili_media.prepare(
                            event,
                            ref,
                            post,
                            settings,
                            route=route,
                            audio_only=True,
                            files=files,
                        )
                        if derived is not None and derived not in references:
                            references.append(derived)
                        if settings.get("audio_to_file", True):
                            segment = File(
                                name="BiliBili_audio_"
                                + identity.replace(":", "_")
                                + ".m4a",
                                file=str(owned.path),
                            )
                        else:
                            segment = Record.fromFileSystem(str(owned.path))
                    elif asset["kind"] == "image":
                        media_options = {
                            "namespace": "parser",
                            "timeout": settings.get("download_timeout", 280),
                            "client": transport,
                            "headers": headers,
                            "attempts": attempts,
                            "max_redirects": 3,
                        }
                        if files is None:
                            owned = await self.images.image(
                                event,
                                identity,
                                ref["revision"],
                                position,
                                **media_options,
                            )
                        else:
                            owned = await files.enter_async_context(
                                self.images.temporary_resource(
                                    event,
                                    identity,
                                    ref["revision"],
                                    position,
                                    kind="image",
                                    **media_options,
                                )
                            )
                            await self.images._disk(
                                self.images._read, owned.path, owned.sha256
                            )
                        segment = Image.fromFileSystem(str(owned.path))
                        preview_images.append(owned)
                    else:
                        acquire = (
                            self.images.resource
                            if files is None
                            else self.images.temporary_resource
                        )
                        transfer = acquire(
                            event,
                            identity,
                            ref["revision"],
                            position,
                            kind="video",
                            namespace="parser",
                            timeout=settings.get("download_timeout", 280),
                            max_bytes=self.media_max_bytes(event, settings),
                            client=transport,
                            headers=headers,
                            attempts=attempts,
                            max_redirects=3,
                        )
                        owned = (
                            await transfer
                            if files is None
                            else await files.enter_async_context(transfer)
                        )
                        assembled = await self.hls_media.prepare(
                            event, ref, post, position, settings, owned, files=files
                        )
                        probe_reference, probe_position = ref, position
                        if assembled is not None:
                            owned, derived = assembled
                            if derived is not None and derived not in references:
                                references.append(derived)
                            if derived is not None:
                                probe_reference, probe_position = derived, 0
                        metadata = (
                            await probe_media(owned.path, kind="video")
                            if files is not None
                            else await self.images.probe(
                                event,
                                probe_reference["source_id"],
                                probe_reference["revision"],
                                probe_position,
                                kind="video",
                                namespace="parser",
                                timeout=settings.get("download_timeout", 280),
                            )
                        )
                        duration = metadata["duration_ms"]
                        if (
                            duration is not None
                            and duration
                            > settings.get("source_max_minute", 60) * 60_000
                        ):
                            raise ValueError(
                                "Original parser video exceeds configured duration"
                            )
                        segment = Video.fromFileSystem(str(owned.path))
            except (ValueError, OSError, httpx.HTTPError) as error:
                if await self._authorized(event) is None:
                    return {
                        "state": "permission_denied",
                        "deliveries": receipts,
                        "sources": references,
                    }
                if (
                    automatic
                    and isinstance(error, ResourceSizeError)
                    and asset is not None
                    and asset["kind"] in {"video", "bilibili_video", "bilibili_audio"}
                ):
                    deferred = True
                    continue
                code = media_error_code(error, preview=asset is None)
                logger.warning(
                    "Parser delivery preparation failed (kind=%s, code=%s)",
                    asset["kind"] if asset is not None else "preview",
                    code,
                )
                return {
                    "state": "unavailable",
                    "reason": "media_unavailable",
                    "error_code": code,
                    "retry_allowed": False,
                    "deliveries": receipts,
                    "sources": references,
                }
            if plan["force_merge"]:
                forward_components.append(segment)
                continue
            chain = MessageChain([segment], type="parser")
            request = {
                "trigger": prepared.current_id,
                "url": view["url"],
                "part": identity,
                "position": position,
                "send_group": group_id,
                "destination": self.sources._scope(event),
            }

            result = await self._send_chain(
                event, request, chain, allowed, references=references, files=files
            )
            receipts.append(result)
            if result["state"] != "acknowledged":
                logger.warning(
                    "Parser delivery did not settle as acknowledged (part=%s, state=%s)",
                    identity,
                    result.get("state"),
                )
                return {
                    "state": result["state"],
                    "deliveries": receipts,
                    "sources": references,
                }
        if plan["force_merge"]:
            prepared = await self._authorized(event)
            if self._settings(event) != presentation_settings or prepared is None:
                return {
                    "state": "permission_denied",
                    "deliveries": receipts,
                    "sources": references,
                }
            card = await prepare_parser_card(
                self,
                event,
                card_text,
                references,
                presentation_settings,
                pictures=preview_images,
                files=files,
            )
            forward_components.insert(
                0,
                Image.fromFileSystem(str(card.path))
                if card is not None
                else Plain(card_text),
            )
            chain = MessageChain(
                [
                    Nodes(
                        [
                            Node(
                                uin=event.get_self_id(),
                                name="解析器",
                                content=[segment],
                            )
                            for segment in forward_components
                        ]
                    )
                ],
                type="parser",
            )
            result = await self._send_chain(
                event,
                {
                    "trigger": prepared.current_id,
                    "url": view["url"],
                    "part": "forward",
                    "send_group": group_id,
                    "destination": self.sources._scope(event),
                },
                chain,
                allowed,
                references=references,
                files=files,
            )
            if result["state"] != "acknowledged":
                logger.warning(
                    "Parser forward delivery did not settle as acknowledged (state=%s)",
                    result.get("state"),
                )
            return {
                "state": result["state"],
                "deliveries": [result],
                "sources": references,
            }
        return {
            "state": "acknowledged",
            "deliveries": receipts,
            "sources": references,
            **({"download_deferred": True} if deferred else {}),
        }

    async def _failure_notice(
        self,
        event,
        url,
        *,
        partial_rejection=False,
        deferred=False,
        reason=None,
        error_code=None,
    ):
        """Honor the retained failure-tip setting without another model request.

        Args:
            event: Source-bound automatic parser event, never an arbitrary target.
            url: Original private source locator used only for an intent hash.
            partial_rejection: QQ explicitly rejected a send after accepting an earlier part.
            deferred: Media exceeded the automatic download budget.
            reason: Program-owned stage for a terminal failure.
            error_code: Safe failure category, without upstream response data.

        Returns:
            Actual notice receipt, or None when current settings or access deny it.
            The notice does not change the parse or delivery outcome.
        """
        settings = self._settings(event)
        if settings is None or (
            not deferred and settings.get("show_download_fail_tip", True) is not True
        ):
            return None
        manual_can_download_larger = (
            self.media_max_bytes(event, settings)
            < max(1, int(settings.get("source_max_size", 300))) * 1024 * 1024
        )
        prepared = await self._authorized(event)
        if prepared is None:
            return None

        async def allowed(actual, _request):
            current = await self._authorized(actual)
            settings = self._settings(actual)
            return (
                current is not None
                and settings is not None
                and (deferred or settings.get("show_download_fail_tip", True) is True)
            )

        request = {
            "notice": "parser_download_deferred"
            if deferred
            else "parser_partial_rejection"
            if partial_rejection
            else "parser_unavailable",
            "trigger": prepared.current_id,
            "source_key": hashlib.sha256(url.encode()).hexdigest(),
            "destination": self.sources._scope(event),
        }
        return await self._send_chain(
            event,
            request,
            MessageChain(
                [
                    Plain(
                        "这条链接已解析，但 QQ拒绝接收后续内容。"
                        if partial_rejection
                        else (
                            "媒体超过自动下载上限。要下载请发送：下载链接 原链接"
                            if manual_can_download_larger
                            else "可用画质都无法在下载上限内发送，已保留预览。"
                        )
                        if deferred
                        else failure_message(reason, error_code)
                    )
                ],
                type="parser_notice",
            ),
            allowed,
            namespace="parser_notice",
            delivery_kind="parser_notice",
            origin_refs=[
                {"message_id": source.message_id, "revision": source.revision}
                for source in prepared.sources
            ],
        )

    async def _send_chain(
        self,
        event,
        request,
        chain,
        allowed,
        *,
        references=(),
        namespace="parser_delivery",
        delivery_kind="parser",
        origin_refs=(),
        files=None,
    ):
        """Share original-protocol delivery and exact receipts for parser output.

        Args:
            event: Actual prepared destination with original platform send guards.
            request: Stable private business identity, never a model tool-call ID.
            chain: Complete native message components to submit once.
            allowed: Fresh capability/source policy checked around the action.
            references: Exact external dependencies of actual parsed content.
            namespace: Program-selected delivery or technical-notice family.
            delivery_kind: Source purpose, distinct from a successful parse.
            origin_refs: Actual original inputs of a technical execution notice.

        Returns:
            The existing durable action receipt; an unknown send is never replayed.
        """

        async def perform():
            refused_reason = None

            async def before_send():
                nonlocal refused_reason
                guard = event.get_extra("_platform_send_guard")
                if callable(guard):
                    try:
                        await guard()
                    except PlatformSendBlocked:
                        refused_reason = "platform_send_blocked"
                        raise
                if not await allowed(event, request):
                    refused_reason = "permission_changed"
                    raise PermissionError("Parser delivery authority changed")

            wires = []
            try:
                await AiocqhttpMessageEvent.send_message(
                    bot=event.bot,
                    message_chain=chain,
                    event=Event({"self_id": event.get_self_id()}),
                    is_group=bool(event.get_group_id()),
                    session_id=str(event.get_group_id() or event.get_sender_id()),
                    receipt_callback=lambda receipt, components: wires.append(
                        (receipt, components)
                    ),
                    before_send=before_send,
                )
            except (PermissionError, PlatformSendBlocked):
                if refused_reason is None:
                    raise
            except ActionFailed as exc:
                retcode = (
                    exc.result.get("retcode")
                    if isinstance(exc.result, dict)
                    else None
                )
                return {
                    "state": "rejected",
                    "retcode": retcode if type(retcode) is int else None,
                }
            ids = []
            for receipt, components in wires:
                message_id = (
                    receipt.get("message_id") if isinstance(receipt, dict) else None
                )
                if message_id in (None, "", "0", 0) or isinstance(message_id, bool):
                    return {"state": "unknown", "retry_allowed": False}
                ev_persona = event.get_extra("_trace_persona_id")
                observation = self.sources.freeze_delivery(
                    self.sources._scope(event),
                    str(message_id),
                    components,
                    delivery_kind=delivery_kind,
                    origin_refs=origin_refs,
                    external_refs=references,
                    persona_id=(
                        ev_persona.strip()
                        if isinstance(ev_persona, str) and ev_persona.strip()
                        else None
                    ),
                )
                await self.sources.record(observation)
                ids.append(str(message_id))
            if refused_reason is not None:
                return {
                    "state": "unknown" if ids else "not_submitted",
                    "reason": refused_reason,
                    "message_ids": ids,
                    "retry_allowed": False,
                }
            return (
                {
                    "state": "acknowledged",
                    "protocol_accepted": True,
                    "message_ids": ids,
                    "recipient_delivery_confirmed": False,
                }
                if ids
                else {"state": "unknown", "retry_allowed": False}
            )

        owner = None

        def retain_send_task(task):
            nonlocal owner
            owner = task

        try:
            return await self.actions.run(
                event,
                event.get_extra("_companion_prepared"),
                namespace,
                request,
                perform,
                authorize=allowed,
                register_task=retain_send_task if files is not None else None,
            )
        except asyncio.CancelledError:
            if owner is not None:
                await asyncio.gather(asyncio.shield(owner), return_exceptions=True)
            raise

    async def close(self):
        """Revoke and drain owned reads/tasks, preserving shared media and actions."""
        if self._closing is None:
            self._active, self._closed = False, True
            self._debounce.clear()
            if getattr(self.context, "companion_parser", None) is self:
                self.context.companion_parser = None
            if self.sources.external_source_policies.get("parser") is self._policy:
                self.sources.external_source_policies.pop("parser")

            async def shutdown():
                try:
                    active = tuple(self._background)
                    for task in active:
                        task.cancel()
                    await asyncio.gather(*active, return_exceptions=True)
                    await self.jobs.close()
                    await self.bilibili_media.close()
                    await self.hls_media.close()
                    await self.reads.close()
                finally:
                    for client in self._clients.values():
                        try:
                            await self.images.release_client(client)
                        finally:
                            await client.aclose()

            self._closing = asyncio.create_task(shutdown())
        try:
            await asyncio.shield(self._closing)
        except asyncio.CancelledError:
            await asyncio.shield(self._closing)
            raise
