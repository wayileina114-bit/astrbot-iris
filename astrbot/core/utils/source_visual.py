"""Lossless complete animation decoding, separate from charged interpretations."""

import base64
import hashlib
import io
import json
import math
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from astrbot import logger
from astrbot.core.utils.astrbot_path import native_filesystem_path
from astrbot.core.utils.source_image import ImageInputError, inspect_image


@dataclass(frozen=True)
class VisualFrame:
    """One composited full-canvas image and its original animation timing."""

    path: Path = field(repr=False)
    sha256: str
    media_type: str
    width: int
    height: int
    index: int
    start_ms: float | None = None
    duration_ms: float | None = None
    role: str = "frame"
    file_signature: tuple[int, int, int, int] | None = field(
        default=None, repr=False, compare=False
    )


@dataclass(frozen=True)
class PreparedVisual:
    """Complete ordered pixels; unknown timing is never invented."""

    original_path: Path = field(repr=False)
    original_sha256: str
    kind: str
    frames: tuple[VisualFrame, ...]
    loop: int | None = None
    source_format: str | None = None
    first_image_only: bool = False

    def timeline(self, *, position, first_input=1):
        """Describe the exact frame/image mapping without local paths.

        Args:
            position: Original source component position.
            first_input: First one-based image position in the consuming request.

        Returns:
            Source-relative timing and actual image positions, without credentials.
        """
        return {
            "position": position,
            "kind": self.kind,
            "coverage": "first_image_only" if self.first_image_only else "all_frames",
            "loop": self.loop,
            "format": self.source_format,
            "loop_unit": "repeats_after_first"
            if self.source_format == "GIF"
            else "total_plays",
            "frames": [
                {
                    "index": frame.index,
                    "image_input": first_input + offset,
                    "role": frame.role,
                    "start_ms": frame.start_ms,
                    "duration_ms": frame.duration_ms,
                }
                for offset, frame in enumerate(self.frames)
            ],
        }


def is_animated_visual(reference):
    """Inspect existing request bytes without acquiring another resource.

    Args:
        reference: Original native image input, local or inline data.

    Returns:
        Whether existing input pixels represent an animation. Remote URLs remain
        with their existing provider path rather than causing a new HTTP request.
    """
    from astrbot.core.utils.media_utils import file_uri_to_path, is_file_uri

    if reference.startswith(("http://", "https://")):
        return False
    if reference.startswith(("data:", "base64://")):
        start = reference.index(",") + 1 if reference.startswith("data:") else 9
        encoded_length = len(reference) - start
        size = min(4096, encoded_length)
        while True:
            body = base64.b64decode(reference[start : start + size], validate=True)
            if body.startswith(b"\xff\xd8"):
                return False
            if body.startswith(b"\x89PNG\r\n\x1a\n"):
                offset = 8
                while offset + 8 <= len(body):
                    chunk_length = int.from_bytes(body[offset : offset + 4], "big")
                    kind = body[offset + 4 : offset + 8]
                    if kind == b"acTL":
                        return True
                    if kind in {b"IDAT", b"IEND"}:
                        return False
                    offset += chunk_length + 12
                if size < encoded_length:
                    size = min(size * 2, encoded_length)
                    continue
            if body.startswith(b"RIFF") and body[8:12] == b"WEBP" and len(body) >= 21:
                if body[12:16] == b"VP8X":
                    return bool(body[20] & 2)
                if body[12:16] in {b"VP8 ", b"VP8L"}:
                    return False
            original = io.BytesIO(base64.b64decode(reference[start:], validate=True))
            break
    else:
        original = Path(
            file_uri_to_path(reference) if is_file_uri(reference) else reference
        )
    with Image.open(original) as image:
        return bool(getattr(image, "is_animated", False))


FRAME_CACHE_ERRORS = (OSError, SyntaxError, ValueError, KeyError, TypeError, EOFError)


def read_cached_frame(path, digest, *, inspected=None):
    """Read exact pixels and remember the file identity verified by their hash.

    Args:
        path: Cache file produced from the authorized original.
        digest: SHA-256 of the complete stored frame.
        inspected: Optional MIME type and dimensions already validated for this digest.

    Returns:
        Image MIME type, dimensions and the file identity validated in this read.

    Raises:
        ImageInputError: Pixels, checksum or file identity changed.
    """
    before = path.stat()
    body = path.read_bytes()
    after = path.stat()
    signature = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    if (
        signature != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        or hashlib.sha256(body).hexdigest() != digest
    ):
        raise ImageInputError("Complete cached frame integrity changed")
    mime, dimensions = inspected if inspected is not None else inspect_image(body)
    return mime, dimensions, signature


def publish_frame_cache(staged, destination, restore, *, artifact_names=None):
    """Publish a fully prepared media cache, repairing a damaged entry in place.

    Args:
        staged: Owned directory containing complete media and its manifest.
        destination: Content-addressed cache directory for the same original.
        restore: Reader that validates the manifest and every required media file.
        artifact_names: Explicit media filenames. Defaults to all staged PNG frames.
    """
    try:
        staged.rename(destination)
        return
    except OSError:
        if (
            not destination.is_dir()
            or destination.resolve() != destination.parent.resolve() / destination.name
        ):
            raise
    try:
        restore(destination)
    except FRAME_CACHE_ERRORS:
        # Publish the manifest only after the validated media files.
        paths = (
            staged.glob("*.png")
            if artifact_names is None
            else (staged / name for name in artifact_names)
        )
        for path in paths:
            path.replace(destination / path.name)
        (staged / "manifest.json").replace(destination / "manifest.json")


