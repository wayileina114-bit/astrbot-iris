"""Scoped settings for the original companion dashboard."""

import json
from copy import deepcopy
from datetime import time
from hashlib import sha256

from astrbot.core.provider.provider import (
    EmbeddingProvider,
    Provider,
    RerankProvider,
    TTSProvider,
)
from astrbot.dashboard.services.config_service import validate_config

SECTIONS = {
    "memory": (
        "capability_activation.memory",
        "memory.memory_summary.enabled",
        "memory.memory_summary.private_provider_id",
        "memory.memory_summary.group_provider_id",
        "memory.memory_summary.provider_id",
        "memory.retrieval.embedding_enabled",
        "memory.retrieval.embedding_provider_id",
        "memory.retrieval.rerank_provider_id",
        "proactive.enabled",
        "proactive.provider_id",
        "proactive.allow_friends",
        "proactive.allow_groups",
        "proactive.life_enabled",
        "proactive.life_provider_id",
        "proactive.life_allow_web_explore",
        "proactive.life_allow_pixiv_explore",
        "proactive.life_allow_self_drawing",
        "proactive.life_allow_qzone_draft",
        "proactive.life_allow_journal",
        "proactive.life_inject_into_chat",
        "proactive.life_daily_action_limit",
        "proactive.life_weather_city",
        "proactive.life_seed_interests",
    ),
    "drawing": (
        "capability_activation.drawing",
        "drawing.router_config.chain_text2img",
        "drawing.router_config.chain_selfie",
        "drawing.optimizer_config.enable_optimizer",
        "drawing.optimizer_config.astrbot_provider_id",
    ),
    "media": (
        "capability_activation.video",
        "video.enabled",
        "video.mode",
        "video.video_caption_provider_id",
        "video.video_caption_frame_count",
        "video.video_caption_use_current_question",
        "capability_activation.voice",
        "voice.tts_provider_id",
    ),
    "qzone": (
        "capability_activation.qzone",
        "qzone.life_publish.enabled",
        "qzone.life_publish.mode",
        "qzone.llm.post_provider_id",
        "qzone.llm.news_provider_id",
        "qzone.llm.comment_provider_id",
        "qzone.llm.comment_judgment_provider_id",
        "qzone.llm.comment_reasoning_provider_id",
        "qzone.llm.comment_execution_provider_id",
        "qzone.llm.reply_provider_id",
    ),
    "memes": (
        "capability_activation.expression.meme",
        "expression.meme.semantic.enabled",
        "expression.meme.semantic.vision_provider_id",
        "expression.meme.semantic.embedding_provider_id",
        "expression.meme.generation.awareness.enabled",
        "expression.meme.generation.awareness.provider_id",
    ),
    "groups": (
        "capability_activation.group_signin",
        "group_signin.notify_on_success",
        "group_signin.daily_report_time",
        "capability_activation.likes",
        "capability_activation.poke",
        "capability_activation.search",
        "capability_activation.pixiv",
        "capability_activation.parser",
    ),
}

_VISUAL = {
    "video.video_caption_provider_id",
    "expression.meme.semantic.vision_provider_id",
    "expression.meme.generation.awareness.provider_id",
}
_LABELS = {
    "memory.memory_summary.provider_id": "通用记忆整理模型",
    "memory.memory_summary.private_provider_id": "私聊记忆整理模型",
    "memory.memory_summary.group_provider_id": "群聊记忆整理模型",
    "proactive.enabled": "主动思考",
    "proactive.provider_id": "主动思考模型",
    "proactive.allow_friends": "允许在私聊主动发起",
    "proactive.allow_groups": "允许在群聊主动发起",
    "video.enabled": "理解收到的视频",
    "video.video_caption_frame_count": "兜底抽帧数量",
    "qzone.life_publish.enabled": "定时写说说",
    "expression.meme.semantic.enabled": "表情语义索引",
    "expression.meme.generation.awareness.enabled": "表情感知",
    "expression.meme.generation.awareness.provider_id": "表情感知模型",
}


