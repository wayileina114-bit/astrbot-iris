"""Read-only model assignments for the authenticated AstrBot dashboard."""

import json
from collections.abc import Mapping
from pathlib import Path

from astrbot.core.companion.settings import configured_flag
from astrbot.core.provider.entities import ProviderType
from astrbot.core.provider.rate_limit_registry import get_rate_limit_registry

_PLUGIN = "astrbot_plugin_cat_companion"
_GROUPS = {
    "memory": "记忆与总结",
    "drawing": "图像与视频创作",
    "qzone": "QQ 空间",
    "video": "视频理解",
    "voice": "语音合成",
    "proactive": "主动思考",
    "expression": "表情与识图",
}
_FIELD_LABELS = {
    "memory.retrieval.embedding_provider_id": "记忆向量模型",
    "memory.retrieval.rerank_provider_id": "记忆重排模型",
    "proactive.group_participation.decision_provider_id": "群聊插话决策模型",
    "proactive.group_participation.fallback_provider_id": "群聊插话兜底模型",
}
_FALLBACKS = {
    "drawing.optimizer_config.astrbot_provider_id": "跟随当前会话的对话模型",
    "proactive.provider_id": "跟随实例的主对话模型",
    "proactive.group_participation.decision_provider_id": "跟随全局默认决策模型",
    "proactive.group_participation.fallback_provider_id": "按内置轻量分类列表回退",
    "qzone.llm.post_provider_id": "跟随当前会话的对话模型",
    "qzone.llm.news_provider_id": "优先跟随写说说模型",
    "qzone.llm.comment_provider_id": "跟随当前会话的对话模型",
    "qzone.llm.comment_execution_provider_id": "优先跟随评论说说模型",
    "qzone.llm.reply_provider_id": "跟随当前会话的对话模型",
    "expression.meme.generation.emotion.llm.provider_id": "跟随当前会话的对话模型",
}
_DIRECT_MODELS = {
    "drawing.providers.model",
    "drawing.video_providers.model",
    "drawing.optimizer_config.optimizer_model",
    "video.video_caption_direct_model",
    "expression.meme.decision_service.model",
}


def _name(value):
    """Limit a display label to a nonempty single-line string."""
    return value.strip()[:300] if isinstance(value, str) and value.isprintable() else ""


def _assignments(values, schema, *, companion, path=(), emit_path=(), slot=""):
    """Visit declared model fields without serializing surrounding configuration."""
    out_prefix = emit_path or path
    for key, meta in schema.items():
        if not isinstance(meta, Mapping):
            continue
        value = values.get(key)
        nested = (*path, key)
        emit_nested = (*out_prefix, key)
        key_path = ".".join(nested)
        emitted_key_path = ".".join(emit_nested)
        kind = meta.get("type")
        if kind == "object":
            if isinstance(value, Mapping) or companion:
                yield from _assignments(
                    value if isinstance(value, Mapping) else {},
                    meta.get("items", {}),
                    companion=companion,
                    path=nested,
                    emit_path=emit_nested,
                    slot=slot,
                )
        elif kind == "template_list" and isinstance(value, list):
            for index, item in enumerate(value):
                if not isinstance(item, Mapping):
                    continue
                template = _name(item.get("__template_key") or item.get("template"))
                fields = meta.get("templates", {}).get(template, {}).get("items", {})
                yield from _assignments(
                    item,
                    fields,
                    companion=companion,
                    path=nested,
                    emit_path=(*emit_nested, str(index)),
                    slot=_name(item.get("id")),
                )
        elif kind == "string":
            if (
                companion
                and path == ("drawing", "optimizer_config")
                and key
                in {
                    "astrbot_provider_id",
                    "optimizer_model",
                }
            ):
                uses_host = configured_flag(
                    {"optimizer_config": values},
                    "optimizer_config",
                    "use_astrbot_provider",
                    False,
                )
                if uses_host != (key == "astrbot_provider_id"):
                    continue
            special = meta.get("_special")
            selector = isinstance(special, str) and (
                special == "select_provider" or special.startswith("select_provider_")
            )
            if not (
                selector
                or companion
                and (key_path in _FIELD_LABELS or key_path in _DIRECT_MODELS)
            ):
                continue
            label = _FIELD_LABELS.get(key_path) or _name(meta.get("description")) or key
            yield (
                path[0] if path else "",
                {
                    "path": emitted_key_path,
                    "task": f"{slot} · {label}" if slot else label,
                    "value": _name(value),
                    "kind": "direct"
                    if key_path in _DIRECT_MODELS and companion
                    else "provider",
                },
            )


