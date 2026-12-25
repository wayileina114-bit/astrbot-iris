"""One native drawing request grammar for commands and model tools."""

import copy
import json
import re
from collections.abc import Mapping

_ALIASES = {
    "模型": "node",
    "节点": "node",
    "画师": "artist",
    "尺寸": "size",
    "比例": "aspect_ratio",
    "负面词": "negative_prompt",
    "种子": "seed",
    "数量": "count",
    "n": "count",
}
_OPTIMIZER_FLAGS = frozenset(
    {"副脑", "用副脑", "开副脑", "优化", "optimizer", "use_optimizer"}
)
_RAW_FLAGS = frozenset({"原词", "不优化", "不用副脑", "关副脑", "无副脑", "raw"})
_OPTIMIZER_TOGGLE_VALUES = frozenset(
    {
        "开",
        "开启",
        "启用",
        "打开",
        "on",
        "true",
        "1",
        "关",
        "关闭",
        "禁用",
        "停用",
        "off",
        "false",
        "0",
        "切换",
        "toggle",
    }
)
_AUTHORITY_FIELDS = frozenset(
    {
        "api_key",
        "api_keys",
        "key",
        "base_url",
        "api_base",
        "url",
        "headers",
        "authorization",
        "cookie",
        "image",
        "images",
        "image_url",
        "user_refs",
        "persona_ref",
        "refs",
        "references",
        "messages",
        "stream",
        "model_override",
        "return_result",
        "deliver",
        "mode",
        "account",
        "persona",
        "scope",
    }
)

_NODE_FLAGS = frozenset({"nai", "novelai", "gpt"})
_UNICODE_DASH_FLAGS = (
    _NODE_FLAGS
    | _OPTIMIZER_FLAGS
    | _RAW_FLAGS
    | _AUTHORITY_FIELDS
    | _ALIASES.keys()
    | set(_ALIASES.values())
    | {
        "不用画师",
        "model",
        "width",
        "height",
        "resolution",
        "steps",
        "cfg_scale",
        "sampler",
    }
)
_FLAG = re.compile(r"(?P<dash>--|[–—])(?P<name>\w[^\s，；]*)")
_FLAG_SEPARATORS = "，；"
_QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’"}

_DRAW_COMMANDS = frozenset({"画", "画图", "绘图", "生图", "draw", "自拍", "selfie"})
_USAGE_COMMANDS = frozenset({"绘图用量", "画图用量", "生图用量", "查用量", "绘图额度"})
_PERSONAS_COMMANDS = frozenset({"绘图人设", "自拍人设", "查看人设", "人设列表"})
_PERSONA_SELECT_COMMANDS = frozenset({"切换人设", "切换绘图人设", "切换自拍人设"})
_CHAIN_SELECT_COMMANDS = frozenset({"切换链路", "切换节点", "切换绘图节点"})
_MODEL_SELECT_COMMANDS = frozenset({"切换模型", "切换绘图模型", "查看模型"})
_PRESETS_VIEW_COMMANDS = frozenset({"查看预设", "绘图预设", "预设列表"})
_PRESET_ADD_COMMANDS = frozenset({"添加预设", "新增预设", "保存预设"})
_PRESET_DELETE_COMMANDS = frozenset({"删除预设", "移除预设"})
_ARTISTS_COMMANDS = frozenset({"查画师", "画师", "画师搜索", "搜索画师", "画师列表"})
_OPTIMIZER_ON_COMMANDS = frozenset({"开副脑", "开启副脑", "启用副脑"})
_OPTIMIZER_OFF_COMMANDS = frozenset({"关副脑", "关闭副脑", "停用副脑", "禁用副脑"})
_OPTIMIZER_COMMANDS = frozenset({"副脑", "绘图副脑", "副脑状态"})

_RESERVED_COMMAND_NAMES = frozenset(
    name.casefold()
    for name in (
        _DRAW_COMMANDS
        | _USAGE_COMMANDS
        | _PERSONAS_COMMANDS
        | _PERSONA_SELECT_COMMANDS
        | _CHAIN_SELECT_COMMANDS
        | _MODEL_SELECT_COMMANDS
        | _PRESETS_VIEW_COMMANDS
        | _PRESET_ADD_COMMANDS
        | _PRESET_DELETE_COMMANDS
        | _ARTISTS_COMMANDS
        | _OPTIMIZER_ON_COMMANDS
        | _OPTIMIZER_OFF_COMMANDS
        | _OPTIMIZER_COMMANDS
    )
)


