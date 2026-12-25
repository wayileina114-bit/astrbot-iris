"""Summarize Qzone patrol outcomes for recurring Cron diagnostics."""

import hashlib
import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

from astrbot.core import logger
from astrbot.core.cron.manager import BasicJobOutcome
from astrbot.core.db.po import QzonePatrolReceipt, QzonePatrolReceiptDetail

_FIELDS = (
    "operation",
    "manual",
    "started_at",
    "finished_at",
    "confirmed",
    "unknown",
    "failed",
    "skipped_unresolved",
    "unreadable",
    "status",
)
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_]{1,80}$")
_VALID_ENTRIES = frozenset({"scheduled", "delayed", "life", "draft", "manual"})
_VALID_OUTBOUND_CHANNELS = frozenset({"comment", "like", "reply"})
_VALID_OUTBOUND_STATES = frozenset(
    {"confirmed", "unknown", "not_submitted", "rejected", "skipped", "failed"}
)
_FUNNEL_KEYS = {
    "upstream": (
        "pages",
        "raw_count",
        "available_count",
        "unique_authors_page_sum",
        "unknown_author_count",
        "invalid_identity_count",
        "unsupported_application_count",
    ),
    "detail": (
        "selected",
        "duplicate_in_slice",
        "unexpected_author",
        "permission_denied",
        "empty_detail",
        "business_rejected",
        "auth_failed",
        "detail_unavailable",
        "repost_context_count",
    ),
    "candidate": (
        "self_skipped",
        "already_commented",
        "source_unavailable",
        "blocked_unresolved_comment",
        "blocked_unresolved_generation",
        "duplicate_same_version",
        "same_cycle_post_attempted",
        "version_updated",
        "selected_for_decision",
        "unique_authors_seen",
        "unknown_author_items",
        "tail_unprocessed",
        "unique_posts",
    ),
    "decision": (
        "invoked",
        "transmitted",
        "skipped",
        "commented",
        "route_unavailable",
        "provider_changed",
        "generation_failed",
        "generation_unknown",
        "provider_attempts",
        "unknown_transmission",
        "pre_submit_source_changed",
        "entered_llm_generate",
        "adapter_guard_passed",
        "entered_adapter",
        "transport_attempted",
        "response_received",
        "valid_result",
        "decision_adopted",
        "reused_receipt",
    ),
    "outbound": (),
}
_OWNER_COUNT_KEYS = (
    "total_seen",
    "commented",
    "liked",
    "like_failed",
    "like_unknown",
    "comment_unknown",
    "comment_failed",
    "comment_not_submitted",
    "model_skipped",
    "detail_unreadable",
    "blocked",
    "pre_submit_failed",
    "pre_submit_source_changed",
    "provider_unknown",
    "returned_unread_tail",
)
_OWNER_STATES = frozenset(
    {
        "no_usable_observation",
        "identity_undetermined",
        "not_seen_in_scanned_range",
        "returned_unread_tail",
        "returned_detail_unreadable",
        "blocked_or_unreadable",
        "pre_submit_source_changed",
        "not_sent_to_provider",
        "provider_transmission_unknown",
        "model_skipped",
        "action_outcome",
        "mixed_outcomes",
    }
)
_OWNER_ACTION_STATES = frozenset(
    {
        "acknowledged",
        "unknown",
        "requested",
        "not_submitted",
        "rejected",
        "skipped",
        "failed",
        "permission_denied",
        "unavailable",
    }
)
_OWNER_LABELS = {
    "no_usable_observation": "本轮没有可用观察",
    "identity_undetermined": "身份未确定",
    "not_seen_in_scanned_range": "已读范围未出现",
    "returned_unread_tail": "好友流返回，未走到处理该项",
    "returned_detail_unreadable": "已返回，详情不可读",
    "blocked_or_unreadable": "不可读或已阻断",
    "pre_submit_source_changed": "提交前来源变化",
    "not_sent_to_provider": "未送入提供商请求",
    "provider_transmission_unknown": "传输结果未知",
    "model_skipped": "她选择不参与",
    "action_outcome": "已记录外发结果",
    "mixed_outcomes": "存在混合结果",
}
_DETAIL_INT_KEYS = (
    "commented",
    "liked",
    "replied",
    "published",
    "unique_posts",
    "confirmed_posts",
    "metric_version",
    "not_submitted",
    "uploaded_count",
)
_DETAIL_CODE_KEYS = ("stop_reason", "error_code", "reason", "stage")


