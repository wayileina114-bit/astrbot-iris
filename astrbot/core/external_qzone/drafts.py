"""Versioned reviewed posts use original companion rows and durable effect claims."""

import hashlib
import json
import time
from pathlib import Path

from sqlalchemy import Integer, cast, func, select, text

from astrbot.core import logger
from astrbot.core.agent.message import SourceReference
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.life import (
    LIFE_DOMAIN,
    _life_artwork,
    life_qzone_publication_claims,
    life_qzone_publication_denial,
    life_settings,
    read_life_publication_entry,
    resolve_life_account,
)
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalActionJob,
    ExternalSourceHead,
    ExternalSourceMedia,
    ExternalSourceRevision,
)

from .review import HostQzoneDraftReview


class HostQzoneDraftStore:
    """Own draft versions without a second database, JSON store or scheduler."""

    def __init__(self, publication):
        self.publication = publication
        self.consumer, self.service = publication.actions, publication.service
        self.context, self.authority = (
            publication.context,
            publication.context.companion,
        )
        self.sources, self.database = self.context.sources, self.authority.database
        self._closed = False
        self.management = HostQzoneDraftReview(self)

    def initialize(self):
        """Claim only the source projection owned by this original lifecycle.

        Raises:
            ValueError: An existing draft-image owner has not been released.
        """
        policies = self.sources.external_source_policies
        if (
            self._closed
            or self.publication.drafts is not self
            or self.publication.automation._closed
        ):
            raise ValueError("Reviewed draft-image owner is closed or replaced")
        if policies.get("qzone_draft") not in (None, self):
            raise ValueError("Reviewed draft images already have an owner")
        policies["qzone_draft"] = self
        self.management.initialize()

    def close(self):
        """Unregister this exact policy without removing a replacement owner."""
        self._closed = True
        self.management.close()
        policies = self.sources.external_source_policies
        if policies.get("qzone_draft") is self:
            policies.pop("qzone_draft")

    def __call__(self, event, source, grant):
        """Recheck the live reviewer after all transactional source traversal.

        Args:
            event: Actual review-window input.
            source: Original SourceManager projection, never a tool argument.
            grant: Current source-revision/persona grant.

        Returns:
            Whether the exact lifecycle, review domain and persona remain current.
        """
        return (
            self.sources.external_source_policies.get("qzone_draft") is self
            and self.current(event)
            and source.get("namespace") == "qzone_draft"
            and grant.get("persona_id") == event.get_extra("_trace_persona_id")
            and source.get("payload", {}).get("draft_domain") == self.domain(event)
        )

    async def in_session(self, session, event, source, grant):
        """Authorize exact review text or media against native draft/creation rows.

        Args:
            session: SourceManager's existing original transaction.
            event: Actual current reviewer, without borrowing the origin chat.
            source: Exact saved review projection.
            grant: Current original source grant.

        Returns:
            Whether the reviewed content version, original source and completed
            image artifact remain available. State-only approval/settlement does
            not invalidate the same reviewed content.
        """
        if not self(event, source, grant):
            return False
        projected = source["payload"]
        identity, reviewed = (
            projected.get("draft_id"),
            projected.get("reviewed_revision"),
        )
        position = projected.get("media_position")
        is_text = projected.get("source_kind") == "reviewed_draft_text"
        if not isinstance(identity, str) or type(reviewed) is not int or reviewed < 1:
            return False
        if is_text:
            if position is not None:
                return False
        elif (
            type(position) is not int
            or position < 0
            or projected.get("source_kind") != "reviewed_draft_image"
        ):
            return False
        head, record, draft = await self._get(session, self.domain(event), identity)
        original = await session.get(
            CompanionRevision, (self.domain(event), "qzone_draft", identity, reviewed)
        )
        if (
            record is None
            or original is None
            or not await self._visible(session, event, record, draft)
        ):
            return False
        anchor = json.loads(original.payload)
        if not is_text and (
            anchor["state"] != "pending" or position >= len(anchor["media"])
        ):
            return False
        if head.revision != reviewed:
            job = await session.get(
                ExternalActionJob, draft.get("publication_job_id", "")
            )
            request = json.loads(job.request) if job else {}
            if (
                draft["state"] not in {"approved", "published"}
                or job is None
                or job.namespace != "qzone_draft_publish"
                or request.get("draft_domain") != record.domain
                or request.get("draft_id") != identity
                or request.get("expected_revision") != reviewed
            ):
                return False
        if (
            draft["state"]
            not in (
                {"pending", "approved", "published", "rejected", "recalled"}
                if is_text
                else {"pending", "approved", "published"}
            )
            or any(
                anchor[key] != draft[key]
                for key in ("content", "media", "origin_scope")
            )
            or original.source_refs != record.source_refs
        ):
            return False
        if is_text:
            expected_id = hashlib.sha256(
                json.dumps(
                    [
                        record.domain,
                        identity,
                        reviewed,
                        "text",
                        self.sources._scope(event),
                        grant["origin_id"],
                    ],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            return (
                source.get("source_id") == expected_id
                and projected.get("text") == anchor["content"]
                and projected.get("assets") == []
                and self(event, source, grant)
            )
        media = await self._media_asset(
            session, event, record, anchor, anchor["media"][position]
        )
        if media is None:
            return False
        actual, expected_artifact, _ = media
        expected_id = hashlib.sha256(
            json.dumps(
                [
                    record.domain,
                    identity,
                    reviewed,
                    position,
                    self.sources._scope(event),
                    grant["origin_id"],
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return (
            projected.get("artifact") == expected_artifact
            and projected.get("assets") == [actual]
            and source.get("source_id") == expected_id
            and self(event, source, grant)
        )

    async def review_text(self, event, identity, *, expected_revision):
        """Bind displayed review text to its exact retained draft and source authority.

        Args:
            event: Actual current prepared reviewer.
            identity: Native draft handle, never a caller-selected origin scope.
            expected_revision: Exact saved version used by this direct response.

        Returns:
            One original external-source citation for native delivery lineage.

        Raises:
            ValueError: The current saved text/version or source authority changed.
        """
        actual = await self.read(event, identity)
        if (
            type(expected_revision) is not int
            or actual.get("state") != "available"
            or actual["draft"]["revision"] != expected_revision
        ):
            raise ValueError("Current reviewed draft text is unavailable")
        domain = self.domain(event)
        source_id = hashlib.sha256(
            json.dumps(
                [
                    domain,
                    identity,
                    expected_revision,
                    "text",
                    self.sources._scope(event),
                    str(event.message_obj.message_id),
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        receipt = await self.sources.observe_external_source(
            event,
            "qzone_draft",
            source_id,
            {
                "source_kind": "reviewed_draft_text",
                "draft_domain": domain,
                "draft_id": identity,
                "reviewed_revision": expected_revision,
                "media_position": None,
                "text": actual["draft"]["content"],
                "assets": [],
                "understanding": "saved_draft_not_delivery_acknowledgement",
            },
            immutable=True,
        )
        return {
            "namespace": "qzone_draft",
            "source_id": source_id,
            "revision": receipt["revision"],
        }

    async def review_media(self, event, identity, *, expected_revision):
        """Project actual designated draft images into this authorized review window.

        Args:
            event: Actual prepared current reviewer.
            identity: Actual saved draft handle.
            expected_revision: Exact content version the reviewer saw while pending.

        Returns:
            Source-bound media citations; no paths, copied chats or new images.

        Raises:
            ValueError: Current review, original asset or exact version is unavailable.
        """
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("Invalid reviewed image version")
        if not self.current(event) or not await self.service._authorize(event):
            raise ValueError("Draft image reviewer is unavailable")
        domain = self.domain(event)
        projections = []
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            original = await session.get(
                CompanionRevision, (domain, "qzone_draft", identity, expected_revision)
            )
            if original is None:
                raise ValueError("Reviewed draft version is unavailable")
            draft = json.loads(original.payload)
            if not await self._visible(session, event, original, draft):
                raise ValueError("Draft image provenance is unavailable")
            for index, item in enumerate(draft["media"]):
                media = await self._media_asset(session, event, original, draft, item)
                if media is None:
                    raise ValueError("Draft image provenance is unavailable")
                asset, artifact, _ = media
                source_id = hashlib.sha256(
                    json.dumps(
                        [
                            domain,
                            identity,
                            expected_revision,
                            index,
                            self.sources._scope(event),
                            str(event.message_obj.message_id),
                        ],
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                projections.append(
                    (
                        source_id,
                        {
                            "source_kind": "reviewed_draft_image",
                            "draft_domain": domain,
                            "draft_id": identity,
                            "reviewed_revision": expected_revision,
                            "media_position": index,
                            "assets": [asset],
                            "artifact": artifact,
                        },
                    )
                )
        references = []
        for source_id, payload in projections:
            receipt = await self.sources.observe_external_source(
                event, "qzone_draft", source_id, payload, immutable=True
            )
            references.append(
                {
                    "namespace": "qzone_draft",
                    "source_id": source_id,
                    "revision": receipt["revision"],
                    "position": 0,
                }
            )
        return references

    def domain(self, event):
        """Bind this bot's reviewed artifacts to its actual selected persona.

        Args:
            event: Original current reviewer or actual configured publication event.

        Returns:
            Stable account/persona draft domain, independent of reviewer window.
        """
        parts = json.loads(self.authority.domain(event))
        return json.dumps(
            [*parts[:4], "bot_self", "qzone_drafts"],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def current(self, event, *, submission=False):
        """Check exact native owners and current review permission synchronously.

        Args:
            event: Actual source-bound input, never a model-selected identity.
            submission: Limit permission to creating or recalling a human submission.

        Returns:
            Whether this original lifecycle and reviewer remain current.
        """
        prepared = event.get_extra("_companion_prepared")
        hook = getattr(self.context, "companion_hooks", None)
        try:
            domain = self.authority.domain(event)
        except ValueError:
            return False
        return (
            not self._closed
            and self.sources.external_source_policies.get("qzone_draft") is self
            and self.publication.drafts is self
            and self.publication.automation is getattr(self.service, "automation", None)
            and self.publication.automation._active
            and not self.publication.automation._closed
            and self.consumer._active
            and not self.consumer.actions._closed
            and getattr(self.context, "companion_actions", None)
            is self.consumer.actions
            and hook is not None
            and hook.active
            and event.get_extra("_companion_hook_owner") is hook
            and isinstance(prepared, PreparedCompanionInput)
            and prepared.domain == domain
            and prepared.current_id == str(event.message_obj.message_id)
            and (
                self._submission_sender(event, prepared)
                if submission
                else self.service._allowed(
                    event,
                    {},
                    {
                        "persona_id": event.get_extra("_trace_persona_id"),
                        "granted_by": event.get_sender_id(),
                    },
                )
            )
        )

    def _submission_sender(self, event, prepared):
        if (
            not self.service._active
            or not capability_enabled(self.context.companion_configuration, "qzone")
            or self.sources.external_source_policies.get("qzone")
            is not self.service._policy
            or getattr(self.context, "companion_images", None)
            is not self.service.images
            or self.service.images._closed
            or event.get_platform_name() != "aiocqhttp"
            or event.get_extra("_companion_configured_action") is not None
            or event.get_sender_id() == event.get_self_id()
        ):
            return False
        return any(
            item.message_id == prepared.current_id
            and item.source_kind == "platform_message"
            and item.sender_id == event.get_sender_id()
            for item in prepared.sources
        )
    async def _get(self, session, domain, identity):
        """Read one exact immutable version for current reads and transactional writes.

        Args:
            session: Existing original transaction.
            domain: Validated account/persona ownership key.
            identity: Exact draft handle.

        Returns:
            Actual head, revision and private draft payload, or three empty values.
        """
        head = await session.get(CompanionHead, (domain, "qzone_draft", identity))
        record = (
            await session.get(
                CompanionRevision, (domain, "qzone_draft", identity, head.revision)
            )
            if head and head.allowed
            else None
        )
        return head, record, json.loads(record.payload) if record else None

    async def _append(self, session, head, payload, references):
        """Append one draft version in the caller's original transaction.

        Args:
            session: Existing original write or effect settlement transaction.
            head: Actual locked head, including a zero-version new draft.
            payload: Complete private artifact and review state.
            references: Exact scoped originating source revisions.
        """
        head.revision += 1
        session.add(head)
        session.add(
            CompanionRevision(
                domain=head.domain,
                kind=head.kind,
                entry_id=head.entry_id,
                revision=head.revision,
                payload=json.dumps(
                    payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ),
                source_refs=json.dumps(
                    references,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                created_at=time.time(),
            )
        )
        await session.flush()

    async def _visible(
        self, session, event, record, payload, *, domain=None, authorize=None
    ):
        """Validate retained provenance without granting its original private chats.

        Args:
            session: Current original read/write transaction.
            event: Actual authorized reviewer.
            record: Exact immutable draft version.
            payload: Complete stored artifact, never a model-supplied permission.
            domain: Trusted exact artifact domain for designated notifications.
            authorize: Synchronous live designated-artifact permission. Ordinary
                review callers retain their existing domain and permission checks.

        Returns:
            Whether original sources and generated image facts remain available.
        """
        if domain is None:
            domain = self.domain(event)

            def authorize():
                return self.current(event) and self.domain(event) == domain

        if (
            not callable(authorize)
            or not authorize()
            or record.domain != domain
            or json.loads(domain)[:3] != json.loads(self.authority.domain(event))[:3]
        ):
            return False
        references = json.loads(record.source_refs)
        for scope in dict.fromkeys(ref["scope"] for ref in references):
            states = await self.sources.retained_source_states_in_session(
                session,
                event,
                scope,
                tuple(
                    (ref["message_id"], ref["revision"])
                    for ref in references
                    if ref["scope"] == scope
                ),
            )
            if any(value.get("state") != "available" for value in states.values()):
                return False
        for item in payload["media"]:
            if await self._media_asset(session, event, record, payload, item) is None:
                return False
        return authorize() and record.domain == domain
    async def life_media_asset(self, session, source_entry_id):
        """Match public autonomous art to the completed local media registration."""
        source = await read_life_publication_entry(session, source_entry_id)
        artwork = _life_artwork(source)
        if not artwork:
            return None
        digest = artwork["sha256"]
        path = (self.service.images.root / (digest + ".media")).resolve()
        if (
            not path.is_relative_to(self.service.images.root.resolve())
            or Path(artwork["path"]).resolve() != path
        ):
            return None
        stored = await session.scalar(
            select(ExternalSourceMedia)
            .where(
                ExternalSourceMedia.scope == LIFE_DOMAIN,
                ExternalSourceMedia.namespace == "action:life-drawing",
                ExternalSourceMedia.sha256 == digest,
                ExternalSourceMedia.position == 0,
            )
            .order_by(text("external_source_media.rowid"))
            .limit(1)
        )
        if stored is None or Path(stored.owned_path).resolve() != path:
            return None
        return {"kind": "image", "uri": "owned://" + digest, "sha256": digest}, stored

    async def _media_asset(self, session, event, record, payload, item):
        """Resolve one exact image against its native source and completed transfer.

        Args:
            session: Original read or write transaction.
            event: Actual consumer of the authorized draft.
            record: Immutable draft or publication record.
            payload: Private stored draft contents.
            item: Exact stored source, revision and attachment position.

        Returns:
            Canonical asset, artifact descriptor and completed media, or None.
        """
        scope, identity = payload["origin_scope"], item["source_id"]
        revision, position = item["revision"], item["position"]
        if type(position) is not int or position < 0:
            return None
        if item["namespace"] == "platform":
            if {
                "scope": scope,
                "message_id": identity,
                "revision": revision,
            } not in json.loads(record.source_refs):
                return None
            stored = await session.get(
                ExternalSourceMedia, (scope, "platform", identity, revision, position)
            )
            if stored is None:
                return None
            asset = {
                "kind": "image",
                "uri": "owned://" + stored.sha256,
                "sha256": stored.sha256,
            }
            artifact = {
                "namespace": "platform",
                "scope": scope,
                "source_id": identity,
                "revision": revision,
                "position": position,
            }
        elif item["namespace"] == "drawing":
            source = await session.get(ExternalSourceHead, (scope, "drawing", identity))
            image = (
                await session.get(
                    ExternalSourceRevision,
                    (scope, "drawing", identity, revision),
                )
                if source and source.allowed and source.revision == revision
                else None
            )
            job = await session.get(ExternalActionJob, identity)
            if (
                image is None
                or hashlib.sha256(image.payload.encode()).hexdigest() != revision
                or job is None
                or job.namespace != "image_generation"
                or job.state != "acknowledged"
                or json.loads(job.domain)[:4] != json.loads(record.domain)[:4]
            ):
                return None
            original = json.loads(image.payload)
            if (
                original.get("source_kind") != "generated_image"
                or original.get("creation_job_id") != identity
                or original.get("domain") != job.domain
                or position >= len(original.get("assets", []))
            ):
                return None
            asset = original["assets"][position]
            artifact = {
                "namespace": "drawing",
                "scope": scope,
                "job_id": f"{identity}:{position}",
                "revision": json.loads(job.request)["configuration_signature"],
            }
            stored = await session.get(
                ExternalSourceMedia,
                (scope, "action:drawing", artifact["job_id"], artifact["revision"], 0),
            )
            for ref in original.get("dependencies", []):
                if ref["namespace"] != "platform":
                    return None
                states = await self.sources.retained_source_states_in_session(
                    session, event, scope, ((ref["source_id"], ref["revision"]),)
                )
                if any(value.get("state") != "available" for value in states.values()):
                    return None
        elif item["namespace"] == "life_drawing":
            life_media = await self.life_media_asset(session, identity)
            if life_media is None or position != 0:
                return None
            asset, stored = life_media
            if stored.sha256 != revision:
                return None
            artifact = {
                "namespace": "life_drawing",
                "job_id": stored.source_id,
                "revision": stored.revision,
            }
        else:
            return None
        if (
            stored is None
            or asset.get("kind") != "image"
            or asset.get("uri") != "owned://" + stored.sha256
            or asset.get("sha256") != stored.sha256
            or Path(stored.owned_path).resolve()
            != (self.service.images.root / (stored.sha256 + ".media")).resolve()
        ):
            return None
        return asset, artifact, stored

    async def create(self, event, content, media):
        """Retain a complete actually generated draft without submitting a post.

        Args:
            event: Actual current configured publication event.
            content: Complete final configured/generated caption.
            media: Exact currently authorized original generated-image references.

        Returns:
            A durable pending draft handle/revision or an explicit unavailable result.
        """
        if (
            not self.current(event)
            or not isinstance(content, str)
            or not content.strip()
            or not isinstance(media, list)
        ):
            return {"state": "unavailable"}
        if not await self.publication.authorized(event):
            return {"state": "permission_denied"}
        for item in media:
            if (
                not isinstance(item, dict)
                or set(item) != {"namespace", "source_id", "revision", "position"}
                or item["namespace"] != "drawing"
            ):
                return {"state": "unavailable"}
            await self.service.images._reference(
                event,
                item["namespace"],
                item["source_id"],
                item["revision"],
                item["position"],
            )
        prepared = event.get_extra("_companion_prepared")
        scope = self.sources._scope(event)
        payload = {
            "state": "pending",
            "author_id": event.get_sender_id(),
            "content": content,
            "media": [dict(item) for item in media],
            "origin_scope": scope,
            "published_fid": "",
            "reject_reason": "",
        }
        references = [
            {"scope": scope, "message_id": item.message_id, "revision": item.revision}
            for item in prepared.sources
        ]
        return await self._save(event, prepared, payload, references)

    @staticmethod
    def _strip_wake_prefix(context, text):
        """Strip any configured wake prefix (or default '/') from command text."""
        stripped = str(text or "").strip()
        prefixes = []
        get_config = getattr(context, "get_config", None)
        if callable(get_config):
            try:
                cfg = get_config()
            except Exception:
                cfg = None
            if isinstance(cfg, dict):
                raw_prefixes = cfg.get("wake_prefix")
                if isinstance(raw_prefixes, (list, tuple)):
                    prefixes.extend(
                        p for p in raw_prefixes if isinstance(p, str) and p
                    )
                elif isinstance(raw_prefixes, str) and raw_prefixes:
                    prefixes.append(raw_prefixes)
        if "/" not in prefixes:
            prefixes.append("/")
        for prefix in sorted(set(prefixes), key=len, reverse=True):
            if stripped.startswith(prefix):
                return stripped[len(prefix) :].lstrip()
        return stripped

    async def submit(self, event, source, *, generated=False):
        """Collect an actual human command and its complete authorized originals.

        Args:
            event: Original command sender and physical window.
            source: Immutable current command source selected by the host.
            generated: Run the configured post generation stage for a real admin.

        Returns:
            The saved version, or a content-free denial.
        """
        prepared = event.get_extra("_companion_prepared")
        if (
            not self.current(event, submission=True)
            or source not in prepared.sources
            or generated
            and not (event.is_admin() and self.current(event))
        ):
            return {"state": "permission_denied"}
        current = await self.sources.read(
            event, prepared.current_id, revision=source.revision
        )
        words = self._strip_wake_prefix(self.context, source.text).split(maxsplit=1)
        if (
            current.get("state") != "available"
            or source.message_id != prepared.current_id
            or not words
            or words[0]
            not in ({"写说说", "写稿"} if generated else {"投稿", "匿名投稿"})
        ):
            return {"state": "unavailable"}
        content = words[1] if len(words) == 2 else ""
        scope = self.sources._scope(event)
        references, media = [], []
        for identity in dict.fromkeys((prepared.current_id, *current["reply_to"])):
            original = (
                current
                if identity == prepared.current_id
                else await self.sources.read(event, identity)
            )
            if original.get("state") != "available":
                return {"state": "unavailable", "reason": "quoted_source_unavailable"}
            references.append(
                {
                    "scope": scope,
                    "message_id": identity,
                    "revision": original["revision"],
                }
            )
            for asset in original["assets"]:
                if str(asset["kind"]).casefold() != "image":
                    return {"state": "unavailable", "reason": "unsupported_attachment"}
                if not self.current(event, submission=True):
                    return {"state": "permission_denied"}
                await self.service.images.image(
                    event, identity, original["revision"], asset["position"]
                )
                media.append(
                    {
                        "namespace": "platform",
                        "source_id": identity,
                        "revision": original["revision"],
                        "position": asset["position"],
                    }
                )
        if generated:
            settings = self.service.configuration.get("llm", {})
            topic = f"\n\n主题：{content}" if content else ""
            response = await self.publication.text(
                event,
                "manual_draft",
                str(settings.get("post_prompt", "")) + topic,
                "沿用当前 AstrBot 人格和聊天语气。只输出完整说说正文，不写工具调用、发布状态或解释。",
            )
            if response.get("state") == "acknowledged":
                content = response["content"]
            elif response.get("state") in {"requested", "unknown"}:
                return {"state": "unknown", "retry_allowed": False}
            else:
                return {
                    "state": "unavailable",
                    "reason": response.get("reason", "generation_failed"),
                }
            if not await self.publication.authorized(event, manual=True):
                return {"state": "permission_denied"}
        if not content and not media:
            return {"state": "invalid_arguments"}
        payload = {
            "state": "pending",
            "author_id": source.sender_id,
            "author_name": source.sender_name,
            "anonymous": words[0] == "匿名投稿",
            "submission": True,
            "generated": generated,
            "content": content,
            "media": media,
            "origin_scope": scope,
            "published_fid": "",
            "reject_reason": "",
        }
        return await self._save(event, prepared, payload, references, submission=True)

    async def _save(self, event, prepared, payload, references, *, submission=False):
        domain = self.domain(event)
        scope = payload["origin_scope"]
        identity = hashlib.sha256(
            json.dumps(
                [
                    "qzone_human_submission" if submission else domain,
                    scope,
                    prepared.current_id,
                ]
            ).encode()
        ).hexdigest()

        def authorize():
            return (
                self.current(event, submission=submission)
                and self.domain(event) == domain
                and (
                    not payload.get("generated")
                    or (event.is_admin() and self.current(event))
                )
            )

        async with self.authority._feedback_transaction(event, prepared, []) as (
            session,
            _,
        ):
            if not authorize():
                return {"state": "permission_denied"}
            if submission and (
                await session.scalar(
                    select(CompanionHead.entry_id)
                    .where(
                        CompanionHead.kind == "qzone_draft",
                        CompanionHead.entry_id == identity,
                        CompanionHead.domain != domain,
                    )
                    .limit(1)
                )
            ):
                return {"state": "unavailable"}
            head, old, previous = await self._get(session, domain, identity)
            if head is not None:
                first = await session.get(
                    CompanionRevision, (domain, "qzone_draft", identity, 1)
                )
                if (
                    first is None
                    or {
                        key: value
                        for key, value in json.loads(first.payload).items()
                        if key != "display_id"
                    }
                    != payload
                    or json.loads(first.source_refs) != references
                ):
                    return {"state": "conflict", "draft_id": identity}
                if old is None or not await self._visible(
                    session, event, old, previous, domain=domain, authorize=authorize
                ):
                    return {"state": "unavailable"}
                return {
                    "state": "acknowledged",
                    "draft_id": identity,
                    "revision": head.revision,
                    "draft_state": previous["state"],
                    "display_id": previous.get("display_id"),
                }
            number = await self._insert_pending(
                session, domain, identity, payload, references
            )
            _, record, _ = await self._get(session, domain, identity)
            if not await self._visible(
                session, event, record, payload, domain=domain, authorize=authorize
            ):
                raise ValueError("Draft provenance changed before commit")
        return {
            "state": "acknowledged",
            "draft_id": identity,
            "revision": 1,
            "draft_state": "pending",
            "display_id": number,
        }

    async def _insert_pending(self, session, domain, identity, payload, references):
        maximum = (
            await session.execute(
                select(func.max(cast(CompanionHead.entry_id, Integer))).where(
                    CompanionHead.domain == domain,
                    CompanionHead.kind == "qzone_draft_number",
                )
            )
        ).scalar_one()
        number = (maximum or 0) + 1
        payload["display_id"] = number
        alias = CompanionHead(
            domain=domain,
            kind="qzone_draft_number",
            entry_id=str(number),
            revision=0,
        )
        await self._append(session, alias, {"draft_id": identity}, references)
        head = CompanionHead(
            domain=domain, kind="qzone_draft", entry_id=identity, revision=0
        )
        await self._append(session, head, payload, references)
        return number

    async def draft_for_life(self, content, *, source_entry_id, now):
        """Retain one life-sourced draft in the original pending review store."""

        def current():
            settings = life_settings(self.context.companion_configuration)
            return (
                not self._closed
                and self.service._active
                and self.publication.drafts is self
                and self.publication.automation
                is getattr(self.service, "automation", None)
                and self.publication.automation._active
                and not self.publication.automation._closed
                and capability_enabled(self.context.companion_configuration, "qzone")
                and settings["life_enabled"]
                and settings["life_allow_qzone_draft"]
            )

        if not current() or not content.strip() or not source_entry_id:
            return {"state": "unavailable"}
        try:
            family, platform, account, persona = await resolve_life_account(
                self.context
            )
        except (ValueError, OSError, TimeoutError):
            return {"state": "unavailable"}
        scope = json.dumps(
            [family, platform, account, "private", account],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        domain = json.dumps(
            [family, platform, account, persona, "bot_self", "qzone_drafts"],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        identity = hashlib.sha256(
            json.dumps([domain, "life", source_entry_id]).encode()
        ).hexdigest()
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            if not current():
                return {"state": "unavailable"}
            head, _, payload = await self._get(session, domain, identity)
            if head is None:
                source = await read_life_publication_entry(session, source_entry_id)
                if not source:
                    return {"state": "unavailable", "reason": "life_source_unavailable"}
                media = []
                if source["kind"] == "create_art":
                    grounded = await self.life_media_asset(session, source_entry_id)
                    if grounded is None:
                        return {
                            "state": "unavailable",
                            "reason": "life_artwork_unavailable",
                        }
                    media.append(
                        {
                            "namespace": "life_drawing",
                            "source_id": source_entry_id,
                            "revision": grounded[1].sha256,
                            "position": 0,
                        }
                    )
                payload = {
                    "state": "pending",
                    "author_id": account,
                    "content": content,
                    "media": media,
                    "origin_scope": scope,
                    "published_fid": "",
                    "reject_reason": "",
                    "life_source_entry_id": source_entry_id,
                }
                await self._insert_pending(session, domain, identity, payload, [])
                await session.commit()
            elif not head.allowed or payload is None:
                return {"state": "unavailable"}
        return {
            "state": "acknowledged",
            "draft_id": identity,
            "revision": 1 if head is None else head.revision,
            "draft_state": payload["state"],
            "display_id": payload["display_id"],
        }

    async def recall_submission(self, event, number):
        """Withdraw an exact still-pending draft for its author or reviewer.

        Args:
            event: Original prepared recall command.
            number: Displayed stable numeric handle.

        Returns:
            Committed or not_submitted outcome without affecting published posts.
        """
        if type(number) is not int or number < 1:
            return {"state": "not_submitted", "reason": "invalid_draft_number"}
        if not (
            self.current(event, submission=True)
            or event.is_admin()
            and self.current(event)
        ):
            return {"state": "permission_denied"}
        domain, prepared = self.domain(event), event.get_extra("_companion_prepared")

        def authorize():
            return (
                self.current(event, submission=True)
                or event.is_admin()
                and self.current(event)
            ) and self.domain(event) == domain

        async with self.authority._feedback_transaction(event, prepared, []) as (
            session,
            _,
        ):
            if not authorize():
                return {"state": "permission_denied"}
            head, record, draft = await self._number(session, domain, number)
            if record is None or not await self._visible(
                session, event, record, draft, domain=domain, authorize=authorize
            ):
                return {"state": "unavailable"}
            if not (
                draft.get("submission")
                and draft["author_id"] == event.get_sender_id()
                or event.is_admin()
                and self.current(event)
            ):
                return {"state": "permission_denied"}
            if draft["state"] != "pending":
                return {"state": "not_submitted", "reason": "draft_not_pending"}
            draft.update(state="recalled", reject_reason="")
            await self._append(session, head, draft, json.loads(record.source_refs))
            if not authorize() or not (
                draft.get("submission")
                and draft["author_id"] == event.get_sender_id()
                or event.is_admin()
                and self.current(event)
            ):
                raise ValueError("Draft recall permission changed before commit")
        return {
            "state": "committed",
            "draft_id": head.entry_id,
            "revision": head.revision,
        }

    async def _number(self, session, domain, number):
        alias = await session.get(
            CompanionHead, (domain, "qzone_draft_number", str(number))
        )
        record = (
            await session.get(
                CompanionRevision,
                (domain, "qzone_draft_number", str(number), alias.revision),
            )
            if alias is not None and alias.allowed
            else None
        )
        if record is not None:
            identity = json.loads(record.payload).get("draft_id")
            if isinstance(identity, str) and identity:
                head, draft_record, draft = await self._get(session, domain, identity)
                if draft_record is not None and draft.get("display_id") == number:
                    return head, draft_record, draft
        return None, None, None
    async def resolve_number(self, event, number):
        """Resolve a stable original numeric handle without treating list order as identity.

        Args:
            event: Actual prepared reviewer in this account and current persona.
            number: Positive one-based displayed draft number.

        Returns:
            Exact native draft identity, or None when its alias or provenance is
            unavailable. Rejected drafts retain their number; numbers are not reused.
        """
        if (
            type(number) is not int
            or number < 1
            or not self.current(event)
            or not await self.service._authorize(event)
        ):
            return None
        domain = self.domain(event)
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            head, draft_record, draft = await self._number(session, domain, number)
            if draft_record is None or not await self._visible(
                session, event, draft_record, draft
            ):
                return None
        return head.entry_id if self.current(event) else None

    async def read(self, event, identity):
        """Read a complete retained review artifact under current native permission.

        Args:
            event: Actual prepared reviewer in this bot/persona.
            identity: Exact durable draft handle.

        Returns:
            Complete draft content/state or content-free unavailability.
        """
        if (
            not self.current(event)
            or not isinstance(identity, str)
            or not await self.service._authorize(event)
        ):
            return {"state": "unavailable"}
        domain = self.domain(event)
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            head, record, payload = await self._get(session, domain, identity)
            if record is None or not await self._visible(
                session, event, record, payload
            ):
                return {"state": "unavailable"}
            result = self._projection(payload)
            result.update(draft_id=identity, revision=head.revision)
            if payload.get("publication_job_id"):
                job = await session.get(
                    ExternalActionJob, payload["publication_job_id"]
                )
                request = json.loads(job.request) if job else {}
                result["publication_state"] = (
                    job.state
                    if job is not None
                    and job.namespace == "qzone_draft_publish"
                    and request.get("draft_domain") == domain
                    and request.get("draft_id") == identity
                    else "unknown"
                )
        return (
            {"state": "available", "draft": result}
            if self.current(event)
            else {"state": "unavailable"}
        )

    async def list(self, event):
        """List this account/persona's authorized current draft versions.

        Args:
            event: Actual native reviewer.

        Returns:
            Complete currently permitted draft records, without granting origin chats.
        """
        if not self.current(event) or not await self.service._authorize(event):
            return {"state": "unavailable", "drafts": []}
        domain = self.domain(event)
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            records = (
                await session.execute(
                    select(CompanionHead, CompanionRevision, ExternalActionJob.state)
                    .join(
                        CompanionRevision,
                        (CompanionRevision.domain == CompanionHead.domain)
                        & (CompanionRevision.kind == CompanionHead.kind)
                        & (CompanionRevision.entry_id == CompanionHead.entry_id)
                        & (CompanionRevision.revision == CompanionHead.revision),
                    )
                    .outerjoin(
                        ExternalActionJob,
                        (
                            ExternalActionJob.job_id
                            == func.json_extract(
                                CompanionRevision.payload, "$.publication_job_id"
                            )
                        )
                        & (ExternalActionJob.namespace == "qzone_draft_publish")
                        & (
                            func.json_extract(
                                ExternalActionJob.request, "$.draft_domain"
                            )
                            == domain
                        )
                        & (
                            func.json_extract(ExternalActionJob.request, "$.draft_id")
                            == CompanionHead.entry_id
                        ),
                    )
                    .where(
                        CompanionHead.domain == domain,
                        CompanionHead.kind == "qzone_draft",
                        CompanionHead.allowed,
                    )
                )
            ).all()
            rows = []
            for head, record, publication_state in records:
                payload = json.loads(record.payload)
                if not await self._visible(session, event, record, payload):
                    continue
                result = self._projection(payload)
                result.update(draft_id=head.entry_id, revision=head.revision)
                if payload.get("publication_job_id"):
                    result["publication_state"] = publication_state or "unknown"
                rows.append(result)
        return (
            {"state": "available", "drafts": rows}
            if self.current(event)
            else {"state": "unavailable", "drafts": []}
        )

    async def list_pending_for_tool(self, event, *, limit=5):
        """Show pending draft text through the same review provenance as native chat.

        Args:
            event: Actual source-bound administrator and selected persona.
            limit: Maximum number of pending drafts to show.

        Returns:
            Original scoped tool output with an exact review citation for each draft.
        """
        if type(limit) is not int or not 1 <= limit <= 10:
            return self.service._result({"state": "invalid_arguments", "drafts": []})
        result = await self.list(event)
        if result["state"] != "available":
            return self.service._result(result)
        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        drafts, references = [], []
        for row in result["drafts"]:
            if row["state"] != "pending":
                continue
            try:
                citation = await self.review_text(
                    event, row["draft_id"], expected_revision=row["revision"]
                )
            except ValueError:
                continue
            drafts.append(
                {
                    **{key: row[key] for key in ("draft_id", "revision", "content")},
                    "display_id": row.get("display_id"),
                    "image_count": len(row["media"]),
                }
            )
            references.append(
                SourceReference(scope=scope, persona_id=persona, **citation)
            )
            if len(drafts) == limit:
                break
        if (
            not self.current(event)
            or self.sources._scope(event) != scope
            or event.get_extra("_trace_persona_id") != persona
        ):
            return self.service._result({"state": "unavailable", "drafts": []})
        return self.service._result(
            {"state": "available", "drafts": drafts},
            content_sources={0: tuple(references)} if references else None,
        )

    @staticmethod
    def _projection(payload):
        result = {key: value for key, value in payload.items() if key != "origin_scope"}
        if payload.get("anonymous"):
            result.pop("author_id", None)
            result.pop("author_name", None)
        if payload.get("submission"):
            result["media"] = [
                {"namespace": item["namespace"], "position": index}
                for index, item in enumerate(payload["media"])
            ]
        return result

    async def update(
        self, event, identity, *, expected_revision, operation, content="", reason=""
    ):
        """Apply an explicit current-version edit, rejection or recall atomically.

        Args:
            event: Actual original reviewer.
            identity: Exact draft handle.
            expected_revision: Version actually shown to this reviewer.
            operation: Explicit edit, reject or recall action.
            content: Full replacement body for edit.
            reason: Explicit review reason for rejection.

        Returns:
            Committed/stale/unavailable result without making a model or post request.
        """
        if (
            type(expected_revision) is not int
            or expected_revision < 1
            or operation not in {"edit", "reject", "recall"}
            or not isinstance(content, str)
            or not isinstance(reason, str)
            or operation == "edit"
            and not content.strip()
        ):
            raise ValueError("Invalid draft review")
        if not self.current(event) or not await self.service._authorize(event):
            return {"state": "unavailable"}
        domain, prepared = self.domain(event), event.get_extra("_companion_prepared")
        async with self.authority._feedback_transaction(event, prepared, []) as (
            session,
            _,
        ):
            head, record, payload = await self._get(session, domain, identity)
            if record is None or not await self._visible(
                session, event, record, payload
            ):
                return {"state": "unavailable"}
            if head.revision != expected_revision:
                return {"state": "stale", "revision": head.revision}
            if payload["state"] != "pending":
                return {"state": "not_submitted", "reason": "draft_not_pending"}
            if operation == "edit":
                payload["content"] = content
            else:
                payload["state"] = "rejected" if operation == "reject" else "recalled"
                payload["reject_reason"] = reason if operation == "reject" else ""
            await self._append(session, head, payload, json.loads(record.source_refs))
            if not self.current(event):
                raise ValueError("Draft reviewer changed before commit")
        result = {"state": "committed", "draft_id": identity, "revision": head.revision}
        if operation == "reject" and payload.get("submission"):
            try:
                await self.publication.notifications.notify(
                    event, result, kind="author"
                )
            except Exception as error:
                logger.warning(
                    "QQ-space rejection author notice failed (%s)",
                    type(error).__name__,
                )
        return result

    async def _publish_allowed(self, event, request):
        if (
            not self.current(event)
            or request["draft_domain"] != self.domain(event)
            or not await self.service._authorize(event)
        ):
            return False
        async with self.database.get_db() as session:
            head, record, payload = await self._get(
                session, request["draft_domain"], request["draft_id"]
            )
            return record is not None and await self._visible(
                session, event, record, payload
            )

    async def admit(self, session, event, _prepared, job):
        """Claim the reviewed version in the same transaction as the actual intent.

        Args:
            session: Original HostActions admission transaction.
            event: Actual prepared reviewer.
            _prepared: Original immutable current input.
            job: Actual not-yet-submitted parent publication intent.

        Returns:
            A precise local denial, or None after the original claim is durable.
        """
        request = json.loads(job.request)
        head, record, payload = await self._get(
            session, request["draft_domain"], request["draft_id"]
        )
        if record is None or not await self._visible(session, event, record, payload):
            return {"state": "not_submitted", "reason": "draft_unavailable"}
        if (
            head.revision != request["expected_revision"]
            or payload["state"] != "pending"
        ):
            return {
                "state": "not_submitted",
                "reason": "draft_revision_or_state_changed",
            }
        if source_entry_id := payload.get("life_source_entry_id"):
            previous = await session.scalar(
                life_qzone_publication_claims(source_entry_id, account=job.account)
            )
            if previous is not None:
                return life_qzone_publication_denial(previous)
        payload.update(
            state="approved",
            publication_state="requested",
            publication_job_id=job.job_id,
        )
        await self._append(session, head, payload, json.loads(record.source_refs))
        return None

    async def settle(self, session, job, receipt):
        """Retain actual known/unknown effects even when the reviewer has gone away.

        Args:
            session: Original HostActions settlement transaction.
            job: Actual parent intent.
            receipt: Actual child effect outcome, never a generated completion claim.
        """
        request = json.loads(job.request)
        head, record, payload = await self._get(
            session, request["draft_domain"], request["draft_id"]
        )
        if record is None or payload.get("publication_job_id") != job.job_id:
            raise ValueError("Draft publication claim changed")
        payload["publication_state"] = receipt["state"]
        payload["state"] = (
            "published"
            if receipt["state"] == "acknowledged"
            else "approved"
            if receipt["state"] == "unknown"
            else "pending"
        )
        payload["published_fid"] = (
            receipt.get("post_id", "") if receipt["state"] == "acknowledged" else ""
        )
        await self._append(session, head, payload, json.loads(record.source_refs))

    async def publish(self, event, identity, *, expected_revision):
        """Publish one reviewed draft through the original unique effect owner.

        Args:
            event: Actual prepared reviewer.
            identity: Exact draft handle.
            expected_revision: Actual reviewed version, never a latest fallback.

        Returns:
            Actual acknowledged/unknown/denied receipt. Unknown is never reset
            to pending and concurrent reviewers cannot submit duplicate posts.
        """
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("Invalid reviewed draft version")
        if not self.current(event):
            return {"state": "unavailable"}
        request = {
            "draft_domain": self.domain(event),
            "draft_id": identity,
            "expected_revision": expected_revision,
        }
        if self.management.is_current(event):
            request["review_operator"] = event.get_extra("_qzone_draft_review").operator

        async def perform():
            actual = await self.read(event, identity)
            if actual.get("state") != "available":
                return {"state": "not_submitted", "reason": "draft_unavailable"}
            draft = actual["draft"]
            if draft.get("publication_job_id") != self.consumer.actions.current_job_id:
                return {"state": "not_submitted", "reason": "draft_claim_changed"}
            content = draft["content"]
            if draft.get("submission") and self.service.configuration.get(
                "show_name", False
            ):
                author = (
                    "匿名者"
                    if draft.get("anonymous")
                    else draft["author_name"] or draft["author_id"]
                )
                content = f"【来自 {author} 的投稿】" + (
                    f"\n\n{content}" if content else ""
                )
            try:
                media = await self.review_media(
                    event, identity, expected_revision=expected_revision
                )
            except (ValueError, OSError):
                return {
                    "state": "not_submitted",
                    "reason": "draft_media_or_permission_unavailable",
                }
            result = await self.consumer.publish(
                event,
                event.get_extra("_companion_prepared"),
                text=content,
                media=media,
                authorize=lambda: self._publish_allowed(event, request),
                intent_key=self.consumer.actions.current_job_id,
                review_mode="literal",
            )
            if result.get("state") in {
                "permission_denied",
                "unavailable",
                "resource_unavailable",
            }:
                return {
                    "state": "not_submitted",
                    "reason": "draft_media_or_permission_unavailable",
                }
            return result

        receipt = await self.consumer.actions.run(
            event,
            event.get_extra("_companion_prepared"),
            "qzone_draft_publish",
            request,
            perform,
            authorize=self._publish_allowed,
            accounting=self,
        )
        if receipt.get("state") == "acknowledged":
            try:
                actual = await self.read(event, identity)
                draft = actual.get("draft", {})
                if draft.get("submission") and draft.get("state") == "published":
                    await self.publication.notifications.notify(
                        event,
                        {"draft_id": identity, "revision": draft["revision"]},
                        kind="author",
                    )
            except Exception as error:
                logger.warning(
                    "QQ-space publication author notice failed (%s)",
                    type(error).__name__,
                )
        return receipt
