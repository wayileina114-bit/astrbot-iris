"""Bilibili media preparation borrows host source, resource and decoder owners."""

import asyncio
import hashlib
import json
import os
from contextlib import AsyncExitStack
from uuid import uuid4

from astrbot.core.source_images import ResourceSizeError
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.utils.source_media_probe import probe_media

from .bilibili import BilibiliError
from .media import assemble_video

QUALITY_IDS = {
    "BEST": 127,
    "_240P": 6,
    "_360P": 16,
    "_480P": 32,
    "_720P": 64,
    "_1080P": 80,
    "AI_REPAIR": 100,
    "_1080P_PLUS": 112,
    "_1080P_60": 116,
    "_4K": 120,
    "HDR": 125,
    "DOLBY": 126,
    "_8K": 127,
}


class BilibiliMedia:
    """Own only assembly lifetimes; clients, files and authority remain shared."""

    def __init__(self, parser):
        self.parser, self.images, self.sources = parser, parser.images, parser.sources
        self._tasks, self._closed = set(), False

    async def prepare(
        self,
        event,
        reference,
        post,
        settings,
        *,
        route=None,
        audio_only=False,
        files=None,
        max_bytes=None,
    ):
        """Return complete source-bound media, reusing retained completed output.

        Args:
            event: Actual admitted parser event and selected host persona.
            reference: Exact current original metadata source revision.
            post: Complete selected-part metadata, including actual CID and author.
            settings: Current retained parser limits and site settings.
            route: Original authorized account and transport for this delivery.
            audio_only: Explicit bm selection; obtain only its original audio.
            files: Optional send scope that deletes the completed file on exit.

        Returns:
            Complete host-owned resource and an exact derived-source citation.
            Original video/audio packets are copied; no model interpretation or
            billable generation is introduced.

        Raises:
            ValueError: Current source, live settings, complete media or limits fail.
            CancelledError: Cancellation after owned assembly cleanup completes.
        """
        if route is None:
            route = await self.parser._route(settings, "bilibili")
        if self._closed or route is None:
            raise BilibiliError("bilibili_media_unavailable")
        options, protocol, client, _headers = route
        quality = QUALITY_IDS.get(
            str(options.get("video_quality", "best")).upper(), 127
        )
        codecs = [
            str(codec).upper() for codec in options.get("video_codec_list") or ["AVC"]
        ]
        maximum = self.parser.media_max_bytes(event, settings)
        if max_bytes is not None:
            maximum = min(maximum, max(1, int(max_bytes)))
        duration = int(settings.get("source_max_minute", 60)) * 60
        if audio_only and post["duration"] > duration:
            raise BilibiliError("bilibili_duration_exceeds_allowance")
        policy = {
            "quality": quality,
            "codecs": codecs,
            "block_pcdn": options.get("block_pcdn", True),
            "copy_format": "audio-original-v1" if audio_only else "mp4-v1",
            "source": reference,
            "maximum": max(1, int(settings.get("source_max_size", 300))) * 1024 * 1024
            if audio_only
            else maximum,
            "credentials": protocol.credentials.fingerprint,
        }
        revision = hashlib.sha256(
            json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        job_id = reference["source_id"]

        async def authorized():
            if (
                self._closed
                or await self.parser._authorized(event) is None
                or self.parser._settings(event) != settings
            ):
                return False
            current_route = await self.parser._route(settings, "bilibili")
            if (
                current_route is None
                or current_route[1].credentials.fingerprint
                != protocol.credentials.fingerprint
            ):
                return False
            current = await self.sources.read_external_source(
                event, "parser", reference["source_id"]
            )
            return (
                not self._closed
                and not event.get_extra("agent_stop_requested")
                and self.parser._settings(event) == settings
                and current.get("state") == "available"
                and current["revision"] == reference["revision"]
            )

        async def download(plan):
            output, returned = None, False
            try:
                if plan.declared_bytes > maximum:
                    raise ResourceSizeError(
                        "Original stream declaration exceeds the allowance"
                    )
                if audio_only and not plan.audio:
                    raise BilibiliError("bilibili_audio_stream_unavailable")
                video_sets = plan.parts or (plan.video,)
                sets = (
                    [plan.audio]
                    if audio_only
                    else [*video_sets, *([plan.audio] if plan.audio else [])]
                )
                payload = {
                    "source_kind": "parser_media_plan",
                    "site": "bilibili",
                    "author": post["author"],
                    "dependencies": [reference],
                    "quality": plan.quality,
                    "assets": [
                        {"kind": "file", "uri": urls[0], "backup_uris": list(urls[1:])}
                        for urls in sets
                    ],
                }
                prepared = event.get_extra("_companion_prepared")
                grant_source = (
                    prepared.execution.source_refs[0] if prepared.execution else None
                )
                stream_id = f"{job_id}:streams:{revision}:{plan.quality}"
                observed = await self.sources.observe_external_source(
                    event, "parser", stream_id, payload, grant_source=grant_source
                )
                resources = []
                headers = {
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://www.bilibili.com/",
                    "Origin": "https://www.bilibili.com",
                }
                async with AsyncExitStack() as originals:
                    remaining = maximum
                    for position in range(len(sets)):
                        if remaining < 1:
                            raise ResourceSizeError(
                                "Complete streams exceed the allowance"
                            )
                        if not await authorized():
                            raise BilibiliError("bilibili_source_unavailable")
                        resources.append(
                            await originals.enter_async_context(
                                self.images.temporary_resource(
                                    event,
                                    stream_id,
                                    observed["revision"],
                                    position,
                                    kind="file",
                                    namespace="parser",
                                    timeout=settings.get("download_timeout", 280),
                                    max_bytes=remaining,
                                    client=client,
                                    headers=headers,
                                    attempts=int(
                                        settings.get("download_retry_times", 2)
                                    )
                                    + 1,
                                    max_redirects=3,
                                )
                            )
                        )
                        remaining -= resources[-1].size
                    await self.images._disk(
                        lambda: self.images.root.mkdir(parents=True, exist_ok=True)
                    )
                    output = self.images.root / (
                        ".parser-complete-"
                        + uuid4().hex
                        + (".m4a" if audio_only else ".mp4")
                    )
                    if audio_only:
                        metadata = await probe_media(resources[0].path, kind="record")
                        if (
                            any(
                                stream["kind"] == "video"
                                for stream in metadata["streams"]
                            )
                            or metadata["duration_ms"] is None
                            or metadata["duration_ms"] > duration * 1000
                        ):
                            raise BilibiliError("bilibili_audio_structure_invalid")
                        await self.images._disk(os.link, resources[0].path, output)
                    else:
                        await assemble_video(
                            [
                                resource.path
                                for resource in resources[: len(video_sets)]
                            ],
                            resources[-1].path if plan.audio else None,
                            output,
                            max_bytes=maximum,
                            timeout=settings.get("download_timeout", 280),
                        )
                    if not await authorized():
                        raise BilibiliError("bilibili_source_unavailable")
                returned = True
                return output
            finally:
                if output is not None and not returned:
                    await self.images._disk(lambda: output.unlink(missing_ok=True))

        async def materialize():
            task = asyncio.current_task()
            self._tasks.add(task)
            active_event_registry.register_background_task(event, task)
            try:
                ceiling = quality
                available = sorted(set(QUALITY_IDS.values()), reverse=True)
                oversized_streams = set()
                size_limited = False
                while ceiling:
                    if not await authorized():
                        raise BilibiliError("bilibili_source_unavailable")
                    try:
                        plan = await protocol.streams(
                            {"source_id": reference["source_id"], "payload": post},
                            quality=ceiling,
                            codecs=codecs,
                            block_pcdn=policy["block_pcdn"],
                            max_duration=duration if audio_only else None,
                        )
                    except BilibiliError as error:
                        if (
                            size_limited
                            and str(error) == "bilibili_configured_stream_unavailable"
                        ):
                            break
                        raise
                    stream_urls = (plan.parts, plan.video, plan.audio)
                    if plan.quality <= ceiling and stream_urls not in oversized_streams:
                        try:
                            return await download(plan)
                        except ResourceSizeError:
                            if audio_only:
                                raise
                            size_limited = True
                            if plan.declared_bytes <= maximum:
                                oversized_streams.add(stream_urls)
                    ceiling = next(
                        (
                            tier
                            for tier in available
                            if tier < min(ceiling, plan.quality or ceiling)
                        ),
                        0,
                    )
                if size_limited:
                    raise ResourceSizeError(
                        "No Bilibili video quality fits the allowance"
                    )
                raise BilibiliError("bilibili_no_quality_fits")
            finally:
                self._tasks.discard(task)

        if files is not None:
            resource = await self.parser.temporary_artifact(
                files, materialize, authorized
            )
            return resource, None
        resource = await self.images.action_resource(
            event,
            "parser_mux",
            job_id,
            revision,
            materialize,
            authorize=authorized,
            consume=True,
        )
        if resource.size > maximum:
            raise ResourceSizeError("Complete Bilibili media exceeds the allowance")
        derived_id = job_id + ":assembled:" + revision
        payload = {
            "source_kind": "parser_assembled_media",
            "site": "bilibili",
            "author": post["author"],
            "text": post["text"],
            "url": post["url"],
            "dependencies": [reference],
            "assets": [
                {
                    "kind": "record" if audio_only else "video",
                    "uri": "owned://" + resource.sha256,
                }
            ],
            "artifact": {
                "namespace": "parser_mux",
                "job_id": job_id,
                "revision": revision,
            },
            "transformation": {
                "operation": "stream_copy",
                "requested_quality": quality,
            },
            "understanding": "complete_original_not_interpreted",
        }
        prepared = event.get_extra("_companion_prepared")
        grant_source = prepared.execution.source_refs[0] if prepared.execution else None
        observed = await self.sources.observe_external_source(
            event, "parser", derived_id, payload, grant_source=grant_source
        )
        return resource, {
            "namespace": "parser",
            "source_id": derived_id,
            "revision": observed["revision"],
        }

    async def close(self):
        """Cancel and join only this producer's assembly tasks, not shared media."""
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)



























