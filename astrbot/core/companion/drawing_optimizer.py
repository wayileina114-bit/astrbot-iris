"""One-shot prompt translation and batch variation optimizer over HostActions."""

import asyncio
import copy
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

import httpx

from astrbot.core.companion.settings import configured_flag
from astrbot.core.companion.soul.aesthetic_ledger import sanitize_tags
from astrbot.core.db.po import ProviderStat
from astrbot.core.drawing_characters import (
    align_nai_character_tags,
    match_character_hints,
)
from astrbot.core.drawing_nai import (
    align_nai_subjects,
    has_unpreserved_cjk,
    is_nai_model,
    nai_dimensions,
    nai_headcount,
)
from astrbot.core.exceptions import ProviderNotFoundError

try:
    from astrbot.core.exceptions import ProviderContentBlockedError
except ImportError:
    class ProviderContentBlockedError(Exception):
        """Fallback when astrbot.core.exceptions lacks ProviderContentBlockedError."""

        usage = None
from astrbot.core.provider.provider import Provider

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


class InvalidOptimizerOutput(ValueError):
    """Structured optimizer output failed JSON decoding or validation."""


def _validate_optimizer_output(content, request):
    if not isinstance(content, dict):
        raise InvalidOptimizerOutput("schema_invalid")
    count = request["count"]
    constraints = request.get("constraints")
    nai = is_nai_model(request.get("target_model"))
    expected_characters = (request.get("context") or {}).get("expected_characters")
    if expected_characters is None and nai:
        expected_characters = match_character_hints(request["prompt"], max_hits=None)
    expected_characters = expected_characters or []

    def preserve_characters(prompt):
        if not nai:
            return prompt
        aligned = align_nai_character_tags(prompt)
        if expected_characters:
            aligned = align_nai_subjects(
                aligned,
                expected_characters,
                original_counts=request["prompt"],
            )
        return aligned

    if count == 1:
        items = [content]
    else:
        results = content.get("results")
        if not isinstance(results, list) or len(results) != count:
            raise InvalidOptimizerOutput("schema_invalid")
        items = results

    prompts = []
    options = [] if constraints is not None else None
    for item in items:
        if not isinstance(item, dict):
            raise InvalidOptimizerOutput("schema_invalid")
        prompt = item.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise InvalidOptimizerOutput("schema_invalid")
        prompt = prompt.strip()
        if nai and has_unpreserved_cjk(prompt, request["prompt"]):
            raise InvalidOptimizerOutput("unpreserved_cjk")
        if constraints is not None:
            option = {}
            if constraints.get("allow_aspect_ratio"):
                ratio = item.get("aspect_ratio")
                if isinstance(ratio, str) and nai_dimensions(ratio):
                    option["aspect_ratio"] = ratio.strip()
            if constraints.get("allow_negative_prompt"):
                negative = item.get("negative_prompt")
                if negative is not None and negative != "":
                    if not isinstance(negative, str):
                        raise InvalidOptimizerOutput("schema_invalid")
                    if has_unpreserved_cjk(negative, request["prompt"]):
                        raise InvalidOptimizerOutput("unpreserved_cjk")
                    if negative.strip():
                        option["negative_prompt"] = negative.strip()
            options.append(option)
            prompts.append(preserve_characters(prompt))
        else:
            prompts.append(preserve_characters(prompt))
    return prompts, options


def _parse_optimizer_output(text, request):
    if not isinstance(text, str) or not text.strip():
        raise InvalidOptimizerOutput("json_decode_error")
    decoder = json.JSONDecoder()
    stripped = text.strip()
    failure = InvalidOptimizerOutput("json_decode_error")
    try:
        decoded = json.loads(stripped)
    except json.JSONDecodeError:
        decoded = None
    if decoded is not None:
        try:
            return _validate_optimizer_output(decoded, request)
        except InvalidOptimizerOutput as error:
            failure = error
    for match in _FENCE_RE.finditer(text):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            return _validate_optimizer_output(decoder.decode(candidate), request)
        except json.JSONDecodeError:
            continue
        except InvalidOptimizerOutput as error:
            if str(failure) == "json_decode_error":
                failure = error
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            decoded, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        try:
            return _validate_optimizer_output(decoded, request)
        except InvalidOptimizerOutput as error:
            if str(failure) == "json_decode_error":
                failure = error
    raise failure


