"""Source-bound HLS preparation borrows the original parser and resource owners."""

import asyncio
import hashlib
import json
from contextlib import AsyncExitStack
from uuid import uuid4

from astrbot.core.source_images import ResourceSizeError
from astrbot.core.utils.active_event_registry import active_event_registry

from .hls import assemble_hls


class HlsMedia:
    """Own only active HLS assemblies; source, network and delivery remain shared."""

    def __init__(self, parser):
        self.parser, self.images, self.sources = parser, parser.images, parser.sources
        self._tasks, self._closed = set(), False

    async def prepare(
        self,
        event,
        reference,
        post,
        position,
        settings,
        original,
        *,
        files=None,
        max_bytes=None,
    ):
        """Prepare a complete HLS video or leave a direct video on its original path.

        Args:
            event: Actual admitted destination and current host-selected persona.
            reference: Exact authorized original post revision.
            post: Original post with ordered canonical attachments.
            position: Exact original video attachment position.
            settings: Current retained parser settings.
            original: Complete original resource obtained by SourceImages.
            files: Optional send scope that deletes the completed file on exit.

        Returns:
            None for an ordinary direct video, otherwise the complete shared
            artifact and its exact derived-source citation.

        Raises:
            ValueError: Source, configuration, complete HLS or original limit fails.
            CancelledError: Cancellation after owned media and decoder cleanup.
        """

        def header():
            with original.path.open("rb") as stream:
                return stream.read(32).lstrip(b"\xef\xbb\xbf\r\n ")

        if not (await self.images._disk(header)).startswith(b"#EXTM3U"):
            return None
        route = await self.parser._route(settings, post["site"])
        if self._closed or route is None:
            raise ValueError("Original HLS owner is unavailable")
        _options, protocol, client, headers = route
        maximum = self.parser.media_max_bytes(event, settings)
        if max_bytes is not None:
            maximum = min(maximum, max(1, int(max_bytes)))
        duration = int(settings.get("source_max_minute", 60)) * 60
        timeout = settings.get("download_timeout", 280)
        attempts = int(settings.get("download_retry_times", 2)) + 1
        policy = {
            "source": reference,
            "position": position,
            "manifest_sha256": original.sha256,
            "copy_format": "hls-v1",
        }
        revision = hashlib.sha256(
            json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        job_id = reference["source_id"]
        uri = post["assets"][position]["uri"]

        def current_request():
            return (
                not self._closed
                and not event.get_extra("agent_stop_requested")
                and self.parser._settings(event) == settings
            )

        async def authorized():
            if not current_request() or await self.parser._authorized(event) is None:
                return False
            current_route = await self.parser._route(settings, post["site"])
            if (
                current_route is None
                or current_route[1].credentials.fingerprint
                != protocol.credentials.fingerprint
            ):
                return False
            current = await self.sources.read_external_source(event, "parser", job_id)
            return (
                current_request()
                and current.get("state") == "available"
                and current["revision"] == reference["revision"]
            )

        async def materialize():
            task = asyncio.current_task()
            self._tasks.add(task)
            active_event_registry.register_background_task(event, task)
            output, returned = None, False
            try:
                async with AsyncExitStack() as originals:

                    async def fetch(target, allowance):
                        if not await authorized():
                            raise ValueError("Original HLS source is unavailable")
                        if target == uri:
                            if original.size > allowance:
                                raise ValueError(
                                    "Original HLS playlist exceeds its allowance"
                                )
                            return original.path
                        identity = (
                            job_id
                            + ":hls:"
                            + hashlib.sha256((revision + target).encode()).hexdigest()
                        )
                        prepared = event.get_extra("_companion_prepared")
                        grant = (
                            prepared.execution.source_refs[0]
                            if prepared.execution
                            else None
                        )
                        observed = await self.sources.observe_external_source(
                            event,
                            "parser",
                            identity,
                            {
                                "source_kind": "parser_hls_resource",
                                "site": post["site"],
                                "author": post["author"],
                                "dependencies": [reference],
                                "assets": [{"kind": "file", "uri": target}],
                            },
                            grant_source=grant,
                        )
                        if not current_request():
                            raise ValueError("Original HLS source is unavailable")
                        request_headers = {
                            name: value
                            for name, value in headers.items()
                            if name.casefold() != "cookie"
                        }
                        cookie = protocol.credentials.header(target)
                        if cookie:
                            request_headers["Cookie"] = cookie
                        resource = await originals.enter_async_context(
                            self.images.temporary_resource(
                                event,
                                identity,
                                observed["revision"],
                                0,
                                kind="file",
                                namespace="parser",
                                timeout=timeout,
                                max_bytes=allowance,
                                client=client,
                                headers=request_headers,
                                attempts=attempts,
                                max_redirects=3,
                            )
                        )
                        return resource.path

                    output = self.images.root / (
                        ".parser-complete-" + uuid4().hex + ".mp4"
                    )
                    await assemble_hls(
                        uri,
                        output,
                        fetch=fetch,
                        max_bytes=maximum,
                        max_duration=duration,
                        timeout=timeout,
                    )
                    if not await authorized():
                        raise ValueError("Original HLS source is unavailable")
                returned = True
                return output
            finally:
                if output is not None and not returned:
                    await self.images._disk(lambda: output.unlink(missing_ok=True))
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
            raise ResourceSizeError(
                "Complete HLS artifact exceeds its current allowance"
            )
        prepared = event.get_extra("_companion_prepared")
        grant = prepared.execution.source_refs[0] if prepared.execution else None
        identity = job_id + ":assembled:" + revision
        observed = await self.sources.observe_external_source(
            event,
            "parser",
            identity,
            {
                "source_kind": "parser_assembled_media",
                "site": post["site"],
                "author": post["author"],
                "text": post["text"],
                "url": post["url"],
                "dependencies": [reference],
                "assets": [{"kind": "video", "uri": "owned://" + resource.sha256}],
                "artifact": {
                    "namespace": "parser_mux",
                    "job_id": job_id,
                    "revision": revision,
                },
                "transformation": {
                    "operation": "hls_vod_stream_copy",
                    "position": position,
                },
                "understanding": "complete_original_not_interpreted",
            },
            grant_source=grant,
        )
        return resource, {
            "namespace": "parser",
            "source_id": identity,
            "revision": observed["revision"],
        }

    async def close(self):
        """Cancel and join only active HLS assembly work, preserving shared owners."""
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)



























































