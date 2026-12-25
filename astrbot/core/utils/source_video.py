"""Exact local video frames and explicitly sampled overviews, never guessed motion."""

import hashlib
import json
import math
import shutil
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from astrbot import logger
from astrbot.core.utils import source_media_probe
from astrbot.core.utils.astrbot_path import native_filesystem_path
from astrbot.core.utils.source_image import inspect_image
from astrbot.core.utils.source_visual import (
    FRAME_CACHE_ERRORS,
    VisualFrame,
    publish_frame_cache,
    read_cached_frame,
)


@dataclass(frozen=True)
class PreparedVideo:
    """Complete requested frame evidence, independent of audio understanding."""

    original_path: Path = field(repr=False)
    original_sha256: str
    frames: tuple[VisualFrame, ...]
    source_frame_count: int
    has_audio: bool
    origin_ms: float
    start_ms: float
    end_ms: float | None
    coverage: str

    @property
    def kind(self):
        """Identify source media without confusing decoded pixels with still images."""
        return "video"

    def timeline(self, *, position, first_input=1):
        """Describe exact coverage and presentation timing without private paths.

        Args:
            position: Actual video component position in the admitted source.
            first_input: First actual image position within the consuming request.

        Returns:
            Actual source frame indices, normalized times and explicit unobserved
            audio state; selected frames are not proof of the complete video.
        """
        return {
            "position": position,
            "kind": "video",
            "coverage": self.coverage,
            "interval": {"start_ms": self.start_ms, "end_ms": self.end_ms},
            "source_frame_count": self.source_frame_count,
            "selected_frame_count": len(self.frames),
            "original_time_origin_ms": self.origin_ms,
            "audio_content": "unobserved" if self.has_audio else "absent",
            "image_indexing": "one_based_following_images",
            "frames": [
                {
                    "index": frame.index,
                    "image_input": offset + first_input,
                    "start_ms": frame.start_ms,
                    "duration_ms": frame.duration_ms,
                }
                for offset, frame in enumerate(self.frames)
            ],
        }


def _verify_original(resource):
    with resource.path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != resource.sha256:
            raise ValueError("Original video bytes changed")


