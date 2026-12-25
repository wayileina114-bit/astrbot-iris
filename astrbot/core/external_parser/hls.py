"""Bounded HLS playlist parsing and verified local FFmpeg MP4 assembly."""

import hashlib
import math
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import m3u8

from astrbot.core.source_images import (
    ResourceSizeError,
    SourceImages,
    _is_public_redirect_host,
)
from astrbot.core.utils.source_media_probe import probe_media, run_media_command


@dataclass(frozen=True)
class HlsKey:
    uri: str
    iv: int


@dataclass(frozen=True)
class HlsInit:
    uri: str
    byte_range: tuple[int, int] | None
    key: HlsKey | None


@dataclass(frozen=True)
class HlsSegment:
    uri: str
    duration: float
    byte_range: tuple[int, int] | None = None
    init: HlsInit | None = None
    key: HlsKey | None = None
    discontinuity: bool = False


@dataclass(frozen=True)
class HlsPlan:
    video_uri: str | None = None
    audio_uri: str | None = None
    sequence: int = 0
    target_duration: int = 1
    duration: float = 0.0
    segments: tuple[HlsSegment, ...] = ()


def _uri(base: str, raw) -> str:
    if not isinstance(raw, str):
        raise ValueError("HLS URI is missing")
    target = raw.strip()
    if not target or "\r" in target or "\n" in target:
        raise ValueError("HLS URI is missing")
    try:
        resolved = urljoin(base, target)
        parsed = urlsplit(resolved)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("HLS URI scheme or host is invalid") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or not _is_public_redirect_host(parsed.hostname)
    ):
        raise ValueError("HLS URI scheme or host is invalid")
    return resolved


def _byte_range(raw, uri: str, prior: dict[str, int]):
    if not raw:
        return None
    if not isinstance(raw, str):
        raise ValueError("Invalid HLS byte range")
    parts = raw.split("@")
    try:
        length = int(parts[0])
        start = int(parts[1]) if len(parts) > 1 else prior.get(uri, 0)
    except ValueError as exc:
        raise ValueError("Invalid HLS byte range") from exc
    if length <= 0 or start < 0:
        raise ValueError("Invalid HLS byte range bounds")
    prior[uri] = start + length
    return (start, length)


def _key(value, base: str, sequence: int) -> HlsKey | None:
    if not value or value.get("method") == "NONE":
        return None
    if (
        value.get("method") != "AES-128"
        or value.get("keyformat", "identity") != "identity"
    ):
        raise ValueError("Unsupported HLS encryption method")
    raw = value.get("iv")
    try:
        if raw is None:
            iv = int(sequence)
        elif isinstance(raw, str) and raw.lower().startswith("0x"):
            iv = int(raw, 16)
        else:
            iv = int(raw)
    except (TypeError, ValueError):
        raise ValueError("Invalid HLS AES-128 IV") from None
    if iv < 0 or iv >= (1 << 128):
        raise ValueError("Invalid HLS AES-128 IV range")
    return HlsKey(_uri(base, value.get("uri")), iv)


def _parse_playlist(text: str, url: str) -> HlsPlan:
    try:
        playlist = m3u8.loads(text, uri=url)
    except Exception:
        raise ValueError("HLS playlist could not be parsed") from None
    if playlist.is_variant:
        if not playlist.playlists:
            raise ValueError("HLS master playlist contains no variants")
        chosen = max(
            playlist.playlists,
            key=lambda p: (
                (p.stream_info.bandwidth or 0) if p.stream_info else 0,
                (p.stream_info.resolution[0] * p.stream_info.resolution[1])
                if p.stream_info and p.stream_info.resolution
                else 0,
            ),
        )
        audio_group = chosen.stream_info.audio if chosen.stream_info else None
        audio_uri = None
        if audio_group:
            candidates = [
                item
                for item in playlist.media
                if item.type == "AUDIO" and item.group_id == audio_group and item.uri
            ]
            preferred = next(
                (item for item in candidates if item.default == "YES"),
                candidates[0] if candidates else None,
            )
            if preferred and preferred.uri:
                audio_uri = _uri(url, preferred.uri)
        return HlsPlan(
            video_uri=_uri(url, chosen.uri),
            audio_uri=audio_uri,
        )
    data = playlist.data or {}
    if not playlist.is_endlist or data.get("skip"):
        raise ValueError("HLS playlist is live or incomplete")
    sequence = int(playlist.media_sequence or 0)
    prior_range: dict[str, int] = {}
    prior_map: dict[str, int] = {}
    segments: list[HlsSegment] = []
    total_duration = 0.0
    for index, segment in enumerate(data.get("segments") or ()):
        duration = segment.get("duration")
        if (
            type(duration) not in {int, float}
            or not math.isfinite(duration)
            or duration <= 0
            or segment.get("gap_tag")
        ):
            raise ValueError("HLS segment duration or gap is unsupported")
        uri = _uri(url, segment.get("uri"))
        ranged = _byte_range(segment.get("byterange"), uri, prior_range)
        section = segment.get("init_section")
        init_obj = None
        if isinstance(section, dict) and section.get("uri"):
            map_uri = _uri(url, section.get("uri"))
            map_range = _byte_range(section.get("byterange"), map_uri, prior_map)
            init_obj = HlsInit(
                uri=map_uri,
                byte_range=map_range,
                key=_key(segment.get("key"), url, sequence + index),
            )
        segments.append(
            HlsSegment(
                uri=uri,
                duration=float(duration),
                byte_range=ranged,
                init=init_obj,
                key=_key(segment.get("key"), url, sequence + index),
                discontinuity=bool(segment.get("discontinuity")),
            )
        )
        total_duration += float(duration)
    if not segments:
        raise ValueError("HLS media playlist contains no segments")
    return HlsPlan(
        sequence=sequence,
        duration=total_duration,
        segments=tuple(segments),
        target_duration=int(
            playlist.target_duration
            or math.ceil(max(item.duration for item in segments))
        ),
    )


