"""Compose companion services under one original AstrBot plugin lifecycle."""

from collections.abc import Mapping

from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.source_audio import SourceAudio
from astrbot.core.source_files import SourceFiles
from astrbot.core.source_images import SourceImages
from astrbot.core.source_visuals import SourceVisuals

from .actions import HostActions
from .configured_actions import ConfiguredActions
from .drawing import HostDrawing
from .memory_references import MemoryReferences
from .notes import CompanionNotes
from .retained_history import RetainedHistory
from .retained_state import RetainedSoulState
from .scheduler import IntentionScheduler
from .soul import SoulService
from .speech import HostSpeech
from .summaries import HistorySummaries
from .vector_reads import CompanionVectorReads
from .wake_executor import HostWakeExecutor


class CompanionLifecycle:
    """Own hooks and original scheduler bindings without another runtime or client."""

    def __init__(self, context, *, configuration=None):
        self.context = context
        if configuration is not None and not isinstance(configuration, Mapping):
            raise ValueError("Original host companion configuration must be an object")
        self.configuration = configuration
        self.hooks = None
        self.scheduler = None
        self.vector_reads = None
        self.actions = None
        self.configured_actions = None
        self.images = None
        self.visual = None
        self.audio = None
        self.files = None
        self.speech = None
        self.drawing = None
        self.summaries = None
        self.notes = None
        self.memory_references = None
        self.retained_history = None
        self.retained_state = None
        self.soul = None
        self._telemetry = None
        self._attached_telemetry = None
        self._closed = False

    @property
    def soul_store(self):
        return self.soul.store if self.soul is not None else None

    @property
    def telemetry(self):
        if self._telemetry is None:
            try:
                from astrbot.core.companion.telemetry import get_default_telemetry

                observer = get_default_telemetry()
                observer.hydrate_from_disk()
                self._telemetry = observer
            except (ImportError, AttributeError, TypeError):
                return None
        return self._telemetry

    async def initialize(self):
        """Claim exact host owners and recover uncertain executions without replay.

        Raises:
            ValueError: Closed lifecycle or another hook/scheduler owner exists.
            Exception: Local recovery failed; this instance's registrations are removed.
        """
        if self._closed:
            raise ValueError("Companion lifecycle is closed")
        if self.hooks is not None:
            return
        owner_names = [
            "companion_hooks",
            "companion_scheduler",
            "companion_vectors",
            "companion_actions",
            "companion_configured_actions",
            "companion_images",
            "companion_visual",
            "companion_audio",
            "companion_files",
            "companion_speech",
            "companion_drawing",
            "companion_summaries",
            "companion_notes",
            "companion_memory_references",
            "companion_retained_history",
            "companion_retained_state",
            "companion_soul",
        ]
        if self.configuration is not None:
            owner_names.append("companion_configuration")
        if any(getattr(self.context, name, None) is not None for name in owner_names):
            raise ValueError("Another companion owner is still attached")
        hooks = CompanionHooks(self.context)
        scheduler = IntentionScheduler(
            self.context, execute=HostWakeExecutor(self.context)
        )
        vector_reads = CompanionVectorReads(
            self.context, configuration=self.configuration
        )
        actions = HostActions(self.context.companion)
        configured_actions = ConfiguredActions(self.context)
        images = SourceImages(self.context.sources)
        visual = SourceVisuals(self.context, images)
        audio = SourceAudio(self.context, images)
        files = SourceFiles(self.context, actions=actions, images=images, hooks=hooks)
        speech = HostSpeech(self.context, actions=actions, images=images)
        drawing = HostDrawing(self.context, actions=actions, images=images)
        summaries = HistorySummaries(self.context)
        notes = CompanionNotes(self.context)
        memory_references = MemoryReferences(self.context)
        retained_history = RetainedHistory(self.context)
        retained_state = RetainedSoulState(self.context)
        soul = SoulService(self.context)
        # Optional observability must never create an import race or block startup.
        try:
            from astrbot.core.companion.telemetry import get_default_telemetry

            observer = get_default_telemetry()
            observer.hydrate_from_disk()
            self._telemetry = observer
        except (ImportError, AttributeError, TypeError):
            self._telemetry = None
        try:
            await self.context.companion.recover_intents()
            if self._closed:
                raise ValueError("Companion lifecycle closed during initialization")
            if any(
                getattr(self.context, name, None) is not None for name in owner_names
            ):
                raise ValueError(
                    "Another companion owner was attached during initialization"
                )
            self.hooks, self.scheduler = hooks, scheduler
            self.vector_reads = vector_reads
            self.actions = actions
            self.configured_actions = configured_actions
            self.images = images
            self.visual = visual
            self.audio = audio
            self.files = files
            self.speech = speech
            self.drawing = drawing
            self.summaries = summaries
            self.notes = notes
            self.memory_references = memory_references
            self.retained_history = retained_history
            self.retained_state = retained_state
            self.soul = soul
            self.context.companion_soul = soul
            if (
                self._telemetry is not None
                and getattr(self.context, "companion_telemetry", None) is None
            ):
                self.context.companion_telemetry = self._telemetry
                self._attached_telemetry = self._telemetry
            self.context.companion_hooks = hooks
            self.context.companion_scheduler = scheduler
            self.context.companion_vectors = vector_reads
            self.context.companion_actions = actions
            self.context.companion_configured_actions = configured_actions
            self.context.companion_images = images
            self.context.companion_visual = visual
            self.context.companion_audio = audio
            self.context.companion_files = files
            self.context.companion_speech = speech
            self.context.companion_drawing = drawing
            self.context.companion_summaries = summaries
            if self.configuration is not None:
                from .participation import track_policy

                track_policy(self.configuration)
                self.context.companion_configuration = self.configuration
            from astrbot.core import sp as shared_prefs

            reg_auth_cb = getattr(shared_prefs, "register_auth_change_callback", None)
            if callable(reg_auth_cb):
                def _bump_auth_gen() -> None:
                    self.context.companion_auth_generation = (
                        int(getattr(self.context, "companion_auth_generation", 0) or 0)
                        + 1
                    )

                self._auth_change_cb = _bump_auth_gen
                reg_auth_cb(_bump_auth_gen)
            drawing.initialize()
            notes.initialize()
            memory_references.initialize()
            retained_history.initialize()
            retained_state.initialize()
            await vector_reads.indexer.recover()
            await actions.recover()
            await drawing.batches.recover()
            await visual.recover()
            await audio.recover()
            await summaries.recover()
            await hooks.input_journal.recover()
            try:
                from .interest_history import identify_browse_only

                await identify_browse_only(self.context, soul.store)
            except Exception as exc:
                from astrbot import logger

                logger.warning(
                    "Legacy interest classification unavailable (%s)",
                    type(exc).__name__,
                )
            await scheduler.restore()
            if (
                self.context.companion_hooks is not hooks
                or self.context.companion_scheduler is not scheduler
                or self.context.companion_vectors is not vector_reads
                or self.context.companion_actions is not actions
                or self.context.companion_configured_actions is not configured_actions
                or self.context.companion_images is not images
                or self.context.companion_visual is not visual
                or self.context.companion_audio is not audio
                or self.context.companion_files is not files
                or self.context.companion_speech is not speech
                or self.context.companion_drawing is not drawing
                or self.context.companion_summaries is not summaries
                or self.context.companion_notes is not notes
                or self.context.companion_memory_references is not memory_references
                or self.context.companion_retained_history is not retained_history
                or self.context.companion_retained_state is not retained_state
                or self.context.companion_soul is not soul
            ):
                raise ValueError("Companion owner changed during initialization")
        except BaseException:
            try:
                await self._release(
                    hooks,
                    scheduler,
                    vector_reads,
                    actions,
                    images,
                    visual,
                    audio,
                    speech,
                    drawing,
                    summaries,
                    configured_actions,
                    notes,
                    memory_references,
                    files,
                    retained_history,
                    retained_state,
                    soul,
                )
            finally:
                self.hooks = self.scheduler = self.vector_reads = None
                self.actions = None
                self.configured_actions = None
                self.images = None
                self.visual = None
                self.audio = None
                self.files = None
                self.speech = None
                self.drawing = None
                self.summaries = None
                self.notes = None
                self.memory_references = None
                self.retained_history = None
                self.retained_state = None
                self.soul = None
            raise

    async def start_input_recovery(self):
        """Start native discovery only after actual plugin tools/routes are ready.

        Raises:
            ValueError: This lifecycle or its original hook owner is unavailable.
        """
        if (
            self._closed
            or self.hooks is None
            or self.context.companion_hooks is not self.hooks
            or not self.hooks.active
        ):
            raise ValueError("Native input recovery lifecycle is unavailable")
        await self.hooks.input_dispatch.start()

    async def close(self):
        """Close this scheduler first, drain local writes, then detach exact owners."""
        self._closed = True
        await self._release(
            self.hooks,
            self.scheduler,
            self.vector_reads,
            self.actions,
            self.images,
            self.visual,
            self.audio,
            self.speech,
            self.drawing,
            self.summaries,
            self.configured_actions,
            self.notes,
            self.memory_references,
            self.files,
            self.retained_history,
            self.retained_state,
            self.soul,
        )

    async def _release(
        self,
        hooks,
        scheduler,
        vector_reads,
        actions,
        images,
        visual,
        audio,
        speech,
        drawing,
        summaries,
        configured_actions,
        notes,
        memory_references,
        files,
        retained_history,
        retained_state,
        soul=None,
    ):
        """Share failure rollback and normal shutdown without skipping later owners.

        Args:
            hooks: This lifecycle's actual hook owner, if created.
            scheduler: This lifecycle's actual original-cron binding, if created.
            vector_reads: This lifecycle's shared computations, if created.
            actions: This lifecycle's source-bound external effects, if created.
            images: This lifecycle's shared source image/network/disk owner, if created.
            visual: This lifecycle's source-bound image interpretation owner.
            audio: This lifecycle's source-bound resumable speech interpretation owner.
            speech: This lifecycle's voice delivery admission over shared action/resources.
            drawing: This lifecycle's image admission over the same action/resources.
            summaries: This lifecycle's original-database background summary owner.
            configured_actions: Current configured intention source owner.
            notes: This lifecycle's original-database bot-self note namespace.
            memory_references: Exact revision-bound factual memory source namespace.
            files: Actual source-file extraction and acknowledged upload/content owner.
            retained_history: This lifecycle's original archived-history reader.
            retained_state: This lifecycle's retained scoped bot-state interpreter.

        Raises:
            BaseException: The first close failure after all owners are drained.
        """
        failed = None
        for service in (
            scheduler,
            speech,
            drawing,
            configured_actions,
            notes,
            memory_references,
            retained_history,
            retained_state,
            hooks,
            summaries,
            visual,
            audio,
            files,
            actions,
            images,
            vector_reads,
            soul,
        ):
            try:
                if service is not None:
                    await service.close()
            except BaseException as exc:
                if failed is None:
                    failed = exc
        for name, owner in (
            ("companion_hooks", hooks),
            ("companion_scheduler", scheduler),
            ("companion_vectors", vector_reads),
            ("companion_actions", actions),
            ("companion_configured_actions", configured_actions),
            ("companion_images", images),
            ("companion_visual", visual),
            ("companion_audio", audio),
            ("companion_files", files),
            ("companion_speech", speech),
            ("companion_drawing", drawing),
            ("companion_summaries", summaries),
            ("companion_notes", notes),
            ("companion_memory_references", memory_references),
            ("companion_retained_history", retained_history),
            ("companion_retained_state", retained_state),
            ("companion_soul", soul),
            ("companion_configuration", self.configuration),
        ):
            if owner is not None and getattr(self.context, name, None) is owner:
                setattr(self.context, name, None)
        if getattr(self, "_auth_change_cb", None) is not None:
            try:
                from astrbot.core import sp as shared_prefs

                unreg = getattr(shared_prefs, "unregister_auth_change_callback", None)
                if callable(unreg):
                    unreg(self._auth_change_cb)
            except Exception:
                pass
            self._auth_change_cb = None
        if self._telemetry is not None:
            try:
                self._telemetry.flush(timeout=1.0)
            except Exception:
                pass
        if (
            self._attached_telemetry is not None
            and getattr(self.context, "companion_telemetry", None)
            is self._attached_telemetry
        ):
            self.context.companion_telemetry = None
        self._attached_telemetry = None
        if failed is not None:
            raise failed
