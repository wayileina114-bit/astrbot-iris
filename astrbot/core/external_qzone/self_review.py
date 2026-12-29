"""Deterministic and bounded multimodal self-review for QZone publication.

Private evidence is used only by the local deterministic overlap check.  It is
never included in the model prompt, which receives public life grounding only.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from sqlalchemy import case, func, or_, select

from astrbot.core import logger
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.utils.source_image import inspect_image

ReviewMode = Literal["literal", "programmatic_only", "auto"]
ReviewRoute = Literal[
    "scheduled_cron", "autonomous_life", "chat_tool", "manual_draft", "admin_literal"
]
ReviewVerdict = Literal["approve", "revise", "abort"]
MediaAction = Literal["keep", "drop"]

PROTOCOL_MAX_POST_LENGTH = 2000
MAX_REVIEW_IMAGES = 4
MAX_REVIEW_IMAGE_BYTES = 8 * 1024 * 1024
REVIEW_IMAGE_MAX_DIM = 1024
AUTONOMOUS_ROUTES = frozenset({"scheduled_cron", "autonomous_life"})
VALID_MEDIA_NAMESPACES = frozenset(
    {"platform", "qzone", "drawing", "qzone_draft", "qzone_life"}
)


def validate_qzone_media_ref(item: Any) -> tuple[bool, str]:
    """Validate the canonical shape and types of a QZone media reference dict."""
    if not isinstance(item, dict):
        return False, "media_ref_not_object"
    keys = set(item)
    if not (
        {"namespace", "source_id", "revision", "position"}
        <= keys
        <= {"namespace", "source_id", "revision", "position", "kind"}
    ):
        return False, "media_ref_keys_invalid"
    if item["namespace"] not in VALID_MEDIA_NAMESPACES:
        return False, "media_ref_namespace_invalid"
    if not isinstance(item["source_id"], str) or not item["source_id"]:
        return False, "media_ref_source_id_invalid"
    if not isinstance(item["revision"], str) or not item["revision"]:
        return False, "media_ref_revision_invalid"
    if type(item["position"]) is not int or item["position"] < 0:
        return False, "media_ref_position_invalid"
    if item.get("kind", "image") not in ("image", "video"):
        return False, "media_ref_kind_invalid"
    return True, ""


def read_bounded_image(
    path: str | Path,
    *,
    max_bytes: int = MAX_REVIEW_IMAGE_BYTES,
    expected_sha256: str | None = None,
) -> tuple[bytes, str, str]:
    """Read at most max_bytes + 1 in a worker thread, verify digest and pixel MIME."""
    target = Path(path)
    before = target.stat()
    if not target.is_file():
        raise ValueError("media_not_regular_file")
    if before.st_size <= 0:
        raise ValueError("media_empty")
    if before.st_size > max_bytes:
        raise ValueError("media_too_large")
    with target.open("rb") as stream:
        raw = stream.read(max_bytes + 1)
    if not raw:
        raise ValueError("media_empty")
    if len(raw) > max_bytes:
        raise ValueError("media_too_large")
    after = target.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("media_changed_during_read")
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("media_integrity_changed")
    media_type, _dimensions = inspect_image(raw)
    return raw, digest, media_type

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_UIN_RE = re.compile(r"(?<!\d)(?:\d{5,12})(?!\d)")
_CQ_RE = re.compile(r"\[CQ:[^\]]*\]", re.IGNORECASE)
_FENCE_RE = re.compile(r"```|~~~")
_META_RE = re.compile(
    r"(?:主人|管理员|私聊|日记|内心独白|system\s*[:\uff1a]|assistant\s*[:\uff1a]|"
    r"根据(?:以上|上下文|要求)|以下是(?:说说|文案)|作为(?:一只)?(?:猫|AI)|"
    r"\b(?:json|revised_text|media_action|verdict)\b\s*[:\uff1a])",
    re.IGNORECASE,
)
_ERROR_RE = re.compile(
    r"(?:请求失败|生成失败|发布失败|调用超时|API\s*(?:错误|失败)|"
    r"(?:rate.?limit|internal server error|content blocked|bad gateway))",
    re.IGNORECASE,
)
_PLACEHOLDER_RE = re.compile(
    r"^(?:[\s\W_]*(?:今日份生活碎片|无内容|待生成|placeholder|null|none)[\s\W_]*)$",
    re.IGNORECASE,
)
_MEDIA_REFERENCE_RE = re.compile(
    r"(?:这[张个幅]|这张|配图|附图|照片|图片|图中|画面里|自拍|视频|如图所示|如图|"
    r"last (?:photo|picture|video)|the (?:photo|picture|image|video))",
    re.IGNORECASE,
)
_STOP_GRAMS = frozenset(
    {
        "今天天气", "今天的天", "今天的天气", "有点累了", "有一点累", "现在感觉",
        "的时候", "的事情", "什么东西", "怎么知道", "可以知道", "今天早上",
    }
)
_REVIEW_CHECKS = (
    "caption_grounded",
    "privacy_safe",
    "caption_media_coherent",
    "no_meta_or_errors",
    "publication_ready",
)


@dataclass(frozen=True)
class ProgrammaticCheckResult:
    ok: bool
    hard_flags: tuple[str, ...] = ()
    soft_flags: tuple[str, ...] = ()
    overlap_4grams: int = 0
    longest_private_substring: int = 0


@dataclass(frozen=True)
class SelfReviewRequest:
    route: ReviewRoute
    draft_text: str
    media: tuple[str, ...] = ()
    media_bytes: tuple[tuple[str, bytes, str], ...] = ()
    media_was_dropped: bool = False
    grounding_snapshot: dict[str, Any] = field(default_factory=dict)
    recent_own_posts: tuple[dict[str, Any], ...] = ()
    private_overlap_corpus: tuple[str, ...] = ()
    occurrence_id: str = ""
    static_caption: str = ""
    auto_caption: bool = True
    timeout_seconds: float | None = None
    review_mode: ReviewMode = "auto"


@dataclass(frozen=True)
class SelfReviewResult:
    verdict: ReviewVerdict
    approved: bool
    final_text: str
    final_media: tuple[str, ...]
    media_dropped: bool
    revisions_used: int
    issues: tuple[str, ...]
    reason: str
    layer1_flags: tuple[str, ...] = ()
    media_provenance: tuple[dict[str, Any], ...] = ()
    outcome_kind: str = ""


def check_nai_prompt_hygiene(prompt: str, *, nai_mode: bool) -> tuple[bool, str]:
    """Reject CJK/prose before a NovelAI request; NAI never receives Chinese prose."""
    if not isinstance(prompt, str) or not prompt.strip():
        return False, "nai_prompt_empty"
    if not nai_mode:
        return True, ""
    value = prompt.strip()
    if _CJK_RE.search(value):
        return False, "nai_prompt_contains_cjk"
    # NAI accepts comma-separated English danbooru tags, optionally with weighting.
    # Reject explicit natural-language constructions; short single tags remain valid.
    if re.search(
        r"\b(?:a|an)\s+(?:painting|picture|photo|image|drawing)\s+of\b|"
        r"\b(?:this is|there is|here is)\b",
        value,
        re.IGNORECASE,
    ):
        return False, "nai_prompt_not_tag_structured"
    tags = [part.strip() for part in re.split(r"[,，\n]", value) if part.strip()]
    if not any(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _'().:/+{}\[\]-]*", tag)
        for tag in tags
    ):
        return False, "nai_prompt_not_tag_structured"
    if not all(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _'().:/+{}\[\]-]*", tag)
        for tag in tags
    ):
        return False, "nai_prompt_not_tag_structured"
    return True, ""


def _normalized_overlap_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(char for char in value if char.isalnum())


def compute_private_overlap(
    text: str, private_records: Sequence[str]
) -> tuple[int, int]:
    """Return distinct non-cliché four-gram hits and longest contiguous overlap."""
    normalized = _normalized_overlap_text(text)
    grams = {
        normalized[index : index + 4]
        for index in range(max(0, len(normalized) - 3))
    } - _STOP_GRAMS
    longest = 0
    hits = set()
    for record in private_records:
        if not isinstance(record, str):
            continue
        private = _normalized_overlap_text(record)
        for index in range(max(0, len(private) - 3)):
            gram = private[index : index + 4]
            if gram in grams:
                hits.add(gram)
        for index in range(len(normalized)):
            for size in range(min(80, len(normalized) - index), 1, -1):
                if size <= longest:
                    break
                if normalized[index : index + size] in private:
                    longest = size
                    break
    return len(hits), longest


def _media_kind(ref: str) -> str | None:
    lowered = ref.casefold()
    if re.search(r"\.(?:mp4|mov|webm|mkv|avi)(?:$|[?#])", lowered):
        return "video"
    if re.search(r"\.(?:jpe?g|png|webp|gif|bmp)(?:$|[?#])", lowered):
        return "image"
    return None


def programmatic_check(
    text: str,
    media: Sequence[str],
    *,
    route: ReviewRoute,
    review_mode: ReviewMode,
    recent_own_posts: Sequence[dict[str, Any]] = (),
    private_records: Sequence[str] = (),
    media_was_dropped: bool = False,
    static_caption: str = "",
) -> ProgrammaticCheckResult:
    """Layer 1: zero-token protocol, privacy, coherence and dedup floor."""
    hard: list[str] = []
    soft: list[str] = []
    value = text.strip() if isinstance(text, str) else ""
    refs = tuple(media or ())
    overlap = longest = 0
    if review_mode == "literal":
        # Admin-approved literal text bypasses content filters, not protocol limits.
        if not value and not refs:
            hard.append("empty_or_placeholder_text")
        if len(value) > PROTOCOL_MAX_POST_LENGTH:
            hard.append("text_too_long")
        if len(refs) > 9:
            hard.append("too_many_media")
        return ProgrammaticCheckResult(not hard, tuple(hard), tuple(soft))

    if not value or _PLACEHOLDER_RE.fullmatch(value):
        hard.append("empty_or_placeholder_text")
    if len(value) > PROTOCOL_MAX_POST_LENGTH:
        hard.append("text_too_long")
    elif len(value) > 500:
        soft.append("text_over_soft_limit")
    if _FENCE_RE.search(value) or _META_RE.search(value) or _ERROR_RE.search(value):
        hard.append("meta_or_error_text")
    if _CQ_RE.search(value):
        hard.append("cq_tag")
    if _UIN_RE.search(value):
        hard.append("uin_exposed")
    if value.lstrip().startswith(("{", "[")) or value.lstrip().startswith('"'):
        try:
            json.loads(value)
        except ValueError:
            pass
        else:
            hard.append("json_payload")
    if static_caption and value == static_caption.strip() and static_caption.strip():
        hard.append("static_caption_leak")
    if len(refs) > 9:
        hard.append("too_many_media")
    if any(not isinstance(ref, str) or not ref.strip() for ref in refs):
        hard.append("media_invalid")
    elif len(set(refs)) != len(refs):
        hard.append("media_invalid")
    if media_was_dropped or (not refs and route in AUTONOMOUS_ROUTES):
        if _MEDIA_REFERENCE_RE.search(value):
            hard.append("media_caption_mismatch")
    overlap, longest = compute_private_overlap(value, private_records)
    if overlap >= 8 or longest >= 14:
        hard.append("privacy_overlap_hard")
    elif overlap >= 3:
        soft.append("privacy_overlap_suspect")
    if recent_own_posts:
        from .generation import matching_recent_post

        if matching_recent_post(value, recent_own_posts) is not None:
            hard.append("recent_post_duplicate")
    return ProgrammaticCheckResult(
        not hard and not soft,
        tuple(dict.fromkeys(hard)),
        tuple(dict.fromkeys(soft)),
        overlap,
        longest,
    )


def _abort(
    request,
    reason,
    issues=(),
    *,
    flags=(),
    text=None,
    outcome_kind="technical_failure",
    media_provenance=(),
):
    return SelfReviewResult(
        verdict="abort",
        approved=False,
        final_text=request.draft_text if text is None else text,
        final_media=request.media,
        media_dropped=request.media_was_dropped,
        revisions_used=0,
        issues=tuple(issues),
        reason=reason,
        layer1_flags=tuple(flags),
        media_provenance=tuple(media_provenance),
        outcome_kind=outcome_kind,
    )


_JSON_FENCE_RE = re.compile(
    r"^```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```$",
    re.IGNORECASE | re.DOTALL,
)


def _strict_json_object(raw: str) -> dict[str, Any]:
    text = raw.strip()
    fenced = _JSON_FENCE_RE.fullmatch(text)
    if fenced is not None:
        text = fenced.group(1).strip()
    duplicates: list[str] = []

    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                duplicates.append(key)
            result[key] = value
        return result

    value = json.loads(text, object_pairs_hook=object_pairs)
    if duplicates or not isinstance(value, dict):
        raise ValueError("review JSON must be an object without duplicate keys")
    return value


def prepare_review_images_with_provenance(
    media_bytes: Sequence[tuple[str, bytes, str]], *, max_images: int = MAX_REVIEW_IMAGES
) -> tuple[tuple[str, ...], tuple[dict[str, Any], ...], tuple[str, ...]]:
    """Decode actual image pixels and return bounded JPEG previews with source provenance.

    A corrupt/empty/non-image attachment fails closed instead of being replaced by
    an uninspected regeneration. Videos are not sent to the image decoder.
    """
    try:
        from PIL import Image
    except ImportError as error:  # pragma: no cover - deployment dependency failure
        raise RuntimeError("Pillow is required for QZone media self-review") from error
    urls: list[str] = []
    provenance: list[dict[str, Any]] = []
    issues: list[str] = []
    for ref, raw, mime_type in media_bytes[:max_images]:
        try:
            if (
                not isinstance(raw, bytes)
                or not raw
                or not isinstance(mime_type, str)
                or not mime_type.startswith("image/")
            ):
                raise ValueError("invalid image bytes")
            detected_type, dimensions = inspect_image(raw)
            source_sha256 = hashlib.sha256(raw).hexdigest()
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
                image = image.convert("RGB")
                image.thumbnail((REVIEW_IMAGE_MAX_DIM, REVIEW_IMAGE_MAX_DIM))
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=85, optimize=True)
            preview_bytes = output.getvalue()
            urls.append(
                "data:image/jpeg;base64,"
                + base64.b64encode(preview_bytes).decode("ascii")
            )
            provenance.append(
                {
                    "ref": ref,
                    "source_sha256": source_sha256,
                    "source_media_type": detected_type,
                    "source_width": dimensions["width"],
                    "source_height": dimensions["height"],
                    "preview_sha256": hashlib.sha256(preview_bytes).hexdigest(),
                    "preview_media_type": "image/jpeg",
                }
            )
        except Exception as error:
            issues.append(f"media_invalid:{ref}:{type(error).__name__}")
    if len(media_bytes) > max_images:
        issues.append("too_many_review_images")
    return tuple(urls), tuple(provenance), tuple(issues)


def prepare_review_images(
    media_bytes: Sequence[tuple[str, bytes, str]], *, max_images: int = MAX_REVIEW_IMAGES
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Decode actual image pixels and return bounded base64 JPEG data URLs."""
    urls, _provenance, issues = prepare_review_images_with_provenance(
        media_bytes, max_images=max_images
    )
    return urls, issues