async def video_index(resource, root, *, metadata, disk):
    """Build one complete presentation-frame index using the original local decoder.

    Args:
        resource: Complete original resource from the native source owner.
        root: Owned media directory, never model-selected.
        metadata: Lazy original-owner metadata read; avoids duplicate probing.
        disk: Existing owned thread/disk lifecycle boundary.

    Returns:
        Complete actual frame timestamps and audio availability, reusable by all
        windows of this exact original byte identity.

    Raises:
        ValueError: Frame order, timestamps, index identity or decoding is invalid.
    """
    directory = native_filesystem_path(root) / (resource.sha256 + ".video-v1")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "index.json"
    if path.exists():

        def load_index():
            document = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(document, dict)
                or document.get("original_sha256") != resource.sha256
                or document.get("version") != 1
                or type(document.get("has_audio")) is not bool
                or source_media_probe._number(document.get("origin_ms")) is None
                or not isinstance(document.get("frames"), list)
                or not document["frames"]
            ):
                raise ValueError("Completed video index identity or metadata changed")
            previous = 0.0
            for index, row in enumerate(document["frames"]):
                if (
                    not isinstance(row, dict)
                    or type(row.get("index")) is not int
                    or row["index"] != index
                ):
                    raise ValueError(
                        "Completed video index contains an invalid frame number"
                    )
                start = source_media_probe._number(row.get("start_ms"))
                duration = row.get("duration_ms")
                if (
                    type(row.get("start_ms")) not in {int, float}
                    or start is None
                    or start < previous
                    or (
                        duration is not None
                        and (
                            type(duration) not in {int, float}
                            or source_media_probe._number(duration) is None
                            or duration < 0
                        )
                    )
                ):
                    raise ValueError("Completed video index timing changed")
                previous = start
            return document

        try:
            return await disk(load_index)
        except FRAME_CACHE_ERRORS:
            await disk(_verify_original, resource)
            logger.warning("Rebuilding a damaged video frame index")
    actual = await metadata()
    # Frame indexing decodes the full video. Bound decoder threads so that
    # concurrent media preparation leaves capacity for the rest of the host.
    body = await source_media_probe.run_media_command(
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        source_media_probe.LOCAL_MEDIA_FORMATS,
        "-select_streams",
        "v:0",
        "-threads",
        "4",
        "-show_frames",
        "-show_entries",
        "frame=best_effort_timestamp_time,pkt_duration_time,duration_time",
        "-of",
        "json",
        str(resource.path),
        timeout=60,
    )
    rows, origin, previous = [], None, None
    for index, frame in enumerate(json.loads(body).get("frames", [])):
        raw_timestamp = frame.get("best_effort_timestamp_time")
        raw_duration = frame.get("duration_time", frame.get("pkt_duration_time"))
        timestamp = (
            Decimal(str(raw_timestamp))
            if source_media_probe._number(raw_timestamp) is not None
            else None
        )
        duration = (
            Decimal(str(raw_duration))
            if source_media_probe._number(raw_duration) is not None
            else None
        )
        if (
            timestamp is None
            or previous is not None
            and timestamp < previous
            or duration is not None
            and duration < 0
        ):
            raise ValueError("Video presentation timestamps are unavailable or invalid")
        if origin is None:
            origin = timestamp
        rows.append(
            {
                "index": index,
                "start_ms": float((timestamp - origin) * 1000),
                "duration_ms": None if duration is None else float(duration * 1000),
            }
        )
        previous = timestamp
    if not rows:
        raise ValueError("Video has no complete presentation frames")
    document = {
        "version": 1,
        "original_sha256": resource.sha256,
        "has_audio": actual["has_audio"],
        "origin_ms": float(origin * 1000),
        "frames": rows,
    }

    def publish():
        descriptor, name = tempfile.mkstemp(prefix=".index-", dir=directory)
        import os

        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump(document, output, separators=(",", ":"), allow_nan=False)
            Path(name).replace(path)
        finally:
            Path(name).unlink(missing_ok=True)

    await disk(publish)
    return document


