"""Local per-user daily drawing quota and durable reservation accounting."""

import json
import re
import time
import weakref
from collections.abc import Mapping

from sqlalchemy import inspect, select, text

from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.settings import capability_enabled, configured_flag
from astrbot.core.db.po import DrawingReservation, DrawingUsageDay, ExternalActionJob


def _id_set(value) -> set[str]:
    if isinstance(value, str):
        return {token.strip() for token in re.split(r"[\s,，;；]+", value) if token.strip()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(item).strip() for item in value if str(item).strip()}
    return set()


def _number(value, default: int) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        return int(value.strip())
    return default


class DrawingUsage:
    """Share the original database and creation owner; never call a model or network."""

    def __init__(self, drawing):
        self.drawing = drawing
        self._has_bonus_cache: weakref.WeakKeyDictionary[object, bool] = (
            weakref.WeakKeyDictionary()
        )

    def policy(self, event, prepared):
        """Resolve live settings and actual source actor, including technical wakes.

        Args:
            event: Actual source-bound incoming or technical wake event.
            prepared: Frozen source or validated technical execution evidence.

        Returns:
            Local account/user/day policy, or None when no current owner authorizes it.
        """
        drawing = self.drawing
        context = drawing.context
        hook = getattr(context, "companion_hooks", None)
        configuration = getattr(context, "companion_configuration", None)
        if (
            drawing._closed
            or getattr(context, "companion_drawing", None) is not drawing
            or getattr(context, "companion_images", None) is not drawing.images
            or hook is None
            or not hook.active
            or not isinstance(configuration, Mapping)
            or event is None
            or not isinstance(prepared, PreparedCompanionInput)
            or event.get_extra("_companion_hook_owner") is not hook
            or event.get_extra("_companion_prepared") is not prepared
        ):
            return None
        try:
            if (
                not capability_enabled(configuration, "drawing")
                or prepared.domain != context.companion.domain(event)
            ):
                return None
            scope = context.sources._scope(event)
            account = json.dumps(
                json.loads(scope)[:3], ensure_ascii=False, separators=(",", ":")
            )
        except (ValueError, RuntimeError, TypeError, KeyError, json.JSONDecodeError):
            return None
        source = next(
            (
                item
                for item in prepared.sources
                if item.message_id == prepared.current_id
            ),
            None,
        )
        actor = (
            str(getattr(source, "sender_id", "") or "").strip()
            if prepared.execution is None and source is not None
            else ""
        ) or str(event.get_sender_id() or "").strip()
        if not actor:
            return None
        drawing_config = configuration.get("drawing", {})
        if not isinstance(drawing_config, Mapping):
            return None
        permission_config = drawing_config.get("permission_config", {})
        if not isinstance(permission_config, Mapping):
            return None
        permissions = {
            key: _id_set(permission_config.get(key, ""))
            for key in (
                "usable_users",
                "allowed_users",
                "blocked_users",
                "unlimited_groups",
            )
        }
        if actor in permissions["blocked_users"] or (
            permissions["usable_users"] and actor not in permissions["usable_users"]
        ):
            return None
        group_id = str(event.get_group_id() or "").strip()
        exempt = actor in permissions["allowed_users"] or (
            bool(group_id) and group_id in permissions["unlimited_groups"]
        )
        try:
            limited = not exempt and configured_flag(
                drawing_config, "usage_config", "enable_daily_limit", False
            )
        except ValueError:
            return None
        usage = drawing_config.get("usage_config", {})
        if not isinstance(usage, Mapping):
            return None
        now = time.time()
        return {
            "account": account,
            "user_id": actor,
            "day": time.strftime("%Y-%m-%d", time.localtime(now)),
            "limited": limited,
            "base_limit": max(1, _number(usage.get("daily_image_limit", 20), 20)),
            "now": now,
        }

    async def _view(self, session, policy):
        row = await session.get(
            DrawingUsageDay, (policy["account"], policy["user_id"], policy["day"])
        )
        used = row.generated if row is not None else 0
        reservations = (
            await session.execute(
                select(
                    DrawingReservation,
                    ExternalActionJob.state,
                    ExternalActionJob.receipt,
                )
                .outerjoin(
                    ExternalActionJob,
                    DrawingReservation.job_id == ExternalActionJob.job_id,
                )
                .where(
                    DrawingReservation.account == policy["account"],
                    DrawingReservation.user_id == policy["user_id"],
                    DrawingReservation.day == policy["day"],
                    DrawingReservation.state == "reserved",
                )
            )
        ).all()
        pending = [
            (
                json.loads(receipt).get(
                    "pending_count",
                    max(0, item.requested_count - item.actual_count),
                )
                if receipt
                else max(0, item.requested_count - item.actual_count),
                state or "requested",
            )
            for item, state, receipt in reservations
        ]
        reserved = sum(count for count, _state in pending)
        limit = policy["base_limit"]
        return {
            "state": "available",
            "account": policy["account"],
            "user_id": policy["user_id"],
            "day": policy["day"],
            "used": used,
            "reserved": reserved,
            "unknown_reserved": sum(
                count for count, state in pending if state == "unknown"
            ),
            "base_limit": limit,
            "effective_limit": limit if policy["limited"] else None,
            "remaining": max(0, limit - used - reserved) if policy["limited"] else None,
            "limited": policy["limited"],
        }

    def _assert_current(self, event, prepared, observed):
        """Reject late local results if owners, access, date or settings changed."""
        current = self.policy(event, prepared)
        if current is None or any(
            current[key] != value for key, value in observed.items() if key != "now"
        ):
            raise ValueError("Drawing usage policy changed during local storage work")

    async def view(self, event):
        """Read current local usage without resource recovery.

        Args:
            event: Actual source-bound incoming event.

        Returns:
            Authorized daily counts, or permission_denied without another user's data.
        """
        prepared = event.get_extra("_companion_prepared")
        policy = self.policy(event, prepared)
        if policy is None:
            return {"state": "permission_denied"}
        try:
            async with self.drawing.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ) as (session, _evidence):
                result = await self._view(session, policy)
                self._assert_current(event, prepared, policy)
                return result
        except (ValueError, RuntimeError, OSError, KeyError, TypeError):
            return {"state": "permission_denied"}

    async def admit(self, session, event, prepared, job):
        """Reserve a new creation atomically with its action intent.

        Args:
            session: HostActions' existing admission transaction.
            event: Actual source-bound incoming or technical wake event.
            prepared: Frozen prepared input for this generation.
            job: New durable creation job, before its first external submission.

        Returns:
            None after reservation, or an explicit local not_submitted denial.

        Raises:
            ValueError: Current policy changed during local storage work.
        """
        policy = self.policy(event, prepared)
        if policy is None:
            return {"state": "not_submitted", "reason": "permission_changed"}
        count = json.loads(job.request)["selection"]["count"]
        current = await self._view(session, policy)
        self._assert_current(event, prepared, policy)
        if policy["limited"] and current["remaining"] < count:
            return {"state": "not_submitted", "reason": "daily_limit"}
        session.add(
            DrawingReservation(
                job_id=job.job_id,
                account=policy["account"],
                user_id=policy["user_id"],
                day=policy["day"],
                requested_count=count,
                state="reserved",
            )
        )
        return None

    async def settle(self, session, job, receipt):
        """Settle actual creation before resource retrieval; retain unknowns.

        Args:
            session: HostActions' existing result settlement transaction.
            job: Claimed actual creation job, not a resource or delivery job.
            receipt: Actual acknowledged/rejected/not_submitted/unknown result.
        """
        reservation = await session.get(DrawingReservation, job.job_id)
        if reservation is None or reservation.state != "reserved":
            return
        if receipt["state"] in {"acknowledged", "unknown"} and "creation" in receipt:
            actual = len(receipt["creation"]["resources"])
            key = reservation.account, reservation.user_id, reservation.day
            row = await session.get(DrawingUsageDay, key)
            if row is None:
                connection = await session.connection()
                engine = getattr(connection, "engine", None)
                has_bonus = (
                    self._has_bonus_cache.get(engine) if engine is not None else None
                )
                if has_bonus is None:
                    columns = await connection.run_sync(
                        lambda conn: {
                            column["name"]
                            for column in inspect(conn).get_columns(
                                "drawing_usage_days"
                            )
                        }
                    )
                    has_bonus = "bonus" in columns
                    if engine is not None:
                        self._has_bonus_cache[engine] = has_bonus
                if has_bonus:
                    # Older tables require a value for the retired non-null column.
                    await session.execute(
                        text(
                            "INSERT INTO drawing_usage_days "
                            "(account, user_id, day, generated, bonus) "
                            "VALUES (:account, :user_id, :day, 0, 0)"
                        ),
                        {"account": key[0], "user_id": key[1], "day": key[2]},
                    )
                    row = await session.get(DrawingUsageDay, key)
                else:
                    row = DrawingUsageDay(account=key[0], user_id=key[1], day=key[2])
            if actual < reservation.actual_count:
                raise ValueError("Known generated image count cannot decrease")
            row.generated += actual - reservation.actual_count
            reservation.actual_count = actual
            reservation.state = (
                "reserved" if receipt.get("pending_count", 0) else "complete"
            )
            session.add(row)
        elif receipt["state"] in {"rejected", "not_submitted"}:
            reservation.state = "released"
        session.add(reservation)
