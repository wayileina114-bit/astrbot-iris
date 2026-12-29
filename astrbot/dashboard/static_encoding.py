"""Gzip encoding for dashboard static files.

Only JS, CSS, and HTML are compressed, and only when the client accepts gzip.
Images, fonts, and event streams are not handled here. Cache-Control is left
to the caller.
"""

from __future__ import annotations

import gzip
import threading
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path

# text/javascript is what the stdlib reports for .js on current CPython.
# application/javascript is kept for older mimetypes maps.
COMPRESSIBLE_MEDIA_TYPES = frozenset(
    {
        "text/html",
        "text/css",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
    }
)

# Gzip of a few hundred bytes is often larger than the original.
MIN_GZIP_BYTES = 1024


def accepts_gzip(header: str | None) -> bool:
    """Return whether Accept-Encoding explicitly allows gzip with q > 0."""
    if not header:
        return False
    for part in header.split(","):
        bits = [item.strip() for item in part.split(";") if item.strip()]
        if not bits or bits[0].lower() != "gzip":
            continue
        quality = 1.0
        for param in bits[1:]:
            if not param.lower().startswith("q="):
                continue
            try:
                quality = float(param[2:])
            except ValueError:
                quality = 0.0
        return quality > 0
    return False


def is_compressible_media_type(media_type: str | None) -> bool:
    """Return whether this Content-Type is JS, CSS, or HTML."""
    if not media_type:
        return False
    base = media_type.split(";", 1)[0].strip().lower()
    return base in COMPRESSIBLE_MEDIA_TYPES


def gzip_static_body(data: bytes) -> bytes | None:
    """Return a smaller gzip body, or None when compression should be skipped."""
    if len(data) < MIN_GZIP_BYTES:
        return None
    compressed = gzip.compress(data, compresslevel=6)
    if len(compressed) >= len(data):
        return None
    return compressed


def with_vary_accept_encoding(headers: Mapping[str, str]) -> dict[str, str]:
    """Ensure Vary includes Accept-Encoding without changing Cache-Control."""
    merged = dict(headers)
    vary = merged.get("Vary", "")
    parts = [part.strip() for part in vary.split(",") if part.strip()]
    if not any(part.lower() == "accept-encoding" for part in parts):
        parts.append("Accept-Encoding")
    merged["Vary"] = ", ".join(parts)
    return merged


def with_gzip_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Add gzip headers without changing Cache-Control."""
    merged = with_vary_accept_encoding(headers)
    merged["Content-Encoding"] = "gzip"
    return merged


def build_static_etag(
    size: int,
    mtime_ns: int,
    *,
    gzip_encoded: bool = False,
) -> str:
    """Build a deterministic weak ETag from file size, mtime_ns, and encoding."""
    suffix = "-gzip" if gzip_encoded else ""
    return f'W/"{size:x}-{mtime_ns:x}{suffix}"'


def _strip_weak_prefix(tag: str) -> str:
    cleaned = tag.strip()
    if cleaned.startswith(("W/", "w/")):
        return cleaned[2:].strip()
    return cleaned


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Return whether an If-None-Match header matches etag under weak comparison."""
    if not if_none_match:
        return False
    target = _strip_weak_prefix(etag)
    for raw_tag in if_none_match.split(","):
        candidate = raw_tag.strip()
        if not candidate:
            continue
        if candidate == "*" or _strip_weak_prefix(candidate) == target:
            return True
    return False


_CACHE_MISS = object()


class GzipStaticCache:
    """Bounded LRU cache for gzip-compressed static files keyed by (path, size, mtime_ns)."""

    def __init__(
        self,
        *,
        max_entries: int = 128,
        max_total_bytes: int = 16 * 1024 * 1024,
        max_file_bytes: int = 4 * 1024 * 1024,
    ) -> None:
        self._max_entries = max_entries
        self._max_total_bytes = max_total_bytes
        self._max_file_bytes = max_file_bytes
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, int, int], bytes | None] = OrderedDict()
        self._total_bytes = 0

    def get(self, file_path: Path, size: int, mtime_ns: int) -> bytes | None | object:
        key = (str(file_path), size, mtime_ns)
        with self._lock:
            if key not in self._entries:
                return _CACHE_MISS
            value = self._entries[key]
            self._entries.move_to_end(key)
            return value

    def put(
        self,
        file_path: Path,
        size: int,
        mtime_ns: int,
        compressed: bytes | None,
    ) -> None:
        compressed_size = len(compressed) if compressed is not None else 0
        if compressed_size > self._max_file_bytes or compressed_size > self._max_total_bytes:
            return
        key = (str(file_path), size, mtime_ns)
        with self._lock:
            if key in self._entries:
                prev = self._entries.pop(key)
                if prev is not None:
                    self._total_bytes -= len(prev)
            while (
                self._entries
                and (
                    len(self._entries) >= self._max_entries
                    or self._total_bytes + compressed_size > self._max_total_bytes
                )
            ):
                _old_key, old_val = self._entries.popitem(last=False)
                if old_val is not None:
                    self._total_bytes -= len(old_val)
            self._entries[key] = compressed
            self._total_bytes += compressed_size

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0


CACHE_MISS = _CACHE_MISS
