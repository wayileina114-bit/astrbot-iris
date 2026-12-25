"""Actual platform notices, separate from personality and human administrator roles."""

import asyncio
import hashlib
import json
import math
import time

from sqlalchemy.dialects.sqlite import insert
from sqlmodel import select

from astrbot.core.db.po import PlatformNotice
from astrbot.core.source_manager import SourceManager


class PlatformSendBlocked(RuntimeError):
    """A current platform constraint stopped dispatch before any protocol request."""

    known_not_sent = True


class PlatformState:
    """Own source-attributed platform knowledge in the original host database."""

    def __init__(self, database):
        self.database = database
        self._checks = {}
        self._batches = {}
        self._notice_scopes = set()
        self._scopes_loaded = False
        self._closed = False
        self._writes = {}

    async def observe(self, event):
        """Persist only a relevant authenticated notice for this actual bot and group.

        Args:
            event: Original platform event, before model or plugin reinterpretation.

        Returns:
            A recorded/duplicate receipt, or None for an unrelated ordinary event.

        Raises:
            ValueError: A relevant notice disagrees with its real account/window,
                timestamp, duration or subtype.
        """
        raw = getattr(event.message_obj, "raw_message", None)
        if (
            not isinstance(raw, dict)
            or raw.get("post_type") != "notice"
            or raw.get("notice_type") not in {"group_ban", "group_admin"}
        ):
            return None
        scope = SourceManager._scope(event)
        if (
            scope is None
            or not event.get_group_id()
            or str(raw.get("self_id")) != event.get_self_id()
            or str(raw.get("group_id")) != event.get_group_id()
        ):
            raise ValueError("Platform notice conflicts with its actual account/window")
        target = str(raw.get("user_id", ""))
        kind = raw["notice_type"]
        if target != event.get_self_id() and not (
            kind == "group_ban" and target == "0"
        ):
            return None
        occurred, subtype = raw.get("time"), raw.get("sub_type")
        if (
            type(occurred) not in {int, float}
            or not math.isfinite(occurred)
            or occurred < 0
        ):
            raise ValueError("Invalid platform notice source time")
        payload = {
            "operator_id": str(raw["operator_id"]) if raw.get("operator_id") else None,
            "target_id": target,
            "sub_type": subtype,
            "occurred_at": occurred,
        }
        if kind == "group_ban":
            duration = raw.get("duration")
            if (
                subtype not in {"ban", "lift_ban"}
                or type(duration) is not int
                or (duration < 0 and not (target == "0" and duration == -1))
            ):
                raise ValueError("Invalid platform mute notice")
            payload["duration"] = duration
        elif subtype not in {"set", "unset"}:
            raise ValueError("Invalid platform administrator notice")
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        identity = hashlib.sha256(
            json.dumps([scope, kind, payload], sort_keys=True).encode()
        ).hexdigest()
        if self._closed:
            raise RuntimeError("Platform notice owner is closing")
        pending = asyncio.create_task(
            self._record_notice(scope, kind, target, occurred, identity, encoded)
        )
        self._writes[pending] = scope

        def finished(task):
            self._writes.pop(task, None)
            if not task.cancelled():
                task.exception()

        pending.add_done_callback(finished)
        return await asyncio.shield(pending)

    async def _record_notice(self, scope, kind, target, occurred, identity, encoded):
        """Finish an already received platform fact independently of generation cancellation.

        Args:
            scope: Actual account and physical group.
            kind: Validated platform notice type.
            target: Actual bot or full-group target.
            occurred: Original platform timestamp.
            identity: Deterministic deduplication identity.
            encoded: Immutable source-attributed notice fields.

        Returns:
            A receipt only after the original host transaction commits.
        """
        async with self.database.get_db() as session:
            result = await session.execute(
                insert(PlatformNotice)
                .values(
                    identity=identity,
                    scope=scope,
                    kind=kind,
                    target_id=target,
                    occurred_at=occurred,
                    payload=encoded,
                )
                .on_conflict_do_nothing()
            )
            await session.commit()
        self._notice_scopes.add(scope)
        return {
            "state": "recorded" if result.rowcount == 1 else "duplicate",
            "identity": identity,
        }

    async def read(self, event, *, now=None):
        """Project known individual/full-group restrictions without inventing permissions.

        Args:
            event: Actual host-selected account and physical window.
            now: Optional controlled evaluation time for offline replay.

        Returns:
            Source-attributed mute state, or None without relevant observations.
            can_send covers known mute restrictions, not future transport success.

        Raises:
            ValueError: The controlled time is invalid.
        """
        scope = SourceManager._scope(event)
        if scope is None or not event.get_group_id():
            return None
        now = time.time() if now is None else now
        if type(now) not in {int, float} or not math.isfinite(now):
            raise ValueError("Invalid platform projection time")
        if scope not in self._notice_scopes:
            if not self._scopes_loaded:
                async with self.database.get_db() as session:
                    known = (
                        (await session.execute(select(PlatformNotice.scope).distinct()))
                        .scalars()
                        .all()
                    )
                self._notice_scopes.update(known)
                self._scopes_loaded = True
            if scope not in self._notice_scopes:
                return None
        rows = []
        async with self.database.get_db() as session:
            for kind, target in (
                ("group_ban", event.get_self_id()),
                ("group_ban", "0"),
                ("group_admin", event.get_self_id()),
            ):
                row = (
                    await session.execute(
                        select(PlatformNotice)
                        .where(
                            PlatformNotice.scope == scope,
                            PlatformNotice.kind == kind,
                            PlatformNotice.target_id == target,
                            PlatformNotice.occurred_at <= now,
                        )
                        .order_by(
                            PlatformNotice.occurred_at.desc(), PlatformNotice.seq.desc()
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                rows.append(json.loads(row.payload) if row else None)
        if not any(rows):
            return None
        individual, whole, role_notice = rows
        role = (
            ("admin" if role_notice["sub_type"] == "set" else "member")
            if role_notice
            else None
        )
        for value in (individual, whole):
            if value is None:
                continue
            enabled = value["sub_type"] == "ban" and value["duration"] != 0
            value["expires_at"] = (
                value["occurred_at"] + value["duration"]
                if enabled and value["duration"] > 0
                else None
            )
            value["active"] = enabled and (
                value["expires_at"] is None or value["expires_at"] > now
            )
        allowed = True
        if individual and individual["active"]:
            allowed = False
        elif whole and whole["active"]:
            allowed = role in {"admin", "owner"} if role is not None else None
        return {
            "state": "observed_notices",
            "individual_mute": individual,
            "whole_group_mute": whole,
            "bot_role": role,
            "role_verification": "latest_received_notice_only",
            "role_notice": role_notice,
            "can_send": allowed,
            "permission_scope": "known_mute_restrictions",
            "recipient_delivery_confirmed": False,
        }

    async def before_send(self, event):
        """Apply actual restrictions, sharing role reads only in an active batch.

        Args:
            event: Actual account, group and existing authenticated protocol client.

        Raises:
            PlatformSendBlocked: Known restrictions, required unknown role or a
                closing lifecycle prevent any protocol message submission.
        """
        if self._closed:
            raise PlatformSendBlocked("platform_state_closed")
        scope = SourceManager._scope(event)
        if scope is None or not event.get_group_id():
            return
        key = scope, id(getattr(event, "bot", None))
        self._batches[key] = self._batches.get(key, 0) + 1
        try:
            notices = [task for task, scope in self._writes.items() if scope == key[0]]
            if notices:
                outcomes = await asyncio.shield(
                    asyncio.gather(*notices, return_exceptions=True)
                )
                if any(isinstance(result, BaseException) for result in outcomes):
                    raise PlatformSendBlocked("platform_notice_unavailable")
            state = await self.read(event)
            if self._closed:
                raise PlatformSendBlocked("platform_state_closed")
            if state is None:
                return
            if (state["individual_mute"] or {}).get("active"):
                raise PlatformSendBlocked("known_group_mute")
            if not (state["whole_group_mute"] or {}).get("active"):
                return
            pending = self._checks.get(key)
            if pending is None:
                pending = asyncio.create_task(self._read_role(event))
                self._checks[key] = pending

                def finished(task):
                    if not self._batches.get(key) and self._checks.get(key) is task:
                        self._checks.pop(key, None)

                pending.add_done_callback(finished)
            role = await asyncio.shield(pending)
            latest = await self.read(event)
            if self._closed:
                raise PlatformSendBlocked("platform_state_closed")
            if latest is None:
                return
            if (latest["individual_mute"] or {}).get("active"):
                raise PlatformSendBlocked("known_group_mute")
            if not (latest["whole_group_mute"] or {}).get("active"):
                return
            if (
                latest["role_notice"] != state["role_notice"]
                and latest["bot_role"] is not None
            ):
                role = latest["bot_role"]
            if role in {"admin", "owner"}:
                return
            raise PlatformSendBlocked(
                "known_group_mute" if role == "member" else "bot_role_unavailable"
            )
        finally:
            remaining = self._batches.get(key, 1) - 1
            if remaining:
                self._batches[key] = remaining
            else:
                self._batches.pop(key, None)
                completed = self._checks.get(key)
                if completed is not None and completed.done():
                    self._checks.pop(key, None)

    async def _read_role(self, event):
        """Query only this real bot's role through its existing connection.

        Args:
            event: Trusted current platform event with the actual client/account.

        Returns:
            A verified role for this exact bot/group, or None on unavailable data.
        """
        try:
            value = await event.bot.call_action(
                "get_group_member_info",
                group_id=int(event.get_group_id()),
                user_id=int(event.get_self_id()),
                self_id=int(event.get_self_id()),
                no_cache=True,
            )
        except Exception:
            return None
        if (
            not isinstance(value, dict)
            or str(value.get("user_id")) != event.get_self_id()
        ):
            return None
        if "group_id" in value and str(value["group_id"]) != event.get_group_id():
            return None
        role = value.get("role")
        return role if role in {"admin", "owner", "member"} else None

    async def close(self):
        """Close role queries and finish already received notice commits before teardown."""
        self._closed = True
        readers = list(self._checks.values())
        for task in readers:
            task.cancel()
        settled = asyncio.gather(*readers, *self._writes, return_exceptions=True)
        cancellation = None
        while not settled.done():
            try:
                await asyncio.shield(settled)
            except asyncio.CancelledError as exc:
                cancellation = exc
        self._checks.clear()
        self._writes.clear()
        if cancellation is not None:
            raise cancellation
