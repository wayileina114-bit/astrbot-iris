"""Account-bound native video publication and independent public verification."""

import asyncio
from collections.abc import Mapping
from urllib.parse import quote
from uuid import uuid4

from astrbot.core.utils.source_media_probe import (
    probe_media,
    run_media_command,
)

from .qzone_protocol import QzoneError
from .video_upload import QzoneVideoUpload

_WEB = "https://user.qzone.qq.com"
_PHOTO = _WEB + "/proxy/domain/photo.qzone.qq.com/cgi-bin/"
_MOOD = _WEB + "/proxy/domain/taotao.qzone.qq.com/cgi-bin/"


class QzoneVideoPublication:
    """Upload an owned native video, bind its cover, publish and verify publicly."""

    _verify_retry_delay = 0.5

    def __init__(self, protocol, images):
        self.protocol = protocol
        self.images = images
        self.bot = str(protocol.account.bot_id)
        self.transfer = QzoneVideoUpload(protocol, images._disk)
        self.submitted = False

    async def publish(
        self,
        event,
        resource,
        *,
        content,
        sync_weibo=False,
        claim,
        origin_time,
        authorize,
    ):
        """Publish one complete native video and verify both public layers.

        Args:
            event: Current original source-bound administrator event.
            resource: Complete original owned video resource.
            content: Full supplied QQ-space post text.
            sync_weibo: Explicit cross-post flag.
            claim: Actual original action job identity.
            origin_time: Stable parent job creation timestamp.
            authorize: Current original permission guard checked before every step.

        Returns:
            Verified public publication receipt containing ``tid`` and ``vid``.
        """
        if not self.transfer.ready:
            raise QzoneError("qzone_video_authentication_required")
        stats = await probe_media(resource.path, kind="video")
        duration_ms = stats.get("duration_ms")
        if duration_ms is None or duration_ms <= 0:
            raise ValueError("Native video duration is unavailable")
        video_stream = next(
            (
                stream
                for stream in stats.get("streams", [])
                if stream.get("kind") == "video"
                and not stream.get("attached_picture")
            ),
            {},
        )
        width = int(video_stream.get("width") or 0)
        height = int(video_stream.get("height") or 0)
        container = str(stats.get("container_format") or "mp4").split(",", 1)[0]

        async def extract_cover():
            temporary = self.images.root / (".qzone-cover-" + uuid4().hex + ".png")
            try:
                await run_media_command(
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-v",
                    "error",
                    "-ss",
                    "0",
                    "-i",
                    str(resource.path),
                    "-frames:v",
                    "1",
                    "-f",
                    "image2",
                    str(temporary),
                )
                return temporary
            except BaseException:
                await self.images._disk(lambda: temporary.unlink(missing_ok=True))
                raise

        cover = await self.images.action_resource(
            event,
            "qzone_video_cover",
            claim,
            resource.sha256,
            extract_cover,
            authorize=authorize,
            consume=True,
        )
        _, _, dimensions = await self.images._disk(
            self.images._read, cover.path, cover.sha256
        )
        if isinstance(dimensions, Mapping):
            cover_width = dimensions.get("width", 0)
            cover_height = dimensions.get("height", 0)
        else:
            cover_width, cover_height = dimensions
        album_id = await self._public_album(authorize=authorize)
        uploaded_video = await self.transfer.upload_video(
            resource,
            duration_ms=duration_ms,
            width=width,
            height=height,
            origin_time=origin_time,
            client_key=claim,
            container=container,
            authorize=authorize,
        )
        vid = str(uploaded_video["vid"])
        uploaded_cover = await self.transfer.upload_cover(
            cover,
            width=cover_width,
            height=cover_height,
            origin_time=origin_time,
            client_key=claim,
            authorize=authorize,
            album_id=album_id,
        )
        richval = (
            f"vid={quote(vid, safe='')}"
            + "&url="
            + quote(f"http://cache.tv.qq.com/qqplayerout.swf?v={vid}&auto=0", safe="")
            + "&detailurl="
            + quote(f"http://user.qzone.qq.com/{self.bot}/qzvideo/{vid}", safe="")
        )
        cover_url = str(uploaded_cover.get("url") or "").strip()
        if cover_url.startswith(("http://", "https://")):
            richval += "&cover=" + quote(cover_url, safe="")
        fields = {
            "syn_tweet_verson": "1",
            "paramstr": "1",
            "who": "1",
            "con": content,
            "feedversion": "1",
            "ver": "1",
            "ugc_right": 1,
            "to_sign": 0,
            "hostuin": self.bot,
            "code_version": "1",
            "richtype": "3",
            "richval": richval,
            "albumid": album_id,
            "issyncweibo": int(sync_weibo),
            "format": "json",
            "qzreferrer": f"{_WEB}/{self.bot}",
        }
        published = await self._request(
            "POST",
            _MOOD + "emotion_cgi_publish_v6",
            data=fields,
            authorize=authorize,
        )
        data = published.get("data", published)
        fid = data.get("tid") or data.get("fid") if isinstance(data, dict) else None
        if (
            not isinstance(fid, (str, int))
            or isinstance(fid, bool)
            or str(fid).strip() in {"", "0"}
        ):
            raise QzoneError("qzone_video_mood_identity_missing", uncertain=True)
        fid = str(fid).strip()
        verified = await self._verify_public(fid, vid, authorize=authorize)
        if not verified:
            raise QzoneError(
                "qzone_video_publication_unverified", uncertain=True
            )
        created_time = (
            data.get("created_time") or data.get("now") or published.get("now") or 0
            if isinstance(data, dict)
            else 0
        )
        return {
            "code": 0,
            "data": {
                "tid": fid,
                "fid": fid,
                "vid": vid,
                "created_time": created_time,
            },
        }

    async def _request(self, method, url, *, params=None, data=None, authorize):
        if not await authorize():
            raise QzoneError("qzone_video_permission_changed")
        if method == "POST":
            self.submitted = True
        response = await self.protocol._request(
            method,
            url,
            self.bot,
            params=params,
            data=data,
            referer=f"{_WEB}/{self.bot}",
            origin=_WEB,
        )
        if not isinstance(response, dict):
            raise QzoneError("qzone_video_response_invalid", uncertain=method == "POST")
        return response

    async def _public_album(self, *, authorize):
        params = {
            "uin": self.bot,
            "hostUin": self.bot,
            "source": "qzone",
            "plat": "qzone",
            "format": "json",
            "inCharset": "utf-8",
            "outCharset": "utf-8",
        }
        try:
            response = await self._request(
                "GET",
                _PHOTO + "fcg_list_album_v3",
                params=params,
                authorize=authorize,
            )
        except QzoneError as error:
            if str(error) == "qzone_video_permission_changed":
                raise
            raise QzoneError(
                "qzone_video_album_identity_missing", uncertain=True
            ) from error
        for row in self._album_rows(response):
            album_id = row.get("id")
            if album_id in (None, ""):
                album_id = row.get("albumid")
            if (
                not isinstance(album_id, (str, int))
                or isinstance(album_id, bool)
            ):
                continue
            text_id = str(album_id).strip()
            if not text_id or text_id == "0":
                continue
            priv = row.get("priv")
            allow = row.get("allowAccess")
            if priv is not None:
                is_public = str(priv).strip().lower() in {"1", "public"}
            elif allow is not None:
                is_public = str(allow).strip().lower() in {"1", "public"}
            else:
                is_public = False
            if is_public:
                return text_id
        raise QzoneError("qzone_video_album_identity_missing", uncertain=True)

    @classmethod
    def _album_rows(cls, response):
        found = False
        for container in cls._objects(response):
            for key in (
                "albumList",
                "albumListModeSort",
                "albumListModeClass",
                "albums",
            ):
                items = container.get(key)
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    nested = item.get("albumList")
                    if isinstance(nested, list):
                        found = True
                        for sub in nested:
                            if isinstance(sub, dict):
                                yield sub
                    else:
                        found = True
                        yield item
        if not found:
            for row in cls._objects(response):
                if "albumid" in row or (
                    "id" in row and ("priv" in row or "allowAccess" in row)
                ):
                    yield row

    async def _verify_public(self, fid, vid, *, authorize):
        last_error = None
        for attempt in range(2):
            if not await authorize():
                raise QzoneError("qzone_video_permission_changed")
            try:
                wrapper = await self.protocol.detail(
                    self.bot, fid, authorize_fallback=authorize
                )
                if not isinstance(wrapper, dict):
                    wrapper_match = False
                else:
                    wrapper_match = any(
                        str(row.get("tid") or row.get("fid") or "") == fid
                        or str(row.get("vid") or row.get("video_id") or "") == vid
                        for row in self._objects(wrapper)
                    )
                if wrapper_match:
                    details = await self._request(
                        "GET",
                        _PHOTO + "video_get_info",
                        params={
                            "uin": self.bot,
                            "hostUin": self.bot,
                            "vid": vid,
                            "source": "qzone",
                            "plat": "qzone",
                            "format": "json",
                        },
                        authorize=authorize,
                    )
                    for row in self._objects(details):
                        url = (
                            row.get("video_url")
                            or row.get("play_url")
                            or row.get("url")
                        )
                        row_vid = str(row.get("vid") or row.get("video_id") or "")
                        if (
                            isinstance(url, str)
                            and url.startswith(("http://", "https://"))
                            and (not row_vid or row_vid == vid)
                        ):
                            if not await authorize():
                                raise QzoneError("qzone_video_permission_changed")
                            return True
            except QzoneError as error:
                if str(error) == "qzone_video_permission_changed":
                    raise
                if str(error) == "permission_denied":
                    raise QzoneError("qzone_video_permission_changed") from None
                last_error = error
            if attempt == 0 and self._verify_retry_delay > 0:
                await asyncio.sleep(self._verify_retry_delay)
        if last_error is not None:
            raise QzoneError(
                str(last_error),
                uncertain=True,
                code=last_error.code,
                diagnostic=last_error.diagnostic,
            ) from last_error
        return False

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
