"""Explicit QQ-space effects under shared host action and source ownership."""

import asyncio
import hashlib
import json
import re
import time

from sqlalchemy import func, select

from astrbot.core import logger
from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.db.po import ExternalActionJob

from .generation import HostQzoneDrafts, private_publication_records
from .participation import HostQzoneParticipation
from .qzone_content import normalize_post
from .qzone_protocol import DETAIL_COMMENT_PAGE_SIZE, QzoneError, QzoneProtocol
from .selection import comment_selection, post_selection
from .self_review import (
    SelfReviewRequest,
    read_bounded_image,
    review_qzone_post,
    validate_qzone_media_ref,
)
from .video_publish import QzoneVideoPublication

_TARGET_PROPERTIES = {
    "source_id": {"type": "string", "minLength": 1},
    "expected_revision": {"type": "string", "minLength": 1},
}
_NATURAL_TARGET_PROPERTIES = {
    "target_uin": {"type": "integer", "minimum": 0},
    "hostuin": {"type": "integer", "minimum": 0},
    "selector": {"type": "string"},
    "fid": {"type": "string"},
    "appid": {"type": "integer", "const": 311},
    "latest": {"type": "boolean"},
    "index": {"type": "integer", "minimum": 0},
}
_MEDIA_REFERENCE = {
    "type": "object",
    "properties": {
        "namespace": {"type": "string", "enum": ["platform", "qzone", "drawing"]},
        "source_id": {"type": "string", "minLength": 1},
        "revision": {"type": "string", "minLength": 1},
        "position": {"type": "integer", "minimum": 0},
        "kind": {"type": "string", "enum": ["image", "video"]},
    },
    "required": ["namespace", "source_id", "revision", "position"],
    "additionalProperties": False,
}
_EXISTING_IMAGE_SELECTORS = (
    {
        "type": "object",
        "properties": {
            key: {"type": "string", "minLength": 1, "maxLength": 128},
            "position": {"type": "integer", "minimum": 0},
        },
        "required": [key],
        "additionalProperties": False,
    }
    for key in ("drawing_job_id", "message_id")
)
QZONE_ACTION_TOOL_DEFINITIONS = (
    {
        "name": "qzone_delete_comment",
        "handler": "delete_qzone_comment",
        "description": "Admin: delete bot/post-owned QZone comment/reply via source_id+expected_revision or target_uin/hostuin+selector/fid (comment_selector: 'latest'/ordinal/unique text; reply_id needs comment_id).",
        "parameters": {
            "type": "object",
            "properties": {
                **_TARGET_PROPERTIES,
                **{
                    key: value
                    for key, value in _NATURAL_TARGET_PROPERTIES.items()
                    if key not in {"latest", "index"}
                },
                "comment_selector": {"type": "string"},
                "comment_id": {"type": "string"},
                "reply_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "qzone_publish_post",
        "handler": "publish_qzone_post",
        "description": "Admin: publish exact QZone text with images or 1 kind=video (needs H5 auth). Reuse drawings via images[].reference/drawing_list_recent/[{drawing_job_id}]; chat images via [{message_id:'current'|'quoted'|<id>}]+position. Report missing media; check unknowns via qzone_action_status.",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "sync_weibo": {"type": "boolean"},
                "media": {
                    "type": "array",
                    "maxItems": 9,
                    "items": {"anyOf": [_MEDIA_REFERENCE, *_EXISTING_IMAGE_SELECTORS]},
                },
            },
            "required": ["content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "qzone_comment_post",
        "handler": "comment_qzone_post",
        "description": "Admin: comment on primary QZone post via source_id+expected_revision or target_uin/hostuin+latest/index/selector/fid; empty+auto_generate=true drafts once; like_after_comment likes post-ACK.",
        "parameters": {
            "type": "object",
            "properties": {
                **_TARGET_PROPERTIES,
                **_NATURAL_TARGET_PROPERTIES,
                "content": {"type": "string"},
                "auto_generate": {"type": "boolean"},
                "like_after_comment": {"type": "boolean"},
                "private": {"type": "boolean"},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "qzone_delete_post",
        "handler": "delete_qzone_post",
        "description": "Admin: delete bot's QZone post via latest=true, fid, selector, or source_id+expected_revision.",
        "parameters": {
            "type": "object",
            "properties": {**_TARGET_PROPERTIES, **_NATURAL_TARGET_PROPERTIES},
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "qzone_like_post",
        "handler": "like_qzone_post",
        "description": "Admin: like/unlike (unlike=true) primary QZone posts via source_id+expected_revision or target_uin/hostuin+latest/index/selector/fid; don't retry unknowns.",
        "parameters": {
            "type": "object",
            "properties": {
                **_TARGET_PROPERTIES,
                **_NATURAL_TARGET_PROPERTIES,
                "unlike": {"type": "boolean"},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "qzone_action_status",
        "handler": "qzone_action_status",
        "description": "Admin: read local QZone action receipt for job_id.",
        "parameters": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "minLength": 1}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
)


class HostQzoneActions:
    """Use the existing account client, source policy and common durable effects."""

    def __init__(self, service):
        self.service = service
        self.actions = service.context.companion_actions
        if (
            not isinstance(self.actions, HostActions)
            or self.actions.authority is not service.context.companion
            or self.actions._closed
            or not service._active
        ):
            raise ValueError("QQ-space actions require the current original host owner")
        self._active = True
        self.drafts = HostQzoneDrafts(self)
        self.participation = HostQzoneParticipation(self)

    async def publish(
        self,
        event,
        prepared,
        *,
        text,
        media=(),
        sync_weibo=False,
        authorize=None,
        intent_key=None,
        fallback_text_only=False,
        review_mode="auto",
        expected_media_digests=None,
        defer_text_fallback=False,
    ):
        """Publish exact supplied text; never drop unprepared media silently.

        Args:
            event: Current original admin event.
            prepared: Current original source grant.
            text: Full supplied publication text, without an extra model call.
            media: Actual source-bound resources; unsupported preparation remains explicit.
            sync_weibo: Current requested cross-post choice.
            authorize: Optional trusted parent-stage permission, never a model field.
            intent_key: Optional actual parent intent identity; not exposed to tools.
            fallback_text_only: Publish only the text when image upload fails before posting.
            review_mode: ``literal`` for admin-approved text, or
                ``programmatic_only`` when the parent already performed Layer 2.

        Returns:
            Actual acknowledged identity, unknown result, denial or media unavailability.
        """
        if isinstance(media, str):
            media = [media]
        if (
            not isinstance(text, str)
            or not isinstance(media, (list, tuple))
            or type(sync_weibo) is not bool
            or type(fallback_text_only) is not bool
            or type(defer_text_fallback) is not bool
            or review_mode not in ("auto", "literal", "programmatic_only")
            or authorize is not None
            and not callable(authorize)
            or intent_key is not None
            and (not isinstance(intent_key, str) or not intent_key)
            or expected_media_digests is not None
            and (
                not isinstance(expected_media_digests, dict)
                or any(
                    not isinstance(k, str)
                    or not isinstance(v, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", v)
                    for k, v in expected_media_digests.items()
                )
            )
            or (not text.strip() and not media)
        ):
            raise ValueError("Invalid QQ-space publication")
        if not await self._allowed(event, {"operation": "publish"}) or (
            authorize is not None and not await authorize()
        ):
            return {"state": "permission_denied"}
        if len(media) > 9:
            return {"state": "unavailable", "reason": "source_media_not_prepared"}
        try:
            media = await self._resolve_media(event, prepared, media)
        except ValueError:
            return {"state": "unavailable", "reason": "source_media_not_prepared"}
        if any(not validate_qzone_media_ref(item)[0] for item in media):
            return {
                "state": "unavailable",
                "reason": "source_media_not_prepared",
                "publish_started": False,
                "fallback_eligible": False,
            }
        request = {"operation": "publish", "text": text, "sync_weibo": sync_weibo}
        if intent_key is not None:
            request["parent_intent"] = intent_key
        images, video = [], None
        if media:
            request["media"] = [
                {
                    key: value
                    for key, value in item.items()
                    if key != "kind" or value != "image"
                }
                for item in media
            ]
            wants_video = any(item.get("kind") == "video" for item in request["media"])
            if wants_video and (
                len(media) != 1
                or self.service.configuration.get("native_video_publish", True)
                is not True
            ):
                return {
                    "state": "not_submitted",
                    "reason": "qzone_video_configuration_or_media_unavailable",
                }
            if not await self._allowed(event, request):
                return {"state": "permission_denied"}
            try:
                if wants_video:
                    item = request["media"][0]
                    video = await self.service.images.resource(
                        event,
                        item["source_id"],
                        item["revision"],
                        item["position"],
                        kind="video",
                        namespace=item["namespace"],
                    )
                else:
                    images = [
                        await self.service.images.image(
                            event,
                            item["source_id"],
                            item["revision"],
                            item["position"],
                            namespace=item["namespace"],
                        )
                        for item in request["media"]
                    ]
            except (ValueError, OSError):
                return {
                    "state": "unavailable",
                    "reason": "source_media_not_prepared",
                    "publish_started": False,
                    "fallback_eligible": bool(fallback_text_only and not wants_video),
                }
            if not wants_video and expected_media_digests is not None:
                for item, loaded in zip(request["media"], images, strict=True):
                    canonical_ref = json.dumps(item, ensure_ascii=False, sort_keys=True)
                    expected_digest = expected_media_digests.get(canonical_ref)
                    actual_digest = getattr(loaded, "sha256", None)
                    if (
                        expected_digest is not None
                        and actual_digest != expected_digest
                    ):
                        return {
                            "state": "not_submitted",
                            "reason": "media_integrity_changed",
                            "publish_started": False,
                            "fallback_eligible": False,
                            "retry_allowed": False,
                        }
        digests_for_submit = (
            dict(expected_media_digests)
            if expected_media_digests is not None
            else {}
        )
        if review_mode != "literal":
            refs = tuple(
                json.dumps(item, ensure_ascii=False, sort_keys=True) for item in media
            )
            image_refs = tuple(
                ref for ref, item in zip(refs, media, strict=True)
                if item.get("kind", "image") == "image"
            )
            review_media: list[tuple[str, bytes, str]] = []
            for ref, item in zip(image_refs, images, strict=True):
                if isinstance(item, bytes):
                    from astrbot.core.utils.source_image import inspect_image

                    try:
                        mime_type, _dims = inspect_image(item)
                    except ValueError:
                        return {
                            "state": "unavailable",
                            "reason": "source_media_not_prepared",
                            "publish_started": False,
                            "fallback_eligible": bool(fallback_text_only),
                        }
                    raw_bytes = item
                    digests_for_submit.setdefault(
                        ref, hashlib.sha256(raw_bytes).hexdigest()
                    )
                else:
                    raw_path = getattr(item, "path", None) or getattr(
                        item, "owned_path", None
                    )
                    if raw_path is None:
                        return {
                            "state": "unavailable",
                            "reason": "source_media_not_prepared",
                            "publish_started": False,
                            "fallback_eligible": bool(fallback_text_only),
                        }
                    expected_digest = digests_for_submit.get(ref) or getattr(
                        item, "sha256", None
                    )
                    if not (
                        isinstance(expected_digest, str)
                        and re.fullmatch(r"[a-f0-9]{64}", expected_digest)
                    ):
                        expected_digest = None
                    try:
                        raw_bytes, actual_sha, mime_type = await asyncio.to_thread(
                            read_bounded_image,
                            raw_path,
                            expected_sha256=expected_digest,
                        )
                    except (ValueError, OSError) as exc:
                        if str(exc) == "media_integrity_changed":
                            return {
                                "state": "not_submitted",
                                "reason": "media_integrity_changed",
                                "publish_started": False,
                                "fallback_eligible": False,
                                "retry_allowed": False,
                            }
                        return {
                            "state": "unavailable",
                            "reason": "source_media_not_prepared",
                            "publish_started": False,
                            "fallback_eligible": bool(fallback_text_only),
                        }
                    digests_for_submit[ref] = actual_sha
                review_media.append((ref, raw_bytes, mime_type))
            image_bytes = tuple(review_media)
            recent = await self.service.list_local_own_posts(event, limit=10)
            private_records = await private_publication_records(self.service.context, event)
            publication = getattr(self.drafts, "publication", None)
            if publication is None:
                automation = getattr(self, "automation", None) or getattr(
                    self.service, "automation", None
                )
                publication = getattr(automation, "publication", None)
            if publication is None:
                return {"state": "not_submitted", "reason": "qzone_review_unavailable"}
            outcome = await review_qzone_post(
                publication,
                event,
                SelfReviewRequest(
                    draft_text=text,
                    media=refs,
                    media_bytes=image_bytes,
                    route="chat_tool",
                    review_mode=review_mode,
                    recent_own_posts=recent,
                    private_overlap_corpus=private_records,
                    timeout_seconds=15,
                ),
            )
            if not outcome.approved:
                logger.warning(
                    "QZone chat post aborted by self-review (reason=%s, issues=%s)",
                    outcome.reason,
                    ",".join(outcome.issues) or "-",
                )
                return {
                    "state": "not_submitted",
                    "reason": outcome.reason,
                    "outcome_kind": outcome.outcome_kind,
                    "publish_started": False,
                }
            request["text"] = outcome.final_text
            if not outcome.final_media:
                media = []
                request.pop("media", None)
                images, video = [], None
                digests_for_submit = {}
            else:
                kept = set(outcome.final_media)
                if not kept <= set(refs):
                    return {
                        "state": "not_submitted",
                        "reason": "media_invalid",
                        "publish_started": False,
                    }
                request["media"] = [
                    item for item, ref in zip(media, refs, strict=True) if ref in kept
                ]
                images = [
                    raw for raw, ref in zip(images, image_refs, strict=True) if ref in kept
                ]
                digests_for_submit = {
                    ref: digest
                    for ref, digest in digests_for_submit.items()
                    if ref in kept
                }
        result = await self._submit(
            event,
            prepared,
            request,
            images=images,
            video=video,
            provider_guard=authorize,
            fallback_text_only=fallback_text_only,
            expected_media_digests=digests_for_submit or None,
        )
        if (
            not defer_text_fallback
            and fallback_text_only
            and review_mode == "auto"
            and request.get("media")
            and result.get("state") == "not_submitted"
            and result.get("publish_started") is False
            and result.get("fallback_eligible") is True
        ):
            # Re-review without media before posting text; never reuse image approval.
            publication = getattr(self.drafts, "publication", None)
            if publication is None:
                automation = getattr(self, "automation", None) or getattr(
                    self.service, "automation", None
                )
                publication = getattr(automation, "publication", None)
            if publication is None or (authorize is not None and not await authorize()):
                return {**result, "reason": "qzone_review_unavailable"}
            text_outcome = await review_qzone_post(
                publication,
                event,
                SelfReviewRequest(
                    draft_text=request["text"],
                    media=(),
                    media_bytes=(),
                    media_was_dropped=True,
                    route="chat_tool",
                    review_mode="auto",
                    recent_own_posts=recent,
                    private_overlap_corpus=private_records,
                    timeout_seconds=15,
                ),
            )
            if not text_outcome.approved:
                return {
                    "state": "not_submitted",
                    "reason": text_outcome.reason,
                    "outcome_kind": text_outcome.outcome_kind,
                    "publish_started": False,
                }
            text_request = {
                key: value
                for key, value in request.items()
                if key != "media"
            }
            text_request["text"] = text_outcome.final_text
            return await self._submit(
                event,
                prepared,
                text_request,
                images=(),
                video=None,
                provider_guard=authorize,
                fallback_text_only=False,
            )
        return result

    async def _resolve_media(self, event, prepared, media):
        """Resolve drawing or chat image selectors to canonical owned references.

        Args:
            event: Original publisher with live administrator/source authority.
            prepared: Exact current triggering input behind current/quoted aliases.
            media: Exact citations or selected existing images.

        Returns:
            Canonical media citations for the normal publish and upload checks.

        Raises:
            ValueError: A selected source or its image position is unavailable.
        """
        resolved = []
        for item in media:
            if isinstance(item, dict) and "drawing_job_id" in item:
                key, namespace = "drawing_job_id", "drawing"
            elif isinstance(item, dict) and "message_id" in item:
                key, namespace = "message_id", "platform"
            else:
                resolved.append(item)
                continue

            identity = item[key]
            position = item.get("position")
            if (
                set(item) - {key, "position"}
                or not isinstance(identity, str)
                or not 0 < len(identity) <= 128
                or "position" in item
                and (type(position) is not int or position < 0)
            ):
                raise ValueError("Invalid existing image selector")

            sources = self.service.sources
            if namespace == "drawing":
                source = await sources.read_external_source(event, namespace, identity)
                payload = source.get("payload", {})
                if (
                    payload.get("source_kind") != "generated_image"
                    or payload.get("creation_job_id") != identity
                ):
                    raise ValueError("Drawing creation source is unavailable")
            else:
                if identity in {"current", "quoted"}:
                    if not isinstance(prepared, PreparedCompanionInput):
                        raise ValueError("Current publication source is unavailable")
                    current_id = str(event.message_obj.message_id or "")
                    trigger = next(
                        (
                            row
                            for row in prepared.sources
                            if row.message_id == current_id
                        ),
                        None,
                    )
                    if trigger is None or prepared.current_id != current_id:
                        raise ValueError("Current publication source is unavailable")
                    current = await sources.read(
                        event, current_id, revision=trigger.revision
                    )
                    if current.get("state") != "available":
                        raise ValueError("Current publication source is unavailable")
                    if identity == "current":
                        identity, source = current_id, current
                    else:
                        quoted = tuple(dict.fromkeys(current.get("reply_to", [])))
                        if len(quoted) != 1:
                            raise ValueError(
                                "Publication requires one unambiguous quote"
                            )
                        identity = quoted[0]
                        source = await sources.read(event, identity)
                else:
                    source = await sources.read(event, identity)
                payload = source

            positions = [
                asset["position"]
                for asset in payload.get("assets", [])
                if str(asset.get("kind", "")).casefold() == "image"
            ]
            if position is None and len(positions) == 1:
                position = positions[0]
            if source.get("state") != "available" or position not in positions:
                raise ValueError("Selected publication image is unavailable")
            resolved.append(
                {
                    "namespace": namespace,
                    "source_id": identity,
                    "revision": source["revision"],
                    "position": position,
                }
            )
        return resolved

    async def comment(
        self,
        event,
        prepared,
        *,
        source_id,
        expected_revision,
        text,
        private=False,
        generation_binding=None,
        provider_guard=None,
    ):
        """Comment on the exact observed post revision using full supplied text.

        Args:
            event: Current original admin event.
            prepared: Current original source grant.
            source_id: Actual external author/post citation.
            expected_revision: Revision actually observed before deciding the comment.
            text: Complete supplied comment.
            private: Explicit private-comment choice.
            generation_binding: Optional program-owned current draft fingerprint.
            provider_guard: Optional trusted check for the in-flight provider owners.

        Returns:
            An actual comment ID and target, or an unresolved/denied technical state.
        """
        if not isinstance(text, str) or not text.strip() or type(private) is not bool:
            raise ValueError("Invalid QQ-space comment")
        return await self._submit(
            event,
            prepared,
            {
                "operation": "comment",
                "source_id": source_id,
                "source_revision": expected_revision,
                "text": text,
                "private": private,
                **(
                    {"generation_binding": generation_binding}
                    if generation_binding is not None
                    else {}
                ),
            },
            provider_guard=provider_guard,
        )

    async def resolve_selection(
        self,
        event,
        *,
        target_uin=0,
        hostuin=0,
        selector="latest",
        fid="",
        appid=311,
        latest=False,
        index=0,
        delete=False,
        detail=False,
    ):
        """Resolve natural action arguments to authorized source revisions.

        Args:
            event: Current source-bound administrator event.
            target_uin: Original target account argument.
            hostuin: Original compatibility account argument.
            selector: Original latest, ordinal, range or post ID selector.
            fid: Original exact post ID argument.
            appid: Original QQ-space application ID.
            latest: Original latest compatibility flag.
            index: Original one-based ordinal compatibility argument.
            delete: Restrict selection to the authenticated bot's own profile.
            detail: Include actual comments for a comment/reply operation.

        Returns:
            Ordered ``(source_id, revision)`` pairs and selection-completion metadata.
            A successful selection freezes for this event, independent of HTTP-cache
            expiry; actual source and effect authorization remain live.

        Raises:
            ValueError: Arguments conflict or the current source cannot be read.
        """
        if (
            type(latest) is not bool
            or type(index) is not int
            or index < 0
            or not isinstance(selector, str)
            or not isinstance(fid, str)
            or type(detail) is not bool
        ):
            raise ValueError("Invalid QQ-space action selector")
        selected = selector
        aliases = []
        if latest:
            aliases.append(post_selection("latest"))
        if index:
            aliases.append(
                post_selection(
                    str(index),
                    max_limit=self.service.configuration.get("max_feed_limit", 100),
                )
            )
        if fid:
            aliases.append(post_selection(fid=fid))
        if selector not in {"", "latest"}:
            aliases.append(
                post_selection(
                    selector,
                    max_limit=self.service.configuration.get("max_feed_limit", 100),
                )
            )
        if aliases and any(item != aliases[0] for item in aliases[1:]):
            raise ValueError("Conflicting QQ-space action selectors")
        if latest:
            selected = "latest"
        elif index:
            selected = str(index)
        target = target_uin
        if delete:
            own = str(event.get_self_id())
            for requested in (target_uin, hostuin):
                if requested not in (0, "", "0", None) and str(requested) != own:
                    raise ValueError("Only the bot's own QQ-space posts can be deleted")
            target = own
        if not self._active or not await self.service._authorize(event):
            raise ValueError("QQ-space action selection is unavailable")
        binding = (
            self,
            self.service.context.companion.domain(event),
            str(event.message_obj.message_id),
            str(target),
            str(hostuin),
            selected,
            fid,
            appid,
            delete,
            detail,
        )
        frozen = event.get_extra("_qzone_action_selections")
        if frozen is None:
            frozen = {}
            event.set_extra("_qzone_action_selections", frozen)
        if binding in frozen:
            targets, metadata = frozen[binding]
            return targets, json.loads(metadata)
        result = await self.service.read_selection(
            event,
            target_uin=target or 0,
            hostuin=hostuin,
            selector=selected,
            fid=fid,
            detail=delete or detail,
            appid=appid,
            prepare_media=False,
            allow_archive=delete,
        )
        if binding in frozen:
            if not await self.service._authorize(event):
                raise ValueError("QQ-space action authorization changed")
            targets, metadata = frozen[binding]
            return targets, json.loads(metadata)
        if not result.content or result.content[0].type != "text":
            raise ValueError("QQ-space action selection is unavailable")
        payload = json.loads(result.content[0].text)
        if not isinstance(payload, dict) or payload.get("state") not in {
            "available",
            "partial",
        }:
            raise ValueError("QQ-space action selection is unavailable")
        primary = payload.get("primary_source_ids")
        posts = payload.get("posts")
        if not isinstance(primary, list) or not isinstance(posts, list):
            raise ValueError("QQ-space primary selection is unavailable")
        by_id = {}
        for post in posts:
            if (
                not isinstance(post, dict)
                or not isinstance(post.get("source_id"), str)
                or not post["source_id"]
                or not isinstance(post.get("revision"), str)
                or not post["revision"]
            ):
                raise ValueError("QQ-space action selection is invalid")
            by_id[post["source_id"]] = post
        targets = []
        for identity in primary:
            post = by_id.get(identity)
            if post is None:
                raise ValueError("QQ-space action source revision is unavailable")
            if delete and str(post.get("author_id", "")) != str(event.get_self_id()):
                raise ValueError("Only the bot's own QQ-space posts can be deleted")
            targets.append((identity, post["revision"]))
        if not targets:
            raise ValueError("QQ-space action selection is empty")
        selection = payload.get("selection")
        frozen[binding] = (
            tuple(targets),
            json.dumps(selection, ensure_ascii=False, separators=(",", ":")),
        )
        return tuple(targets), selection

    async def delete(self, event, prepared, *, source_id, expected_revision):
        """Delete one exact observed bot-owned QQ-space post through the shared owner.

        Args:
            event: Current original admin event.
            prepared: Current original source grant.
            source_id: Actual external post citation.
            expected_revision: Exact observed post revision.

        Returns:
            Actual target and acknowledgment or a denied/unknown state.
        """
        return await self._submit(
            event,
            prepared,
            {
                "operation": "delete",
                "source_id": source_id,
                "source_revision": expected_revision,
            },
        )

    async def delete_comment(
        self,
        event,
        prepared,
        *,
        source_id,
        expected_revision,
        comment_selector="latest",
        comment_id="",
        reply_id="",
    ):
        """Delete one observed actual comment/reply through the shared action owner.

        Args:
            event: Actual source-bound current administrator.
            prepared: Original immutable prepared input.
            source_id: Exact authorized original post citation.
            expected_revision: Revision actually observed before selecting a target.
            comment_selector: Original root-comment selector.
            comment_id: Optional exact root ID from that original post.
            reply_id: Optional exact child of the selected root.

        Returns:
            Actual original IDs and technical acknowledgment, or a denied state.
        """
        if not await self._allowed(
            event,
            {
                "operation": "comment",
                "source_id": source_id,
                "source_revision": expected_revision,
            },
        ):
            return {"state": "permission_denied"}
        source = await self.service.sources.read_external_source(
            event, "qzone", source_id
        )
        if (
            source.get("state") != "available"
            or source.get("revision") != expected_revision
        ):
            return {"state": "permission_denied"}
        target = comment_selection(
            source["payload"]["origin"].get("comments", []),
            comment_selector,
            comment_id=comment_id,
            reply_id=reply_id,
        )
        return await self._submit(
            event,
            prepared,
            {
                "operation": "delete_comment",
                "source_id": source_id,
                "source_revision": expected_revision,
                "comment_id": target["comment_id"],
                "reply_id": target["reply_id"],
            },
        )

    async def like(self, event, prepared, *, source_id, expected_revision, liked=True):
        """Apply an explicit like/unlike to one exact observed external post.

        Args:
            event: Current original admin event.
            prepared: Current original source grant.
            source_id: Actual external post citation.
            expected_revision: Exact observed post revision.
            liked: True for like, False for unlike.

        Returns:
            Actual target and technical acknowledgment or uncertainty.
        """
        if type(liked) is not bool:
            raise ValueError("Invalid QQ-space like choice")
        return await self._submit(
            event,
            prepared,
            {
                "operation": "like",
                "source_id": source_id,
                "source_revision": expected_revision,
                "liked": liked,
            },
        )

    async def _allowed(self, event, request):
        """Recheck live admin/source/target ownership at every external admission."""
        if (
            not self._active
            or self.actions._closed
            or getattr(self.service.context, "companion_actions", None)
            is not self.actions
            or getattr(self.service.context, "companion_images", None)
            is not self.service.images
            or not await self.service._authorize(
                event, operation=request.get("operation")
            )
        ):
            return False
        for item in request.get("media", []):
            if (
                not isinstance(item, dict)
                or not {"namespace", "source_id", "revision", "position"}
                <= set(item)
                <= {"namespace", "source_id", "revision", "position", "kind"}
                or item["namespace"]
                not in {"platform", "qzone", "drawing", "qzone_draft", "qzone_life"}
                or not isinstance(item["source_id"], str)
                or not item["source_id"]
                or not isinstance(item["revision"], str)
                or not item["revision"]
                or type(item["position"]) is not int
                or item["position"] < 0
                or item.get("kind", "image") not in ("image", "video")
                or item.get("kind") == "video"
                and self.service.configuration.get("native_video_publish", True)
                is not True
            ):
                return False
            try:
                await self.service.images._reference(
                    event,
                    item["namespace"],
                    item["source_id"],
                    item["revision"],
                    item["position"],
                    kind=item.get("kind", "image"),
                )
            except ValueError:
                return False
        if request["operation"] in {"publish", "upload"}:
            return True
        identity, revision = request.get("source_id"), request.get("source_revision")
        if (
            not isinstance(identity, str)
            or not identity
            or not isinstance(revision, str)
            or not revision
        ):
            return False
        source = await self.service.sources.read_external_source(
            event, "qzone", identity
        )
        allowed = (
            source.get("state") == "available"
            and source["revision"] == revision
            and (
                request["operation"] != "delete"
                or (
                    source["payload"]["sender_id"] == event.get_self_id()
                    and source["payload"]["origin"].get("time_known") is True
                )
            )
        )
        if allowed and request["operation"] in {"delete_comment", "reply_comment"}:
            try:
                target = comment_selection(
                    source["payload"]["origin"].get("comments", []),
                    comment_id=request.get("comment_id", ""),
                    reply_id=request.get("reply_id", ""),
                )
            except ValueError:
                return False
            allowed = (
                (
                    source["payload"]["sender_id"] == event.get_self_id()
                    or target["author_id"] == event.get_self_id()
                )
                if request["operation"] == "delete_comment"
                else target["author_id"] == request.get("comment_author_id")
                and self._reply_target(event, source["payload"], request)
            )
        if allowed and request.get("generation_binding") is not None:
            binding = request["generation_binding"]
            stages = (
                binding.get("stages", [])
                if isinstance(binding, dict)
                else [{"stage": "manual", "previous": [], "fingerprint": binding}]
            )
            if not stages:
                return False
            try:
                for stage in stages:
                    definition, _provider = await self.drafts._definition(
                        event,
                        identity,
                        revision,
                        stage=stage["stage"],
                        previous=stage["previous"],
                    )
                    if (
                        stage["fingerprint"]
                        != hashlib.sha256(
                            json.dumps(
                                definition,
                                ensure_ascii=False,
                                sort_keys=True,
                                separators=(",", ":"),
                                allow_nan=False,
                            ).encode()
                        ).hexdigest()
                    ):
                        return False
            except (ValueError, TypeError, KeyError, AttributeError):
                return False
        return allowed

    async def admit(self, session, _event, _prepared, job):
        """Keep unresolved replies bound to their real comment across re-observation."""
        request = json.loads(job.request)
        prior = await self._previous_reply(
            session, job.account, request, exclude=job.job_id
        )
        if prior:
            return {
                "state": "not_submitted",
                "reason": "reply_already_acknowledged"
                if prior == "acknowledged"
                else "reply_result_unknown",
                "retry_allowed": False,
            }
        return None

    @staticmethod
    def _reply_target(event, payload, request):
        """Recheck exact root authorship and the bot's actual directed interaction."""
        comments = payload["origin"].get("comments", [])
        owner = event.get_self_id()
        root = next(
            (
                row
                for row in comments
                if row.get("id") == request["comment_id"] and not row.get("parent_id")
            ),
            {},
        )
        target_id = request.get("reply_id") or request["comment_id"]
        selected = next(
            (
                row
                for row in comments
                if row.get("id") == target_id
                and (row.get("parent_id") or "")
                == (root["id"] if request.get("reply_id") and root else "")
            ),
            {},
        )
        if (
            not root
            or not selected
            or not isinstance(root.get("author_id"), str)
            or root["author_id"] != request.get("wire_author_id")
            or not isinstance(selected.get("author_id"), str)
            or selected["author_id"] == owner
        ):
            return False
        if not request.get("automatic_reply", False):
            return payload["sender_id"] == owner and not request.get("reply_id")
        directed = (
            payload["sender_id"] == owner
            and not request.get("reply_id")
            or bool(request.get("reply_id"))
            and (
                selected.get("target_id") == owner
                or (
                    root["author_id"] == owner
                    and selected.get("target_id") in {None, "", owner}
                )
            )
            or bool(
                re.search(
                    r"@\{uin:" + re.escape(owner) + r"(?:,|\})",
                    selected.get("text", ""),
                )
            )
        )
        if not directed:
            return False
        return not any(
            row.get("parent_id") == root["id"]
            and row.get("author_id") == owner
            and (
                not request.get("reply_id")
                or row.get("target_id") == selected["author_id"]
                or bool(
                    re.search(
                        r"@\{uin:" + re.escape(selected["author_id"]) + r"(?:,|\})",
                        row["text"],
                    )
                )
            )
            for row in comments
        )

    async def _previous_reply(self, session, account, request, *, exclude=""):
        states = ["requested", "unknown"]
        if request.get("automatic_reply"):
            states.append("acknowledged")
        return await session.scalar(
            select(ExternalActionJob.state)
            .where(
                ExternalActionJob.account == account,
                ExternalActionJob.namespace == "qzone",
                ExternalActionJob.job_id != exclude,
                ExternalActionJob.state.in_(states),
                func.coalesce(
                    func.json_extract(ExternalActionJob.request, "$.reply_id"), ""
                )
                == request.get("reply_id", ""),
                *(
                    func.json_extract(ExternalActionJob.request, "$." + key)
                    == request[key]
                    for key in (
                        "operation",
                        "source_id",
                        "comment_id",
                        "comment_author_id",
                    )
                ),
            )
            .order_by(
                ExternalActionJob.state == "acknowledged", ExternalActionJob.created_at
            )
            .limit(1)
        )

    async def settle(self, _session, _job, _receipt):
        """Keep reply settlement in the original durable action ledger."""

    async def _upload(
        self, event, prepared, protocol, reference, image, *, authorize=None
    ):
        """Keep uploaded resource outcomes separate from the final post submission.

        Args:
            event: Actual source-bound administrator event.
            prepared: Original immutable generation evidence.
            protocol: Currently bound QQ-space account and shared HTTP client.
            reference: Exact program-validated original image citation.
            image: Complete owned original pixels and SHA identity.
            authorize: Optional current parent-stage permission after file preparation.

        Returns:
            A private complete upload receipt or explicit unknown/rejected outcome.
            Upload locations are never included in the public action receipt.
        """
        request = {"operation": "upload", "media": [reference], "sha256": image.sha256}

        async def permitted(actual_event=event, actual_request=request):
            return await self._allowed(actual_event, actual_request) and (
                authorize is None or await authorize()
            )

        async def upload():
            try:
                receipt = await protocol.upload(
                    image.path, expected_sha256=image.sha256, authorize=permitted
                )
                return {"state": "acknowledged", "photo": receipt}
            except QzoneError as error:
                if str(error) == "qzone_authentication_required":
                    self.service.invalidate_account(event, protocol.account)
                return {
                    "state": "unknown" if error.uncertain else "rejected",
                    "reason": str(error),
                    "retry_allowed": False,
                }
            except (ValueError, OSError):
                return {
                    "state": "not_submitted",
                    "reason": "owned_image_or_permission_unavailable",
                }

        return await self.actions.run(
            event, prepared, "qzone_upload", request, upload, authorize=permitted
        )

    async def _readback_comment_id(
        self, protocol, source, request, *, authorize
    ) -> str | None:
        """Find one newly visible public comment on the original post.

        Args:
            protocol: The original authenticated account client.
            source: Exact fresh patrol observation used for the write.
            request: The submitted patrol comment.
            authorize: Current write authority, checked before a fallback read.

        Returns:
            A uniquely observed comment ID, or None if still uncertain.
        """
        origin = source["payload"]["origin"]
        author_id, post_id = origin["author_id"], origin["post_id"]
        try:
            async with asyncio.timeout(5):
                detail = await protocol.detail(
                    author_id, post_id, authorize_fallback=authorize
                )
            current = normalize_post(detail.get("data", detail))
        except (QzoneError, TimeoutError, ValueError):
            return None
        if current["sender_id"] != author_id or current["origin"]["post_id"] != post_id:
            return None
        return self._new_public_comment_id(
            origin, current["origin"], str(protocol.account.bot_id), request["text"]
        )

    @staticmethod
    def _new_public_comment_id(previous, current, actor, text):
        """Match the unique new public root comment in two exact post observations."""
        if (previous.get("author_id"), previous.get("post_id")) != (
            current.get("author_id"),
            current.get("post_id"),
        ):
            return None
        before = previous.get("comments", [])
        if sum(row["parent_id"] is None for row in before) >= DETAIL_COMMENT_PAGE_SIZE:
            # A full baseline page cannot rule out an older matching root comment.
            return None
        rows = current["comments"]
        if any(row["id"] in {None, "", "0", "True", "False"} for row in rows):
            return None
        # Nested reply IDs can also occur as root comment IDs in this post.
        previous_root_ids = {row["id"] for row in before if row["parent_id"] is None}
        matches = [
            row["id"]
            for row in rows
            if row["parent_id"] is None
            and row["author_id"] == actor
            and row["text"] == text
            and row["visibility"] != "private"
            and row["id"] not in previous_root_ids
        ]
        return matches[0] if len(matches) == 1 else None

    async def _submit(
        self,
        event,
        prepared,
        request,
        *,
        images=(),
        video=None,
        provider_guard=None,
        fallback_text_only=False,
        expected_media_digests=None,
    ):
        """Delegate intent identity, concurrency and uncertainty to the host owner.

        Args:
            event: Actual source-bound administrator event.
            prepared: Original immutable admitted generation evidence.
            request: Exact business request without raw media URLs or credentials.
            images: Already prepared owned original images, in request order.
            video: One complete exact owned original when using native H5 publishing.
            provider_guard: Optional trusted current-provider check for generated text.
            fallback_text_only: Permit a text-only post after an upload failure.

        Returns:
            The common host's actual technical result; upload locations stay private.
        """

        async def permitted(actual_event, actual_request):
            return (
                provider_guard is None or await provider_guard()
            ) and await self._allowed(actual_event, actual_request)

        if not await permitted(event, request):
            return {"state": "permission_denied"}
        if request["operation"] != "publish":
            target = await self.service.sources.read_external_source(
                event, "qzone", request["source_id"]
            )
            if (
                target.get("state") != "available"
                or target["revision"] != request["source_revision"]
            ):
                return {"state": "permission_denied"}
            request = {
                **request,
                "target_author_id": target["payload"]["sender_id"],
                "target_post_id": target["payload"]["origin"]["post_id"],
            }

        async def perform():
            submitted = False
            account = None
            video_work = None
            upload_warning = None
            configuration = (
                json.dumps(dict(self.service.configuration), sort_keys=True)
                if video is not None
                else None
            )

            async def video_permitted():
                return await permitted(event, request) and configuration == json.dumps(
                    dict(self.service.configuration), sort_keys=True
                )

            try:
                account = await self.service.account(event)
                source = None
                if request["operation"] != "publish":
                    source = await self.service.sources.read_external_source(
                        event, "qzone", request["source_id"]
                    )
                if not await permitted(event, request):
                    return {
                        "state": "not_submitted",
                        "reason": "source_or_permission_changed",
                    }
                protocol = QzoneProtocol(self.service.client, account)
                operation = request["operation"]
                photos = []
                media_items = request.get("media", []) if video is None else ()
                total_media = len(media_items)
                for position, (reference, image) in enumerate(
                    zip(media_items, images, strict=True)
                ):
                    canonical_ref = json.dumps(
                        reference, ensure_ascii=False, sort_keys=True
                    )
                    if expected_media_digests:
                        expected_digest = expected_media_digests.get(canonical_ref)
                        if (
                            expected_digest is not None
                            and getattr(image, "sha256", None) != expected_digest
                        ):
                            return {
                                "state": "not_submitted",
                                "reason": "media_integrity_changed",
                                "uploaded_count": len(photos),
                                "failed_position": position,
                                "total_media": total_media,
                                "publish_started": False,
                                "fallback_eligible": False,
                                "retry_allowed": False,
                            }
                    uploaded = await self._upload(
                        event,
                        prepared,
                        protocol,
                        reference,
                        image,
                        authorize=provider_guard,
                    )
                    if uploaded.get("state") != "acknowledged":
                        upload_state = uploaded.get("state", "unavailable")
                        upload_reason = uploaded.get("reason", "image_upload_failed")
                        if upload_state in {"unknown", "requested"}:
                            return {
                                "state": "unknown",
                                "reason": "image_upload_unknown",
                                "upload_state": upload_state,
                                "upload_reason": upload_reason,
                                "uploaded_count": len(photos),
                                "failed_position": position,
                                "total_media": total_media,
                                "publish_started": False,
                                "fallback_eligible": False,
                                "retry_allowed": False,
                            }
                        return {
                            "state": "not_submitted",
                            "reason": "image_upload_" + upload_state,
                            "upload_state": upload_state,
                            "upload_reason": upload_reason,
                            "uploaded_count": len(photos),
                            "failed_position": position,
                            "total_media": total_media,
                            "publish_started": False,
                            "fallback_eligible": bool(
                                fallback_text_only and video is None
                            ),
                            "retry_allowed": False,
                        }
                    photos.append(uploaded["photo"])
                if not await permitted(event, request):
                    return {
                        "state": "not_submitted",
                        "reason": "source_or_permission_changed",
                    }
                metadata = {
                    "operation": operation,
                    "author_id": event.get_self_id()
                    if source is None
                    else source["payload"]["sender_id"],
                }
                if operation == "publish":
                    metadata["image_count"] = len(photos)
                    metadata["text"] = request["text"]
                    if upload_warning is not None:
                        metadata["image_upload_warning"] = upload_warning
                    elif request.get("media"):
                        metadata["media_sources"] = request["media"]
                if source is not None:
                    metadata.update(
                        post_id=source["payload"]["origin"]["post_id"],
                        source_id=request["source_id"],
                        source_revision=request["source_revision"],
                    )
                submitted = video is None
                if operation == "publish" and video is not None:
                    claim = self.actions.current_job_id
                    async with self.actions.database.get_db() as session:
                        parent = await session.get(ExternalActionJob, claim)
                        if parent is None or parent.state != "requested":
                            return {
                                "state": "not_submitted",
                                "reason": "video_claim_unavailable",
                            }
                        started = int(parent.created_at)
                    video_work = QzoneVideoPublication(protocol, self.service.images)
                    raw = await video_work.publish(
                        event,
                        video,
                        content=request["text"],
                        sync_weibo=request["sync_weibo"],
                        claim=claim,
                        origin_time=started,
                        authorize=video_permitted,
                    )
                    metadata.update(
                        video_id=raw["data"]["vid"],
                        video_count=1,
                        visibility="verified_public",
                    )
                elif operation == "publish":
                    raw = await protocol.publish(
                        request["text"], photos=photos, sync_weibo=request["sync_weibo"]
                    )
                elif operation == "comment":
                    raw = await protocol.comment(
                        metadata["author_id"],
                        metadata["post_id"],
                        request["text"],
                        private=request["private"],
                    )
                elif operation == "delete":
                    raw = await protocol.delete(
                        metadata["post_id"], created_at=source["payload"]["occurred_at"]
                    )
                elif operation == "delete_comment":
                    target = comment_selection(
                        source["payload"]["origin"].get("comments", []),
                        comment_id=request["comment_id"],
                        reply_id=request["reply_id"],
                    )
                    metadata.update(
                        comment_id=target["comment_id"],
                        reply_id=target["reply_id"],
                        comment_author_id=target["author_id"],
                    )
                    raw = await protocol.delete_comment(
                        metadata["author_id"],
                        metadata["post_id"],
                        target["comment_id"],
                        reply_id=target["reply_id"],
                    )
                elif operation == "reply_comment":
                    metadata.update(
                        comment_id=request["comment_id"],
                        comment_author_id=request["comment_author_id"],
                        reply_id=request.get("reply_id", ""),
                        wire_author_id=request["wire_author_id"],
                        automatic_reply=request.get("automatic_reply", False),
                    )
                    raw = await protocol.reply_comment(
                        metadata["author_id"],
                        metadata["post_id"],
                        request["comment_id"],
                        request["wire_author_id"],
                        request["text"],
                    )
                else:
                    raw = await protocol.like(
                        metadata["author_id"],
                        metadata["post_id"],
                        liked=request["liked"],
                    )
                data = raw.get("data", raw)
                acknowledgement = "qzone_api_accepted"
                if operation in {"publish", "comment"}:
                    identity = None
                    if isinstance(data, dict):
                        identity = (
                            (data.get("tid") or data.get("fid"))
                            if operation == "publish"
                            else (data.get("commentid") or data.get("tid"))
                        )
                    if (
                        not isinstance(identity, (str, int))
                        or isinstance(identity, bool)
                        or str(identity).strip() in {"", "0"}
                    ):
                        identity = None
                        automation = getattr(self, "automation", None)
                        if (
                            operation == "comment"
                            and not request["private"]
                            and automation is not None
                            and automation.is_current(event)
                            and await permitted(event, request)
                        ):
                            observed_id = await self._readback_comment_id(
                                protocol,
                                source,
                                request,
                                authorize=lambda: permitted(event, request),
                            )
                            if observed_id and await permitted(event, request):
                                identity = observed_id
                                acknowledgement = "qzone_readback_confirmed"
                    if identity is None:
                        return {
                            "state": "unknown",
                            "reason": "qzone_action_identity_missing",
                            "publish_started": True,
                            "retry_allowed": False,
                            **(
                                {"image_upload_warning": upload_warning}
                                if upload_warning
                                else {}
                            ),
                        }
                    metadata["post_id" if operation == "publish" else "comment_id"] = (
                        str(identity)
                    )
                if operation == "like":
                    metadata["liked"] = request["liked"]
                if operation == "publish":
                    published_at = self.service.publication_time(
                        data
                    ) or self.service.publication_time(raw)
                    metadata["published_at"] = published_at or int(time.time())
                    metadata["publication_time_source"] = (
                        "qzone" if published_at else "local_acknowledgement"
                    )
                return {
                    **metadata,
                    "state": "acknowledged",
                    "acknowledgement": acknowledgement,
                }
            except QzoneError as error:
                if str(error) == "qzone_authentication_required" and account is not None:
                    self.service.invalidate_account(event, account)
                state = "unknown" if error.uncertain else "rejected"
                if video_work is not None:
                    if str(error) == "qzone_video_permission_changed":
                        state = (
                            "unknown"
                            if video_work.submitted or video_work.transfer.submitted
                            else "not_submitted"
                        )
                    elif video_work.submitted:
                        state = "unknown"
                logger.warning(
                    "QQ-space action failed (operation=%s, state=%s, reason=%s, code=%s)",
                    request.get("operation"),
                    state,
                    str(error),
                    error.code,
                )
                return {
                    "state": state,
                    "reason": str(error),
                    "publish_started": bool(
                        submitted or (video_work is not None and video_work.submitted)
                    ),
                    "retry_allowed": False,
                    **(
                        {"image_upload_warning": upload_warning}
                        if upload_warning
                        else {}
                    ),
                }
            except asyncio.CancelledError:
                if (
                    submitted
                    or video_work is not None
                    and (video_work.submitted or video_work.transfer.submitted)
                ):
                    raise
                return {"state": "not_submitted", "reason": "interrupted_before_submit"}
            except (ValueError, TypeError, KeyError):
                return {
                    "state": "unknown"
                    if submitted
                    or video_work is not None
                    and (video_work.submitted or video_work.transfer.submitted)
                    else "not_submitted",
                    "reason": "qzone_action_incomplete",
                    "retry_allowed": False,
                }
            except Exception:
                return {
                    "state": "unknown"
                    if submitted
                    or video_work is not None
                    and (video_work.submitted or video_work.transfer.submitted)
                    else "not_submitted",
                    "reason": "qzone_action_transport_unavailable",
                    "retry_allowed": False,
                }

        return await self.actions.run(
            event,
            prepared,
            "qzone",
            request,
            perform,
            authorize=permitted,
            accounting=self
            if request["operation"] == "reply_comment"
            else getattr(self, "automation", None)
            if getattr(self, "automation", None) is not None
            and self.automation.is_current(event)
            else None,
        )

    async def status(self, event, job_id):
        """Read a local actual receipt after current admin/source policy checks.

        Args:
            event: Current original admin event.
            job_id: Exact job citation returned by an actual action.

        Returns:
            A local technical receipt or content-free denial; no HTTP/model call.
        """
        if (
            not self._active
            or self.actions._closed
            or getattr(self.service.context, "companion_actions", None)
            is not self.actions
            or not await self.service._authorize(event)
        ):
            return {"state": "permission_denied"}
        result = await self.actions.status(event, job_id, namespace="qzone")
        if result.get("media_sources") and not await self._allowed(
            event, {"operation": "publish", "media": result["media_sources"]}
        ):
            return {"state": "permission_denied"}
        return result

    async def close(self):
        """Stop new QQ-space actions while leaving shared host owners intact."""
        self._active = False