@dataclass(frozen=True)
class OptimizationRoute:
    """Detached optimizer route over either a host provider or custom chat node."""

    kind: str
    provider_id: str
    model: str
    timeout: float
    provider: object = None
    endpoint: str = ""
    headers: dict | None = field(default=None, repr=False)


class OptimizationCountExceeded(ValueError):
    """Requested batch count exceeds the configured optimizer limit."""


class DrawingOptimizer:
    """Perform one bounded prompt optimization call through HostActions."""

    def __init__(self, drawing):
        self.drawing = drawing

    async def _definition(
        self,
        event,
        prompt,
        count,
        *,
        target_model=None,
        constraints=None,
        force=False,
        generation_context=None,
    ):
        """Snapshot exact settings and selected route without a provider request."""
        context = self.drawing.context
        prepared = event.get_extra("_companion_prepared")
        if self.drawing.usage.policy(event, prepared) is None:
            raise ValueError("Current drawing owner or source policy is unavailable")
        config = copy.deepcopy(context.companion_configuration["drawing"])
        if not force and not configured_flag(
            config, "optimizer_config", "enable_optimizer", False
        ):
            return None, None
        settings = config.get("optimizer_config", {})
        limit = settings.get("max_batch_count", 0)
        try:
            limit = int(limit)
            timeout = float(settings.get("optimizer_timeout", 15))
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("Optimizer limits are invalid") from error
        if count > min(10, max(1, limit or 10)):
            raise OptimizationCountExceeded("Optimizer count exceeds configured limits")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Optimizer timeout is invalid")
        nai = is_nai_model(target_model)
        nai_options = nai and configured_flag(
            config, "optimizer_config", "nai_v5_prompt_mode", False
        )
        if configured_flag(config, "optimizer_config", "use_astrbot_provider", False):
            selected = settings.get("astrbot_provider_id") or event.get_extra(
                "selected_provider"
            )
            provider = (
                context.get_provider_by_id(selected)
                if isinstance(selected, str) and selected
                else await context.get_using_provider_async(
                    umo=event.unified_msg_origin
                )
            )
            if not isinstance(provider, Provider):
                raise ValueError("The configured host provider is unavailable")
            route = OptimizationRoute(
                "host",
                provider.meta().id,
                provider.get_model(),
                timeout,
                provider=provider,
            )
            signature = provider.provider_config
        else:
            providers = config.get("providers", [])
            chain = settings.get("chain_optimizer", "node_1")
            chain = re.split(r"[\s,]+", chain) if isinstance(chain, str) else chain
            identity = chain[0] if chain else providers[0]["id"] if providers else None
            selected = [row for row in providers if row.get("id") == identity]
            if len(selected) != 1 or selected[0].get("api_type") == "gemini_official":
                raise ValueError("The selected optimizer node has no chat protocol")
            node = selected[0]
            parsed = urlsplit(str(node.get("base_url", "")))
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
            ):
                raise ValueError("The configured optimizer endpoint is invalid")
            path = parsed.path.rstrip("/")
            for ending in ("/images/generations", "/images/edits", "/responses"):
                if path.endswith(ending):
                    path = path[: -len(ending)]
                    break
            if not path.endswith("/chat/completions"):
                path += (
                    "/chat/completions"
                    if path.endswith("/v1")
                    else "/v1/chat/completions"
                )
            keys = node.get("api_keys", [])
            keys = re.split(r"[\s,]+", keys) if isinstance(keys, str) else keys
            keys = [key.strip() for key in keys if isinstance(key, str) and key.strip()]
            model = settings.get("optimizer_model") or node.get("model")
            if not keys or not isinstance(model, str) or not model.strip():
                raise ValueError("Optimizer model or credentials are unavailable")
            raw_headers = node.get("headers")
            headers = copy.deepcopy(raw_headers) if isinstance(raw_headers, dict) else {}
            headers.update(
                Authorization="Bearer " + keys[0],
                **{"Content-Type": "application/json"},
            )
            route = OptimizationRoute(
                "custom",
                "drawing_optimizer/" + identity,
                model,
                timeout * (1.5 if count > 1 else 1),
                endpoint=urlunsplit(parsed._replace(path=path, fragment="")),
                headers=headers,
            )
            signature = node
        generation = dict(generation_context or {})
        # An explicit user preset/artist/style always wins over learned genes.
        if generation.get("style_override"):
            generation["soul_injected_genes"] = []
        else:
            generation["soul_injected_genes"] = sanitize_tags(generation.get("soul_injected_genes"))
        if nai:
            schema = {"prompt": "English Danbooru tags"}
            system = (
                "Translate the request into a concise NovelAI V5 prompt using comma-separated English Danbooru tags and "
                "short visual phrases where spatial relationships need clarity. Preserve every existing "
                "English tag except conflicting subject counts, and preserve weight (1.2::...::, {...}, [...]), "
                "character tags, artist: tags, requested style and image lettering verbatim. Keep each "
                "subject, pose, clothing, scene, and mood specified by the user. Do not add characters, "
                "unrequested sexual content, artists, or a different style. Respect explicit user details. "
                "When the scene is left unspecified, add a fitting, cohesive setting with natural lighting, "
                "composition, and atmosphere that complements the characters rather than a plain blank backdrop.\n"
            )
            if generation.get("soul_injected_genes"):
                system += (
                    "Preserve these already approved aesthetic tags verbatim without adding "
                    "characters or overriding the user's clothing/scene:\n"
                    + ", ".join(generation["soul_injected_genes"]) + "\n"
                )
            characters = generation.get("expected_characters")
            if characters is None:
                characters = match_character_hints(prompt, max_hits=None)
            if characters:
                system += "Use these exact Danbooru character tags verbatim in every prompt:\n"
                system += "".join(f"- {tag}\n" for tag in characters)
            if len(characters) > 1:
                system += (
                    "Begin the prompt with "
                    + ", ".join(nai_headcount(characters))
                    + ". Remove solo and conflicting counts. Never guess an unspecified character's gender, "
                    "including generic Rover. Compose one prompt with all requested characters clearly visible. "
                    "For a neutral pairing, stage them side by side. When the user specifies distance or "
                    "interaction, keep it and distinguish the characters with foreground/background placement, "
                    "left/right placement or who is looking toward whom.\n"
                )
            if nai_options and (constraints or {}).get("allow_aspect_ratio"):
                schema["aspect_ratio"] = "3:2" if len(characters) > 1 else "2:3"
                system += (
                    "Use aspect_ratio 3:2 or 16:9 for multiple subjects, wide scenery or distant subjects, "
                    "2:3 for solo portraits, and 1:1 for square framing when it suits the request.\n"
                )
        else:
            schema = {"prompt": "One faithful, natural English image prompt"}
            system = (
                "Faithfully translate the visual request into clear, natural English. Preserve its exact "
                "subject, identity, clothing, pose, composition, reference-image edit instructions, and style. "
                "Keep quoted text verbatim in its original language. Keep existing English wording when "
                "possible and do not invent details or impose a style.\n"
            )
            if generation.get("user_reference_count"):
                system += "Put the exact requested edits first and preserve all other reference-image details.\n"
        custom_prompt = settings.get("optimizer_custom_prompt", "")
        if (
            settings.get("optimizer_style") == "自定义模式"
            and isinstance(custom_prompt, str)
            and custom_prompt.strip()
        ):
            system += (
                "Additional user-configured instructions, subordinate to the visual request: "
                + custom_prompt
                + "\n"
            )
        hash_settings = settings
        if force:
            hash_settings = settings.copy()
            hash_settings.pop("enable_optimizer", None)
        system += "Return JSON only. " + (
            "Return one object: " + json.dumps(schema)
            if count == 1
            else f"Return exactly {count} distinct, faithful prompts in a results array: "
            + json.dumps({"results": [schema]})
        )
        request = {
            "domain": prepared.domain,
            "origin": event.unified_msg_origin,
            "prompt": prompt,
            "count": count,
            "system": system,
            "kind": route.kind,
            "provider_id": route.provider_id,
            "model": route.model,
            "configuration_hash": hashlib.sha256(
                json.dumps(
                    [hash_settings, signature],
                    sort_keys=True,
                    ensure_ascii=False,
                    allow_nan=False,
                ).encode()
            ).hexdigest(),
        }
        if force:
            request["force"] = True
        if generation_context is not None:
            request["context"] = copy.deepcopy(generation_context)
        if nai:
            request["target_model"] = target_model
        if nai_options:
            request["constraints"] = constraints or {}
        return request, route

    async def _authorize(self, event, request):
        """Recheck current host settings, owners and source access without caching grants."""
        try:
            current, _route = await self._definition(
                event,
                request["prompt"],
                request["count"],
                target_model=request.get("target_model"),
                constraints=request.get("constraints"),
                force=bool(request.get("force")),
                generation_context=request.get("context"),
            )
            if current != request:
                return False
            async with self.drawing.context.companion._feedback_transaction(
                event, event.get_extra("_companion_prepared"), [], read_only=True
            ):
                pass
        except (ValueError, TypeError, KeyError, RuntimeError, OSError):
            return False
        return True

    async def optimize(
        self,
        event,
        prompt,
        *,
        count=1,
        target_model=None,
        constraints=None,
        force=False,
        generation_context=None,
        authorize=None,
    ):
        """Optimize one exact intent once, preserving all requested variation outputs.

        Args:
            event: Actual original prepared host event and current persona.
            prompt: Complete actual user action, never a credential or source selector.
            count: Original explicit positive variation count, bounded by configuration.
            target_model: Selected image model for a model-specific rewrite.
            constraints: Whether the NAI rewrite may suggest a ratio or negative tags.
            force: Explicitly run the optimizer independently of the global switch.
            generation_context: Drawing metadata supplied by the host.
            authorize: Optional trusted enclosing task permission, never a model field.

        Returns:
            A private trusted-core receipt with validated prompts, or a clear terminal
            outcome. No partial prompt, fallback image request or repair call is made.

        Raises:
            ValueError: The caller supplied a malformed action/count.
            CancelledError: This waiter cancelled; the actual action owner is isolated.
        """
        if (
            not isinstance(prompt, str)
            or not prompt.strip()
            or type(count) is not int
            or count < 1
        ):
            raise ValueError("Optimizer request is invalid")
        try:
            request, route = await self._definition(
                event,
                prompt,
                count,
                target_model=target_model,
                constraints=constraints,
                force=force,
                generation_context=generation_context,
            )
        except (
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            OSError,
            ProviderNotFoundError,
        ):
            return {
                "state": "not_submitted",
                "reason": "optimizer_configuration_unavailable",
            }
        if request is None:
            return {"state": "disabled", "prompts": [prompt] * count}

        async def permitted(actual_event, actual_request):
            return await self._authorize(actual_event, actual_request) and (
                authorize is None or await authorize()
            )

        return await self.drawing.actions.run(
            event,
            event.get_extra("_companion_prepared"),
            "image_prompt_optimization",
            request,
            lambda: self._perform(event, request, route, authorize=permitted),
            authorize=permitted,
            accounting=self,
        )

    async def _perform(self, event, request, route, *, authorize=None):
        """Use exactly one configured request and retain known usage/private reasoning."""
        started = time.time()
        usage, text, reasoning, signature, finish = None, "", None, None, None
        try:
            if authorize is not None and not await authorize(event, request):
                return {
                    "state": "not_submitted",
                    "reason": "optimizer_consumer_changed",
                }
            if route.kind == "host":

                async def guard(actual):
                    return actual is route.provider and (
                        await authorize(event, request)
                        if authorize is not None
                        else await self._authorize(event, request)
                    )

                async with asyncio.timeout(route.timeout):
                    response = await self.drawing.context.llm_generate(
                        chat_provider_id=route.provider_id,
                        umo=event.unified_msg_origin,
                        system_prompt=request["system"],
                        prompt=request["prompt"],
                        stream=True,
                        provider_guard=guard,
                        request_max_retries=1,
                    )
                usage = (
                    response.usage.__dict__.copy()
                    if response.usage is not None
                    else None
                )
                text, finish = response.completion_text, response.finish_reason
                reasoning, signature = (
                    response.reasoning_content,
                    response.reasoning_signature,
                )
                invalid = response.role != "assistant" or bool(response.tools_call_name)
            else:
                payload = {
                    "model": route.model,
                    "messages": [
                        {"role": "system", "content": request["system"]},
                        {"role": "user", "content": request["prompt"]},
                    ],
                    "max_tokens": 2500 if request["count"] == 1 else 4000,
                    "temperature": 0 if request["count"] == 1 else 0.4,
                    "response_format": {"type": "json_object"},
                }
                raw = bytearray()
                async with (
                    asyncio.timeout(route.timeout),
                    self.drawing.images.client.stream(
                        "POST",
                        route.endpoint,
                        headers=route.headers,
                        json=payload,
                        timeout=route.timeout,
                        follow_redirects=False,
                    ) as response,
                ):
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 256 * 1024:
                            return {
                                "state": "unknown",
                                "reason": "optimizer_response_exceeds_budget",
                            }
                    if response.status_code >= 500:
                        return {"state": "unknown", "reason": "optimizer_service_error"}
                    if not 200 <= response.status_code < 300:
                        return {
                            "state": "rejected",
                            "reason": "optimizer_request_rejected",
                        }
                body = json.loads(raw)
                usage = body.get("usage")
                choices = body.get("choices", [])
                if not isinstance(choices, list) or len(choices) != 1:
                    raise ValueError("Optimizer choices are invalid")
                message = choices[0].get("message", {})
                text, finish = message.get("content"), choices[0].get("finish_reason")
                reasoning, signature = (
                    message.get("reasoning_content"),
                    message.get("reasoning_signature"),
                )
                invalid = bool(message.get("tool_calls") or message.get("refusal"))
            retained = {
                "usage": usage,
                "reasoning": reasoning,
                "reasoning_signature": signature,
                "started_at": started,
                "ended_at": time.time(),
            }
            if invalid or finish not in {"stop", "end_turn", "stop_sequence", "completed"}:
                return {
                    "state": "rejected",
                    "reason": "optimizer_output_incomplete",
                    **retained,
                }
            if not isinstance(text, str):
                raise ValueError("Optimizer text is unavailable")
            prompts, options = _parse_optimizer_output(text, request)
            constraints = request.get("constraints")
            result = {"state": "acknowledged", "prompts": prompts, **retained}
            if constraints is not None:
                result["options"] = options
            return result
        except ProviderNotFoundError:
            return {"state": "not_submitted", "reason": "optimizer_provider_changed"}
        except ProviderContentBlockedError as error:
            return {
                "state": "rejected",
                "reason": "content_blocked",
                "usage": error.usage.__dict__.copy() if error.usage else None,
            }
        except (httpx.HTTPError, TimeoutError):
            return {
                "state": "unknown",
                "reason": "optimizer_transport_unknown",
                "usage": usage,
                "started_at": started,
                "ended_at": time.time(),
            }
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            detail = (
                str(error)
                if isinstance(error, InvalidOptimizerOutput)
                else "json_decode_error"
                if isinstance(error, json.JSONDecodeError)
                else "schema_invalid"
            )
            return {
                "state": "rejected",
                "reason": "optimizer_output_invalid",
                "detail": detail,
                "usage": usage,
                "reasoning": reasoning,
                "reasoning_signature": signature,
                "started_at": started,
                "ended_at": time.time(),
            }

    async def admit(self, session, event, prepared, job):
        """Use the original action transaction; optimization reserves no image units."""
        return None

    async def settle(self, session, job, receipt):
        """Record custom-node usage exactly once with the original action receipt.

        Args:
            session: HostActions' existing settlement transaction.
            job: Current claimed optimization intent.
            receipt: Actual complete or failed provider outcome with any known usage.
        """
        request = json.loads(job.request)
        if request["kind"] == "host" or receipt["state"] == "not_submitted":
            return
        usage = receipt.get("usage") or {}
        counts = (
            [
                usage.get("prompt_tokens", 0),
                (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                usage.get("completion_tokens", 0),
            ]
            if isinstance(usage, dict)
            else [0, 0, 0]
        )
        counts = [value if type(value) is int and value >= 0 else 0 for value in counts]
        session.add(
            ProviderStat(
                umo=request["origin"],
                provider_id=request["provider_id"],
                provider_model=request["model"],
                agent_type="plugin",
                status="completed" if receipt["state"] == "acknowledged" else "error",
                token_input_other=max(0, counts[0] - counts[1]),
                token_input_cached=counts[1],
                token_output=counts[2],
                start_time=receipt.get("started_at", job.created_at),
                end_time=receipt.get("ended_at", time.time()),
            )
        )
