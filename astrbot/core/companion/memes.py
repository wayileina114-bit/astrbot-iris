"""Configured meme selection over the original action/resource/send owners.

Configured semantic or category search and public marker selections share
original resources, provider computations and receipts. No additional response
filter or independent chat-model selection loop is installed here.
"""

import asyncio
import hashlib
import json
import posixpath
import random
import time
from time import time as _wall_time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from aiocqhttp.exceptions import ActionFailed

from astrbot import logger
from astrbot.core.companion.evidence import PreparedCompanionInput, extends_preparation
from astrbot.core.companion.meme_catalog import HostMemeCatalog, MemeCatalogEntry
from astrbot.core.companion.meme_jobs import MemeLibraryJobs
from astrbot.core.companion.meme_semantic import MemeSemanticSearch
from astrbot.core.companion.settings import configured_flag
from astrbot.core.db.po import ExternalSourceHead, ExternalSourceMedia
from astrbot.core.message.components import Image
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import bind_outgoing_send_authority
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.source_images import MediaIntegrityError

MEME_TOOL_DEFINITIONS = tuple(
    {
        "name": name,
        "handler": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {argument: {"type": "string", "minLength": 1}},
            "required": [argument],
            "additionalProperties": False,
        },
    }
    for name, argument, description in (
        (
            "search_memes",
            "query",
            "Search meme library by mood/expression (max once/turn) to get exact IDs for send_meme; tags describe library entries only.",
        ),
        (
            "send_meme",
            "target",
            "Send one library meme by exact category (random local pick) or exact search_memes ID from this turn; never retry unknowns.",
        ),
    )
)


_RECENT_LIMIT = 12
_HARD_RECENT_LIMIT = 5
_RECENT_TTL = 24 * 60 * 60
_SOFT_COOLDOWN = 30 * 60


@dataclass(frozen=True)
class _MemeLease:
    meme_key: tuple[str, str]
    turn_key: tuple[str, str]
    expires_at: float


class MemeReservationCoordinator:
    """Coordinate sends on the host event loop using synchronous state changes."""

    def __init__(self):
        self._leases: dict[str, _MemeLease] = {}
        self._meme_tokens: dict[tuple[str, str], str] = {}
        self._turn_tokens: dict[tuple[str, str], str] = {}
        self._quarantined: dict[tuple[str, str], float] = {}
        self._settled_turns: dict[tuple[str, str], float] = {}
        self._recent_by_scope: dict[str, deque[tuple[str, float]]] = {}
        self._wall_recent_by_scope: dict[str, deque[tuple[str, float]]] = {}
        self._next_cleanup = float("-inf")

    def reserve(
        self,
        scope_key: str,
        meme_id: str,
        turn_id: str,
        now_ts: float,
        lease_seconds: float = 30.0,
    ) -> str | None:
        if now_ts >= self._next_cleanup:
            self._prune(now_ts)
        meme_key = (scope_key, meme_id)
        turn_key = (scope_key, turn_id)
        if (
            self._quarantined.get(meme_key, float("-inf")) > now_ts
            or self._settled_turns.get(turn_key, float("-inf")) > now_ts
        ):
            return None
        tokens = (self._meme_tokens.get(meme_key), self._turn_tokens.get(turn_key))
        if any(self.is_active(token, now_ts) for token in tokens if token is not None):
            return None
        for token in tokens:
            if token is not None:
                self.release(token)
        token = uuid4().hex
        self._leases[token] = _MemeLease(meme_key, turn_key, now_ts + lease_seconds)
        self._meme_tokens[meme_key] = self._turn_tokens[turn_key] = token
        return token

    def is_active(self, token: str, now_ts: float) -> bool:
        lease = self._leases.get(token)
        return lease is not None and now_ts < lease.expires_at

    def blocked_ids(self, scope_key: str, now_ts: float) -> set[str]:
        return {
            meme_id
            for (scope, meme_id), token in self._meme_tokens.items()
            if scope == scope_key and self.is_active(token, now_ts)
        } | {
            meme_id
            for (scope, meme_id), expires_at in self._quarantined.items()
            if scope == scope_key and now_ts < expires_at
        }

    def confirm(self, token: str, *, accepted: bool, now_ts: float) -> bool:
        if not self.is_active(token, now_ts):
            return False
        lease = self._leases[token]
        self.release(token)
        if not accepted:
            return False
        scope_key, meme_id = lease.meme_key
        self._settled_turns[lease.turn_key] = now_ts + _RECENT_TTL
        history = self._recent_by_scope.setdefault(scope_key, deque())
        self._expire_recent(history, now_ts)
        history.append((meme_id, now_ts))
        wall_now = _wall_time()
        wall_history = self._wall_recent_by_scope.setdefault(scope_key, deque())
        self._expire_recent(wall_history, wall_now)
        wall_history.append((meme_id, wall_now))
        return True

    def release(self, token: str) -> None:
        lease = self._leases.pop(token, None)
        if lease is not None:
            del self._meme_tokens[lease.meme_key]
            del self._turn_tokens[lease.turn_key]

    def quarantine(
        self, token: str, *, now_ts: float, quarantine_seconds: float = 120.0
    ) -> None:
        # A late timeout can still quarantine its slot if no newer lease took it.
        lease = self._leases.get(token)
        if lease is not None:
            self.release(token)
            expires_at = now_ts + quarantine_seconds
            self._quarantined[lease.meme_key] = expires_at
            self._settled_turns[lease.turn_key] = expires_at

    def _recent_history(self, scope_key: str, now_ts: float) -> list[tuple[str, float]]:
        return [
            (meme_id, sent_at)
            for meme_id, sent_at in self._recent_by_scope.get(scope_key, ())
            if 0 <= now_ts - sent_at < _RECENT_TTL
        ]

    def recent_window_stats(self, scope_key: str, now_ts: float) -> dict[str, int]:
        raw_history = self._recent_by_scope.get(scope_key, ())
        if raw_history and (now_ts >= 1_000_000_000.0) != (raw_history[-1][1] >= 1_000_000_000.0):
            wall_history = [
                (meme_id, sent_at)
                for meme_id, sent_at in self._wall_recent_by_scope.get(scope_key, ())
                if 0 <= now_ts - sent_at < _RECENT_TTL
            ]
            return {"count": len(wall_history), "distinct": len({meme_id for meme_id, _ in wall_history})}
        history = self._recent_history(scope_key, now_ts)
        return {"count": len(history), "distinct": len({meme_id for meme_id, _ in history})}

    @staticmethod
    def _expire_recent(history: deque[tuple[str, float]], now_ts: float) -> None:
        while history and now_ts - history[0][1] >= _RECENT_TTL:
            history.popleft()

    def _prune(self, now_ts: float) -> None:
        self._next_cleanup = now_ts + 120.0
        for slots in (self._quarantined, self._settled_turns):
            for key, expires_at in list(slots.items()):
                if expires_at <= now_ts:
                    del slots[key]
        for scope_key, history in list(self._recent_by_scope.items()):
            self._expire_recent(history, now_ts)
            if not history:
                del self._recent_by_scope[scope_key]
        wall_now = _wall_time()
        for scope_key, wall_history in list(self._wall_recent_by_scope.items()):
            self._expire_recent(wall_history, wall_now)
            if not wall_history:
                del self._wall_recent_by_scope[scope_key]


