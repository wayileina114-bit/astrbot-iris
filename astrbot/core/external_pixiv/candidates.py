"""Internal candidate acquisition borrowed from the active Pixiv host owner."""

import asyncio
import copy
import hashlib
import json
import re
from collections.abc import Mapping
from functools import partial
from urllib.parse import urlsplit

from astrbot import logger

from .content import artwork_record
from .lolicon import LoliconProtocol
from .policy import permits_artwork, window_policy
from .protocol import PixivCredentials, PixivError, PixivProtocol


class _NoCandidates(Exception):
    def __init__(self, result):
        self.result = result


def source_record(candidate):
    """Project actual candidate metadata into a source record without publishing.

    Args:
        candidate: An admitted candidate returned by the acquisition owner.

    Returns:
        A detached source record containing actual image pages or labeled references.

    Raises:
        PixivError: Required identity or image reference is absent.
    """
    if not isinstance(candidate, dict):
        raise PixivError("pixiv_candidate_invalid")
    if candidate.get("_source") != "lolicon":
        return artwork_record(candidate, allow_reference=True)
    pid, page, user = candidate.get("pid"), candidate.get("page"), candidate.get("user")
    if (
        not isinstance(pid, str)
        or re.fullmatch(r"[0-9]+", pid) is None
        or int(pid) <= 0
        or type(page) is not int
        or page < 0
        or candidate.get("id") != f"{pid}:{page}"
        or not isinstance(user, dict)
        or not isinstance(user.get("id"), str)
        or re.fullmatch(r"[0-9]+", user["id"]) is None
        or int(user["id"]) <= 0
        or not isinstance(user.get("name"), str)
    ):
        raise PixivError("lolicon_source_identity_missing")
    single = candidate.get("meta_single_page")
    uri = single.get("original_image_url") if isinstance(single, dict) else None
    quality = None
    if not uri:
        urls = candidate.get("image_urls")
        if isinstance(urls, dict):
            for quality in ("large", "medium"):
                uri = urls.get(quality)
                if uri:
                    break
    try:
        parsed = urlsplit(uri) if isinstance(uri, str) else None
        valid = (
            parsed
            and parsed.scheme in {"http", "https"}
            and parsed.hostname
            and not parsed.username
            and not parsed.password
        )
    except ValueError:
        valid = False
    if not valid:
        raise PixivError("lolicon_image_reference_invalid")
    asset = {"kind": "image", "uri": uri, "page": page}
    if quality:
        asset.update(quality=quality, understanding="reference_not_original")
    record = {
        "source_id": f"lolicon:{pid}:{page}",
        "repost_id": None,
        "payload": {
            "source_kind": "parsed_post",
            "site": "pixiv",
            "url": f"https://www.pixiv.net/artworks/{pid}",
            "author": {
                "platform": "pixiv",
                "user_id": user["id"],
                "name": user["name"],
            },
            "title": candidate.get("title") or "",
            "text": "",
            "occurred_at": None,
            "assets": [asset],
            "original": copy.deepcopy(candidate),
        },
    }
    if quality:
        record["payload"]["original_complete"] = False
    return record


