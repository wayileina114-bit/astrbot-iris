"""Complete local audio decoding without resampling, owned by the source owner."""

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from astrbot import logger
from astrbot.core.utils import source_media_probe
from astrbot.core.utils.media_utils import _get_audio_magic_type
from astrbot.core.utils.source_visual import FRAME_CACHE_ERRORS, publish_frame_cache
from astrbot.core.utils.tencent_record_helper import decode_tencent_silk


@dataclass(frozen=True)
class PreparedAudio:
    """Full decoded audio with explicit original stream/time provenance."""

    path: Path = field(repr=False)
    sha256: str
    original_sha256: str
    stream_index: int
    sample_rate: int
    channels: int
    duration_ms: float | None
    time_offset_ms: float | None
    representation: str = "decoded_full_rate_wav"
    file_signature: tuple[int, int, int, int] = field(
        repr=False, compare=False, default=()
    )


async def prepare_audio(resource, root, *, kind, metadata, disk, native_formats=()):
    """Decode complete selected audio once without resampling or channel mixing.

    Args:
        resource: Complete original from the existing authenticated resource owner.
        root: Program-owned media directory.
        kind: Actual record or video attachment.
        metadata: Lazy shared original local metadata read.
        disk: Existing owner boundary that drains disk threads during cancellation.
        native_formats: Formats explicitly supported by the actual selected adapter.

    Returns:
        Full floating-point WAV representation with actual stream offsets, or None
        when a video has no audio. Original encoded bytes are never changed.

    Raises:
        ValueError: Source, representation integrity or complete decoding is invalid.
        CancelledError: Cancellation after owned decoding and disk operations settle.
    """
    suffix = (
        hashlib.sha256(json.dumps(sorted(native_formats)).encode()).hexdigest()[:12]
        if native_formats
        else "wav"
    )
    audio_only = kind == "video" and "m4a" in native_formats
    version = 2 if audio_only else 1
    destination = Path(root) / (
        resource.sha256 + ".audio-" + kind + "-" + suffix + f"-v{version}"
    )

    def restore(directory):
        document = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if (
            not isinstance(document, dict)
            or document.get("version") != version
            or document.get("original_sha256") != resource.sha256
            or document.get("kind") != kind
        ):
            raise ValueError("Complete audio representation belongs to another source")
        filename = document.get("filename", "complete.wav")
        if not isinstance(filename, str) or Path(filename).name != filename:
            raise ValueError("Audio representation path is invalid")
        path = directory / filename
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = path.stat()
        signature = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        if digest != document["sha256"] or signature != (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        ):
            raise ValueError("Complete audio representation integrity changed")
        return PreparedAudio(
            path,
            digest,
            resource.sha256,
            document["stream_index"],
            document["sample_rate"],
            document["channels"],
            document["duration_ms"],
            document["time_offset_ms"],
            document.get("representation", "decoded_full_rate_wav"),
            signature,
        )

    if destination.exists():
        try:
            return await disk(restore, destination)
        except FRAME_CACHE_ERRORS:

            def verify_original():
                with resource.path.open("rb") as source:
                    if (
                        hashlib.file_digest(source, "sha256").hexdigest()
                        != resource.sha256
                    ):
                        raise ValueError("Original audio source bytes changed")

            await disk(verify_original)
            logger.warning("Rebuilding a damaged complete audio representation")

    def make_temporary():
        return Path(tempfile.mkdtemp(prefix=".audio-", dir=root))

    temporary = None
    try:
        is_silk = (
            kind == "record"
            and await disk(_get_audio_magic_type, str(resource.path)) == "silk"
        )
        if is_silk:
            temporary = await disk(make_temporary)
            path = temporary / "complete.wav"
            await disk(decode_tencent_silk, str(resource.path), str(path))
            actual = await source_media_probe.probe_media(path, kind="record")
        else:
            actual = await metadata()
        streams = [stream for stream in actual["streams"] if stream["kind"] == "audio"]
        if not streams:
            if kind == "video":
                return None
            raise ValueError("Record source has no actual audio stream")
        stream = streams[0]
        video = next(
            (
                item
                for item in actual["streams"]
                if item["kind"] == "video" and not item["attached_picture"]
            ),
            None,
        )
        # Audio timestamps remain relative to decoded samples. Unknown origins stay unknown.
        offset = (
            0.0
            if kind == "record"
            else (
                float(
                    Decimal(str(stream["start_ms"])) - Decimal(str(video["start_ms"]))
                )
                if video is not None
                and video["start_ms"] is not None
                and stream["start_ms"] is not None
                else None
            )
        )
        if temporary is None:
            temporary = await disk(make_temporary)
        formats = str(actual.get("container_format") or "").split(",")
        native = next(
            (extension for extension in formats if extension in native_formats), None
        )
        if kind == "video" and (
            stream["start_ms"] != 0 or video is None or video["start_ms"] != 0
        ):
            native = None
        if is_silk:
            native = None
            representation = actual
            decoded = stream
            representation_name = "decoded_full_rate_wav"
        elif native is not None:
            path = temporary / ("complete." + native)
            representation = actual
            decoded = stream
            representation_name = "original_encoded"
            if (
                audio_only
                and "mov" in formats
                and len(streams) == 1
                and stream["codec"] == "aac"
                and stream["frame_count"]
                and stream["duration_ms"]
            ):
                candidate = temporary / "audio-only.m4a"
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
                        "-i",
                        str(resource.path),
                        "-map",
                        f"0:{stream['index']}",
                        "-vn",
                        "-c:a",
                        "copy",
                        "-map_metadata",
                        "-1",
                        "-map_chapters",
                        "-1",
                        str(candidate),
                        timeout=20,
                    )
                    rows = (
                        await source_media_probe.probe_media(candidate, kind="record")
                    )["streams"]
                    if (
                        len(rows) == 1
                        and all(
                            rows[0][key] == stream[key]
                            for key in (
                                "codec",
                                "channels",
                                "sample_rate",
                                "start_ms",
                                "duration_ms",
                                "frame_count",
                                "time_base",
                            )
                        )
                        and candidate.stat().st_size < resource.size
                    ):
                        path = candidate
                        representation_name = "copied_aac_m4a"
                except (OSError, ValueError):
                    pass
                if path != candidate:
                    await disk(lambda: candidate.unlink(missing_ok=True))
            if representation_name == "original_encoded":
                await disk(os.link, resource.path, path)
        else:
            path = temporary / "complete.wav"
            await source_media_probe.run_media_command(
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                source_media_probe.LOCAL_MEDIA_FORMATS,
                "-i",
                str(resource.path),
                "-map",
                f"0:{stream['index']}",
                "-vn",
                "-c:a",
                "pcm_f32le",
                str(path),
                timeout=120,
            )
            representation = await source_media_probe.probe_media(path, kind="record")
            decoded = next(
                item for item in representation["streams"] if item["kind"] == "audio"
            )
            representation_name = "decoded_full_rate_wav"
        if (
            decoded["sample_rate"] != stream["sample_rate"]
            or decoded["channels"] != stream["channels"]
        ):
            raise ValueError(
                "Audio representation changed sample rate or channel count"
            )

        def publish():
            with path.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            document = {
                "version": version,
                "kind": kind,
                "original_sha256": resource.sha256,
                "sha256": digest,
                "stream_index": stream["index"],
                "sample_rate": decoded["sample_rate"],
                "channels": decoded["channels"],
                "duration_ms": stream["duration_ms"]
                if native is not None
                else representation["duration_ms"],
                "time_offset_ms": offset,
                "filename": path.name,
                "representation": representation_name,
            }
            (temporary / "manifest.json").write_text(
                json.dumps(document, separators=(",", ":"), allow_nan=False),
                encoding="utf-8",
            )
            return publish_frame_cache(temporary, destination, restore)

        return await disk(publish)
    finally:
        if temporary is not None and temporary.exists():
            await disk(shutil.rmtree, temporary)
