"""Source-bound synthesis and exclusive voice through original host owners."""

import copy
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.message.components import Record
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import bind_outgoing_send_authority
from astrbot.core.platform_state import PlatformSendBlocked

VOICE_TOOL_DEFINITIONS = (
    {
        "name": "send_voice_reply",
        "handler": "send_voice_reply",
        "description": (
            "Choose voice for this reply and send exact spoken dialogue through the currently configured voice provider. "
            "spoken_text is synthesized verbatim. Keep non-spoken directions and formatting out of it. "
            "delivery_style is an optional separate instruction for the voice provider. "
            "Use only public spoken words, never private notes or reasoning. The technical receipt distinguishes "
            "acknowledged, unavailable and unknown; an unknown result must not be blindly repeated or announced as heard. "
            "Avoid sending the same dialogue again as text."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "spoken_text": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Exact dialogue to synthesize."
                    ),
                },
                "delivery_style": {
                    "type": "string",
                    "description": (
                        "Optional delivery instructions. Leave empty for the provider default."
                    ),
                },
            },
            "required": ["spoken_text"],
            "additionalProperties": False,
        },
    },
)


def _compose_instruction(prosody: str, style: str) -> str:
    """Join base prosody and turn style into one natural TTS instruction."""
    parts = []
    for item in (prosody, style):
        cleaned = " ".join(item.split()).strip("，,。；;、 ")
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    if not parts:
        return ""
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for part in parts for ch in part)
    if has_cjk:
        return "，".join(parts) + "。"
    return ", ".join(parts)