def _parse_bool_flag(value, message):
    if type(value) is bool:
        return value
    if isinstance(value, str):
        token = value.strip().casefold()
        if token in {"true", "1", "yes", "on", "开", "开启", "启用", "打开", "是"}:
            return True
        if token in {"false", "0", "no", "off", "关", "关闭", "禁用", "停用", "否"}:
            return False
    raise ValueError(message)


def parse_options(text):
    """Parse unquoted flags without damaging multiline prose or literal hyphens.

    Args:
        text: Full original prompt/action plus optional legacy-style --key values.

    Returns:
        Prompt and detached option dictionary. Advanced values remain strings,
        matching the original interface; flag-only values remain True.

    Raises:
        ValueError: Input is not a string or quoted text is unterminated.
    """
    prompt, fields, _literal = _parse_options(text)
    return prompt, fields


def _parse_options(text):
    if not isinstance(text, str):
        raise ValueError("Drawing options require text")
    offsets, quote, escaped = [], None, False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if quote:
            if char == quote:
                quote = None
            elif char == "\\":
                escaped = True
            continue
        previous = text[index - 1 : index] if index else ""
        boundary = not previous or previous.isspace() or previous in _FLAG_SEPARATORS
        if char in _QUOTES and (boundary or char in "“‘"):
            quote = _QUOTES[char]
        elif boundary and (option := _FLAG.match(text, index)):
            key = option["name"]
            if option["dash"] == "--" or key.casefold() in _UNICODE_DASH_FLAGS:
                start = index - (bool(previous) and previous in _FLAG_SEPARATORS)
                offsets.append((start, option.end(), key))
    if not offsets:
        return text.strip(), {}, False
    if quote:
        raise ValueError("Drawing option contains an unterminated quotation")
    result = {}
    literal = False
    for (start, value_start, key), stop in zip(
        offsets, [*(offset[0] for offset in offsets[1:]), len(text)], strict=True
    ):
        key = _ALIASES.get(key, key)
        value = text[value_start:stop].strip() or True
        if (
            isinstance(value, str)
            and len(value) >= 2
            and _QUOTES.get(value[0]) == value[-1]
        ):
            value = (
                json.loads(value)
                if value[0] == '"'
                else value[1:-1].replace("\\'", "'")
            )
        if key.casefold() in _NODE_FLAGS:
            if value is not True:
                raise ValueError("Drawing node shortcuts do not take a value")
            key, value = "node", key.casefold()
        elif key == "不用画师":
            key, value = "artist", "none"
        elif key in _OPTIMIZER_FLAGS:
            key = "use_optimizer"
            value = _parse_bool_flag(
                value, "Drawing optimizer option requires a boolean"
            )
            literal = False
        elif key in _RAW_FLAGS:
            value = not _parse_bool_flag(value, "Drawing raw option requires a boolean")
            literal = not value and key in {"原词", "raw"}
            key = "use_optimizer"
        result[key] = value
    return text[: offsets[0][0]].strip(), result, literal