def _safe_code(value) -> str:
    if isinstance(value, str) and _SAFE_CODE_RE.fullmatch(value):
        return value
    return ""


def _non_neg_int(value) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def _sanitize_reasons(raw) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, int] = {}
    for key, val in raw.items():
        code = _safe_code(key)
        count = _non_neg_int(val)
        if code and count is not None and count > 0:
            cleaned[code] = count
    ordered = sorted(cleaned.items(), key=lambda item: (-item[1], item[0]))[:4]
    return dict(ordered)


def _sanitize_outbound(raw) -> dict[str, dict[str, int]]:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, dict[str, int]] = {}
    for channel, bucket in raw.items():
        if channel not in _VALID_OUTBOUND_CHANNELS or not isinstance(bucket, dict):
            continue
        inner: dict[str, int] = {}
        for state, val in bucket.items():
            count = _non_neg_int(val)
            if state in _VALID_OUTBOUND_STATES and count is not None and count > 0:
                inner[state] = count
        if inner:
            cleaned[channel] = inner
    return cleaned


def _sanitize_funnel(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict = {}
    for layer, allowed_keys in _FUNNEL_KEYS.items():
        data = raw.get(layer)
        if not isinstance(data, dict):
            continue
        if layer == "outbound":
            sanitized_out = _sanitize_outbound(data)
            if sanitized_out:
                cleaned["outbound"] = sanitized_out
            continue
        layer_out: dict[str, int] = {}
        for key in allowed_keys:
            count = _non_neg_int(data.get(key))
            if count is not None:
                layer_out[key] = count
        if layer_out:
            cleaned[layer] = layer_out
    return cleaned


def _sanitize_owner_counts(raw) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, int] = {}
    for key in _OWNER_COUNT_KEYS:
        count = _non_neg_int(raw.get(key))
        if count is not None:
            cleaned[key] = count
    return cleaned


