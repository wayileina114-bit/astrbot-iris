# Inspired by MoonshotAI/kosong, credits to MoonshotAI/kosong authors for the original implementation.
# License: Apache License 2.0

import bisect
import hashlib
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, TypeVar, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    PrivateAttr,
    ValidationError,
    model_serializer,
    model_validator,
)
from pydantic_core import core_schema

ContentPartT = TypeVar("ContentPartT", bound="ContentPart")


class SourceReference(BaseModel):
    """Exact native/external source identity, never a model access grant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: str = Field(min_length=1)
    persona_id: str = Field(min_length=1)
    namespace: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)


class VideoSelection(BaseModel):
    """Exact interval or explicit overview, never an implicit complete-video claim."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_ms: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    end_ms: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    sample_count: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def check_interval(self):
        """Require a real forward interval.

        Returns:
            This immutable actual-window selection.

        Raises:
            ValueError: The exclusive interval end does not follow its start.
        """
        if self.end_ms is not None and self.end_ms <= self.start_ms:
            raise ValueError("Video interval end must follow its start")
        return self


class ImageSourceReference(SourceReference):
    """Pixel sources retain actual image positions or an explicit video selection."""

    positions: tuple[int, ...] = Field(min_length=1)
    video: VideoSelection | None = None

    @model_validator(mode="after")
    def check_positions(self):
        """Keep exact original component positions rather than inferred ordinals.

        Returns:
            This immutable source reference when every position is valid.

        Raises:
            ValueError: A position is negative or repeated.
        """
        if any(position < 0 for position in self.positions) or len(
            set(self.positions)
        ) != len(self.positions):
            raise ValueError("Image source positions must be unique and nonnegative")
        if self.video is not None and len(self.positions) != 1:
            raise ValueError(
                "A video selection must identify exactly one original clip"
            )
        return self


class ContentPart(BaseModel):
    """A part of the content in a message."""

    __content_part_registry: ClassVar[dict[str, type["ContentPart"]]] = {}

    type: Literal["text", "think", "image_url", "audio_url"]
    _no_save: bool = PrivateAttr(default=False)
    source_images: tuple[ImageSourceReference, ...] = Field(
        default=(), exclude=True, repr=False
    )
    source_refs: tuple[SourceReference, ...] = Field(
        default=(), exclude=True, repr=False
    )

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

        invalid_subclass_error_msg = f"ContentPart subclass {cls.__name__} must have a `type` field of type `str`"

        type_value = getattr(cls, "type", None)
        if type_value is None or not isinstance(type_value, str):
            raise ValueError(invalid_subclass_error_msg)

        cls.__content_part_registry[type_value] = cls

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        # If we're dealing with the base ContentPart class, use custom validation
        if cls.__name__ == "ContentPart":

            def validate_content_part(value: Any) -> Any:
                # if it's already an instance of a ContentPart subclass, return it
                if hasattr(value, "__class__") and issubclass(value.__class__, cls):
                    return value

                # if it's a dict with a type field, dispatch to the appropriate subclass
                if isinstance(value, dict) and "type" in value:
                    type_value: Any | None = cast(dict[str, Any], value).get("type")
                    if not isinstance(type_value, str):
                        raise ValueError(f"Cannot validate {value} as ContentPart")
                    target_class = cls.__content_part_registry[type_value]
                    part = target_class.model_validate(value)
                    if cast(dict[str, Any], value).get("_no_save"):
                        part._no_save = True
                    return part

                raise ValueError(f"Cannot validate {value} as ContentPart")

            return core_schema.no_info_plain_validator_function(validate_content_part)

        # for subclasses, use the default schema
        return handler(source_type)

    def mark_as_temp(self: ContentPartT) -> ContentPartT:
        """Mark this content part as provider-facing only, not persisted."""
        self._no_save = True
        return self

    def model_dump_for_context(
        self, *, include_sources: bool = False
    ) -> dict[str, Any]:
        data = self.model_dump()
        if include_sources and self.source_images:
            data["source_images"] = [
                reference.model_dump(mode="json", exclude_none=True)
                for reference in self.source_images
            ]
        if include_sources and self.source_refs:
            data["source_refs"] = [
                ref.model_dump(mode="json") for ref in self.source_refs
            ]
        if self._no_save:
            data["_no_save"] = True
        return data


class TextPart(ContentPart):
    """
    >>> TextPart(text="Hello, world!").model_dump()
    {'type': 'text', 'text': 'Hello, world!'}
    """

    type: str = "text"
    text: str


class ThinkPart(ContentPart):
    """
    >>> ThinkPart(think="I think I need to think about this.").model_dump()
    {'type': 'think', 'think': 'I think I need to think about this.', 'encrypted': None}
    """

    type: str = "think"
    think: str
    encrypted: str | None = None
    """Encrypted thinking content, or signature."""

    def merge_in_place(self, other: Any) -> bool:
        if not isinstance(other, ThinkPart):
            return False
        if self.encrypted:
            return False
        self.think += other.think
        if other.encrypted:
            self.encrypted = other.encrypted
        return True


class ImageURLPart(ContentPart):
    """
    >>> ImageURLPart(image_url="http://example.com/image.jpg").model_dump()
    {'type': 'image_url', 'image_url': 'http://example.com/image.jpg'}
    """

    class ImageURL(BaseModel):
        url: str
        """The URL of the image, can be data URI scheme like `data:image/png;base64,...`."""
        id: str | None = None
        """The ID of the image, to allow LLMs to distinguish different images."""

    type: str = "image_url"
    image_url: ImageURL


class AudioURLPart(ContentPart):
    """
    >>> AudioURLPart(audio_url=AudioURLPart.AudioURL(url="https://example.com/audio.mp3")).model_dump()
    {'type': 'audio_url', 'audio_url': {'url': 'https://example.com/audio.mp3', 'id': None}}
    """

    class AudioURL(BaseModel):
        url: str
        """The URL of the audio, can be data URI scheme like `data:audio/aac;base64,...`."""
        id: str | None = None
        """The ID of the audio, to allow LLMs to distinguish different audios."""

    type: str = "audio_url"
    audio_url: AudioURL