def select_meme_candidate(
    candidates,
    *,
    recent_ids=(),
    recent_timestamps=None,
    now_ts=None,
    requested_category=None,
    mood_hint=None,
    is_owner_dm=False,
    explicit_id=None,
    rng=None,
):
    """Pick from an eligible pool using only the supplied history and clock.

    Args:
        candidates: Catalog entries or mappings with identity and category fields.
        recent_ids: Sent IDs in chronological order, across categories.
        recent_timestamps: Mapping from ID to its latest send time.
        now_ts: Current time in seconds for cooldown and expiry checks.
        requested_category: Explicit category, which disables mood weighting.
        mood_hint: Owner mood mapping with values on a zero-to-one scale.
        is_owner_dm: Whether the current scope is the owner's private chat.
        explicit_id: Exact stable ID to prefer regardless of history.
        rng: Random sampler providing choice and choices. Defaults to a fixed seed.

    Returns:
        A candidate from the pool, or None if no candidate should be sent.
    """
    identified = []
    for candidate in candidates:
        field = (
            candidate.get
            if isinstance(candidate, Mapping)
            else partial(getattr, candidate)
        )
        identifier = field("identifier", None)
        if not identifier:
            path = (
                field("path", None)
                or field("name", None)
                or field("filename", None)
                or field("_filename", None)
            )
            if not path:
                continue
            identifier = posixpath.normpath(
                str(path).strip().replace("\\", "/")
            ).casefold()
        if explicit_id is not None and identifier == explicit_id:
            return candidate
        identified.append((identifier, field("category", None), candidate))
    if not identified:
        return None

    timestamps = recent_timestamps or {}
    recent = tuple(recent_ids)[-_RECENT_LIMIT:]
    if now_ts is not None and timestamps:
        recent = tuple(
            identifier
            for identifier in recent
            if now_ts - timestamps.get(identifier, now_ts) < _RECENT_TTL
        )
    if len(identified) == 1:
        identifier, _, candidate = identified[0]
        return None if recent and identifier == recent[-1] else candidate

    last_used = {identifier: position for position, identifier in enumerate(recent)}
    blocked = set(recent[-_HARD_RECENT_LIMIT:])
    eligible = [item for item in identified if item[0] not in blocked]
    if not eligible:
        return min(identified, key=lambda item: last_used[item[0]])[2]

    cooling = set()
    if now_ts is not None and timestamps:
        latest = sorted(timestamps, key=timestamps.__getitem__, reverse=True)[
            :_RECENT_LIMIT
        ]
        cooling = {
            identifier
            for identifier in latest
            if 0 <= now_ts - timestamps[identifier] < _SOFT_COOLDOWN
        }
    mood_weights = {}
    if is_owner_dm and requested_category is None and mood_hint is not None:
        for value, categories, direction in (
            (mood_hint.get("warmth", 0.5), ("cute", "happy", "meow", "like"), 1),
            (mood_hint.get("pout_level", mood_hint.get("pout", 0.5)), ("angry",), 1),
            (mood_hint.get("curiosity", 0.5), ("thinking", "funny", "fool"), 1),
            (mood_hint.get("energy", 0.5), ("daily", "sad", "sleep"), -1),
        ):
            multiplier = 1 + direction * (min(1, max(0, value)) - 0.5) * 0.5
            mood_weights.update(dict.fromkeys(categories, multiplier))
    pool = [candidate for _, _, candidate in eligible]
    weights = [
        (0.25 if identifier in cooling else 1) * mood_weights.get(category, 1)
        for identifier, category, _ in eligible
    ]
    sampler = rng if rng is not None else random.Random(0)
    if all(weight == weights[0] for weight in weights):
        return sampler.choice(pool)
    return sampler.choices(pool, weights=weights, k=1)[0]


@dataclass(frozen=True)
class MemeReplySelection:
    """A public projection's frozen binding, never an outbound permission."""

    owner: object
    prepared: PreparedCompanionInput
    session_id: str
    pack_ids: tuple[str, ...]
    settings_hash: str
    selections: tuple[str, ...] = ()