def prepare_visual(path, digest, root, first_image_only=False):
    """Validate the entire animation and publish the selected lossless frames.

    Args:
        path: Complete original file supplied by the host resource owner.
        digest: Its previously verified complete byte identity.
        root: Program-owned media directory, not a model-supplied path.
        first_image_only: Store only the first image after validating every frame.

    Returns:
        Original static pixels or lossless composited animation frames with
        timing, loop count and coverage. An APNG default cover stays distinct.

    Raises:
        ImageInputError: Pixels, timing, original identity or a saved manifest fail
            validation. Partial animations are never returned as complete evidence.
    """
    path, root = Path(path), native_filesystem_path(root)
    suffix = ".frames-first-v1" if first_image_only else ".frames-v1"
    destination = root / (digest + suffix)
    temporary = None

    def restore(directory):
        document = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if (
            not isinstance(document, dict)
            or document.get("version") != 1
            or document.get("original_sha256") != digest
            or document.get("kind") != "animation"
        ):
            raise ImageInputError("Completed visual manifest identity changed")
        frames = []
        for index, row in enumerate(document["frames"]):
            checksum = row["sha256"]
            if (
                not isinstance(checksum, str)
                or len(checksum) != 64
                or any(c not in "0123456789abcdef" for c in checksum)
            ):
                raise ImageInputError("Completed visual frame identity is invalid")
            frame_path = directory / (checksum + ".png")
            mime, dimensions, signature = read_cached_frame(frame_path, checksum)
            if (
                dimensions != {"width": row["width"], "height": row["height"]}
                or row["index"] != index
            ):
                raise ImageInputError("Completed visual frame integrity changed")
            frames.append(
                VisualFrame(
                    frame_path,
                    checksum,
                    mime,
                    row["width"],
                    row["height"],
                    index,
                    row["start_ms"],
                    row["duration_ms"],
                    row["role"],
                    file_signature=signature,
                )
            )
        if not frames or (first_image_only and len(frames) != 1):
            raise ImageInputError("Completed visual sequence has invalid coverage")
        return PreparedVisual(
            path,
            digest,
            "animation",
            tuple(frames),
            document["loop"],
            document["format"],
            first_image_only=first_image_only,
        )

    try:
        if destination.exists():
            try:
                return restore(destination)
            except FRAME_CACHE_ERRORS:
                with path.open("rb") as source:
                    if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                        raise ImageInputError("Original visual bytes changed")
                logger.warning("Rebuilding a damaged animation frame cache")
        with Image.open(path) as original:
            if not getattr(original, "is_animated", False):
                body = path.read_bytes()
                if hashlib.sha256(body).hexdigest() != digest:
                    raise ImageInputError("Original visual bytes changed")
                mime, dimensions = inspect_image(body)
                return PreparedVisual(
                    path,
                    digest,
                    "still",
                    (
                        VisualFrame(
                            path,
                            digest,
                            mime,
                            dimensions["width"],
                            dimensions["height"],
                            0,
                        ),
                    ),
                )
            before = path.stat()
            temporary = Path(tempfile.mkdtemp(prefix=".frames-", dir=root))
            rows, start = [], 0
            cover = bool(original.info.get("default_image", False))
            loop = original.info.get("loop")
            if loop is not None and (type(loop) is not int or loop < 0):
                raise ImageInputError("Animation loop metadata is invalid")
            for index in range(original.n_frames):
                original.seek(index)
                original.load()
                duration = original.info.get("duration")
                role = "cover" if cover and index == 0 else "frame"
                if role == "cover":
                    duration = None
                elif duration is not None and (
                    type(duration) not in {int, float}
                    or not math.isfinite(duration)
                    or duration < 0
                ):
                    raise ImageInputError("Animation timing metadata is invalid")
                if first_image_only and index:
                    continue
                # Pillow seek applies disposal/blending before full-canvas RGBA.
                with original.convert("RGBA") as pixels:
                    pixels.load()
                    frame_path = temporary / "current.png"
                    pixels.save(frame_path, format="PNG")
                    frame_digest = hashlib.sha256(frame_path.read_bytes()).hexdigest()
                    owned = temporary / (frame_digest + ".png")
                    if owned.exists():
                        frame_path.unlink()
                    else:
                        frame_path.rename(owned)
                    rows.append(
                        {
                            "sha256": frame_digest,
                            "width": pixels.width,
                            "height": pixels.height,
                            "index": index,
                            "role": role,
                            "start_ms": None if role == "cover" else start,
                            "duration_ms": duration,
                        }
                    )
                if role != "cover":
                    start = (
                        start + duration
                        if start is not None and duration is not None
                        else None
                    )
            after = path.stat()
            if (before.st_size, before.st_mtime_ns, before.st_ino) != (
                after.st_size,
                after.st_mtime_ns,
                after.st_ino,
            ):
                raise ImageInputError("Original animation changed during decoding")
            (temporary / "manifest.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "original_sha256": digest,
                        "kind": "animation",
                        "format": "APNG"
                        if original.format == "PNG"
                        else original.format,
                        "loop": loop,
                        "frames": rows,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
        publish_frame_cache(temporary, destination, restore)
        return restore(destination)
    except FRAME_CACHE_ERRORS as error:
        raise ImageInputError("Complete temporal visual preparation failed") from error
    finally:
        if temporary is not None and temporary.exists():
            shutil.rmtree(temporary)
