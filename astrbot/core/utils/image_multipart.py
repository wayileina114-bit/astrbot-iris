"""Streaming multipart/form-data builder for verified owned reference images."""

import asyncio
import hashlib
import secrets
from pathlib import Path

import httpx


class ImageForm(httpx.AsyncByteStream):
    """Stream reference image files and text fields while verifying SHA-256 digests."""

    _CHUNK_SIZE = 65536
    _ALLOWED_MEDIA_TYPES = frozenset(
        {"image/png", "image/jpeg", "image/webp", "image/gif"}
    )

    def __init__(self, references, fields, disk):
        self._disk = disk
        boundary = "----AstrBotImageForm" + secrets.token_hex(16)
        self._boundary = boundary
        self._segments = []
        total_size = 0

        for name, value in (fields or {}).items():
            if value is None:
                continue
            key = str(name)
            if any(ch in key for ch in ("\r", "\n", '"')):
                raise ValueError("Image form fields contain invalid header characters")
            if isinstance(value, bool):
                encoded = ("true" if value else "false").encode("utf-8")
            else:
                encoded = str(value).encode("utf-8")
            part = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            ).encode("utf-8") + encoded + b"\r\n"
            self._segments.append(("bytes", part))
            total_size += len(part)

        references = tuple(references)
        field = "image[]" if len(references) > 1 else "image"
        for index, reference in enumerate(references):
            if reference.media_type not in self._ALLOWED_MEDIA_TYPES:
                raise ValueError("Original reference media type is unavailable")
            extension = reference.media_type.split("/", 1)[1]
            if extension == "jpeg":
                extension = "jpg"
            header = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field}"; '
                f'filename="reference-{index}.{extension}"\r\n'
                f"Content-Type: {reference.media_type}\r\n\r\n"
            ).encode("utf-8")
            path = Path(reference.path)
            size = path.stat().st_size
            if (
                hasattr(reference, "size")
                and reference.size is not None
                and size != reference.size
            ):
                raise ValueError("Original reference changed before upload")
            self._segments.append(("bytes", header))
            self._segments.append(("file", (reference, path, size)))
            self._segments.append(("bytes", b"\r\n"))
            total_size += len(header) + size + 2

        closing = f"--{boundary}--\r\n".encode("utf-8")
        self._segments.append(("bytes", closing))
        total_size += len(closing)
        self.headers = {
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "Content-Length": str(total_size),
        }

    async def __aiter__(self):
        for kind, payload in self._segments:
            if kind == "bytes":
                yield payload
                continue
            reference, path, expected_size = payload
            stream = await self._disk(path.open, "rb")
            checksum, size = hashlib.sha256(), 0
            try:
                while True:
                    try:
                        chunk = await self._disk(stream.read, self._CHUNK_SIZE)
                    except asyncio.CancelledError:
                        raise
                    if not chunk:
                        break
                    checksum.update(chunk)
                    size += len(chunk)
                    yield chunk
                if (
                    size != expected_size
                    or checksum.hexdigest() != reference.sha256
                ):
                    raise ValueError("Original reference changed during upload")
            finally:
                await self._disk(stream.close)