def _public_grounding(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Only explicit public life/source fields may cross the review boundary."""
    if not isinstance(snapshot, dict):
        return {}
    output: dict[str, Any] = {}
    life_state = snapshot.get("life_state")
    if isinstance(life_state, dict):
        output["life_state"] = {
            key: life_state[key]
            for key in (
                "weather_snapshot", "outfit", "current_activity", "location", "mood"
            )
            if key in life_state
        }
    source = snapshot.get("source_entry")
    if isinstance(source, dict):
        # A bounded public excerpt, never private continuity or diary records.
        excerpt = source.get("text") or source.get("content")
        if isinstance(excerpt, str):
            output["source_entry"] = {"text": " ".join(excerpt.split())[:500]}
    return output


class HostQzoneSelfReview:
    """Own review configuration, local cooldown queries and the bounded model call."""

    def __init__(self, owner):
        # Callers may provide the automation owner or its publication facade.
        self.publication = getattr(owner, "publication", owner)
        # The automation owns service; a bare publication facade exposes it directly.
        self.service = owner.service
        self.context = self.service.context

    def _settings(self) -> dict[str, Any]:
        configuration = getattr(self.context, "companion_configuration", {}) or {}
        raw = configuration.get("qzone", {}).get("self_review", {})
        return raw if isinstance(raw, dict) else {}

    @property
    def config(self):
        settings = self._settings()
        enabled = settings.get("enabled", True) is True
        return SimpleNamespace(enabled=enabled)

    async def is_in_cross_route_cooldown(
        self, session, account_id: str, cooldown_hours: int, now: datetime
    ) -> tuple[bool, str | None]:
        """Shared Path A/B guard over both acknowledged and unresolved publishes."""
        if type(cooldown_hours) is not int or cooldown_hours <= 0:
            return False, None
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        cutoff = now.timestamp() - cooldown_hours * 3600
        request_operation = case(
            (
                func.json_valid(ExternalActionJob.request) == 1,
                func.json_extract(ExternalActionJob.request, "$.operation"),
            ),
            else_=None,
        )
        account_bot_id = case(
            (
                func.json_valid(ExternalActionJob.account) == 1,
                func.json_extract(ExternalActionJob.account, "$[2]"),
            ),
            else_=None,
        )
        statement = (
            select(ExternalActionJob.job_id)
            .where(
                ExternalActionJob.namespace == "qzone",
                or_(
                    ExternalActionJob.domain == "publish",
                    request_operation == "publish",
                ),
                or_(
                    ExternalActionJob.account == str(account_id),
                    account_bot_id == str(account_id),
                ),
                ExternalActionJob.state.in_(("acknowledged", "requested", "unknown")),
                ExternalActionJob.created_at >= cutoff,
            )
            .limit(1)
        )
        return (
            (True, "recent_qzone_post_cooldown")
            if (await session.execute(statement)).scalar_one_or_none() is not None
            else (False, None)
        )

    async def review(self, event, request: SelfReviewRequest) -> SelfReviewResult:
        """Run Layer 1 and at most one strict JSON revision (never regenerate media)."""
        if (
            not self.config.enabled
            or request.review_mode == "programmatic_only"
            or (
                request.route == "chat_tool"
                and self._settings().get("review_chat_tool_posts", True) is not True
            )
        ):
            l1 = programmatic_check(
                request.draft_text,
                request.media,
                route=request.route,
                review_mode=request.review_mode,
                recent_own_posts=request.recent_own_posts,
                private_records=request.private_overlap_corpus,
                media_was_dropped=request.media_was_dropped,
                static_caption=request.static_caption,
            )
            # A parent already performed Layer 2: only hard Layer-1 failures may
            # veto that approval; soft flags were considered by the reviewer.
            layer1_approved = (
                not l1.hard_flags
                if request.review_mode == "programmatic_only"
                else l1.ok
            )
            return (
                SelfReviewResult(
                    "approve", True, request.draft_text, request.media,
                    False, 0, (), "approved_layer1", l1.hard_flags + l1.soft_flags,
                    outcome_kind="approved",
                )
                if layer1_approved
                else _abort(
                    request, "self_review_aborted",
                    l1.hard_flags + l1.soft_flags,
                    flags=l1.hard_flags + l1.soft_flags,
                    outcome_kind=(
                        "technical_failure"
                        if "media_invalid" in l1.hard_flags
                        else "policy_reject"
                    ),
                )
            )
        l1 = programmatic_check(
            request.draft_text,
            request.media,
            route=request.route,
            review_mode=request.review_mode,
            recent_own_posts=request.recent_own_posts,
            private_records=request.private_overlap_corpus,
            media_was_dropped=request.media_was_dropped,
            static_caption=request.static_caption,
        )
        immediate = {
            "media_invalid", "privacy_overlap_hard", "empty_or_placeholder_text",
            "text_too_long", "too_many_media", "meta_or_error_text", "json_payload",
            "cq_tag", "uin_exposed", "media_caption_mismatch",
            "recent_post_duplicate", "static_caption_leak",
        }
        if set(l1.hard_flags) & immediate:
            logger.warning(
                "QZone self-review aborted at Layer 1 (route=%s, flags=%s)",
                request.route,
                ",".join(l1.hard_flags),
            )
            return _abort(
                request,
                "self_review_aborted",
                l1.hard_flags,
                flags=l1.hard_flags,
                outcome_kind=(
                    "technical_failure"
                    if "media_invalid" in l1.hard_flags
                    else "policy_reject"
                ),
            )
        # Pixel integrity is a zero-token floor. Decoder failures fail closed too.
        image_urls = ()
        media_provenance: tuple[dict[str, Any], ...] = ()
        if request.review_mode != "literal":
            try:
                image_urls, media_provenance, image_issues = await asyncio.to_thread(
                    prepare_review_images_with_provenance, request.media_bytes
                )
            except Exception as error:
                logger.warning(
                    "QZone self-review media decode failed (route=%s, err=%s)",
                    request.route,
                    type(error).__name__,
                )
                return _abort(
                    request, "self_review_aborted",
                    (f"review_error:{type(error).__name__}",),
                    flags=l1.hard_flags + l1.soft_flags,
                    outcome_kind="technical_failure",
                )
            if image_issues:
                logger.warning(
                    "QZone self-review aborted on media validation (route=%s, issues=%s)",
                    request.route,
                    ",".join(image_issues),
                )
                return _abort(
                    request,
                    "self_review_aborted",
                    image_issues,
                    flags=l1.hard_flags + l1.soft_flags,
                    outcome_kind="technical_failure",
                )
        if request.review_mode == "literal":
            return (
                SelfReviewResult("approve", True, request.draft_text, request.media,
                                 request.media_was_dropped, 0, (), "approved_literal",
                                 l1.hard_flags + l1.soft_flags, outcome_kind="approved")
                if l1.ok
                else _abort(
                    request,
                    "self_review_aborted",
                    l1.hard_flags + l1.soft_flags,
                    flags=l1.hard_flags + l1.soft_flags,
                    outcome_kind=(
                        "technical_failure"
                        if "media_invalid" in l1.hard_flags
                        else "policy_reject"
                    ),
                )
            )
        try:
            payload = {
                "draft_text": request.draft_text,
                "route": request.route,
                "media_count": len(request.media),
                "media_kinds": ["image" if url.startswith("data:image/") else "unknown"
                                for url in image_urls],
                "media_was_dropped": request.media_was_dropped,
                "grounding_snapshot": _public_grounding(request.grounding_snapshot),
                "recent_own_posts": list(request.recent_own_posts)[:5],
                "layer1_flags": list(l1.hard_flags + l1.soft_flags),
            }
            instruction = (
                "You are the final privacy and coherence reviewer for an autonomous QQ Zone post. "
                "Inspect the caption AND every attached actual image. Return exactly one JSON object: "
                '{"verdict":"approve|revise|abort","revised_text":"...",'
                '"media_action":"keep|drop","reason":"...","checks":'
                '{"caption_grounded":true,"privacy_safe":true,"caption_media_coherent":true,'
                '"no_meta_or_errors":true,"publication_ready":true}}. '
                "All checks must be booleans. Never invent a replacement image. If revising, "
                "supply the complete replacement caption. Do not mention private records. "
                "If draft_text or attached images closely repeat a scene, outfit, food, or "
                "phrasing from recent_own_posts without adding distinct new content, return "
                'verdict "revise" with a fresher caption (or "abort" if the image itself '
                "duplicates a recent motif)."
            )
            prompt = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            timeout = request.timeout_seconds
            if timeout is None:
                timeout = 30.0 if request.route in AUTONOMOUS_ROUTES else 15.0
            response = await asyncio.wait_for(
                self.publication.text(
                    event,
                    "qzone_self_review",
                    prompt,
                    instruction,
                    include_private_continuity=False,
                    image_urls=image_urls,
                ),
                timeout=float(timeout),
            )
            if response.get("state") != "acknowledged":
                review_reason = str(response.get("reason", "review_unavailable"))
                resp_state = response.get("state")
                if resp_state == "permission_denied" or review_reason in {
                    "publication_changed",
                    "publication_continuity_changed",
                    "publication_provider_changed",
                }:
                    kind = "authority_changed"
                elif resp_state in {"unknown", "requested"}:
                    kind = "unknown"
                else:
                    kind = "technical_failure"
                logger.warning(
                    "QZone self-review aborted before verdict (route=%s, state=%s, reason=%s)",
                    request.route,
                    resp_state,
                    review_reason,
                )
                return _abort(
                    request,
                    "self_review_aborted",
                    (review_reason,),
                    flags=l1.hard_flags + l1.soft_flags,
                    outcome_kind=kind,
                )
            try:
                verdict = _strict_json_object(response.get("content", "").strip())
            except (ValueError, TypeError) as error:
                logger.warning(
                    "QZone self-review returned invalid JSON (route=%s, err=%s)",
                    request.route,
                    type(error).__name__,
                )
                return _abort(request, "self_review_aborted", (f"review_invalid_json:{error}",),
                              flags=l1.hard_flags + l1.soft_flags)
            required = {"verdict", "revised_text", "media_action", "reason", "checks"}
            if not required <= verdict.keys() or not isinstance(verdict["checks"], dict):
                logger.warning(
                    "QZone self-review returned incomplete JSON (route=%s)",
                    request.route,
                )
                return _abort(request, "self_review_aborted", ("review_incomplete_json",),
                              flags=l1.hard_flags + l1.soft_flags)
            checks = verdict["checks"]
            if any(type(checks.get(key)) is not bool for key in _REVIEW_CHECKS):
                logger.warning(
                    "QZone self-review returned non-boolean checks (route=%s)",
                    request.route,
                )
                return _abort(request, "self_review_aborted", ("review_checks_not_boolean",),
                              flags=l1.hard_flags + l1.soft_flags)
            if verdict["verdict"] == "abort":
                logger.warning(
                    "QZone self-review rejected post at Layer 2 (route=%s)",
                    request.route,
                )
                return _abort(
                    request,
                    "self_review_aborted",
                    (str(verdict["reason"]),),
                    flags=l1.hard_flags + l1.soft_flags,
                    outcome_kind="policy_reject",
                )
            if verdict["verdict"] not in ("approve", "revise"):
                return _abort(request, "self_review_aborted", ("review_invalid_verdict",),
                              flags=l1.hard_flags + l1.soft_flags)
            if verdict["media_action"] not in ("keep", "drop"):
                return _abort(request, "self_review_aborted", ("review_invalid_media_action",),
                              flags=l1.hard_flags + l1.soft_flags)
            all_true = all(checks[key] is True for key in _REVIEW_CHECKS)
            if verdict["verdict"] == "approve":
                if not all_true:
                    return _abort(request, "self_review_aborted", ("review_contradictory_verdict",),
                                  flags=l1.hard_flags + l1.soft_flags)
                if verdict["media_action"] == "drop":
                    next_media = ()
                    post = programmatic_check(
                        request.draft_text, next_media, route=request.route,
                        review_mode=request.review_mode, recent_own_posts=request.recent_own_posts,
                        private_records=request.private_overlap_corpus, media_was_dropped=True,
                        static_caption=request.static_caption,
                    )
                    if post.hard_flags:
                        return _abort(
                            request,
                            "self_review_aborted",
                            post.hard_flags,
                            flags=post.hard_flags,
                            outcome_kind="policy_reject",
                        )
                    return SelfReviewResult(
                        "approve", True, request.draft_text, (), True, 0,
                        (), "approved_media_dropped",
                        l1.hard_flags + l1.soft_flags,
                        media_provenance=(),
                        outcome_kind="approved",
                    )
                return SelfReviewResult(
                    "approve", True, request.draft_text, request.media,
                    request.media_was_dropped, 0, (), "approved_layer2",
                    l1.hard_flags + l1.soft_flags,
                    media_provenance=media_provenance,
                    outcome_kind="approved",
                )
            revised = verdict["revised_text"]
            if not isinstance(revised, str) or not revised.strip() or revised == request.draft_text:
                return _abort(request, "self_review_aborted", ("review_empty_or_unchanged_revision",),
                              flags=l1.hard_flags + l1.soft_flags)
            # Checks describe the original draft; the complete revision is
            # independently checked by Layer 1 below (including privacy/dedup).
            dropped = request.media_was_dropped or verdict["media_action"] == "drop"
            next_media = () if dropped else request.media
            post = programmatic_check(
                revised.strip(), next_media, route=request.route, review_mode="auto",
                recent_own_posts=request.recent_own_posts,
                private_records=request.private_overlap_corpus, media_was_dropped=dropped,
                static_caption=request.static_caption,
            )
            if post.hard_flags or post.soft_flags:
                return _abort(
                    request,
                    "self_review_aborted",
                    ("revision_failed_layer1",) + post.hard_flags + post.soft_flags,
                    flags=post.hard_flags + post.soft_flags,
                    text=revised.strip(),
                    outcome_kind="policy_reject",
                )
            return SelfReviewResult(
                "revise", True, revised.strip(), next_media, dropped, 1,
                (), "approved_revision",
                l1.hard_flags + l1.soft_flags,
                media_provenance=() if dropped else media_provenance,
                outcome_kind="approved",
            )
        except asyncio.TimeoutError:
            logger.warning("QZone self-review timed out (%s)", request.route)
            return _abort(request, "self_review_aborted", ("review_timeout",),
                          flags=l1.hard_flags + l1.soft_flags)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Autonomous publication is fail-closed on provider or decoder failures.
            logger.warning("QZone self-review failed closed (%s)", type(error).__name__)
            return _abort(request, "self_review_aborted", (f"review_error:{type(error).__name__}",),
                          flags=l1.hard_flags + l1.soft_flags)


async def review_qzone_post(
    automation,
    event,
    request: SelfReviewRequest,
) -> SelfReviewResult:
    """Batch B/main.py entrypoint: Layers 1+2, or Layer 1 for literal opt-out.

    Autonomous routes fail closed on provider errors/timeouts. ``literal`` is the
    explicit administrator / human-approved opt-out, never the autonomous default.
    Media referenced by ``final_media`` is already inspected and never regenerated.
    """
    return await HostQzoneSelfReview(automation).review(event, request)


async def check_publication_cooldown(
    session,
    account_id: str,
    cooldown_hours: int = 6,
    now: datetime | None = None,
) -> tuple[bool, str | None]:
    """Batch B/life.py entrypoint: shared Path A/B cooldown over one account."""
    if type(cooldown_hours) is not int or cooldown_hours <= 0:
        raise ValueError("cooldown_hours must be a positive integer")
    request_operation = case(
        (
            func.json_valid(ExternalActionJob.request) == 1,
            func.json_extract(ExternalActionJob.request, "$.operation"),
        ),
        else_=None,
    )
    account_bot_id = case(
        (
            func.json_valid(ExternalActionJob.account) == 1,
            func.json_extract(ExternalActionJob.account, "$[2]"),
        ),
        else_=None,
    )
    statement = (
        select(ExternalActionJob.job_id)
        .where(
            ExternalActionJob.namespace == "qzone",
            or_(
                ExternalActionJob.domain == "publish",
                request_operation == "publish",
            ),
            or_(
                ExternalActionJob.account == str(account_id),
                account_bot_id == str(account_id),
            ),
            ExternalActionJob.state.in_(("acknowledged", "requested", "unknown")),
            ExternalActionJob.created_at >= (now or datetime.now(UTC)).timestamp()
            - cooldown_hours * 3600,
        )
        .limit(1)
    )
    return (
        (True, "recent_qzone_post_cooldown")
        if (await session.execute(statement)).scalar_one_or_none() is not None
        else (False, None)
    )


# Explicit descriptive alias for callers wiring the same shared guard.
check_cross_route_cooldown = check_publication_cooldown
