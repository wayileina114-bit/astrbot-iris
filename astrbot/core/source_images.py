"""Complete original resources and validated pixels under one host lifecycle."""

import asyncio
import base64
import copy
import hashlib
import io
import json
import os
import re
import tempfile
import weakref
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit
from uuid import uuid4

import httpx
from aiocqhttp.exceptions import Error as OneBotError
from PIL import Image, ImageOps
from sqlalchemy import delete, select, text

from astrbot import logger
from astrbot.core.agent.message import ImageSourceReference
from astrbot.core.db.po import ExternalSourceMedia, SourceHead, SourceRevision
from astrbot.core.exceptions import SourceAttachmentUnavailable
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.media_utils import file_uri_to_path, is_file_uri
from astrbot.core.utils.public_http import (
    _ensure_public_http_target,
    _is_public_redirect_host,
)
from astrbot.core.utils.shared_reads import SharedReads
from astrbot.core.utils.source_image import ImageIntegrityError, inspect_image
from astrbot.core.utils.source_visual import prepare_visual


class MediaIntegrityError(ValueError):
    """Media bytes are corrupt, tampered with or changed during validation."""


class MediaUnavailableError(ValueError):
    """A retained media cache file is missing or no longer readable."""


class ResourceSizeError(ValueError):
    """A complete transfer or output cannot fit the caller's byte allowance."""


_REDIRECT_STATUSES = frozenset((301, 302, 303, 307, 308))
_SENSITIVE_REDIRECT_HEADERS = frozenset(
    ("cookie", "authorization", "proxy-authorization")
)
DEFAULT_RESOURCE_TIMEOUT_SECONDS = 35
DEFAULT_VIDEO_RESOURCE_TIMEOUT_SECONDS = 120
_DIRECT_MEDIA_HOST_SUFFIXES = (
    "nt.qq.com.cn",
    "nt.qq.com",
    "qq.com.cn",
    "qpic.cn",
    "qlogo.cn",
    "ftn.qq.com",
    "store.qq.com",
    "gtimg.cn",
)


def default_resource_timeout(kind: str) -> float:
    """Align default video downloads with the host video preparation budget."""
    return (
        DEFAULT_VIDEO_RESOURCE_TIMEOUT_SECONDS
        if kind == "video"
        else DEFAULT_RESOURCE_TIMEOUT_SECONDS
    )


def _should_bypass_env_proxy(url: str) -> bool:
    """Bypass ambient system proxies for domestic QQ media CDN hosts."""
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in {"https", "http"}:
        return False
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return False
    return any(
        host == suffix or host.endswith("." + suffix)
        for suffix in _DIRECT_MEDIA_HOST_SUFFIXES
    )


def _same_source_media_key(url: str) -> tuple | None:
    """Build a scope-local deduplication key for immutable remote media URLs."""
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return None
    if host in {"multimedia.nt.qq.com.cn", "multimedia.nt.qq.com"}:
        query = parse_qs(parsed.query, keep_blank_values=False)
        fileid = query.get("fileid", ())
        if len(fileid) == 1 and fileid[0]:
            appid = query.get("appid", ("",))[0]
            spec = query.get("spec", ("",))[0]
            return ("qq_nt", host, parsed.path, appid, fileid[0], spec)
    return ("url", url)


def _resolve_safe_redirect(current_url: str, location) -> str | None:
    if not isinstance(location, str):
        return None
    target = location.strip()
    if not target or "\r" in target or "\n" in target:
        return None
    try:
        resolved = urljoin(current_url, target)
        parsed = urlsplit(resolved)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or not _is_public_redirect_host(parsed.hostname)
    ):
        return None
    return resolved


def _url_origin(url: str) -> tuple[str, str, int | None]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    return scheme, host, port


def _redirect_headers(headers, current_url: str, next_url: str):
    if not headers or _url_origin(current_url) == _url_origin(next_url):
        return headers
    return {
        name: value
        for name, value in headers.items()
        if name.casefold() not in _SENSITIVE_REDIRECT_HEADERS
    }


def _sanitized_reference_host(ref: str) -> str:
    """Return a log-safe source host or source kind without sensitive details."""
    if not isinstance(ref, str) or not ref:
        return "unknown"
    lowered = ref.lower()
    for prefix, kind in (
        ("base64://", "inline"),
        ("data:", "inline"),
        ("owned://", "owned"),
    ):
        if lowered.startswith(prefix):
            return kind
    if lowered.startswith("file:") or "://" not in ref:
        return "local"
    try:
        parsed = urlsplit(ref)
    except ValueError:
        return "opaque"
    if parsed.hostname and parsed.scheme:
        return f"{parsed.scheme.lower()}://{parsed.hostname}"
    return "opaque"


@dataclass(frozen=True)
class OwnedImage:
    """Complete validated original; references and credentials never enter its repr."""

    path: Path = field(repr=False)
    sha256: str
    media_type: str
    width: int
    height: int


@dataclass(frozen=True)
class OwnedResource:
    """Complete original bytes; media understanding requires a separate decoder."""

    path: Path = field(repr=False)
    sha256: str
    size: int
    file_signature: tuple[int, int, int, int] = field(repr=False, compare=False)
    media_type: str = "application/octet-stream"