def drawing_selection(
    prompt,
    *,
    mode="draw",
    extra_params="",
    count=None,
    node=None,
    model=None,
    size=None,
    seed=None,
    artist=None,
    aspect_ratio=None,
    parameters=None,
    use_optimizer=None,
    literal_text=False,
):
    """Normalize one explicit request, preserving original override precedence.

    Args:
        prompt: Complete original prompt/action and optional flags.
        mode: Draw or configured-persona selfie.
        extra_params: Original explicit option tail, overriding inline flags.
        count: Explicit count, overriding inline count only when actually supplied.
        node: Exact configured node/alias.
        model: Explicit model on that selected node.
        size: Explicit selected dimensions, subject to the user's square lock.
        seed: Actual optional generation seed.
        artist: Explicit local catalog selector, or "none" to opt out.
        aspect_ratio: Original requested ratio, subject to the same square lock.
        parameters: Original advanced model fields, taking precedence over flags.
        use_optimizer: Explicit per-request optimizer override, taking precedence over all flags.
        literal_text: Treat the prompt as text only when options have their own fields.

    Returns:
        A detached HostDrawing request without caller-supplied authority.

    Raises:
        ValueError: Numeric fields or reserved routing/resource overrides are invalid.
    """
    if literal_text and not isinstance(prompt, str):
        raise ValueError("Drawing options require text")
    prompt, selected, literal = (
        (prompt, {}, True) if literal_text else _parse_options(prompt)
    )
    trailing, extra, extra_literal = _parse_options(extra_params)
    if "use_optimizer" in extra:
        literal = extra_literal
    if trailing or mode not in {"draw", "selfie"}:
        raise ValueError("Drawing extra parameters require explicit flags")
    selected.update(extra)
    selected.update(
        {
            key: value
            for key, value in {
                "count": count,
                "node": node,
                "model": model,
                "size": size,
                "seed": seed,
                "artist": artist,
                "aspect_ratio": aspect_ratio,
            }.items()
            if value is not None and value != ""
        }
    )
    if set(selected) & _AUTHORITY_FIELDS or any(
        re.fullmatch(r"image_?\d+", key) for key in selected
    ):
        raise ValueError(
            "Drawing parameters cannot replace resource or account authority"
        )
    request = {
        "prompt": prompt,
        "mode": mode,
        "count": 1,
        "node": selected.pop("node", None),
    }
    for key in ("count", "seed"):
        if key in selected:
            value = selected.pop(key)
            if isinstance(value, str) and re.fullmatch(r"\d+", value):
                value = int(value)
            if type(value) is not int or value < (1 if key == "count" else 0):
                raise ValueError("Drawing count or seed is invalid")
            request[key] = value
    for key in ("model", "size", "artist"):
        if key in selected:
            value = selected.pop(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Drawing selected option is invalid")
            request[key] = value.strip()
    if parameters is not None and not isinstance(parameters, dict):
        raise ValueError("Drawing parameters require an object")
    resolved_use_optimizer = selected.pop("use_optimizer", None)
    selected.update(copy.deepcopy(parameters or {}))
    if "raw" in selected:
        literal = _parse_bool_flag(
            selected.pop("raw"), "Drawing raw option requires a boolean"
        )
        resolved_use_optimizer = not literal
    if "use_optimizer" in selected:
        literal = False
        resolved_use_optimizer = _parse_bool_flag(
            selected.pop("use_optimizer"),
            "Drawing use_optimizer option requires a boolean",
        )
    if use_optimizer is not None:
        if type(use_optimizer) is not bool:
            raise ValueError("Drawing use_optimizer option requires a boolean")
        resolved_use_optimizer = use_optimizer
    if resolved_use_optimizer is not None:
        request["use_optimizer"] = resolved_use_optimizer
        if not resolved_use_optimizer:
            request["raw"] = True
            if literal:
                request["literal_prompt"] = True
    if set(selected) & _AUTHORITY_FIELDS or any(
        re.fullmatch(r"image_?\d+", key) for key in selected
    ):
        raise ValueError("Drawing parameters cannot replace protected fields")
    json.dumps(selected, allow_nan=False)
    request["parameters"] = selected
    return request


def preset_map(configuration):
    """Normalize configured preset rows without changing their prompt text.

    Args:
        configuration: Actual original host drawing configuration mapping.

    Returns:
        Ordered preset names and exact configured prompt strings.

    Raises:
        ValueError: Configuration is malformed or contains duplicate preset names.
    """
    values = (
        configuration.get("presets", []) if isinstance(configuration, Mapping) else []
    )
    if isinstance(values, Mapping):
        rows = list(values.items())
    elif isinstance(values, list):
        rows = []
        for value in values:
            if isinstance(value, str):
                parts = re.split("[:：]", value, maxsplit=1)
                if len(parts) != 2:
                    raise ValueError("Drawing preset requires a name and prompt")
                rows.append(parts)
            elif isinstance(value, Mapping):
                rows.append((value.get("name"), value.get("prompt")))
            else:
                raise ValueError("Drawing preset configuration is invalid")
    else:
        raise ValueError("Drawing presets require original configured rows")
    result, names = {}, set()
    for name, prompt in rows:
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(prompt, str)
            or not prompt.strip()
        ):
            raise ValueError("Drawing preset is empty or ambiguous")
        clean_name = name.strip()
        key = clean_name.casefold()
        if key in names:
            raise ValueError("Drawing preset is empty or ambiguous")
        names.add(key)
        result[clean_name] = prompt.strip()
    return result


