"""Administrator group sign-in commands retain original host admission/delivery."""


async def _reply(event, text):
    await event.send(event.plain_result(text))


async def run_group_signin_command(service, schedules, event, query):
    """Handle /打卡 admin commands using HostGroupSignin and HostGroupSigninSchedule.

    Args:
        service: Active HostGroupSignin owner.
        schedules: Active HostGroupSigninSchedule owner.
        event: Actual original command/administrator-filter-selected event.
        query: Original parsed rest of the command, preserving explicit targets.

    Returns:
        The actual technical result, independently of status-message delivery.
    """
    if service is None or not event.is_admin():
        return {"state": "permission_denied"}
    raw = str(query or "").strip()
    parts = raw.split()
    if not parts:
        group = str(event.get_group_id() or "").strip()
        if not group:
            result = {"state": "invalid_arguments"}
            await _reply(event, "请在群聊中执行或指定群号。")
            return result
        result = await service.send(event, group)
        labels = {
            "acknowledged": "✅ 打卡成功",
            "already_signed": "今天已经打过卡啦。",
            "rejected": "平台拒绝了本次打卡，未计为成功。",
            "unknown": "打卡回执未确认，未计为成功，也未自动重试。",
            "permission_denied": "当前无法执行群打卡。",
        }
        await _reply(event, labels.get(result.get("state"), "群打卡未能完成。"))
        return result
    sub = parts[0].lower()
    if sub in {"定时", "add", "schedule"}:
        if schedules is None or len(parts) < 2:
            await _reply(event, "用法：/打卡 定时 HH:MM [群号...]")
            return {"state": "invalid_arguments"}
        clock = parts[1]
        groups = parts[2:] or ([str(event.get_group_id())] if event.get_group_id() else [])
        result = await schedules.add(event, clock, groups)
        if result.get("state") == "available":
            await _reply(event, f"已设置定时打卡 {clock}：{', '.join(result.get('added', []))}")
        else:
            await _reply(event, "设置定时打卡失败，请检查时间和群号。")
        return result
    if sub in {"列表", "list"}:
        if schedules is None:
            return {"state": "permission_denied"}
        result = await schedules.list(event)
        if result.get("state") != "available":
            await _reply(event, "暂时无法读取定时打卡列表。")
            return result
        items = result.get("schedules") or []
        lines = ["当前定时打卡列表："] + [
            f"- 群 {item['group_id']} ({item['time']}) [{item['status']}]"
            for item in items
        ]
        if len(lines) == 1:
            lines.append("（空）")
        await _reply(event, "\n".join(lines))
        return result
    if sub in {"删除", "取消", "remove", "del"}:
        if schedules is None:
            return {"state": "permission_denied"}
        groups = parts[1:] or ([str(event.get_group_id())] if event.get_group_id() else [])
        result = await schedules.remove(event, groups)
        if result.get("state") == "available":
            await _reply(event, f"已移除定时打卡：{', '.join(result.get('removed', [])) or '无'}")
        else:
            await _reply(event, "移除定时打卡失败。")
        return result
    if sub in {"批量", "全部", "batch"}:
        if schedules is None:
            return {"state": "permission_denied"}
        result = await schedules.batch(event)
        if result.get("state") == "available":
            await _reply(
                event,
                f"批量打卡完成：成功 {result['acknowledged']}，已打卡 {result['already_signed']}，拒绝 {result['rejected']}，不明 {result['unknown']}。",
            )
        else:
            await _reply(event, "批量打卡未能执行。")
        return result
    if sub in {"统计", "stats"}:
        result = await service.stats(event)
        if result.get("state") == "available":
            today, total = result["today"], result["total"]
            await _reply(
                event,
                f"今日打卡：成功 {today['acknowledged']}，拒绝 {today['rejected']}，回执不明 {today['unknown']}\n"
                f"累计打卡：成功 {total['acknowledged']}，拒绝 {total['rejected']}，回执不明 {total['unknown']}",
            )
        else:
            await _reply(event, "暂时无法读取打卡统计。")
        return result
    if sub.isascii() and sub.isdigit():
        result = await service.send(event, sub)
        labels = {
            "acknowledged": "✅ 打卡成功",
            "already_signed": "今天已经打过卡啦。",
            "rejected": "平台拒绝了本次打卡，未计为成功。",
            "unknown": "打卡回执未确认，未计为成功，也未自动重试。",
        }
        await _reply(event, labels.get(result.get("state"), "群打卡未能完成。"))
        return result
    await _reply(event, "参数无效，支持：/打卡 [群号 | 定时 | 列表 | 删除 | 批量 | 统计]")
    return {"state": "invalid_arguments"}
