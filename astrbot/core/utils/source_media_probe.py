"""Local media metadata with owned, cancellable decoder subprocesses."""

import asyncio
import json
import math
import subprocess
import sys
from pathlib import Path

LOCAL_MEDIA_FORMATS = (
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,flv,mpeg,mpegts,ogg,wav,mp3,flac,aac,amr"
)


async def run_media_command(*arguments, timeout=30):
    """Run one program-owned decoder command and drain it on every exit path.

    Args:
        *arguments: Program-selected executable and argument vector; no shell.
        timeout: Finite local decoder limit in seconds, not a model retry limit.

    Returns:
        Complete stdout only after the process reports success.

    Raises:
        ValueError: The command fails or times out; raw decoder errors stay private.
        CancelledError: Cancellation after owned process termination and draining.
        FileNotFoundError: The configured local decoder executable is unavailable.
    """
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Local decoder timeout must be finite and positive")
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *arguments,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **(
                {"creationflags": subprocess.CREATE_NO_WINDOW}
                if sys.platform == "win32"
                else {}
            ),
        )
    )
    process, reading, cancelled = None, None, False
    try:
        process = await asyncio.shield(spawn)
        reading = asyncio.create_task(process.communicate())
        try:
            stdout, _stderr = await asyncio.wait_for(asyncio.shield(reading), timeout)
        except TimeoutError:
            raise ValueError("Local media decoder timed out") from None
        if process.returncode:
            raise ValueError("Local media decoder did not complete")
        return stdout
    finally:
        while not spawn.done():
            try:
                await asyncio.shield(spawn)
            except asyncio.CancelledError:
                cancelled = True
        if process is None and not spawn.cancelled() and spawn.exception() is None:
            process = spawn.result()
        if process is not None:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            if reading is None:
                reading = asyncio.create_task(process.communicate())
            while not reading.done():
                try:
                    await asyncio.shield(reading)
                except asyncio.CancelledError:
                    cancelled = True
            reading.result()
        if cancelled:
            raise asyncio.CancelledError


def _number(value, *, integer=False):
    """Validate repeated numeric metadata without inventing missing values.

    Args:
        value: A numeric ffprobe field or its explicit unavailable marker.
        integer: Whether this field must represent a whole number.

    Returns:
        A finite number, or None for actual unknown metadata.

    Raises:
        ValueError: Supplied numeric metadata is malformed or nonfinite.
    """
    if value is None or value in {"", "N/A"}:
        return None
    number = float(value)
    if not math.isfinite(number) or integer and not number.is_integer():
        raise ValueError("Media metadata number is invalid")
    return int(number) if integer else number


async def probe_media(path, *, kind, timeout=30):
    """Read actual audio/video structure without sampling or claiming understanding.

    Args:
        path: Complete local file owned by the original host resource service.
        kind: Exact source type, either video or record.
        timeout: Finite local decoder timeout; no automatic decoder retry.

    Returns:
        Actual stream metadata, timestamps, dimensions and audio availability.
        Unknown frame counts/durations remain None; metadata is not a transcript.

    Raises:
        ValueError: Wrong source kind, invalid metadata or incomplete probing.
    """
    if kind not in {"video", "record"}:
        raise ValueError("Only actual audio/video sources can be probed")
    path = Path(path).resolve(strict=True)
    before = path.stat()
    body = await run_media_command(
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        LOCAL_MEDIA_FORMATS,
        "-show_entries",
        "format=duration,format_name,start_time:stream=index,codec_name,codec_type,width,height,sample_rate,channels,duration,start_time,nb_frames,time_base,avg_frame_rate:stream_disposition=attached_pic",
        "-of",
        "json",
        str(path),
        timeout=timeout,
    )
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("Original media changed during metadata probing")
    document = json.loads(body)
    streams = []
    for stream in document.get("streams", []):
        stream_kind = stream.get("codec_type")
        if stream_kind not in {"video", "audio"}:
            continue
        duration = _number(stream.get("duration"))
        start = _number(stream.get("start_time"))
        streams.append(
            {
                "index": _number(stream.get("index"), integer=True),
                "kind": stream_kind,
                "codec": stream.get("codec_name"),
                "duration_ms": None if duration is None else duration * 1000,
                "start_ms": None if start is None else start * 1000,
                "width": _number(stream.get("width"), integer=True),
                "height": _number(stream.get("height"), integer=True),
                "frame_count": _number(stream.get("nb_frames"), integer=True),
                "frame_rate": stream.get("avg_frame_rate"),
                "time_base": stream.get("time_base"),
                "sample_rate": _number(stream.get("sample_rate"), integer=True),
                "channels": _number(stream.get("channels"), integer=True),
                "attached_picture": stream.get("disposition", {}).get("attached_pic")
                == 1,
            }
        )
    if not any(
        s["kind"] == ("audio" if kind == "record" else "video")
        and not s["attached_picture"]
        for s in streams
    ):
        raise ValueError("Original media has no stream matching its actual source kind")
    duration = _number(document.get("format", {}).get("duration"))
    return {
        "kind": kind,
        "container_format": document.get("format", {}).get("format_name"),
        "understanding": "metadata_only",
        "duration_ms": None if duration is None else duration * 1000,
        "has_audio": any(s["kind"] == "audio" for s in streams),
        "streams": streams,
    }
