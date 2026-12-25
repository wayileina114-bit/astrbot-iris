"""Apply cards only to delivery copies, preserving provider inputs and history."""

import re
import weakref
from contextvars import ContextVar

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.utils.stream_text import StreamTextBuffer

from .lecture import LECTURE_PROMPT
from .renderer import CardRenderer

STATUS_TYPES = {
    "break",
    "reasoning",
    "audio_chunk",
    "tool_call",
    "agent_stats",
    "content_blocked",
    "generation_error",
}


class AnswerCardDelivery:
    def __init__(self, context, config):
        self.context = context
        self.config = config
        self.renderer = CardRenderer(config)
        self._events = weakref.WeakSet()
        self._active = True

    def enabled(self):
        """Read the live presentation activation without caching it."""
        configuration = getattr(self.context, "companion_configuration", {})
        settings = configuration.get("presentation", {}).get("answer_card", self.config)
        if not self._active or not settings.get("enabled", True):
            return False
        self.renderer.config = settings
        return capability_enabled(configuration, "presentation.answer_card")

    async def render_explicit(self, content):
        try:
            return [
                Image.fromBytes(page) for page in await self.renderer.render(content)
            ]
        except Exception as exc:
            logger.warning(
                "Explicit answer card rendering failed (%s: %s).",
                type(exc).__name__,
                str(exc).strip().splitlines()[0][:200] if str(exc).strip() else "",
            )
            return []

    async def transform_chain(self, message: MessageChain) -> MessageChain:
        """Render contiguous text on a copy and preserve media/mention ordering.

        Args:
            message: Outgoing chain, which remains unchanged.

        Returns:
            A delivery-only copy, or the original chain when no rendering is needed.
        """
        if not self.enabled() or message.type in STATUS_TYPES:
            return message
        output = []
        index = 0
        changed = False
        while index < len(message.chain):
            component = message.chain[index]
            if not isinstance(component, Plain):
                output.append(component)
                index += 1
                continue
            start = index
            texts = []
            while index < len(message.chain) and isinstance(
                message.chain[index], Plain
            ):
                texts.append(message.chain[index].text)
                index += 1
            text = "".join(texts)
            if not self.renderer.should_render(text):
                output.extend(message.chain[start:index])
                continue
            try:
                pages = await self.renderer.render(text)
            except Exception as exc:
                logger.warning(
                    "Answer card rendering failed (%s: %s); sending original text.",
                    type(exc).__name__,
                    str(exc).strip().splitlines()[0][:200] if str(exc).strip() else "",
                )
                pages = []
            if not pages:
                fallback = self.renderer.as_plain_text(text)
                if fallback == text:
                    output.extend(message.chain[start:index])
                else:
                    output.append(Plain(fallback))
                    changed = True
                continue
            output.extend(Image.fromBytes(page) for page in pages)
            # Preserve actionable URLs; an image cannot carry clickable links.
            links = list(
                dict.fromkeys(
                    re.findall(
                        r"https?://[^\s<>\]\)]+", self.renderer.as_plain_text(text)
                    )
                )
            )
            if links:
                output.append(Plain("相关链接：\n" + "\n".join(links)))
            changed = True
        return message.derive(output) if changed else message

    async def transform_stream(self, stream):
        """Keep casual paragraphs streaming; collect rich sections before rendering.

        Args:
            stream: Platform-visible model chunks, after participation filtering.

        Yields:
            Presentation chains without modifying the model's original chunks.
        """
        buffer = StreamTextBuffer()
        rich_parts = []
        iterator = stream.__aiter__()
        try:
            async for message in iterator:
                if message.type in STATUS_TYPES:
                    if message.type == "content_blocked":
                        buffer = StreamTextBuffer()
                        rich_parts.clear()
                    if message.type in {"break", "generation_error"}:
                        text = "".join([*rich_parts, *buffer.feed("", final=True)])
                        rich_parts.clear()
                        if text:
                            yield await self.transform_chain(
                                MessageChain([Plain(text)])
                            )
                    yield message
                    continue
                for component in message.chain:
                    if not isinstance(component, Plain):
                        text = "".join([*rich_parts, *buffer.feed("", final=True)])
                        rich_parts.clear()
                        if text:
                            yield await self.transform_chain(
                                message.derive([Plain(text)])
                            )
                        yield message.derive([component])
                        continue
                    for paragraph in buffer.feed(component.text):
                        if not rich_parts and not self.renderer.should_render(
                            paragraph
                        ):
                            yield message.derive([Plain(paragraph)])
                            continue
                        rich_parts.append(paragraph)
                        # Preserve larger layouts, but release closed code/math blocks.
                        if re.search(r"(?m)^ {0,3}(?:`{3,}|~{3,}|\$\$)", paragraph):
                            yield await self.transform_chain(
                                message.derive([Plain("".join(rich_parts))])
                            )
                            rich_parts.clear()
            text = "".join([*rich_parts, *buffer.feed("", final=True)])
            if text:
                yield await self.transform_chain(MessageChain([Plain(text)]))
        finally:
            if hasattr(iterator, "aclose"):
                await iterator.aclose()

    async def attach_delivery_renderer(self, event: AstrMessageEvent, request):
        """Enable local lecture formatting on the main QQ reply route.

        Args:
            event: QQ event, including internally dispatched autonomous replies.
            request: Main model request whose stable prompt describes lecture cards.
        """
        if not self.enabled():
            return
        if event.get_platform_name() != "aiocqhttp":
            return
        if LECTURE_PROMPT not in (request.system_prompt or ""):
            request.system_prompt = (
                (request.system_prompt or "") + "\n\n" + LECTURE_PROMPT
            )
        if getattr(event, "_answer_card_hooks", None):
            return
        original_send = event.send
        original_stream = event.send_streaming
        streaming = ContextVar("answer_card_streaming", default=False)

        async def send(message):
            if streaming.get() or event.get_extra("answer_card_skip", False):
                return await original_send(message)
            return await original_send(await self.transform_chain(message))

        async def send_streaming(generator, use_fallback=False):
            if not self.enabled() or event.get_extra("answer_card_skip", False):
                return await original_stream(generator, use_fallback)
            token = streaming.set(True)
            transformed = self.transform_stream(generator)
            try:
                return await original_stream(transformed, use_fallback)
            finally:
                try:
                    await transformed.aclose()
                finally:
                    streaming.reset(token)

        event.send = send
        event.send_streaming = send_streaming
        event._answer_card_hooks = (
            self,
            original_send,
            original_stream,
            send,
            send_streaming,
        )
        self._events.add(event)

    async def close(self):
        """Restore live event methods and close only the plugin's own browser."""
        self._active = False
        for event in list(self._events):
            hooks = getattr(event, "_answer_card_hooks", None)
            if hooks and hooks[0] is self:
                _, original_send, original_stream, send, send_streaming = hooks
                if event.send is send:
                    event.send = original_send
                if event.send_streaming is send_streaming:
                    event.send_streaming = original_stream
                del event._answer_card_hooks
        self._events.clear()
        await self.renderer.close()
