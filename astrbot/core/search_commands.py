"""Direct user search commands using the host's native HostSearch owner."""

import json

from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform_state import PlatformSendBlocked


def _render_result_text(payload: dict) -> str:
    result = payload.get("result")
    if not isinstance(result, dict):
        return ""
    parts: list[str] = []
    for block in result.get("content") or ():
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(text)
    return "\n\n".join(parts).strip()


def _split_chunks(text: str, chunk_size: int, should_chunk: bool) -> list[str]:
    if not text:
        return []
    if not should_chunk or len(text) <= chunk_size:
        return [text[:chunk_size]] if not should_chunk and len(text) > chunk_size else [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= chunk_size:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, chunk_size)
        if cut < chunk_size // 2:
            cut = chunk_size
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return [c for c in chunks if c]


async def run_search_command(search, event, query):
    """Execute a manual search command through HostSearch without a model call.

    Args:
        search: Current native search owner under the original plugin lifecycle.
        event: Actual prepared host message event.
        query: Raw user command argument string.

    Returns:
        Structured state dictionary describing delivery or rejection.
    """
    if search is None or await search._authorized(event) is None:
        return {"state": "permission_denied"}
    cleaned = query.strip() if isinstance(query, str) else ""
    if not cleaned:
        try:
            await event.send(MessageChain([Plain("请提供要搜索的关键词或公开网页链接。")]))
        except PlatformSendBlocked:
            return {"state": "permission_denied"}
        return {"state": "invalid_arguments"}
    if cleaned.startswith(("http://", "https://")) and " " not in cleaned:
        result = await search.read(event, "extract", {"url": cleaned}, for_model=False)
    else:
        result = await search.read(
            event, "search", {"query": cleaned, "max_results": 5}, for_model=False
        )
    first_text = ""
    if result.content and hasattr(result.content[0], "text"):
        first_text = result.content[0].text or ""
    try:
        payload = json.loads(first_text) if first_text else {}
    except ValueError:
        payload = {}
    state = payload.get("state", "unavailable")
    if state != "available":
        notice = {
            "permission_denied": "当前搜索权限或来源不可用。",
            "invalid_arguments": "搜索参数或链接格式无效。",
            "unavailable": "暂时无法获取搜索结果，请稍后再试。",
        }.get(state, "暂时无法获取搜索结果。")
        try:
            await event.send(MessageChain([Plain(notice)]))
        except PlatformSendBlocked:
            return {"state": "permission_denied"}
        return {"state": state}
    settings = search._settings() or {}
    chunk_size = int(settings.get("command_result_chunk_size", 4000))
    is_group = bool(event.get_group_id())
    should_chunk = bool(
        settings.get("chunk_group_command_results", False)
        if is_group
        else settings.get("chunk_private_command_results", True)
    )
    text = _render_result_text(payload) or "未找到相关公开搜索结果。"
    chunks = _split_chunks(text, chunk_size, should_chunk)
    image_components: list[Image] = []
    if result.image_resources:
        companion_images = getattr(search.context, "companion_images", None)
        if companion_images is not None:
            for resource in result.image_resources.values():
                try:
                    body, _mime, _dims = await companion_images._disk(
                        companion_images._read, resource.path, resource.sha256
                    )
                    image_components.append(Image.fromBytes(body))
                except (ValueError, OSError):
                    continue
    if await search._authorized(event) is None:
        return {"state": "permission_denied"}
    try:
        for idx, chunk in enumerate(chunks):
            chain_items = [Plain(chunk)]
            if idx == len(chunks) - 1 and image_components:
                chain_items.extend(image_components)
            await event.send(MessageChain(chain_items))
    except PlatformSendBlocked:
        return {"state": "permission_denied"}
    return {"state": "acknowledged", "chunks": len(chunks)}
