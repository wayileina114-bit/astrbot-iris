"""K1 TurnView & Single-Entity Core Contracts (Project Iris Ch.00.2 / Ch.02.2).

Pure, immutable, read-only data structures and deterministic helpers that unify
scope resolution, evidence referencing, multi-activity projection, receipt
reconciliation, and view-section freshness without holding external clients or
mutating any prompt text.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

ViewerKind = Literal["owner_private", "friend_private", "group", "system", "unknown"]
SubmissionState = Literal[
    "not_submitted", "submitted", "acknowledged", "rejected", "unknown"
]
ViewSectionState = Literal[
    "loading", "fresh", "empty", "partial", "stale", "unavailable", "forbidden"
]

_VALID_SUBMISSION_STATES = frozenset(
    {"not_submitted", "submitted", "acknowledged", "rejected", "unknown"}
)


@dataclass(frozen=True, slots=True)
class TurnScope:
    """Immutable scope frozen at turn entry; never sourced from untrusted UI params."""

    instance: str
    platform: str
    self_account: str
    resolved_persona: str
    persona_resolution_source: str
    domain: str
    session: str
    actor: str
    viewer_kind: ViewerKind
    owner_verified: bool
    auth_generation: int
    local_zone: str
    turn_id: str

    def cache_partition(self) -> tuple[str, str, str, str, int]:
        """Partition key ensuring private results never cross identity/viewer/auth."""
        return (
            self.domain,
            self.resolved_persona,
            self.viewer_kind,
            self.actor,
            self.auth_generation,
        )

    def allows_visibility(self, visibility: str, *, origin_domain: str = "") -> bool:
        """Fail-closed visibility check for a piece of evidence."""
        vis = str(visibility or "").strip().lower()
        if vis == "public":
            return True
        if vis == "owner_private":
            return self.owner_verified and self.viewer_kind == "owner_private"
        if vis in {"domain_private", "session_private", "private"}:
            return bool(origin_domain) and origin_domain == self.domain
        return False


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """Versioned reference to an authoritative source part (never duplicates body text)."""

    scope: str
    source_id: str
    revision: str
    part: str = "body"
    actor: str = ""
    quoted_actor: str = ""
    event_time: float | None = None
    observed_at: float | None = None
    valid_from: float | None = None
    valid_to: float | None = None
    kind: str = "platform_message"
    certainty: str = "verified"
    visibility: str = "domain_private"
    dependencies: tuple[tuple[str, str, str], ...] = ()

    def origin_key(self) -> tuple[str, str, str]:
        return (self.scope, self.source_id, self.revision)

    def is_effective_at(self, ts: float | None) -> bool:
        if ts is None:
            return True
        if self.valid_from is not None and ts < self.valid_from:
            return False
        if self.valid_to is not None and ts >= self.valid_to:
            return False
        return True


@dataclass(frozen=True, slots=True)
class ActivityView:
    """Co-existing activity projection with audience-separated reference sets."""

    activity_id: str
    revision: str
    started_at: float | None
    last_evidence_at: float | None
    valid_until: float | None
    state: str
    allowed_public_refs: tuple[tuple[str, str], ...] = ()
    owner_only_refs: tuple[tuple[str, str], ...] = ()
    origin: str = "life"

    def project_for(self, scope: TurnScope) -> ActivityView | None:
        """Return an audience-safe copy, dropping owner_only_refs outside owner DM."""
        if scope.owner_verified and scope.viewer_kind == "owner_private":
            return self
        if not self.allowed_public_refs and self.owner_only_refs:
            return None
        return ActivityView(
            activity_id=self.activity_id,
            revision=self.revision,
            started_at=self.started_at,
            last_evidence_at=self.last_evidence_at,
            valid_until=self.valid_until,
            state=self.state,
            allowed_public_refs=self.allowed_public_refs,
            owner_only_refs=(),
            origin=self.origin,
        )


@dataclass(frozen=True, slots=True)
class EffectReceipt:
    """Unified, idempotent effect settlement record mapped from transport receipts."""

    operation_key: str
    attempt_id: str
    target_scope: str
    origin_turn: str
    part_id: str
    submission_state: SubmissionState
    platform_ref: str = ""
    observed_at: float = field(default_factory=time.time)
    reconciled_at: float | None = None
    effect_kind: str = "message"

    def __post_init__(self) -> None:
        if self.submission_state not in _VALID_SUBMISSION_STATES:
            raise ValueError(f"Unsupported submission_state: {self.submission_state}")

    def idempotency_key(self) -> tuple[str, str, str, str]:
        """Dedupe strictly by occurrence/target/part/kind — NEVER by message text."""
        return (self.operation_key, self.target_scope, self.part_id, self.effect_kind)

    @property
    def is_confirmed(self) -> bool:
        return self.submission_state == "acknowledged"

    @property
    def can_blind_retry(self) -> bool:
        """Only explicitly not_submitted items may ever be auto-retried."""
        return self.submission_state == "not_submitted"


@dataclass(frozen=True, slots=True)
class ViewSection:
    """Honest UI/projection freshness envelope."""

    state: ViewSectionState
    observed_at: float | None = None
    last_success_at: float | None = None
    revision: str = ""
    reason_code: str = ""
    source_kind: str = ""

    def clear_on_auth_change(self, *, reason_code: str = "auth_changed") -> ViewSection:
        """Immediately discard cached values on owner switch, revoke, or downgrade."""
        return ViewSection(
            state="forbidden" if reason_code == "forbidden" else "unavailable",
            observed_at=None,
            last_success_at=None,
            revision="",
            reason_code=reason_code,
            source_kind=self.source_kind,
        )


@dataclass(frozen=True, slots=True)
class TurnView:
    """Immutable, auditable read-only snapshot for a single turn (K1)."""

    diag_id: str
    scope: TurnScope
    as_of: float
    purpose: str
    budget: Mapping[str, int]
    input_refs: tuple[EvidenceRef, ...]
    active_activities: tuple[ActivityView, ...]
    freshness: Mapping[str, ViewSection]
    missing_reasons: tuple[str, ...]
    version_set: Mapping[str, str]


def make_diag_id(scope: TurnScope, purpose: str, as_of: float) -> str:
    """Generate a content-free opaque diagnostic ID for per-turn traceability."""
    raw = f"{scope.domain}|{scope.turn_id}|{purpose}|{as_of:.6f}|{uuid.uuid4().hex[:8]}"
    return "tv-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def reconcile_effect_receipt(
    *,
    operation_key: str,
    attempt_id: str,
    target_scope: str,
    origin_turn: str,
    part_id: str,
    raw_state: str,
    platform_ref: str = "",
    effect_kind: str = "message",
    observed_at: float | None = None,
    reconciled_at: float | None = None,
) -> EffectReceipt:
    """Map heterogeneous transport states onto the 5 canonical submission states."""
    norm = str(raw_state or "").strip().lower()
    mapping: dict[str, SubmissionState] = {
        "accepted": "acknowledged",
        "acknowledged": "acknowledged",
        "delivered": "acknowledged",
        "sent": "acknowledged",
        "ok": "acknowledged",
        "completed": "acknowledged",
        "submitted": "submitted",
        "in_flight": "submitted",
        "pending": "submitted",
        "requested": "submitted",
        "not_submitted": "not_submitted",
        "unsent": "not_submitted",
        "cancelled_before_submit": "not_submitted",
        "rejected": "rejected",
        "blocked": "rejected",
        "denied": "rejected",
        "failed_before_submit": "not_submitted",
        "unknown": "unknown",
        "timeout": "unknown",
        "ambiguous": "unknown",
    }
    state: SubmissionState = mapping.get(norm, "unknown")
    return EffectReceipt(
        operation_key=str(operation_key),
        attempt_id=str(attempt_id),
        target_scope=str(target_scope),
        origin_turn=str(origin_turn),
        part_id=str(part_id),
        submission_state=state,
        platform_ref=str(platform_ref or ""),
        observed_at=time.time() if observed_at is None else float(observed_at),
        reconciled_at=reconciled_at,
        effect_kind=str(effect_kind or "message"),
    )


def dedupe_by_origin(
    items: Sequence[Mapping[str, Any]],
    *,
    seen_origins: set[tuple[str, str]] | None = None,
    preserve_explicit_kind: str | None = None,
) -> tuple[list[Mapping[str, Any]], set[tuple[str, str]]]:
    """Deduplicate multi-channel derived items sharing identical underlying source origins.

    Prevents Ch.03.9 self-amplification when one conversation event enters memory,
    reflection, diary, and living snapshot simultaneously, while still allowing
    distinct dates/events or explicitly queried genres through.
    """
    seen: set[tuple[str, str]] = set() if seen_origins is None else set(seen_origins)
    kept: list[Mapping[str, Any]] = []
    for item in items:
        item_kind = str(item.get("kind") or item.get("genre") or "")
        refs = item.get("source_refs")
        origins: list[tuple[str, str]] = []
        if isinstance(refs, Iterable) and not isinstance(refs, (str, bytes, Mapping)):
            for ref in refs:
                if isinstance(ref, Mapping):
                    mid = str(ref.get("message_id") or ref.get("source_id") or "").strip()
                    rev = str(ref.get("revision") or "").strip()
                    if mid:
                        origins.append((mid, rev))
                elif isinstance(ref, (list, tuple)) and len(ref) >= 1:
                    mid = str(ref[0] or "").strip()
                    rev = str(ref[1] or "").strip() if len(ref) >= 2 else ""
                    if mid:
                        origins.append((mid, rev))
        if (
            origins
            and (not preserve_explicit_kind or item_kind != preserve_explicit_kind)
            and all(origin in seen for origin in origins)
        ):
            continue
        kept.append(item)
        seen.update(origins)
    return kept, seen