async def prepare_video(resource, root, *, start_ms, end_ms, sample_count, index, disk):
    """Decode all requested frames or a clearly identified temporal overview once.

    Args:
        resource: Original complete local video resource.
        root: Existing native resource owner's media directory.
        start_ms: Inclusive normalized presentation time, not a seek approximation.
        end_ms: Exclusive presentation time, or None through the original end.
        sample_count: Explicit overview request, or None for all interval frames.
        index: Lazy shared actual presentation-frame index.
        disk: Existing owned thread/disk lifecycle boundary.

    Returns:
        Immutable full-resolution decoded frames and exact coverage information.

    Raises:
        ValueError: Bounds, complete pixels, frame counts or decoding are invalid.
        CancelledError: The owner cancelled after its decoder/disk work settled.
    """
    if (
        type(start_ms) not in {int, float}
        or not math.isfinite(start_ms)
        or start_ms < 0
    ):
        raise ValueError("Video interval start must be finite and nonnegative")
    if end_ms is not None and (
        type(end_ms) not in {int, float}
        or not math.isfinite(end_ms)
        or end_ms <= start_ms
    ):
        raise ValueError("Video interval end must follow its start")
    if sample_count is not None and (type(sample_count) is not int or sample_count < 1):
        raise ValueError("Explicit overview sample count must be a positive integer")
    start_ms = float(start_ms)
    end_ms = float(end_ms) if end_ms is not None else None
    identity = hashlib.sha256(
        json.dumps([start_ms, end_ms, sample_count], separators=(",", ":")).encode()
    ).hexdigest()
    base = native_filesystem_path(root) / (resource.sha256 + ".video-v1")
    destination = base / identity

    def restore(directory, inspected=None):
        document = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if (
            not isinstance(document, dict)
            or document.get("original_sha256") != resource.sha256
            or document.get("identity") != identity
        ):
            raise ValueError("Complete video window identity changed")
        frames = []
        for offset, row in enumerate(document["frames"]):
            path = directory / f"{offset + 1:09d}.png"
            digest = row["sha256"]
            mime, dimensions, signature = read_cached_frame(
                path, digest, inspected=inspected.get(digest) if inspected else None
            )
            if dimensions != {
                "width": row["width"],
                "height": row["height"],
            }:
                raise ValueError("Complete video frame integrity changed")
            frames.append(
                VisualFrame(
                    path,
                    digest,
                    mime,
                    row["width"],
                    row["height"],
                    row["index"],
                    row["start_ms"],
                    row["duration_ms"],
                    file_signature=signature,
                )
            )
        if not frames:
            raise ValueError("Complete video window contains no frames")
        return PreparedVideo(
            resource.path,
            resource.sha256,
            tuple(frames),
            document["source_frame_count"],
            document["has_audio"],
            document["origin_ms"],
            start_ms,
            end_ms,
            document["coverage"],
        )

    if destination.exists():
        try:
            return await disk(restore, destination)
        except FRAME_CACHE_ERRORS:
            await disk(_verify_original, resource)
            logger.warning("Rebuilding a damaged video frame cache")
    actual = await index()
    eligible = [
        row
        for row in actual["frames"]
        if row["start_ms"] >= start_ms and (end_ms is None or row["start_ms"] < end_ms)
    ]
    if not eligible:
        raise ValueError("Requested video interval contains no presentation frames")
    selected = eligible
    coverage = "all_frames_in_interval"
    if sample_count is not None and len(eligible) > sample_count:
        selected = (
            [
                eligible[round(i * (len(eligible) - 1) / (sample_count - 1))]
                for i in range(sample_count)
            ]
            if sample_count > 1
            else [eligible[0]]
        )
        coverage = "sampled_frames"
    numbers = [row["index"] for row in selected]
    expression = (
        f"between(n,{numbers[0]},{numbers[-1]})"
        if coverage == "all_frames_in_interval"
        else "+".join(f"eq(n,{number})" for number in numbers)
    )
    base.mkdir(parents=True, exist_ok=True)
    temporary = await disk(lambda: Path(tempfile.mkdtemp(prefix=".video-", dir=base)))
    try:
        await source_media_probe.run_media_command(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            source_media_probe.LOCAL_MEDIA_FORMATS,
            "-noautorotate",
            "-i",
            str(resource.path),
            "-map",
            "0:v:0",
            "-vf",
            "select='" + expression + "'",
            "-fps_mode",
            "passthrough",
            "-frames:v",
            str(len(selected)),
            str(temporary / "%09d.png"),
            timeout=120,
        )

        def publish():
            paths = sorted(temporary.glob("*.png"))
            if len(paths) != len(selected):
                raise ValueError(
                    "Video frame decoding did not complete the requested window"
                )
            rows, inspected = [], {}
            for path, frame in zip(paths, selected):
                body = path.read_bytes()
                mime, dimensions = inspect_image(body)
                digest = hashlib.sha256(body).hexdigest()
                inspected[digest] = mime, dimensions
                rows.append({**frame, **dimensions, "sha256": digest})
            document = {
                "version": 1,
                "identity": identity,
                "original_sha256": resource.sha256,
                "frames": rows,
                "source_frame_count": len(actual["frames"]),
                "has_audio": actual["has_audio"],
                "origin_ms": actual["origin_ms"],
                "coverage": coverage,
            }
            (temporary / "manifest.json").write_text(
                json.dumps(document, separators=(",", ":"), allow_nan=False),
                encoding="utf-8",
            )
            publish_frame_cache(temporary, destination, restore)
            # Confirm the published hashes before reusing the fresh pixel inspection.
            return restore(destination, inspected)

        return await disk(publish)
    finally:
        if temporary.exists():
            await disk(shutil.rmtree, temporary)
