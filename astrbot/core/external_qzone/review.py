"""Original authenticated PC review owns exact bot-service intentions."""

import copy
import json
import weakref
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from astrbot.core.companion.configured_actions import (
    ConfiguredActionInput,
    ConfiguredActions,
)
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.db.po import ExternalActionJob


@dataclass(frozen=True)
class DraftReviewGrant:
    """An issued local operator grant; no model or JSON body can construct one."""

    owner: object = field(repr=False)
    event_ref: object = field(repr=False)
    configured: ConfiguredActionInput = field(repr=False)
    operator: str = field(repr=False)


class HostQzoneDraftReview:
    """Use original configured sources, draft rows, resource and effect owners."""

    def __init__(self, drafts):
        self.drafts = drafts
        self.context = drafts.context
        self.configured = self.context.companion_configured_actions
        self._policy = self._definition
        self._grants = weakref.WeakKeyDictionary()
        self._active, self._closed = False, False

    def initialize(self):
        """Claim this exact local review intention producer under the original host.

        Raises:
            ValueError: A previous review producer is active or this owner is closed.
        """
        if self._closed:
            raise ValueError("Local draft review is closed")
        if not self._active:
            self.configured.register("qzone.review", self._policy)
            self._active = True

    def _current(self):
        """Check the exact live lifecycle without recursively authorizing a source.

        Returns:
            Whether the native store, configured producer and Qzone owner are current.
        """
        automation = self.drafts.publication.automation
        return (
            self._active
            and not self._closed
            and not self.drafts._closed
            and self.drafts.management is self
            and self.drafts.publication.drafts is self.drafts
            and automation is getattr(self.drafts.service, "automation", None)
            and automation._active
            and not automation._closed
            and self.drafts.service._active
            and self.context.companion_actions is self.drafts.consumer.actions
            and not self.drafts.consumer.actions._closed
            and self.context.companion_images is self.drafts.service.images
            and not self.drafts.service.images._closed
            and self.drafts.sources.external_source_policies.get("qzone_draft")
            is self.drafts
            and isinstance(self.configured, ConfiguredActions)
            and self.context.companion_configured_actions is self.configured
            and not self.configured._closed
            and self.configured._policies.get("qzone.review") is self._policy
            and capability_enabled(self.context.companion_configuration, "qzone")
        )

    def _definition(self):
        """Return only the existing live capability settings for original source grants.

        Returns:
            Detached current settings, with no independent configuration authority.

        Raises:
            ValueError: This exact review owner is no longer current.
        """
        if not self._current():
            raise ValueError("Original draft review owner is unavailable")
        return {"qzone": copy.deepcopy(dict(self.drafts.service.configuration))}

    async def prepare(self, *, operator):
        """Prepare one real local review request in the bot's own service target.

        Args:
            operator: Authenticated original dashboard username supplied by its route.
                It is never a QQ sender ID or a field taken from the request body.

        Returns:
            A prepared original internal event with no human text or QQ delivery.

        Raises:
            ValueError: Operator, actual account, current persona or owner is unavailable.
        """
        if not isinstance(operator, str) or not operator.strip() or not self._current():
            raise ValueError("An original authenticated draft reviewer is required")
        platform, account = await self.configured.resolve_account()
        if not self._current():
            raise ValueError("Original draft review owner changed")
        event = await self.configured.prepare(
            "qzone.review",
            occurrence_id="pc-review:" + uuid4().hex,
            scheduled_for=datetime.now(UTC),
            platform_id=platform.meta().id,
            bot_id=account,
            group_id="",
            target_id=account,
        )
        grant = DraftReviewGrant(
            self,
            weakref.ref(event),
            event.get_extra("_companion_configured_action"),
            operator.strip(),
        )
        self._grants[event] = grant
        event.set_extra("_qzone_draft_review", grant)
        if not self.is_current(event):
            raise ValueError("Original draft review authority changed")
        return event

    def is_current(self, event):
        """Accept only actual issued events, not copied grant objects or extra flags.

        Args:
            event: Actual prepared internal review event.

        Returns:
            Whether its local operator, physical account and configuration remain current.
        """
        grant = event.get_extra("_qzone_draft_review")
        return (
            self._current()
            and isinstance(grant, DraftReviewGrant)
            and grant.owner is self
            and self._grants.get(event) is grant
            and grant.event_ref() is event
            and grant.configured is event.get_extra("_companion_configured_action")
            and self.configured.is_current(event, grant.configured)
        )

    async def authorize(self, event, *, operation=None):
        """Restrict current local review to reading and designated publication effects.

        Args:
            event: Actual issued original review event.
            operation: Read, publish or upload; other Qzone effects are not granted.

        Returns:
            Whether the current original persona and exact review grant still agree.
        """
        if operation not in {None, "publish", "upload"} or not self.is_current(event):
            return False
        try:
            selected = await self.configured._persona(
                str(event.unified_msg_origin), "aiocqhttp"
            )
        except ValueError:
            return False
        return self.is_current(event) and selected == event.get_extra(
            "_trace_persona_id"
        )

    async def image(self, event, identity, *, expected_revision, position):
        """Read the actual complete original designated by a current review version.

        Args:
            event: Actual issued original review event.
            identity: Exact native saved-draft handle.
            expected_revision: Current version shown by the original PC listing.
            position: Actual zero-based position in that draft's saved media list.

        Returns:
            Complete original OwnedImage using the existing finished resource.

        Raises:
            ValueError: Current version, review authority or designated artifact changed.
        """
        if (
            type(expected_revision) is not int
            or expected_revision < 1
            or type(position) is not int
            or position < 0
            or not await self.authorize(event)
        ):
            raise ValueError("Current draft image review is unavailable")
        actual = await self.drafts.read(event, identity)
        if actual.get("state") != "available":
            raise ValueError("Current draft image is unavailable")
        draft = actual["draft"]
        if (
            draft["revision"] != expected_revision
            or position >= len(draft["media"])
            or draft["state"] not in {"pending", "approved", "published"}
        ):
            raise ValueError("Current draft image version changed")
        anchor = expected_revision
        if draft["state"] != "pending":
            async with self.drafts.database.get_db() as session:
                job = await session.get(
                    ExternalActionJob, draft.get("publication_job_id", "")
                )
                request = json.loads(job.request) if job else {}
                if (
                    job is None
                    or job.namespace != "qzone_draft_publish"
                    or request.get("draft_id") != identity
                    or request.get("draft_domain") != self.drafts.domain(event)
                ):
                    raise ValueError("Original reviewed image claim is unavailable")
                anchor = request["expected_revision"]
        references = await self.drafts.review_media(
            event, identity, expected_revision=anchor
        )
        image = await self.drafts.service.images.image(event, **references[position])
        if not await self.authorize(event):
            raise ValueError("Draft image reviewer changed before return")
        await self.drafts.service.images._reference(event, **references[position])
        return image

    def close(self):
        """Invalidate only this review producer; shared actions retain actual outcomes."""
        self._closed, self._active = True, False
        self.configured.unregister("qzone.review", self._policy)
        self._grants.clear()
