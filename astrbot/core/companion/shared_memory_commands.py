"""Explicit sender-authorized sharing of memory summaries."""

import re

from astrbot.core.star.filter.custom_filter import CustomFilter

from .command_input import prepare_command_input

SHARED_MEMORY_COMMAND = re.compile(r"^/(?:互通记忆|撤销互通)(?:\s|$)")


class SharedMemoryCommandFilter(CustomFilter):
    """Match the literal command before wake-prefix rewriting."""

    def filter(self, event, cfg):
        return event.get_platform_name() == "aiocqhttp" and bool(
            SHARED_MEMORY_COMMAND.match(event.message_obj.message_str.strip())
        )


async def run_shared_memory_command(notes, event):
    """Apply a literal share, update, or revocation through the original host."""
    original = event.message_obj.message_str.strip()
    if not SHARED_MEMORY_COMMAND.match(original):
        return
    event.stop_event()
    command, *arguments = original.split(maxsplit=1)
    value = arguments[0] if arguments else ""
    group = ""
    if command == "/互通记忆" and value.startswith(("群:", "群：")):
        target, *remaining = value.split(maxsplit=1)
        value = remaining[0] if remaining else ""
        group = target[2:]
        if re.fullmatch(r"[1-9][0-9]*", group) is None:
            await event.send(event.plain_result("请在群:后填写完整群号。"))
            return
    title_and_summary = value.split(maxsplit=1)
    if command == "/撤销互通" and re.fullmatch(r"[a-f0-9]{64}", value):
        options = {"revoke": value}
    elif command == "/互通记忆" and len(title_and_summary) == 2:
        title, content = title_and_summary
        options = {"title": title, "content": content, "group": group}
    else:
        await event.send(
            event.plain_result(
                "用法：/互通记忆 [群:群号] 标题 摘要，或 /撤销互通 编号。"
            )
        )
        return
    try:
        if await prepare_command_input(notes.context, event) is None:
            return
        result = await notes.share(
            event, event.get_extra("_companion_prepared"), **options
        )
    except ValueError:
        result = {"ok": False}
    if not notes.current(event):
        return
    message = "本次没有更改共享记忆。"
    if result["ok"]:
        if "revoke" in options:
            message = "已撤销共享。"
        else:
            target = f"你与猫猫的私聊及群 {group}" if group else "你与猫猫的私聊"
            message = (
                f"已保存共享摘要，仅供{target}中的你召回。编号 {result['memory_id']}"
            )
    await event.send(event.plain_result(message))
