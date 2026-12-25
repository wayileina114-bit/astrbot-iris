"""Validate complete native speech WAVs without altering PCM or its clock."""

import math
import struct


def _parse_pcm_wav(content: bytes):
    """Parse PCM WAV header, format metadata and raw PCM data span."""
    if not isinstance(content, (bytes, bytearray)) or len(content) < 44:
        raise ValueError("WAV content is too short")
    data = bytes(content)
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("Invalid RIFF/WAVE header")
    offset = 12
    fmt = None
    pcm_start = None
    pcm_size = None
    while offset + 8 <= len(data):
        chunk_id = data[offset : offset + 4]
        chunk_size = struct.unpack_from("<I", data, offset + 4)[0]
        payload_start = offset + 8
        if chunk_id == b"fmt ":
            if chunk_size < 16 or payload_start + chunk_size > len(data):
                raise ValueError("Truncated WAV fmt chunk")
            audio_format, channels, sample_rate, byte_rate, block_align, bits = (
                struct.unpack_from("<HHIIHH", data, payload_start)
            )
            if audio_format != 1 or channels < 1 or sample_rate < 1 or bits != 16:
                raise ValueError("Unsupported WAV PCM format")
            if block_align != channels * (bits // 8):
                raise ValueError("Invalid WAV block alignment")
            fmt = (channels, sample_rate, byte_rate, block_align, bits)
        elif chunk_id == b"data":
            pcm_start = payload_start
            available = len(data) - payload_start
            if chunk_size in {0, 0xFFFFFFFF}:
                pcm_size = available - (available % (fmt[3] if fmt else 2))
            elif chunk_size <= available:
                pcm_size = chunk_size
            else:
                raise ValueError("Truncated WAV data chunk")
            break
        step = chunk_size + (chunk_size & 1)
        if chunk_size == 0xFFFFFFFF or payload_start + step > len(data):
            break
        offset = payload_start + step
    if fmt is None or pcm_start is None or pcm_size is None:
        raise ValueError("Incomplete WAV chunks")
    return fmt, data[pcm_start : pcm_start + pcm_size]


def _build_pcm_wav(fmt, pcm: bytes) -> bytes:
    channels, sample_rate, byte_rate, block_align, bits = fmt
    data_size = len(pcm)
    riff_size = 36 + data_size
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate or sample_rate * block_align,
        block_align,
        bits,
        b"data",
        data_size,
    )
    return header + pcm


def _rms_int16(chunk: bytes) -> float:
    count = len(chunk) // 2
    if count <= 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", chunk[: count * 2])
    return math.sqrt(sum(sample * sample for sample in samples) / count)


def normalize_wav(content: bytes) -> bytes:
    """Accept a complete PCM WAV or repair explicitly unknown streaming sizes.

    Args:
        content: Raw WAV bytes returned by a native TTS provider.

    Returns:
        Normalized complete PCM WAV bytes without altering PCM samples.
    """
    fmt, pcm = _parse_pcm_wav(content)
    block_align = fmt[3]
    if len(pcm) % block_align != 0:
        pcm = pcm[: len(pcm) - (len(pcm) % block_align)]
    if not pcm:
        raise ValueError("WAV contains no PCM samples")
    return _build_pcm_wav(fmt, pcm)


def strip_leading_click(content: bytes) -> bytes:
    """Zero an isolated <=60ms leading click burst followed by >=150ms digital silence."""
    try:
        fmt, pcm = _parse_pcm_wav(content)
    except ValueError:
        return content
    _channels, sample_rate, _byte_rate, block_align, _bits = fmt
    bytes_per_10ms = (sample_rate // 100) * block_align
    if bytes_per_10ms <= 0 or len(pcm) < bytes_per_10ms * 25:
        return content
    rms_bins = [
        _rms_int16(pcm[i : i + bytes_per_10ms])
        for i in range(0, len(pcm) - bytes_per_10ms + 1, bytes_per_10ms)
    ]
    if len(rms_bins) < 25 or max(rms_bins[:6]) < 50:
        return content
    burst_end = None
    for idx in range(1, min(7, len(rms_bins) - 15)):
        if all(val < 15 for val in rms_bins[idx : idx + 15]):
            burst_end = idx
            break
    if burst_end is None or max(rms_bins[burst_end + 15 :]) < 300:
        return content
    while burst_end < 8 and rms_bins[burst_end] >= 5:
        burst_end += 1
    zero_len = burst_end * bytes_per_10ms
    return _build_pcm_wav(fmt, (b"\x00" * zero_len) + pcm[zero_len:])


def tighten_dead_silence(
    content: bytes,
    *,
    max_internal_ms: int = 350,
    max_edge_ms: int = 80,
) -> bytes:
    """Shorten long digital-silence spans without altering voiced PCM samples.

    Leaves continuous audio and all non-silent PCM samples byte-for-byte intact.
    """
    try:
        fmt, pcm = _parse_pcm_wav(content)
    except ValueError:
        return content
    _channels, sample_rate, _byte_rate, block_align, _bits = fmt
    bytes_per_10ms = (sample_rate // 100) * block_align
    if bytes_per_10ms <= 0 or len(pcm) < bytes_per_10ms * 10:
        return content
    bins = [
        pcm[i : i + bytes_per_10ms]
        for i in range(0, len(pcm) - bytes_per_10ms + 1, bytes_per_10ms)
    ]
    remainder = pcm[len(bins) * bytes_per_10ms :]
    silent = []
    for chunk in bins:
        rms = _rms_int16(chunk)
        silent.append(rms < 30)
    if all(silent) or not any(silent):
        return content
    first_voiced = next(i for i, is_sil in enumerate(silent) if not is_sil)
    last_voiced = (
        len(silent)
        - 1
        - next(i for i, is_sil in enumerate(reversed(silent)) if not is_sil)
    )
    edge_bins = max(0, max_edge_ms // 10)
    internal_bins = max(1, max_internal_ms // 10)
    out = bytearray()
    lead_start = max(0, first_voiced - edge_bins)
    for chunk in bins[lead_start:first_voiced]:
        out.extend(chunk)
    idx = first_voiced
    while idx <= last_voiced:
        if not silent[idx]:
            start = idx
            while idx <= last_voiced and not silent[idx]:
                idx += 1
            for chunk in bins[start:idx]:
                out.extend(chunk)
        else:
            start = idx
            while idx <= last_voiced and silent[idx]:
                idx += 1
            keep = min(idx - start, internal_bins)
            for chunk in bins[start : start + keep]:
                out.extend(chunk)
    tail_end = min(len(bins), last_voiced + 1 + edge_bins)
    for chunk in bins[last_voiced + 1 : tail_end]:
        out.extend(chunk)
    if tail_end == len(bins) and remainder:
        out.extend(remainder)
    return _build_pcm_wav(fmt, bytes(out))
