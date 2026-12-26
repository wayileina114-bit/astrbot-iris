"""Preview and hand off opt-in owner-private impulses."""

import asyncio
import inspect
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from typing import Any, Literal
from uuid import uuid4

from ..owner_share_choice import ArtworkChoice
from .vitality_events import FACT_LABELS, IMPULSE_TTL, Impulse, VitalityEventStore

logger = logging.getLogger(__name__)

ShareTransportStatus = Literal["not_sent", "accepted", "unknown", "preempted"]
_DAILY_ATTEMPT_CAP = 1


@dataclass(frozen=True)
class ShareTransportReceipt:
    """One adapter's report of an owner-private handoff."""

    status: ShareTransportStatus
    protocol_message_id: str = ""
    verified_route: str = ""
    detail: str = ""


def parse_onebot_private_receipt(
    raw_result: Any, *, verified_route: str
) -> ShareTransportReceipt:
    """Extract an acceptance from a OneBot private-send response.

    Args:
        raw_result: Result of the adapter's private send call.
        verified_route: Route verified by the calling adapter.

    Returns:
        A receipt carrying the protocol message ID when one is confirmed.
    """
    if isinstance(raw_result, Mapping):
        payload = raw_result
        if {"data", "status", "retcode"}.intersection(raw_result):
            retcode = raw_result.get("retcode", 0)
            if raw_result.get("status") != "ok" or type(retcode) is not int or retcode:
                return ShareTransportReceipt("unknown", verified_route=verified_route)
            payload = raw_result.get("data")
        if isinstance(payload, Mapping):
            message_id = payload.get("message_id")
            if type(message_id) is int or isinstance(message_id, str):
                if protocol_message_id := str(message_id).strip():
                    return ShareTransportReceipt(
                        "accepted", protocol_message_id, verified_route
                    )
    return ShareTransportReceipt("unknown", verified_route=verified_route)


def has_active_owner_turn(
    hooks: Any,
    owner_ids: Iterable[str] | None = None,
) -> bool:
    """Return True only when an owner-DM turn is actively running or settling afterglow."""
    if getattr(hooks, "_afterglow_pending", None):
        return True
    try:
        from astrbot.core.pipeline.process_stage.follow_up import _ACTIVE_AGENT_RUNNERS
    except Exception:
        return False
    owners = {str(item).strip() for item in (owner_ids or ()) if str(item).strip()}
    for runner in list(_ACTIVE_AGENT_RUNNERS.values()):
        event = getattr(
            getattr(getattr(runner, "run_context", None), "context", None),
            "event",
            None,
        )
        if event is None:
            continue
        is_private = getattr(event, "is_private_chat", None)
        if callable(is_private):
            try:
                if not is_private():
                    continue
            except Exception:
                continue
        if not owners:
            return True
        get_sender = getattr(event, "get_sender_id", None)
        if callable(get_sender):
            try:
                if str(get_sender()).strip() in owners:
                    return True
            except Exception:
                continue
    return False


def _gate_reasons(
    *,
    enabled: bool,
    quiet_active: bool,
    active_owner_turn: bool,
    target_is_verified_owner_dm: bool,
    adapter_supports_receipt: bool,
) -> list[str]:
    return [
        reason
        for blocked, reason in (
            (enabled is not True, "disabled"),
            (quiet_active is not False, "quiet_active"),
            (active_owner_turn is not False, "active_owner_turn"),
            (target_is_verified_owner_dm is not True, "unverified_owner_dm"),
            (adapter_supports_receipt is not True, "adapter_no_receipt"),
        )
        if blocked
    ]


