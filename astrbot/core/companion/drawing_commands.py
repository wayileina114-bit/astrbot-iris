"""Original deterministic drawing-command orchestration and presentation."""

import copy

from astrbot.core.companion.life import load_chat_life_inputs
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.drawing_options import drawing_selection, edit_presets, preset_view
from astrbot.core.drawing_preferences import drawing_preferences
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain

DRAW_COMMAND = object()


async def run_drawing_command(drawing, event, command):
    """Run an explicit original command without an ordinary chat or recall call.

    Args:
        drawing: Current native drawing service over the original shared owners.
        event: Actual source-bound original command event.
        command: Locally recognized mode and complete original raw payload.

    Returns:
        Actual business receipt. Successful image delivery is not repeated as text.
    """
    try:
        conversation_id = (
            await drawing.context.conversation_manager.get_curr_conversation_id(
                event.unified_msg_origin
            )
        )
        conversation = (
            await drawing.context.conversation_manager.get_conversation(
                event.unified_msg_origin, conversation_id, include_history=False
            )
            if conversation_id
            else None
        )
        if conversation_id and (
            conversation is None or conversation.user_id != event.unified_msg_origin
        ):
            return {"state": "unavailable", "phase": "conversation"}
        cfg = drawing.context.get_config(event.unified_msg_origin)
        (
            persona,
            _definition,
            _forced,
            _special,
        ) = await drawing.context.persona_manager.resolve_selected_persona(
            umo=event.unified_msg_origin,
            conversation_persona_id=conversation.persona_id if conversation else None,
            platform_name=event.get_platform_name(),
            provider_settings=cfg.get("provider_settings", {}),
        )
        event.set_extra("_trace_persona_id", persona)
        hook = drawing.context.companion_hooks
        await hook.prepare_action(event)
        configuration = drawing.context.companion_configuration["drawing"]
        if command.get("operation") == "usage":
            result = await drawing.usage.view(event)
            if result["state"] == "available":
                text = f"今日绘图用量：已生成 {result['used']} 张，预留 {result['reserved']} 张。"
                if result["effective_limit"]:
                    text += f"\n今日额度 {result['effective_limit']} 张，剩余 {result['remaining']} 张。"
                else:
                    text += "\n当前不受每日额度限制。"
            else:
                text = "当前来源或绘图权限不可用。"
            await event.send(MessageChain([Plain(text)], type="drawing_status"))
            return result
        operation = command.get("operation")
        if operation in {
            "personas",
            "persona_select",
            "chain_select",
            "model_select",
            "optimizer_status",
            "optimizer_select",
        }:
            if (
                drawing.usage.policy(event, event.get_extra("_companion_prepared"))
                is None
                or operation not in {"personas", "optimizer_status"}
                and not event.is_admin()
            ):
                return {"state": "permission_denied"}
            candidate, description = drawing_preferences(
                configuration, operation, command.get("payload", "")
            )
            if candidate is None:
                if operation == "personas":
                    lines = ["可用绘图人设："] + [
                        f"{'👉' if row['active'] else '  '} [{row['index']}] {row['name']} ({row['persona_id']})，自拍参考图 {row['reference_count']} 张"
                        for row in description["personas"]
                    ]
                elif operation == "optimizer_status":
                    state = "已开启" if description["enabled"] else "已关闭"
                    lines = [f"绘图副脑当前状态：{state}。"]
                else:
                    lines = [f"节点 {description['node_id']} 的可用模型："] + [
                        f"{'👉' if model == description['model'] else '  '} [{index}] {model}"
                        for index, model in enumerate(description["models"])
                    ]
                    lines.append(
                        f"使用 /切换模型 {description['target']} 序号或完整名称 选择。"
                    )
                await event.send(
                    MessageChain([Plain("\n".join(lines))], type="drawing_status")
                )
                return {"state": "available", **description}
        if operation in {
            "persona_select",
            "chain_select",
            "model_select",
            "optimizer_select",
            "preset_add",
            "preset_delete",
        }:
            if (
                not event.is_admin()
                or drawing.usage.policy(event, event.get_extra("_companion_prepared"))
                is None
            ):
                return {"state": "permission_denied"}
            owner = drawing.context.companion_configuration
            if not isinstance(owner, AstrBotConfig):
                return {"state": "unavailable", "phase": "configuration_owner"}
            before = copy.deepcopy(owner["drawing"])
            if operation in {"preset_add", "preset_delete"}:
                prefixes = ["/", "!", "！", "."]
                for key in ("wake_prefix", "command_prefix", "command_prefixes"):
                    value = cfg.get(key, [])
                    prefixes.extend(
                        [value]
                        if isinstance(value, str)
                        else value
                        if isinstance(value, (list, tuple))
                        else []
                    )
                candidate, description = edit_presets(
                    before, operation, command.get("payload", ""), prefixes=prefixes
                )
            else:
                candidate, description = drawing_preferences(
                    before, operation, command.get("payload", "")
                )
            async with drawing.context.companion._feedback_transaction(
                event, event.get_extra("_companion_prepared"), [], read_only=True
            ):
                pass
            committed = await owner.compare_update_fields_async(
                {"drawing": candidate},
                expected={"drawing": before},
                guard=lambda: (
                    drawing.context.companion_configuration is owner
                    and drawing.context.companion_hooks is hook
                    and hook.active
                    and event.is_admin()
                    and drawing.usage.policy(
                        event, event.get_extra("_companion_prepared")
                    )
                    is not None
                    and event.get_extra("_companion_prepared").domain
                    == drawing.context.companion.domain(event)
                ),
            )
            if committed:
                if operation == "persona_select":
                    text = f"已切换至绘图人设「{description['name']}」，自拍参考图 {description['reference_count']} 张。"
                elif operation == "chain_select":
                    text = f"已将{description['target']}链路切换至节点：{description['node_id']}。"
                elif operation == "model_select":
                    text = f"已将{description['target']}节点 {description['node_id']} 的模型切换为：{description['model']}。"
                elif operation == "optimizer_select":
                    text = (
                        f"绘图副脑{'已开启' if description['enabled'] else '已关闭'}。"
                    )
                else:
                    label = {
                        "added": "已添加",
                        "updated": "已更新",
                        "deleted": "已删除",
                    }[description["operation"]]
                    text = f"{label}预设「{description['name']}」。"
            else:
                text = "绘图配置已发生变化，请重试。"
            await event.send(MessageChain([Plain(text)], type="drawing_status"))
            return {"state": "committed" if committed else "conflict", **description}
        if command.get("operation") == "presets":
            if drawing.usage.policy(event, event.get_extra("_companion_prepared")) is None:
                return {"state": "permission_denied"}
            result = preset_view(configuration, command.get("payload", ""))
            if result["state"] != "available":
                text = "找不到这个预设，可发送 /查看预设 查看已配置名称。"
            elif "name" in result:
                text = f"预设：{result['name']}\n{result['prompt']}"
            else:
                text = (
                    "预设列表：\n" + "\n".join(result["presets"])
                    if result["presets"]
                    else "当前没有配置绘图预设。"
                )
            await event.send(MessageChain([Plain(text)], type="drawing_status"))
            return result
        if command.get("operation") == "artists":
            result = await drawing.search_artists(event, command.get("payload", ""))
            if result["state"] == "available":
                lines = [f"找到 {result['total']} 条画师或组合资料："]
                lines.extend(
                    f"{row['name']} [{row['id']}]\n{row['prompt']}\n{row['style_desc']}\n来源：{row['source']}"
                    for row in result["results"]
                )
                lines.append("使用 --画师 完整ID 选择；用 --不用画师 跳过默认画师。")
                await event.send(
                    MessageChain([Plain("\n\n".join(lines))], type="drawing_status")
                )
            return result
        default_prompt = (
            "看着镜头微笑"
            if command["mode"] == "selfie"
            else "根据参考图生成一张自然、清晰、符合原图语义的图片。"
        )
        payload = command["payload"]
        selection = drawing_selection(payload, mode=command["mode"])
        has_prompt = bool(selection["prompt"])
        if not has_prompt:
            selection["prompt"] = default_prompt
            payload = (default_prompt + " " + payload).strip()
        preset = command.get("preset")
        preset_options = {"preset": preset} if preset else {}
        selection.update(preset_options)
        selfie_context = ""
        if command["mode"] == "selfie" and not has_prompt and not preset:
            _, life = await load_chat_life_inputs(
                drawing.context.companion.database,
                drawing.context.companion_configuration,
                context=drawing.context,
                event=event,
            )
            if life:
                selfie_context = ", ".join(
                    life[key]
                    for key in ("outfit", "location", "current_activity", "scene_note")
                    if life.get(key)
                )
            if selfie_context:
                selection["selfie_context"] = selfie_context
        if command["mode"] == "draw":
            selection["draw_command"] = True
        selection["references"] = None
        _configuration, _route, request, references = await drawing._definition(
            event, selection
        )
        if not await drawing._allowed(event, request):
            return {"state": "permission_denied"}
        if (
            not has_prompt
            and command["mode"] == "draw"
            and not request["selection"]["references"]
        ):
            return {
                "state": "not_submitted",
                "reason": "missing_prompt_or_reference",
            }
    except (ValueError, RuntimeError, OSError, KeyError, TypeError):
        return {"state": "unavailable", "phase": "preparation"}
    key = "selfie" if command["mode"] == "selfie" else "draw"
    defaults = {
        "draw": "🎨 收到灵感，正在绘制...",
        "selfie": "ℹ️ 正在为「{persona_name}」生成自拍，请稍候...",
    }
    template = (configuration.get("reply_config") or {}).get(
        key + "_pending_message"
    ) or defaults[key]
    persona_config = configuration.get("persona_config") or {}
    profile_id = persona_config.get("active_persona_id")
    profile = next(
        (
            row
            for row in persona_config.get("profiles", [])
            if row.get("id") == profile_id
        ),
        persona_config,
    )
    values = {
        "command": "自拍" if key == "selfie" else "画",
        "prompt": request["prompt"],
        "user_input": payload,
        "ref_count": len(request["selection"]["references"]) + len(references),
        "param_count": len(selection["parameters"]),
        "persona_name": profile.get("persona_name")
        or profile.get("name")
        or profile_id
        or persona,
    }
    try:
        pending = template.format_map(values)
    except (ValueError, KeyError):
        pending = template
    if pending:
        await event.send(MessageChain([Plain(pending)], type="drawing_status"))
    result = await drawing.generate(
        event,
        payload,
        mode=command["mode"],
        _entrypoint=DRAW_COMMAND,
        _selfie_context=selfie_context,
        **preset_options,
    )
    if result["state"] != "acknowledged":
        descriptions = {
            "permission_denied": "当前来源或权限已改变。",
            "unknown": "请求或发送结果尚未确认，不会自动重做。",
            "resource_unavailable": "图片已生成，完整文件暂未取回。",
            "not_submitted": "请求尚未提交。",
            "unavailable": "当前绘图配置或来源不可用。",
            "reference_unavailable": "参考图未完整取得，尚未提交生成。",
            "rejected": "绘图接口未接受本次请求。",
        }
        error = descriptions.get(result["state"], "本次绘图未完成。")
        if result.get("reason") == "nai_fallback_untranslated_cjk":
            error = "绘图副脑未能完成翻译，尚未提交给 NAI。"
        elif result.get("reason") == "daily_limit":
            error = "今日可用生图额度不足；尚未确认的生成仍占用预留额度。"
        elif (
            result["state"] == "rejected" and result.get("reason") == "content_blocked"
        ):
            error = "绘图服务拒绝了本次生成。"
        elif result["state"] == "rejected" and result.get("http_status") == 429:
            error = "绘图服务限流（HTTP 429）。"
        elif result["state"] == "unknown" and result.get("http_status") == 429:
            error = "绘图服务限流（HTTP 429），请求结果尚未确认，不会自动重做。"
        elif type(status := result.get("http_status")) is int:
            error = f"{error}（HTTP {status}）"
        template = (configuration.get("reply_config") or {}).get(
            key + "_error_message"
        ) or ("💥 自拍生成失败: {error}" if key == "selfie" else "💥 绘制失败: {error}")
        try:
            text = template.format_map(
                {**values, "error": error, "error_type": result["state"]}
            )
        except (ValueError, KeyError):
            text = template
        await event.send(MessageChain([Plain(text)], type="drawing_status"))
    elif pending := result.get("pending_count"):
        text = f"已发送 {result['image_count']} 张图，另有 {pending} 张结果未确认，不会自动重做。"
        await event.send(MessageChain([Plain(text)], type="drawing_status"))
    return result
