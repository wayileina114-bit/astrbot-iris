import asyncio
import random
import re
import traceback
from collections.abc import AsyncGenerator
from pathlib import Path
from urllib.parse import urlsplit

from astrbot.core import logger
from astrbot.core.message.components import Image, Plain, Record, Reply
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.sources.qwen_audio_stt_api import (
    ASRSubmissionRejected,
    ASRTaskExpired,
)
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.media_utils import (
    describe_media_ref,
    detect_image_mime_type_async,
    ensure_wav,
    file_uri_to_path,
    is_file_uri,
)

from ..context import PipelineContext
from ..stage import Stage, register_stage


@register_stage
class PreProcessStage(Stage):
    async def initialize(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        self.config = ctx.astrbot_config
        self.plugin_manager = ctx.plugin_manager

        self.stt_settings: dict = self.config.get("provider_stt_settings", {})
        self.platform_settings: dict = self.config.get("platform_settings", {})

    @staticmethod
    def _track_temp_media(event: AstrMessageEvent, media_path: str) -> None:
        """Track a media file owned by the current event.

        Args:
            event: Message event whose lifecycle owns the temporary file.
            media_path: Local media path to track when it lives under AstrBot temp.
        """

        try:
            path = Path(media_path).resolve()
            temp_dir = Path(get_astrbot_temp_path()).resolve()
            path.relative_to(temp_dir)
        except (OSError, ValueError):
            return
        event.track_temporary_local_file(str(path))

    @staticmethod
    def _is_existing_local_image_ref(media_ref: str | None) -> bool:
        """Return whether an image reference already points at a local file."""
        if not media_ref:
            return False
        if is_file_uri(media_ref):
            return True
        if media_ref.startswith(("http://", "https://", "data:", "base64://")):
            return False
        try:
            return Path(media_ref).exists()
        except OSError:
            return False

    async def _normalize_image_component(
        self,
        event: AstrMessageEvent,
        component: Image,
    ) -> None:
        """Resolve and validate an image while preserving cleanup ownership."""
        context = getattr(getattr(self, "plugin_manager", None), "context", None)
        images = getattr(context, "companion_images", None)
        if images is not None and not images._closed:
            candidates = [
                (str(event.message_obj.message_id), index)
                for index, item in enumerate(event.get_messages())
                if item is component
            ]
            candidates.extend(
                (str(reply.id), index)
                for reply in event.get_messages()
                if isinstance(reply, Reply)
                for index, item in enumerate(reply.chain or ())
                if item is component
            )
            if len(candidates) == 1:
                pending = event.get_extra("_source_record_task")
                if pending is not None:
                    await asyncio.shield(pending)
                await images.prepare_component(event, component, *candidates[0])
                return
        media_ref = component.url or component.file
        image_path: str | None = None
        materialized = False
        try:
            call_action = getattr(getattr(event, "bot", None), "call_action", None)
            opaque_qq_image = (
                event.get_platform_name() == "aiocqhttp"
                and callable(call_action)
                and isinstance(media_ref, str)
                and bool(re.fullmatch(r"[^/\\:]{1,512}", media_ref))
                and not self._is_existing_local_image_ref(media_ref)
            )
            if opaque_qq_image:
                resolved = await call_action(
                    "get_image", file=media_ref, self_id=int(event.get_self_id())
                )
                if isinstance(resolved, dict) and isinstance(
                    resolved.get("data"), dict
                ):
                    resolved = resolved["data"]
                reference = (
                    resolved.get("url") or resolved.get("file")
                    if isinstance(resolved, dict)
                    else None
                )
                if (
                    not isinstance(reference, str)
                    or not reference
                    or reference == media_ref
                ):
                    raise ValueError("Platform did not resolve the image reference")
                image_path = await Image(file=reference).convert_to_file_path()
            else:
                image_path = await component.convert_to_file_path()
            materialized = (
                not self._is_existing_local_image_ref(media_ref)
                and Path(image_path).is_file()
            )
            if materialized or opaque_qq_image:
                if materialized:
                    self._track_temp_media(event, image_path)
                detected_mime_type = await detect_image_mime_type_async(
                    image_path,
                    default_mime_type=None,
                )
                if detected_mime_type is None:
                    raise ValueError("image content could not be identified")
        except Exception:
            if image_path and not materialized:
                event.untrack_temporary_local_file(image_path)
            raise

        component.file = image_path
        component.path = image_path
        # Image.convert_to_file_path() prefers url, so keep it aligned.
        component.url = image_path
        event.untrack_temporary_local_file(image_path)

    async def process(
        self,
        event: AstrMessageEvent,
    ) -> None | AsyncGenerator[None, None]:
        """在处理事件之前的预处理"""
        # 平台特异配置：platform_specific.<platform>.pre_ack_emoji
        supported = {"telegram", "lark", "discord"}
        platform = event.get_platform_name()
        cfg = (
            self.config.get("platform_specific", {})
            .get(platform, {})
            .get("pre_ack_emoji", {})
        ) or {}
        emojis = cfg.get("emojis") or []
        if (
            cfg.get("enable", False)
            and platform in supported
            and emojis
            and event.is_at_or_wake_command
        ):
            try:
                await event.react(random.choice(emojis))
            except Exception as e:
                logger.warning(
                    f"Failed to send a pre-response reaction on {platform}: {e}"
                )

        # 路径映射
        if mappings := self.platform_settings.get("path_mapping", []):
            # 支持 Record，Image 消息段的路径映射。
            message_chain = event.get_messages()

            for idx, component in enumerate(message_chain):
                if isinstance(component, Record | Image) and component.url:
                    for mapping in mappings:
                        # ":" is ambiguous for Windows absolute paths. Parse
                        # the separator after a drive-lettered source first,
                        # then handle a drive-lettered target.
                        drive_source_mapping = re.fullmatch(
                            r"([A-Za-z]:[^:]+):(.+)", mapping
                        )
                        drive_target_mapping = re.fullmatch(
                            r"(.+):([A-Za-z]:.+)", mapping
                        )
                        if drive_source_mapping:
                            from_, to_ = drive_source_mapping.groups()
                        elif drive_target_mapping:
                            from_, to_ = drive_target_mapping.groups()
                        else:
                            from_, separator, to_ = mapping.partition(":")
                            if not separator:
                                logger.warning(f"Invalid path mapping: {mapping}")
                                continue
                        from_ = from_.removesuffix("/").removesuffix("\\")
                        to_ = to_.removesuffix("/").removesuffix("\\")

                        url = (
                            file_uri_to_path(component.url)
                            if is_file_uri(component.url)
                            else component.url
                        )
                        if url.startswith(from_):
                            component.url = url.replace(from_, to_, 1)
                            logger.debug(f"Path mapping: {url} -> {component.url}")
                    message_chain[idx] = component

        # Prepare independent sources in parallel, mutating each component in
        # place so message and quoted-chain positions remain unchanged.
        context = getattr(getattr(self, "plugin_manager", None), "context", None)
        images = getattr(context, "companion_images", None)
        from astrbot.core.source_images import SourceImages

        source_quotes = platform == "aiocqhttp" and isinstance(images, SourceImages)
        defer_images = (
            source_quotes
            and getattr(getattr(context, "companion_hooks", None), "active", False)
            and not images._closed
            and not event.is_private_chat()
            and not event.is_at_or_wake_command
        )
        media_components = []
        deferred_images = []
        seen_components = set()
        for position, component in enumerate(event.get_messages()):
            if defer_images and isinstance(component, Image):
                deferred_images.append((position, component))
                continue
            if isinstance(component, Reply) and source_quotes:
                # Derived quotes can depend on the persona selected under the
                # session lock. Keep the original quote intact until collection.
                continue
            candidates = (
                component.chain
                if isinstance(component, Reply) and component.chain
                else (component,)
            )
            for candidate in candidates:
                if isinstance(candidate, (Image, Record)) and id(candidate) not in seen_components:
                    seen_components.add(id(candidate))
                    media_components.append(candidate)
        if source_quotes:
            # Even an image-only message can end with a deferred component.
            event.set_extra("_deferred_source_images", tuple(deferred_images))
        pending_media = iter(media_components)
        audio = getattr(context, "companion_audio", None)
        defer_audio = False
        if audio is not None and (
            self.stt_settings.get("enable", False)
            or any(isinstance(component, Record) for component in media_components)
        ):
            defer_audio = await audio.should_defer_records(event)

        async def prepare_media() -> None:
            for component in pending_media:
                try:
                    if isinstance(component, Record):
                        if defer_audio:
                            continue
                        original_path = await component.convert_to_file_path()
                        self._track_temp_media(event, original_path)
                        record_path = await ensure_wav(original_path)
                        self._track_temp_media(event, record_path)
                        component.file = record_path
                        component.path = record_path
                    else:
                        await self._normalize_image_component(event, component)
                except Exception as exc:
                    media_ref = component.url or component.file
                    expired_qq_media = (
                        isinstance(component, Image)
                        and isinstance(media_ref, str)
                        and urlsplit(media_ref).hostname == "gxh.vip.qq.com"
                        and "HTTP status code: 404" in str(exc)
                    )
                    if expired_qq_media:
                        for container in (event.get_messages(),):
                            if component in container:
                                container.remove(component)
                        for container in event.get_messages():
                            if isinstance(container, Reply) and component in (
                                container.chain or ()
                            ):
                                container.chain = [
                                    item
                                    for item in container.chain
                                    if item is not component
                                ]
                        logger.info(
                            "Dropped expired QQ image attachment from gxh.vip.qq.com"
                        )
                        continue
                    logger.warning(
                        "%s processing failed for %s: %s",
                        "Image" if isinstance(component, Image) else "Voice",
                        describe_media_ref(component.url or component.file),
                        exc,
                    )
        workers = [
            asyncio.create_task(prepare_media())
            for _ in range(min(4, len(media_components)))
        ]
        try:
            await asyncio.gather(*workers)
        finally:
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

        # STT
        if self.stt_settings.get("enable", False) and not defer_audio:
            # TODO: 独立
            ctx = self.plugin_manager.context
            stt_provider = await ctx.get_using_stt_provider_async(
                event.unified_msg_origin
            )
            if not stt_provider:
                logger.warning(
                    f"Session {event.unified_msg_origin} has no speech-to-text "
                    "provider configured.",
                )
                return

            async def _stt_record(record_comp: Record, is_reply: bool = False):
                """对单个 Record 组件执行语音转文本，成功返回 Plain，失败返回 None。"""
                prefix = "referenced " if is_reply else ""
                try:
                    path = await record_comp.convert_to_file_path()
                except Exception as e:
                    logger.warning(f"Failed to resolve the {prefix}voice path: {e}")
                    return None

                retry = 5
                for i in range(retry):
                    try:
                        result = await stt_provider.get_text(audio_url=path)
                        if result:
                            suffix = " (referenced message)" if is_reply else ""
                            logger.info(f"Speech-to-text{suffix} result: " + result)
                            return Plain(result)
                        break
                    except FileNotFoundError:
                        # napcat workaround: file may not be ready immediately
                        logger.debug(
                            f"File is not ready ({path}); retrying {i + 1}/{retry}."
                        )
                        await asyncio.sleep(0.5)
                        continue
                    except (ASRSubmissionRejected, ASRTaskExpired, ValueError) as e:
                        outcome = (
                            "rejected"
                            if isinstance(e, ASRSubmissionRejected)
                            else (
                                "expired" if isinstance(e, ASRTaskExpired) else "failed"
                            )
                        )
                        event.set_extra(
                            "_stt_error",
                            {"outcome": outcome, "reason": type(e).__name__},
                        )
                        suffix = " (referenced message)" if is_reply else ""
                        logger.warning(
                            "Speech-to-text%s unavailable (%s: %s).",
                            suffix,
                            outcome,
                            type(e).__name__,
                        )
                        break
                    except Exception as e:
                        logger.error(traceback.format_exc())
                        suffix = " (referenced message)" if is_reply else ""
                        logger.error(f"Speech-to-text{suffix} failed: {e}")
                        break
                return None

            message_chain = event.get_messages()
            for idx, component in enumerate(message_chain):
                if isinstance(component, Record):
                    plain_comp = await _stt_record(component)
                    if plain_comp:
                        message_chain[idx] = plain_comp
                        event.message_str += plain_comp.text
                        event.message_obj.message_str += plain_comp.text

            # Also STT for Record components inside Reply chains
            for component in event.get_messages():
                if (
                    isinstance(component, Reply)
                    and component.chain
                    and not source_quotes
                ):
                    for idx, reply_comp in enumerate(component.chain):
                        if isinstance(reply_comp, Record):
                            plain_comp = await _stt_record(reply_comp, is_reply=True)
                            if plain_comp:
                                component.chain[idx] = plain_comp
                                event.message_str += plain_comp.text
                                event.message_obj.message_str += plain_comp.text