def preview_owner_share(
    persona_id: str,
    *,
    enabled: bool = False,
    quiet_active: bool = False,
    active_owner_turn: bool = False,
    target_is_verified_owner_dm: bool = False,
    adapter_supports_receipt: bool = False,
    local_date: str,
    now_ts: float,
    dream_prefix: str | None = None,
    owner_domain_hash: str | None = None,
    event_store: VitalityEventStore | None = None,
) -> dict[str, Any]:
    """Read the current daily budget and the oldest pending candidate.

    Args:
        persona_id: Persona whose queue to inspect.
        enabled: Whether the owner has opted in.
        quiet_active: Whether quiet hours are in effect.
        active_owner_turn: Whether the owner turn is active.
        target_is_verified_owner_dm: Whether the target is a verified owner DM.
        adapter_supports_receipt: Whether the adapter supplies protocol receipts.
        local_date: Owner-local date in YYYY-MM-DD format.
        now_ts: Current UTC timestamp in seconds.
        event_store: Optional store for the persona's impulse queue.

    Returns:
        Sanitized candidate metadata and eligibility for the supplied policy.
    """
    reasons = _gate_reasons(
        enabled=enabled,
        quiet_active=quiet_active,
        active_owner_turn=active_owner_turn,
        target_is_verified_owner_dm=target_is_verified_owner_dm,
        adapter_supports_receipt=adapter_supports_receipt,
    )
    store = VitalityEventStore() if event_store is None else event_store
    candidate = None
    attempts = 0
    row = None
    leased = False
    try:
        if store.db_path.is_file():
            uri = store.db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
                conn.execute("BEGIN")
                columns = {
                    column[1]
                    for column in conn.execute("PRAGMA table_info(vitality_impulses)")
                }
                # Older queues predate the attempt ledger.
                if "local_date" in columns:
                    attempts = conn.execute(
                        """SELECT count(*) FROM vitality_impulses
                        WHERE persona_id=? AND local_date=?
                        AND state IN ('attempting', 'delivered', 'uncertain')""",
                        (persona_id, local_date),
                    ).fetchone()[0]
                if columns:
                    has_art_bindings = (
                        owner_domain_hash is not None
                        and conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vitality_artwork_bindings'"
                        ).fetchone()
                        is not None
                    )
                    art_filter = (
                        """
                        AND NOT EXISTS (
                            SELECT 1 FROM vitality_artwork_bindings AS a
                            WHERE a.persona_id=vitality_impulses.persona_id
                            AND a.impulse_id=vitality_impulses.impulse_id
                            AND a.owner_domain_hash!=?
                        )"""
                        if has_art_bindings
                        else ""
                    )
                    row_params: tuple[Any, ...] = (
                        persona_id,
                        now_ts - IMPULSE_TTL,
                        now_ts,
                        dream_prefix,
                        len(dream_prefix or ""),
                        dream_prefix,
                    )
                    if has_art_bindings:
                        row_params += (owner_domain_hash,)
                    row = conn.execute(
                        f"""SELECT kind, created_at FROM vitality_impulses
                        WHERE persona_id=? AND state='pending' AND created_at>? AND created_at<=?
                        AND (? IS NULL OR kind!='dream_saved' OR substr(impulse_id,1,?)=?){art_filter}
                        ORDER BY created_at, impulse_id LIMIT 1""",
                        row_params,
                    ).fetchone()
                    leased = (
                        conn.execute(
                            """SELECT 1 FROM vitality_impulses
                        WHERE persona_id=? AND state='leased' AND created_at>? LIMIT 1""",
                            (persona_id, now_ts - IMPULSE_TTL),
                        ).fetchone()
                        is not None
                    )
    except (OSError, sqlite3.Error):
        reasons.append("store_unavailable")
    else:
        if row is None:
            reasons.append("no_pending_impulse")
        else:
            kind, created_at = row
            kind = kind if kind in FACT_LABELS else "life_activity"
            age = now_ts - created_at
            age_bucket = "under_1h"
            if age >= 6 * 3600:
                age_bucket = "6h_to_12h"
            elif age >= 3600:
                age_bucket = "1h_to_6h"
            candidate = {
                "kind": kind,
                "age_bucket": age_bucket,
                "label": FACT_LABELS[kind],
            }
        if leased:
            reasons.append("lease_in_progress")
        if attempts >= _DAILY_ATTEMPT_CAP:
            reasons.append("daily_attempt_cap_reached")
    return {
        "v": 1,
        "eligible": not reasons,
        "enabled": enabled is True,
        "reason_codes": reasons,
        "candidate": candidate,
        "daily_attempts_used": attempts,
        "daily_attempt_cap": _DAILY_ATTEMPT_CAP,
    }