async def assemble_hls(
    url, destination, *, fetch, max_bytes, max_duration, timeout=280
):
    """Copy complete selected HLS media through a reconstructed local manifest.

    Args:
        url: Exact original HLS source reference authorized by the parser owner.
        destination: Job-owned MP4 output, published only after complete assembly.
        fetch: Original resource owner's async (uri, remaining_bytes) reader.
        max_bytes: Total byte allowance across playlist, segments and output.
        max_duration: Maximum allowed media duration in seconds.
        timeout: Maximum FFmpeg assembly duration in seconds.
    """
    destination = Path(destination)
    directory = Path(
        tempfile.mkdtemp(prefix=".hls-work-", dir=destination.parent)
    )
    created = True
    remaining = int(max_bytes)
    resources: dict[str, tuple[Path, os.stat_result]] = {}

    async def acquire(uri: str, limit: int | None = None, *, suffix: str = ".bin") -> Path:
        nonlocal remaining
        if uri in resources:
            return resources[uri][0]
        budget = remaining if limit is None else min(remaining, limit)
        if budget <= 0:
            raise ResourceSizeError("HLS media exceeds byte allowance")
        fetched = Path(await fetch(uri, budget))
        st = await SourceImages._disk(fetched.stat)
        if st.st_size > budget:
            raise ResourceSizeError("HLS resource exceeds byte allowance")
        remaining -= st.st_size
        digest = hashlib.sha256(uri.encode()).hexdigest()[:16]
        local = directory / f"seg_{len(resources):04d}_{digest}{suffix}"
        await SourceImages._disk(shutil.copy2, fetched, local)
        resources[uri] = (local, await SourceImages._disk(local.stat))
        return local

    async def load(playlist_url: str) -> HlsPlan:
        local = await acquire(playlist_url, min(remaining, 2 * 1024 * 1024), suffix=".m3u8")
        raw = await SourceImages._disk(local.read_text, "utf-8-sig")
        plan = _parse_playlist(raw, playlist_url)
        if plan.video_uri is None and plan.duration > max_duration + 1:
            raise ValueError("HLS playlist duration exceeds allowance")
        return plan

    try:
        current = url
        audio_uri = None
        video = None
        for _ in range(4):
            video = await load(current)
            if video.video_uri is None:
                break
            if video.audio_uri is not None:
                if audio_uri is not None and audio_uri != video.audio_uri:
                    raise ValueError("HLS nested audio selection is ambiguous")
                audio_uri = video.audio_uri
            current = video.video_uri
        else:
            raise ValueError("HLS playlist nesting is incomplete")
        audio = await load(audio_uri) if audio_uri is not None else None
        if audio is not None and audio.video_uri is not None:
            raise ValueError("HLS audio rendition is not a media sequence")

        async def local_manifest(plan, name):
            lines = [
                "#EXTM3U",
                "#EXT-X-VERSION:7",
                "#EXT-X-TARGETDURATION:" + str(plan.target_duration),
                "#EXT-X-MEDIA-SEQUENCE:" + str(plan.sequence),
            ]
            current_key, current_init = None, None

            async def key_line(key):
                nonlocal current_key
                if key == current_key:
                    return
                if key is None:
                    lines.append("#EXT-X-KEY:METHOD=NONE")
                else:
                    local = await acquire(key.uri, 16, suffix=".key")
                    if local.stat().st_size != 16:
                        raise ValueError(
                            "HLS AES-128 key must contain exactly 16 bytes"
                        )
                    lines.append(
                        '#EXT-X-KEY:METHOD=AES-128,URI="'
                        + local.name
                        + '",IV=0x'
                        + format(key.iv, "032x")
                    )
                current_key = key

            for segment in plan.segments:
                if segment.discontinuity:
                    lines.append("#EXT-X-DISCONTINUITY")
                if segment.init is not None and segment.init != current_init:
                    await key_line(segment.init.key)
                    init_path = await acquire(segment.init.uri, suffix=".mp4")
                    row = '#EXT-X-MAP:URI="' + init_path.name + '"'
                    if segment.init.byte_range is not None:
                        start, length = segment.init.byte_range
                        if start + length > init_path.stat().st_size:
                            raise ValueError(
                                "HLS initialization byte range is incomplete"
                            )
                        row += ',BYTERANGE="' + str(length) + "@" + str(start) + '"'
                    lines.append(row)
                    current_init = segment.init
                await key_line(segment.key)
                suffix = Path(urlsplit(segment.uri).path).suffix.lower()
                if suffix not in {".ts", ".m4s", ".mp4", ".aac", ".mp3", ".m4a"}:
                    suffix = ".m4s" if segment.init else ".ts"
                path = await acquire(segment.uri, suffix=suffix)
                lines.append("#EXTINF:" + str(segment.duration) + ",")
                if segment.byte_range is not None:
                    start, length = segment.byte_range
                    if start + length > path.stat().st_size:
                        raise ValueError("HLS media byte range is incomplete")
                    lines.append("#EXT-X-BYTERANGE:" + str(length) + "@" + str(start))
                lines.append(path.name)
            lines.append("#EXT-X-ENDLIST")
            manifest = directory / name
            await SourceImages._disk(
                lambda: manifest.write_text("\n".join(lines) + "\n", encoding="utf8")
            )
            return manifest

        video_path = await local_manifest(video, "video.m3u8")
        audio_path = (
            await local_manifest(audio, "audio.m3u8") if audio is not None else None
        )
        output = directory / "complete.mp4"
        command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y"]
        for path in [video_path, *([audio_path] if audio_path else [])]:
            command += [
                "-protocol_whitelist",
                "file,pipe,crypto",
                "-allowed_extensions",
                "ALL",
                "-i",
                str(path),
            ]
        selection = (
            ["-map", "0:v:0", "-map", "1:a:0", "-c", "copy"]
            if audio_path is not None
            else ["-map", "0:v:0", "-map", "0:a?", "-c", "copy"]
        )
        if audio_path is not None:
            # Matroska retains complete AAC packets with equal DTS values.
            intermediate = directory / "verified.mkv"
            await run_media_command(
                *command,
                *selection,
                "-f",
                "matroska",
                str(intermediate),
                timeout=timeout,
            )
            command = [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                "matroska,webm",
                "-i",
                str(intermediate),
            ]
            selection = ["-map", "0:v:0", "-map", "0:a:0", "-c", "copy"]
        command += [
            *selection,
            "-avoid_negative_ts",
            "make_zero",
            "-movflags",
            "+faststart",
            str(output),
        ]
        await run_media_command(*command, timeout=timeout)
        metadata = await probe_media(output, kind="video")
        actual = metadata["duration_ms"]
        if (
            actual is None
            or actual < video.duration * 1000 - max(250, video.duration * 10)
            or actual > max_duration * 1000 + 100
        ):
            raise ValueError(
                "Complete HLS output duration does not match selected media"
            )
        for path, previous in resources.values():
            current_stat = await SourceImages._disk(path.stat)
            if (previous.st_size, previous.st_mtime_ns, previous.st_ino) != (
                current_stat.st_size,
                current_stat.st_mtime_ns,
                current_stat.st_ino,
            ):
                raise ValueError("Original HLS resource changed during assembly")
        size = (await SourceImages._disk(output.stat)).st_size
        if size <= 0:
            raise ValueError("Complete HLS output is empty")
        if size > max_bytes:
            raise ResourceSizeError("Complete HLS output exceeds its allowance")
        from .media import _atomic_replace_win_safe

        await SourceImages._disk(_atomic_replace_win_safe, output, destination)
        return destination
    finally:
        if created:
            await SourceImages._disk(shutil.rmtree, directory, ignore_errors=True)