def _sanitize_owner_visibility(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    state = raw.get("state")
    if state not in _OWNER_STATES:
        return None
    result: dict = {"state": state}
    raw_label = raw.get("label")
    if (
        isinstance(raw_label, str)
        and raw_label
        and len(raw_label) <= 120
        and "看过" not in raw_label
        and "\n" not in raw_label
        and "\r" not in raw_label
    ):
        result["label"] = raw_label
    else:
        result["label"] = _OWNER_LABELS[state]
    if raw.get("identity_status") in {"unbound", "ambiguous", "resolved"}:
        result["identity_status"] = raw["identity_status"]
    if type(raw.get("more_possible")) is bool:
        result["more_possible"] = raw["more_possible"]
    reason = _safe_code(raw.get("reason"))
    if reason:
        result["reason"] = reason
    if raw.get("comment_state") in _OWNER_ACTION_STATES:
        result["comment_state"] = raw["comment_state"]
    if raw.get("like_state") in _OWNER_ACTION_STATES:
        result["like_state"] = raw["like_state"]
    counts = _sanitize_owner_counts(raw.get("counts"))
    if counts:
        result["counts"] = counts
    reasons = _sanitize_reasons(raw.get("reasons"))
    if reasons:
        result["reasons"] = reasons
    return result


def _sanitize_detail(raw) -> dict:
    """Keep only allowlisted, content-free diagnostics safe for DB and admin API."""
    if not isinstance(raw, dict):
        return {}
    cleaned: dict = {}
    for key in _DETAIL_INT_KEYS:
        count = _non_neg_int(raw.get(key))
        if count is not None:
            cleaned[key] = count
    for key in _DETAIL_CODE_KEYS:
        code = _safe_code(raw.get(key))
        if code:
            cleaned[key] = code
    entry = raw.get("entry")
    if entry in _VALID_ENTRIES:
        cleaned["entry"] = entry
    for flag in ("has_samples", "publish_started", "is_draft", "confirmed_posts_complete"):
        if type(raw.get(flag)) is bool:
            cleaned[flag] = raw[flag]
    outbound = _sanitize_outbound(raw.get("outbound"))
    if outbound:
        cleaned["outbound"] = outbound
    funnel = _sanitize_funnel(raw.get("funnel"))
    if funnel:
        cleaned["funnel"] = funnel
    owner_vis = _sanitize_owner_visibility(raw.get("owner_visibility"))
    if owner_vis is not None:
        cleaned["owner_visibility"] = owner_vis
    reasons = _sanitize_reasons(raw.get("reasons"))
    if reasons:
        cleaned["reasons"] = reasons
    return cleaned


def _format_owner_counts_label(counts: dict[str, int]) -> str:
    parts: list[str] = []
    if counts.get("commented", 0) > 0:
        parts.append(f"已评 {counts['commented']}")
    if counts.get("liked", 0) > 0:
        parts.append(f"点赞 {counts['liked']}")
    if counts.get("model_skipped", 0) > 0:
        parts.append(f"主动跳过 {counts['model_skipped']}")
    if counts.get("detail_unreadable", 0) > 0:
        parts.append(f"已返回，详情不可读 {counts['detail_unreadable']}")
    if counts.get("pre_submit_source_changed", 0) > 0:
        parts.append(f"提交前来源变化 {counts['pre_submit_source_changed']}")
    if counts.get("provider_unknown", 0) > 0:
        parts.append(f"传输结果未知 {counts['provider_unknown']}")
    if counts.get("comment_unknown", 0) > 0:
        parts.append(f"评论待核对 {counts['comment_unknown']}")
    if counts.get("comment_failed", 0) > 0:
        parts.append(f"评论失败 {counts['comment_failed']}")
    if counts.get("comment_not_submitted", 0) > 0:
        parts.append(f"未提交 {counts['comment_not_submitted']}")
    if counts.get("like_unknown", 0) > 0:
        parts.append(f"赞待核对 {counts['like_unknown']}")
    if counts.get("like_failed", 0) > 0:
        parts.append(f"赞失败 {counts['like_failed']}")
    if counts.get("blocked", 0) > 0:
        parts.append(f"已阻断 {counts['blocked']}")
    if counts.get("pre_submit_failed", 0) > 0:
        parts.append(f"提交前失败 {counts['pre_submit_failed']}")
    if counts.get("returned_unread_tail", 0) > 0:
        parts.append(f"好友流返回，未处理 {counts['returned_unread_tail']}")
    return "，".join(parts)


@dataclass(frozen=True)
class PatrolOutcome(BasicJobOutcome):
    """Keep the recurring job lifecycle separate from individual external effects."""

    receipt: dict = field(default_factory=dict)
    action_job_id: str | None = None


def patrol_audience(domain):
    """Return the account and persona identity used by the local draft reviewer.

    Args:
        domain: Authenticated service or administrator domain.

    Returns:
        A content-free account/persona key, independent of the reviewer window.
    """
    parts = json.loads(domain)
    if (
        not isinstance(parts, list)
        or len(parts) != 6
        or not all(isinstance(x, str) and x for x in parts[:4])
    ):
        raise ValueError("Missing patrol audience")
    return hashlib.sha256(
        json.dumps(parts[:4], separators=(",", ":")).encode()
    ).hexdigest()


async def persist_patrol_receipt(
    database,
    audience: str,
    base_receipt: dict,
    detail: dict | None = None,
) -> bool:
    """Persist base receipt and optional paired detail without breaking old schemas.

    The base row in ``qzone_patrol_receipts`` is always written first with the
    monotonic ``started_at <= new.started_at`` guard. Only when that write wins
    do we update ``qzone_patrol_receipt_details`` inside a savepoint so a
    missing detail table/column or partial write failure never loses the base
    receipt or allows stale details from an older run to match the newer row.
    """
    clean_detail = _sanitize_detail(detail) if isinstance(detail, dict) else {}
    stmt = insert(QzonePatrolReceipt).values(audience=audience, **base_receipt)
    try:
        async with database.get_db() as session:
            result = await session.execute(
                stmt.on_conflict_do_update(
                    index_elements=["audience", "operation", "manual"],
                    set_=base_receipt,
                    where=QzonePatrolReceipt.started_at <= base_receipt["started_at"],
                )
            )
            base_won = (result.rowcount or 0) > 0
            if base_won:
                try:
                    async with session.begin_nested():
                        if clean_detail:
                            detail_values = {
                                "audience": audience,
                                "operation": base_receipt["operation"],
                                "manual": base_receipt["manual"],
                                "started_at": base_receipt["started_at"],
                                "finished_at": base_receipt["finished_at"],
                                "detail_json": json.dumps(
                                    clean_detail,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            }
                            d_stmt = insert(QzonePatrolReceiptDetail).values(
                                **detail_values
                            )
                            await session.execute(
                                d_stmt.on_conflict_do_update(
                                    index_elements=["audience", "operation", "manual"],
                                    set_={
                                        "started_at": detail_values["started_at"],
                                        "finished_at": detail_values["finished_at"],
                                        "detail_json": detail_values["detail_json"],
                                    },
                                    where=QzonePatrolReceiptDetail.started_at
                                    <= detail_values["started_at"],
                                )
                            )
                        else:
                            await session.execute(
                                delete(QzonePatrolReceiptDetail).where(
                                    QzonePatrolReceiptDetail.audience == audience,
                                    QzonePatrolReceiptDetail.operation
                                    == base_receipt["operation"],
                                    QzonePatrolReceiptDetail.manual
                                    == base_receipt["manual"],
                                )
                            )
                except (SQLAlchemyError, TypeError, ValueError) as exc:
                    # Old schemas without detail table/columns or partial write
                    # failures roll back only the savepoint; exact timestamp
                    # matching on read prevents stale details from attaching.
                    logger.warning(
                        "Qzone patrol detail unavailable (%s)", type(exc).__name__
                    )
            await session.commit()
            return base_won
    except (
        SQLAlchemyError,
        OSError,
        ValueError,
        TypeError,
        AttributeError,
    ) as exc:
        # Receipt storage must not resubmit an external action.
        logger.warning(
            "Qzone patrol receipt unavailable (%s)", type(exc).__name__
        )
        return False


async def read_patrol_receipts(
    session,
    domain,
    *,
    include_owner_visibility: bool = True,
):
    """Read the latest results for the already authorized local account.

    Args:
        session: Current dashboard or administrator database transaction.
        domain: The host-derived account and persona, never a browser parameter.
        include_owner_visibility: Include aggregate owner visibility when the
            caller has already verified owner-scoped management authorization.

    Returns:
        Counts and times without post details, or None if storage is unavailable.
    """
    try:
        audience = patrol_audience(domain)
        rows = (
            await session.scalars(
                select(QzonePatrolReceipt)
                .where(QzonePatrolReceipt.audience == audience)
                .order_by(QzonePatrolReceipt.finished_at.desc())
            )
        ).all()
    except (SQLAlchemyError, ValueError, TypeError) as exc:
        logger.warning("Qzone patrol history unavailable (%s)", type(exc).__name__)
        return None

    details_by_key: dict[tuple[str, bool], QzonePatrolReceiptDetail] = {}
    if rows:
        try:
            detail_rows = (
                await session.scalars(
                    select(QzonePatrolReceiptDetail).where(
                        QzonePatrolReceiptDetail.audience == audience
                    )
                )
            ).all()
            for drow in detail_rows:
                details_by_key[(drow.operation, bool(drow.manual))] = drow
        except SQLAlchemyError as exc:
            # Backward-compatible read on old DBs lacking the detail table/columns.
            logger.warning(
                "Qzone patrol detail history unavailable (%s)", type(exc).__name__
            )

    results = []
    for row in rows:
        item = {k: getattr(row, k) for k in _FIELDS}
        drow = details_by_key.get((row.operation, bool(row.manual)))
        if (
            drow is not None
            and drow.started_at == row.started_at
            and drow.finished_at == row.finished_at
            and isinstance(drow.detail_json, str)
            and drow.detail_json
        ):
            try:
                parsed = json.loads(drow.detail_json)
            except (TypeError, ValueError):
                parsed = None
            sanitized = _sanitize_detail(parsed)
            if not include_owner_visibility:
                sanitized.pop("owner_visibility", None)
            item.update(sanitized)
        results.append(item)
    return results


class PatrolFailure(RuntimeError):
    """A patrol completed with incomplete or failed effects."""


def classify_owner_visibility(
    *,
    run_executed: bool,
    feed_failed: bool,
    owner_identity_status: str,
    seen_in_raw: bool = False,
    reached: bool = False,
    has_more: bool | None = None,
    tail_unprocessed: int = 0,
    pagination_state: str = "",
    block_reason: str | None = None,
    provider_received: bool | None = None,
    model_skipped: bool = False,
    comment_state: str | None = None,
    like_state: str | None = None,
    post_counts: dict | None = None,
    post_outcomes: list[dict] | None = None,
    pre_submit_source_changed: bool = False,
) -> dict:
    """Classify owner post visibility in strict spec order without leaking IDs.

    Args:
        run_executed: Whether the patrol cycle executed at all.
        feed_failed: Whether the upstream feed request failed.
        owner_identity_status: One of ``resolved``, ``unbound``, ``ambiguous``.
        seen_in_raw: Whether an authentic owner post appeared in fetched pages.
        reached: Whether the patrol loop reached processing that post.
        has_more: Upstream continuation indicator (True/False/None).
        tail_unprocessed: Number of known fetched items left unprocessed.
        pagination_state: Last pagination state from the feed layer.
        block_reason: Controlled reason if unreadable/blocked/already_commented.
        provider_received: Three-state signal (True/False/None=unknown).
        model_skipped: Whether the model returned a valid skip decision.
        comment_state: Final state of the comment effect, if attempted.
        like_state: Final state of the optional like effect, if attempted.
        post_counts: Optional order-independent per-run owner post tally.
        post_outcomes: Optional per-post sanitized outcome entries (never IDs).
        pre_submit_source_changed: True when evidence changed before model call.

    Returns:
        A content-free aggregate verdict dict safe for owner-scoped diagnostics.
    """
    if not run_executed or feed_failed:
        return {
            "state": "no_usable_observation",
            "label": "本轮没有可用观察",
        }
    if owner_identity_status != "resolved":
        return {
            "state": "identity_undetermined",
            "label": "身份未确定",
            "identity_status": (
                owner_identity_status
                if owner_identity_status in {"unbound", "ambiguous"}
                else "unbound"
            ),
        }

    counts = _sanitize_owner_counts(post_counts)
    reasons_counter: Counter[str] = Counter()
    if isinstance(post_outcomes, list):
        for entry in post_outcomes:
            if isinstance(entry, dict):
                code = _safe_code(entry.get("reason"))
                if code:
                    reasons_counter[code] += 1
    safe_reasons = _sanitize_reasons(dict(reasons_counter))

    if counts and (
        counts.get("total_seen", 0) > 0
        or sum(v for k, v in counts.items() if k != "total_seen") > 0
    ):
        outcome_buckets = [
            key
            for key in (
                "commented",
                "model_skipped",
                "detail_unreadable",
                "pre_submit_source_changed",
                "provider_unknown",
                "comment_unknown",
                "comment_failed",
                "comment_not_submitted",
                "blocked",
                "pre_submit_failed",
                "returned_unread_tail",
            )
            if counts.get(key, 0) > 0
        ]
        summary_label = _format_owner_counts_label(counts)
        if len(outcome_buckets) > 1:
            verdict = {
                "state": "mixed_outcomes",
                "label": summary_label or "存在混合结果",
                "counts": counts,
            }
        elif outcome_buckets == ["commented"]:
            verdict = {
                "state": "action_outcome",
                "label": summary_label or "已记录外发结果",
                "comment_state": "acknowledged",
                **(
                    {"like_state": "acknowledged"}
                    if counts.get("liked", 0) > 0
                    else {}
                ),
                "counts": counts,
            }
        elif outcome_buckets == ["model_skipped"]:
            verdict = {
                "state": "model_skipped",
                "label": summary_label or "她选择不参与",
                "counts": counts,
            }
        elif outcome_buckets == ["detail_unreadable"]:
            verdict = {
                "state": "returned_detail_unreadable",
                "label": "已返回，详情不可读",
                "counts": counts,
            }
        elif outcome_buckets == ["pre_submit_source_changed"]:
            verdict = {
                "state": "pre_submit_source_changed",
                "label": "提交前来源变化",
                "reason": "comment_evidence_changed",
                "counts": counts,
            }
        elif outcome_buckets == ["provider_unknown"]:
            verdict = {
                "state": "provider_transmission_unknown",
                "label": "传输结果未知",
                "counts": counts,
            }
        elif outcome_buckets == ["returned_unread_tail"]:
            verdict = {
                "state": "returned_unread_tail",
                "label": "好友流返回，未走到处理该项",
                "counts": counts,
            }
        elif outcome_buckets == ["blocked"]:
            verdict = {
                "state": "blocked_or_unreadable",
                "label": summary_label or "不可读或已阻断",
                "counts": counts,
            }
        elif outcome_buckets == ["pre_submit_failed"]:
            verdict = {
                "state": "not_sent_to_provider",
                "label": summary_label or "未送入提供商请求",
                "counts": counts,
            }
        else:
            verdict = {
                "state": "action_outcome",
                "label": summary_label or "已记录外发结果",
                "counts": counts,
            }
        if safe_reasons:
            verdict["reasons"] = safe_reasons
        return verdict

    if not seen_in_raw:
        if (
            has_more is True
            or tail_unprocessed > 0
            or pagination_state in {"continuable", "missing_cursor", "unknown"}
        ):
            return {
                "state": "not_seen_in_scanned_range",
                "label": "已读范围未出现",
                "more_possible": True,
            }
        return {
            "state": "not_seen_in_scanned_range",
            "label": "已读范围未出现",
            "more_possible": False,
        }
    if not reached:
        return {
            "state": "returned_unread_tail",
            "label": "好友流返回，未走到处理该项",
        }
    if pre_submit_source_changed or block_reason == "comment_evidence_changed":
        return {
            "state": "pre_submit_source_changed",
            "label": "提交前来源变化",
            "reason": "comment_evidence_changed",
        }
    if block_reason == "detail_unavailable":
        return {
            "state": "returned_detail_unreadable",
            "label": "已返回，详情不可读",
            "reason": "detail_unavailable",
        }
    if block_reason:
        safe_reason = _safe_code(block_reason) or "other"
        return {
            "state": "blocked_or_unreadable",
            "label": "不可读或已阻断",
            "reason": safe_reason,
        }
    if provider_received is False:
        return {
            "state": "not_sent_to_provider",
            "label": "未送入提供商请求",
        }
    if model_skipped:
        return {
            "state": "model_skipped",
            "label": "她选择不参与",
        }
    if comment_state or like_state:
        return {
            "state": "action_outcome",
            "label": "已记录外发结果",
            **({"comment_state": comment_state} if comment_state else {}),
            **({"like_state": like_state} if like_state else {}),
        }
    return {
        "state": "provider_transmission_unknown",
        "label": "传输结果未知",
    }


class PatrolSummary:
    """Count settled effects independently from the recurring cron definition."""

    def __init__(self, service=None, event=None):
        self.started_at = time.time()
        self.authority = getattr(getattr(service, "context", None), "companion", None)
        self.audience = None
        if callable(getattr(self.authority, "domain", None)):
            try:
                self.audience = patrol_audience(self.authority.domain(event))
            except (TypeError, ValueError, AttributeError):
                pass
        self.counts = Counter()
        self.reasons = Counter()
        self.outbound = {
            "comment": Counter(),
            "like": Counter(),
            "reply": Counter(),
        }
        self._effect_post_keys: set = set()
        self._confirmed_post_keys: set = set()
        self._confirmed_missing_post_key: bool = False
        self._attempted_post_keys: set = set()
        self.funnel: dict = {}
        self.stop_reason: str = ""
        self.owner_visibility: dict | None = None
        self.entry: str = ""

    def record_effect(self, channel: str, outcome, *, post_key=None):
        """Track outbound comment, like, and reply outcomes separately."""
        bucket = self.outbound.get(channel)
        if bucket is None:
            return
        hashable_key = None
        if post_key is not None:
            try:
                hash(post_key)
            except TypeError:
                pass
            else:
                hashable_key = post_key
                self._effect_post_keys.add(post_key)
        if not isinstance(outcome, dict):
            bucket["failed"] += 1
            if hashable_key is not None:
                self._attempted_post_keys.add(hashable_key)
            return
        state = outcome.get("state")
        if state == "acknowledged":
            bucket["confirmed"] += 1
            if hashable_key is not None:
                self._confirmed_post_keys.add(hashable_key)
                self._attempted_post_keys.add(hashable_key)
            else:
                self._confirmed_missing_post_key = True
        elif state in {"unknown", "requested"}:
            bucket["unknown"] += 1
            if hashable_key is not None:
                self._attempted_post_keys.add(hashable_key)
        elif state == "not_submitted":
            bucket["not_submitted"] += 1
        elif state == "rejected":
            bucket["rejected"] += 1
            if hashable_key is not None:
                self._attempted_post_keys.add(hashable_key)
        elif state == "skipped":
            bucket["skipped"] += 1
        else:
            bucket["failed"] += 1
            if hashable_key is not None:
                self._attempted_post_keys.add(hashable_key)

    def record(self, outcome):
        if not isinstance(outcome, dict):
            outcome = {}
        raw_state, raw_reason = outcome.get("state"), outcome.get("reason")
        state = raw_state if isinstance(raw_state, str) else None
        reason = raw_reason if isinstance(raw_reason, str) else None
        if state == "acknowledged":
            self.counts["confirmed"] += 1
            return
        if state == "skipped" and reason == "detail_unavailable":
            self.counts["unreadable"] += 1
        if state == "skipped" or reason in {
            "already_commented",
            "reply_already_acknowledged",
            "comment_not_eligible",
        }:
            return
        if reason in {
            "unresolved_comment",
            "unresolved_comment_generation",
            "reply_result_unknown",
            "reply_generation_unknown",
        }:
            self.counts["skipped_unresolved"] += 1
        elif state in {"unknown", "requested"}:
            self.counts["unknown"] += 1
        else:
            self.counts["failed"] += 1
        label = (
            raw_reason
            if raw_reason not in (None, "")
            else (raw_state if raw_state not in (None, "") else "missing_outcome")
        )
        if isinstance(label, str) and _SAFE_CODE_RE.fullmatch(label):
            self.reasons[label] += 1
        else:
            self.reasons["other"] += 1

    def _build_detail_snapshot(self, operation: str, *, manual: bool = False) -> dict:
        """Derive one canonical content-free detail dict for DB and API."""
        detail: dict = {}
        outbound_dict = {k: dict(v) for k, v in self.outbound.items() if v}
        if outbound_dict:
            detail["outbound"] = outbound_dict
        if self.outbound["comment"]:
            detail["commented"] = self.outbound["comment"]["confirmed"]
        if self.outbound["like"]:
            detail["liked"] = self.outbound["like"]["confirmed"]
        if self.outbound["reply"]:
            detail["replied"] = self.outbound["reply"]["confirmed"]
        if self._confirmed_post_keys or self._effect_post_keys or any(self.outbound.values()):
            confirmed_count = len(self._confirmed_post_keys)
            detail["confirmed_posts"] = confirmed_count
            detail["confirmed_posts_complete"] = not self._confirmed_missing_post_key
            detail["metric_version"] = 2
            detail["unique_posts"] = confirmed_count
        if self.stop_reason:
            detail["stop_reason"] = self.stop_reason
        if self.entry:
            detail["entry"] = self.entry
        elif manual:
            detail["entry"] = "manual"
        elif operation in {"comment", "reply"}:
            detail["entry"] = "scheduled"
        if self.reasons:
            detail["reasons"] = dict(self.reasons.most_common(4))
        funnel = _sanitize_funnel(self.funnel)
        if funnel:
            detail["funnel"] = funnel
            up = funnel.get("upstream", {})
            cand = funnel.get("candidate", {})
            detail["has_samples"] = bool(
                up.get("raw_count", 0) > 0
                or cand.get("selected_for_decision", 0) > 0
                or bool(self._effect_post_keys)
                or self.counts["confirmed"] > 0
            )
        elif self.counts["confirmed"] > 0 or self._effect_post_keys:
            detail["has_samples"] = True
        if self.owner_visibility is not None:
            owner_vis = _sanitize_owner_visibility(self.owner_visibility)
            if owner_vis is not None:
                detail["owner_visibility"] = owner_vis
        return _sanitize_detail(detail)

    async def finish(self, event, operation, *, manual=False):
        """Settle counters without changing retry ownership of individual effects.

        Args:
            event: Actual occurrence or manual scan, rechecked at completion.
            operation: Comment or reply patrol.
            manual: Whether the operator requested this scan.

        Returns:
            A job outcome carrying the exact count of confirmed and unsettled actions.

        Raises:
            PatrolFailure: This occurrence made a failed or uncertain request.
        """
        current = self.current_run_error(operation)
        if current:
            status = "incomplete"
        elif self.partial_success:
            status = "partial_success"
        elif self.only_preexisting_unresolved:
            status = "sticky_unresolved"
        elif self.counts["unreadable"]:
            status = "partial_read"
        else:
            status = "confirmed" if self.counts["confirmed"] else "no_action"
        finished_at = time.time()
        base_receipt = dict(
            operation=operation,
            manual=manual,
            status=status,
            started_at=self.started_at,
            finished_at=finished_at,
            **{
                key: self.counts[key]
                for key in (
                    "confirmed",
                    "unknown",
                    "failed",
                    "skipped_unresolved",
                    "unreadable",
                )
            },
        )
        detail = self._build_detail_snapshot(operation, manual=manual)
        if current and self.reasons:
            first_reason = self.reasons.most_common(1)[0][0]
            detail.setdefault("error_code", first_reason)
        detail = _sanitize_detail(detail)
        receipt = {**base_receipt, **detail}
        if self.audience:
            try:
                if patrol_audience(self.authority.domain(event)) == self.audience:
                    await persist_patrol_receipt(
                        self.authority.database,
                        self.audience,
                        base_receipt,
                        detail,
                    )
            except (
                SQLAlchemyError,
                OSError,
                ValueError,
                TypeError,
                AttributeError,
            ) as exc:
                # Receipt storage must not resubmit an external action.
                logger.warning(
                    "Qzone patrol receipt unavailable (%s)", type(exc).__name__
                )
        # Drop temporary post keys after settlement.
        self._effect_post_keys.clear()
        self._confirmed_post_keys.clear()
        self._attempted_post_keys.clear()
        self._confirmed_missing_post_key = False
        if current and not manual:
            raise PatrolFailure(current)
        if self.partial_success or self.only_preexisting_unresolved:
            logger.warning(
                "Qzone %s patrol completed with pre-existing unresolved items "
                "(status=%s, confirmed=%d, unknown=%d, failed=%d, "
                "skipped_unresolved=%d, reasons=%s)",
                operation,
                status,
                base_receipt["confirmed"],
                base_receipt["unknown"],
                base_receipt["failed"],
                base_receipt["skipped_unresolved"],
                self.summary_dict()["reasons"],
            )
        if manual and self.counts["failed"]:
            return PatrolOutcome("failed", error=current, receipt=receipt)
        unresolved = self.counts["unknown"] or self.preexisting_unresolved
        return PatrolOutcome(
            "unknown" if manual and unresolved else "completed", receipt=receipt
        )

    @property
    def current_run_failures(self) -> int:
        return self.counts["unknown"] + self.counts["failed"]

    @property
    def preexisting_unresolved(self) -> int:
        return self.counts["skipped_unresolved"]

    @property
    def partial_success(self) -> bool:
        return (
            self.counts["confirmed"] > 0
            and self.current_run_failures == 0
            and self.preexisting_unresolved > 0
        )

    @property
    def only_preexisting_unresolved(self) -> bool:
        return (
            self.counts["confirmed"] == 0
            and self.current_run_failures == 0
            and self.preexisting_unresolved > 0
        )

    def summary_dict(self) -> dict:
        result = {
            "confirmed": self.counts["confirmed"],
            "unknown": self.counts["unknown"],
            "failed": self.counts["failed"],
            "skipped_unresolved": self.counts["skipped_unresolved"],
            "unreadable": self.counts["unreadable"],
            "current_run_failures": self.current_run_failures,
            "preexisting_unresolved": self.preexisting_unresolved,
            "partial_success": self.partial_success,
            "only_preexisting_unresolved": self.only_preexisting_unresolved,
            "reasons": dict(self.reasons.most_common(4)),
            "outbound": {k: dict(v) for k, v in self.outbound.items() if v},
        }
        if self._confirmed_post_keys or self._effect_post_keys:
            result["confirmed_posts"] = len(self._confirmed_post_keys)
            result["confirmed_posts_complete"] = not self._confirmed_missing_post_key
            result["metric_version"] = 2
            result["unique_posts"] = len(self._confirmed_post_keys)
        if self.stop_reason:
            result["stop_reason"] = self.stop_reason
        if self.funnel:
            result["funnel"] = self.funnel
        if self.owner_visibility is not None:
            result["owner_visibility"] = self.owner_visibility
        return result

    def format_summary(self, operation: str) -> str:
        counts = ", ".join(
            f"{key}={self.counts[key]}"
            for key in ("confirmed", "unknown", "failed", "skipped_unresolved")
        )
        reasons = ", ".join(
            f"{reason}={count}" for reason, count in self.reasons.most_common(4)
        )
        return (
            f"Qzone {operation} patrol: {counts} ({reasons})"
            if reasons
            else f"Qzone {operation} patrol: {counts}"
        )

    def current_run_error(self, operation: str) -> str:
        return self.error(operation, include_preexisting=False)

    def error(self, operation, *, include_preexisting: bool = True):
        keys = (
            ("unknown", "failed", "skipped_unresolved")
            if include_preexisting
            else ("unknown", "failed")
        )
        if not any(self.counts[key] for key in keys):
            return ""
        return self.format_summary(operation)