class MemeSourcePolicy:
    """Check current binding and the existing owned resource ledger together."""

    def __init__(self, owner):
        self.owner = owner

    def __call__(self, event, source, grant):
        return self.owner._policy(event, source, grant)

    async def in_session(self, session, event, source, grant):
        """Authorize the exact already retained artifact in the caller transaction.

        Args:
            session: Existing SourceManager read or publication transaction.
            event: Actual current host consumer.
            source: Configured library source with no invented platform identity.
            grant: Exact originating native source and host-selected persona.

        Returns:
            Whether the complete hash-bound resource exists in this same scope.
        """
        if not self(event, source, grant):
            return False
        payload = source["payload"]
        artifact = payload["artifact"]
        if payload.get("binding_kind") == "configured_library_v1":
            head = await session.get(
                ExternalSourceHead,
                (self.owner.sources._scope(event), "meme", source["source_id"]),
            )
            if head is not None and (
                not head.allowed or head.revision != source["revision"]
            ):
                return False
        retained = await session.get(
            ExternalSourceMedia,
            (
                self.owner.context.sources._scope(event),
                "action:meme",
                artifact["job_id"],
                artifact["revision"],
                0,
            ),
        )
        if (
            retained is None
            or retained.sha256 != payload["sha256"]
            or retained.sha256 != artifact["revision"]
        ):
            return False
        asset, expected = grant["_meme_asset"]

        def valid_asset():
            if not (
                Path(retained.owned_path).resolve()
                == (self.owner.images.root / (retained.sha256 + ".media")).resolve()
            ):
                return False
            try:
                with asset.open("rb") as source_stream:
                    return (
                        hashlib.file_digest(source_stream, "sha256").hexdigest()
                        == expected
                    )
            except OSError:
                return False

        valid = await self.owner.images._disk(valid_asset)
        return valid and self(event, source, grant)


