"""QQ-space reads and visual evidence under original AstrBot ownership."""

import asyncio
import base64
import hashlib
import json
import math
from collections.abc import Mapping
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx
import mcp.types
from aiocqhttp.exceptions import Error as OneBotError
from sqlalchemy import select

from astrbot.core import logger
from astrbot.core.agent.message import ImageSourceReference, SourceReference
from astrbot.core.agent.tool_result import HostToolResult
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.db.po import (
    ExternalActionJob,
    ExternalSourceHead,
    ExternalSourceRevision,
)
from astrbot.core.source_images import OwnedImage
from astrbot.core.utils.shared_reads import SharedReads
from astrbot.core.utils.source_image import AnimatedImageInputError

from .feeds import FEED_NAMESPACE, HostQzoneFeeds
from .qzone_content import (
    QzoneEmptyDetailError,
    classify_confirmed_own_post_job,
    classify_qzone_source_heads,
    evaluate_qzone_source_payload,
    normalize_post,
    parse_qzone_account_key,
)
from .qzone_protocol import QzoneAccount, QzoneError, QzoneProtocol
from .selection import post_selection
from .video_upload import QzoneVideoUpload

_COOKIE_RETRY_DELAY_S = 0.4
_COOKIE_FALLBACK_DOMAINS = {
    "user.qzone.qq.com": "qzone.qq.com",
    "qzone.qq.com": "user.qzone.qq.com",
}


def _safe_onebot_retcode(exc):
    """Safely extract OneBot retcode without failing on non-dict ActionFailed.result."""
    try:
        return getattr(exc, "retcode", None)
    except Exception:
        result = getattr(exc, "result", None)
        return result if isinstance(result, (int, str)) else None


def _describe_cookie_keys(raw_cookie) -> str:
    """Return a secret-free summary of present cookie key names for diagnostics."""
    if raw_cookie is None:
        return "<none>"
    if isinstance(raw_cookie, Mapping):
        keys = sorted(str(k) for k in raw_cookie.keys())
        return ",".join(keys[:12]) if keys else "<empty-dict>"
    if isinstance(raw_cookie, str):
        stripped = raw_cookie.strip()
        if not stripped:
            return "<empty>"
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return "<invalid-json>"
            if isinstance(parsed, dict):
                keys = sorted(str(k) for k in parsed.keys())
                return ",".join(keys[:12]) if keys else "<empty-json>"
            return f"<json:{type(parsed).__name__}>"
        keys = []
        for item in stripped.replace("\r", ";").replace("\n", ";").split(";"):
            part = item.strip()
            if "=" in part:
                name = part.partition("=")[0].strip()
                if name:
                    keys.append(name)
        return ",".join(sorted(set(keys))[:12]) if keys else "<no-kv>"
    return f"<{type(raw_cookie).__name__}>"