def fields(config, section):
    """Resolve only the declared editable fields in the active schema."""
    schema = getattr(config, "schema", {})
    for path in SECTIONS[section]:
        values = config
        meta = {"items": schema}
        for key in path.split("."):
            meta = meta["items"][key]
            values = values.get(key, {})
        if meta["type"] == "int":
            meta = {"min": 1, **meta}
        value = values if not isinstance(values, dict) else meta.get("default")
        yield path, meta, value
    if section == "drawing":
        # The row index is covered by the revision. Credentials never enter the projection.
        providers = config.get("drawing", {}).get("providers", [])
        template = schema["drawing"]["items"]["providers"]["templates"]
        for index, node in enumerate(providers):
            declared = template.get(node.get("__template_key"), {}).get("items", {})
            if "model" in declared and isinstance(node.get("model"), str):
                label = node.get("id") or str(index + 1)
                yield (
                    f"drawing.providers.{index}.model",
                    {**declared["model"], "description": f"{label} · 生图模型"},
                    node["model"],
                )


def choices(context, path, meta):
    """Use only registered providers with the required input or output type."""
    selector = meta.get("_special", "")
    if (
        selector.startswith("select_provider")
        or path in _VISUAL
        or path.endswith("_provider_id")
        or path == "proactive.provider_id"
    ):
        required = (
            EmbeddingProvider
            if path.endswith("embedding_provider_id")
            else RerankProvider
            if path.endswith("rerank_provider_id")
            else TTSProvider
            if path == "voice.tts_provider_id"
            else Provider
        )
        return [
            {
                "value": identity,
                "label": f"{provider.get_model() or identity} · {identity}",
            }
            for identity, provider in context.provider_manager.inst_map.items()
            if isinstance(provider, required)
            and (
                path not in _VISUAL
                or not provider.provider_config.get("modalities")
                or "image" in (provider.provider_config.get("modalities") or [])
            )
        ]
    return None


def snapshot(context, config, section):
    """Expose the section's editable values and a revision without secrets."""
    projection = []
    for path, meta, value in fields(config, section):
        providers = choices(context, path, meta)
        options = meta.get("options")
        kind = (
            "provider"
            if providers is not None
            else "select"
            if options
            else meta["type"]
        )
        projection.append(
            {
                "path": path,
                "label": _LABELS.get(path) or meta.get("description", path),
                "hint": meta.get("hint", ""),
                "type": kind,
                "value": value,
                "choices": ([{"value": "", "label": "按默认规则"}] + providers)
                if providers is not None
                else [{"value": value, "label": value} for value in options or []],
                **({"min": meta["min"]} if kind == "int" else {}),
            }
        )
    return {
        "state": "available",
        "section": section,
        "fields": projection,
        "revision": sha256(
            json.dumps(projection, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest(),
    }


def merge_changes(context, config, section, changes):
    """Validate through AstrBot's config validator and preserve other values."""
    definitions = {path: (meta, old) for path, meta, old in fields(config, section)}
    if not changes or not changes.keys() <= definitions.keys():
        raise ValueError("Invalid settings fields")
    merged = deepcopy(dict(config))
    for path, value in changes.items():
        meta, old = definitions[path]
        if type(value) is not {"bool": bool, "int": int, "string": str}[meta["type"]]:
            raise ValueError("Invalid settings value")
        if meta["type"] == "int" and value < meta["min"]:
            raise ValueError(f"{path} must be at least {meta['min']}")
        if path.startswith("drawing.providers.") and not value.strip():
            raise ValueError("Drawing model cannot be blank")
        if value == old:
            continue
        available = choices(context, path, meta)
        if (
            available is not None
            and value
            and value not in {row["value"] for row in available}
        ):
            raise ValueError("Selected provider is unavailable")
        if meta.get("options") and value not in meta["options"]:
            raise ValueError("Invalid settings option")
        if path == "group_signin.daily_report_time" and value:
            if len(value) != 5 or time.fromisoformat(value).strftime("%H:%M") != value:
                raise ValueError("Invalid group report time")
        if path.startswith("drawing.router_config.chain_"):
            nodes = {node.get("id") for node in config["drawing"]["providers"]}
            route = {item.strip() for item in value.split(",") if item.strip()}
            if not route or not route <= nodes:
                raise ValueError("Invalid drawing route")
        errors, checked = validate_config(
            {"value": value}, {"value": meta}, is_core=False
        )
        if errors:
            raise ValueError("Invalid settings value")
        parent = merged
        keys = path.split(".")
        for key in keys[:-1]:
            parent = parent[int(key)] if isinstance(parent, list) else parent[key]
        parent[keys[-1]] = checked["value"]
    return merged
