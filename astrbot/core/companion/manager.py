"""Public companion service composed under the existing AstrBot Context."""

from astrbot import logger

from .affect import AffectService
from .authority import CompanionAuthority
from .consolidation import CompanionConsolidator
from .core_memory import CoreMemoryService
from .delivery import ReplyContinuity
from .diary import DiaryService
from .dossier import DossierService
from .history import HistorySources
from .intents import IntentionService
from .memory import MemoryService
from .native_history import NativeHistoryService
from .reflections import read_domain_reflections
from .turn_view import (
    ActivityView,
    EvidenceRef,
    TurnScope,
    TurnView,
    ViewSection,
    make_diag_id,
)


class CompanionManager(CompanionAuthority):
    """Expose one host service while keeping independent consumer code modular."""

    def __init__(self, context):
        super().__init__(context)
        self.memory = MemoryService(self)
        self.core = CoreMemoryService(self)
        self.dossier = DossierService(self)
        self.consolidator = CompanionConsolidator(self)
        self.history = HistorySources(self)
        self.emotions = AffectService(self)
        self.journal = DiaryService(self)
        self.native_history = NativeHistoryService(self)
        self.delivery = ReplyContinuity(self)
        self.intentions = IntentionService(self)
        self._telemetry_owner = None

    @property
    def soul(self):
        """Current lifecycle soul owner, or None before/after attachment."""
        return getattr(self.context, "companion_soul", None)

    @property
    def soul_store(self):
        soul = self.soul
        return soul.store if soul is not None else None

    @property
    def telemetry(self):
        if self._telemetry_owner is not None:
            return self._telemetry_owner
        context_telemetry = getattr(self.context, "companion_telemetry", None)
        if context_telemetry is not None:
            self._telemetry_owner = context_telemetry
            return self._telemetry_owner
        return None

    async def remember(
        self, event, prepared, proposals, *, automatic=False, reviewed=()
    ):
        """Commit same-generation memory proposals under shared source authority."""
        receipts = await self.memory.remember(
            event, prepared, proposals, automatic=automatic, reviewed=reviewed
        )
        vectors = getattr(self.context, "companion_vectors", None)
        try:
            if (
                receipts
                and vectors is not None
                and vectors._route("embedding") is not None
            ):
                vectors.indexer.schedule(
                    event, list(dict.fromkeys(item["memory_id"] for item in receipts))
                )
        except Exception as exc:
            logger.warning(
                "Committed memory indexing unavailable (%s)", type(exc).__name__
            )
        return receipts

    async def recall(
        self,
        event,
        query,
        *,
        limit=12,
        for_injection=False,
        for_tool=False,
        consumer_authorize=None,
        now=None,
        context_text=None,
        time_query=None,
    ):
        """Read complete authorized interpretations in the host-selected persona."""
        return await self.memory.recall(
            event,
            query,
            limit=limit,
            for_injection=for_injection,
            for_tool=for_tool,
            **(
                {"consumer_authorize": consumer_authorize}
                if consumer_authorize is not None
                else {}
            ),
            **({"now": now} if now is not None else {}),
            **({"context_text": context_text} if context_text is not None else {}),
            **({"time_query": time_query} if time_query is not None else {}),
        )

    async def observe_affect(self, event, prepared, observations):
        """Commit voluntary source-bound emotional contributions."""
        return await self.emotions.observe_affect(event, prepared, observations)

    async def read_memory(self, event, identity, *, expected_revision=None):
        """Read one complete current citation without a recall page-size limit."""
        return await self.memory.read(
            event, identity, expected_revision=expected_revision
        )

    async def affect(self, event, *, now=None):
        """Project current authorized emotions with a monotonic evolution cursor."""
        return await self.emotions.affect(event, now=now)

    async def write_diary(self, event, prepared, proposals):
        """Revise the existing daily journal using actual prepared sources."""
        return await self.journal.write_diary(event, prepared, proposals)

    async def read_diary(self, event, *, day):
        """Read the one currently authorized daily journal."""
        return await self.journal.read_diary(event, day=day)

    async def read_recent_diaries(self, event, *, today, days=3, limit=3):
        """Read recent authorized daily journals across a bounded date range."""
        return await self.journal.read_recent_diaries(
            event, today=today, days=days, limit=limit
        )

    async def browse_diaries(
        self, event, *, day=None, query="", limit=7, include_archived=True
    ):
        """Browse authorized native diaries and permitted archived diaries."""
        return await self.journal.browse_diaries(
            event,
            day=day,
            query=query,
            limit=limit,
            include_archived=include_archived,
        )

    async def read_reflections(
        self,
        event,
        *,
        limit=10,
        query="",
        offset=0,
        max_text_chars=600,
        include_total=True,
        for_dialogue=False,
    ):
        """Read authorized reflections in the current account/window/persona domain."""
        return await read_domain_reflections(
            self,
            event,
            limit=limit,
            query=query,
            offset=offset,
            max_text_chars=max_text_chars,
            include_total=include_total,
            for_dialogue=for_dialogue,
        )

    async def search_native_history(
        self,
        event,
        *,
        query="",
        start_time="",
        end_time="",
        sender_id="",
        include_bot_replies=True,
        limit=15,
        offset=0,
        order="desc",
        max_text_chars=600,
    ):
        """Search authorized native chat messages and bot replies in the current window."""
        return await self.native_history.search(
            event,
            query=query,
            start_time=start_time,
            end_time=end_time,
            sender_id=sender_id,
            include_bot_replies=include_bot_replies,
            limit=limit,
            offset=offset,
            order=order,
            max_text_chars=max_text_chars,
        )

    async def record_interruption(self, event, prepared, reason):
        """Record actual host interruption signals and protocol acknowledgements."""
        return await self.delivery.record_interruption(event, prepared, reason)

    async def interruptions(self, event, *, limit=3):
        """Read current same-domain interruption outcomes."""
        return await self.delivery.interruptions(event, limit=limit)

    async def schedule_intents(self, event, prepared, proposals):
        """Commit optional source-bound future intention definitions."""
        return await self.intentions.schedule(event, prepared, proposals)

    async def promote_retained_intent(
        self, event, *, intent_id, key, due_at, reason, provenance
    ):
        """Promote one untouched retained commitment into the native intention ledger."""
        return await self.intentions.promote_retained(
            event,
            intent_id=intent_id,
            key=key,
            due_at=due_at,
            reason=reason,
            provenance=provenance,
        )

    async def list_intents(self, event):
        """Read current same-persona intentions without executing them."""
        return await self.intentions.pending(event)

    async def claim_intent(
        self, event, identity, *, now=None, definition_revision=None
    ):
        """Durably claim one due authorized execution before any model call."""
        return await self.intentions.claim(
            event, identity, now=now, definition_revision=definition_revision
        )

    async def wake_intents(self, event, prepared):
        """Expose chosen waits to the next real request without another generation."""
        return await self.intentions.wake_on_message(event, prepared)

    async def finish_intent(self, event, grant, state):
        """Record the actual owned execution result without automatic retry."""
        return await self.intentions.finish(event, grant, state)

    async def recover_intents(self):
        """Mark interrupted former executions unknown at host startup."""
        return await self.intentions.recover()

    async def read_turn_view(
        self,
        event,
        *,
        scope: TurnScope | None = None,
        input_refs: tuple[EvidenceRef, ...] = (),
        as_of: float | None = None,
        purpose: str = "dialogue",
        budget: dict[str, int] | None = None,
    ) -> TurnView:
        """K1 read-only turn snapshot unifying scope, freshness, and active projections.

        Never mutates state, holds no global current-user pointer, and never
        returns private fields outside an explicitly verified owner_private scope.
        """
        import time as _time

        from astrbot.core.companion.soul.service import (
            resolve_soul_persona_id,
            verified_owner_turn_domain,
        )

        now_ts = _time.time() if as_of is None else float(as_of)
        missing: list[str] = []
        freshness: dict[str, ViewSection] = {}
        version_set: dict[str, str] = {}

        if scope is None:
            persona_id = resolve_soul_persona_id(self.context, event=event)
            owner_domain = verified_owner_turn_domain(
                self.context, persona_id=persona_id, event=event
            )
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            is_group = bool(
                getattr(event, "get_group_id", lambda: "")()
                or ":GroupMessage:" in umo
            )
            viewer_kind = (
                "owner_private"
                if owner_domain is not None and not is_group
                else ("group" if is_group else "friend_private")
            )
            domain = (
                owner_domain
                if owner_domain is not None and viewer_kind == "owner_private"
                else umo or "unknown"
            )
            sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "")
            self_id = str(getattr(event, "get_self_id", lambda: "")() or "")
            msg_obj = getattr(event, "message_obj", None)
            turn_id = str(getattr(msg_obj, "message_id", "") or "")
            platform = str(getattr(event, "get_platform_name", lambda: "")() or "")
            scope = TurnScope(
                instance=str(getattr(self.context, "instance_id", "default") or "default"),
                platform=platform,
                self_account=self_id,
                resolved_persona=str(persona_id or ""),
                persona_resolution_source="resolve_soul_persona_id",
                domain=domain,
                session=umo,
                actor=sender_id,
                viewer_kind=viewer_kind,
                owner_verified=(viewer_kind == "owner_private"),
                auth_generation=int(
                    getattr(self.context, "companion_auth_generation", 0) or 0
                ),
                local_zone="Asia/Shanghai",
                turn_id=turn_id,
            )

        activities: list[ActivityView] = []
        soul_store = self.soul_store
        if soul_store is None:
            missing.append("soul_store_unavailable")
            freshness["soul"] = ViewSection(
                state="unavailable",
                reason_code="soul_store_unavailable",
                source_kind="soul",
            )
        else:
            try:
                snap_fn = getattr(soul_store, "read_turn_view_snapshot", None)
                if callable(snap_fn):
                    mood, arcs = await snap_fn(
                        scope.resolved_persona,
                        include_owner_private=bool(scope.owner_verified),
                        now=now_ts,
                    )
                else:
                    mood = (
                        await soul_store.get_mood_state(scope.resolved_persona)
                        if scope.owner_verified
                        else None
                    )
                    arcs = await soul_store.list_active_obsessions(
                        scope.resolved_persona,
                        include_owner_private=bool(scope.owner_verified),
                    )
                if mood:
                    raw_mood_ts = mood.get("last_updated_ts")
                    if raw_mood_ts is None:
                        raw_mood_ts = mood.get("updated_at")
                    observed_mood_ts: float | None = None
                    if isinstance(raw_mood_ts, (int, float)) and raw_mood_ts > 0:
                        observed_mood_ts = float(raw_mood_ts)
                    # Distinguish actual observation time from read success time;
                    # 72h-old, missing, or future-skewed timestamps MUST NOT look fresh.
                    mood_is_stale = (
                        observed_mood_ts is None
                        or (now_ts - observed_mood_ts) > 72 * 3600
                        or observed_mood_ts > now_ts + 300
                    )
                    mood_rev = str(observed_mood_ts) if observed_mood_ts is not None else ""
                    freshness["soul"] = ViewSection(
                        state="stale" if mood_is_stale else "fresh",
                        observed_at=observed_mood_ts,
                        last_success_at=now_ts,
                        revision=mood_rev,
                        reason_code="mood_timestamp_stale" if mood_is_stale else "",
                        source_kind="soul_state.db",
                    )
                    version_set["soul_mood"] = mood_rev
                else:
                    freshness["soul"] = ViewSection(
                        state="empty",
                        reason_code="no_mood_sample" if scope.owner_verified else "scope_public_only",
                        source_kind="soul_state.db",
                    )
                for arc in arcs:
                    is_priv = str(arc.get("scope_tag") or "") == "owner_private"
                    started_ts = arc.get("started_at")
                    if started_ts is None:
                        started_ts = arc.get("created_at")
                    stage_ts = arc.get("stage_updated_at")
                    if stage_ts is None:
                        stage_ts = arc.get("updated_at")
                    av = ActivityView(
                        activity_id=str(arc.get("arc_id") or ""),
                        revision=str(stage_ts or ""),
                        started_at=started_ts,
                        last_evidence_at=stage_ts,
                        valid_until=arc.get("expires_at"),
                        state=str(arc.get("stage") or "active"),
                        allowed_public_refs=(
                            () if is_priv else (("obsession", str(arc.get("arc_id") or "")),)
                        ),
                        owner_only_refs=(
                            (("obsession", str(arc.get("arc_id") or "")),) if is_priv else ()
                        ),
                        origin="obsession_arc",
                    ).project_for(scope)
                    if av is not None:
                        activities.append(av)
            except Exception as exc:
                missing.append(f"soul_read_error:{type(exc).__name__}")
                freshness["soul"] = ViewSection(
                    state="unavailable",
                    reason_code=type(exc).__name__,
                    source_kind="soul_state.db",
                )

        budget_cfg = dict(budget or {})
        max_activities = budget_cfg.get("max_activities")
        if isinstance(max_activities, int) and max_activities >= 0:
            activities = activities[:max_activities]

        filtered_refs = tuple(
            ref
            for ref in input_refs
            if scope.allows_visibility(ref.visibility, origin_domain=ref.scope)
            and ref.is_effective_at(now_ts)
        )
        max_input_refs = budget_cfg.get("max_input_refs")
        if isinstance(max_input_refs, int) and max_input_refs >= 0:
            filtered_refs = filtered_refs[:max_input_refs]
        return TurnView(
            diag_id=make_diag_id(scope, purpose, now_ts),
            scope=scope,
            as_of=now_ts,
            purpose=purpose,
            budget=budget_cfg,
            input_refs=filtered_refs,
            active_activities=tuple(activities),
            freshness=freshness,
            missing_reasons=tuple(missing),
            version_set=version_set,
        )

    @staticmethod
    def project_experience_graph(
        *,
        members=(),
        edges=(),
        revoked_sources=(),
        revoked_source_ids=(),
        revoked_cross_grants=(),
    ):
        """K2 deterministic read-only ExperienceGraph projection over raw authoritative records."""
        from astrbot.core.companion.experience_links import ExperienceGraph

        return ExperienceGraph.rebuild(
            members=members,
            edges=edges,
            revoked_sources=revoked_sources,
            revoked_source_ids=revoked_source_ids,
            revoked_cross_grants=revoked_cross_grants,
        )