def preset_view(configuration, selector=""):
    """Read original configured presets without another configuration owner.

    Args:
        configuration: Actual original host drawing configuration mapping.
        selector: Optional preset name to inspect.

    Returns:
        Complete selected prompt or configured names, never runtime history.
    """
    if not isinstance(selector, str):
        raise ValueError("Drawing preset selector must be text")
    presets = preset_map(configuration)
    selector = selector.strip()
    if not selector:
        return {"state": "available", "presets": list(presets)}
    matches = [name for name in presets if name.casefold() == selector.casefold()]
    return (
        {"state": "available", "name": matches[0], "prompt": presets[matches[0]]}
        if matches
        else {"state": "not_found"}
    )


def edit_presets(configuration, operation, payload, *, prefixes):
    """Build a detached drawing configuration candidate for preset_add/preset_delete.

    Args:
        configuration: Current original drawing configuration mapping.
        operation: Original preset_add or preset_delete command.
        payload: Explicit preset selector or 'name:prompt' definition.
        prefixes: Active command prefixes reserved from preset names.

    Returns:
        Detached candidate configuration and public metadata.

    Raises:
        ValueError: Configuration, operation, selector, name or prompt is invalid.
    """
    if (
        not isinstance(configuration, Mapping)
        or not isinstance(payload, str)
        or operation not in {"preset_add", "preset_delete"}
    ):
        raise ValueError("Drawing preset edit requires actual configuration and text")
    presets = preset_map(configuration)
    candidate = copy.deepcopy(dict(configuration))
    payload = payload.strip()
    if operation == "preset_delete":
        selected = preset_view(configuration, payload)
        if selected["state"] != "available" or "name" not in selected:
            raise ValueError("Drawing preset selector is unavailable")
        name = selected["name"]
        presets.pop(name)
        action = "deleted"
    elif operation == "preset_add":
        if not payload:
            raise ValueError("Drawing preset requires its name and complete prompt")
        parts = re.split(r"[:：]", payload, maxsplit=1)
        if len(parts) != 2:
            parts = payload.split(None, 1)
        if len(parts) != 2:
            raise ValueError("Drawing preset requires its name and complete prompt")
        name, prompt = parts[0].strip(), parts[1].strip()
        normalized_prefixes = [
            prefix for prefix in (prefixes or ()) if isinstance(prefix, str) and prefix
        ]
        if (
            not name
            or not prompt
            or any(ch.isspace() for ch in name)
            or name.casefold() in _RESERVED_COMMAND_NAMES
            or is_reserved_drawing_prefix(name, prefixes=normalized_prefixes)
        ):
            raise ValueError("Drawing preset name or prompt is empty or reserved")
        existing = next(
            (key for key in presets if key.casefold() == name.casefold()), None
        )
        if existing is not None:
            presets[existing] = prompt
            name = existing
            action = "updated"
        else:
            presets[name] = prompt
            action = "added"
    candidate["presets"] = [f"{key}:{value}" for key, value in presets.items()]
    return candidate, {"operation": action, "name": name}


def _split_prompt_and_flags(text: str) -> tuple[str, str]:
    offsets, quote, escaped = [], None, False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if quote:
            if char == quote:
                quote = None
            elif char == "\\":
                escaped = True
            continue
        previous = text[index - 1 : index] if index else ""
        boundary = not previous or previous.isspace() or previous in _FLAG_SEPARATORS
        if char in _QUOTES and (boundary or char in "“‘"):
            quote = _QUOTES[char]
        elif boundary and (option := _FLAG.match(text, index)):
            key = option["name"]
            if option["dash"] == "--" or key.casefold() in _UNICODE_DASH_FLAGS:
                start = index - (bool(previous) and previous in _FLAG_SEPARATORS)
                offsets.append(start)
                break
    if not offsets:
        return text.strip(), ""
    return text[: offsets[0]].strip(), text[offsets[0] :].strip()