class ToolCall(BaseModel):
    """
    A tool call requested by the assistant.

    >>> ToolCall(
    ...     id="123",
    ...     function=ToolCall.FunctionBody(
    ...         name="function",
    ...         arguments="{}"
    ...     ),
    ... ).model_dump()
    {'type': 'function', 'id': '123', 'function': {'name': 'function', 'arguments': '{}'}}
    """

    class FunctionBody(BaseModel):
        name: str
        arguments: str | None

    type: Literal["function"] = "function"

    id: str
    """The ID of the tool call."""
    function: FunctionBody
    """The function body of the tool call."""
    extra_content: dict[str, Any] | None = None
    """Extra metadata for the tool call."""

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        if self.extra_content is None:
            data.pop("extra_content", None)
        return data


class ToolCallPart(BaseModel):
    """A part of the tool call."""

    arguments_part: str | None = None
    """A part of the arguments of the tool call."""


class CheckpointData(BaseModel):
    """Internal checkpoint data for linking LLM turns to platform history."""

    id: str


CHECKPOINT_ROLE = "_checkpoint"


_HEX_REVISION = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, eq=False, init=False, slots=True)
class HistorySourceBinding:
    """Host-only dependencies, never proof of completed generation or delivery."""

    scope: str
    persona_id: str
    _refs: tuple[tuple[str, str], ...] = field(repr=False)
    _external_refs: tuple[SourceReference, ...] = field(repr=False)
    complete: bool = True
    base: "HistorySourceBinding | None" = field(default=None, repr=False)

    def __init__(
        self,
        scope,
        persona_id,
        source_refs,
        complete=True,
        *,
        base=None,
        external_refs=(),
        _ancestor_maps=None,
    ):
        """Construct an immutable shared dependency node.

        Args:
            scope: Actual physical account/window key from the source owner.
            persona_id: Persona selected by the original host.
            source_refs: New exact source ID/revision pairs, without source text.
            complete: Whether all contributing dependencies are known, not whether
                generation or delivery completed successfully.
            base: Previously validated dependencies in the same scope/persona.
            external_refs: Exact registered external sources newly consumed here.
        """
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "persona_id", persona_id)
        object.__setattr__(self, "_refs", source_refs)
        object.__setattr__(
            self,
            "_external_refs",
            tuple(
                SourceReference.model_validate(
                    ref.model_dump(exclude={"positions", "video"})
                )
                if isinstance(ref, ImageSourceReference)
                else ref
                for ref in external_refs
            )
            if isinstance(external_refs, tuple)
            else external_refs,
        )
        object.__setattr__(self, "complete", complete)
        object.__setattr__(self, "base", base)
        self._validate(_ancestor_maps=_ancestor_maps)

    def __post_init__(self):
        self._validate()

    def _validate(self, *, _ancestor_maps=None):
        """Validate new references without re-expanding every older node.

        Raises:
            ValueError: The owner, reference structure or inherited revision conflicts.
        """
        if (
            not isinstance(self.scope, str)
            or not self.scope
            or not isinstance(self.persona_id, str)
            or not self.persona_id
            or type(self.complete) is not bool
            or not isinstance(self._refs, tuple)
            or not isinstance(self._external_refs, tuple)
            or (not self._refs and not self._external_refs and self.base is None)
            or (
                self.base is not None
                and (
                    not isinstance(self.base, HistorySourceBinding)
                    or self.base.scope != self.scope
                    or self.base.persona_id != self.persona_id
                )
            )
        ):
            raise ValueError("Invalid history source binding")
        external_ids = {}
        for reference in self._external_refs:
            if (
                not isinstance(reference, SourceReference)
                or reference.scope != self.scope
                or reference.persona_id != self.persona_id
                or reference.namespace == "platform"
            ):
                raise ValueError("Invalid external source binding")
            identity = reference.namespace, reference.source_id
            previous_revision = external_ids.get(identity)
            if (
                previous_revision is not None
                and previous_revision != reference.revision
            ):
                raise ValueError("Conflicting external source revision")
            external_ids[identity] = reference.revision
        # Scan each ancestor once when a checkpoint adds many dependencies.
        # Each ancestor has already checked its own inherited revisions.
        if _ancestor_maps is not None and self.base is not None:
            base_native_map, base_ext_map = _ancestor_maps
            for identity, expected in external_ids.items():
                inherited_rev = base_ext_map.get(identity)
                if inherited_rev is not None and inherited_rev != expected:
                    raise ValueError("Conflicting external source revision")
        else:
            parent = self.base
            while parent is not None and external_ids:
                for inherited in parent._external_refs:
                    expected = external_ids.get(
                        (inherited.namespace, inherited.source_id)
                    )
                    if expected is not None and expected != inherited.revision:
                        raise ValueError("Conflicting external source revision")
                parent = parent.base
        identities = {}
        for ref in self._refs:
            if (
                not isinstance(ref, tuple)
                or len(ref) != 2
                or not isinstance(ref[0], str)
                or ref[0] in {"", "0"}
                or not isinstance(ref[1], str)
                or len(ref[1]) != 64
                or _HEX_REVISION.fullmatch(ref[1]) is None
                or ref[0] in identities
            ):
                raise ValueError("Invalid history source binding reference")
            identities[ref[0]] = ref[1]
        if _ancestor_maps is not None and self.base is not None:
            base_native_map, _ = _ancestor_maps
            for identity, expected in identities.items():
                inherited_rev = base_native_map.get(identity)
                if inherited_rev is not None and inherited_rev != expected:
                    raise ValueError("Conflicting history source binding revision")
        else:
            parent = self.base
            while parent is not None and identities:
                for identity, revision in parent._refs:
                    expected = identities.get(identity)
                    if expected is not None and expected != revision:
                        raise ValueError("Conflicting history source binding revision")
                parent = parent.base

    @property
    def source_refs(self):
        """Expand dependencies only for an actual authorization or summary read.

        Returns:
            Complete exact dependencies without recursively materializing every
            ancestor during ordinary history loading.
        """
        if self.base is None:
            return self._refs
        refs = set()
        current = self
        while current is not None:
            refs.update(current._refs)
            current = current.base
        return tuple(sorted(refs))

    def __eq__(self, other):
        if self is other:
            return True
        if not isinstance(other, HistorySourceBinding):
            return NotImplemented
        return (
            self.scope == other.scope
            and self.persona_id == other.persona_id
            and self.complete == other.complete
            and self.source_refs == other.source_refs
            and self.external_refs == other.external_refs
        )

    @property
    def external_refs(self):
        """Expand shared registered-source dependencies for actual access reads.

        Returns:
            Exact immutable references in deterministic source order.
        """
        found = {}
        current = self
        while current is not None:
            for ref in current._external_refs:
                found[(ref.namespace, ref.source_id, ref.revision)] = ref
            current = current.base
        return tuple(found[key] for key in sorted(found))

    def __deepcopy__(self, memo):
        """Share this validated immutable graph when native messages are copied.

        Args:
            memo: Standard copy memo, shared with the containing Message copy.

        Returns:
            This immutable value, without recursively copying old dependencies.
        """
        memo[id(self)] = self
        return self


