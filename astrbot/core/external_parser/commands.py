"""Administrator enable/disable commands for per-window native link parsing."""

import copy
from collections.abc import Mapping

from astrbot.core.companion.command_input import prepare_command_input
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import bind_outgoing_send_authority
from astrbot.core.platform_state import PlatformSendBlocked


async def run_parser_control_command(parser, event):
    """Toggle link parsing in the current window with atomic configuration update."""
    event.stop_event()
    if parser is None or not event.is_admin():
        return {"state": "permission_denied"}
    prepared = await prepare_command_input(parser.context, event)
    if prepared is None:
        return {"state": "permission_denied"}
    context = parser.context
    configuration = getattr(context, "companion_configuration", None)
    if not isinstance(configuration, Mapping) or not isinstance(
        configuration.get("parser"), Mapping
    ):
        return {"state": "permission_denied"}
    text = (event.message_str or "").strip()
    if "开启解析" in text:
        action = "enable"
    elif "关闭解析" in text:
        action = "disable"
    else:
        return {"state": "invalid_arguments"}
    if not capability_enabled(configuration, "parser"):
        return {"state": "permission_denied"}
    origin = str(event.unified_msg_origin)
    original = copy.deepcopy(dict(configuration["parser"]))
    blacklist = list(original.get("blacklist", []) or [])
    whitelist = list(original.get("whitelist", []) or [])

    def current_owner() -> bool:
        live = getattr(context, "companion_configuration", None)
        return (
            not parser._closed
            and parser._active
            and getattr(context, "companion_parser", None) is parser
            and getattr(context, "companion_hooks", None) is parser.hooks
            and parser.hooks.active
            and isinstance(live, Mapping)
            and capability_enabled(live, "parser")
            and event.is_admin()
        )

    if not current_owner():
        return {"state": "permission_denied"}

    updated = copy.deepcopy(original)
    if action == "enable":
        updated["blacklist"] = [item for item in blacklist if item != origin]
        if whitelist and origin not in whitelist:
            updated["whitelist"] = [*whitelist, origin]
    else:
        if origin not in blacklist:
            updated["blacklist"] = [*blacklist, origin]
        if whitelist:
            updated["whitelist"] = [item for item in whitelist if item != origin]

    state = "updated"
    if hasattr(configuration, "compare_update_fields_async"):
        changed = await configuration.compare_update_fields_async(
            {"parser": updated}, expected={"parser": original}, guard=current_owner
        )
        state = "updated" if changed else "conflict"
    else:
        if not current_owner():
            return {"state": "permission_denied"}
        configuration["parser"] = updated
        if hasattr(configuration, "save_config"):
            configuration.save_config()

    reply = {
        "updated": "已为当前会话开启链接解析。"
        if action == "enable"
        else "已为当前会话关闭链接解析。",
        "conflict": "配置已变更，请重试。",
    }.get(state, "当前解析设置未更改。")

    async def final_authority():
        if not current_owner():
            raise PlatformSendBlocked("Parser control authority changed")
        await parser.sources.before_send(event)

    try:
        with bind_outgoing_send_authority(final_authority):
            await event.send(MessageChain([Plain(reply)]))
    except PlatformSendBlocked:
        return {"state": "permission_denied"}
    return {"state": state, "action": action}
