"""Content-addressed storage for large inline media references."""

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
from contextlib import suppress
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlparse

from astrbot.core.utils.astrbot_path import get_astrbot_data_path

_OWNED_PREFIX = "owned://"
_INLINE_THRESHOLD = 256 * 1024
_CHUNK_CHARS = 4 * 1024 * 1024
HISTORY_IMAGE_PREFIX = "owned-history-image://"
HISTORY_INLINE_THRESHOLD = 64 * 1024
SOURCE_INLINE_THRESHOLD = 8 * 1024
_HISTORY_IMAGE = re.compile(r"owned-history-image://(png|jpeg|gif|webp)/([0-9a-f]{64})")
_HISTORY_IMAGE_MAX_BYTES = 64 * 1024 * 1024
_LEGACY_MEDIA_NAME = re.compile(r"([0-9a-f]{64})\.media", re.IGNORECASE)
logger = logging.getLogger("astrbot")


class OwnedMediaMissingError(ValueError):
    """Raised only when a valid owned media file is genuinely absent on disk."""


def legacy_owned_media_digest(reference: str) -> str | None:
    """Extract the SHA-256 digest from a legacy absolute companion media path or file URI."""
    if not isinstance(reference, str):
        return None
    raw = reference.strip()
    if not raw:
        return None
    if raw.lower().startswith("file:"):
        parsed = urlparse(raw)
        if parsed.scheme.lower() != "file":
            return None
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        raw_path = unquote(parsed.path or "")
    else:
        raw_path = raw
    normalized = raw_path.replace("\\", "/")
    if not normalized or "\x00" in normalized:
        return None
    parts = [part for part in PurePosixPath(normalized).parts if part not in ("", "/")]
    if any(part == ".." for part in parts) or len(parts) < 4:
        return None
    if [part.lower() for part in parts[-4:-1]] != ["data", "companion", "media"]:
        return None
    match = _LEGACY_MEDIA_NAME.fullmatch(parts[-1])
    if match is None:
        return None
    return match.group(1).lower()


def resolve_legacy_owned_media(
    reference: str, *, root: str | Path | None = None
) -> str | None:
    """Map a legacy companion media file reference to ``owned://<sha256>`` when verified locally."""
    digest = legacy_owned_media_digest(reference)
    if digest is None:
        return None
    base = _media_root(root).resolve()
    target = base / f"{digest}.media"
    try:
        if target.resolve() != target or not target.is_file():
            return None
        checksum = hashlib.sha256()
        with target.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                checksum.update(chunk)
    except OSError:
        return None
    if checksum.hexdigest() != digest:
        return None
    return _OWNED_PREFIX + digest


def _media_root(root: str | Path | None = None) -> Path:
    return (
        Path(root)
        if root is not None
        else Path(get_astrbot_data_path()) / "companion" / "media"
    )


def _inline_payload(reference: str) -> str | None:
    if reference.startswith("base64://"):
        return reference.removeprefix("base64://")
    if not reference.lower().startswith("data:"):
        return None
    header, separator, payload = reference.partition(",")
    if not separator or not header.lower().endswith(";base64"):
        return None
    return payload


def compact_inline_reference(
    reference: str,
    *,
    root: str | Path | None = None,
    threshold: int = _INLINE_THRESHOLD,
) -> str:
    """Move a large inline base64 resource to the owned media directory.

    Args:
        reference: A trusted source or provider media reference.
        root: Optional owned media directory, mainly for isolated tests.
        threshold: Inline payload size below which the original reference is kept.

    Returns:
        The original reference for unsupported or small values, otherwise an
        ``owned://`` digest that resolves to the same complete bytes.
    """
    if not isinstance(reference, str):
        return reference
    payload = _inline_payload(reference)
    if payload is None or len(payload) <= threshold or len(payload) % 4:
        return reference
    destination = _media_root(root)
    temporary = None
    try:
        destination.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".inline-", suffix=".part", dir=destination
        )
        temporary = Path(temporary_name)
        checksum = hashlib.sha256()
        size = 0
        with os.fdopen(descriptor, "wb", buffering=0) as stream:
            for offset in range(0, len(payload), _CHUNK_CHARS):
                encoded = payload[offset : offset + _CHUNK_CHARS]
                if offset + _CHUNK_CHARS < len(payload) and "=" in encoded:
                    return reference
                chunk = base64.b64decode(encoded, validate=True)
                if chunk:
                    if stream.write(chunk) != len(chunk):
                        raise OSError("Owned media write was incomplete")
                    checksum.update(chunk)
                    size += len(chunk)
        if size == 0:
            return reference
        digest = checksum.hexdigest()
        target = destination / f"{digest}.media"
        try:
            os.link(temporary, target)
        except FileExistsError:
            existing_digest = hashlib.sha256()
            with target.open("rb") as existing:
                while chunk := existing.read(1024 * 1024):
                    existing_digest.update(chunk)
            if existing_digest.hexdigest() != digest:
                return reference
        return _OWNED_PREFIX + digest
    except (OSError, ValueError, binascii.Error):
        return reference
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def compact_media_descriptor(
    descriptor: object, *, root: str | Path | None = None
) -> object:
    """Compact one provider image descriptor without changing its public shape."""
    if not isinstance(descriptor, dict):
        return descriptor
    if set(descriptor) != {"b64_json"} or not isinstance(
        descriptor.get("b64_json"), str
    ):
        return descriptor
    compacted = compact_inline_reference(
        "base64://" + descriptor["b64_json"], root=root
    )
    if compacted.startswith(_OWNED_PREFIX):
        return {"owned": compacted.removeprefix(_OWNED_PREFIX)}
    return descriptor