class VoiceDeliveryEvidence(BaseModel):
    """Program-owned speech input and actual platform acceptance, never hearing."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["voice"] = "voice"
    text_evidence: Literal["synthesis_input"] = "synthesis_input"
    state: Literal["protocol_accepted"] = "protocol_accepted"
    job_id: str = Field(min_length=1)
    message_ids: tuple[str, ...] = ()
    recipient_delivery_confirmed: Literal[False] = False


class Message(BaseModel):
    """A message in a conversation."""

    role: Literal[
        "system",
        "user",
        "assistant",
        "tool",
        "_checkpoint",
    ]

    content: str | list[ContentPart] | CheckpointData | None = None
    """The content of the message."""

    tool_calls: list[ToolCall] | list[dict] | None = None
    """The tool calls of the message."""

    tool_call_id: str | None = None
    """The ID of the tool call."""

    _no_save: bool = PrivateAttr(default=False)
    _checkpoint_after: CheckpointData | None = PrivateAttr(default=None)
    _cache_boundary: bool = PrivateAttr(default=False)
    _source_binding: HistorySourceBinding | None = PrivateAttr(default=None)
    _reply_delivery: VoiceDeliveryEvidence | None = PrivateAttr(default=None)
    _current_model_turn: bool = PrivateAttr(default=False)

    def for_delivery_context(self):
        """Project voice input attribution for chat and both summary consumers.

        Returns:
            This ordinary message, or an independent provider-facing voice view.
            Canonical wording, reasoning and native source dependencies stay intact.
        """
        if self._reply_delivery is None or self.role != "assistant":
            return self
        view = self.model_copy(deep=False)
        view._reply_delivery = None
        prefix = "[Voice synthesis input; platform accepted; exact transcript and recipient hearing unverified]\n"
        if isinstance(self.content, str):
            view.content = prefix + self.content
        elif isinstance(self.content, list):
            parts, labeled = [], False
            for part in self.content:
                if isinstance(part, TextPart) and not labeled:
                    part = part.model_copy(update={"text": prefix + part.text})
                    labeled = True
                parts.append(part)
            view.content = parts
        return view

    @model_validator(mode="after")
    def check_content_required(self):
        if self.role == CHECKPOINT_ROLE:
            if not isinstance(self.content, CheckpointData):
                raise ValueError("checkpoint message content must be CheckpointData")
            return self

        if isinstance(self.content, CheckpointData):
            raise ValueError("CheckpointData is only allowed for role='_checkpoint'")

        # assistant + tool_calls is not None: allow content to be None
        if self.role == "assistant" and self.tool_calls is not None:
            return self

        # other all cases: content is required
        if self.content is None:
            raise ValueError(
                "content is required unless role='assistant' and tool_calls is not None"
            )
        return self

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        if self.tool_calls is None:
            data.pop("tool_calls", None)
        if self.tool_call_id is None:
            data.pop("tool_call_id", None)
        return data


class AssistantMessageSegment(Message):
    """A message segment from the assistant."""

    role: Literal["assistant"] = "assistant"


class ToolCallMessageSegment(Message):
    """A message segment representing a tool call."""

    role: Literal["tool"] = "tool"


class UserMessageSegment(Message):
    """A message segment from the user."""

    role: Literal["user"] = "user"


class SystemMessageSegment(Message):
    """A message segment from the system."""

    role: Literal["system"] = "system"


class CheckpointMessageSegment(Message):
    """Internal checkpoint segment for persisted conversation history."""

    role: Literal["_checkpoint"] = "_checkpoint"
    content: CheckpointData | None = None


def is_checkpoint_message(message: Message | dict) -> bool:
    """Return whether a message is an internal checkpoint."""
    if isinstance(message, Message):
        return message.role == CHECKPOINT_ROLE
    return isinstance(message, dict) and message.get("role") == CHECKPOINT_ROLE


def get_checkpoint_id(message: Message | dict) -> str | None:
    """Return the checkpoint id from an internal checkpoint message."""
    if not is_checkpoint_message(message):
        return None

    content = (
        message.content if isinstance(message, Message) else message.get("content")
    )
    if isinstance(content, CheckpointData):
        return content.id
    if isinstance(content, dict):
        checkpoint_id = content.get("id")
        return (
            checkpoint_id if isinstance(checkpoint_id, str) and checkpoint_id else None
        )
    return None


def strip_checkpoint_messages(history: list[dict]) -> list[dict]:
    """Remove internal checkpoint messages from provider-facing history."""
    return [message for message in history if not is_checkpoint_message(message)]


def _get_checkpoint_data(message: Message | dict) -> CheckpointData | None:
    if not is_checkpoint_message(message):
        return None

    content = (
        message.content if isinstance(message, Message) else message.get("content")
    )
    if isinstance(content, CheckpointData):
        return content
    if isinstance(content, dict):
        try:
            return CheckpointData.model_validate(content)
        except ValidationError:
            return None
    return None


def _binding_digest(
    scope: str,
    persona_id: str,
    complete: bool,
    full_native: Iterable[tuple[str, ...]],
    full_ext: Iterable[SourceReference | tuple[str, str, str]],
    *,
    role: str = "",
) -> str:
    """Compute a deterministic canonical digest for a resolved source binding.

    Args:
        scope: Source scope string.
        persona_id: Persona identifier.
        complete: Whether the binding represents complete lineage.
        full_native: Resolved native source reference tuples.
        full_ext: Resolved external SourceReference entries or (namespace, source_id, revision) tuples.
        role: Intrinsic message role (e.g. ``"user"`` or ``"assistant"``), invariant across
            re-serialization and incremental append slices.

    Returns:
        16-character lowercase SHA-256 hex prefix.
    """
    native_rows = [
        ref
        if type(ref) is tuple
        and len(ref) == 2
        and type(ref[0]) is str
        and type(ref[1]) is str
        else tuple(str(part) for part in ref)
        for ref in full_native
    ]
    native_rows.sort()
    ext_rows = [
        (ref.namespace, ref.source_id, ref.revision)
        if hasattr(ref, "namespace")
        else (
            ref
            if type(ref) is tuple
            and len(ref) == 3
            and type(ref[0]) is str
            and type(ref[1]) is str
            and type(ref[2]) is str
            else (str(ref[0]), str(ref[1]), str(ref[2]))
        )
        for ref in full_ext
    ]
    ext_rows.sort()
    payload = json.dumps(
        [
            scope,
            persona_id,
            bool(complete),
            str(role or ""),
            native_rows,
            ext_rows,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


_NO_BINDING_SENTINEL = object()
_BIND_PREFIX_CACHE: OrderedDict[tuple, tuple] = OrderedDict()
_BIND_PREFIX_CACHE_MAX = 8
_BIND_PREFIX_CACHE_LOCK = threading.Lock()
_BINDING_ALLOWED_KEYS = frozenset(
    {
        "version",
        "scope",
        "persona_id",
        "source_refs",
        "complete",
        "base",
        "base_digest",
        "external_refs",
    }
)
_EXT_REF_KEYS = frozenset(
    {"scope", "persona_id", "namespace", "source_id", "revision"}
)


def _raw_binding_fingerprint(binding: Any) -> bytes | None:
    """Return a strict-typed 256-bit digest for a persisted raw binding dict.

    Returns ``None`` on any type or key anomaly so callers fall back to full
    validation and preserve exact error semantics.
    """
    if type(binding) is not dict:
        return None
    if not _BINDING_ALLOWED_KEYS.issuperset(binding):
        return None
    version = binding.get("version")
    scope = binding.get("scope")
    persona_id = binding.get("persona_id")
    source_refs = binding.get("source_refs")
    complete = binding.get("complete")
    if (
        type(version) is not int
        or type(scope) is not str
        or type(persona_id) is not str
        or type(source_refs) is not list
        or type(complete) is not bool
    ):
        return None
    has_base = "base" in binding
    base_val = binding.get("base")
    if has_base and type(base_val) is not int:
        return None
    has_digest = "base_digest" in binding
    digest_val = binding.get("base_digest")
    if has_digest and type(digest_val) is not str:
        return None
    has_ext = "external_refs" in binding
    ext_val = binding.get("external_refs")
    if has_ext and type(ext_val) is not list:
        return None
    for ref in source_refs:
        if (
            type(ref) is not list
            or len(ref) != 2
            or type(ref[0]) is not str
            or type(ref[1]) is not str
        ):
            return None
    ext_canonical = None
    if has_ext:
        ext_canonical = []
        for eref in ext_val:
            if type(eref) is not dict or len(eref) != 5 or not _EXT_REF_KEYS.issuperset(eref):
                return None
            vals = (
                eref.get("scope"),
                eref.get("persona_id"),
                eref.get("namespace"),
                eref.get("source_id"),
                eref.get("revision"),
            )
            if any(type(v) is not str for v in vals):
                return None
            ext_canonical.append(vals)
    payload = json.dumps(
        [
            version,
            scope,
            persona_id,
            source_refs,
            complete,
            base_val if has_base else None,
            digest_val if has_digest else None,
            ext_canonical,
            has_base,
            has_digest,
            has_ext,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.blake2b(payload.encode("utf-8"), digest_size=32).digest()


def _binding_cache_key(history: list[dict]) -> tuple | None:
    """Derive a stable cache key from the first bound item in ``history``."""
    for index, item in enumerate(history):
        if not isinstance(item, dict) or is_checkpoint_message(item):
            continue
        binding = item.get("_source_binding")
        if (
            type(binding) is dict
            and isinstance(binding.get("scope"), str)
            and isinstance(binding.get("persona_id"), str)
        ):
            srefs = binding.get("source_refs")
            first_ref = (
                tuple(srefs[0])
                if isinstance(srefs, list)
                and srefs
                and isinstance(srefs[0], list)
                and len(srefs[0]) == 2
                and type(srefs[0][0]) is str
                and type(srefs[0][1]) is str
                else None
            )
            return (index, binding["scope"], binding["persona_id"], first_ref)
    return None


def bind_checkpoint_messages(history: list[dict]) -> list[Message]:
    """Load persisted history and bind checkpoint segments to prior messages."""
    messages: list[Message] = []
    bindings: dict[int, HistorySourceBinding] = {}
    binding_roles: dict[int, str] = {}
    native_maps: dict[int, dict[str, str]] = {}
    ext_maps: dict[int, dict[tuple[str, str], str]] = {}
    # Incremental sorted key/json-fragment lists aligned with native_maps/ext_maps
    # so base_digest verification stays bit-identical to _binding_digest without
    # re-sorting and re-serializing all ancestors on every message.
    sorted_n_keys: dict[int, list[tuple[str, str]]] = {}
    sorted_n_json: dict[int, list[str]] = {}
    sorted_e_keys: dict[int, list[tuple[str, str, str]]] = {}
    sorted_e_json: dict[int, list[str]] = {}
    digest_cache: dict[int, str] = {}
    native_pool = {}
    external_pool = {}

    cache_key = _binding_cache_key(history) if len(history) >= 8 else None
    cached_prefix = None
    if cache_key is not None:
        with _BIND_PREFIX_CACHE_LOCK:
            cached_prefix = _BIND_PREFIX_CACHE.get(cache_key)
            if cached_prefix is not None:
                _BIND_PREFIX_CACHE.move_to_end(cache_key)

    prefix_matching = cached_prefix is not None
    new_prefix_entries: list[tuple] | None = [] if cache_key is not None else None

    # Count forward base references once so linear chains transfer ancestor maps
    # in place and release dead ancestor dicts immediately instead of O(N^2) copies.
    base_ref_counts: dict[int, int] = {}
    for idx, item in enumerate(history):
        if isinstance(item, dict) and "_source_binding" in item:
            raw_b = item["_source_binding"]
            if type(raw_b) is dict:
                b_idx = raw_b.get("base")
                if type(b_idx) is int and 0 <= b_idx < idx:
                    base_ref_counts[b_idx] = base_ref_counts.get(b_idx, 0) + 1

    def _encode_native_frag(sid: str, rev: str) -> str:
        return json.dumps([sid, rev], ensure_ascii=False, separators=(",", ":"))

    def _encode_ext_frag(ns: str, sid: str, rev: str) -> str:
        return json.dumps([ns, sid, rev], ensure_ascii=False, separators=(",", ":"))

    def _ensure_ancestor_maps(idx: int, node: HistorySourceBinding):
        nmap = native_maps.get(idx)
        if nmap is not None:
            return nmap, ext_maps[idx]
        nmap = dict(node.source_refs)
        emap = {(ref.namespace, ref.source_id): ref.revision for ref in node.external_refs}
        native_maps[idx] = nmap
        ext_maps[idx] = emap
        n_keys = sorted(nmap.items())
        sorted_n_keys[idx] = n_keys
        sorted_n_json[idx] = [_encode_native_frag(sid, rev) for sid, rev in n_keys]
        e_keys = sorted((ns, sid, rev) for (ns, sid), rev in emap.items())
        sorted_e_keys[idx] = e_keys
        sorted_e_json[idx] = [_encode_ext_frag(ns, sid, rev) for ns, sid, rev in e_keys]
        return nmap, emap

    def native_pair(raw):
        pair = tuple(raw)
        if len(pair) == 2 and type(pair[0]) is type(pair[1]) is str:
            return native_pool.setdefault(pair, pair)
        return pair

    def external_pointer(raw):
        if type(raw) is dict and len(raw) == 5:
            key = tuple(
                raw.get(k)
                for k in ("scope", "persona_id", "namespace", "source_id", "revision")
            )
            if all(type(v) is str for v in key):
                if key not in external_pool:
                    external_pool[key] = SourceReference.model_validate(raw)
                return external_pool[key]
        return SourceReference.model_validate(raw)

    for index, item in enumerate(history):
        is_cp = is_checkpoint_message(item)
        if prefix_matching:
            if index < len(cached_prefix):
                c_is_cp, c_role, c_fp, c_bound = cached_prefix[index]
                if is_cp:
                    if c_is_cp:
                        checkpoint = _get_checkpoint_data(item)
                        if checkpoint is not None and messages:
                            messages[-1]._checkpoint_after = checkpoint
                        if new_prefix_entries is not None:
                            new_prefix_entries.append(cached_prefix[index])
                        continue
                    prefix_matching = False
                elif not c_is_cp:
                    role_str = str(item.get("role") or "")
                    has_b = "_source_binding" in item
                    matched_binding = False
                    if role_str == c_role:
                        if not has_b and c_fp is _NO_BINDING_SENTINEL:
                            matched_binding = True
                        elif has_b and c_fp is not _NO_BINDING_SENTINEL:
                            fp = _raw_binding_fingerprint(item["_source_binding"])
                            matched_binding = fp is not None and fp == c_fp
                    if matched_binding:
                        message = Message.model_validate(item)
                        if item.get("_no_save"):
                            message._no_save = True
                        if item.get("_cache_boundary"):
                            message._cache_boundary = True
                        if "_reply_delivery" in item:
                            message._reply_delivery = VoiceDeliveryEvidence.model_validate(
                                item["_reply_delivery"]
                            )
                        if c_bound is not None:
                            message._source_binding = c_bound
                            bindings[index] = c_bound
                            binding_roles[index] = c_role
                        messages.append(message)
                        if new_prefix_entries is not None:
                            new_prefix_entries.append(cached_prefix[index])
                        continue
                    prefix_matching = False
                else:
                    prefix_matching = False
            else:
                prefix_matching = False

        if is_cp:
            checkpoint = _get_checkpoint_data(item)
            if checkpoint is not None and messages:
                messages[-1]._checkpoint_after = checkpoint
            if new_prefix_entries is not None:
                new_prefix_entries.append((True, "", _NO_BINDING_SENTINEL, None))
            continue

        message = Message.model_validate(item)
        if item.get("_no_save"):
            message._no_save = True
        if item.get("_cache_boundary"):
            message._cache_boundary = True
        if "_reply_delivery" in item:
            message._reply_delivery = VoiceDeliveryEvidence.model_validate(
                item["_reply_delivery"]
            )
        role_str = str(item.get("role") or "")
        if "_source_binding" in item:
            binding = item["_source_binding"]
            if (
                not isinstance(binding, dict)
                or set(binding) - {"base", "base_digest", "external_refs"}
                != {"version", "scope", "persona_id", "source_refs", "complete"}
                or type(binding["version"]) is not int
                or binding["version"] != 1
                or not isinstance(binding["source_refs"], list)
                or any(not isinstance(ref, list) for ref in binding["source_refs"])
            ):
                raise ValueError("Invalid persisted history source binding")
            refs = tuple(native_pair(ref) for ref in binding["source_refs"])
            base = None
            base_index = None
            ancestor_maps = None
            if "base" in binding:
                base_index = binding["base"]
                base = bindings.get(base_index) if type(base_index) is int else None
                if (
                    base is None
                    or base_index >= index
                    or base.scope != binding["scope"]
                    or base.persona_id != binding["persona_id"]
                ):
                    raise ValueError("Invalid prior history source binding")
                ancestor_maps = _ensure_ancestor_maps(base_index, base)
            if "base_digest" in binding:
                base_digest = binding["base_digest"]
                if (
                    base is None
                    or not isinstance(base_digest, str)
                    or not base_digest
                ):
                    raise ValueError("Invalid prior history source binding")
                expected_digest = digest_cache.get(base_index)
                if expected_digest is None:
                    n_frags = sorted_n_json.get(base_index)
                    e_frags = sorted_e_json.get(base_index)
                    if n_frags is not None and e_frags is not None:
                        header = json.dumps(
                            [
                                base.scope,
                                base.persona_id,
                                bool(base.complete),
                                str(binding_roles.get(base_index, "") or ""),
                            ],
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                        payload = (
                            f"{header[:-1]},[{','.join(n_frags)}],[{','.join(e_frags)}]]"
                        )
                        expected_digest = hashlib.sha256(
                            payload.encode("utf-8")
                        ).hexdigest()[:16]
                    else:
                        base_nmap, base_emap = ancestor_maps
                        expected_digest = _binding_digest(
                            base.scope,
                            base.persona_id,
                            base.complete,
                            base_nmap.items(),
                            ((ns, sid, rev) for (ns, sid), rev in base_emap.items()),
                            role=binding_roles.get(base_index, ""),
                        )
                    digest_cache[base_index] = expected_digest
                if base_digest != expected_digest:
                    raise ValueError("Invalid prior history source binding")
            ext_refs = tuple(
                external_pointer(ref) for ref in binding.get("external_refs", [])
            )
            message._source_binding = HistorySourceBinding(
                scope=binding["scope"],
                persona_id=binding["persona_id"],
                source_refs=refs,
                complete=binding["complete"],
                base=base,
                external_refs=ext_refs,
                _ancestor_maps=ancestor_maps,
            )
            bindings[index] = message._source_binding
            binding_roles[index] = role_str

            # Maintain ancestor maps only for nodes that still have future children.
            need_own_maps = base_ref_counts.get(index, 0) > 0
            can_transfer_base = False
            if base_index is not None:
                rem = base_ref_counts.get(base_index, 0) - 1
                if rem <= 0:
                    base_ref_counts.pop(base_index, None)
                    can_transfer_base = True
                else:
                    base_ref_counts[base_index] = rem

            if need_own_maps:
                if base_index is not None and can_transfer_base:
                    cur_nmap = native_maps.pop(base_index)
                    cur_emap = ext_maps.pop(base_index)
                    cur_nk = sorted_n_keys.pop(base_index)
                    cur_nj = sorted_n_json.pop(base_index)
                    cur_ek = sorted_e_keys.pop(base_index)
                    cur_ej = sorted_e_json.pop(base_index)
                elif ancestor_maps is not None:
                    cur_nmap = dict(ancestor_maps[0])
                    cur_emap = dict(ancestor_maps[1])
                    cur_nk = list(sorted_n_keys[base_index])
                    cur_nj = list(sorted_n_json[base_index])
                    cur_ek = list(sorted_e_keys[base_index])
                    cur_ej = list(sorted_e_json[base_index])
                else:
                    cur_nmap = {}
                    cur_emap = {}
                    cur_nk, cur_nj, cur_ek, cur_ej = [], [], [], []
                for sid, rev in refs:
                    if sid not in cur_nmap:
                        cur_nmap[sid] = rev
                        key_pair = (sid, rev)
                        pos = bisect.bisect_left(cur_nk, key_pair)
                        cur_nk.insert(pos, key_pair)
                        cur_nj.insert(pos, _encode_native_frag(sid, rev))
                for eref in ext_refs:
                    ekey = (eref.namespace, eref.source_id)
                    if ekey not in cur_emap:
                        cur_emap[ekey] = eref.revision
                        etriple = (eref.namespace, eref.source_id, eref.revision)
                        pos = bisect.bisect_left(cur_ek, etriple)
                        cur_ek.insert(pos, etriple)
                        cur_ej.insert(pos, _encode_ext_frag(*etriple))
                native_maps[index] = cur_nmap
                ext_maps[index] = cur_emap
                sorted_n_keys[index] = cur_nk
                sorted_n_json[index] = cur_nj
                sorted_e_keys[index] = cur_ek
                sorted_e_json[index] = cur_ej
            elif base_index is not None and can_transfer_base:
                native_maps.pop(base_index, None)
                ext_maps.pop(base_index, None)
                sorted_n_keys.pop(base_index, None)
                sorted_n_json.pop(base_index, None)
                sorted_e_keys.pop(base_index, None)
                sorted_e_json.pop(base_index, None)

            if new_prefix_entries is not None:
                fp = _raw_binding_fingerprint(binding)
                if fp is None:
                    new_prefix_entries = None
                else:
                    new_prefix_entries.append(
                        (False, role_str, fp, message._source_binding)
                    )
        elif new_prefix_entries is not None:
            new_prefix_entries.append((False, role_str, _NO_BINDING_SENTINEL, None))
        messages.append(message)

    if (
        cache_key is not None
        and new_prefix_entries is not None
        and bindings
        and (
            cached_prefix is None
            or not prefix_matching
            or len(new_prefix_entries) > len(cached_prefix)
        )
    ):
        frozen_entries = tuple(new_prefix_entries)
        with _BIND_PREFIX_CACHE_LOCK:
            _BIND_PREFIX_CACHE[cache_key] = frozen_entries
            _BIND_PREFIX_CACHE.move_to_end(cache_key)
            while len(_BIND_PREFIX_CACHE) > _BIND_PREFIX_CACHE_MAX:
                _BIND_PREFIX_CACHE.popitem(last=False)

    return messages


def bind_recent_checkpoint_messages(
    history: list[dict], *, limit: int = 6
) -> list[Message]:
    """Bind only the trailing user/assistant messages and their source-binding base chains.

    Avoids deserializing the entire archive when a consumer only inspects the
    most recent turns (e.g. ``short_response_sources``). Preserves exact
    ``HistorySourceBinding`` schema and ``base_digest`` validation for every
    resolved ancestor node.
    """
    if not history or limit <= 0:
        return []
    native_pool: dict[tuple[str, str], tuple[str, str]] = {}
    external_pool: dict[tuple[str, str, str, str, str], SourceReference] = {}
    resolved_bindings: dict[int, tuple[HistorySourceBinding, str]] = {}

    def native_pair(raw):
        pair = tuple(raw)
        if len(pair) == 2 and type(pair[0]) is type(pair[1]) is str:
            return native_pool.setdefault(pair, pair)
        return pair

    def external_pointer(raw):
        if type(raw) is dict and len(raw) == 5:
            key = tuple(
                raw.get(k)
                for k in ("scope", "persona_id", "namespace", "source_id", "revision")
            )
            if all(type(v) is str for v in key):
                if key not in external_pool:
                    external_pool[key] = SourceReference.model_validate(raw)
                return external_pool[key]
        return SourceReference.model_validate(raw)

    def resolve_binding_at(target_idx: int) -> HistorySourceBinding | None:
        item_at = history[target_idx]
        if not isinstance(item_at, dict) or "_source_binding" not in item_at:
            return None
        if target_idx in resolved_bindings:
            return resolved_bindings[target_idx][0]
        # Iterative post-order resolution of base chain.
        stack: list[tuple[int, bool]] = [(target_idx, False)]
        visiting: set[int] = set()
        while stack:
            idx, expanded = stack.pop()
            if idx in resolved_bindings:
                continue
            item = history[idx]
            if not isinstance(item, dict) or "_source_binding" not in item:
                raise ValueError("Invalid prior history source binding")
            binding = item["_source_binding"]
            if (
                not isinstance(binding, dict)
                or set(binding) - {"base", "base_digest", "external_refs"}
                != {"version", "scope", "persona_id", "source_refs", "complete"}
                or type(binding["version"]) is not int
                or binding["version"] != 1
                or not isinstance(binding["source_refs"], list)
                or any(not isinstance(ref, list) for ref in binding["source_refs"])
            ):
                raise ValueError("Invalid persisted history source binding")
            has_base = "base" in binding
            base_index = binding["base"] if has_base else None
            if not expanded:
                if has_base:
                    if (
                        type(base_index) is not int
                        or base_index < 0
                        or base_index >= idx
                        or base_index in visiting
                    ):
                        raise ValueError("Invalid prior history source binding")
                    if base_index not in resolved_bindings:
                        visiting.add(idx)
                        stack.append((idx, True))
                        stack.append((base_index, False))
                        continue
            else:
                visiting.discard(idx)
            base = None
            base_role = ""
            if has_base:
                entry = resolved_bindings.get(base_index)
                if entry is None:
                    raise ValueError("Invalid prior history source binding")
                base, base_role = entry
                if (
                    base.scope != binding["scope"]
                    or base.persona_id != binding["persona_id"]
                ):
                    raise ValueError("Invalid prior history source binding")
            if "base_digest" in binding:
                base_digest = binding["base_digest"]
                if (
                    base is None
                    or not isinstance(base_digest, str)
                    or not base_digest
                    or base_digest
                    != _binding_digest(
                        base.scope,
                        base.persona_id,
                        base.complete,
                        base.source_refs,
                        base.external_refs,
                        role=base_role,
                    )
                ):
                    raise ValueError("Invalid prior history source binding")
            refs = tuple(native_pair(ref) for ref in binding["source_refs"])
            obj = HistorySourceBinding(
                scope=binding["scope"],
                persona_id=binding["persona_id"],
                source_refs=refs,
                complete=binding["complete"],
                base=base,
                external_refs=tuple(
                    external_pointer(ref) for ref in binding.get("external_refs", [])
                ),
            )
            resolved_bindings[idx] = (obj, str(item.get("role") or ""))
        return resolved_bindings[target_idx][0]

    tail_reversed: list[Message] = []
    for idx in range(len(history) - 1, -1, -1):
        item = history[idx]
        if is_checkpoint_message(item):
            continue
        if not isinstance(item, dict):
            return []
        if (
            item.get("_no_save")
            or item.get("role") not in {"user", "assistant"}
            or item.get("tool_calls")
        ):
            continue
        message = Message.model_validate(item)
        if item.get("_no_save"):
            message._no_save = True
        if item.get("_cache_boundary"):
            message._cache_boundary = True
        if "_reply_delivery" in item:
            message._reply_delivery = VoiceDeliveryEvidence.model_validate(
                item["_reply_delivery"]
            )
        if "_source_binding" in item:
            message._source_binding = resolve_binding_at(idx)
        tail_reversed.append(message)
        if message._source_binding is None or len(tail_reversed) >= limit:
            break
    tail_reversed.reverse()
    return tail_reversed


def dump_messages_with_checkpoints(
    messages: list[Message], *, start_index: int = 0
) -> list[dict]:
    """Dump runtime messages and reinsert bound checkpoint segments.

    Args:
        messages: Runtime messages in canonical order.
        start_index: Optional message index where serialization begins. When
            ``start_index > 0``, prefix messages ``messages[:start_index]`` are
            not serialized with ``model_dump()``; only the exact record offsets
            and binding metadata needed for ``base`` / ``base_digest`` delta
            compression of ``messages[start_index:]`` are tracked.
    """
    max_base_chain_depth = 64
    max_recent_bases = 16
    start_index = max(0, min(start_index, len(messages)))
    dumped: list[dict] = []
    binding_indices: dict[int, int] = {}
    binding_full: dict[int, tuple[frozenset, frozenset]] = {}
    binding_meta: dict[int, tuple[str, str, bool, str]] = {}
    binding_digests: dict[int, str] = {}
    base_depths: dict[int, int] = {}
    recent_bases: dict[tuple[str, str], list[int]] = {}

    def _get_digest(idx: int) -> str:
        cached = binding_digests.get(idx)
        if cached is not None:
            return cached
        sc, pid, comp, role = binding_meta[idx]
        fn, fe = binding_full[idx]
        digest = _binding_digest(sc, pid, comp, fn, fe, role=role)
        binding_digests[idx] = digest
        return digest

    record_idx = 0
    if start_index > 0:
        needed_prefix_bindings: set[int] = set()
        for message in messages[start_index:]:
            anc = (
                message._source_binding.base
                if message._source_binding is not None
                else None
            )
            while anc is not None and id(anc) not in needed_prefix_bindings:
                needed_prefix_bindings.add(id(anc))
                anc = anc.base
        tail_prefix_msg_indices: set[int] = set()
        per_bucket_counts: dict[tuple[str, str], int] = {}
        for msg_i in range(start_index - 1, -1, -1):
            b = messages[msg_i]._source_binding
            if b is None:
                continue
            bkey = (b.scope, b.persona_id)
            cnt = per_bucket_counts.get(bkey, 0)
            if cnt < max_recent_bases:
                tail_prefix_msg_indices.add(msg_i)
                per_bucket_counts[bkey] = cnt + 1
        for msg_i in range(start_index):
            message = messages[msg_i]
            binding = message._source_binding
            if binding is not None and (
                id(binding) in needed_prefix_bindings
                or msg_i in tail_prefix_msg_indices
            ):
                anc = binding.base
                anc_idx = binding_indices.get(id(anc)) if anc is not None else None
                if anc_idx is not None:
                    anc_native, anc_ext = binding_full[anc_idx]
                    full_native = (
                        anc_native | frozenset(binding._refs)
                        if binding._refs
                        else anc_native
                    )
                    full_ext = (
                        anc_ext | frozenset(binding._external_refs)
                        if binding._external_refs
                        else anc_ext
                    )
                    depth = base_depths[anc_idx] + 1
                else:
                    depth = 0
                    walk = binding.base
                    while walk is not None:
                        w_idx = binding_indices.get(id(walk))
                        if w_idx is not None:
                            depth += base_depths[w_idx] + 1
                            break
                        depth += 1
                        walk = walk.base
                    full_native = frozenset(binding.source_refs)
                    full_ext = frozenset(binding.external_refs)
                dumped_idx = record_idx
                base_depths[dumped_idx] = depth
                binding_indices.setdefault(id(binding), dumped_idx)
                binding_full[dumped_idx] = (full_native, full_ext)
                binding_meta[dumped_idx] = (
                    binding.scope,
                    binding.persona_id,
                    binding.complete,
                    str(message.role or ""),
                )
                if (full_native or full_ext) and depth < max_base_chain_depth:
                    bucket_key = (binding.scope, binding.persona_id)
                    bucket = recent_bases.setdefault(bucket_key, [])
                    existing_pos = next(
                        (
                            pos
                            for pos, idx in enumerate(bucket)
                            if binding_full[idx] == (full_native, full_ext)
                        ),
                        None,
                    )
                    if existing_pos is None:
                        bucket.append(dumped_idx)
                        if len(bucket) > max_recent_bases:
                            del bucket[:-max_recent_bases]
                    elif depth < base_depths[bucket[existing_pos]]:
                        bucket[existing_pos] = dumped_idx
            record_idx += 1 + int(message._checkpoint_after is not None)

    for message in messages[start_index:]:
        message_data = message.model_dump()
        if message._reply_delivery is not None:
            message_data["_reply_delivery"] = message._reply_delivery.model_dump(
                mode="json"
            )
        if isinstance(message.content, list):
            message_data["content"] = [
                part.model_dump_for_context(include_sources=True)
                for part in message.content
                if not getattr(part, "_no_save", False)
            ]
        if message._source_binding is not None:
            binding = message._source_binding
            base_index = None
            ancestor = binding.base
            while ancestor is not None:
                anc_idx = binding_indices.get(id(ancestor))
                if anc_idx is not None and base_depths[anc_idx] < max_base_chain_depth:
                    base_index = anc_idx
                    break
                ancestor = ancestor.base
            if base_index is not None and ancestor is binding.base:
                refs = binding._refs
                external = binding._external_refs
            elif base_index is not None:
                anc_native, anc_ext = binding_full[base_index]
                refs = tuple(r for r in binding.source_refs if r not in anc_native)
                external = tuple(r for r in binding.external_refs if r not in anc_ext)
            else:
                refs = binding.source_refs
                external = binding.external_refs
            if base_index is not None:
                anc_native, anc_ext = binding_full[base_index]
                full_native = anc_native | frozenset(refs) if refs else anc_native
                full_ext = anc_ext | frozenset(external) if external else anc_ext
            else:
                full_native = frozenset(refs)
                full_ext = frozenset(external)
            bucket_key = (binding.scope, binding.persona_id)
            near_depth_cliff = (
                base_index is not None
                and base_depths[base_index] >= max_base_chain_depth - 1
            )
            if len(refs) + len(external) >= 8 or near_depth_cliff:
                best_saved = (
                    len(binding_full[base_index][0]) + len(binding_full[base_index][1])
                    if base_index is not None
                    else 0
                )
                best_idx = base_index
                # Preserve non-empty local _refs for same-turn multi-bubble matching.
                must_keep_native = bool(binding._refs)
                for cand_idx in recent_bases.get(bucket_key, ()):
                    if base_depths[cand_idx] >= max_base_chain_depth:
                        continue
                    cand_native, cand_ext = binding_full[cand_idx]
                    if not (cand_native <= full_native and cand_ext <= full_ext):
                        continue
                    if must_keep_native and not (cand_native < full_native):
                        continue
                    saved = len(cand_native) + len(cand_ext)
                    if saved > best_saved or (
                        saved == best_saved
                        and best_idx is not None
                        and base_depths[cand_idx] < base_depths[best_idx]
                    ):
                        best_saved = saved
                        best_idx = cand_idx
                if best_idx != base_index:
                    base_index = best_idx
                    cand_native, cand_ext = binding_full[base_index]
                    refs = tuple(r for r in binding.source_refs if r not in cand_native)
                    external = tuple(
                        r for r in binding.external_refs if r not in cand_ext
                    )
            if (
                base_index is not None
                and base_depths[base_index] >= max_base_chain_depth - 1
                and (full_native or full_ext)
            ):
                has_shallow_equivalent = any(
                    base_depths[idx] < max_base_chain_depth - 1
                    and binding_full[idx] == (full_native, full_ext)
                    for idx in recent_bases.get(bucket_key, ())
                )
                if not has_shallow_equivalent:
                    # Emit a periodic full checkpoint anchor (base=None, depth=0)
                    # instead of pinning later messages to a depth=63 ancestor
                    # and re-emitting all cumulative refs on every turn.
                    base_index = None
                    refs = binding.source_refs
                    external = binding.external_refs
            message_data["_source_binding"] = {
                "version": 1,
                "scope": binding.scope,
                "persona_id": binding.persona_id,
                "source_refs": [list(ref) for ref in refs],
                "complete": binding.complete,
            }
            if base_index is not None:
                message_data["_source_binding"]["base"] = base_index
                message_data["_source_binding"]["base_digest"] = _get_digest(base_index)
            if external:
                message_data["_source_binding"]["external_refs"] = [
                    ref.model_dump(mode="json") for ref in external
                ]
            dumped_idx = record_idx
            depth = (base_depths[base_index] + 1) if base_index is not None else 0
            base_depths[dumped_idx] = depth
            binding_indices.setdefault(id(binding), dumped_idx)
            binding_full[dumped_idx] = (full_native, full_ext)
            binding_meta[dumped_idx] = (
                binding.scope,
                binding.persona_id,
                binding.complete,
                str(message.role or ""),
            )
            if (full_native or full_ext) and depth < max_base_chain_depth:
                bucket = recent_bases.setdefault(bucket_key, [])
                existing_pos = next(
                    (
                        pos
                        for pos, idx in enumerate(bucket)
                        if binding_full[idx] == (full_native, full_ext)
                    ),
                    None,
                )
                if existing_pos is None:
                    bucket.append(dumped_idx)
                    if len(bucket) > max_recent_bases:
                        del bucket[:-max_recent_bases]
                elif depth < base_depths[bucket[existing_pos]]:
                    bucket[existing_pos] = dumped_idx
        dumped.append(message_data)
        record_idx += 1
        if message._checkpoint_after is not None:
            dumped.append(
                CheckpointMessageSegment(content=message._checkpoint_after).model_dump()
            )
            record_idx += 1
    return dumped
