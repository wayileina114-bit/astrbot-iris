"""Detached candidates for explicit original persona, node and model commands."""

import copy
import re
from collections.abc import Mapping

from astrbot.core.companion.settings import configured_flag


def drawing_preferences(configuration, operation, payload):
    """Read original metadata or construct one narrowly scoped settings candidate.

    Args:
        configuration: Current original drawing configuration, never modified here.
        operation: Program-recognized original command operation.
        payload: Complete explicit selector from the actual command text.

    Returns:
        Detached candidate and public metadata, or None and metadata for local reads.
        Prompts, references and credentials remain outside the public description.

    Raises:
        ValueError: A selector or its configured target is invalid or ambiguous.
    """
    if not isinstance(configuration, Mapping) or not isinstance(payload, str):
        raise ValueError("Drawing configuration or selector is invalid")
    candidate = copy.deepcopy(dict(configuration))
    payload = payload.strip()
    if operation in {"optimizer_status", "optimizer_select"}:
        current = configured_flag(
            configuration, "optimizer_config", "enable_optimizer", False
        )
        if operation == "optimizer_status":
            if payload:
                raise ValueError("Optimizer status does not accept a selector")
            return None, {"operation": operation, "enabled": current}
        token = payload.casefold()
        if token in {"开", "开启", "启用", "打开", "on", "true", "1"}:
            enabled = True
        elif token in {"关", "关闭", "禁用", "停用", "off", "false", "0"}:
            enabled = False
        elif token in {"切换", "toggle"}:
            enabled = not current
        else:
            raise ValueError("Optimizer switch requires on, off or toggle")
        candidate.setdefault("optimizer_config", {})["enable_optimizer"] = enabled
        return candidate, {
            "operation": operation,
            "enabled": enabled,
            "changed": enabled != current,
        }
    if operation in {"personas", "persona_select"}:
        persona = candidate.get("persona_config", {})
        profiles = persona.get("profiles") or [
            {
                "id": persona.get("active_persona_id")
                or persona.get("persona_id")
                or "default",
                "persona_name": persona.get("persona_name", "默认助理"),
                "persona_base_prompt": persona.get("persona_base_prompt", ""),
                "persona_nai_prompt": persona.get("persona_nai_prompt", ""),
                "persona_ref_image": persona.get("persona_ref_image", []),
            }
        ]
        if not isinstance(profiles, list) or any(
            not isinstance(row, Mapping) or not row.get("id") for row in profiles
        ):
            raise ValueError("Configured drawing personas are invalid")
        metadata = []
        for index, row in enumerate(profiles, start=1):
            references = row.get("persona_ref_image", [])
            if isinstance(references, str):
                references = [
                    value for value in references.splitlines() if value.strip()
                ]
            metadata.append(
                {
                    "index": index,
                    "persona_id": row["id"],
                    "name": row.get("persona_name") or row.get("name") or row["id"],
                    "active": row["id"] == persona.get("active_persona_id"),
                    "reference_count": len(references),
                }
            )
        if len({row["persona_id"].casefold() for row in metadata}) != len(metadata):
            raise ValueError("Configured drawing persona IDs are ambiguous")
        if operation == "personas":
            return None, {"operation": operation, "personas": metadata}
        if not payload:
            raise ValueError("A drawing persona selector is required")
        selected_index = None
        if re.fullmatch(r"\d+", payload):
            number = int(payload)
            if 1 <= number <= len(profiles):
                selected_index = number - 1
        if selected_index is None:
            needle = payload.casefold()
            id_matches = [
                idx
                for idx, row in enumerate(metadata)
                if row["persona_id"].casefold() == needle
            ]
            if len(id_matches) == 1:
                selected_index = id_matches[0]
            else:
                name_matches = [
                    idx
                    for idx, row in enumerate(metadata)
                    if row["name"].casefold() == needle
                ]
                if len(name_matches) == 1:
                    selected_index = name_matches[0]
                elif len(name_matches) > 1:
                    raise ValueError("Drawing persona selector is ambiguous")
        if selected_index is None:
            raise ValueError("Drawing persona selector was not found")
        profile = profiles[selected_index]
        chosen = metadata[selected_index]
        persona = candidate.setdefault("persona_config", {})
        persona.update(
            active_persona_id=profile["id"],
            persona_name=chosen["name"],
            persona_base_prompt=profile.get("persona_base_prompt", ""),
            persona_nai_prompt=profile.get("persona_nai_prompt", ""),
            persona_ref_image=copy.deepcopy(profile.get("persona_ref_image", [])),
        )
        return candidate, {
            "operation": operation,
            "persona_id": chosen["persona_id"],
            "name": chosen["name"],
            "reference_count": chosen["reference_count"],
        }

    target_routes = {
        "画图": ("router_config", "chain_text2img", "providers"),
        "绘图": ("router_config", "chain_text2img", "providers"),
        "文生图": ("router_config", "chain_text2img", "providers"),
        "text2img": ("router_config", "chain_text2img", "providers"),
        "draw": ("router_config", "chain_text2img", "providers"),
        "自拍": ("router_config", "chain_selfie", "providers"),
        "selfie": ("router_config", "chain_selfie", "providers"),
        "视频": ("router_config", "chain_video", "video_providers"),
        "video": ("router_config", "chain_video", "video_providers"),
        "副脑": ("optimizer_config", "chain_optimizer", "providers"),
        "optimizer": ("optimizer_config", "chain_optimizer", "providers"),
    }
    canonical_target_labels = {
        "chain_text2img": "画图",
        "chain_selfie": "自拍",
        "chain_video": "视频",
        "chain_optimizer": "副脑",
    }

    if operation not in {"chain_select", "model_select"}:
        raise ValueError("Drawing preference operation is unsupported")

    parts = payload.split()
    if parts and parts[0].casefold() in target_routes:
        section, chain_key, provider_key = target_routes[parts[0].casefold()]
        remainder = parts[1:]
    elif operation == "model_select" and not parts:
        section, chain_key, provider_key = target_routes["画图"]
        remainder = []
    elif len(parts) == 1:
        section, chain_key, provider_key = target_routes["画图"]
        remainder = parts
    else:
        raise ValueError("Drawing preference target is invalid")

    target_label = canonical_target_labels[chain_key]
    providers = candidate.get(provider_key, [])
    if not isinstance(providers, list) or not providers:
        raise ValueError("Configured drawing providers are unavailable")
    if any(not isinstance(row, Mapping) or not row.get("id") for row in providers):
        raise ValueError("Configured drawing providers are invalid")
    identities = [str(row["id"]) for row in providers]
    if len({identity.casefold() for identity in identities}) != len(identities):
        raise ValueError("Configured drawing provider IDs are ambiguous")

    existing_raw = (candidate.get(section) or {}).get(chain_key, "")
    existing_chain = (
        [token.strip() for token in re.split(r"[\s,，]+", existing_raw) if token.strip()]
        if isinstance(existing_raw, str)
        else [str(token).strip() for token in existing_raw if str(token).strip()]
        if isinstance(existing_raw, list)
        else []
    )
    existing_chain = [item for item in existing_chain if item in identities]

    if operation == "chain_select":
        if len(remainder) != 1:
            raise ValueError("Drawing chain selection requires one node selector")
        selector = remainder[0].strip()
        selected = next(
            (
                identity
                for identity in identities
                if identity.casefold() == selector.casefold()
            ),
            None,
        )
        if selected is None and re.fullmatch(r"\d+", selector):
            number = int(selector)
            if 1 <= number <= len(identities):
                selected = identities[number - 1]
        if selected is None:
            raise ValueError("Selected drawing node is unavailable")
        ordered = [selected, *(item for item in existing_chain if item != selected)]
        candidate.setdefault(section, {})[chain_key] = ",".join(ordered)
        return candidate, {
            "operation": operation,
            "target": target_label,
            "node_id": selected,
            "chain": ordered,
        }

    selected = existing_chain[0] if existing_chain else identities[0]
    provider = providers[identities.index(selected)]
    current_model = str(provider.get("model") or "").strip()
    raw_models = provider.get("available_models") or []
    models = [
        str(item).strip()
        for item in raw_models
        if isinstance(item, str) and item.strip()
    ]
    if current_model and current_model not in models:
        models.append(current_model)
    if not remainder:
        return None, {
            "operation": operation,
            "target": target_label,
            "node_id": selected,
            "model": current_model,
            "models": models,
        }
    model_selector = " ".join(remainder).strip()
    chosen_model = None
    if re.fullmatch(r"\d+", model_selector):
        index = int(model_selector)
        if 0 <= index < len(models):
            chosen_model = models[index]
    if chosen_model is None:
        chosen_model = next(
            (
                model
                for model in models
                if model.casefold() == model_selector.casefold()
            ),
            None,
        )
    if chosen_model is None:
        raise ValueError("Selected drawing model is unavailable")
    provider["model"] = chosen_model
    if chain_key == "chain_optimizer":
        candidate.setdefault("optimizer_config", {})["optimizer_model"] = chosen_model
    return candidate, {
        "operation": operation,
        "target": target_label,
        "node_id": selected,
        "model": chosen_model,
        "models": models,
    }