async def read_model_routes(context, companion_config):
    """Project only provider IDs, model names, and declared assignments."""
    manager = context.provider_manager
    cooldown_registry = get_rate_limit_registry()
    providers = {}
    for config in getattr(manager, "providers_config", ()):
        if not isinstance(config, Mapping) or not (identity := _name(config.get("id"))):
            continue
        providers[identity] = {
            "id": identity,
            "model": _name(config.get("model")),
            "adapter": _name(config.get("type")),
            "state": "unloaded" if config.get("enable", True) else "disabled",
            "cooldown_remaining_s": round(
                cooldown_registry.cooldown_remaining(identity), 1
            ),
        }
    for identity, provider in getattr(manager, "inst_map", {}).items():
        clean_id = _name(identity)
        if not clean_id:
            continue
        config = provider.provider_config
        providers[clean_id] = {
            "id": clean_id,
            "model": _name(provider.get_model()) or _name(config.get("model")),
            "adapter": _name(config.get("type")),
            "state": "loaded",
            "cooldown_remaining_s": round(
                cooldown_registry.cooldown_remaining(clean_id), 1
            ),
        }
    defaults = []
    for kind, label in (
        (ProviderType.CHAT_COMPLETION, "主对话"),
        (ProviderType.SPEECH_TO_TEXT, "语音识别"),
        (ProviderType.TEXT_TO_SPEECH, "语音合成"),
        (ProviderType.DECISION, "决策"),
    ):
        provider = await manager.get_using_provider_async(kind)
        identity = (
            _name(provider.provider_config.get("id")) if provider is not None else ""
        )
        defaults.append(
            {
                "task": label,
                "provider": identity,
                "model": providers.get(identity, {}).get("model", ""),
                "state": "loaded" if provider is not None else "automatic",
            }
        )
    schema = getattr(companion_config, "schema", None)
    if not isinstance(schema, Mapping):
        schema = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "resources"
                / "companion_schema.json"
            ).read_text(encoding="utf-8")
        )
    configs = [
        (_PLUGIN, "猫猫陪伴", companion_config, schema, True),
        *(
            (
                star.name,
                star.display_name or star.name,
                star.config,
                getattr(star.config, "schema", {}),
                star.activated,
            )
            for star in context.get_all_stars()
            if star.name and star.name != _PLUGIN and isinstance(star.config, Mapping)
        ),
    ]
    groups = {}
    for plugin, title, values, schema, active in configs:
        for namespace, row in _assignments(
            values, schema or {}, companion=plugin == _PLUGIN
        ):
            group_title = _GROUPS.get(namespace, title) if plugin == _PLUGIN else title
            group = groups.setdefault(
                (plugin, group_title),
                {
                    "name": group_title,
                    "plugin": title,
                    "active": active,
                    "routes": [],
                },
            )
            value = row.pop("value")
            direct = row["kind"] == "direct"
            details = providers.get(value, {}) if not direct else {}
            row.update(
                {
                    "provider": "" if direct else value,
                    "model": value if direct else details.get("model", ""),
                    "state": (
                        "automatic"
                        if not value
                        else "direct"
                        if direct
                        else details.get("state", "missing")
                    ),
                    "note": _FALLBACKS.get(row["path"], "按该功能的默认规则选择")
                    if not value
                    else "",
                }
            )
            group["routes"].append(row)
        if plugin == "astrbot_plugin_gemini_reborn":
            model_filter = _name(values.get("modelFilter"))
            groups[plugin, title] = {
                "name": title,
                "plugin": title,
                "active": active and values.get("enabled", True),
                "routes": [
                    {
                        "task": "生效模型范围",
                        "path": "modelFilter",
                        "provider": "",
                        "model": model_filter,
                        "kind": "filter",
                        "state": "filter" if model_filter else "all_models",
                        "note": "按模型名匹配" if model_filter else "模型名不限",
                    }
                ],
            }
    from astrbot.core.companion.participation import get_last_participation_diagnostic

    last_diag = get_last_participation_diagnostic()
    participation_diag = (
        {
            "status": "observed",
            **{k:last_diag.get(k) for k in ("outcome","final_decision","final_reason","final_model","attempt_error_category","abort_error_category","scope_kind","observed_at")},
            "decision": last_diag.get("decision"),
            "reason": last_diag.get("reason"),
            "error_category": last_diag.get("error_category"),
            "model": last_diag.get("model"),
            "elapsed_ms": last_diag.get("elapsed_ms"),
            "local_branch": bool(last_diag.get("local_branch")),
            "decision_calls": int(last_diag.get("decision_calls") or 0),
            "fallback_calls": int(last_diag.get("fallback_calls") or 0),
        }
        if last_diag
        else {"status": "unobserved"}
    )
    return {
        "state": "available",
        "defaults": defaults,
        "groups": list(groups.values()),
        "providers": sorted(providers.values(), key=lambda row: row["id"].casefold()),
        "participation_diagnostic": participation_diag,
    }
