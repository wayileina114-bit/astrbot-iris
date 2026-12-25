"""Deliver owned Pixiv media through native platform transport with exact evidence."""

import asyncio
import base64
import hashlib
import re

from aiocqhttp.exceptions import ActionFailed

from astrbot.core import logger
from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform_state import PlatformSendBlocked

_INLINE_RETRY_MARKERS = (
    "enoent",
    "no such file",
    "file://",
    "cannot read",
    "failed to read",
    "read file",
)


def _inline_image(resource):
    """Read and digest-verify an owned image resource as a base64 OneBot URI."""
    raw = resource.path.read_bytes()
    if len(raw) != resource.size or hashlib.sha256(raw).hexdigest() != resource.sha256:
        raise ValueError("Pixiv media digest mismatch")
    return "base64://" + base64.b64encode(raw).decode("ascii")


async def deliver_pixiv(service, event, prepared, items, *, authorize):
    """Submit prepared Pixiv items once and return honest delivery evidence.

    Args:
        service: Existing host-owned Pixiv capability and resource authority.
        event: Original host event carrying destination and send guards.
        prepared: Immutable prepared input owning origin source references.
        items: Ordered prepared artwork entries with owned resources and citations.
        authorize: Async callable verifying live permission before submission.

    Returns:
        Distinct confirmed/accepted/timed_out/not_submitted/unknown evidence.
    """
    if not items:
        return {"state": "not_submitted", "delivery_status": "not_submitted"}
    submitted = False
    action = "deliver_pixiv"
    try:
        guard = event.get_extra("_platform_send_guard")
        if callable(guard):
            try:
                await guard()
            except PlatformSendBlocked:
                return {
                    "state": "not_submitted",
                    "delivery_status": "not_submitted",
                    "reason": "platform_send_blocked",
                }
        if not await authorize():
            return {
                "state": "not_submitted",
                "delivery_status": "not_submitted",
                "reason": "permission_changed",
            }
        refs = []
        for item in items:
            resource = item["resource"]
            await service.images._disk(
                service.images._resource_info,
                resource.path,
                resource.sha256,
            )
            citation = item.get("citation")
            if citation is not None:
                refs.append(
                    {
                        "namespace": citation.namespace,
                        "source_id": citation.source_id,
                        "revision": citation.revision,
                    }
                )
        platform_name = (
            event.get_platform_name() if hasattr(event, "get_platform_name") else ""
        )
        bot = getattr(event, "bot", None)
        if platform_name != "aiocqhttp" or bot is None:
            for item in items:
                if callable(guard):
                    await guard()
                if not await authorize():
                    return {
                        "state": "unknown" if submitted else "not_submitted",
                        "delivery_status": "unknown" if submitted else "not_submitted",
                        "reason": "permission_changed",
                    }
                chain = MessageChain(
                    [
                        Plain(f"{item['title']}\nID: {item['id']}"),
                        Image.fromFileSystem(str(item["resource"].path)),
                    ]
                )
                submitted = True
                await event.send(chain)
            return {"state": "acknowledged", "delivery_status": "accepted"}

        target = str(event.get_group_id() or event.get_sender_id())
        if not target.isdigit():
            return {
                "state": "not_submitted",
                "delivery_status": "not_submitted",
            }
        forward = len(items) > 1 or len(items) > max(
            0,
            min(
                int(
                    service.configuration.get(
                        "pixiv_source", service.configuration
                    ).get("forward_threshold", 1)
                ),
                20,
            ),
        )
        encoded = False
        while True:
            contents = []
            for item in items:
                resource = item["resource"]
                uri = resource.path.resolve().as_uri()
                if encoded:
                    uri = await service.images._disk(_inline_image, resource)
                contents.append(
                    [
                        {
                            "type": "text",
                            "data": {"text": f"{item['title']}\nID: {item['id']}"},
                        },
                        {"type": "image", "data": {"file": uri}},
                    ]
                )
            wire = contents[0]
            if forward:
                wire = [
                    {
                        "type": "node",
                        "data": {
                            "uin": str(event.get_self_id()),
                            "name": "图片",
                            "content": content,
                        },
                    }
                    for content in contents
                ]
            is_group = bool(event.get_group_id())
            if forward:
                action = (
                    "send_group_forward_msg" if is_group else "send_private_forward_msg"
                )
                params = (
                    {"group_id": int(target), "messages": wire}
                    if is_group
                    else {"user_id": int(target), "messages": wire}
                )
            else:
                action = "send_group_msg" if is_group else "send_private_msg"
                params = (
                    {"group_id": int(target), "message": wire}
                    if is_group
                    else {"user_id": int(target), "message": wire}
                )
            if callable(guard):
                await guard()
            if not await authorize():
                return {
                    "state": "unknown" if submitted else "not_submitted",
                    "delivery_status": "unknown" if submitted else "not_submitted",
                    "reason": "permission_changed",
                }
            try:
                submitted = True
                receipt = await bot.call_action(action, **params)
            except ActionFailed as exc:
                info = getattr(exc, "info", None)
                if not isinstance(info, dict):
                    info = getattr(exc, "result", None)
                info = info if isinstance(info, dict) else {}
                diagnostic = " ".join(
                    str(part)
                    for part in (
                        info.get("wording"),
                        info.get("msg"),
                        info.get("message"),
                        str(exc),
                    )
                    if part
                )
                # Retry inline base64 only when the protocol returned a local
                # file-read diagnostic: the submit may have succeeded.
                safe_diagnostic = re.sub(
                    r"(?:file://[^\s'\"]+|base64://[A-Za-z0-9+/=]+|[A-Za-z]:\\[^\s'\"]+)",
                    "<redacted>",
                    diagnostic,
                )
                safe_diagnostic = re.sub(r"\s+", " ", safe_diagnostic).strip()[:240]
                can_retry_inline = not encoded and (
                    "转发消息失败，生成节点为空" in safe_diagnostic
                    or any(
                        marker in safe_diagnostic.casefold()
                        for marker in _INLINE_RETRY_MARKERS
                    )
                )
                if can_retry_inline:
                    encoded = True
                    continue
                retcode = info.get("retcode")
                logger.warning(
                    "Pixiv OneBot %s failed (ActionFailed, retcode=%s, reason=%s, inline=%s)",
                    action,
                    retcode if type(retcode) is int else "unknown",
                    safe_diagnostic or "unknown",
                    encoded,
                )
                return {
                    "state": "unknown",
                    "delivery_status": "unknown",
                    "retcode": retcode if type(retcode) is int else None,
                }
            message_id = (
                receipt.get("message_id") if isinstance(receipt, dict) else None
            )
            valid_id = (
                message_id not in (None, "", "0", 0)
                and not isinstance(message_id, bool)
            )
            source_state = "unrecorded"
            if valid_id:
                components = [
                    {
                        "type": "pixiv",
                        "data": {
                            "id": str(item["id"]),
                            "title": item["title"],
                            "sha256": item["resource"].sha256,
                        },
                    }
                    for item in items
                ]
                try:
                    ev_persona = event.get_extra("_trace_persona_id")
                    observed = service.sources.freeze_delivery(
                        service.sources._scope(event),
                        str(message_id),
                        components,
                        delivery_kind="pixiv",
                        origin_refs=[
                            {
                                "message_id": source.message_id,
                                "revision": source.revision,
                            }
                            for source in prepared.sources
                        ],
                        external_refs=refs,
                        persona_id=(
                            ev_persona.strip()
                            if isinstance(ev_persona, str) and ev_persona.strip()
                            else None
                        ),
                    )
                    await service.sources.record(observed)
                    source_state = "recorded"
                except (Exception, asyncio.CancelledError):
                    source_state = "unavailable"
            return {
                "state": "acknowledged",
                "delivery_status": "confirmed" if valid_id else "accepted",
                "message_id": str(message_id) if valid_id else None,
                "protocol_accepted": True,
                "source_state": source_state,
            }
    except TimeoutError:
        logger.warning("Pixiv OneBot %s timed out (submitted=%s)", action, submitted)
        return {
            "state": "unknown" if submitted else "not_submitted",
            "delivery_status": "timed_out" if submitted else "not_submitted",
        }
    except (PlatformSendBlocked, PermissionError) as exc:
        logger.warning(
            "Pixiv OneBot %s blocked (%s, submitted=%s)",
            action,
            type(exc).__name__,
            submitted,
        )
        return {
            "state": "unknown" if submitted else "not_submitted",
            "delivery_status": "unknown" if submitted else "not_submitted",
        }
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "Pixiv OneBot %s failed (%s, submitted=%s)",
            action,
            type(exc).__name__,
            submitted,
        )
        return {
            "state": "unknown" if submitted else "not_submitted",
            "delivery_status": "unknown" if submitted else "not_submitted",
        }