class HostSpeech:
    """Use the current host provider, action ledger, resource owner and sender."""

    def __init__(self, context, *, actions=None, images=None):
        self.context = context
        self.actions = actions if actions is not None else context.companion_actions
        self.images = images if images is not None else context.companion_images
        self._closed = False

    @classmethod
    async def configured_for(cls, context, event):
        """Look up the owner of a configured TTS route without starting speech.

        Args:
            context: Original host context owning the speech service.
            event: Current event whose session TTS selection may apply.

        Returns:
            The active speech service if its route resolves, or None.
        """
        speech = getattr(context, "companion_speech", None)
        if not isinstance(speech, cls) or speech.context is not context or speech._closed:
            return None
        try:
            return speech if await speech._route(event, "") is not None else None
        except ValueError:
            return None

    async def _route(self, event, delivery_style):
        """Read current original voice settings without changing global TTS mode.

        Args:
            event: Actual current original event and selected window.
            delivery_style: Optional model-selected public speech delivery.

        Returns:
            Current provider and immutable request identity, or None if unavailable.
        """
        configuration = getattr(self.context, "companion_configuration", None)
        if not capability_enabled(configuration or {}, "voice"):
            return None
        voice = (
            configuration.get("voice") if isinstance(configuration, Mapping) else None
        )
        if not isinstance(voice, Mapping):
            return None
        voice = copy.deepcopy(dict(voice))
        identity = voice.get("tts_provider_id", "").strip()
        provider = (
            self.context.get_provider_by_id(identity)
            if identity
            else await self.context.get_using_tts_provider_async(
                event.unified_msg_origin
            )
        )
        if provider is None or not callable(getattr(provider, "get_audio", None)):
            return None
        turn_style = (
            delivery_style.strip() or voice.get("speech_instruction", "").strip()
        )
        prosody = voice.get("prosody_instruction", "").strip()
        instruction = _compose_instruction(prosody, turn_style)
        configuration = copy.deepcopy(provider.provider_config)
        signature = hashlib.sha256(
            json.dumps(
                [
                    configuration,
                    voice,
                    provider.get_model(),
                    getattr(provider, "voice", None),
                ],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()
        return provider, {
            "provider_id": identity or configuration.get("id"),
            "model": provider.get_model(),
            "provider_signature": signature,
            "instruction": instruction,
            "delivery_style": delivery_style,
        }

    async def _allowed(self, event, request, *, sending=True):
        """Recheck active owners, exact input, current route and platform restrictions.

        Args:
            event: Original host event owning the already prepared input.
            request: Program-frozen synthesis request; no authority from model fields.

        Returns:
            Whether this exact current action may proceed at this boundary.
        """
        hook = getattr(self.context, "companion_hooks", None)
        prepared = event.get_extra("_companion_prepared")
        if (
            self._closed
            or getattr(self.context, "companion_speech", None) is not self
            or getattr(self.context, "companion_actions", None) is not self.actions
            or getattr(self.context, "companion_images", None) is not self.images
            or self.actions._closed
            or self.images._closed
            or hook is None
            or not hook.active
            or hook.context is not self.context
            or event.get_extra("_companion_hook_owner") is not hook
            or not isinstance(prepared, PreparedCompanionInput)
        ):
            return False
        try:
            if request["domain"] != self.context.companion.domain(event):
                return False
            selected = await self._route(event, request["delivery_style"])
            if selected is None or any(
                selected[1].get(key) != request.get(key) for key in selected[1]
            ):
                return False
            preference = await self.context.companion.database.get_preference(
                "global", "global", "inactivated_llm_tools"
            )
            disabled = (preference.value or {}).get("val", []) if preference else []
            if not isinstance(disabled, list) or "send_voice_reply" in disabled:
                return False
            async with self.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
            if sending:
                guard = event.get_extra("_platform_send_guard")
                if callable(guard):
                    await guard()
                platform = getattr(self.context, "platform_state", None)
                if platform is not None:
                    await platform.before_send(event)
        except (ValueError, RuntimeError):
            return False
        return not self._closed

    async def prepare(self, event, spoken_text, *, delivery_style=""):
        """Prepare complete audio with durable creation and zero-charge recovery.

        Args:
            event: Actual original prepared event, not a synthetic target selector.
            spoken_text: Exact public words supplied by this main-model decision.
            delivery_style: Optional current-turn prosody, using original config.

        Returns:
            Private available resource/request or a sanitized technical outcome.
            This method is Core-only; resource descriptors never enter tool text.

        Raises:
            ValueError: Text or delivery-style input is malformed.
        """
        if (
            not isinstance(spoken_text, str)
            or not spoken_text.strip()
            or not isinstance(delivery_style, str)
        ):
            raise ValueError("Speech input is invalid")
        if (event.get_extra("llm_reply_progress") or {}).get(
            "sent_text_parts"
        ) or event.get_extra("_companion_text_output_started") is True:
            return {"state": "text_already_sent"}
        selected = await self._route(event, delivery_style)
        if selected is None:
            return {"state": "unavailable", "phase": "configuration"}
        provider, request = selected
        request = {
            **request,
            "spoken_text": spoken_text,
            "domain": self.context.companion.domain(event),
        }
        if not await self._allowed(event, request):
            return {"state": "permission_denied"}
        prepared = event.get_extra("_companion_prepared")
        event.set_extra("_companion_voice_owns_output", True)
        event.set_extra("companion_voice_receipt", None)

        async def synthesize():
            native = getattr(provider, "synthesize_speech", None)
            if callable(native) and provider.get_model().lower().startswith(
                "qwen-audio-"
            ):
                creation = await native(spoken_text, instruction=request["instruction"])
            else:
                creation = {"path": await provider.get_audio(spoken_text)}
            return {"state": "acknowledged", "creation": creation}

        receipt = await self.actions.run(
            event,
            prepared,
            "speech_synthesis",
            request,
            synthesize,
            authorize=self._allowed,
        )
        if receipt["state"] != "acknowledged":
            return {
                key: receipt[key]
                for key in ("state", "job_id", "retry_allowed")
                if key in receipt
            } | {"phase": "synthesis"}

        async def authorized():
            return (
                await self._allowed(event, request)
                and (
                    await self.actions.status(
                        event, receipt["job_id"], namespace="speech_synthesis"
                    )
                ).get("state")
                == "acknowledged"
            )

        async def materialize():
            creation = receipt["creation"]
            if "path" in creation:
                path = Path(creation["path"])
            else:
                path = Path(await provider.resolve_speech(creation))
            return path

        try:
            resource = await self.images.action_resource(
                event,
                "speech",
                receipt["job_id"],
                request["provider_signature"],
                materialize,
                authorize=authorized,
                consume="path" not in receipt["creation"],
            )
        except Exception:
            return {
                "state": "resource_unavailable",
                "phase": "resource",
                "job_id": receipt["job_id"],
            }
        if isinstance(receipt.get("job_id"), str):
            generated = event.get_extra("_companion_voice_generated")
            if generated is None:
                generated = set()
                event.set_extra("_companion_voice_generated", generated)
            if receipt["job_id"] not in generated:
                generated.add(receipt["job_id"])
                progress = event.get_extra("llm_reply_progress")
                if (
                    isinstance(progress, dict)
                    and event.get_extra("companion_delivery") != "voice"
                ):
                    progress["generated_chars"] = progress.get(
                        "generated_chars", 0
                    ) + len(spoken_text)
        return {
            "state": "available",
            "resource": resource,
            "request": request,
            "synthesis_job_id": receipt["job_id"],
        }

    async def send(self, event, spoken_text, *, delivery_style=""):
        """Send one original record with separate durable delivery uncertainty.

        Args:
            event: Original platform event owning this reply turn.
            spoken_text: Exact spoken text synthesized and delivered as voice.
            delivery_style: Optional voice style hint passed to synthesis.
        """
        audio = await self.prepare(event, spoken_text, delivery_style=delivery_style)
        if audio["state"] != "available":
            generated = event.get_extra("_companion_voice_generated") or set()
            if (
                audio.get("state") == "resource_unavailable"
                and audio.get("job_id") in generated
            ):
                receipt = {
                    "state": "not_submitted",
                    "reason": "resource_unavailable",
                    "job_id": audio.get("job_id"),
                }
                event.set_extra("companion_voice_receipt", copy.deepcopy(receipt))
                return receipt
            event.set_extra("companion_voice_receipt", copy.deepcopy(audio))
            callback = event.get_extra("llm_reply_interrupted_callback")
            if callable(callback) and (
                event.get_extra("companion_delivery") == "voice"
                or audio["state"] == "unknown"
            ):
                callback("voice_delivery_incomplete")
            return audio
        request = {**audio["request"], "synthesis_job_id": audio["synthesis_job_id"]}
        resource = audio["resource"]

        async def deliver():
            if not resource.path.resolve().is_relative_to(self.images.root.resolve()):
                return {"state": "not_submitted", "reason": "resource_unavailable"}
            try:
                await self.images._disk(
                    self.images._resource_info, resource.path, resource.sha256
                )
            except (OSError, ValueError):
                return {"state": "not_submitted", "reason": "resource_unavailable"}
            before = len(event.get_extra("source_deliveries") or [])

            async def final_authority():
                if not await self._allowed(event, request, sending=False):
                    raise PlatformSendBlocked("Voice delivery authority changed")

            try:
                with bind_outgoing_send_authority(final_authority):
                    await event.send(
                        MessageChain(
                            [
                                Record(
                                    file=str(resource.path),
                                    url=str(resource.path),
                                    text=spoken_text,
                                )
                            ],
                            type="voice",
                        )
                    )
            except PlatformSendBlocked:
                return {"state": "not_submitted", "reason": "permission_changed"}
            accepted = [
                row
                for row in (event.get_extra("source_deliveries") or [])[before:]
                if row.get("state") == "protocol_accepted"
                and row.get("delivery_kind") == "voice"
            ]
            if not accepted:
                return {"state": "unknown", "retry_allowed": False}
            return {
                "state": "acknowledged",
                "delivery": "voice",
                "spoken_text": spoken_text,
                "text_evidence": "synthesis_input",
                "message_ids": [
                    row["message_id"] for row in accepted if row.get("message_id")
                ],
                "recipient_delivery_confirmed": False,
            }

        receipt = await self.actions.run(
            event,
            event.get_extra("_companion_prepared"),
            "speech_delivery",
            request,
            deliver,
            authorize=self._allowed,
        )
        if receipt["state"] != "acknowledged":
            callback = event.get_extra("llm_reply_interrupted_callback")
            if callable(callback) and (
                event.get_extra("companion_delivery") == "voice"
                or receipt["state"] == "unknown"
            ):
                callback("delivery_error")
        event.set_extra("companion_voice_receipt", copy.deepcopy(receipt))
        return receipt

    async def close(self):
        """Close admission; actual tasks/resources drain under their shared owners."""
        self._closed = True
