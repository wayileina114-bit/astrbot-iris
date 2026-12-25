"""Lossless parser assembly shares original owned decoder and disk lifetimes."""

import os
from pathlib import Path
from uuid import uuid4

from astrbot.core.source_images import ResourceSizeError, SourceImages
from astrbot.core.utils.source_media_probe import (
    LOCAL_MEDIA_FORMATS,
    probe_media,
    run_media_command,
)


async def assemble_video(parts, audio, destination, *, max_bytes, timeout=280):
    """Copy complete selected streams or ordered parts into an atomic MP4.

    Args:
        parts: Ordered complete host-owned video files, never ffmpeg network URLs.
        audio: Optional complete separate DASH audio for exactly one video part.
        destination: Job-owned output path, distinct from every original input.
        max_bytes: Retained configured source/output byte allowance.
        timeout: Retained consumer's local assembly deadline in seconds.

    Returns:
        Complete destination after the original decoder succeeds and actual video
        structure is verified. Video/audio codecs are copied, never re-encoded.

    Raises:
        ValueError: Inputs, output size/structure or original files are invalid.
        CancelledError: Cancellation after owned decoder and file cleanup complete.
        OSError: An owned filesystem operation cannot complete.
    """
    parts = [Path(part) for part in parts]
    audio = Path(audio) if audio is not None else None
    destination = Path(destination)
    inputs = [*parts, *([audio] if audio else [])]
    if (
        not parts
        or audio is not None
        and len(parts) != 1
        or type(max_bytes) is not int
        or max_bytes < 1
    ):
        raise ValueError("Invalid complete source assembly plan")
    snapshots = await SourceImages._disk(lambda: [path.stat() for path in inputs])
    if destination.resolve() in {path.resolve() for path in inputs} or any(
        stat.st_size <= 0 for stat in snapshots
    ):
        raise ValueError("Source assembly requires distinct complete inputs")
    if sum(stat.st_size for stat in snapshots) > max_bytes:
        raise ResourceSizeError(
            "Complete source streams exceed the configured allowance"
        )
    tag = ".parser-" + uuid4().hex
    temporary = destination.parent / (tag + ".mp4")
    manifest = destination.parent / (tag + ".txt")
    command = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
    try:
        if len(parts) > 1:
            body = "".join(
                "file '" + path.resolve().as_posix().replace("'", "'\\''") + "'\n"
                for path in parts
            )
            await SourceImages._disk(lambda: manifest.write_text(body, encoding="utf8"))
            command += [
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                LOCAL_MEDIA_FORMATS + ",concat",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(manifest),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
            ]
        else:
            command += [
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                LOCAL_MEDIA_FORMATS,
                "-i",
                str(parts[0]),
            ]
            if audio:
                command += [
                    "-protocol_whitelist",
                    "file,pipe",
                    "-format_whitelist",
                    LOCAL_MEDIA_FORMATS,
                    "-i",
                    str(audio),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                ]
            else:
                command += ["-map", "0:v:0", "-map", "0:a:0?"]
        command += ["-c", "copy", "-movflags", "+faststart", str(temporary)]
        await run_media_command(*command, timeout=timeout)
        await probe_media(temporary, kind="video")
        current = await SourceImages._disk(lambda: [path.stat() for path in inputs])
        if any(
            (old.st_ino, old.st_size, old.st_mtime_ns)
            != (new.st_ino, new.st_size, new.st_mtime_ns)
            for old, new in zip(snapshots, current)
        ):
            raise ValueError("Original media changed during assembly")
        output = await SourceImages._disk(temporary.stat)
        if output.st_size > max_bytes:
            raise ResourceSizeError("Complete assembly output exceeds its allowance")
        if output.st_size <= 0:
            raise ValueError("Complete assembly output is empty")
        await SourceImages._disk(_atomic_replace_win_safe, temporary, destination)
        return destination
    finally:
        await SourceImages._disk(lambda: temporary.unlink(missing_ok=True))
        await SourceImages._disk(lambda: manifest.unlink(missing_ok=True))


def _atomic_replace_win_safe(src: Path, dst: Path, attempts: int = 5) -> None:
    import time

    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                try:
                    if dst.exists() and src.stat().st_size == dst.stat().st_size:
                        with src.open("rb") as f1, dst.open("rb") as f2:
                            identical = True
                            while True:
                                c1 = f1.read(65536)
                                c2 = f2.read(65536)
                                if c1 != c2:
                                    identical = False
                                    break
                                if not c1:
                                    break
                        if identical:
                            src.unlink(missing_ok=True)
                            return
                except OSError:
                    pass
                raise
            time.sleep(0.03 * (attempt + 1))
