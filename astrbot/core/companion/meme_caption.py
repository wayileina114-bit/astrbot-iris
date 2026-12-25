"""Configured meme semantics over the original visual source/job owner."""

import json
import re
from pathlib import Path

from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.companion.settings import configured_flag

PROMPTS = json.loads(
    (
        Path(__file__).resolve().parents[1] / "resources/meme_semantic_prompts.json"
    ).read_bytes()
)
PURPOSE = "meme_semantic"
VIEW_KEY = "meme_semantic_v8_category_reclassification"


class MemeSemanticCaption:
    """Adapt one trusted semantic purpose without another provider or ledger."""

    def __init__(self, context):
        self.context = context

    def settings(self, event):
        """Read current semantic permission independently of a new model route.

        Args:
            event: Current source consumer or issued installed-library intention.

        Returns:
            Current original settings after checking the actual catalog owner.

        Raises:
            ValueError: The original owner, library or semantic feature is disabled.
        """
        owner = getattr(self.context, "companion_memes", None)
        if owner is None:
            raise ValueError("Configured meme owner is unavailable")
        owner._snapshot(event, include_candidates=False)
        settings = owner.catalog._settings()
        if not configured_flag(settings, "semantic", "enabled", False):
            raise ValueError("Configured meme semantics are disabled")
        return settings

    def provider_id(self, event):
        """Resolve only the current explicit semantic vision configuration.

        Args:
            event: Actual current source consumer with a resolved host persona.

        Returns:
            Exact original provider ID; no main-model or ordinary-caption fallback.

        Raises:
            ValueError: The current meme or semantic owner/route is unavailable.
        """
        settings = self.settings(event)
        identity = settings.get("semantic", {}).get("vision_provider_id")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("Configured semantic vision provider is unavailable")
        return identity.strip()

    def request(self, payload, provider):
        """Keep the original category/system instructions and result schema.

        Args:
            payload: Authorized native configured-library source with real labels.
            provider: Original admitted provider, used only for advertised modalities.

        Returns:
            Original Context.llm_generate options for a single interpretation.

        Raises:
            ValueError: The source lacks real configured category evidence.
        """
        category = payload.get("category")
        categories = payload.get("categories")
        if (
            payload.get("source_kind") != "configured_meme"
            or payload.get("binding_kind") != "configured_library_v1"
            or not isinstance(categories, dict)
            or category not in categories
            or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in categories.items()
            )
            or categories[category] != payload.get("category_description")
        ):
            raise ValueError(
                "Semantic vision requires an actual configured library source"
            )
        prompt = (
            PROMPTS["CATEGORY_CONTEXT_PROMPT"].format(
                category=json.dumps(category, ensure_ascii=False),
                description=json.dumps(categories[category], ensure_ascii=False),
                category_catalog=json.dumps(
                    {
                        key: value
                        for key, value in categories.items()
                        if key != category
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            + "\n"
            + PROMPTS["CAPTION_PROMPT"]
        )
        options = {
            "prompt": prompt,
            "system_prompt": PROMPTS["CAPTION_SYSTEM_PROMPT"],
            "temperature": 0,
            "max_tokens": 900,
        }
        if "tool_use" in provider.provider_config.get("modalities", []):
            fields = {
                "caption": {
                    "type": "string",
                    "description": "一到两句自然中文，概括核心梗义、复合语气和典型用法。",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "6 到 10 个细粒度中文检索标签。",
                },
                "visible_text": {
                    "type": "string",
                    "description": "图片中清晰可见的原始文字，没有则为空字符串。",
                },
                "category_fit": {
                    "type": "string",
                    "enum": ["match", "uncertain", "conflict"],
                    "description": "图片与当前用户分类的符合判断。",
                },
                "category_review_reason": {
                    "type": "string",
                    "description": "需要人工复核时的简短原因；match 时为空字符串。",
                },
                "suggested_category": {
                    "type": "string",
                    "description": "仅在明确冲突时选择一个现有分类键，否则为空字符串。",
                },
            }
            options.update(
                prompt=prompt + PROMPTS["CAPTION_TOOL_PROMPT_SUFFIX"],
                tools=ToolSet(
                    tools=[
                        FunctionTool(
                            name="submit_meme_caption",
                            description="提交表情包语义、检索标签、图片原文和分类符合判断。",
                            parameters={
                                "type": "object",
                                "properties": fields,
                                "required": list(fields),
                                "additionalProperties": False,
                            },
                            handler=None,
                        )
                    ]
                ),
                tool_choice="required",
            )
        return options

    def result(self, response, payload):
        """Normalize the original caption/review contract without another request.

        Args:
            response: One complete original provider response, never a stream chunk.
            payload: Exact authorized category context used by this interpretation.

        Returns:
            Canonical six-field semantic JSON, retaining original text and prior.

        Raises:
            ValueError: The response is incomplete, asks for another tool or lacks
                usable semantic evidence. Such charged outcomes are not retried.
        """
        reason = (response.finish_reason or "").lower()
        if response.role not in {"assistant", "tool"} or response.is_chunk:
            raise ValueError("Semantic response is incomplete")
        if (
            response.tools_call_name
            or response.tools_call_args
            or response.tools_call_ids
        ):
            if (
                response.tools_call_name != ["submit_meme_caption"]
                or len(response.tools_call_args) != 1
                or len(response.tools_call_ids) > 1
                or reason
                not in {"", "tool_calls", "tool_use", "stop", "end_turn", "completed"}
            ):
                raise ValueError("Semantic response did not submit the expected result")
            value = response.tools_call_args[0]
        else:
            if response.role != "assistant" or reason not in {
                "",
                "stop",
                "end_turn",
                "stop_sequence",
                "completed",
            }:
                raise ValueError("Semantic response is incomplete")
            value = response.completion_text
        if isinstance(value, str):
            try:
                value = json.loads(value.strip())
            except json.JSONDecodeError:
                decoder, candidates = json.JSONDecoder(), []
                for start, character in enumerate(value):
                    if character == "{":
                        try:
                            candidate, _ = decoder.raw_decode(value[start:])
                        except json.JSONDecodeError:
                            continue
                        if (
                            isinstance(candidate, dict)
                            and candidate.get("caption")
                            and candidate.get("tags")
                        ):
                            candidates.append(candidate)
                value = candidates[-1] if candidates else None
        if not isinstance(value, dict):
            raise ValueError("Semantic response lacks a caption object")
        caption = str(value.get("caption") or "").strip()
        tags = value.get("tags", [])
        tags = [tags] if isinstance(tags, str) else tags
        if not isinstance(tags, (list, tuple)):
            raise ValueError("Semantic response lacks tags")
        tags = list(
            dict.fromkeys(
                str(tag or "").strip() for tag in tags if str(tag or "").strip()
            )
        )
        fit = str(value.get("category_fit") or "uncertain").strip().lower()
        if not caption or not tags or fit not in {"match", "uncertain", "conflict"}:
            raise ValueError("Semantic response lacks usable caption evidence")
        review = re.sub(
            r"\s+", " ", str(value.get("category_review_reason") or "")
        ).strip()[:240]
        if fit == "match":
            review = ""
        visible = str(value.get("visible_text") or "").strip()
        category = payload["category"]
        categories = payload["categories"]
        suggested = str(value.get("suggested_category") or "").strip()
        if fit != "conflict" or suggested == category or suggested not in categories:
            suggested = ""
        content_tags = [
            tag for tag in tags if not tag.startswith(("category:", "分类:"))
        ]
        tags = ["category:" + category, *content_tags]
        if fit != "conflict" and not caption.startswith(f"以当前分类“{category}”"):
            description = re.sub(r"\s+", " ", payload["category_description"]).strip()[
                :120
            ]
            hint = f"（{description}）" if description else ""
            caption = (
                f"以当前分类“{category}”{hint}所代表的情绪、态度或用途为主体：{caption}"
            )
        return json.dumps(
            {
                "caption": caption,
                "tags": tags,
                "visible_text": visible,
                "category_fit": fit,
                "category_review_reason": review,
                "suggested_category": suggested,
            },
            ensure_ascii=False,
        )
