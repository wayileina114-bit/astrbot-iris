"""Native H5 media transfer over the existing QQ-space account and client."""

import hashlib
import json
import re
from uuid import uuid4

from .qzone_protocol import QzoneError

_ORIGIN = "https://h5.qzone.qq.com"
_UPLOAD_CONTROL = _ORIGIN + "/webapp/json/sliceUpload/FileBatchControl"
_UPLOAD_SLICE = _ORIGIN + "/webapp/json/sliceUpload/FileUpload"
_UPLOAD_VIDEO = _ORIGIN + "/webapp/json/sliceUpload/FileUploadVideo"


class QzoneVideoUpload:
    """Slice-upload owned video and cover bytes using the bound QQ-space account."""

    def __init__(self, protocol, disk):
        self.protocol = protocol
        self.disk = disk
        self.account = protocol.account
        self.bot = str(protocol.account.bot_id)
        self.submitted = False
        self._cookies = self._parse_cookies(protocol.account.cookie)

    @staticmethod
    def _parse_cookies(cookie_text):
        parsed = {}
        if not isinstance(cookie_text, str):
            return parsed
        for part in cookie_text.split(";"):
            key, sep, value = part.strip().partition("=")
            if sep and key.strip() and value.strip():
                parsed[key.strip()] = value.strip()
        return parsed

    @property
    def ready(self) -> bool:
        """Whether the bound account carries H5 Web credentials for video upload."""
        if not re.fullmatch(r"[1-9][0-9]*", self.bot):
            return False
        secret = self._cookies.get("p_skey") or self._cookies.get("skey")
        return bool(secret and self.account.token)

    async def upload_video(
        self,
        resource,
        *,
        duration_ms,
        width,
        height,
        origin_time,
        client_key,
        container,
        authorize,
    ):
        """Transfer one owned video file through H5 slice upload.

        Args:
            resource: Complete original native owned video resource.
            duration_ms: Actual probed duration in milliseconds.
            width: Actual video pixel width.
            height: Actual video pixel height.
            origin_time: Stable actual parent action timestamp.
            client_key: Stable actual parent action identity.
            container: Actual format selected by the original media probe.
            authorize: Current original media and effect permission.

        Returns:
            Normalized video upload acknowledgement containing ``vid``.
        """
        return await self._upload(
            resource,
            cover=False,
            authorize=authorize,
            business={
                "video_time": int(duration_ms),
                "video_width": int(width or 0),
                "video_height": int(height or 0),
                "origin_time": int(origin_time),
                "client_key": str(client_key),
                "format": str(container or "mp4"),
                "uin": self.bot,
            },
        )

    async def upload_cover(
        self,
        resource,
        *,
        width,
        height,
        origin_time,
        client_key,
        authorize,
        album_id="",
    ):
        """Transfer one owned cover image through H5 slice upload.

        Args:
            resource: Complete original owned cover image resource.
            width: Cover image width in pixels.
            height: Cover image height in pixels.
            origin_time: Stable actual parent action timestamp.
            client_key: Stable actual parent action identity.
            authorize: Current original media and effect permission.
            album_id: Target public QQ-space album identity when known.

        Returns:
            Normalized cover upload acknowledgement containing image identifiers.
        """
        return await self._upload(
            resource,
            cover=True,
            authorize=authorize,
            business={
                "pic_width": int(width or 0),
                "pic_height": int(height or 0),
                "album_id": str(album_id or ""),
                "origin_time": int(origin_time),
                "client_key": str(client_key),
                "uin": self.bot,
            },
        )

    async def _upload(self, resource, *, cover, authorize, business):
        if not self.ready:
            raise QzoneError("qzone_video_authentication_required")
        biz, command, file_type = (
            ("pic_qzone", "FileUpload", 0)
            if cover
            else ("video_qzone", "FileUploadVideo", 1)
        )

        def inspect(size, algorithm):
            digest = hashlib.sha256()
            public = hashlib.md5()
            pieces = []
            total = 0
            with resource.path.open("rb") as stream:
                while piece := stream.read(size):
                    total += len(piece)
                    digest.update(piece)
                    if algorithm == "sha256":
                        pieces.append(hashlib.sha256(piece).digest())
                    else:
                        public.update(piece)
            if (
                total <= 0
                or digest.hexdigest() != resource.sha256
            ):
                raise QzoneError("qzone_video_resource_changed", uncertain=True)
            return pieces if algorithm == "sha256" else public.hexdigest()

        file_size = await self.disk(lambda: resource.path.stat().st_size)
        md5_hex = await self.disk(inspect, 256 * 1024, "md5")
        if not await authorize():
            raise QzoneError("qzone_video_permission_changed")
        self.submitted = True
        control_payload = {
            "control_req": [
                {
                    "uin": self.bot,
                    "token": {
                        "type": 1,
                        "data": self._cookies.get("p_skey")
                        or self._cookies.get("skey", ""),
                        "appid": 5,
                    },
                    "appid": biz,
                    "checksum": md5_hex,
                    "check_type": 0,
                    "file_len": file_size,
                    "env": {"refer": "qzone", "deviceInfo": "h5"},
                    "model": 0,
                    "biz_req": business,
                    "session": "",
                    "need_ip_redirect": True,
                    "file_type": file_type,
                }
            ]
        }
        control_response = await self.protocol._request(
            "POST",
            _UPLOAD_CONTROL,
            self.bot,
            params={"cmd": command, "format": "json"},
            json_body=control_payload,
            referer=_ORIGIN + "/",
            origin=_ORIGIN,
        )
        accepted = next(
            (
                row
                for row in self._objects(control_response)
                if row.get("session") or row.get("session_id")
            ),
            None,
        )
        if accepted is None:
            raise QzoneError("qzone_video_upload_session_unavailable", uncertain=True)
        session_id = str(accepted.get("session") or accepted.get("session_id"))
        try:
            size = int(
                accepted.get("slice_size") or accepted.get("sliceSize") or 256 * 1024
            )
        except (TypeError, ValueError):
            raise QzoneError(
                "qzone_video_slice_size_unavailable", uncertain=True
            ) from None
        if not 1 <= size <= 8 * 1024 * 1024:
            raise QzoneError("qzone_video_slice_size_unavailable", uncertain=True)
        pieces = await self.disk(inspect, size, "sha256")
        upload_url = _UPLOAD_SLICE if cover else _UPLOAD_VIDEO
        observed_id = None
        observed_url = ""
        final_data = {}

        def read_chunk(offset, length):
            with resource.path.open("rb") as stream:
                stream.seek(offset)
                return stream.read(length)

        for index, expected in enumerate(pieces):
            offset = index * size
            chunk = await self.disk(read_chunk, offset, size)
            if hashlib.sha256(chunk).digest() != expected:
                raise QzoneError("qzone_video_resource_changed", uncertain=True)
            if not await authorize():
                raise QzoneError("qzone_video_permission_changed")
            boundary = "qzoneh5" + uuid4().hex
            meta = json.dumps(
                {
                    "uin": self.bot,
                    "appid": biz,
                    "session": session_id,
                    "offset": offset,
                    "end": offset + len(chunk),
                    "seq": index,
                    "total": file_size,
                    "checksum": md5_hex,
                    "biz_req": business,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            body = b"".join(
                (
                    f"--{boundary}\r\n".encode("ascii"),
                    b'Content-Disposition: form-data; name="meta"\r\n',
                    b"Content-Type: application/json\r\n\r\n",
                    meta,
                    b"\r\n",
                    f"--{boundary}\r\n".encode("ascii"),
                    b'Content-Disposition: form-data; name="file"; filename="chunk.bin"\r\n',
                    b"Content-Type: application/octet-stream\r\n\r\n",
                    chunk,
                    f"\r\n--{boundary}--\r\n".encode("ascii"),
                )
            )
            response = await self.protocol._request(
                "POST",
                upload_url,
                self.bot,
                params={"cmd": command, "session": session_id, "format": "json"},
                content=body,
                content_type=f"multipart/form-data; boundary={boundary}",
                referer=_ORIGIN + "/",
                origin=_ORIGIN,
            )
            if not isinstance(response, dict):
                raise QzoneError(
                    "qzone_video_slice_acknowledgement_missing", uncertain=True
                )
            acknowledged = False
            for row in self._objects(response):
                if any(
                    key in row
                    for key in ("offset", "seq", "session", "vid", "lloc", "sloc", "url")
                ):
                    acknowledged = True
                if cover:
                    for url_key in ("origin_url", "url"):
                        raw_url = row.get(url_key)
                        if (
                            isinstance(raw_url, str)
                            and raw_url.strip().startswith(("http://", "https://"))
                            and not observed_url
                        ):
                            observed_url = raw_url.strip()
                    candidate = row.get("lloc") or row.get("sloc")
                    if candidate is None and not observed_id:
                        raw_url = row.get("url") or row.get("origin_url")
                        if isinstance(raw_url, str) and raw_url.strip().startswith(
                            ("http://", "https://")
                        ):
                            candidate = raw_url
                else:
                    candidate = row.get("vid") or row.get("video_id")
                if isinstance(candidate, (str, int)) and not isinstance(candidate, bool):
                    text = str(candidate).strip()
                    if text and text != "0":
                        if (
                            observed_id is not None
                            and observed_id != text
                            and not (
                                cover
                                and observed_id.startswith(("http://", "https://"))
                                and not text.startswith(("http://", "https://"))
                            )
                        ):
                            raise QzoneError(
                                "qzone_video_resource_identity_conflict",
                                uncertain=True,
                            )
                        observed_id = text
                        final_data = dict(row)
            if not acknowledged:
                raise QzoneError(
                    "qzone_video_slice_acknowledgement_missing", uncertain=True
                )
        if not observed_id:
            raise QzoneError("qzone_video_resource_identity_missing", uncertain=True)
        if cover:
            resolved_url = observed_url
            if not resolved_url:
                for key in ("url", "origin_url"):
                    val = final_data.get(key)
                    if isinstance(val, str) and val.strip().startswith(
                        ("http://", "https://")
                    ):
                        resolved_url = val.strip()
                        break
            return {
                **final_data,
                "id": observed_id,
                "url": resolved_url,
            }
        return {**final_data, "vid": observed_id}

    @staticmethod
    def _objects(value):
        pending = [value]
        while pending:
            current = pending.pop()
            if isinstance(current, dict):
                yield current
                pending.extend(reversed(list(current.values())))
            elif isinstance(current, list):
                pending.extend(reversed(current))
