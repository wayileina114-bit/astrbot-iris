"""Designated QQ-space review and publication notifications under shared action claims."""

import asyncio
import hashlib
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from aiocqhttp.exceptions import ActionFailed
from sqlalchemy import func, select

from astrbot.core import logger
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.db.po import (
    CompanionRevision,
    ExternalActionJob,
)
from astrbot.core.external_parser.cards import render_parser_card
from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import bind_outgoing_send_authority
from astrbot.core.platform_state import PlatformSendBlocked


class _NoticePermissionChanged(Exception):
    """Internal signal when notice authorization is revoked during card rendering."""


class HostQzoneNotifications:
    """Deliver only actual designated artifacts, without borrowing human chats."""

    def __init__(self, publication):
        self.publication = publication
        self.automation = publication.automation
        self.actions = publication.actions
        self.service = publication.service
        self.context = publication.context
        self.database = self.context.companion.database
        self.sources = self.service.sources
        self.images = self.service.images
        self.grants = self.context.companion_configured_actions
        self._policy = self._configuration
        self._active = False
        self._closed = False
        self._tasks: set[asyncio.Task] = set()

    def _configuration(self):
        settings = self.service.configuration
        trigger = settings.get("trigger", {})
        return {
            "enabled": capability_enabled(
                self.context.companion_configuration, "qzone"
            ),
            "manage_group": str(settings.get("manage_group", "") or "").strip(),
            "admin_uins": settings.get("admin_uins", []),
            "send_admin": bool(trigger.get("send_admin", False)),
            "render_publish_result": bool(settings.get("render_publish_result", True)),
            "render_result_width": settings.get("render_result_width", 900),
            "show_name": bool(settings.get("show_name", False)),
        }

    def initialize(self):
        if self._closed:
            raise ValueError("QQ-space notifications are closed")
        if self.sources.external_source_policies.get("qzone_notice") not in (
            None,
            self,
        ):
            raise ValueError("QQ-space notice source policy already has an owner")
        self.grants.register("qzone.notice", self._policy)
        self.sources.external_source_policies["qzone_notice"] = self
        self._active = True

    def _targets(self, *, scheduled=True):
        settings = self.service.configuration
        routes = []
        manage_group = str(settings.get("manage_group", "") or "").strip()
        if manage_group.isascii() and manage_group.isdigit() and int(manage_group) > 0:
            routes.append((manage_group, manage_group, True))
        choices = [settings.get("admin_uins", [])]
        config = getattr(self.context, "get_config", None)
        if callable(config):
            global_config = config()
            if isinstance(global_config, dict):
                choices.append(global_config.get("admins_id", []))
        seen = set()
        for raw in choices:
            if isinstance(raw, str):
                items = raw.replace("\n", ",").split(",")
            elif isinstance(raw, (list, tuple, set)):
                items = raw
            else:
                continue
            for item in items:
                value = str(item).strip()
                if (
                    value.isascii()
                    and value.isdigit()
                    and int(value) > 0
                    and value not in seen
                ):
                    seen.add(value)
                    routes.append(("", value, False))
        return routes

    def _live(self, event, kind):
        hooks = getattr(self.context, "companion_hooks", None)
        grant = event.get_extra("_companion_configured_action")
        if (
            not self._active
            or self._closed
            or not self.service._active
            or not self.actions._active
            or not self.automation._active
            or getattr(self.context, "companion_actions", None)
            is not self.actions.actions
            or getattr(self.context, "companion_images", None) is not self.images
            or self.sources.external_source_policies.get("qzone_notice") is not self
            or hooks is None
            or not getattr(hooks, "active", False)
            or not capability_enabled(self.context.companion_configuration, "qzone")
            or kind in {"draft", "publish"}
            and not self.service.configuration.get("trigger", {}).get(
                "send_admin", False
            )
        ):
            return False
        return grant is not None and self.grants.is_current(event, grant)

    def __call__(self, event, source, grant):
        return (
            isinstance(source, dict)
            and source.get("namespace") == "qzone_notice"
            and isinstance(source.get("source_id"), str)
            and bool(source["source_id"])
            and isinstance(source.get("payload"), dict)
            and self._live(event, source["payload"].get("kind", ""))
        )

    async def _artifact(self, session, event, anchor):
        """Resolve and validate the designated draft or publication artifact.

        Args:
            session: Active read transaction.
            event: Designated configured notice event.
            anchor: Program-selected durable draft version or actual publication.

        Returns:
            Full validated content, media and original occurrence time, or None.
        """
        if not isinstance(anchor, dict):
            return None
        kind = anchor.get("kind")
        if kind not in {"draft", "publish", "submission", "author"} or not self._live(
            event, kind
        ):
            return None
        domain = anchor.get("domain")
        drafts = self.publication.drafts
        if kind in {"draft", "submission", "author"}:
            if (
                not isinstance(domain, str)
                or not isinstance(anchor.get("id"), str)
                or type(anchor.get("revision")) is not int
            ):
                return None
            head, record, payload = await drafts._get(session, domain, anchor["id"])
            original = await session.get(
                CompanionRevision,
                (domain, "qzone_draft", anchor["id"], anchor["revision"]),
            )
            if head is None or record is None or original is None:
                return None
            allowed_states = (
                {"rejected", "published"}
                if kind == "author"
                else {"pending", "approved", "published"}
            )
            if payload.get("state") not in allowed_states:
                return None
            if kind == "author" and not payload.get("submission"):
                return None
            if payload.get("state") == "published" and payload.get(
                "publication_job_id"
            ):
                claim = await session.get(
                    ExternalActionJob, payload.get("publication_job_id", "")
                )
                if claim is None or claim.namespace != "qzone_draft_publish":
                    return None
                claim_request = json.loads(claim.request)
                if (
                    claim_request.get("draft_domain") != domain
                    or claim_request.get("draft_id") != anchor["id"]
                ):
                    return None
                original_payload = json.loads(original.payload)
                if any(
                    original_payload.get(key) != payload.get(key)
                    for key in ("content", "media", "origin_scope")
                ):
                    return None
            created_at = original.created_at
        else:
            if not isinstance(anchor.get("id"), str):
                return None
            job = await session.get(ExternalActionJob, anchor["id"])
            if (
                job is None
                or job.namespace != "qzone"
                or job.state not in {"acknowledged", "rejected", "unknown"}
            ):
                return None
            digest = hashlib.sha256(
                json.dumps(
                    [job.request, job.state, job.receipt or ""],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            if anchor.get("revision") != digest:
                return None
            request = json.loads(job.request)
            receipt = json.loads(job.receipt or "{}")
            payload = {
                "state": job.state,
                "content": request.get("text", ""),
                "media": request.get("media", []),
                "post_id": receipt.get("post_id", ""),
                "reason": receipt.get("reason", ""),
                "job_id": job.job_id,
                "origin_scope": self.sources._scope(event),
            }
            record = job
            created_at = job.created_at
        if kind in {"draft", "submission", "author"}:
            if not await drafts._visible(
                session,
                event,
                record,
                payload,
                domain=domain,
                authorize=lambda: self._live(event, kind),
            ):
                return None
        if kind == "author":
            return {
                **payload,
                "media": [],
                "created_at": created_at,
                "record": record,
            }
        return {**payload, "created_at": created_at, "record": record}

    @staticmethod
    def _author_route(payload):
        author = str(payload.get("author_id", "") or "").strip()
        if not author.isascii() or not author.isdigit() or int(author) <= 0:
            return []
        return [("", author, False)]

    async def in_session(self, session, event, source, grant):
        """Bind a notice projection to its real recipient and durable effect claim."""
        if not self(event, source, grant):
            return False
        job = await session.get(ExternalActionJob, source.get("source_id"))
        payload = source.get("payload", {})
        if (
            job is None
            or job.namespace != "qzone_notice"
            or job.state != "requested"
            or payload.get("source_kind") != "configured_qzone_notice"
        ):
            return False
        request = json.loads(job.request)
        if request.get("target_scope") != self.sources._scope(event):
            return False
        artifact = await self._artifact(session, event, request.get("artifact", {}))
        return artifact is not None

    async def admit(self, session, _event, _prepared, job):
        request = json.loads(job.request)
        prior = await session.scalar(
            select(ExternalActionJob.state)
            .where(
                ExternalActionJob.account == job.account,
                ExternalActionJob.namespace == "qzone_notice",
                ExternalActionJob.job_id != job.job_id,
                func.json_extract(ExternalActionJob.request, "$.artifact")
                == json.dumps(
                    request["artifact"],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                func.json_extract(ExternalActionJob.request, "$.target_scope")
                == request["target_scope"],
                ExternalActionJob.state.in_(["requested", "unknown", "acknowledged"]),
            )
            .limit(1)
        )
        if prior:
            return {
                "state": "not_submitted",
                "reason": "notice_already_recorded"
                if prior == "acknowledged"
                else "notice_result_unknown",
                "retry_allowed": False,
            }
        return None

    async def settle(self, _session, _job, _receipt):
        """Keep notice delivery settlement in the shared durable action ledger."""

    async def _presentation(self, event, request, permitted):
        """Prepare local previews from exact owned originals before final admission.

        Args:
            event: Current designated configured notice event.
            request: Canonical notice action request.
            permitted: Live authorization callback checked before rendering.

        Returns:
            Rendered card image and/or plain summary constructed solely from exact
            text and available original draft pictures, without a model request.
        """
        anchor = request["artifact"]
        kind = anchor["kind"]
        image_paths = []
        digests = []
        async with self.database.get_db() as session:
            artifact = await self._artifact(session, event, anchor)
            if artifact is None:
                return None
            for reference in artifact["media"]:
                if kind in {"draft", "submission"}:
                    media = await self.publication.drafts._media_asset(
                        session, event, artifact["record"], artifact, reference
                    )
                    if media is None:
                        return None
                    _, _, stored = media
                    path = Path(stored.owned_path)
                    await self.images._disk(self.images._read, path, stored.sha256)
                    image_paths.append(path)
                    digests.append(stored.sha256)
        if not await permitted():
            return None
        is_draft = kind in {"draft", "submission"}
        title = request.get("title", "")
        headline = request.get("headline", "")
        content = str(artifact.get("content", "") or "").strip()
        lines = [part for part in (headline, title) if part]
        if is_draft:
            number = artifact.get("display_id")
            if number is not None:
                lines.append(f"编号：#{number}")
            if artifact.get("submission") and self.service.configuration.get(
                "show_name", False
            ):
                author = (
                    "匿名者"
                    if artifact.get("anonymous")
                    else artifact.get("author_name") or artifact.get("author_id", "")
                )
                if author:
                    lines.append(f"投稿人：{author}")
        elif kind == "publish":
            lines.append(f"状态：{artifact.get('state', '')}")
            if artifact.get("post_id"):
                lines.append(f"动态 ID：{artifact['post_id']}")
            if artifact.get("reason"):
                lines.append(f"原因：{artifact['reason']}")
        else:
            state_label = (
                "已发布" if artifact.get("state") == "published" else "未通过审核"
            )
            number = artifact.get("display_id")
            prefix = f"投稿 #{number} " if number is not None else "你的投稿"
            lines.append(f"{prefix}{state_label}。")
            if artifact.get("state") == "rejected" and artifact.get("reject_reason"):
                lines.append(f"原因：{artifact['reject_reason']}")
        if content:
            lines.append(content)
        summary = "\n".join(lines)
        should_render = bool(
            self.service.configuration.get("render_publish_result", True)
            and (is_draft or kind == "publish")
        )
        if not should_render:
            return {
                "text": summary,
                "card": None,
                "images": list(zip(image_paths, digests)),
            }
        identity = hashlib.sha256(
            json.dumps(
                [anchor, summary, digests, "qzone-notice-card-v1"],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

        async def materialize():
            path = self.images.root / (".qzone-notice-" + uuid.uuid4().hex + ".png")
            owner = asyncio.current_task()
            if owner is not None:
                self._tasks.add(owner)
                owner.add_done_callback(self._tasks.discard)
            try:
                if not await permitted():
                    raise _NoticePermissionChanged(
                        "Notice permission changed before card render"
                    )
                await self.images._disk(
                    lambda: render_parser_card(summary, image_paths, path)
                )
                return path
            except BaseException:
                await self.images._disk(lambda: path.unlink(missing_ok=True))
                raise

        try:
            rendered = await self.images.action_resource(
                event,
                "qzone_notice_card",
                identity,
                identity,
                materialize,
                authorize=permitted,
                consume=True,
            )
        except _NoticePermissionChanged:
            return None
        except Exception as error:
            if not await permitted():
                return None
            logger.warning(
                "QQ-space notice card render failed (%s)", type(error).__name__
            )
            if is_draft:
                return {
                    "text": summary,
                    "card": None,
                    "images": list(zip(image_paths, digests)),
                }
            return {"text": summary, "card": None, "images": []}
        return {"text": summary, "card": rendered, "images": []}

    async def notify(self, origin, result, *, kind):
        """Deliver one designated notice for a durable draft or publication artifact.

        Args:
            origin: Triggering host event supplying account and persona scope.
            result: Durable draft or publication result.
            kind: Program-selected draft or publication artifact type.
        """
        if (
            not self._active
            or self._closed
            or kind not in {"draft", "publish", "submission", "author"}
            or not isinstance(result, dict)
        ):
            return
        if kind in {"draft", "publish"} and not self.service.configuration.get(
            "trigger", {}
        ).get("send_admin", False):
            return
        is_draft = kind in {"draft", "submission", "author"}
        anchor = {
            "kind": kind,
            "id": result.get("draft_id" if is_draft else "job_id"),
            "revision": result.get("revision"),
        }
        if not isinstance(anchor["id"], str) or not anchor["id"]:
            return
        scope = self.sources._scope(origin)
        if not scope:
            return
        parts = json.loads(scope)
        if len(parts) < 4:
            return
        platform_id, bot_id = str(parts[1]), str(parts[2])
        async with self.database.get_db() as session:
            if is_draft:
                prepared = origin.get_extra("_companion_prepared")
                domain = None
                if prepared is not None and getattr(prepared, "domain", None):
                    domain_parts = json.loads(prepared.domain)
                    if len(domain_parts) >= 4:
                        domain = json.dumps(
                            [*domain_parts[:4], "bot_self", "qzone_drafts"],
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                if domain is None:
                    domain = self.publication.drafts.domain(origin)
                anchor["domain"] = domain
                if type(anchor["revision"]) is not int:
                    head, _, _ = await self.publication.drafts._get(
                        session, domain, anchor["id"]
                    )
                    if head is None:
                        return
                    anchor["revision"] = head.revision
                row = await session.get(
                    CompanionRevision,
                    (anchor["domain"], "qzone_draft", anchor["id"], anchor["revision"]),
                )
                if row is None:
                    return
                payload = json.loads(row.payload)
                if kind == "author" and payload.get("state") not in {
                    "rejected",
                    "published",
                }:
                    return
            else:
                row = await session.get(ExternalActionJob, anchor["id"])
                if row is None or row.namespace != "qzone":
                    return
                anchor["revision"] = hashlib.sha256(
                    json.dumps(
                        [row.request, row.state, row.receipt or ""],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                payload = json.loads(row.request)
            due = datetime.fromtimestamp(row.created_at, UTC)
        routes = (
            self._author_route(payload)
            if kind == "author"
            else self._targets(scheduled=kind in {"draft", "publish"})
        )
        if kind == "author" and not routes:
            logger.warning("QQ-space author notice skipped: invalid author route")
        while routes:
            group_id, target_id, is_group = routes.pop(0)
            try:
                event = await self.grants.prepare(
                    "qzone.notice",
                    occurrence_id=hashlib.sha256(
                        json.dumps(
                            [anchor, group_id, target_id],
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest(),
                    scheduled_for=due,
                    platform_id=platform_id,
                    bot_id=bot_id,
                    group_id=group_id,
                    target_id=target_id,
                )
            except ValueError:
                continue
            headline = (
                (
                    "有一条管理员写稿等待审核"
                    if payload.get("generated")
                    else "有一条新的空间投稿等待审核"
                )
                if kind == "submission"
                else "有一条空间说说草稿等待审核"
                if kind == "draft"
                else "空间定时说说发布通知"
                if kind == "publish"
                else "空间投稿审核结果"
            )
            title = (
                "待审核投稿"
                if kind == "submission"
                else "待审核稿件"
                if kind == "draft"
                else "发布结果"
                if kind == "publish"
                else "投稿结果"
            )
            request = {
                "artifact": anchor,
                "target_scope": self.sources._scope(event),
                "headline": headline,
                "title": title,
            }

            async def allowed(current=event, requested=request):
                grant = current.get_extra("_companion_configured_action")
                if grant is None or not self._live(current, requested["artifact"]["kind"]):
                    return False
                async with self.database.get_db() as session:
                    return (
                        await self._artifact(session, current, requested["artifact"])
                        is not None
                    )

            async def perform(current=event, requested=request, permitted=allowed):
                job_id = self.actions.actions.current_job_id
                if not job_id or not await permitted():
                    return {
                        "state": "not_submitted",
                        "reason": "notification_permission_changed",
                    }
                presentation = await self._presentation(current, requested, permitted)
                if presentation is None:
                    return {
                        "state": "not_submitted",
                        "reason": "notification_artifact_unavailable",
                    }
                try:
                    source = await self.sources.observe_external_source(
                        current,
                        "qzone_notice",
                        job_id,
                        {
                            "source_kind": "configured_qzone_notice",
                            "kind": requested["artifact"]["kind"],
                            "artifact": requested["artifact"],
                            "target_scope": requested["target_scope"],
                            "text": presentation["text"],
                        },
                        immutable=True,
                    )
                    components = []
                    card = presentation.get("card")
                    if card is not None:
                        body, _, _ = await self.images._disk(
                            self.images._read, card.path, card.sha256
                        )
                        components.append(Image.fromBytes(body))
                    else:
                        components.append(Plain(presentation["text"]))
                        for item in presentation.get("images", []):
                            if isinstance(item, tuple):
                                path, sha256 = item
                            else:
                                path, sha256 = item, None
                            body, _, _ = await self.images._disk(
                                self.images._read, path, sha256
                            )
                            components.append(Image.fromBytes(body))

                    async def before_send():
                        if not await permitted():
                            raise PlatformSendBlocked(
                                "QQ-space notification permission changed"
                            )
                        platform = getattr(self.context, "platform_state", None)
                        if platform is not None:
                            await platform.before_send(current)

                    before = len(current.get_extra("source_deliveries") or ())
                    async with self.sources.bind(current):
                        current.set_extra(
                            "_source_origin_external_refs",
                            [
                                {
                                    "namespace": "qzone_notice",
                                    "source_id": job_id,
                                    "revision": source["revision"],
                                }
                            ],
                        )
                        await before_send()
                        with bind_outgoing_send_authority(before_send):
                            await current.send(MessageChain(components))
                    delivered = (current.get_extra("source_deliveries") or ())[before:]
                    ids = [
                        row["message_id"]
                        for row in delivered
                        if row.get("message_id")
                    ]
                    if not ids:
                        return {"state": "unknown", "retry_allowed": False}
                    return {
                        "state": "acknowledged",
                        "message_ids": ids,
                        "recipient_delivery_confirmed": False,
                    }
                except PlatformSendBlocked:
                    if not await permitted():
                        return {
                            "state": "not_submitted",
                            "reason": "notification_permission_changed",
                        }
                    return {
                        "state": "not_submitted",
                        "reason": "platform_send_blocked",
                    }
                except ActionFailed as exc:
                    info = getattr(exc, "result", None)
                    retcode = info.get("retcode") if isinstance(info, Mapping) else None
                    logger.warning(
                        "QZone notification failed (ActionFailed, retcode=%s)",
                        retcode if type(retcode) is int else "unknown",
                    )
                    return {"state": "rejected", "reason": "platform_rejected"}
                except Exception as exc:
                    logger.warning(
                        "QZone notification failed (%s)",
                        type(exc).__name__,
                    )
                    return {"state": "unknown", "retry_allowed": False}

            outcome = await self.actions.actions.run(
                event,
                event.get_extra("_companion_prepared"),
                "qzone_notice",
                request,
                perform,
                authorize=allowed,
                accounting=self,
            )
            state = outcome.get("state")
            reason = outcome.get("reason")
            if (
                kind != "author"
                and is_group
                and (
                    state == "rejected"
                    or state == "not_submitted"
                    and reason == "platform_send_blocked"
                )
            ):
                continue
            if (
                is_group
                or state in {"acknowledged", "unknown"}
                or state == "not_submitted"
                and reason in {"notice_already_recorded", "notice_result_unknown"}
            ):
                break

    async def close(self):
        self._active = False
        self._closed = True
        self.grants.unregister("qzone.notice", self._policy)
        if self.sources.external_source_policies.get("qzone_notice") is self:
            self.sources.external_source_policies.pop("qzone_notice")
        pending = tuple(self._tasks)
        if pending:
            await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