async def execute_owner_share_handoff(
    persona_id: str,
    *,
    enabled: bool = False,
    quiet_active: bool = False,
    active_owner_turn: bool = False,
    target_is_verified_owner_dm: bool = False,
    adapter_supports_receipt: bool = False,
    local_date: str,
    now_ts: float,
    generate_fn: Callable[[Impulse], Awaitable[str | ArtworkChoice | None]],
    artwork_fn: Callable[[Impulse, ArtworkChoice], Awaitable[bool]] | None = None,
    local_artwork_only: bool = False,
    owner_domain_hash: str | None = None,
    transport_fn: Callable[[Impulse, str], Awaitable[ShareTransportReceipt]],
    recheck_gates: Callable[[], Mapping[str, bool] | Awaitable[Mapping[str, bool]]]
    | None = None,
    pre_transport_check: Callable[[], str | None | Awaitable[str | None]] | None = None,
    dream_prefix: str | None = None,
    generation_timeout_seconds: float = 90,
    transport_timeout_seconds: float = 30,
    event_store: VitalityEventStore | None = None,
) -> dict[str, Any]:
    """Commit at most one owner-share handoff per persona and local date.

    Args:
        persona_id: Persona whose queue to consume.
        enabled: Whether the owner has opted in.
        quiet_active: Whether quiet hours are in effect.
        active_owner_turn: Whether the owner turn is active.
        target_is_verified_owner_dm: Whether the target is a verified owner DM.
        adapter_supports_receipt: Whether the adapter supplies protocol receipts.
        local_date: Owner-local date in YYYY-MM-DD format.
        now_ts: Current UTC timestamp in seconds.
        generate_fn: Async provider for the share text or current artwork choice.
        artwork_fn: Local handler for an explicit keep or desk choice.
        local_artwork_only: Process bound artwork without any outbound attempt.
        owner_domain_hash: Owner identity captured at creation of original artwork.
        transport_fn: Async sender bound to the verified owner DM, with protocol receipt.
        recheck_gates: Synchronous reader of all five live gate flags before handoff.
            Omit only when the supplied gate values are fixed for this invocation.
        dream_prefix: Exact owner-domain prefix for private REM candidates.
        generation_timeout_seconds: Time allowed for provider generation.
        transport_timeout_seconds: Time allowed for the transport handoff.
        event_store: Optional store for the persona's impulse queue.

    Returns:
        The handoff status and a reason for pre-handoff exits.
    """
    gates = {
        "enabled": enabled,
        "quiet_active": quiet_active,
        "active_owner_turn": active_owner_turn,
        "target_is_verified_owner_dm": target_is_verified_owner_dm,
        "adapter_supports_receipt": adapter_supports_receipt,
    }
    if reasons := _gate_reasons(**gates):
        return {"status": "blocked", "reason": reasons[0]}

    store = VitalityEventStore() if event_store is None else event_store
    lease = await asyncio.to_thread(
        store.claim_next_impulse,
        persona_id,
        local_date=local_date,
        now_ts=now_ts,
        dream_prefix=dream_prefix,
        **({"local_artwork_only": True} if local_artwork_only else {}),
        **({"owner_domain_hash": owner_domain_hash} if owner_domain_hash else {}),
    )
    if lease is None:
        return {"status": "skipped", "reason": "no_claimable_impulse"}
    kind = lease.kind if lease.kind in FACT_LABELS else "life_activity"
    impulse = replace(lease, kind=kind, safe_label=FACT_LABELS[kind])
    attempt_started = False
    obsolete_lease = False
    try:
        try:
            async with asyncio.timeout(generation_timeout_seconds):
                text = await generate_fn(impulse)
        except TimeoutError:
            return {"status": "skipped", "reason": "generation_timeout"}
        except Exception as exc:
            logger.warning("Owner share generation failed (%s)", type(exc).__name__)
            return {"status": "skipped", "reason": "generation_failed"}
        choice = text if isinstance(text, ArtworkChoice) else None
        if choice is not None:
            if choice.choice == "obsolete":
                obsolete_lease = True
                return {"status": "not_sent", "reason": choice.text or "obsolete_impulse"}
            if (
                impulse.kind != "drawing_done"
                or artwork_fn is None
                or choice.choice not in {"keep", "desk", "private"}
            ):
                return {"status": "skipped", "reason": "deferred"}
            text = choice.text
        elif not isinstance(text, str) or not (text := text.strip()):
            return {"status": "skipped", "reason": "empty_generation"}

        try:
            live_gates = gates if recheck_gates is None else recheck_gates()
            if inspect.isawaitable(live_gates):
                live_gates = await live_gates
            reasons = _gate_reasons(**live_gates)
        except Exception as exc:
            logger.warning("Owner share gate recheck failed (%s)", type(exc).__name__)
            return {"status": "blocked", "reason": "gate_recheck_failed"}
        if reasons:
            return {"status": "blocked", "reason": reasons[0]}
        if pre_transport_check is not None:
            try:
                block_reason = pre_transport_check()
                if inspect.isawaitable(block_reason):
                    block_reason = await block_reason
            except Exception as exc:
                logger.warning("Owner share pre-transport check failed (%s)", type(exc).__name__)
                return {"status": "not_sent", "reason": "pre_transport_check_failed"}
            if isinstance(block_reason, str) and block_reason.strip():
                return {"status": "not_sent", "reason": block_reason.strip()}
        if choice is not None and choice.choice in {"keep", "desk"}:
            try:
                handled = await artwork_fn(impulse, choice)
            except Exception as exc:
                logger.warning(
                    "Owner share local artwork failed (%s)", type(exc).__name__
                )
                return {"status": "not_sent", "reason": "local_artwork_failed"}
            if handled:
                return {
                    "status": "local",
                    "choice": choice.choice,
                    "impulse_id": lease.impulse_id,
                }
            return {"status": "not_sent", "reason": "local_artwork_unavailable"}
        if local_artwork_only:
            return {"status": "skipped", "reason": "local_artwork_only"}
        attempt_started = await asyncio.to_thread(
            store.begin_attempt,
            persona_id,
            lease.impulse_id,
            lease.lease_token,
            uuid4().hex,
            local_date=local_date,
            now_ts=now_ts,
        )
        if not attempt_started:
            return {"status": "skipped", "reason": "attempt_unavailable"}
    finally:
        if not attempt_started:
            final_state = "void" if obsolete_lease else "pending"

            def _release_unspent_lease() -> None:
                # The store has no release API. Only the original, uncharged lease can reset.
                with closing(store._connect(write=True)) as conn, conn:
                    conn.execute(
                        """UPDATE vitality_impulses SET state=?, lease_token=''
                        WHERE persona_id=? AND impulse_id=? AND state='leased' AND lease_token=?
                        AND attempt_id IS NULL""",
                        (final_state, persona_id, lease.impulse_id, lease.lease_token),
                    )

            try:
                await asyncio.shield(asyncio.to_thread(_release_unspent_lease))
            except asyncio.CancelledError:
                _release_unspent_lease()
                raise

    # Cancellation or process interruption leaves the committed attempt for recovery.
    try:
        async with asyncio.timeout(transport_timeout_seconds):
            receipt = await transport_fn(impulse, text)
    except Exception as exc:
        logger.warning("Owner share transport handoff failed (%s)", type(exc).__name__)
        receipt = None
    if isinstance(receipt, ShareTransportReceipt) and receipt.status == "preempted":
        # Only the local preflight can prove it never called the adapter.
        # Timeouts and any ambiguous transport failure still stay uncertain.
        if await asyncio.to_thread(
            store.release_unsubmitted,
            lease,
            obsolete=receipt.detail in {"dream_changed", "artwork_changed"},
        ):
            return {"status": "not_sent", "reason": receipt.detail}
    if (
        isinstance(receipt, ShareTransportReceipt)
        and receipt.status == "accepted"
        and isinstance(receipt.protocol_message_id, str)
        and receipt.protocol_message_id.strip()
    ):
        if await asyncio.to_thread(store.mark_delivered, lease, now_ts=now_ts):
            return {"status": "delivered"}
    else:
        await asyncio.to_thread(store.mark_uncertain, lease)
    return {"status": "uncertain"}
