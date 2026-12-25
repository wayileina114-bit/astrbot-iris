import asyncio
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, TypedDict

import aiohttp

from astrbot.core import logger
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.http_ssl import build_tls_connector


class LLMModalities(TypedDict):
    input: list[Literal["text", "image", "audio", "video"]]
    output: list[Literal["text", "image", "audio", "video"]]


class LLMLimit(TypedDict):
    context: int
    output: int


class LLMMetadata(TypedDict):
    id: str
    reasoning: bool
    tool_call: bool
    knowledge: str
    release_date: str
    modalities: LLMModalities
    open_weights: bool
    limit: LLMLimit


LLM_METADATAS: dict[str, LLMMetadata] = {}
LLM_METADATA_URLS = (
    "https://models.dev/api.json",
    "https://models.opencode.ai/api.json",
)


def _parse_catalog(data: object) -> dict[str, LLMMetadata]:
    if not isinstance(data, dict):
        raise ValueError("LLM metadata response must be a JSON object")
    models = {}
    for provider in data.values():
        if not isinstance(provider, dict) or not isinstance(
            provider.get("models"), dict
        ):
            continue
        for model in provider["models"].values():
            if not isinstance(model, dict):
                continue
            model_id = model.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                continue
            limits = model.get("limit")
            limits = limits if isinstance(limits, dict) else {}
            modalities = model.get("modalities")
            modalities = modalities if isinstance(modalities, dict) else {}
            models[model_id] = LLMMetadata(
                id=model_id,
                reasoning=model.get("reasoning", False),
                tool_call=model.get("tool_call", False),
                knowledge=model.get("knowledge", "none"),
                release_date=model.get("release_date", ""),
                modalities=LLMModalities(
                    input=modalities.get("input", []),
                    output=modalities.get("output", []),
                ),
                open_weights=model.get("open_weights", False),
                limit=LLMLimit(
                    context=limits.get("context", 0), output=limits.get("output", 0)
                ),
            )
    if not models:
        raise ValueError("LLM metadata contains no usable models")
    return models


def _load_catalog_cache(path: Path) -> dict[str, LLMMetadata]:
    with path.open(encoding="utf-8") as stream:
        return _parse_catalog({"cached": {"models": json.load(stream)}})


def _save_catalog_cache(path: Path, models: dict[str, LLMMetadata]) -> None:
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=path.stem + "-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(models, stream, ensure_ascii=False, separators=(",", ":"))
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def update_llm_metadata() -> None:
    cache = Path(get_astrbot_data_path()) / "llm_metadata_cache.json"
    if not LLM_METADATAS:
        try:
            current = await asyncio.to_thread(_load_catalog_cache, cache)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            logger.warning("Cannot read saved LLM metadata: %s", error)
        else:
            LLM_METADATAS.update(current)
            logger.info("Loaded saved metadata for %d LLMs.", len(current))

    last_error: Exception | None = None
    async with aiohttp.ClientSession(
        trust_env=True, connector=build_tls_connector()
    ) as session:
        for url in LLM_METADATA_URLS:
            try:
                async with session.get(url) as response:
                    response.raise_for_status()
                    models = _parse_catalog(await response.json())
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
                last_error = error
                logger.warning("Endpoint %s failed: %s, trying next...", url, error)
                continue

            # Keep the shared dictionary identity used by existing consumers.
            LLM_METADATAS.clear()
            LLM_METADATAS.update(models)
            logger.info(
                "Successfully fetched metadata for %d LLMs from %s.", len(models), url
            )
            try:
                await asyncio.to_thread(_save_catalog_cache, cache, models)
            except (OSError, ValueError) as error:
                logger.warning("Cannot save LLM metadata: %s", error)
            return

    if LLM_METADATAS:
        logger.warning(
            "Keeping previous LLM metadata after refresh failure: %s", last_error
        )
    else:
        logger.warning("All metadata endpoints failed: %s", last_error)