def _combine_preset_payload(preset_text: str, user_payload: str) -> str:
    preset_prompt, preset_flags = _split_prompt_and_flags(preset_text)
    user_prompt, user_flags = _split_prompt_and_flags(user_payload)
    if preset_prompt and user_prompt:
        prompt = f"{preset_prompt}, {user_prompt}"
    else:
        prompt = preset_prompt or user_prompt
    return " ".join(part for part in (prompt, preset_flags, user_flags) if part)


def is_reserved_drawing_prefix(text, *, prefixes=()) -> bool:
    """Whether raw text starts a command prefix, including unconfigured common ones."""
    if not isinstance(text, str) or not text:
        return False
    return text.startswith(tuple(prefixes or ())) or text[0] in "/!#.。！？"


def parse_command(text, *, prefixes=(), allow_bare=False, configuration=None):
    """Recognize an explicit local drawing command from raw incoming text.

    Args:
        text: Raw incoming message text.
        prefixes: Configured command prefixes (e.g. '/', '!', '！', '.').
        allow_bare: Whether unprefixed commands are accepted (private chat or @bot).
        configuration: Optional current drawing configuration for preset commands.

    Returns:
        Parsed command dictionary, or None when text is not a drawing command.
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    valid_prefixes = sorted(
        {p for p in (prefixes or ()) if isinstance(p, str) and p},
        key=len,
        reverse=True,
    )
    body = None
    for prefix in valid_prefixes:
        if stripped.startswith(prefix):
            body = stripped[len(prefix) :]
            break
    bare = body is None
    if bare:
        if not allow_bare or is_reserved_drawing_prefix(stripped, prefixes=valid_prefixes):
            return None
        body = stripped
    if not body or body[0].isspace():
        return None

    parts = body.split(None, 1)
    name = parts[0]
    tail = parts[1].strip() if len(parts) > 1 else ""
    lower = name.casefold()
    # Ordinary one-word conversation ("画", "画师") and bare preset nouns are
    # not requests; an explicit payload is required when no prefix selected us.
    if bare and not tail and (
        lower in _DRAW_COMMANDS
        or lower in _ARTISTS_COMMANDS
        or any(key.casefold() == lower for key in preset_map(configuration))
    ):
        return None

    if lower in _DRAW_COMMANDS:
        return {
            "mode": "selfie" if lower in {"自拍", "selfie"} else "draw",
            "payload": tail,
        }
    if lower in _USAGE_COMMANDS:
        return {"operation": "usage", "payload": tail}
    if lower in _PERSONAS_COMMANDS:
        return {"operation": "personas", "payload": tail}
    if lower in _PERSONA_SELECT_COMMANDS:
        return {"operation": "persona_select", "payload": tail}
    if lower in _CHAIN_SELECT_COMMANDS:
        return {"operation": "chain_select", "payload": tail}
    if lower in _MODEL_SELECT_COMMANDS:
        return {"operation": "model_select", "payload": tail}
    if lower in _PRESETS_VIEW_COMMANDS:
        return {"operation": "presets", "payload": tail}
    if lower in _PRESET_ADD_COMMANDS:
        return {"operation": "preset_add", "payload": tail}
    if lower in _PRESET_DELETE_COMMANDS:
        return {"operation": "preset_delete", "payload": tail}
    if lower in _ARTISTS_COMMANDS:
        return {"operation": "artists", "payload": tail}
    if lower in _OPTIMIZER_ON_COMMANDS and not tail:
        return {"operation": "optimizer_select", "payload": "on"}
    if lower in _OPTIMIZER_OFF_COMMANDS and not tail:
        return {"operation": "optimizer_select", "payload": "off"}
    if lower in _OPTIMIZER_COMMANDS:
        if not tail:
            return {"operation": "optimizer_status", "payload": ""}
        if tail.casefold() in _OPTIMIZER_TOGGLE_VALUES:
            return {"operation": "optimizer_select", "payload": tail}
        return None

    if isinstance(configuration, Mapping):
        try:
            presets = preset_map(configuration)
        except ValueError:
            presets = {}
        matched_preset = next(
            (key for key in presets if key.casefold() == lower), None
        )
        if matched_preset is not None:
            return {
                "mode": "draw",
                "preset": matched_preset,
                "payload": _combine_preset_payload(presets[matched_preset], tail),
            }
    return None