class HostMemes:
    """Admit scoped selections through shared original-host services only."""

    def __init__(self, context, *, catalog=None):
        self.context = context
        self.authority = context.companion
        self.sources = context.sources
        self.actions = context.companion_actions
        self.images = context.companion_images
        if (
            self.actions.authority is not self.authority
            or self.images.sources is not self.sources
        ):
            raise ValueError("Meme tools require current original host owners")
        self.catalog = catalog if catalog is not None else HostMemeCatalog(context)
        self.jobs = MemeLibraryJobs(self)
        self.semantic = MemeSemanticSearch(self)
        self.choose = random.choice
        self._reservations = MemeReservationCoordinator()
        self._recent_by_scope = self._reservations._recent_by_scope
        self._closed = False
        self._active = set()
        self._closing = None
        self._source_policy = MemeSourcePolicy(self)

    def initialize(self):
        """Register only this exact source owner, with no background runtime.

        Raises:
            ValueError: Another library source owner is still attached.
        """
        policies = self.context.sources.external_source_policies
        if self._closed or getattr(self.context, "companion_memes", None) not in (
            None,
            self,
        ):
            raise ValueError("Another meme lifecycle owner is still attached")
        if policies.get("meme") not in (None, self._source_policy):
            raise ValueError("Another meme source owner is still attached")
        self.context.companion_memes = self
        policies["meme"] = self._source_policy

    def prepare(self, event, request):
        """Bind the original host request's pack-selection session to its input.

        Args:
            event: Actual event after original companion input preparation.
            request: Original host ProviderRequest, never a decoded tool argument.

        Raises:
            ValueError: The current input does not belong to this host authority.
        """
        prepared = event.get_extra("_companion_prepared")
        if not isinstance(
            prepared, PreparedCompanionInput
        ) or prepared.domain != self.authority.domain(event):
            raise ValueError("Meme selection requires original prepared input")
        session = str(request.session_id or event.session_id).strip()
        event.set_extra("_host_meme_selection", (self, prepared, session))
        snapshot = self._snapshot(event, include_candidates=False)
        if not snapshot.categories:
            return
        generation = self.catalog._settings().get("generation", {})
        prompt = generation.get("prompt", {})
        lines = [
            "\n[Meme expressions]",
            str(prompt.get("head") or "可按当前交流自由选择是否配表情。"),
            *(
                f"&&{category}&& - {description}"
                for category, description in sorted(snapshot.categories)
            ),
            str(prompt.get("tail") or ""),
            "选图优先调用 search_memes(query) 按具体情绪/画面挑出最贴切的一张，再用 send_meme(target=该候选id) 精准发送。"
            "直接写 &&分类键&& 或 send_meme(分类键) 会触发分类内随机盲抽，仅在 search_memes 不可用时作兜底；"
            "若仍使用标记，必须写在回复 JSON 的 reply 字符串内（不要写在 JSON 对象外或 private 中），标记会被移除并发送对应图片。"
            "分类只表示用途，不代表已看过具体图片。",
        ]
        if prompt.get("quantity_guidance_enabled") is True:
            lines.append(str(prompt.get("quantity_guidance") or ""))
        instruction = "\n".join(lines)
        if instruction not in (request.system_prompt or ""):
            request.system_prompt = (request.system_prompt or "") + instruction

    def _session_id(self, event):
        """Read the host-bound selection; explicit non-model calls use the event.

        Args:
            event: Actual scoped event with a current immutable preparation.

        Returns:
            The original request session or original platform session fallback.
        """
        binding = event.get_extra("_host_meme_selection")
        if (
            isinstance(binding, tuple)
            and len(binding) == 3
            and binding[0] is self
            and extends_preparation(event.get_extra("_companion_prepared"), binding[1])
        ):
            return binding[2]
        return event.session_id

    def reply_parser(self, event):
        """Bind one original public filter to current metadata and offered IDs.

        Args:
            event: Actual prepared event after original request-session selection.

        Returns:
            A local incremental parser and frozen selection binding, or None when
            this library owner is unavailable. No image or provider call occurs.
        """
        event.set_extra("_host_meme_reply", None)
        try:
            snapshot = self._snapshot(event, include_candidates=False)
            prepared = event.get_extra("_companion_prepared")
            if (
                not isinstance(prepared, PreparedCompanionInput)
                or event.get_extra("_companion_hook_owner")
                is not self.context.companion_hooks
                or prepared.domain != self.authority.domain(event)
            ):
                return None
            settings = self.catalog._settings()
            offered = event.get_extra("_host_meme_candidates")
            identifiers = (
                offered[2]
                if isinstance(offered, tuple)
                and len(offered) == 3
                and offered[0] is self
                and extends_preparation(prepared, offered[1])
                else ()
            )
            parser = self.catalog.marker_parser(
                session_id=self._session_id(event),
                persona_id=event.get_extra("_trace_persona_id"),
                identifiers=identifiers,
            )
            binding = MemeReplySelection(
                self,
                prepared,
                self._session_id(event),
                snapshot.pack_ids,
                hashlib.sha256(
                    json.dumps(settings, sort_keys=True, allow_nan=False).encode()
                ).hexdigest(),
            )
            return parser, binding
        except (OSError, ValueError, RuntimeError):
            return None

    def record_reply_selection(self, event, binding, selections):
        """Retain selections only from a complete original public reply.

        Args:
            event: Actual event owned by the original filter.
            binding: Frozen parser owner, input and catalog selection.
            selections: Validated grammar targets in public source order.

        Returns:
            Whether current ownership still matches. Delivery must independently
            recheck sources, configuration, platform state and complete resources.
        """
        try:
            snapshot = self._snapshot(event, include_candidates=False)
            if (
                not isinstance(binding, MemeReplySelection)
                or binding.owner is not self
                or not extends_preparation(
                    event.get_extra("_companion_prepared"), binding.prepared
                )
                or binding.prepared.domain != self.authority.domain(event)
                or binding.session_id != self._session_id(event)
                or binding.pack_ids != snapshot.pack_ids
                or binding.settings_hash
                != hashlib.sha256(
                    json.dumps(
                        self.catalog._settings(), sort_keys=True, allow_nan=False
                    ).encode()
                ).hexdigest()
            ):
                return False
            event.set_extra(
                "_host_meme_reply", replace(binding, selections=tuple(selections))
            )
            return True
        except (OSError, ValueError, RuntimeError):
            return False

    def pending_reply(self, event):
        """Return the frozen reply selection only while ownership remains current.

        Args:
            event: Original host event after public response projection.

        Returns:
            The exact current selection, or None after ownership/configuration
            drift or an incomplete reply.
        """
        try:
            binding = event.get_extra("_host_meme_reply")
            if (
                not isinstance(binding, MemeReplySelection)
                or binding.owner is not self
                or not binding.selections
                or not extends_preparation(
                    event.get_extra("_companion_prepared"), binding.prepared
                )
                or binding.prepared.domain != self.authority.domain(event)
                or binding.session_id != self._session_id(event)
                or event.get_extra("companion_terminal") != "completed"
                or event.get_extra("llm_reply_failure_reason")
            ):
                return None
            snapshot = self._snapshot(event, include_candidates=False)
            if (
                binding.pack_ids != snapshot.pack_ids
                or binding.settings_hash
                != hashlib.sha256(
                    json.dumps(
                        self.catalog._settings(), sort_keys=True, allow_nan=False
                    ).encode()
                ).hexdigest()
            ):
                return None
            return binding
        except (OSError, ValueError, RuntimeError):
            return None

    async def deliver_reply(self, event):
        """Send retained public-reply marker selections after ordinary text delivery.

        Args:
            event: Original host event after public reply projection/delivery.

        Returns:
            Local aggregate receipts. Each selected image uses the same durable
            send pipeline and authority checks as explicit send_meme calls.
        """
        binding = self.pending_reply(event)
        if binding is None:
            return {"state": "skipped", "items": []}
        try:
            settings = self.catalog._settings()
        except (OSError, ValueError, RuntimeError):
            event.set_extra("_host_meme_reply", None)
            return {"state": "permission_denied", "items": []}
        generation = settings.get("generation", {})
        if configured_flag(
            generation, "message", "enable_mixed", False
        ) or configured_flag(generation, "message", "convert_static_to_gif", False):
            event.set_extra("_host_meme_reply", None)
            return {"state": "rejected", "items": []}
        emotion = generation.get("emotion", {})
        probability = emotion.get("probability", 100)
        if (
            type(probability) not in {int, float}
            or probability <= 0
            or (probability < 100 and random.uniform(0, 100) >= probability)
        ):
            event.set_extra("_host_meme_reply", None)
            return {"state": "skipped", "items": []}
        max_memes = emotion.get("max_memes_per_message", -1)
        if type(max_memes) is int and max_memes >= 0:
            targets = binding.selections[:max_memes]
        else:
            targets = binding.selections
        receipts = []
        try:
            for target in targets:
                receipt = await self.send(event, target, automatic=True)
                receipts.append(receipt)
                if receipt.get("state") == "permission_denied":
                    break
        finally:
            event.set_extra("_host_meme_reply", None)
        acknowledged = sum(item.get("state") == "acknowledged" for item in receipts)
        if not receipts:
            outcome = "skipped"
        elif acknowledged == len(receipts):
            outcome = "acknowledged"
        elif any(item.get("state") == "unknown" for item in receipts):
            outcome = "unknown"
        elif any(item.get("state") == "permission_denied" for item in receipts):
            outcome = "permission_denied"
        elif any(item.get("state") == "rejected" for item in receipts):
            outcome = "rejected"
        else:
            outcome = "not_submitted"
        result = {"state": outcome, "items": receipts}
        return result

    def _catalog_args(self, event):
        """Keep the same actual pack view in source, pixel and semantic consumers."""
        pack_id = self.jobs.pack(event)
        if pack_id is not None:
            return {"installed_pack": pack_id}
        return {
            "session_id": self._session_id(event),
            "persona_id": event.get_extra("_trace_persona_id"),
        }

    def _snapshot(self, event, *, include_candidates=True):
        """Read current trusted bindings and lightweight catalog metadata.

        Args:
            event: Actual current host consumer or management event.
            include_candidates: Whether to hash image files under selected packs.

        Returns:
            Immutable catalog snapshot for the active host binding.

        Raises:
            ValueError: Any owner, feature or current host binding is unavailable.
        """
        hook = getattr(self.context, "companion_hooks", None)
        if (
            self._closed
            or self.actions._closed
            or self.images._closed
            or self.catalog._closed
            or hook is None
            or getattr(self.context, "companion_memes", None) is not self
            or getattr(self.context, "companion_actions", None) is not self.actions
            or getattr(self.context, "companion_images", None) is not self.images
            or getattr(self.context, "companion", None) is not self.authority
            or getattr(self.context, "sources", None) is not self.sources
            or self.context.sources.external_source_policies.get("meme")
            is not self._source_policy
            or not isinstance(event.get_extra("_trace_persona_id"), str)
            or not event.get_extra("_trace_persona_id")
        ):
            raise ValueError("Current meme owner is unavailable")
        return self.catalog.snapshot(
            **self._catalog_args(event),
            include_candidates=include_candidates,
        )

    def _policy(self, event, source, grant):
        """Authorize a configured-library source against the live catalog binding."""
        try:
            snapshot = self._snapshot(event, include_candidates=False)
            payload = source.get("payload") if isinstance(source, dict) else None
            if not isinstance(payload, dict):
                return False
            artifact = payload.get("artifact")
            if (
                payload.get("source_kind") != "configured_meme"
                or not isinstance(artifact, dict)
                or artifact.get("namespace") != "meme"
                or artifact.get("job_id") != source.get("source_id")
                or artifact.get("revision") != payload.get("sha256")
                or grant.get("persona_id") != event.get_extra("_trace_persona_id")
            ):
                return False
            entry = MemeCatalogEntry(
                payload["identifier"],
                payload["pack_id"],
                payload["category"],
                payload["sha256"],
                payload["filename"],
            )
            if payload.get("binding_kind") == "configured_library_v1":
                categories = {
                    category: description
                    for pack_id, category, description in snapshot.category_definitions
                    if pack_id == entry.pack_id
                }
                if (
                    payload.get("categories") != categories
                    or payload.get("category_description")
                    != categories.get(entry.category)
                ):
                    return False
            asset = self.catalog.entry_path(entry, **self._catalog_args(event))
            grant["_meme_asset"] = (asset, entry.sha256)
            return True
        except (KeyError, TypeError, ValueError, OSError, RuntimeError):
            return False

    async def _allowed(self, event, request, *, sending=True):
        """Verify live host ownership, source validity, tool activation and send guards.

        Args:
            event: Original source event carrying a current prepared hook owner.
            request: Canonical host request dictionary bound to this operation.
            sending: Whether outbound platform/send guards must also be checked.

        Returns:
            Whether this exact operation remains currently authorized.
        """
        try:
            prepared = event.get_extra("_companion_prepared")
            hook = getattr(self.context, "companion_hooks", None)
            if (
                hook is None
                or not isinstance(prepared, PreparedCompanionInput)
                or event.get_extra("_companion_hook_owner") is not hook
                or request["domain"] != self.context.companion.domain(event)
                or request["scope"] != self.sources._scope(event)
                or request["session_id"] != self._session_id(event)
                or request["actor"] != event.get_sender_id()
            ):
                return False
            snapshot = self._snapshot(event, include_candidates=False)
            settings = self.catalog._settings()
            tool = request["tool"]
            automatic = tool == "reply_meme"
            library = tool == "prepare_meme"
            if tuple(request["pack_ids"]) != snapshot.pack_ids:
                return False
            if automatic:
                if self.pending_reply(event) is None:
                    return False
            elif not library and not configured_flag(
                settings.get("generation", {}), "emotion", "send_tool_enabled", True
            ):
                return False
            if sending:
                target = request["target"]
                if target.startswith("meme:"):
                    offered = event.get_extra("_host_meme_candidates")
                    if not (
                        isinstance(offered, tuple)
                        and len(offered) == 3
                        and offered[0] is self
                        and extends_preparation(prepared, offered[1])
                        and target in offered[2]
                    ):
                        return False
                elif target not in dict(snapshot.categories):
                    return False
                guard = event.get_extra("_platform_send_guard")
                if callable(guard):
                    await guard()
                platform = getattr(self.context, "platform_state", None)
                if platform is not None:
                    await platform.before_send(event)
            if not automatic and not library:
                preference = await self.actions.database.get_preference(
                    "global", "global", "inactivated_llm_tools"
                )
                disabled = (preference.value or {}).get("val", []) if preference else []
                if not isinstance(disabled, list) or request["tool"] in disabled:
                    return False
            for source in prepared.sources:
                state = await self.sources.read(
                    event, source.message_id, revision=source.revision
                )
                if state.get("state") != "available":
                    return False
            current = self._snapshot(event, include_candidates=False)
            return (
                extends_preparation(event.get_extra("_companion_prepared"), prepared)
                and self.context.companion_hooks is hook
                and request["domain"] == self.authority.domain(event)
                and request["scope"] == self.sources._scope(event)
                and request["session_id"] == self._session_id(event)
                and request["actor"] == event.get_sender_id()
                and tuple(request["pack_ids"]) == current.pack_ids
                and self.catalog._settings() == settings
                and (not automatic or self.pending_reply(event) is not None)
            )
        except (OSError, ValueError, RuntimeError, PlatformSendBlocked):
            return False

    def _request(self, event, snapshot, tool, target):
        """Construct a canonical host-bound request without model-supplied scope.

        Args:
            event: Actual prepared host event.
            snapshot: Current catalog snapshot for this turn.
            tool: Program-selected operation name.
            target: Literal explicit category, candidate ID or metadata query.

        Returns:
            JSON-serializable canonical request dictionary.
        """
        scope = self.sources._scope(event)
        if not isinstance(scope, str) or not scope:
            raise ValueError("Current event scope is unavailable")
        return {
            "domain": self.authority.domain(event),
            "scope": scope,
            "session_id": self._session_id(event),
            "actor": event.get_sender_id(),
            "pack_ids": list(snapshot.pack_ids),
            "tool": tool,
            "target": target,
        }

    async def prepare_source(self, event, entry):
        """Retain a real configured original before indexing or sending it.

        Args:
            event: Actual host input with its current original preparation.
            entry: Trusted catalog candidate, never an arbitrary image path.

        Returns:
            Exact source-reference dict, byte-free validated image metadata and
            the complete retained resource. Content identity is independent of
            a send action; every input obtains its own current source grant.

        Raises:
            ValueError: The input, original bytes, binding or source is unavailable.
            RuntimeError: An owning original host service has closed.
        """
        if not isinstance(entry, MemeCatalogEntry):
            raise ValueError("A trusted configured catalog entry is required")
        snapshot = self._snapshot(event, include_candidates=False)
        request = self._request(event, snapshot, "prepare_meme", entry.identifier)
        prepared = event.get_extra("_companion_prepared")
        if not await self._allowed(event, request, sending=False):
            raise ValueError("Configured library input is unavailable")
        categories = {
            category: description
            for pack_id, category, description in snapshot.category_definitions
            if pack_id == entry.pack_id
        }
        self.catalog.entry_path(
            entry,
            **self._catalog_args(event),
        )
        payload = {
            "source_kind": "configured_meme",
            "binding_kind": "configured_library_v1",
            "domain": request["domain"],
            "session_id": request["session_id"],
            "pack_ids": request["pack_ids"],
            "pack_id": entry.pack_id,
            "category": entry.category,
            "category_description": categories[entry.category],
            "categories": categories,
            "identifier": entry.identifier,
            "filename": entry._filename,
            "sha256": entry.sha256,
            "visual_content": "unknown",
            "assets": [{"kind": "image", "uri": "owned://" + entry.sha256}],
        }
        source_id = (
            "library:"
            + hashlib.sha256(
                json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()
        )
        payload["artifact"] = {
            "namespace": "meme",
            "job_id": source_id,
            "revision": entry.sha256,
        }

        async def authorized():
            current = self._snapshot(event, include_candidates=False)
            return (
                extends_preparation(event.get_extra("_companion_prepared"), prepared)
                and current == snapshot
                and await self._allowed(event, request, sending=False)
            )

        async def retain():
            selected = await self.images._disk(
                lambda: self.catalog.prepare(
                    entry.identifier,
                    **self._catalog_args(event),
                    entry=entry,
                )
            )

            async def materialize():
                self.images.root.mkdir(parents=True, exist_ok=True)
                temporary = self.images.root / (".meme-" + uuid4().hex)
                try:
                    await self.images._disk(temporary.write_bytes, selected.body)
                    return temporary
                except BaseException:
                    await self.images._disk(lambda: temporary.unlink(missing_ok=True))
                    raise

            resource = await self.images.action_resource(
                event,
                "meme",
                source_id,
                entry.sha256,
                materialize,
                authorize=authorized,
                consume=True,
            )
            if resource.sha256 != entry.sha256:
                raise ValueError("Retained meme bytes changed during preparation")
            source = await self.sources.observe_external_source(
                event,
                "meme",
                source_id,
                payload,
            )
            return (
                {
                    "namespace": "meme",
                    "source_id": source["source_id"],
                    "revision": source["revision"],
                },
                replace(selected, body=b""),
                resource,
            )

        worker = asyncio.create_task(retain())
        self._active.add(worker)
        worker.add_done_callback(self._active.discard)
        return await worker

    async def search(self, event, query):
        """Offer configured semantic or category candidates in this prepared turn.

        Args:
            event: Actual prepared original host event.
            query: Actual intended expression query from the original main model.

        Returns:
            Opaque candidates and attributed configuration labels, without pixels.
        """
        if not isinstance(query, str) or not query.strip():
            return {"state": "invalid_query"}
        try:
            snapshot = self._snapshot(event, include_candidates=False)
            request = self._request(event, snapshot, "search_memes", query)
        except (ValueError, RuntimeError):
            return {"state": "permission_denied"}
        if not await self._allowed(event, request, sending=False):
            return {"state": "permission_denied"}
        prepared = event.get_extra("_companion_prepared")
        previous = event.get_extra("_host_meme_candidates")
        if (
            isinstance(previous, tuple)
            and previous[0] is self
            and extends_preparation(prepared, previous[1])
        ):
            return {"state": "already_searched"}
        if configured_flag(self.catalog._settings(), "semantic", "enabled", False):
            try:
                result = await self.semantic.search(event, query, request)
            except (OSError, ValueError, RuntimeError):
                result = {
                    "state": "unavailable",
                    "reason": "semantic_search_unavailable",
                }
            if not await self._allowed(event, request, sending=False):
                return {"state": "permission_denied"}
            event.set_extra(
                "_host_meme_candidates",
                (
                    self,
                    prepared,
                    frozenset(item["id"] for item in result.get("candidates", [])),
                ),
            )
            return result
        snapshot = await self.images._disk(lambda: self._snapshot(event))
        if not await self._allowed(event, request, sending=False):
            return {"state": "permission_denied"}
        descriptions = dict(snapshot.categories)
        phrase = query.strip().casefold()
        entries = [
            entry
            for entry in snapshot.entries
            if phrase in entry.category.casefold()
            or phrase in descriptions.get(entry.category, "").casefold()
        ]
        event.set_extra(
            "_host_meme_candidates",
            (self, prepared, frozenset(entry.identifier for entry in entries)),
        )
        return {
            "state": "available",
            "search_mode": "catalog_metadata",
            "candidates": [
                {
                    "id": entry.identifier,
                    "pack_id": entry.pack_id,
                    "category": entry.category,
                    "description": descriptions.get(entry.category, ""),
                    "source_kind": "configured_meme",
                    "visual_content": "unknown",
                }
                for entry in entries
            ],
        }

    def recent_window_stats(self, scope_key: str, now_ts: float) -> dict[str, int]:
        """Return aggregate confirmed sends in the scope's active 24-hour window."""
        return self._reservations.recent_window_stats(scope_key, now_ts)

    async def send(self, event, target, *, automatic=False):
        """Submit one durable selected image to the existing native OneBot sender.

        Args:
            event: Actual source-bound original tool event.
            target: Current category or exact candidate offered in this preparation.
            automatic: Trusted original reply-stage invocation, never a model tool
                argument.

        Returns:
            Actual acknowledged/rejected/unknown receipt, without private paths.
        """
        if not isinstance(target, str) or not target.strip():
            return {"state": "rejected", "reason": "invalid_target"}
        target = target.strip()
        try:
            snapshot = self._snapshot(event, include_candidates=False)
            request = self._request(
                event, snapshot, "reply_meme" if automatic else "send_meme", target
            )
        except (ValueError, RuntimeError):
            return {"state": "permission_denied"}
        prepared = event.get_extra("_companion_prepared")
        if target.startswith("meme:"):
            offered = event.get_extra("_host_meme_candidates")
            valid = (
                isinstance(offered, tuple)
                and len(offered) == 3
                and offered[0] is self
                and extends_preparation(prepared, offered[1])
                and target in offered[2]
            )
        else:
            valid = target in dict(snapshot.categories)
        if not valid:
            return {"state": "rejected", "reason": "invalid_target"}
        if not await self._allowed(event, request):
            return {"state": "permission_denied"}

        scope = request["scope"]
        turn_id = getattr(prepared, "current_id", None) or f"event:{id(event)}"
        explicit_id = target if target.startswith("meme:") else None
        requested_category = None if explicit_id else target
        reservations = self._reservations
        conflict = {"state": "not_submitted", "reason": "reservation_conflict"}
        unknown = {"state": "unknown", "retry_allowed": False}
        rejected = {"state": "rejected", "reason": "transport_rejected"}
        not_sent = {"state": "not_submitted", "reason": "transport_not_sent"}

        async def perform():
            task = asyncio.current_task()
            self._active.add(task)
            task.add_done_callback(self._active.discard)
            current = await self.images._disk(lambda: self._snapshot(event))
            candidates = [
                entry
                for entry in current.entries
                if (
                    entry.identifier == explicit_id
                    if explicit_id
                    else entry.category == requested_category
                )
            ]
            if not candidates:
                return {"state": "not_submitted", "reason": "selection_changed"}
            for attempt in range(2):
                now = time.monotonic()
                if attempt:
                    blocked = reservations.blocked_ids(scope, now)
                    candidates = [
                        entry for entry in candidates if entry.identifier not in blocked
                    ]
                    if not candidates:
                        return conflict
                preparation = await prepare_candidate(candidates, now)
                if isinstance(preparation, dict):
                    if attempt and preparation.get("reason") == "recent_repeat":
                        return conflict
                    return preparation
                reference, selected, resource = preparation
                token = reservations.reserve(
                    scope, selected.identifier, turn_id, time.monotonic()
                )
                if token is not None:
                    try:
                        return await deliver(token, reference, selected, resource)
                    finally:
                        reservations.release(token)
                if explicit_id:
                    break
            return conflict

        async def prepare_candidate(candidates, now):
            history = reservations._recent_history(scope, now)[-_RECENT_LIMIT:]
            recent_ids = [identifier for identifier, _ in history]
            first = select_meme_candidate(
                candidates,
                recent_ids=recent_ids,
                recent_timestamps=dict(history),
                now_ts=now,
                requested_category=requested_category,
                explicit_id=explicit_id,
                rng=SimpleNamespace(choice=self.choose, choices=random.choices),
            )
            if first is None:
                return {"state": "not_submitted", "reason": "recent_repeat"}
            # Try fresh alternatives before relaxing recency for missing files.
            recent_order = {
                identifier: position
                for position, identifier in enumerate(recent_ids[-_HARD_RECENT_LIMIT:])
            }
            ordered_candidates = [
                first,
                *sorted(
                    (entry for entry in candidates if entry is not first),
                    key=lambda entry: recent_order.get(entry.identifier, -1),
                ),
            ]
            unavailable = None
            for entry in ordered_candidates:
                try:
                    return await self.prepare_source(event, entry)
                except MediaIntegrityError:
                    logger.error("Meme integrity check failed identifier=%s", entry.identifier)
                    raise
                except (OSError, ValueError) as exc:
                    if not await self._allowed(event, request, sending=False):
                        logger.info(
                            "Meme selection closed before submission identifier=%s",
                            entry.identifier,
                        )
                        return {"state": "permission_denied", "reason": "turn_closed"}
                    logger.warning(
                        "Meme file unavailable; trying next candidate identifier=%s error=%s: %s",
                        entry.identifier,
                        type(exc).__name__,
                        exc,
                    )
                    unavailable = {
                        "state": "not_submitted",
                        "reason": "selection_unavailable",
                        "diagnostics": {
                            "identifier": entry.identifier,
                            "error_type": type(exc).__name__,
                        },
                    }
            return unavailable

        async def deliver(token, reference, selected, resource):
            send_started = False
            handed_off = False

            async def authorized():
                return await self._allowed(event, request)

            async def final_authority():
                nonlocal handed_off
                if (
                    not await authorized()
                    or (
                        await self.context.sources.read_external_source(
                            event, "meme", reference["source_id"]
                        )
                    ).get("state")
                    != "available"
                ):
                    raise PlatformSendBlocked("Meme delivery authority changed")
                await self.images._disk(
                    self.images._resource_info, resource.path, selected.sha256
                )
                if not await authorized():
                    raise PlatformSendBlocked(
                        "Meme authority changed during resource validation"
                    )
                if not reservations.is_active(token, time.monotonic()):
                    raise PlatformSendBlocked("Meme reservation expired before dispatch")
                handed_off = True

            try:
                async with self.context.sources.delivery_dependencies(
                    event,
                    [
                        reference,
                        *(
                            {
                                "namespace": "platform",
                                "source_id": source.message_id,
                                "revision": source.revision,
                            }
                            for source in prepared.sources
                        ),
                    ],
                ):
                    chain = MessageChain([Image(file=str(resource.path))], type="image")
                    before = len(event.get_extra("source_deliveries") or [])
                    with bind_outgoing_send_authority(final_authority):
                        send_started = True
                        outcome = await event.send(chain)
            except PlatformSendBlocked:
                return {"state": "not_submitted", "reason": "permission_changed"}
            except ActionFailed:
                return rejected
            except asyncio.CancelledError:
                if send_started:
                    reservations.quarantine(token, now_ts=time.monotonic())
                raise
            except Exception as exc:
                if getattr(exc, "known_not_sent", False):
                    return not_sent
                if not send_started:
                    raise
                reservations.quarantine(token, now_ts=time.monotonic())
                return unknown

            receipts = (event.get_extra("source_deliveries") or [])[before:]
            accepted = [
                item
                for item in receipts
                if item.get("state") == "protocol_accepted"
                and item.get("delivery_kind") == "image"
            ]
            if not accepted:
                states = {
                    item.get("state")
                    for item in receipts
                    if item.get("delivery_kind") == "image"
                }
                if isinstance(outcome, Mapping):
                    states.add(outcome.get("state"))
                if states & {"not_sent", "not_submitted"}:
                    return not_sent
                if states & {"rejected", "protocol_rejected"}:
                    return rejected
                if handed_off or states & {"unknown", "timeout"}:
                    reservations.quarantine(token, now_ts=time.monotonic())
                return unknown
            if not reservations.confirm(token, accepted=True, now_ts=time.monotonic()):
                return unknown
            return {
                "state": "acknowledged",
                "message_ids": [
                    item["message_id"] for item in accepted if item.get("message_id")
                ],
                "recipient_delivery_confirmed": False,
                "image": {
                    "identifier": selected.identifier,
                    "pack_id": selected.pack_id,
                    "category": selected.category,
                    "source_kind": "configured_meme",
                    "visual_content": "unknown",
                    "sha256": selected.sha256,
                    "media_type": selected.media_type,
                    "width": selected.width,
                    "height": selected.height,
                    "frames": selected.frames,
                    "reference": reference,
                },
            }

        try:
            receipt = await self.actions.run(
                event,
                prepared,
                "meme_delivery",
                request,
                perform,
                authorize=self._allowed,
            )
            if not await self._allowed(event, request, sending=False):
                # Preserve the explicit missing-file diagnostic when the turn
                # closes during preparation instead of flattening its reason.
                if receipt.get("reason") != "turn_closed":
                    return {"state": "permission_denied"}
            if receipt.get("state") == "acknowledged":
                reference = receipt["image"]["reference"]
                current = await self.context.sources.read_external_source(
                    event, "meme", reference["source_id"]
                )
                if (
                    current.get("state") != "available"
                    or current["revision"] != reference["revision"]
                ):
                    return {"state": "permission_denied"}
            return receipt
        except MediaIntegrityError:
            # Integrity failures are fail-closed even when the action owner or
            # provider raises them outside prepare_source's explicit guard.
            raise
        except (OSError, ValueError, RuntimeError):
            return {"state": "permission_denied"}

    async def close(self):
        """Stop new selections, drain active local work and detach only this owner."""
        self._closed = True
        self.catalog.close()
        await self.jobs.close()
        if self._closing is None:
            self._closing = asyncio.gather(
                *list(self._active), return_exceptions=True
            )
        cancelled = False
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                cancelled = True
        self._closing.result()
        if getattr(self.context, "companion_memes", None) is self:
            self.context.companion_memes = None
        policies = self.context.sources.external_source_policies
        if policies.get("meme") is self._source_policy:
            policies.pop("meme", None)
        if cancelled:
            raise asyncio.CancelledError
