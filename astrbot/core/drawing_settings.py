"""Detached drawing route resolution over original host drawing configuration."""

import copy
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from astrbot.core.companion.settings import configured_flag
from astrbot.core.drawing_nai import is_nai_model, nai_dimensions


class DrawingReferencesUnsupported(ValueError):
    """The selected image route cannot accept required reference images."""


@dataclass(frozen=True)
class ImageRoute:
    """Detached configured image endpoint, credentials, model and dimensions."""

    node_id: str
    api_type: str
    base_url: str
    model: str
    size: str
    timeout: float
    credentials: tuple[str, ...] = field(repr=False)
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    extra_body: Mapping[str, Any] = field(default_factory=dict)
    square_lock: bool = False


def _split_tokens(value) -> list[str]:
    if isinstance(value, str):
        return [token.strip() for token in re.split(r"[\s,，]+", value) if token.strip()]
    if isinstance(value, (list, tuple)):
        return [
            token.strip()
            for token in value
            if isinstance(token, str) and token.strip()
        ]
    return []


def select_drawing(
    configuration,
    *,
    intent="draw",
    node=None,
    model=None,
    size=None,
    aspect_ratio=None,
    references=False,
    artist=False,
):
    """Resolve original node/chain/size semantics without paid failure fallbacks.

    Args:
        configuration: Actual original host drawing configuration mapping.
        intent: Original text drawing or active-persona selfie chain.
        node: Explicit configured node ID or shortcut alias ('nai', 'novelai', 'gpt').
        model: Explicit model on the selected node.
        size: Explicit requested dimensions, subject to the user's square lock.
        aspect_ratio: Requested aspect for native NAI dimensions when size is omitted.
        references: Whether original reference images must remain in the request.
        artist: Whether an explicit NAI artist catalog recipe is requested.

    Returns:
        Detached ImageRoute ready for ImageProtocol submission.

    Raises:
        DrawingReferencesUnsupported: Selected NAI route cannot accept references.
        ValueError: Configuration, node, model, dimensions or endpoint is invalid.
    """
    if not isinstance(configuration, Mapping) or intent not in {"draw", "selfie"}:
        raise ValueError("Drawing configuration or intent is invalid")
    if node is not None and not isinstance(node, str):
        raise ValueError("Drawing node selector is invalid")
    if model is not None and not isinstance(model, str):
        raise ValueError("Drawing model selector is invalid")
    if size is not None and not isinstance(size, str):
        raise ValueError("Drawing size is invalid")
    if aspect_ratio is not None and not isinstance(aspect_ratio, str):
        raise ValueError("Drawing aspect ratio is invalid")

    raw_providers = configuration.get("providers")
    if not isinstance(raw_providers, list) or not raw_providers:
        raise ValueError("Drawing providers are unavailable")
    providers_by_id: dict[str, Mapping[str, Any]] = {}
    ordered_providers: list[Mapping[str, Any]] = []
    for row in raw_providers:
        if not isinstance(row, Mapping):
            raise ValueError("Drawing provider entry is invalid")
        pid = row.get("id")
        if not isinstance(pid, str) or not pid.strip():
            raise ValueError("Drawing provider requires a stable id")
        pid = pid.strip()
        if pid in providers_by_id:
            raise ValueError("Drawing provider ids are duplicated")
        providers_by_id[pid] = row
        ordered_providers.append(row)

    router = configuration.get("router_config") or {}
    if not isinstance(router, Mapping):
        raise ValueError("Drawing router configuration is invalid")
    chain_raw = router.get(
        "chain_selfie" if intent == "selfie" else "chain_text2img", ""
    )
    chain_ids = [pid for pid in _split_tokens(chain_raw) if pid in providers_by_id]
    candidates = (
        [providers_by_id[pid] for pid in dict.fromkeys(chain_ids)]
        if chain_ids
        else list(ordered_providers)
    )

    def _provider_is_nai(row: Mapping[str, Any]) -> bool:
        row_model = row.get("model")
        if is_nai_model(row_model):
            return True
        avail = row.get("available_models")
        return isinstance(avail, list) and any(is_nai_model(m) for m in avail)

    provider = None
    explicit_node = node.strip() if isinstance(node, str) and node.strip() else None
    if explicit_node is not None:
        low = explicit_node.casefold()
        exact = [
            row for row in ordered_providers if row["id"].strip().casefold() == low
        ]
        if len(exact) == 1:
            provider = exact[0]
        elif low in {"nai", "novelai"}:
            provider = next(
                (row for row in candidates if _provider_is_nai(row)),
                next((row for row in ordered_providers if _provider_is_nai(row)), None),
            )
        elif low == "gpt":
            provider = next(
                (row for row in candidates if not _provider_is_nai(row)),
                next(
                    (row for row in ordered_providers if not _provider_is_nai(row)),
                    None,
                ),
            )
        if provider is None:
            raise ValueError("Selected drawing node is unavailable")
    else:
        if references:
            provider = next(
                (row for row in candidates if not _provider_is_nai(row)),
                candidates[0] if candidates else None,
            )
        elif artist:
            provider = next(
                (row for row in candidates if _provider_is_nai(row)),
                next(
                    (row for row in ordered_providers if _provider_is_nai(row)),
                    candidates[0] if candidates else None,
                ),
            )
        else:
            provider = candidates[0] if candidates else None
        if provider is None:
            raise ValueError("No configured drawing provider is available")

    configured_model = provider.get("model")
    if not isinstance(configured_model, str) or not configured_model.strip():
        raise ValueError("Configured drawing model is missing")
    configured_model = configured_model.strip()
    available_models = [
        item.strip()
        for item in (provider.get("available_models") or [])
        if isinstance(item, str) and item.strip()
    ]
    if configured_model not in available_models:
        available_models.append(configured_model)

    if model is not None and model.strip():
        requested_model = model.strip()
        matched_model = next(
            (item for item in available_models if item == requested_model),
            next(
                (
                    item
                    for item in available_models
                    if item.casefold() == requested_model.casefold()
                ),
                None,
            ),
        )
        if matched_model is None:
            raise ValueError("Selected drawing model is unavailable")
        selected_model = matched_model
    else:
        selected_model = configured_model

    nai = is_nai_model(selected_model)
    if references and nai:
        raise DrawingReferencesUnsupported(
            "Selected NAI route has no verified reference-image protocol"
        )

    base_url = provider.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("Drawing provider base_url is missing")
    base_url = base_url.strip()
    parsed = urlsplit(base_url)
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError("Drawing provider base_url is invalid")

    api_type = str(provider.get("api_type") or "openai_image").strip()
    if not api_type:
        raise ValueError("Drawing provider api_type is invalid")

    keys = _split_tokens(provider.get("api_keys") or provider.get("api_key") or "")
    if not keys:
        raise ValueError("Drawing provider credentials are unavailable")

    raw_timeout = provider.get("timeout", 60.0)
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("Drawing provider timeout is invalid") from error
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Drawing provider timeout is invalid")

    raw_headers = provider.get("headers") or {}
    if not isinstance(raw_headers, Mapping):
        raise ValueError("Drawing provider headers are invalid")
    headers = {str(k): str(v) for k, v in raw_headers.items()}

    raw_extra = provider.get("extra_body") or {}
    if not isinstance(raw_extra, Mapping):
        raise ValueError("Drawing provider extra_body is invalid")
    extra_body = copy.deepcopy(dict(raw_extra))

    square_lock = configured_flag(
        {"drawing": configuration}, "drawing", "lock_1024_square", False
    )
    explicit_size = size.strip() if isinstance(size, str) and size.strip() else None
    ratio_size = (
        nai_dimensions(aspect_ratio)
        if nai and isinstance(aspect_ratio, str) and aspect_ratio.strip()
        else None
    )
    resolved_size = (
        "1024x1024"
        if square_lock
        else explicit_size
        or ratio_size
        or str(provider.get("default_size") or "1024x1024").strip()
        or "1024x1024"
    )

    return ImageRoute(
        node_id=provider["id"].strip(),
        api_type=api_type,
        base_url=base_url,
        model=selected_model,
        size=resolved_size,
        timeout=timeout,
        credentials=tuple(keys),
        headers=headers,
        extra_body=extra_body,
        square_lock=square_lock,
    )