class PixivCandidates:
    """Acquire metadata only; publication and delivery remain host-owned."""

    def __init__(self, service):
        self.service = service

    async def acquire(
        self,
        event,
        tag="",
        *,
        count=20,
        offset=0,
        aspect_ratio="",
        batch_id=0,
        skip_source=None,
    ):
        """Read one source page, applying live configured rules before return.

        Args:
            event: Actual authorized event.
            tag: Optional original search keyword.
            count: Lolicon count, clamped to 1 through 20.
            offset: Existing caller-managed Pixiv page offset.
            aspect_ratio: Optional Lolicon aspect-ratio expression.
            batch_id: Trusted nonnegative batch identity, shared by its waiters.
            skip_source: Source whose candidates failed local media preparation.

        Returns:
            Internal state, source key, raw count and ordered candidate metadata.
            This does not publish a source or authorize later delivery.

        Raises:
            ValueError: Invalid arguments.
        """
        if (
            not isinstance(tag, str)
            or type(count) is not int
            or type(offset) is not int
            or offset < 0
            or skip_source not in (None, "pixiv", "lolicon")
            or not isinstance(aspect_ratio, str)
            or type(batch_id) is not int
            or batch_id < 0
        ):
            raise ValueError("Invalid candidate request")
        service = self.service
        try:
            config = json.dumps(
                dict(service.configuration),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            parsed = json.loads(config)
            source, runtime = (
                parsed.get("pixiv_source", parsed),
                parsed.get("runtime", parsed),
            )
            content = parsed.get("content_dedupe", parsed)
            if not all(isinstance(x, dict) for x in (source, runtime, content)):
                raise ValueError("Invalid Pixiv configuration")
            policy = window_policy(parsed, event)
            global_rules = None
            if policy is not None and policy["builtin"]:
                try:
                    row = await service.sources.database.get_preference(
                        "global", "global", "companion_pixiv_safety"
                    )
                except Exception:
                    return {
                        "state": "unavailable",
                        "reason": "pixiv_policy_unavailable",
                    }
                global_rules = (
                    row.value.get("val")
                    if row is not None and isinstance(row.value, Mapping)
                    else None
                )
            if permits_artwork(policy, None, global_rules) is None:
                return {"state": "unavailable", "reason": "pixiv_policy_unavailable"}
            if not await service._authorize(event):
                return {"state": "permission_denied"}
            domain, sender = service.companion.domain(event), event.get_sender_id()
            persona = event.get_extra("_trace_persona_id")
            origin = str(event.message_obj.message_id or "")
            source_snapshot = copy.deepcopy(await service.sources.read(event, origin))
            rules = json.dumps(
                global_rules, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )

            async def permitted():
                if not await service._authorize(event):
                    return False
                if (
                    service.companion.domain(event) != domain
                    or event.get_sender_id() != sender
                    or str(event.message_obj.message_id or "") != origin
                    or json.dumps(
                        dict(service.configuration),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    != config
                ):
                    return False
                if await service.sources.read(event, origin) != source_snapshot:
                    return False
                if policy["builtin"]:
                    try:
                        current = await service.sources.database.get_preference(
                            "global", "global", "companion_pixiv_safety"
                        )
                    except Exception:
                        return False
                    current = (
                        current.value.get("val")
                        if current is not None and isinstance(current.value, Mapping)
                        else None
                    )
                    if (
                        json.dumps(
                            current,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        != rules
                    ):
                        return False
                return (
                    await service._authorize(event)
                    and service._live(
                        event, {"persona_id": persona, "granted_by": sender}
                    )
                    and service.companion.domain(event) == domain
                    and event.get_sender_id() == sender
                    and str(event.message_obj.message_id or "") == origin
                    and event.get_extra("_trace_persona_id") == persona
                    and json.dumps(
                        dict(service.configuration),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    == config
                )

            if not permits_artwork(policy, {"title": tag}, global_rules):
                if not await permitted():
                    return {"state": "permission_denied"}
                return {
                    "state": "filtered",
                    "reason": "query_filtered",
                    "candidates": [],
                    "raw_count": 0,
                }
            timeout = runtime.get("request_timeout", 30.0)
            exclude_ai = source.get("lolicon_exclude_ai", True)
            preferred = source.get("preferred_image_source", "Lolicon")
            preferred = preferred.lower() if isinstance(preferred, str) else "lolicon"
            order = (
                ("pixiv", "lolicon") if preferred == "pixiv" else ("lolicon", "pixiv")
            )
            token = source.get("pixiv_refresh_token", "")
            key = (
                "candidates",
                origin,
                sender,
                event.get_extra("_trace_persona_id"),
                tag,
                count,
                offset,
                aspect_ratio,
                batch_id,
                skip_source,
                hashlib.sha256(config.encode()).hexdigest(),
                hashlib.sha256(rules.encode()).hexdigest(),
                hashlib.sha256(
                    json.dumps(
                        source_snapshot,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
            )

            async def fetch():
                failed = False
                cursor = {}
                for name in order:
                    if name == skip_source:
                        continue
                    if not await permitted():
                        raise PermissionError
                    if name == "pixiv" and (
                        not isinstance(token, str) or not token.strip()
                    ):
                        continue
                    try:
                        if name == "lolicon":
                            raw = await LoliconProtocol(
                                service.client, timeout=timeout, exclude_ai=exclude_ai
                            ).fetch(
                                tag=tag,
                                count=count,
                                aspect_ratio=aspect_ratio,
                                r18=0 if policy["general"] else 2,
                            )
                        else:
                            credentials = PixivCredentials(refresh_token=token)
                            binding = hashlib.sha256(
                                json.dumps(
                                    [token, timeout], separators=(",", ":")
                                ).encode()
                            ).hexdigest()
                            protocol = service._protocols.get(binding)
                            if protocol is None:
                                protocol = PixivProtocol(
                                    service.client,
                                    credentials=credentials,
                                    timeout=timeout,
                                )
                                service._protocols = {binding: protocol}
                            read_page = (
                                partial(protocol.search, tag)
                                if tag.strip()
                                else protocol.recommended
                            )
                            async with asyncio.timeout(timeout):
                                raw = await read_page(offset=offset)
                                if not raw and offset:
                                    cursor["pixiv_cursor_exhausted"] = True
                                    raw = await read_page(offset=0)
                    except (ValueError, TimeoutError) as exc:
                        failed = True
                        reason = (
                            str(exc)
                            if isinstance(exc, PixivError)
                            else "request_timeout"
                            if isinstance(exc, TimeoutError)
                            else "invalid_source_configuration"
                        )
                        logger.warning(
                            "Pixiv candidate source %s failed (%s)", name, reason
                        )
                        continue
                    if not raw:
                        continue
                    if not await permitted():
                        raise PermissionError
                    source_key = (
                        "pixiv:recommended"
                        if name == "pixiv" and not tag.strip()
                        else f"{name}:search:{tag.strip().casefold()}"
                        if tag.strip()
                        else f"{name}:random"
                    )
                    accepted = [
                        item
                        for item in raw
                        if (
                            not content.get("filter_manga", True)
                            or item.get("type") != "manga"
                        )
                        and permits_artwork(policy, item, global_rules)
                    ]
                    return json.dumps(
                        {
                            "state": "available" if accepted else "filtered",
                            "source_key": source_key,
                            "raw_count": len(raw),
                            "candidates": accepted,
                            **cursor,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                if failed:
                    raise _NoCandidates(
                        {
                            "state": "unavailable",
                            "reason": "pixiv_sources_unavailable",
                            **cursor,
                        }
                    )
                raise _NoCandidates(
                    {"state": "empty", "raw_count": 0, "candidates": [], **cursor}
                )

            try:
                async with service.reads.scope(domain):
                    value = await service.reads.read(domain, key, fetch)
            except _NoCandidates as exc:
                if not await permitted():
                    return {"state": "permission_denied"}
                return exc.result.copy()
            if not await permitted():
                return {"state": "permission_denied"}
            return json.loads(value)
        except PermissionError:
            return {"state": "permission_denied"}
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            logger.warning(
                "Pixiv candidate lookup unavailable (%s)", type(exc).__name__
            )
            return {"state": "unavailable", "reason": "pixiv_candidate_unavailable"}