QZONE_TOOL_DEFINITIONS = (
    {
        "name": "qzone_list_drafts",
        "handler": "list_qzone_drafts",
        "description": "Admin: list pending QZone drafts (number, version, text, image count) before drafting anew.",
        "parameters": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 10}},
            "additionalProperties": False,
        },
    },
    {
        "name": "qzone_get_status",
        "handler": "get_qzone_status",
        "description": "Admin: read local QZone service, bound account, and auto-comment status (no remote check).",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "qzone_view_post",
        "handler": "view_qzone_post",
        "description": "Admin: view QZone posts; omit args in private chat for bot's latest post, or pass selector, fid, or author_id/target_uin (@mention overrides).",
        "parameters": {
            "type": "object",
            "properties": {
                "author_id": {"type": "string", "pattern": "^[1-9][0-9]*$"},
                "post_id": {"type": "string", "minLength": 1},
                "target_uin": {"type": "integer", "minimum": 0},
                "hostuin": {"type": "integer", "minimum": 0},
                "selector": {"type": "string"},
                "fid": {"type": "string"},
                "detail": {"type": "boolean"},
                "appid": {"type": "integer", "enum": [311]},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "qzone_detail_feed",
        "handler": "detail_qzone_post",
        "description": "Admin: read full QZone post text, comments, and images for hostuin and fid.",
        "parameters": {
            "type": "object",
            "properties": {
                "hostuin": {"type": "integer", "minimum": 1},
                "fid": {"type": "string", "minLength": 1},
                "appid": {"type": "integer", "enum": [311]},
            },
            "required": ["hostuin", "fid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "qzone_list_feed",
        "handler": "list_qzone_posts",
        "description": "Admin: list QZone posts via scope='self' (own/local archive), 'active' (friends), or author_id/target_uin with cursor.",
        "parameters": {
            "type": "object",
            "properties": {
                "author_id": {"type": "string", "pattern": "^[1-9][0-9]*$"},
                "offset": {"type": "integer", "minimum": 0},
                "count": {"type": "integer", "minimum": 1, "maximum": 100},
                "target_uin": {"type": "integer", "minimum": 0},
                "hostuin": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1},
                "cursor": {"type": "string"},
                "scope": {
                    "type": "string",
                    "enum": ["auto", "self", "profile", "active"],
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
)


class HostQzoneService:
    """Own account-bound HTTP, source grants and optional configured image calls."""

    def __init__(self, context, *, transport=None):
        self.context = context
        self.sources = context.sources
        self.database = self.sources.database
        self.images = context.companion_images
        if self.images.sources is not self.sources or self.images._closed:
            raise ValueError("QQ-space requires the current original image owner")
        self.visual = getattr(context, "companion_visual", None)
        if (
            self.visual is None
            or self.visual.context is not context
            or self.visual.images is not self.images
            or self.visual._closed
        ):
            raise ValueError("QQ-space requires the current source visual owner")
        self.reads = SharedReads()
        self.client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
            trust_env=False,
        )
        self._policy = self._allowed
        self._active = False
        self.feeds = HostQzoneFeeds(self)

    @property
    def configuration(self):
        """Read the currently host-owned mapping without a parallel config file."""
        config = getattr(self.context, "companion_configuration", None)
        if not isinstance(config, Mapping) or not isinstance(
            config.get("qzone"), Mapping
        ):
            raise ValueError("Original QQ-space configuration is unavailable")
        return config["qzone"]

    async def initialize(self):
        """Claim only this namespace policy; shared visual recovery belongs to host."""
        if self._active:
            return
        if any(
            namespace in self.sources.external_source_policies
            for namespace in ("qzone", FEED_NAMESPACE)
        ):
            raise ValueError("Another QQ-space source owner is active")
        self.configuration
        self._active = True
        self.sources.external_source_policies["qzone"] = self._policy
        self.sources.external_source_policies[FEED_NAMESPACE] = self._policy

    def _allowed(self, event, source, grant):
        """Check current admins/persona/visibility; the source owner checks lineage."""
        if not self._active or not capability_enabled(
            getattr(self.context, "companion_configuration", {}), "qzone"
        ):
            return False
        config = self.configuration
        admins = config.get("admin_uins", [])
        if isinstance(admins, str):
            admins = admins.replace("\n", ",").split(",")
        if not isinstance(admins, (list, tuple)):
            return False
        admins = {str(value).strip() for value in admins}
        configured = event.get_extra("_companion_configured_action")
        automation = getattr(self, "automation", None)
        automatic = (
            configured is not None
            and automation is not None
            and automation.is_current(event)
        )
        review = (
            automation.publication.drafts.management if automation is not None else None
        )
        managed = (
            configured is not None and review is not None and review.is_current(event)
        )
        origin = source.get("payload", {}).get("origin", {})
        return (
            self.sources.external_source_policies.get("qzone") is self._policy
            and getattr(self.context, "companion_images", None) is self.images
            and getattr(self.context, "companion_visual", None) is self.visual
            and not self.images._closed
            and not self.visual._closed
            and event.get_platform_name() == "aiocqhttp"
            and (
                (automatic or managed)
                and grant.get("granted_by") == event.get_self_id()
                or configured is None
                and event.get_sender_id() in admins
                and grant.get("granted_by") in admins
            )
            and grant.get("persona_id") == event.get_extra("_trace_persona_id")
            and not (
                event.get_group_id()
                and (
                    origin.get("visibility") == "private"
                    or any(
                        row.get("visibility") == "private"
                        for row in origin.get("comments", [])
                    )
                )
            )
        )

    async def _authorize(self, event, *, operation=None):
        """Require a current source and the actual configured task's effect scope.

        Args:
            event: Original human input or actual configured task event.
            operation: Optional effect name; source reads leave it unset.

        Returns:
            Whether this actual input can read sources or perform the stated effect.
        """
        current = await self.sources.read(
            event, str(event.message_obj.message_id or "")
        )
        grant = {
            "persona_id": event.get_extra("_trace_persona_id"),
            "granted_by": event.get_sender_id(),
        }
        allowed = (
            current.get("state") == "available"
            and current.get("sender_id") == event.get_sender_id()
            and isinstance(grant["persona_id"], str)
            and bool(grant["persona_id"])
            and self._allowed(event, {}, grant)
        )
        if not allowed or event.get_extra("_companion_configured_action") is None:
            return allowed
        automation = getattr(self, "automation", None)
        review = (
            automation.publication.drafts.management if automation is not None else None
        )
        if review is not None and review.is_current(event):
            return current.get(
                "source_kind"
            ) == "configured_intention" and await review.authorize(
                event, operation=operation
            )
        return (
            current.get("source_kind") == "configured_intention"
            and automation is not None
            and await automation.authorize(event, operation=operation)
        )

    async def read_post(self, event, *, author_id, post_id):
        """Read and inspect one actual post without changing ordinary chat history.

        Args:
            event: Original tool event, retaining account/persona/source authority.
            author_id: Exact external author ID.
            post_id: Exact external post ID.

        Returns:
            Native tool evidence; image pixels are original bytes and any description
            remains explicitly a model interpretation.
        """
        return await self._read(event, author_id, post_id=post_id)

    async def status(self, event):
        """Report the actual original-host account and services to an administrator.

        Args:
            event: Current source-bound administrator, never a configured bot
                intention or a browser principal masquerading as a QQ sender.

        Returns:
            Safe local account/service readiness and actual original Cron state.
            Binding credentials does not verify remote login or video support;
            no feed, model, publish request or daemon recovery is performed.
        """
        identity = (
            self.sources._scope(event),
            self.context.companion.domain(event),
            event.get_sender_id(),
            str(event.message_obj.message_id or ""),
        )
        configuration = json.dumps(dict(self.configuration), sort_keys=True)
        if event.get_extra(
            "_companion_configured_action"
        ) is not None or not await self._authorize(event):
            return {"state": "permission_denied"}
        credentials = "unavailable"
        video_credentials = False
        try:
            account = await self.account(event)
        except (QzoneError, ValueError, OSError, TimeoutError):
            pass
        else:
            credentials = (
                "bound" if account.bot_id == event.get_self_id() else "unavailable"
            )
            if credentials == "bound":
                video_credentials = QzoneVideoUpload(
                    QzoneProtocol(self.client, account), self.images._disk
                ).ready
        automation = getattr(self, "automation", None)
        automatic = {
            "attached": bool(
                automation is not None and automation._active and not automation._closed
            )
        }
        if automatic["attached"]:
            job = await automation.cron.db.get_cron_job(automation.parent_id)
            if (
                job is not None
                and (job.payload or {}).get("_native_handler") == "qzone.comment"
            ):
                automatic.update(enabled=bool(job.enabled), state=job.status)
            reply = await automation.cron.db.get_cron_job(automation.parents["reply"])
            if (
                reply is not None
                and (reply.payload or {}).get("_native_handler") == "qzone.reply"
            ):
                automatic["reply"] = {
                    "enabled": bool(reply.enabled),
                    "state": reply.status,
                }
        from .patrol import read_patrol_receipts

        async with self.database.get_db() as session:
            patrol_receipts = await read_patrol_receipts(session, identity[1])
        allowed = await self._authorize(event)
        if (
            not allowed
            or identity
            != (
                self.sources._scope(event),
                self.context.companion.domain(event),
                event.get_sender_id(),
                str(event.message_obj.message_id or ""),
            )
            or json.dumps(dict(self.configuration), sort_keys=True) != configuration
            or getattr(self, "automation", None) is not automation
        ):
            return {"state": "permission_denied"}
        video_publish = (
            "credentials_bound" if video_credentials else "credentials_unavailable"
        )
        if self.configuration.get("native_video_publish", True) is not True:
            video_publish = "disabled"
        return {
            "state": "available",
            "service": "active",
            "account": {
                "bot_id": event.get_self_id(),
                "credentials": credentials,
                "remote_login": "not_verified",
            },
            "automatic_comments": automatic,
            "patrol_receipts": patrol_receipts,
            "video_publish": video_publish,
        }

    async def list_posts(self, event, *, author_id, offset=0, count=20):
        """Read the explicitly requested complete page, including original photos."""
        return await self._read(
            event, author_id, offset=offset, count=count, allow_archive=True
        )

    @staticmethod
    def publication_time(data):
        """Extract a usable QQ-space Unix publication timestamp."""
        for key in (
            "published_at",
            "publish_time",
            "created_time",
            "created_at",
            "abstime",
        ):
            value = data.get(key)
            if isinstance(value, bool):
                continue
            try:
                timestamp = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(timestamp) and timestamp > 0:
                return int(
                    timestamp / 1000 if timestamp >= 100_000_000_000 else timestamp
                )
        return 0

    async def list_local_own_posts(self, event, limit=10):
        """List the authorized bot account's local published posts across chat scopes."""
        return [
            self._post_summary(post) for post in await self._own_archive(event, limit)
        ]

    @staticmethod
    def _post_summary(post):
        return {
            "post_id": post["origin"]["post_id"],
            "text": post["text"],
            "published_at": post.get("occurred_at") or None,
            "image_count": post.get(
                "archived_image_count",
                sum(asset["kind"] == "image" for asset in post["assets"]),
            ),
        }

    async def _own_archive(self, event, limit=None):
        """Read current observations and confirmed effects for this transport account."""
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("Invalid QQ-space archive limit")
        if not await self._authorize(event):
            return []
        scope = self.sources._scope(event)
        if not scope:
            return []
        account = json.dumps(
            json.loads(scope)[:3], ensure_ascii=False, separators=(",", ":")
        )
        author = str(event.get_self_id())
        account_tuple = parse_qzone_account_key(account)
        if account_tuple is None:
            return []
        self_scope = json.dumps(
            [*account_tuple, "FriendMessage", author],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        is_group = bool(event.get_group_id())
        revision = ExternalSourceRevision
        head = ExternalSourceHead
        job = ExternalActionJob
        async with self.database.get_db() as session:
            # Phase 1: Query head metadata ONLY (no allowed=True inner join, no payload read).
            head_rows = (
                await session.execute(
                    select(
                        head.scope,
                        head.source_id,
                        head.revision,
                        head.allowed,
                        head.fetch_generation,
                    ).where(
                        head.scope.startswith(account[:-1] + ",", autoescape=True),
                        head.namespace == "qzone",
                        head.source_id.startswith(author + "/", autoescape=True),
                    )
                )
            ).all()
            heads_by_pid: dict[str, list[tuple[str, str | None, object, int]]] = {}
            prefix = author + "/"
            for h_scope, h_sid, h_rev, h_allowed, h_gen in head_rows:
                if not isinstance(h_sid, str) or not h_sid.startswith(prefix):
                    continue
                pid = h_sid[len(prefix) :]
                if not pid or "/" in pid:
                    continue
                heads_by_pid.setdefault(pid, []).append(
                    (h_scope, h_rev, h_allowed, h_gen)
                )
            verdicts = classify_qzone_source_heads(
                heads_by_pid,
                account_tuple=account_tuple,
                current_scope=scope,
                self_scope=self_scope,
                allow_other_scopes=not is_group,
            )
            # Phase 2: Batch-fetch revision payloads ONLY for allowed heads with valid revision.
            fetch_triples: list[tuple[str, str, str]] = []
            for pid, verdict in verdicts.items():
                if verdict["status"] == "needs_payload":
                    sid = f"{author}/{pid}"
                    for h_scope, h_rev in verdict["fetch_keys"]:
                        fetch_triples.append((h_scope, sid, h_rev))
            payload_map: dict[tuple[str, str, str], str] = {}
            if fetch_triples:
                from sqlalchemy import tuple_

                for start in range(0, len(fetch_triples), 300):
                    chunk = fetch_triples[start : start + 300]
                    rev_rows = (
                        await session.execute(
                            select(
                                revision.scope,
                                revision.source_id,
                                revision.revision,
                                revision.payload,
                            ).where(
                                revision.namespace == "qzone",
                                tuple_(
                                    revision.scope, revision.source_id, revision.revision
                                ).in_(chunk),
                            )
                        )
                    ).all()
                    for r_scope, r_sid, r_rev, r_payload in rev_rows:
                        payload_map[(r_scope, r_sid, r_rev)] = r_payload
            jobs = (
                await session.execute(
                    select(job.request, job.receipt, job.updated_at)
                    .where(
                        job.account == account,
                        job.namespace == "qzone",
                        job.state == "acknowledged",
                    )
                    .order_by(job.updated_at)
                )
            ).all()
        if not await self._authorize(event):
            return []

        posts, deleted, blocked = {}, set(), set()
        for pid, verdict in verdicts.items():
            status = verdict["status"]
            if status in {"revoked", "missing_revision"}:
                blocked.add(pid)
                continue
            if status != "needs_payload":
                continue
            sid = f"{author}/{pid}"
            saw_ok = False
            saw_block = False
            for h_scope, h_rev in verdict["fetch_keys"]:
                p_status, post = evaluate_qzone_source_payload(
                    payload_map.get((h_scope, sid, h_rev)),
                    source_id=sid,
                    post_id=pid,
                    author_id=author,
                    allow_private=not is_group,
                )
                if p_status == "forwarded_context":
                    continue
                if p_status != "ok" or post is None:
                    saw_block = True
                    continue
                saw_ok = True
                # A post archive carries original post evidence without chat-bound comments.
                post["origin"]["comments"] = []
                post["reposts"] = []
                post["occurred_at"] = post.get("occurred_at") or 0
                existing = posts.get(pid)
                if existing is None or self._archive_rank(post) > self._archive_rank(
                    existing
                ):
                    posts[pid] = post
            if saw_block or not saw_ok:
                posts.pop(pid, None)
                blocked.add(pid)
        for request_json, receipt_json, acknowledged_at in jobs:
            entry = classify_confirmed_own_post_job(
                request_json,
                receipt_json,
                acknowledged_at,
                author_id=author,
                require_author=False,
            )
            if entry is None:
                continue
            post_id = entry["post_id"]
            if entry["operation"] == "delete":
                deleted.add(post_id)
                continue
            if post_id in blocked:
                continue
            text = entry["text"]
            timestamp = entry["occurred_at"]
            time_source = entry["time_source"]
            archived = posts.get(post_id)
            if archived is None:
                archived = normalize_post(
                    {"content": text, "created_time": timestamp},
                    author_id=author,
                    fid=post_id,
                )
                archived["archived_image_count"] = entry["image_count"]
                posts[post_id] = archived
            elif archived["occurred_at"]:
                timestamp = archived["occurred_at"]
                time_source = archived["origin"].get("publication_time_source", "qzone")
            archived["occurred_at"] = timestamp
            archived["origin"].update(
                time_known=bool(timestamp), publication_time_source=time_source
            )

        return sorted(
            (
                post
                for post_id, post in posts.items()
                if post_id not in deleted and post_id not in blocked
            ),
            key=lambda post: (post["occurred_at"], post["origin"]["post_id"]),
            reverse=True,
        )[:limit]

    async def _read_own_archive(
        self,
        event,
        *,
        post_id=None,
        offset=0,
        count=20,
        oldest_in_window=False,
        selection=None,
    ):
        """Grant selected archived posts to the current authorized chat."""
        posts = await self._own_archive(event)
        if post_id is not None:
            posts = [post for post in posts if post["origin"]["post_id"] == post_id]
        else:
            posts = posts[offset : offset + count]
            if oldest_in_window:
                posts = posts[-1:]
        if not posts:
            return None
        if not await self._authorize(event):
            return self._result({"state": "permission_denied"})
        identifiers = []
        for post in posts:
            post["provenance"] = "local_published_archive"
            post["content_completeness"] = "local_archive"
            identity = post["sender_id"] + "/" + post["origin"]["post_id"]
            try:
                await self.sources.observe_external_source(
                    event, "qzone", identity, post
                )
            except ValueError:
                return self._result({"state": "permission_denied"})
            identifiers.append(identity)
        if selection is not None:
            requested = 1 if post_id is not None or oldest_in_window else count
            selection = {
                **selection,
                "requested_count": requested,
                "available_count": len(posts),
                "range_complete": len(posts) == requested,
                "provenance": "local_published_archive",
            }
        return await self._view(
            event,
            identifiers,
            primary_ids=identifiers,
            prepare_media=False,
            selection=selection,
        )

    @staticmethod
    def _archive_rank(post):
        return (
            post["origin"].get("publication_time_source") != "local_acknowledgement"
            and bool(post["occurred_at"]),
            post.get("provenance") != "local_published_archive",
            post.get("content_completeness") == "detail",
        )

    async def read_selection(
        self,
        event,
        *,
        author_id=None,
        post_id=None,
        target_uin=0,
        hostuin=0,
        selector="latest",
        fid="",
        detail=True,
        appid=311,
        prepare_media=True,
        allow_archive=True,
    ):
        """Resolve original natural tool targets before preparing selected media.

        Args:
            event: Actual authorized message and selected persona.
            author_id: Native explicit author account, or None.
            post_id: Native exact post identifier, or None.
            target_uin: Original explicit account argument; zero uses source/default.
            hostuin: Original account alias, checked for conflicts.
            selector: Latest, localized ordinal, range or actual post ID.
            fid: Original exact-ID argument, checked against native post_id.
            detail: Read complete selected post details and comments when true.
            appid: Original application ID; this post consumer supports 311.
            prepare_media: Whether to attach original image pixels or captions.
            allow_archive: Whether own posts may be read from the local archive.

        Returns:
            Only selected source evidence and original images, or an explicit
            empty/denied/unavailable result. No extra main model is called.

        Raises:
            ValueError: Selectors conflict or exceed current configured bounds.
        """
        if not await self._authorize(event):
            return self._result({"state": "permission_denied"})
        if type(detail) is not bool or type(appid) is not int or appid != 311:
            raise ValueError("QQ-space post selection options are invalid")
        if post_id is not None and (
            not isinstance(post_id, str) or not post_id.strip()
        ):
            raise ValueError("An explicit QQ-space post ID cannot be empty")
        candidates = set()
        for value in (author_id, target_uin, hostuin):
            if value in (None, 0, "0", "") and not isinstance(value, bool):
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (str, int))
                or not str(value).isascii()
                or not str(value).isdigit()
                or int(value) <= 0
            ):
                raise ValueError("QQ-space author account is invalid")
            candidates.add(str(int(value)))
        if len(candidates) > 1 or post_id is not None and fid and post_id != fid:
            raise ValueError("Conflicting QQ-space target identities")
        selected = post_selection(
            selector,
            fid=post_id if post_id is not None else fid,
            max_limit=self.configuration.get("max_feed_limit", 100),
        )
        if not candidates:
            source = await self.sources.read(
                event, str(event.message_obj.message_id or "")
            )
            targets = set(source.get("mentions", [])) - {str(event.get_self_id())}
            if len(targets) > 1:
                return self._result({"state": "ambiguous_target"})
            candidates = targets or {str(event.get_self_id())}
        target = next(iter(candidates))
        return await self._read(
            event,
            target,
            post_id=selected.fid or None,
            offset=max(0, selected.start - 1),
            count=max(1, selected.end - selected.start + 1),
            selected_detail=detail,
            prepare_media=prepare_media,
            allow_archive=allow_archive,
            oldest_in_window=selected.oldest_in_window,
            selection={
                "mode": "fid"
                if selected.fid
                else "oldest_in_returned_window"
                if selected.oldest_in_window
                else "range",
                "start": selected.start or None,
                "end": selected.end or None,
            },
        )

    async def account(self, event):
        """Bind current credentials through the existing account's protocol client.

        Args:
            event: Actual host event; consumers independently apply feature policy.

        Returns:
            A credential-private account snapshot shared by reads and effects.

        Raises:
            ValueError: Ownership or configuration changed while binding.
            QzoneError: Credentials are unavailable for this exact bot account.
        """
        if (
            not self._active
            or self.sources.external_source_policies.get("qzone") is not self._policy
        ):
            raise ValueError("QQ-space account owner is unavailable")
        encoded = json.dumps(
            dict(self.configuration), sort_keys=True, separators=(",", ":")
        )
        config = json.loads(encoded)
        key = ("account", (hashlib.sha256(encoded.encode()).hexdigest(), id(event.bot)))

        async def acquire():
            configured_ua = config.get("user_agent", "Mozilla/5.0")
            if (
                isinstance(configured_ua, str)
                and not configured_ua.strip()
                and not any(ord(char) < 32 for char in configured_ua)
            ):
                configured_ua = "Mozilla/5.0"

            cookie = config.get("cookies_str", "")
            if cookie:
                return QzoneAccount.bind(
                    event.get_self_id(),
                    cookie,
                    authenticated=False,
                    timeout=config.get("timeout", 35),
                    user_agent=configured_ua,
                )

            if config.get("auto_bind_cookie") is not True:
                logger.warning(
                    "QQ-space credentials unavailable: cookies_str empty and auto_bind_cookie disabled"
                )
                raise QzoneError("qzone_credentials_unavailable")

            domain = config.get("cookie_domain", "user.qzone.qq.com")
            if domain not in _COOKIE_FALLBACK_DOMAINS:
                raise ValueError("Invalid configured QQ-space cookie domain")
            alt_domain = _COOKIE_FALLBACK_DOMAINS[domain]

            attempts = [(domain, 1), (domain, 2), (alt_domain, 1)]
            last_exc = None
            timeout_count = 0
            for idx, (target_domain, attempt_no) in enumerate(attempts):
                if target_domain != domain and timeout_count >= 2:
                    break
                if idx > 0:
                    await asyncio.sleep(_COOKIE_RETRY_DELAY_S)
                try:
                    data = await asyncio.wait_for(
                        event.bot.call_action(
                            "get_cookies",
                            domain=target_domain,
                            self_id=int(event.get_self_id()),
                        ),
                        timeout=15.0,
                    )
                except TimeoutError as exc:
                    timeout_count += 1
                    last_exc = exc
                    logger.warning(
                        "QQ-space get_cookies timed out (domain=%s, attempt=%d)",
                        target_domain,
                        attempt_no,
                    )
                    continue
                except (OneBotError, OSError) as exc:
                    last_exc = exc
                    logger.warning(
                        "QQ-space get_cookies failed (domain=%s, attempt=%d, error=%s, retcode=%s)",
                        target_domain,
                        attempt_no,
                        type(exc).__name__,
                        _safe_onebot_retcode(exc),
                    )
                    continue

                raw_cookie = data.get("cookies") if isinstance(data, dict) else None
                try:
                    bound = QzoneAccount.bind(
                        event.get_self_id(),
                        raw_cookie,
                        authenticated=True,
                        timeout=config.get("timeout", 35),
                        user_agent=configured_ua,
                    )
                except ValueError as exc:
                    msg = str(exc)
                    if "unverified account" in msg:
                        raise
                    if "Invalid QQ-space request settings" in msg:
                        logger.warning(
                            "QQ-space account bind failed due to request settings (domain=%s, error=%s)",
                            target_domain,
                            msg,
                        )
                        raise QzoneError("qzone_credentials_unavailable") from exc
                    last_exc = exc
                    logger.warning(
                        "QQ-space get_cookies returned unusable credentials (domain=%s, attempt=%d, error=%s, keys=%s)",
                        target_domain,
                        attempt_no,
                        msg,
                        _describe_cookie_keys(raw_cookie),
                    )
                    continue

                if target_domain != domain:
                    logger.info(
                        "QQ-space auto-bind cookie fallback succeeded (primary=%s, fallback=%s)",
                        domain,
                        target_domain,
                    )
                return bound

            raise QzoneError("qzone_credentials_unavailable") from last_exc

        async with self.reads.scope(self.context.companion.domain(event)):
            account = await self.reads.read(
                self.context.companion.domain(event), key, acquire
            )
        if not self._active or encoded != json.dumps(
            dict(self.configuration), sort_keys=True, separators=(",", ":")
        ):
            raise ValueError("QQ-space configuration changed while binding")
        return account

    def invalidate_account(self, event, account):
        """Drop a rejected cached account snapshot so the next call rebinds cookies."""
        if account is None:
            return False
        try:
            domain = self.context.companion.domain(event)
        except (ValueError, TypeError, AttributeError):
            return False
        return self.reads.invalidate(domain, expected=account)

    @staticmethod
    def _extract_msglist(page):
        """Extract a profile message list, treating QZone null pages as empty."""
        if not isinstance(page, dict):
            raise ValueError("QQ-space profile page is invalid")
        if "msglist" in page:
            rows = page["msglist"]
        else:
            nested = page.get("data")
            if nested is None:
                rows = []
            elif isinstance(nested, dict):
                rows = nested.get("msglist", [])
            else:
                raise ValueError("QQ-space profile page is invalid")
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise ValueError("QQ-space profile page is invalid")
        return rows

    async def _read(
        self,
        event,
        author_id,
        *,
        post_id=None,
        offset=0,
        count=20,
        selected_detail=False,
        oldest_in_window=False,
        selection=None,
        prepare_media=True,
        allow_archive=False,
    ):
        """Share account/HTTP reads while granting each actual trigger separately."""
        if not await self._authorize(event):
            return self._result({"state": "permission_denied"})
        own_archive = allow_archive and str(author_id) == str(event.get_self_id())

        async def fallback():
            if own_archive:
                return await self._read_own_archive(
                    event,
                    post_id=post_id,
                    offset=offset,
                    count=count,
                    oldest_in_window=oldest_in_window,
                    selection=selection,
                )
            return None

        domain = self.context.companion.domain(event)
        configuration = json.dumps(
            dict(self.configuration), sort_keys=True, separators=(",", ":")
        )
        config = json.loads(configuration)
        if post_id is None and (
            type(count) is not int
            or not 1 <= count <= config.get("max_feed_limit", 100)
        ):
            raise ValueError("QQ-space page exceeds configured count")
        binding = hashlib.sha256(configuration.encode()).hexdigest(), id(event.bot)

        async def permitted():
            return await self._authorize(event) and configuration == json.dumps(
                dict(self.configuration), sort_keys=True, separators=(",", ":")
            )

        account = None
        try:
            async with self.reads.scope(domain):
                account = await self.account(event)
                key = (
                    "post",
                    binding,
                    str(event.message_obj.message_id),
                    author_id,
                    post_id,
                    offset,
                    count,
                    selected_detail,
                    oldest_in_window,
                )

                async def fetch():
                    protocol = QzoneProtocol(self.client, account)
                    if post_id is not None:
                        value = await protocol.detail(
                            author_id, post_id, authorize_fallback=permitted
                        )
                    else:
                        gathered, seen = [], set()
                        while len(gathered) < count:
                            if not await permitted():
                                raise ValueError("QQ-space page authority changed")
                            requested = min(100, count - len(gathered))
                            page = await protocol.profile(
                                author_id,
                                offset=offset + len(gathered),
                                count=requested,
                            )
                            rows = self._extract_msglist(page)
                            if len(rows) > requested:
                                raise ValueError("QQ-space profile page is invalid")
                            for row in rows:
                                if not isinstance(row, dict):
                                    raise ValueError("QQ-space profile item is invalid")
                                identity = row.get("tid") or row.get("fid")
                                actor = (
                                    row.get("uin") or row.get("hostuin") or author_id
                                )
                                if (
                                    not isinstance(identity, str)
                                    or not identity
                                    or str(actor) != str(author_id)
                                    or identity in seen
                                ):
                                    raise ValueError(
                                        "QQ-space profile page identity is invalid"
                                    )
                                seen.add(identity)
                            gathered.extend(rows)
                            if len(rows) < requested:
                                break
                        value = {"msglist": gathered}
                    if post_id is None and (selected_detail or oldest_in_window):
                        records = self._extract_msglist(value)
                        if oldest_in_window:
                            records = records[-1:]
                        elif selection is not None and len(records) > count:
                            raise ValueError("QQ-space profile exceeds requested range")
                        if selected_detail:
                            details = []
                            for row in records:
                                if not await permitted():
                                    raise ValueError(
                                        "QQ-space selection authority changed"
                                    )
                                # Profile identity was validated before selection;
                                # stale list thumbnails are not detail authority.
                                actual_id = row.get("tid") or row["fid"]
                                complete = await protocol.detail(
                                    author_id, actual_id, authorize_fallback=permitted
                                )
                                body = (
                                    complete["data"]
                                    if isinstance(complete.get("data"), dict)
                                    else complete
                                )
                                normalize_post(body, author_id=author_id, fid=actual_id)
                                details.append(body)
                            records = details
                        value = {"msglist": records}
                    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

                raw = json.loads(await self.reads.read(domain, key, fetch))
            if not await permitted():
                return self._result({"state": "permission_denied"})
            posts = (
                [
                    normalize_post(
                        raw["data"] if isinstance(raw.get("data"), dict) else raw,
                        author_id=author_id,
                        fid=post_id,
                    )
                ]
                if post_id is not None
                else [
                    normalize_post(row, author_id=author_id)
                    for row in self._extract_msglist(raw)
                ]
            )
            if own_archive and any(not post["occurred_at"] for post in posts):
                known = {
                    post["origin"]["post_id"]: post
                    for post in await self._own_archive(event)
                    if post["occurred_at"]
                }
                for post in posts:
                    archived = known.get(post["origin"]["post_id"])
                    if not post["occurred_at"] and archived is not None:
                        post["occurred_at"] = archived["occurred_at"]
                        post["origin"].update(
                            time_known=True,
                            publication_time_source=archived["origin"].get(
                                "publication_time_source", "qzone"
                            ),
                        )
            if selection is not None:
                selection = {
                    **selection,
                    "requested_count": 1
                    if post_id is not None or oldest_in_window
                    else count,
                    "available_count": len(posts),
                    "range_complete": bool(posts)
                    if post_id is not None or oldest_in_window
                    else len(posts) == count,
                }
            if not posts and (archived := await fallback()) is not None:
                return archived
            if selection is not None and not posts:
                return self._result(
                    {"state": "empty", "posts": [], "selection": selection}
                )

            async def publish_sources():
                """Publish this exact event/read once.

                Returns:
                    Immutable JSON with contextual and ordered primary source IDs.
                """
                identifiers, primary_ids = [], []
                for post in posts:
                    post["content_completeness"] = (
                        "detail"
                        if post_id is not None or selected_detail
                        else "profile"
                    )
                    identity = post["sender_id"] + "/" + post["origin"]["post_id"]
                    # A forwarded subset belongs to this parent, not a new original head.
                    for position, original in enumerate(post["reposts"]):
                        actual_original = (
                            original["sender_id"] + "/" + original["origin"]["post_id"]
                        )
                        original["source_id"] = (
                            actual_original
                            + "@quoted:"
                            + hashlib.sha256(
                                json.dumps(
                                    [identity, position, actual_original],
                                    separators=(",", ":"),
                                ).encode()
                            ).hexdigest()[:24]
                        )
                        original["source_kind"] = "qzone_forwarded_context"
                        original["content_completeness"] = "forwarded_context"
                        original["origin"]["observed_via"] = {
                            "namespace": "qzone",
                            "source_id": identity,
                        }
                    parent = await self.sources.observe_external_source(
                        event, "qzone", identity, post
                    )
                    primary_ids.append(identity)
                    identifiers.append(identity)
                    for original in post["reposts"]:
                        quote = {
                            **original,
                            "dependencies": [
                                {
                                    "namespace": "qzone",
                                    "source_id": identity,
                                    "revision": parent["revision"],
                                }
                            ],
                        }
                        await self.sources.observe_external_source(
                            event, "qzone", original["source_id"], quote
                        )
                        identifiers.append(original["source_id"])
                return json.dumps(
                    {
                        "identifiers": list(dict.fromkeys(identifiers)),
                        "primary_ids": primary_ids,
                    },
                    separators=(",", ":"),
                )

            publication_key = (
                "qzone_source_publication",
                key,
                hashlib.sha256(
                    json.dumps(
                        raw, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                    ).encode()
                ).hexdigest(),
            )
            async with self.reads.scope(domain):
                published = json.loads(
                    await self.reads.read(domain, publication_key, publish_sources)
                )
            identifiers, primary_ids = (
                published["identifiers"],
                published["primary_ids"],
            )
            return await self._view(
                event,
                tuple(dict.fromkeys(identifiers)),
                selection=selection,
                prepare_media=prepare_media,
                primary_ids=tuple(primary_ids),
            )
        except QzoneError as error:
            if str(error) == "permission_denied":
                return self._result({"state": "permission_denied"})
            if str(error) == "qzone_authentication_required" and account is not None:
                self.invalidate_account(event, account)
            if (archived := await fallback()) is not None:
                return archived
            return self._result(
                {
                    "state": "unavailable",
                    "reason": str(error),
                    "retry_allowed": False,
                }
            )
        except QzoneEmptyDetailError:
            if (archived := await fallback()) is not None:
                return archived
            return self._result(
                {
                    "state": "unavailable",
                    "reason": "qzone_empty_detail",
                    "retry_allowed": False,
                }
            )
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            if (archived := await fallback()) is not None:
                return archived
            return self._result(
                {
                    "state": "unavailable",
                    "reason": "qzone_source_unavailable",
                    "retry_allowed": False,
                }
            )

    @staticmethod
    def _result(value, images=(), *, content_sources=None, image_resources=None):
        """Use one native MCP tool response for errors, source views and image evidence."""
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(value, ensure_ascii=False, separators=(",", ":")),
                ),
                *images,
            ],
            content_sources=content_sources or {},
            image_resources=image_resources or {},
        )

    async def view_source(self, event, source_id):
        """Reopen an authorized recorded post without repeating its HTTP read."""
        return await self._view(event, [source_id])

    async def _view(
        self,
        event,
        identifiers,
        *,
        selection=None,
        prepare_media=True,
        primary_ids=(),
        consumer_provider=None,
        consumer_guard=None,
    ):
        """Project current post text and ordered pixels or configured descriptions."""

        main, configuration = None, None

        async def permitted():
            """Keep consumer admission current after free media preparation."""
            if not await self._authorize(event) or (
                consumer_guard is not None and not await consumer_guard()
            ):
                return False
            if main is not None:
                if json.dumps(main.provider_config, sort_keys=True) != configuration:
                    return False
                if consumer_provider is None:
                    selected = event.get_extra("selected_provider")
                    current = (
                        self.context.get_provider_by_id(selected)
                        if isinstance(selected, str) and selected
                        else await self.context.get_using_provider_async(
                            umo=event.unified_msg_origin
                        )
                    )
                    if current is not main:
                        return False
            return True

        if not await permitted():
            return self._result({"state": "permission_denied"})
        direct = False
        if prepare_media:
            selected = event.get_extra("selected_provider")
            main = consumer_provider
            if main is None:
                main = (
                    self.context.get_provider_by_id(selected)
                    if isinstance(selected, str) and selected
                    else await self.context.get_using_provider_async(
                        umo=event.unified_msg_origin
                    )
                )
            if main is None:
                return self._result(
                    {"state": "unavailable", "reason": "main_provider_unavailable"}
                )
            configuration = json.dumps(main.provider_config, sort_keys=True)
            modalities = main.provider_config.get("modalities", [])
            direct = not modalities or "image" in modalities
        result, images, content_sources, image_resources = [], [], {}, {}
        text_sources = []
        for identity in identifiers:
            source = await self.sources.read_external_source(event, "qzone", identity)
            if source.get("state") != "available":
                return self._result({"state": "permission_denied"})
            payload = source["payload"]
            image_positions = [
                position
                for position, asset in enumerate(payload["assets"])
                if asset["kind"] == "image"
            ]
            video_positions = [
                position
                for position, asset in enumerate(payload["assets"])
                if asset["kind"] == "video"
            ]
            reference = SourceReference(
                scope=self.sources._scope(event),
                persona_id=event.get_extra("_trace_persona_id"),
                namespace="qzone",
                source_id=identity,
                revision=source["revision"],
            )
            text_sources.append(reference)
            view = {
                "source_id": identity,
                "revision": source["revision"],
                "author_id": payload["sender_id"],
                "display_name": payload["sender_name"],
                **self._post_summary(payload),
                "fid": payload["origin"]["post_id"],
                "publish_time": payload.get("occurred_at") or None,
                "provenance": payload.get("provenance", "live_qzone"),
                "origin": payload["origin"],
                "image_positions": image_positions,
                **(
                    {
                        "video_positions": video_positions,
                        "video_state": "source_reference_only",
                    }
                    if video_positions
                    else {}
                ),
                **(
                    {
                        "content_completeness": payload.get(
                            "content_completeness", "unknown"
                        )
                    }
                    if payload.get("content_completeness") not in {"detail", "profile"}
                    else {}
                ),
                **(
                    {
                        "repost_source_ids": [
                            original.get("source_id")
                            or original["sender_id"]
                            + "/"
                            + original["origin"]["post_id"]
                            for original in payload.get("reposts", [])
                        ]
                    }
                    if payload.get("reposts")
                    else {}
                ),
            }
            if image_positions and prepare_media:
                if direct:
                    animation_timelines = []
                    loaded_positions = []
                    unavailable_positions = []
                    timeout = self.configuration.get("timeout", 35)
                    for position in image_positions:
                        attachment = (
                            event,
                            source["source_id"],
                            source["revision"],
                            position,
                        )
                        try:
                            timeline = None
                            try:
                                frames = (
                                    await self.images.image(
                                        *attachment, namespace="qzone", timeout=timeout
                                    ),
                                )
                            except AnimatedImageInputError:
                                visual = await self.images.visual(
                                    *attachment,
                                    namespace="qzone",
                                    timeout=timeout,
                                    first_image_only=not self.visual._gif_frames_enabled(),
                                )
                                if visual.kind != "animation":
                                    raise
                                timeline = visual.timeline(
                                    position=position, first_input=len(images) + 1
                                )
                                frames = tuple(
                                    OwnedImage(
                                        frame.path,
                                        frame.sha256,
                                        frame.media_type,
                                        frame.width,
                                        frame.height,
                                    )
                                    for frame in visual.frames
                                )
                            decoded_frames = []
                            for image in frames:
                                body, mime, _dimensions = await self.images._disk(
                                    self.images._read, image.path, image.sha256
                                )
                                decoded_frames.append((image, body, mime))
                        except (OSError, ValueError) as error:
                            logger.warning(
                                "QQ-space image evidence unavailable at position %s (%s)",
                                position,
                                type(error).__name__,
                            )
                            unavailable_positions.append(position)
                            continue
                        image_ref = ImageSourceReference(
                            **reference.model_dump(), positions=(position,)
                        )
                        for image, body, mime in decoded_frames:
                            images.append(
                                mcp.types.ImageContent(
                                    type="image",
                                    data=base64.b64encode(body).decode("ascii"),
                                    mimeType=mime,
                                )
                            )
                            content_sources[len(images)] = (image_ref,)
                            image_resources[len(images)] = image
                        if timeline is not None:
                            animation_timelines.append(timeline)
                        loaded_positions.append(position)
                    if loaded_positions and not unavailable_positions:
                        view["visual"] = {
                            "state": "original_pixels",
                            "positions": loaded_positions,
                        }
                    elif loaded_positions:
                        view["visual"] = {
                            "state": "partial_original_pixels",
                            "positions": loaded_positions,
                            "unavailable_positions": unavailable_positions,
                            "unavailable_count": len(unavailable_positions),
                        }
                    else:
                        view["visual"] = {
                            "state": "unavailable",
                            "reason": "source_media_missing",
                            "unavailable_positions": unavailable_positions,
                            "unavailable_count": len(unavailable_positions),
                        }
                    if animation_timelines:
                        view["visual"]["animation_timelines"] = animation_timelines
                else:
                    try:
                        view["visual"] = await self._describe(
                            event, source, authorize=permitted
                        )
                    except (OSError, ValueError) as error:
                        logger.warning(
                            "QQ-space image description source unavailable (%s)",
                            type(error).__name__,
                        )
                        view["visual"] = {
                            "state": "unavailable",
                            "reason": "source_media_missing",
                            "unavailable_positions": image_positions,
                            "unavailable_count": len(image_positions),
                        }
                    if view["visual"].get("state") == "available":
                        text_sources.append(
                            ImageSourceReference(
                                **reference.model_dump(),
                                positions=tuple(image_positions),
                            ),
                        )
            result.append(view)
            current = await self.sources.read_external_source(event, "qzone", identity)
            if (
                current.get("state") != "available"
                or current["revision"] != source["revision"]
                or not await permitted()
            ):
                return self._result({"state": "permission_denied"})
        content_sources[0] = tuple(text_sources)
        return self._result(
            {
                "state": "partial"
                if selection is not None and selection.get("range_complete") is False
                else "available",
                "posts": result,
                "primary_source_ids": list(primary_ids or identifiers),
                **({"selection": selection} if selection is not None else {}),
            },
            images,
            content_sources=content_sources,
            image_resources=image_resources,
        )

    async def _describe(self, event, source, *, authorize=None):
        """Delegate source-bound interpretation to the shared host visual owner."""
        return await self.visual.describe(
            event,
            "qzone",
            source["source_id"],
            source["revision"],
            authorize=authorize
            if authorize is not None
            else lambda: self._authorize(event),
        )

    async def close(self):
        """Drain owned HTTP/visual work and release only this namespace policy."""
        self._active = False
        try:
            await self.reads.close()
        finally:
            for namespace in ("qzone", FEED_NAMESPACE):
                if self.sources.external_source_policies.get(namespace) is self._policy:
                    self.sources.external_source_policies.pop(namespace)
            await self.client.aclose()