def history_images(rows):
    """Yield image URL objects from serialized conversation messages in order."""
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("content"), list):
            continue
        for part in row["content"]:
            if (
                isinstance(part, dict)
                and part.get("type") == "image_url"
                and isinstance(image := part.get("image_url"), dict)
                and isinstance(image.get("url"), str)
            ):
                yield row, part, image


def compact_history_images(rows, root=None):
    """Replace large source-bound inline images in detached records in place.

    Args:
        rows: Serialized conversation records, separate from the active runner.
        root: Optional existing companion media directory.

    Returns:
        Number of images replaced after complete bytes have been published.
    """
    replaced = 0
    for row, part, image in history_images(rows):
        url = image["url"]
        if not (
            isinstance(row.get("_source_binding"), dict)
            and part.get("source_images")
            and len(url) > HISTORY_INLINE_THRESHOLD
            and url.startswith("data:image/")
        ):
            continue
        end = url.find(",", 0, 32)
        header = url[:end] if end >= 0 else ""
        padding = 2 if url.endswith("==") else int(url.endswith("="))
        if header not in {
            "data:image/png;base64",
            "data:image/jpeg;base64",
            "data:image/gif;base64",
            "data:image/webp;base64",
        } or (len(url) - end - 1) // 4 * 3 - padding > _HISTORY_IMAGE_MAX_BYTES:
            continue
        if padding:
            # Re-encoding must reproduce the old URL, including its final pad bits.
            try:
                ending = base64.b64decode(url[-4:], validate=True)
            except (ValueError, binascii.Error):
                continue
            if base64.b64encode(ending).decode("ascii") != url[-4:]:
                continue
        compacted = compact_inline_reference(
            url, root=root, threshold=HISTORY_INLINE_THRESHOLD
        )
        if compacted.startswith(_OWNED_PREFIX):
            mime = header.removeprefix("data:image/").removesuffix(";base64")
            image["url"] = HISTORY_IMAGE_PREFIX + mime + "/" + compacted[len(_OWNED_PREFIX) :]
            replaced += 1
    return replaced


def history_image_descriptor(reference):
    """Return the encoded MIME subtype and digest of one owned history image."""
    match = _HISTORY_IMAGE.fullmatch(reference)
    if match is None:
        raise ValueError("Invalid owned conversation image reference")
    return match.groups()


def restore_history_image(reference, root=None):
    """Verify an owned image and restore the exact previous inline format."""
    mime, digest = history_image_descriptor(reference)
    base = _media_root(root).resolve()
    path = base / (digest + ".media")
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise OwnedMediaMissingError(
            "Owned conversation image is unavailable"
        ) from exc
    except OSError as exc:
        raise ValueError("Owned conversation image is unavailable") from exc
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISREG(st.st_mode)
        or path.resolve() != path
    ):
        raise ValueError("Owned conversation image is unavailable")
    try:
        with path.open("rb") as file:
            contents = file.read(_HISTORY_IMAGE_MAX_BYTES + 1)
    except FileNotFoundError as exc:
        raise OwnedMediaMissingError(
            "Owned conversation image is unavailable"
        ) from exc
    except OSError as exc:
        raise ValueError("Owned conversation image is unavailable") from exc
    if (
        not contents
        or len(contents) > _HISTORY_IMAGE_MAX_BYTES
        or hashlib.sha256(contents).hexdigest() != digest
    ):
        raise ValueError("Owned conversation image checksum mismatch")
    return "data:image/" + mime + ";base64," + base64.b64encode(contents).decode("ascii")


def restore_history_images(rows, root=None, *, allow_missing: bool = False):
    """Expand detached conversation records for display, export or legacy proof."""
    restored = {}
    for _, _, image in history_images(rows):
        reference = image["url"]
        if reference.startswith(HISTORY_IMAGE_PREFIX):
            if reference not in restored:
                try:
                    restored[reference] = restore_history_image(reference, root)
                except OwnedMediaMissingError:
                    if not allow_missing:
                        raise
                    logger.warning(
                        "Owned history image missing on disk; preserving reference: %s",
                        reference,
                    )
                    restored[reference] = reference
            image["url"] = restored[reference]


def restore_history_json(history, *, root=None, allow_missing: bool = False):
    """Keep the legacy serialized conversation response independent of on-disk storage."""
    if HISTORY_IMAGE_PREFIX not in history:
        return history
    rows = json.loads(history)
    restore_history_images(rows, root, allow_missing=allow_missing)
    return json.dumps(rows, ensure_ascii=False)



