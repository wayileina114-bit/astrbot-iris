from __future__ import annotations

import asyncio
import mimetypes
import os
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from astrbot.core.desktop_runtime import is_desktop_managed_backend
from astrbot.dashboard.services.static_file_service import StaticFileService
from astrbot.dashboard.static_encoding import (
    CACHE_MISS,
    MIN_GZIP_BYTES,
    GzipStaticCache,
    accepts_gzip,
    build_static_etag,
    etag_matches,
    gzip_static_body,
    is_compressible_media_type,
    with_gzip_headers,
    with_vary_accept_encoding,
)

router = APIRouter(include_in_schema=False)
service = StaticFileService()
_gzip_cache = GzipStaticCache()

_IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
_NO_STORE_STATIC_PATHS = frozenset({"assets/version", "assets/build-meta.json"})
_HASHED_STATIC_ASSET_RE = re.compile(
    r"^assets/.+-[A-Za-z0-9_-]{8,}\.(?:js|css|woff2?|ttf|eot|svg|png|jpe?g|webp|avif|gif|ico)$",
    re.IGNORECASE,
)


def _cache_control_for_static_path(normalized_path: str, file_path: Path) -> str:
    if (
        file_path.suffix.lower() == ".html"
        or normalized_path in _NO_STORE_STATIC_PATHS
    ):
        return "no-store"
    if _HASHED_STATIC_ASSET_RE.match(normalized_path):
        return _IMMUTABLE_CACHE_CONTROL
    return "no-cache"


def _static_folder(request: Request) -> str | None:
    return getattr(request.app.state, "dashboard_static_folder", None)


def _media_type(file_path: Path) -> str | None:
    guessed, _encoding = mimetypes.guess_type(file_path.name)
    return guessed


def _read_gzip_snapshot(file_path: Path) -> tuple[int, int, bytes | None, bool] | None:
    """Read and gzip-compress file_path atomically against its open file descriptor.

    Returns (size, mtime_ns, compressed_or_none, cacheable), or None on OSError.
    """
    try:
        with file_path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            if st.st_size < MIN_GZIP_BYTES:
                return (st.st_size, st.st_mtime_ns, None, True)
            raw = fh.read()
    except OSError:
        return None
    cacheable = len(raw) == st.st_size
    return (len(raw), st.st_mtime_ns, gzip_static_body(raw), cacheable)


async def _file_response(request: Request, file_path: Path, headers: dict[str, str]):
    """Return a static file, gzip-encoded when the client and type allow it.

    Range requests stay on FileResponse. A gzip body cannot satisfy a byte range
    of the original file. Reading and compression run off the event loop and are
    cached in memory by (path, size, mtime_ns) with weak ETag / 304 support.
    """
    media_type = _media_type(file_path)
    if not is_compressible_media_type(media_type):
        return FileResponse(file_path, headers=headers)

    vary_headers = with_vary_accept_encoding(headers)
    accept_encoding = request.headers.get("accept-encoding")
    if request.headers.get("range") or not accepts_gzip(accept_encoding):
        return FileResponse(file_path, headers=vary_headers)

    try:
        stat_result = await asyncio.to_thread(file_path.stat)
    except OSError:
        return _not_found_response()

    if stat_result.st_size < MIN_GZIP_BYTES:
        return FileResponse(file_path, headers=vary_headers)

    cached = _gzip_cache.get(file_path, stat_result.st_size, stat_result.st_mtime_ns)
    if cached is None:
        return FileResponse(file_path, headers=vary_headers)

    etag = build_static_etag(
        stat_result.st_size,
        stat_result.st_mtime_ns,
        gzip_encoded=True,
    )
    cache_control = headers.get("Cache-Control", "").lower()
    if "no-store" not in cache_control and etag_matches(
        request.headers.get("if-none-match"),
        etag,
    ):
        not_modified_headers = dict(vary_headers)
        not_modified_headers["ETag"] = etag
        return Response(status_code=304, headers=not_modified_headers)

    if cached is CACHE_MISS:
        snapshot = await asyncio.to_thread(_read_gzip_snapshot, file_path)
        if snapshot is None:
            return _not_found_response()
        snap_size, snap_mtime_ns, compressed, cacheable = snapshot
        if cacheable:
            _gzip_cache.put(file_path, snap_size, snap_mtime_ns, compressed)
        etag = build_static_etag(snap_size, snap_mtime_ns, gzip_encoded=True)
    else:
        compressed = cached  # type: ignore[assignment]

    if compressed is None:
        return FileResponse(file_path, headers=vary_headers)

    response_headers = with_gzip_headers(vary_headers)
    response_headers["ETag"] = etag

    content_type = media_type or "application/octet-stream"
    if content_type.startswith("text/") and "charset=" not in content_type:
        content_type += "; charset=utf-8"
    return Response(
        content=compressed,
        media_type=content_type,
        headers=response_headers,
    )


def _not_found_response() -> HTMLResponse:
    return HTMLResponse(
        service.get_not_found_message(),
        status_code=404,
        headers={"Cache-Control": "no-store"},
    )


async def serve_index(request: Request):
    index_file = service.resolve_index_file(_static_folder(request))
    if index_file is None:
        return _not_found_response()
    headers = {"Cache-Control": "no-store"}
    if is_desktop_managed_backend() and request.query_params.get("astrbot_bundle"):
        # The desktop app adds a bundle-identity query whenever its packaged
        # resources change. That makes this request bypass an old URL cache
        # entry and evicts legacy subresources without clearing cookies or storage.
        headers["Clear-Site-Data"] = '"cache"'
    return await _file_response(request, index_file, headers)


async def serve_static_file(request: Request, static_path: str):
    if request.url.path.startswith("/api"):
        raise HTTPException(status_code=404)

    file_path = service.resolve_static_file(_static_folder(request), static_path)
    if file_path is None:
        return _not_found_response()

    normalized_path = static_path.replace("\\", "/").strip("/")
    is_entry_document = file_path.suffix.lower() == ".html"
    headers = {
        "Cache-Control": _cache_control_for_static_path(normalized_path, file_path)
    }
    if (
        is_entry_document
        and is_desktop_managed_backend()
        and request.query_params.get("astrbot_bundle")
    ):
        headers["Clear-Site-Data"] = '"cache"'
    return await _file_response(request, file_path, headers)


for index_route in service.list_index_routes():
    router.add_api_route(index_route, serve_index, methods=["GET"])

router.add_api_route("/{static_path:path}", serve_static_file, methods=["GET"])