class SourceImages:
    """Share mechanical image acquisition while rechecking each caller's authority."""

    def __init__(self, sources, *, root=None, transport=None):
        self.sources = sources
        self.database = sources.database
        self.root = (
            Path(root)
            if root is not None
            else Path(get_astrbot_data_path()) / "companion/media"
        )
        self.reads = SharedReads()
        self._video_cache_locks = weakref.WeakValueDictionary()
        self.client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            trust_env=True,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
        )
        self._direct_client = (
            httpx.AsyncClient(
                transport=None,
                follow_redirects=False,
                trust_env=False,
                cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
            )
            if transport is None
            else self.client
        )
        self._closed = False
        self._borrowed_transfers = {}
        self._released_clients = weakref.WeakSet()
        self._temporary_tasks = {}

    def _client_for_url(self, url: str) -> httpx.AsyncClient:
        """Select direct transport for domestic QQ CDNs when no site client is borrowed."""
        if _should_bypass_env_proxy(url):
            return self._direct_client
        return self.client

    async def _platform_local_candidates(
        self, event, source_id, revision, position, *, kind
    ) -> tuple[str, ...]:
        """Return frozen local filesystem candidates recorded with a platform source."""
        resolver = getattr(self.sources, "asset_local_candidates", None)
        if not callable(resolver):
            return ()
        try:
            candidates = await resolver(
                event, source_id, revision, position, kind=kind
            )
        except (ValueError, SourceAttachmentUnavailable):
            return ()
        return tuple(
            item for item in (candidates or ()) if isinstance(item, str) and item
        )

    async def _reuse_same_scope_media(
        self, scope: str, namespace: str, kind: str, reference: str, max_bytes
    ) -> OwnedResource | None:
        """Reuse an already-verified owned file for an identical URL/QQ fileid in the same scope."""
        if namespace != "platform":
            return None
        media_key = _same_source_media_key(reference)
        if media_key is None:
            return None
        async with self.database.get_db() as session:
            if not hasattr(session, "execute"):
                return None
            rows = (
                await session.execute(
                    select(
                        ExternalSourceMedia.position,
                        ExternalSourceMedia.sha256,
                        ExternalSourceMedia.owned_path,
                        SourceRevision.content,
                    )
                    .join(
                        SourceHead,
                        (SourceHead.scope == ExternalSourceMedia.scope)
                        & (SourceHead.source_id == ExternalSourceMedia.source_id)
                        & (SourceHead.revision == ExternalSourceMedia.revision),
                    )
                    .join(
                        SourceRevision,
                        (SourceRevision.scope == ExternalSourceMedia.scope)
                        & (SourceRevision.source_id == ExternalSourceMedia.source_id)
                        & (SourceRevision.revision == ExternalSourceMedia.revision),
                    )
                    .where(
                        ExternalSourceMedia.scope == scope,
                        ExternalSourceMedia.namespace == "platform",
                        SourceHead.allowed.is_(True),
                        SourceHead.conflicted.is_(False),
                    )
                    .order_by(text("external_source_media.rowid DESC"))
                    .limit(128)
                )
            ).all()
        root_resolved = self.root.resolve()
        for position, sha256, owned_path, raw_content in rows:
            try:
                payload = json.loads(raw_content)
            except (TypeError, ValueError):
                continue
            matched = False
            for asset in payload.get("assets") or ():
                if (
                    asset.get("position") == position
                    and str(asset.get("kind", "")).casefold() == kind
                    and _same_source_media_key(asset.get("reference", "")) == media_key
                ):
                    matched = True
                    break
            if not matched:
                continue
            try:
                path = Path(owned_path)
                if not path.resolve().is_relative_to(root_resolved):
                    continue
                return await self._disk(self._resource_info, path, sha256, max_bytes)
            except ResourceSizeError:
                raise
            except (MediaUnavailableError, MediaIntegrityError, OSError, ValueError):
                continue
        return None

    @staticmethod
    async def _disk(operation, *args):
        """Finish owned disk work before releasing resources on any cancellation.

        Args:
            operation: A bounded blocking file operation owned by this service.
            *args: Program-selected arguments, never arbitrary model paths.

        Returns:
            The complete operation result.

        Raises:
            CancelledError: Caller cancelled after its disk operation has settled.
            Exception: Original file or image integrity failure.
        """
        pending = asyncio.create_task(asyncio.to_thread(operation, *args))
        cancelled = False
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                cancelled = True
        result = pending.result()
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def _reference(
        self,
        event,
        namespace,
        source_id,
        revision,
        position,
        *,
        kind="image",
        with_backups=False,
    ):
        """Use current native or registered external-source authority.

        Args:
            event: Actual account/window event, retaining the selected persona.
            namespace: Program-owned source family.
            source_id: Actual original message/post citation.
            revision: Exact admitted immutable source revision.
            position: Original image component position.
            kind: Actual required media kind; no type inferred from URL suffixes.
            with_backups: Return declared equivalents from the same exact source
                revision; no model-selected URL grants are created.

        Returns:
            A private original reference for mechanical acquisition only.

        Raises:
            ValueError: Source access or the requested original cannot be verified.
            SourceAttachmentUnavailable: The authorized source lacks the attachment.
        """
        if namespace == "platform":
            if kind != "image":
                reference = await self.sources.asset_reference(
                    event, source_id, revision, position, kind=kind, root=self.root
                )
            else:
                reference = await self.sources.image_reference(
                    event, source_id, revision, position, root=self.root
                )
            return (reference,) if with_backups else reference
        source = await self.sources.read_external_source(event, namespace, source_id)
        if source.get("state") != "available" or source["revision"] != revision:
            raise ValueError("External image source is unavailable")
        assets = source["payload"].get("assets", [])
        if type(position) is not int or not 0 <= position < len(assets):
            raise SourceAttachmentUnavailable("External image position is unavailable")
        asset = assets[position]
        if (
            str(asset.get("kind", "")).casefold() != kind
            or not isinstance(asset.get("uri"), str)
            or not asset["uri"]
        ):
            raise SourceAttachmentUnavailable(
                "External image attachment is unavailable"
            )
        if namespace in {"parser", "meme", "qzone_draft"} and asset["uri"].startswith(
            "owned://"
        ):
            payload = source["payload"]
            artifact = payload.get("artifact")
            if not isinstance(artifact, Mapping):
                artifact = {}
            job_id, artifact_revision = artifact.get("job_id"), artifact.get("revision")
            digest = asset["uri"].removeprefix("owned://")
            complete_artifact = (
                position == 0
                and isinstance(artifact_revision, str)
                and bool(artifact_revision)
                and bool(re.fullmatch(r"[a-f0-9]{64}", digest))
            )
            retained_key = None
            platform_origin = None
            if namespace == "parser":
                complete_artifact = (
                    complete_artifact
                    and isinstance(job_id, str)
                    and bool(job_id)
                    and kind in {"video", "record"}
                    and payload.get("source_kind") == "parser_assembled_media"
                    and artifact.get("namespace") == "parser_mux"
                    and source_id == job_id + ":assembled:" + artifact_revision
                    and any(
                        ref.get("namespace") == "parser"
                        and ref.get("source_id") == job_id
                        for ref in payload.get("dependencies", [])
                    )
                )
                retained_key = (
                    self.sources._scope(event),
                    "action:parser_mux",
                    job_id,
                    artifact_revision,
                    0,
                )
            elif namespace == "meme":
                complete_artifact = (
                    complete_artifact
                    and isinstance(job_id, str)
                    and bool(job_id)
                    and kind == "image"
                    and payload.get("source_kind") == "configured_meme"
                    and artifact.get("namespace") == "meme"
                    and source_id == job_id
                    and payload.get("sha256") == artifact_revision == digest
                )
                retained_key = (
                    self.sources._scope(event),
                    "action:meme",
                    job_id,
                    artifact_revision,
                    0,
                )
            elif artifact.get("namespace") == "drawing":
                complete_artifact = (
                    complete_artifact
                    and isinstance(job_id, str)
                    and bool(job_id)
                    and kind == "image"
                    and payload.get("source_kind") == "reviewed_draft_image"
                    and asset.get("sha256") == digest
                    and isinstance(artifact.get("scope"), str)
                    and bool(artifact["scope"])
                )
                retained_key = (
                    artifact.get("scope"),
                    "action:drawing",
                    job_id,
                    artifact_revision,
                    0,
                )
            elif artifact.get("namespace") == "life_drawing":
                from astrbot.core.companion.life import LIFE_DOMAIN

                complete_artifact = (
                    complete_artifact
                    and isinstance(job_id, str)
                    and bool(job_id)
                    and kind == "image"
                    and payload.get("source_kind") == "reviewed_draft_image"
                    and asset.get("sha256") == digest
                )
                retained_key = (
                    LIFE_DOMAIN,
                    "action:life-drawing",
                    job_id,
                    artifact_revision,
                    0,
                )
            elif artifact.get("namespace") == "platform":
                platform_source_id = (
                    artifact.get("source_id")
                    if isinstance(artifact.get("source_id"), str)
                    and artifact.get("source_id")
                    else artifact.get("job_id")
                )
                artifact_position = artifact.get("position")
                complete_artifact = (
                    complete_artifact
                    and kind == "image"
                    and payload.get("source_kind") == "reviewed_draft_image"
                    and asset.get("sha256") == digest
                    and isinstance(artifact.get("scope"), str)
                    and bool(artifact["scope"])
                    and isinstance(platform_source_id, str)
                    and bool(platform_source_id)
                    and type(artifact_position) is int
                    and artifact_position >= 0
                )
                retained_key = (
                    artifact.get("scope"),
                    "platform",
                    platform_source_id,
                    artifact_revision,
                    artifact_position,
                )
                platform_origin = (artifact.get("scope"), platform_source_id)
            else:
                complete_artifact = False
            if not complete_artifact:
                raise ValueError("Source has no matching complete owned artifact")
            async with self.database.get_db() as session:
                if platform_origin is not None:
                    origin_head = await session.get(SourceHead, platform_origin)
                    if origin_head is not None and (
                        not origin_head.allowed
                        or origin_head.conflicted
                        or origin_head.revision != artifact_revision
                    ):
                        raise ValueError(
                            "Source has no matching complete owned artifact"
                        )
                retained = await session.get(ExternalSourceMedia, retained_key)
                if (
                    retained is None
                    or retained.sha256 != digest
                    or Path(retained.owned_path).resolve()
                    != (self.root / (digest + ".media")).resolve()
                ):
                    raise ValueError("Source has no matching complete owned artifact")
        if with_backups:
            backups = asset.get("backup_uris", [])
            if not isinstance(backups, (list, tuple)) or any(
                not isinstance(uri, str) or not uri for uri in backups
            ):
                raise ValueError("External resource equivalents are invalid")
            return tuple(dict.fromkeys([asset["uri"], *backups]))
        return asset["uri"]

    def _read(self, path, digest=None):
        """Validate an owned or authenticated-protocol file without changing pixels.

        Args:
            path: Program-owned or authenticated-platform-selected local file.
            digest: Expected owned-content SHA, when reopening a published resource.

        Returns:
            Complete original bytes, MIME type and original dimensions.

        Raises:
            ValueError: Size, source mutation or owned hash validation failed.
            OSError: The original regular file is unavailable.
        """
        path = Path(path)
        try:
            before = path.stat()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise MediaUnavailableError("Original image file is unavailable") from exc
        if not path.is_file() or before.st_size > 64 * 1024 * 1024:
            raise ValueError("Original image file is invalid or exceeds input budget")
        try:
            body = path.read_bytes()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise MediaUnavailableError("Original image file is unavailable") from exc
        try:
            after = path.stat()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise MediaUnavailableError("Original image file is unavailable") from exc
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise MediaIntegrityError("Original image file changed while reading")
        if digest is not None and hashlib.sha256(body).hexdigest() != digest:
            raise MediaIntegrityError("Owned original image integrity changed")
        try:
            media_type, dimensions = inspect_image(body)
        except ImageIntegrityError as exc:
            raise MediaIntegrityError("Owned original image pixels are corrupt") from exc
        return body, media_type, dimensions

    @staticmethod
    def _file_signature(info):
        """Identify a local file and detect replacements or ordinary writes."""
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def _resource_info(self, path, digest=None, max_bytes=None):
        """Validate complete owned/protocol bytes with bounded memory.

        Args:
            path: Owned file or actual authenticated protocol result.
            digest: Expected content hash when reopening retained originals.
            max_bytes: Explicit caller transfer allowance, or None for no image cap.

        Returns:
            Complete byte identity; no claim about decoded image/audio/video content.

        Raises:
            ValueError: The source is not regular, changed during reading or exceeds
                the explicit allowance; retained bytes do not match their identity.
        """
        path = Path(path)
        try:
            before = path.stat()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise MediaUnavailableError("Original resource is unavailable") from exc
        if max_bytes is not None and before.st_size > max_bytes:
            raise ResourceSizeError(
                "Original resource is invalid or exceeds its input allowance"
            )
        if not path.is_file():
            raise ValueError(
                "Original resource is invalid or exceeds its input allowance"
            )
        checksum, size = hashlib.sha256(), 0
        try:
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    checksum.update(chunk)
                    size += len(chunk)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise MediaUnavailableError("Original resource is unavailable") from exc
        try:
            after = path.stat()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise MediaUnavailableError("Original resource is unavailable") from exc
        signature = self._file_signature(after)
        if self._file_signature(before) != signature or size != before.st_size:
            raise MediaIntegrityError("Original resource changed while reading")
        actual = checksum.hexdigest()
        if digest is not None and actual != digest:
            raise MediaIntegrityError("Owned original resource integrity changed")
        return OwnedResource(path, actual, size, signature)

    async def _check_cached_resource(self, scope, resource):
        """Revalidate a changed owned file before returning its cached result.

        Args:
            scope: Current account and window that requested the resource.
            resource: Previously verified file and content digest.

        Returns:
            The original result if its file is unchanged, or a freshly verified result.

        Raises:
            OSError: The cached file can no longer be opened.
            ValueError: The file was replaced with different bytes.
        """
        try:
            info = await self._disk(resource.path.stat)
        except OSError:
            self.reads.invalidate(scope, expected=resource)
            raise
        if self._file_signature(info) != resource.file_signature:
            self.reads.invalidate(scope, expected=resource)
            return await self._disk(self._resource_info, resource.path, resource.sha256)
        return resource

    async def _prune_missing_media(self, identity, sha256, owned_path):
        """Remove one exact stale DB binding whose on-disk media file is missing."""
        scope, namespace, source_id, revision, position = identity
        async with self.database.get_db() as session:
            await session.execute(
                delete(ExternalSourceMedia).where(
                    ExternalSourceMedia.scope == scope,
                    ExternalSourceMedia.namespace == namespace,
                    ExternalSourceMedia.source_id == source_id,
                    ExternalSourceMedia.revision == revision,
                    ExternalSourceMedia.position == position,
                    ExternalSourceMedia.sha256 == sha256,
                    ExternalSourceMedia.owned_path == owned_path,
                )
            )
            await session.commit()

    def _publish(self, temporary, digest, size):
        """Atomically publish a complete streamed file without copying its bytes.

        Args:
            temporary: This producer's closed complete temporary file.
            digest: Content hash calculated during its complete write.
            size: Exact byte count from that write.

        Returns:
            Owned content-addressed original. Equal-content publishers share a file.

        Raises:
            ValueError: Existing owned content or completed temporary size is invalid.
        """
        if temporary.stat().st_size != size:
            raise ValueError("Completed source resource size changed")
        path = self.root / (digest + ".media")
        try:
            os.link(temporary, path)
        except FileExistsError:
            return self._resource_info(path, digest)
        return OwnedResource(path, digest, size, self._file_signature(path.stat()))

    def _copy_resource(self, original, max_bytes):
        """Copy an authenticated protocol file without touching its original.

        Args:
            original: Actual protocol-selected local file, never a model argument.
            max_bytes: Current explicit media allowance, if any.

        Returns:
            Published complete original bytes under this resource owner.

        Raises:
            ValueError: Source mutation or an explicit size allowance prevents copying.
        """
        original = Path(original)
        owned_name = re.fullmatch(r"([a-f0-9]{64})\.media", original.name)
        if owned_name and original.resolve() == self.root.resolve() / original.name:
            return self._resource_info(original, owned_name[1], max_bytes)
        before = original.stat()
        if not original.is_file():
            raise ValueError("Authenticated resource is not a regular file")
        self.root.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".part-", dir=self.root)
        checksum, size = hashlib.sha256(), 0
        try:
            with (
                os.fdopen(descriptor, "wb", buffering=0) as output,
                original.open("rb") as source,
            ):
                while chunk := source.read(1024 * 1024):
                    size += len(chunk)
                    if max_bytes is not None and size > max_bytes:
                        raise ResourceSizeError(
                            "Original resource exceeds its input allowance"
                        )
                    if output.write(chunk) != len(chunk):
                        raise OSError("Original resource write was incomplete")
                    checksum.update(chunk)
            after = original.stat()
            if (before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
            ) or size != before.st_size:
                raise ValueError("Authenticated original changed during copying")
            return self._publish(Path(name), checksum.hexdigest(), size)
        finally:
            Path(name).unlink(missing_ok=True)

    async def resource(
        self,
        event,
        source_id,
        revision,
        position,
        *,
        kind,
        namespace="platform",
        timeout=None,
        max_bytes=None,
        client=None,
        headers=None,
        attempts=2,
        max_redirects=0,
        _temporary=None,
    ):
        """Acquire one complete original with the existing client and source ledger.

        Args:
            event: Actual authenticated account/window receiving the source.
            source_id: Actual original message or registered external source.
            revision: Exact source revision currently authorized to this caller.
            position: Actual original component position.
            kind: Exact required source kind, validated before any transfer.
            namespace: Registered source family; native sources use platform.
            timeout: Total transfer seconds across protocol resolution, streaming
                and retries. Each HTTP phase is capped by the remaining budget.
            max_bytes: Explicit feature allowance. Images retain the existing 64 MiB
                allowance; video/audio do not silently inherit that image limit.
            client: Optional borrowed site-owned HTTP client, including its retained
                proxy route. This resource owner never closes the caller's client.
            headers: Explicit current site headers from trusted Core configuration.
            attempts: Total bounded transfer attempts, shared by one resource job.
            _temporary: Private complete-output name supplied only by the scoped
                temporary_resource context; it never replaces a retained original.

        Returns:
            A complete immutable resource descriptor, without claiming decoded content.

        Raises:
            ValueError: Source access, original identity, transfer or allowance failed.
            RuntimeError: The original lifecycle owner is closed.
        """
        if self._closed:
            raise RuntimeError("Original source resource owner is closed")
        if kind not in {"image", "video", "record", "file"}:
            raise ValueError("Unsupported original source resource kind")
        if timeout is None:
            timeout = default_resource_timeout(kind)
        if max_bytes is None and kind == "image":
            max_bytes = 64 * 1024 * 1024
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise ValueError("Resource allowance must be a positive integer")
        if type(attempts) is not int or attempts < 1:
            raise ValueError("Resource transfer attempts must be a positive integer")
        if type(max_redirects) is not int or max_redirects < 0 or max_redirects > 5:
            raise ValueError("Resource redirect limit must be between 0 and 5")
        equivalents = await self._reference(
            event,
            namespace,
            source_id,
            revision,
            position,
            kind=kind,
            with_backups=True,
        )
        reference = equivalents[0]
        if _temporary is not None and (
            not isinstance(_temporary, Path)
            or _temporary.parent.resolve() != self.root.resolve()
            or not _temporary.name.startswith(".stream-")
            or not reference.startswith(("https://", "http://"))
        ):
            raise ValueError("Temporary stream requires its owned HTTP resource name")
        scope = self.sources._scope(event)
        identity = scope, namespace, source_id, revision, position

        async def acquire():
            owner = asyncio.current_task()
            if client is not None:
                self._borrowed_transfers.setdefault(client, set()).add(owner)
                active_event_registry.register_background_task(event, owner)
            try:
                async with self.database.get_db() as session:
                    retained = await session.get(ExternalSourceMedia, identity)
                    retained_meta = (
                        (retained.sha256, retained.owned_path)
                        if retained is not None
                        else None
                    )
                if retained_meta is not None:
                    retained_sha256, retained_owned_path = retained_meta
                    path = (
                        self.root / f"{retained_sha256}.media"
                        if reference == f"owned://{retained_sha256}"
                        else Path(retained_owned_path)
                    )
                    if not path.resolve().is_relative_to(self.root.resolve()):
                        raise ValueError(
                            "Retained original is outside its resource root"
                        )
                    try:
                        return await self._disk(
                            self._resource_info, path, retained_sha256
                        )
                    except MediaUnavailableError as exc:
                        await self._prune_missing_media(
                            identity, retained_sha256, retained_owned_path
                        )
                        logger.warning(
                            "Retained original media missing on disk; pruned stale "
                            "record namespace=%s host=%s",
                            namespace,
                            _sanitized_reference_host(reference),
                        )
                        if not reference.startswith(("https://", "http://")):
                            # A remote original can be acquired again below. A
                            # local/owned source has no alternate byte source.
                            raise MediaUnavailableError(
                                "Retained original media is unavailable on disk"
                            ) from exc
                        # Continue into the bounded transfer path with the same
                        # source identity and job. Integrity failures never reach
                        # this handler and therefore remain fail-closed.

                async def transfer():
                    transfer_owner = asyncio.current_task()
                    if client is not None:
                        if client in self._released_clients:
                            raise asyncio.CancelledError
                        self._borrowed_transfers.setdefault(client, set()).add(
                            transfer_owner
                        )
                        active_event_registry.register_background_task(
                            event, transfer_owner
                        )
                    try:
                        loop = asyncio.get_running_loop()
                        deadline = loop.time() + timeout
                        url, local = reference, None
                        inline = reference.startswith(("base64://", "data:"))
                        owned = reference.startswith("owned://")
                        if owned:
                            digest = reference.removeprefix("owned://")
                            path = self.root / (digest + ".media")
                            if (
                                namespace
                                not in {
                                    "platform",
                                    "drawing",
                                    "parser",
                                    "meme",
                                    "qzone_draft",
                                    "qzone_life",
                                }
                                or not re.fullmatch(r"[a-f0-9]{64}", digest)
                                or not path.resolve().is_relative_to(
                                    self.root.resolve()
                                )
                            ):
                                raise ValueError(
                                    "Generated source resource is outside its owner"
                                )
                            try:
                                result = await self._disk(
                                    self._resource_info, path, digest, max_bytes
                                )
                            except FileNotFoundError:
                                raise ValueError(
                                    "Owned original resource file is unavailable"
                                ) from None
                        elif inline:
                            value = reference.removeprefix("base64://")
                            if reference.startswith("data:"):
                                header, separator, value = reference.partition(",")
                                if not separator or not header.endswith(";base64"):
                                    raise ValueError(
                                        "Original inline resource is invalid"
                                    )
                            if (
                                max_bytes is not None
                                and len(value) > (max_bytes + 2) // 3 * 4
                            ):
                                raise ValueError(
                                    "Original resource exceeds its input allowance"
                                )
                            content = await self._disk(
                                lambda: base64.b64decode(value, validate=True)
                            )
                            if (
                                not content
                                or max_bytes is not None
                                and len(content) > max_bytes
                            ):
                                raise ValueError(
                                    "Original inline resource is empty or oversized"
                                )
                            self.root.mkdir(parents=True, exist_ok=True)
                            descriptor, name = tempfile.mkstemp(
                                prefix=".part-", dir=self.root
                            )
                            try:
                                with os.fdopen(descriptor, "wb", buffering=0) as output:
                                    if await self._disk(output.write, content) != len(
                                        content
                                    ):
                                        raise OSError(
                                            "Original resource write was incomplete"
                                        )
                                result = await self._disk(
                                    self._publish,
                                    Path(name),
                                    hashlib.sha256(content).hexdigest(),
                                    len(content),
                                )
                            finally:
                                Path(name).unlink(missing_ok=True)
                        elif namespace == "platform" and (
                            is_file_uri(url)
                            or (
                                kind == "file"
                                and not url.startswith(("https://", "http://"))
                            )
                            or (
                                not url.startswith(("https://", "http://"))
                                and Path(url).is_absolute()
                            )
                        ):
                            # The local path is from this exact frozen platform source.
                            local = Path(
                                file_uri_to_path(url) if is_file_uri(url) else url
                            )
                        elif not url.startswith(("https://", "http://")):
                            if namespace == "platform" and _temporary is None:
                                for candidate in await self._platform_local_candidates(
                                    event, source_id, revision, position, kind=kind
                                ):
                                    try:
                                        return await self._disk(
                                            self._copy_resource,
                                            Path(candidate),
                                            max_bytes,
                                        )
                                    except ResourceSizeError:
                                        raise
                                    except (FileNotFoundError, OSError, ValueError):
                                        continue
                            call = getattr(
                                getattr(event, "bot", None), "call_action", None
                            )
                            if (
                                event.get_platform_name() != "aiocqhttp"
                                or not callable(call)
                                or namespace != "platform"
                            ):
                                raise ValueError(
                                    "Opaque media requires its authenticated platform"
                                )
                            if kind not in {"image", "record"}:
                                raise ValueError(
                                    "Opaque media has no configured platform resolver"
                                )
                            try:
                                async with asyncio.timeout_at(deadline):
                                    data = await call(
                                        "get_image"
                                        if kind == "image"
                                        else "get_record",
                                        file=reference,
                                        self_id=int(event.get_self_id()),
                                    )
                            except (OneBotError, TimeoutError):
                                raise ValueError(
                                    "Platform could not resolve the original resource"
                                ) from None
                            if isinstance(data, dict):
                                if data.get("retcode") not in (None, 0):
                                    raise ValueError(
                                        "Platform could not resolve the original resource"
                                    )
                                if isinstance(data.get("data"), dict):
                                    data = data["data"]
                            returned = (
                                data.get("url") or data.get("file")
                                if isinstance(data, dict)
                                else None
                            )
                            if not isinstance(returned, str) or not returned:
                                raise ValueError(
                                    "Platform returned no complete source resource"
                                )
                            if returned.startswith(("https://", "http://")):
                                url = returned
                            else:
                                local = Path(
                                    file_uri_to_path(returned)
                                    if is_file_uri(returned)
                                    else returned
                                )
                        if local is not None:
                            try:
                                result = await self._disk(
                                    self._copy_resource, local, max_bytes
                                )
                            except FileNotFoundError:
                                raise ValueError(
                                    "Original local resource file is unavailable"
                                ) from None
                        elif not (inline or owned):
                            reused_result = None
                            if (
                                namespace == "platform"
                                and _temporary is None
                                and url.startswith(("https://", "http://"))
                            ):
                                for candidate in await self._platform_local_candidates(
                                    event, source_id, revision, position, kind=kind
                                ):
                                    try:
                                        reused_result = await self._disk(
                                            self._copy_resource,
                                            Path(candidate),
                                            max_bytes,
                                        )
                                        break
                                    except ResourceSizeError:
                                        raise
                                    except (FileNotFoundError, OSError, ValueError):
                                        continue
                                if reused_result is None:
                                    reused_result = await self._reuse_same_scope_media(
                                        scope, namespace, kind, url, max_bytes
                                    )
                            if reused_result is not None:
                                return reused_result
                            self.root.mkdir(parents=True, exist_ok=True)

                            class _FallbackEquivalent(Exception):
                                pass

                            rejected_urls = set()
                            fallback_tried = False
                            effective_attempts = (
                                max(attempts, len(equivalents))
                                if url == reference and len(equivalents) > 1
                                else attempts
                            )
                            for attempt in range(effective_attempts):
                                attempt_started = loop.time()
                                target_url = (
                                    equivalents[attempt % len(equivalents)]
                                    if url == reference
                                    else url
                                )
                                fallback_tried = fallback_tried or target_url != reference
                                if target_url in rejected_urls:
                                    raise ValueError(
                                        "Original resource HTTP request was rejected"
                                    )
                                descriptor, name = tempfile.mkstemp(
                                    prefix=".part-", dir=self.root
                                )
                                checksum, size = hashlib.sha256(), 0
                                response_status = None
                                length = None
                                try:
                                    with os.fdopen(
                                        descriptor, "wb", buffering=0
                                    ) as output:
                                        current_url = target_url
                                        current_headers = headers
                                        visited_urls = {current_url}
                                        hops = 0
                                        while True:
                                            remaining = deadline - loop.time()
                                            if remaining <= 0:
                                                raise TimeoutError
                                            request_timeout = httpx.Timeout(
                                                connect=min(remaining, 15.0),
                                                read=min(remaining, 30.0),
                                                write=min(remaining, 30.0),
                                                pool=min(remaining, 15.0),
                                            )
                                            active_client = (
                                                client
                                                or self._client_for_url(current_url)
                                            )
                                            async with asyncio.timeout_at(deadline):
                                                await _ensure_public_http_target(
                                                    current_url, active_client
                                                )
                                            async with (
                                                asyncio.timeout_at(deadline),
                                                active_client.stream(
                                                    "GET",
                                                    current_url,
                                                    timeout=request_timeout,
                                                    headers=current_headers,
                                                ) as response,
                                            ):
                                                response_status = response.status_code
                                                length = response.headers.get(
                                                    "content-length"
                                                )
                                                if (
                                                    max_redirects > 0
                                                    and response.status_code
                                                    in _REDIRECT_STATUSES
                                                    and hops < max_redirects
                                                ):
                                                    resolved = _resolve_safe_redirect(
                                                        current_url,
                                                        response.headers.get("location"),
                                                    )
                                                    if (
                                                        resolved is not None
                                                        and resolved not in visited_urls
                                                    ):
                                                        current_headers = (
                                                            _redirect_headers(
                                                                current_headers,
                                                                current_url,
                                                                resolved,
                                                            )
                                                        )
                                                        current_url = resolved
                                                        visited_urls.add(current_url)
                                                        hops += 1
                                                        continue
                                                if response.status_code != 200:
                                                    rejected_urls.add(target_url)
                                                    next_url = (
                                                        equivalents[
                                                            (attempt + 1)
                                                            % len(equivalents)
                                                        ]
                                                        if url == reference
                                                        and attempt + 1 < effective_attempts
                                                        else None
                                                    )
                                                    if (
                                                        next_url is not None
                                                        and next_url
                                                        not in rejected_urls
                                                    ):
                                                        raise _FallbackEquivalent()
                                                    logger.warning(
                                                        "Original resource HTTP request rejected "
                                                        "host=%s final_host=%s status=%s "
                                                        "redirects=%d attempt=%d/%d fallback_tried=%s",
                                                        _sanitized_reference_host(
                                                            target_url
                                                        ),
                                                        _sanitized_reference_host(
                                                            current_url
                                                        ),
                                                        response_status,
                                                        hops,
                                                        attempt + 1,
                                                        effective_attempts,
                                                        fallback_tried,
                                                    )
                                                    raise ValueError(
                                                        "Original resource HTTP request was rejected"
                                                    )
                                                if (
                                                    max_bytes is not None
                                                    and length is not None
                                                    and length.isascii()
                                                    and length.isdigit()
                                                    and int(length) > max_bytes
                                                    and not response.headers.get(
                                                        "content-encoding"
                                                    )
                                                ):
                                                    raise ResourceSizeError(
                                                        "Original resource exceeds its input allowance"
                                                    )
                                                async for chunk in response.aiter_bytes(
                                                    chunk_size=1024 * 1024
                                                ):
                                                    size += len(chunk)
                                                    if (
                                                        max_bytes is not None
                                                        and size > max_bytes
                                                    ):
                                                        raise ResourceSizeError(
                                                            "Original resource exceeds its input allowance"
                                                        )
                                                    if await self._disk(
                                                        output.write, chunk
                                                    ) != len(chunk):
                                                        raise OSError(
                                                            "Original resource write was incomplete"
                                                        )
                                                    checksum.update(chunk)
                                                if (
                                                    length
                                                    and not response.headers.get(
                                                        "content-encoding"
                                                    )
                                                    and size != int(length)
                                                ):
                                                    raise httpx.RemoteProtocolError(
                                                        "Original resource body is incomplete"
                                                    )
                                                break
                                    if (
                                        await self._reference(
                                            event,
                                            namespace,
                                            source_id,
                                            revision,
                                            position,
                                            kind=kind,
                                        )
                                        != reference
                                    ):
                                        raise ValueError(
                                            "Original resource changed during acquisition"
                                        )
                                    if _temporary is None:
                                        result = await self._disk(
                                            self._publish,
                                            Path(name),
                                            checksum.hexdigest(),
                                            size,
                                        )
                                    else:
                                        completed = await self._disk(Path(name).stat)
                                        if completed.st_size != size:
                                            raise ValueError(
                                                "Complete temporary stream size changed"
                                            )
                                        await self._disk(
                                            os.link, Path(name), _temporary
                                        )
                                        result = OwnedResource(
                                            _temporary,
                                            checksum.hexdigest(),
                                            size,
                                            self._file_signature(completed),
                                        )
                                    break
                                except (
                                    TimeoutError,
                                    httpx.TransportError,
                                    _FallbackEquivalent,
                                ) as exc:
                                    now = loop.time()
                                    remaining = max(0.0, deadline - now)
                                    # HTTPX phase timeouts are TransportErrors and can retry.
                                    expired = isinstance(exc, TimeoutError) or remaining <= 0
                                    retry = not expired and attempt + 1 < effective_attempts
                                    logger.warning(
                                        "Original resource transfer %s host=%s "
                                        "attempt=%d/%d budget=%.3fs elapsed=%.3fs remaining=%.3fs "
                                        "status=%s received_bytes=%d content_length=%s "
                                        "fallback_tried=%s error=%s",
                                        "retrying" if retry else "failed",
                                        _sanitized_reference_host(current_url),
                                        attempt + 1,
                                        effective_attempts,
                                        timeout,
                                        now - attempt_started,
                                        remaining,
                                        response_status,
                                        size,
                                        length if length and length.isascii() and length.isdigit() else None,
                                        fallback_tried,
                                        type(exc).__name__,
                                    )
                                    if retry:
                                        continue
                                    if expired:
                                        raise ValueError(
                                            "Original resource transfer deadline expired"
                                        ) from None
                                    # Preserve the final phase, never the signed URL
                                    # or raw exception from the transport.
                                    if isinstance(exc, httpx.ConnectTimeout):
                                        raise ValueError(
                                            "Original resource connection timed out"
                                        ) from None
                                    if isinstance(exc, httpx.ReadTimeout):
                                        raise ValueError(
                                            "Original resource read timed out"
                                        ) from None
                                    if isinstance(exc, httpx.TimeoutException):
                                        raise ValueError(
                                            "Original resource transfer timed out"
                                        ) from None
                                    raise ValueError(
                                        "Original resource transfer did not complete"
                                    ) from None
                                finally:
                                    Path(name).unlink(missing_ok=True)
                        return result
                    finally:
                        if client is not None:
                            active = self._borrowed_transfers.get(client)
                            if active is not None:
                                active.discard(transfer_owner)
                                if not active:
                                    self._borrowed_transfers.pop(client, None)

                if _temporary is not None:
                    result = await transfer()
                else:
                    transfer_key = (
                        "transfer",
                        scope,
                        namespace,
                        source_id,
                        revision,
                        kind,
                        equivalents,
                        id(client or self._client_for_url(reference)),
                        str(timeout),
                        max_bytes,
                        attempts,
                        max_redirects,
                        tuple(httpx.Headers(headers).multi_items()),
                    )
                    async with self.reads.scope(scope):
                        for transfer_attempt in range(2):
                            result = await self.reads.read(
                                scope, transfer_key, transfer
                            )
                            try:
                                result = await self._check_cached_resource(
                                    scope, result
                                )
                                break
                            except FileNotFoundError:
                                if transfer_attempt:
                                    raise ValueError(
                                        "Original source resource file is unavailable"
                                    ) from None
                if (
                    await self._reference(
                        event, namespace, source_id, revision, position, kind=kind
                    )
                    != reference
                ):
                    raise ValueError("Original resource changed before publication")
                if _temporary is None:
                    async with self.database.get_db() as session:
                        await session.execute(text("BEGIN IMMEDIATE"))
                        if await session.get(ExternalSourceMedia, identity) is None:
                            session.add(
                                ExternalSourceMedia(
                                    scope=scope,
                                    namespace=namespace,
                                    source_id=source_id,
                                    revision=revision,
                                    position=position,
                                    sha256=result.sha256,
                                    media_type=result.media_type,
                                    owned_path=str(result.path),
                                )
                            )
                            await session.commit()
                return result

            finally:
                if client is not None:
                    active = self._borrowed_transfers.get(client)
                    if active is not None:
                        active.discard(owner)
                        if not active:
                            self._borrowed_transfers.pop(client, None)

        if _temporary is not None:
            result = await acquire()
            if max_bytes is not None and result.size > max_bytes:
                raise ResourceSizeError(
                    "Original resource exceeds this consumer's input allowance"
                )
            if (
                self._closed
                or await self._reference(
                    event, namespace, source_id, revision, position, kind=kind
                )
                != reference
            ):
                raise ValueError("Original resource changed before return")
            try:
                return await self._check_cached_resource(scope, result)
            except FileNotFoundError:
                raise ValueError(
                    "Original source resource file is unavailable"
                ) from None
        async with self.reads.scope(scope):
            for attempt in range(2):
                # A producer can stop at its own byte cap. Keep that failure
                # from reaching callers with a different allowance.
                result = await self.reads.read(
                    scope, ("resource", identity, max_bytes, timeout, attempts), acquire
                )
                if max_bytes is not None and result.size > max_bytes:
                    raise ResourceSizeError(
                        "Original resource exceeds this consumer's input allowance"
                    )
                if (
                    self._closed
                    or await self._reference(
                        event, namespace, source_id, revision, position, kind=kind
                    )
                    != reference
                ):
                    raise ValueError("Original resource changed before return")
                try:
                    return await self._check_cached_resource(scope, result)
                except FileNotFoundError:
                    if attempt:
                        raise ValueError(
                            "Original source resource file is unavailable"
                        ) from None

    @asynccontextmanager
    async def temporary_resource(self, event, source_id, revision, position, **options):
        """Keep a complete HTTP intermediate alive only while its consumer owns it.

        Args:
            event: Actual admitted account/window and source authority.
            source_id: Exact original registered stream-plan identity.
            revision: Immutable source revision, rechecked by the normal reader.
            position: Exact original component position.
            **options: Existing resource kind, namespace, client and transfer limits.

        Yields:
            Complete unchanged original stream. A previously retained resource may
            be borrowed, but this scope deletes only its own new temporary name.
            Callers must finish decoding before leaving this scope.

        Raises:
            ValueError: Source, transfer or current resource allowance is invalid.
            CancelledError: Cancellation after owned disk cleanup completes.
        """
        temporary = self.root / (".stream-" + uuid4().hex)
        if self._closed:
            raise RuntimeError("Original source resource owner is closed")
        owner = asyncio.current_task()
        self._temporary_tasks[owner] = self._temporary_tasks.get(owner, 0) + 1
        active_event_registry.register_background_task(event, owner)
        try:
            yield await self.resource(
                event, source_id, revision, position, _temporary=temporary, **options
            )
        finally:
            try:
                await self._disk(lambda: temporary.unlink(missing_ok=True))
            finally:
                self._temporary_tasks[owner] -= 1
                if not self._temporary_tasks[owner]:
                    del self._temporary_tasks[owner]

    def _artifact_scope(self, event, namespace):
        if event is None and namespace == "life-drawing":
            from astrbot.core.companion.life import LIFE_DOMAIN

            return LIFE_DOMAIN
        return self.sources._scope(event)

    async def action_resource(
        self,
        event,
        namespace,
        job_id,
        revision,
        materialize,
        *,
        authorize,
        consume=False,
    ):
        """Retain a generated action artifact under the original resource owner.

        Args:
            event: Actual original account/window and host-selected persona.
            namespace: Program-selected action family, distinct from user sources.
            job_id: Actual durable creation or configuration asset identity, never
                a fabricated platform message ID.
            revision: Exact program-bound creation request fingerprint.
            materialize: Trusted async provider-resource retrieval returning a path.
            authorize: Async current source/persona/action/configuration policy.
            consume: Explicit trusted producer ownership; remove its temporary file
                after the copy settles, never an authenticated platform original.

        Returns:
            Complete unchanged program-owned bytes, reusable across owner rebuilds.

        Raises:
            ValueError: Input, current access or retained file integrity fails.
            RuntimeError: This original lifecycle resource owner is closed.
            Exception: Original resource-only materialization failed, not cached.
        """
        if self._closed:
            raise RuntimeError("Original source resource owner is closed")
        if (
            not all(
                isinstance(value, str) and value
                for value in (namespace, job_id, revision)
            )
            or not callable(materialize)
            or not callable(authorize)
            or type(consume) is not bool
            or not await authorize()
        ):
            raise ValueError("Action resource access is unavailable")
        scope = self._artifact_scope(event, namespace)
        namespace = "action:" + namespace
        identity = scope, namespace, job_id, revision, 0

        async def acquire():
            async with self.database.get_db() as session:
                retained = await session.get(ExternalSourceMedia, identity)
                retained_meta = (
                    (retained.sha256, retained.owned_path)
                    if retained is not None
                    else None
                )
            if retained_meta is not None:
                retained_sha256, retained_owned_path = retained_meta
                path = Path(retained_owned_path)
                if not path.resolve().is_relative_to(self.root.resolve()):
                    raise ValueError("Action resource escaped its owned root")
                try:
                    return await self._disk(
                        self._resource_info, path, retained_sha256
                    )
                except MediaUnavailableError:
                    await self._prune_missing_media(
                        identity, retained_sha256, retained_owned_path
                    )
                    logger.warning(
                        "Retained action resource missing on disk; pruned stale "
                        "record namespace=%s",
                        namespace,
                    )
            if self._closed or not await authorize():
                raise ValueError("Action resource permission changed")
            original = await materialize()
            try:
                try:
                    result = await self._disk(self._copy_resource, original, None)
                except FileNotFoundError:
                    raise ValueError("Action resource file is unavailable") from None
            finally:
                if consume:
                    await self._disk(lambda: Path(original).unlink(missing_ok=True))
            if self._closed or not await authorize():
                raise ValueError("Action resource permission changed")
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                if await session.get(ExternalSourceMedia, identity) is None:
                    session.add(
                        ExternalSourceMedia(
                            scope=scope,
                            namespace=namespace,
                            source_id=job_id,
                            revision=revision,
                            position=0,
                            sha256=result.sha256,
                            media_type=result.media_type,
                            owned_path=str(result.path),
                        )
                    )
                    await session.commit()
            return result

        async with self.reads.scope(scope):
            for attempt in range(2):
                result = await self.reads.read(scope, ("action", identity), acquire)
                if self._closed or not await authorize():
                    raise ValueError("Action resource access is unavailable")
                try:
                    return await self._check_cached_resource(scope, result)
                except FileNotFoundError:
                    if attempt:
                        raise ValueError(
                            "Action resource file is unavailable"
                        ) from None

    async def artifact_image(
        self, event, namespace, identity, revision, source, *, authorize
    ):
        """Validate configuration/creation pixels using the same resource owner.

        Args:
            event: Actual original account/window and selected host persona.
            namespace: Trusted program-selected asset family.
            identity: Actual acknowledged creation or selected configuration asset.
            revision: Exact private creation/configuration identity supplied by Core.
            source: Private descriptor selected by trusted configuration or actual
                creation receipt: one of path, url, or b64_json. Never a tool arg.
            authorize: Fresh async source/configuration/receipt permission check.

        Returns:
            Complete original OwnedImage, retained under the existing media ledger.

        Raises:
            ValueError: Descriptor, authorization, complete transfer or pixels fail.
            Exception: Resource-only retrieval failed without a generation request.
        """
        if (
            not isinstance(source, dict)
            or len(source) != 1
            or next(iter(source)) not in {"path", "url", "b64_json", "owned"}
        ):
            raise ValueError("Program-owned image descriptor is invalid")
        source = copy.deepcopy(source)
        kind, value = next(iter(source.items()))
        if not isinstance(value, str) or not value:
            raise ValueError("Program-owned image descriptor is empty")

        async def materialize():
            if kind == "owned":
                if not re.fullmatch(r"[a-f0-9]{64}", value):
                    raise ValueError("Program-owned media identity is invalid")
                original = self.root / f"{value}.media"
                if not original.resolve().is_relative_to(self.root.resolve()):
                    raise ValueError("Program-owned image escaped its owned root")
                try:
                    await self._disk(self._read, original, value)
                except FileNotFoundError:
                    raise ValueError(
                        "Program-owned image file is unavailable"
                    ) from None
                return original
            if kind == "path":
                original = Path(
                    file_uri_to_path(value) if is_file_uri(value) else value
                )
                try:
                    await self._disk(self._read, original)
                except FileNotFoundError:
                    raise ValueError(
                        "Program-owned image file is unavailable"
                    ) from None
                return original
            if kind == "url" and not value.startswith(("https://", "http://")):
                raise ValueError("Program-owned image URL is invalid")
            self.root.mkdir(parents=True, exist_ok=True)
            descriptor, name = tempfile.mkstemp(prefix=".artifact-", dir=self.root)
            temporary = Path(name)
            try:
                with os.fdopen(descriptor, "wb", buffering=0) as output:
                    if kind == "b64_json":
                        if len(value) > (64 * 1024 * 1024 + 2) // 3 * 4:
                            raise ValueError(
                                "Program-owned image exceeds its allowance"
                            )
                        content = await self._disk(
                            lambda: base64.b64decode(value, validate=True)
                        )
                        if len(content) > 64 * 1024 * 1024:
                            raise ValueError(
                                "Program-owned image exceeds its allowance"
                            )
                        if await self._disk(output.write, content) != len(content):
                            raise OSError("Program-owned image write was incomplete")
                    else:
                        for attempt in range(2):
                            size = 0
                            try:
                                await self._disk(output.seek, 0)
                                await self._disk(output.truncate, 0)
                                artifact_client = self._client_for_url(value)
                                await _ensure_public_http_target(value, artifact_client)
                                async with artifact_client.stream(
                                    "GET", value, timeout=35, follow_redirects=False
                                ) as response:
                                    if response.status_code != 200:
                                        raise ValueError(
                                            "Program-owned image resource was rejected"
                                        )
                                    async for chunk in response.aiter_bytes(
                                        chunk_size=1024 * 1024
                                    ):
                                        size += len(chunk)
                                        if size > 64 * 1024 * 1024:
                                            raise ValueError(
                                                "Program-owned image exceeds its allowance"
                                            )
                                        if await self._disk(output.write, chunk) != len(
                                            chunk
                                        ):
                                            raise OSError(
                                                "Program-owned image write was incomplete"
                                            )
                                    length = response.headers.get("content-length")
                                    if (
                                        length
                                        and not response.headers.get("content-encoding")
                                        and size != int(length)
                                    ):
                                        raise httpx.ReadError(
                                            "Program-owned image transfer was incomplete"
                                        )
                                break
                            except (httpx.TransportError, TimeoutError):
                                if attempt == 1:
                                    raise
                await self._disk(self._read, temporary)
                return temporary
            except BaseException:
                await self._disk(lambda: temporary.unlink(missing_ok=True))
                raise

        resource = await self.action_resource(
            event,
            namespace,
            identity,
            revision,
            materialize,
            authorize=authorize,
            consume=kind not in {"path", "owned"},
        )
        if kind == "owned" and resource.sha256 != value:
            raise ValueError("Program-owned image identity changed")
        scope = self._artifact_scope(event, namespace)

        async def validate():
            _body, media_type, dimensions = await self._disk(
                self._read, resource.path, resource.sha256
            )
            return OwnedImage(
                resource.path,
                resource.sha256,
                media_type,
                dimensions["width"],
                dimensions["height"],
            )

        try:
            async with self.reads.scope(scope):
                image = await self.reads.read(
                    scope, ("pixels", resource.sha256), validate
                )
        except FileNotFoundError:
            self.reads.invalidate(scope, expected=resource)
            raise ValueError("Program-owned image file is unavailable") from None
        if self._closed or not await authorize():
            raise ValueError("Program-owned image access is unavailable")
        return image

    async def image(
        self,
        event,
        source_id,
        revision,
        position,
        *,
        namespace="platform",
        timeout=35,
        client=None,
        headers=None,
        attempts=2,
        max_redirects=0,
    ):
        """Validate full static pixels from the same complete original resource.

        Args:
            event: Actual current account/window event.
            source_id: Exact native or registered external source identity.
            revision: Exact source revision currently readable by this caller.
            position: Actual image component position.
            namespace: Current authorized source family.
            timeout: Existing consumer network timeout.
            client: Optional borrowed site transport with its retained proxy route.
            headers: Explicit trusted site headers, not model-supplied credentials.
            attempts: Total bounded transfer attempt allowance for this resource.

        Returns:
            Validated immutable full-resolution image without another transfer/copy.

        Raises:
            ValueError: Original source or static pixel evidence is unavailable.
        """
        resource = await self.resource(
            event,
            source_id,
            revision,
            position,
            kind="image",
            namespace=namespace,
            timeout=timeout,
            **(
                {
                    "client": client,
                    "headers": headers,
                    "attempts": attempts,
                    "max_redirects": max_redirects,
                }
                if client is not None
                or headers is not None
                or attempts != 2
                or max_redirects
                else {}
            ),
        )
        scope = self.sources._scope(event)

        async def validate():
            _body, media_type, dimensions = await self._disk(
                self._read, resource.path, resource.sha256
            )
            return OwnedImage(
                resource.path,
                resource.sha256,
                media_type,
                dimensions["width"],
                dimensions["height"],
            )

        try:
            async with self.reads.scope(scope):
                result = await self.reads.read(
                    scope, ("pixels", resource.sha256), validate
                )
        except FileNotFoundError:
            self.reads.invalidate(scope, expected=resource)
            raise ValueError("Original image file is unavailable") from None
        except ImageIntegrityError:
            # Retain original bytes and every other source binding. A later
            # explicit read can acquire corrected bytes without replaying a model.
            async with self.database.get_db() as session:
                await session.execute(
                    delete(ExternalSourceMedia).where(
                        ExternalSourceMedia.scope == scope,
                        ExternalSourceMedia.namespace == namespace,
                        ExternalSourceMedia.source_id == source_id,
                        ExternalSourceMedia.revision == revision,
                        ExternalSourceMedia.position == position,
                        ExternalSourceMedia.sha256 == resource.sha256,
                        ExternalSourceMedia.owned_path == str(resource.path),
                    )
                )
                await session.commit()
            self.reads.invalidate(scope, expected=resource)
            raise
        if self._closed:
            raise RuntimeError("Original source image owner is closed")
        await self._reference(event, namespace, source_id, revision, position)
        return result

    async def audio(
        self,
        event,
        source_id,
        revision,
        position,
        *,
        kind,
        namespace="platform",
        timeout=None,
        native_formats=(),
    ):
        """Prepare complete audio through the same original resource lifecycle.

        Args:
            event: Actual currently authorized account/window event.
            source_id: Actual record/video message or registered external source.
            revision: Exact source revision.
            position: Actual attachment component position.
            kind: Record or video; never inferred from a supplied URL/path.
            namespace: Registered source family.
            timeout: Existing transfer timeout.
            native_formats: Actual original ASR adapter's explicit format support.

        Returns:
            Complete full-rate/channel WAV and original timing, or no audio for a
            silent video. This operation does not run a speech model.

        Raises:
            ValueError: Current source or complete local decoding is unavailable.
        """
        from astrbot.core.utils.source_audio import prepare_audio

        if kind not in {"record", "video"}:
            raise ValueError("Audio representation requires a record/video source")
        if timeout is None:
            timeout = default_resource_timeout(kind)
        resource = await self.resource(
            event,
            source_id,
            revision,
            position,
            kind=kind,
            namespace=namespace,
            timeout=timeout,
        )
        scope = self.sources._scope(event)
        identity = ("audio-v1", resource.sha256, kind, tuple(sorted(native_formats)))

        async def prepare():
            return await prepare_audio(
                resource,
                self.root,
                kind=kind,
                metadata=lambda: self.probe(
                    event,
                    source_id,
                    revision,
                    position,
                    kind=kind,
                    namespace=namespace,
                    timeout=timeout,
                ),
                disk=self._disk,
                native_formats=native_formats,
            )

        async with self.reads.scope(scope):
            for attempt in range(2):
                result = await self.reads.read(scope, identity, prepare)
                try:
                    if result is not None:
                        await self._check_cached_resource(scope, result)
                    break
                except (OSError, ValueError):
                    if attempt:
                        raise
        if self._closed:
            raise RuntimeError("Original audio resource owner is closed")
        await self._reference(
            event, namespace, source_id, revision, position, kind=kind
        )
        return result

    async def _read_frame_cache(self, scope, key, prepare):
        """Recover stale in-memory frame references through the shared producer.

        Args:
            scope: Current authorized original-source scope.
            key: Exact mechanical frame selection.
            prepare: Existing decoder and verified on-disk cache reader.

        Returns:
            Prepared frames with the original timing and original content identity.

        Raises:
            ValueError: Rebuilt frame files could not be verified.
        """

        def unchanged(visual):
            try:
                return all(
                    self._file_signature(path.stat()) == signature
                    for path, signature in {
                        frame.path: frame.file_signature for frame in visual.frames
                    }.items()
                )
            except OSError:
                return False

        async with self.reads.scope(scope):
            for _ in range(2):
                result = await self.reads.read(scope, key, prepare)
                if result.kind == "still" or await self._disk(unchanged, result):
                    return result
                self.reads.invalidate(scope, key, expected=result)
        raise ValueError("Prepared frame files changed during read")

    async def video_frames(
        self,
        event,
        source_id,
        revision,
        position,
        *,
        start_ms=0,
        end_ms=None,
        sample_count=None,
        namespace="platform",
        timeout=None,
        max_bytes=256 * 1024 * 1024,
    ):
        """Read exact complete video frames under the existing resource lifecycle.

        Args:
            event: Actual host event/persona currently authorized for this source.
            source_id: Exact admitted video message or registered external source.
            revision: Exact source revision.
            position: Actual video component position.
            start_ms: Inclusive presentation time relative to the first frame.
            end_ms: Exclusive presentation time, or None through the source end.
            sample_count: Explicit overview size; None preserves every interval frame.
            namespace: Actual registered source family.
            timeout: Existing complete-transfer timeout.
            max_bytes: Independent complete-video transfer allowance.

        Returns:
            Full-resolution immutable video evidence with actual timing and coverage.

        Raises:
            ValueError: Source, interval, frame decode or current access is invalid.
        """
        from astrbot.core.utils.source_video import prepare_video, video_index

        if timeout is None:
            timeout = DEFAULT_VIDEO_RESOURCE_TIMEOUT_SECONDS

        resource = await self.resource(
            event,
            source_id,
            revision,
            position,
            kind="video",
            namespace=namespace,
            timeout=timeout,
            max_bytes=max_bytes,
        )
        scope = self.sources._scope(event)

        index_key = ("video-index-v1", resource.sha256)

        async def prepare_index():
            # Different windows share this on-disk index, even across source scopes.
            lock = self._video_cache_locks.setdefault(index_key, asyncio.Lock())
            async with lock:
                return await video_index(
                    resource,
                    self.root,
                    metadata=lambda: self.probe(
                        event,
                        source_id,
                        revision,
                        position,
                        kind="video",
                        namespace=namespace,
                        timeout=timeout,
                    ),
                    disk=self._disk,
                )

        async def index():
            async with self.reads.scope(scope):
                return await self.reads.read(scope, index_key, prepare_index)

        key = ("video-window-v1", resource.sha256, start_ms, end_ms, sample_count)

        async def prepare():
            # Each scope retains its own producer and permission checks. Only
            # serialize creation of the shared, content-addressed frame files.
            lock = self._video_cache_locks.setdefault(key, asyncio.Lock())
            async with lock:
                return await prepare_video(
                    resource,
                    self.root,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    sample_count=sample_count,
                    index=index,
                    disk=self._disk,
                )

        result = await self._read_frame_cache(scope, key, prepare)
        if self._closed:
            raise RuntimeError("Original video resource owner is closed")
        await self._reference(
            event, namespace, source_id, revision, position, kind="video"
        )
        return result

    async def probe(
        self,
        event,
        source_id,
        revision,
        position,
        *,
        kind,
        namespace="platform",
        timeout=None,
    ):
        """Share mechanical audio/video metadata while rechecking source authority.

        Args:
            event: Actual host event/persona authorized to read the source.
            source_id: Exact admitted message or registered external source.
            revision: Exact current readable source revision.
            position: Actual original component position.
            kind: Actual video or record source, never inferred from file suffixes.
            namespace: Registered source family.
            timeout: Existing transfer timeout, independent of local decoder limits.

        Returns:
            An independent metadata snapshot, never a claim of visual/audio content.

        Raises:
            ValueError: Resource, actual media type or current authority is invalid.
        """
        from astrbot.core.utils.source_media_probe import probe_media

        if kind not in {"video", "record"}:
            raise ValueError("Media metadata requires an audio/video source")
        if timeout is None:
            timeout = default_resource_timeout(kind)
        resource = await self.resource(
            event,
            source_id,
            revision,
            position,
            kind=kind,
            namespace=namespace,
            timeout=timeout,
        )
        scope = self.sources._scope(event)
        async with self.reads.scope(scope):
            result = await self.reads.read(
                scope,
                ("probe-v1", resource.sha256, kind),
                lambda: probe_media(resource.path, kind=kind),
            )
        if self._closed:
            raise RuntimeError("Original resource probe owner is closed")
        await self._reference(
            event, namespace, source_id, revision, position, kind=kind
        )
        return copy.deepcopy(result)

    async def visual(
        self,
        event,
        source_id,
        revision,
        position,
        *,
        namespace="platform",
        timeout=35,
        first_image_only=False,
    ):
        """Prepare complete static or selected temporal pixels from the same original.

        Args:
            event: Actual authorized host event/persona.
            source_id: Exact admitted message or external source.
            revision: Exact source revision currently authorized.
            position: Actual image component position.
            namespace: Registered source family.
            timeout: Existing consumer transfer timeout.
            first_image_only: Select only the first image from a validated animation.

        Returns:
            Verified static pixels or lossless timed animation frames with coverage.

        Raises:
            ValueError: Source, complete pixels or original ownership is unavailable.
        """
        resource = await self.resource(
            event,
            source_id,
            revision,
            position,
            kind="image",
            namespace=namespace,
            timeout=timeout,
        )
        scope = self.sources._scope(event)
        result = await self._read_frame_cache(
            scope,
            ("visual-v1", resource.sha256, first_image_only),
            lambda: self._disk(
                prepare_visual,
                resource.path,
                resource.sha256,
                self.root,
                first_image_only,
            ),
        )
        if self._closed:
            raise RuntimeError("Original source visual owner is closed")
        await self._reference(event, namespace, source_id, revision, position)
        return result

    async def release_client(self, client):
        """Drain only resource producers borrowing a closing site's transport.

        Args:
            client: Exact service-owned client being retired. This method never
                closes the client, another service's transport or shared resources.

        Raises:
            CancelledError: The caller was cancelled, after all selected producers
                have closed their responses and temporary files.
        """
        self._released_clients.add(client)
        tasks = tuple(self._borrowed_transfers.get(client, ()))
        for task in tasks:
            task.cancel()
        settled = asyncio.gather(*tasks, return_exceptions=True)
        cancelled = False
        while not settled.done():
            try:
                await asyncio.shield(settled)
            except asyncio.CancelledError:
                cancelled = True
        settled.result()
        if cancelled:
            raise asyncio.CancelledError

    async def close(self):
        """Drain image/network/disk owners before closing only the owned HTTP client."""
        self._closed = True
        cancelled = False
        try:
            tasks = tuple(
                task
                for task in self._temporary_tasks
                if task is not asyncio.current_task()
            )
            for task in tasks:
                task.cancel()
            pending = asyncio.gather(*tasks, return_exceptions=True)
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    cancelled = True
            pending.result()
            await self.reads.close()
        finally:
            try:
                await self.client.aclose()
            finally:
                if self._direct_client is not self.client:
                    await self._direct_client.aclose()
        if cancelled:
            raise asyncio.CancelledError

    async def prepare_component(
        self, event, component, source_id, position, *, revision=None
    ):
        """Materialize an actual message image through its current source authority.

        Args:
            event: The incoming event selecting the account, window, and persona.
            component: The actual message or quoted image component.
            source_id: Platform ID of the source containing the component.
            position: Component position in that source.
            revision: Exact revision already selected by a trusted collector.

        Returns:
            The owned original path and exact source revision.

        Raises:
            ValueError: The current source or its exact image is unavailable.
        """
        if self._closed:
            raise ValueError("Current image owner is unavailable")
        source = await self.sources.read(event, source_id, revision=revision)
        if source.get("state") != "available":
            raise ValueError("Current image source is unavailable")
        revision = source["revision"]
        visual = await self.visual(event, source_id, revision, position)
        path = str(visual.original_path)
        component.file = component.path = component.url = path
        binding = (path, source_id, revision, position)
        bindings = event.get_extra("_source_image_bindings") or ()
        if binding not in bindings:
            event.set_extra("_source_image_bindings", (*bindings, binding))
        event.set_extra("_source_image_owner", self)
        if visual.kind == "animation":
            paths = event.get_extra("_source_temporal_paths") or ()
            if path not in paths:
                event.set_extra("_source_temporal_paths", (*paths, path))
        event.untrack_temporary_local_file(path)
        return path, revision

    def request_references(self, event, image_refs, prepared_sources):
        """Map admitted request pixels to immutable native source identities.

        Args:
            event: Actual event carrying this image owner's preprocessing bindings.
            image_refs: Selected current request paths, in their original order.
            prepared_sources: Actual request-local original/prepared path aliases.

        Returns:
            References keyed by matched request path. These identities are not
            access grants; each reader/writer must recheck current source access.

        Raises:
            ValueError: Preprocessing belongs to a replaced or closed image owner.
        """
        bindings = event.get_extra("_source_image_bindings") or ()
        persona = event.get_extra("_trace_persona_id")
        if not bindings or not isinstance(persona, str) or not persona:
            return {}
        if self._closed or event.get_extra("_source_image_owner") is not self:
            raise ValueError("Prepared image owner changed")
        scope = self.sources._scope(event)
        result = {}
        for path in dict.fromkeys(image_refs):
            grouped = {}
            for original, source_id, revision, position in bindings:
                if original == path or prepared_sources.get(original) == path:
                    grouped.setdefault((source_id, revision), set()).add(position)
            if grouped:
                result[path] = tuple(
                    ImageSourceReference(
                        scope=scope,
                        persona_id=persona,
                        namespace="platform",
                        source_id=source_id,
                        revision=revision,
                        positions=tuple(sorted(positions)),
                    )
                    for (source_id, revision), positions in sorted(grouped.items())
                )
        return result

    def store_life_preview_image(
        self, image_input: str, *, max_side: int = 960, quality: int = 85
    ) -> dict[str, str] | None:
        """Validate and persist a static life preview image as a deduplicated JPEG.

        Args:
            image_input: Static image Data URL (png, jpeg, webp, or gif).
            max_side: Maximum output edge length in pixels.
            quality: JPEG encoding quality (1-95).

        Returns:
            Metadata containing path, sha256, and media_type, or None on failure.
        """
        max_raw_bytes = 6 * 1024 * 1024
        try:
            if self._closed:
                logger.debug("Life preview image skipped: source image owner closed")
                return None
            if (
                not isinstance(image_input, str)
                or type(max_side) is not int
                or max_side <= 0
                or type(quality) is not int
                or not 1 <= quality <= 95
            ):
                logger.debug("Life preview image skipped: invalid arguments")
                return None
            match = re.fullmatch(
                r"data:image/(png|jpeg|webp|gif);base64,([A-Za-z0-9+/=]+)",
                image_input,
            )
            if match is None:
                logger.debug("Life preview image skipped: unsupported data URL")
                return None
            encoded_data = match.group(2)
            if len(encoded_data) > (max_raw_bytes + 2) // 3 * 4:
                logger.debug("Life preview image skipped: encoded payload too large")
                return None
            raw = base64.b64decode(encoded_data, validate=True)
            if not raw or len(raw) > max_raw_bytes:
                logger.debug("Life preview image skipped: decoded size out of bounds")
                return None
            inspect_image(raw)
            with Image.open(io.BytesIO(raw)) as source:
                source.load()
                transposed = ImageOps.exif_transpose(source)
                try:
                    has_alpha = (
                        transposed.mode in {"RGBA", "LA", "PA"}
                        or (
                            transposed.mode == "P"
                            and "transparency" in transposed.info
                        )
                        or "transparency" in transposed.info
                    )
                    if has_alpha:
                        rgba = transposed.convert("RGBA")
                        try:
                            rgb = Image.new("RGB", rgba.size, (255, 255, 255))
                            rgb.paste(rgba, mask=rgba.getchannel("A"))
                        finally:
                            rgba.close()
                    else:
                        rgb = transposed.convert("RGB")
                finally:
                    if transposed is not source:
                        transposed.close()
                try:
                    rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                    output = io.BytesIO()
                    rgb.save(output, format="JPEG", quality=quality)
                    encoded = output.getvalue()
                finally:
                    rgb.close()
            digest = hashlib.sha256(encoded).hexdigest()
            self.root.mkdir(parents=True, exist_ok=True)
            target = self.root / f"{digest}.media"
            if target.exists():
                try:
                    self._read(target, digest)
                    return {
                        "path": str(target),
                        "sha256": digest,
                        "media_type": "image/jpeg",
                    }
                except (OSError, ValueError, ImageIntegrityError) as exc:
                    logger.debug(
                        "Life preview image existing target invalid (%s)",
                        type(exc).__name__,
                    )
                    return None
            descriptor, name = tempfile.mkstemp(prefix=".preview-", dir=self.root)
            temporary = Path(name)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(encoded)
                    stream.flush()
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    pass
            finally:
                temporary.unlink(missing_ok=True)
            self._read(target, digest)
            return {
                "path": str(target),
                "sha256": digest,
                "media_type": "image/jpeg",
            }
        except Exception as exc:
            logger.debug("Life preview image skipped (%s)", type(exc).__name__)
            return None
