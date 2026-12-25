"""Standalone regressions for bound-history media integrity and dashboard edits."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.message import (
    HistorySourceBinding,
    ImageSourceReference,
    ImageURLPart,
    Message,
    SourceReference,
    TextPart,
)
from astrbot.core.source_visuals import SourceVisuals
from astrbot.core.utils import owned_media
from astrbot.core.utils.owned_media import (
    HISTORY_IMAGE_PREFIX,
    OwnedMediaMissingError,
    restore_history_image,
    restore_history_json,
)
from astrbot.dashboard.services.conversation_service import (
    ConversationService,
    ConversationServiceError,
)

PAYLOAD = b"history image bytes"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
URL = f"{HISTORY_IMAGE_PREFIX}png/{DIGEST}"


def _reference(digest=DIGEST, mime="png"):
    return f"{HISTORY_IMAGE_PREFIX}{mime}/{digest}"


def _history(*urls):
    return [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": url}} for url in urls
            ],
        }
    ]


def _write_media(root: Path, payload: bytes = PAYLOAD, digest: str | None = None):
    root.mkdir(parents=True, exist_ok=True)
    digest = digest or hashlib.sha256(payload).hexdigest()
    path = root / f"{digest}.media"
    path.write_bytes(payload)
    return path, _reference(digest)


def test_owned_media_missing_is_specific_value_error(tmp_path):
    with pytest.raises(OwnedMediaMissingError) as caught:
        restore_history_image(URL, tmp_path)
    assert isinstance(caught.value, ValueError)


def test_owned_media_invalid_uri_is_plain_value_error(tmp_path):
    with pytest.raises(ValueError) as caught:
        restore_history_image("not-an-owned-reference", tmp_path)
    assert not isinstance(caught.value, OwnedMediaMissingError)


@pytest.mark.parametrize("dangling", [False, True])
def test_owned_media_symlinks_are_plain_value_error(tmp_path, dangling):
    path = tmp_path / f"{DIGEST}.media"
    target = tmp_path / "target.media"
    if not dangling:
        target.write_bytes(PAYLOAD)
    try:
        path.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises(ValueError) as caught:
        restore_history_image(URL, tmp_path)
    assert not isinstance(caught.value, OwnedMediaMissingError)


def test_owned_media_directory_is_plain_value_error(tmp_path):
    (tmp_path / f"{DIGEST}.media").mkdir()
    with pytest.raises(ValueError) as caught:
        restore_history_image(URL, tmp_path)
    assert not isinstance(caught.value, OwnedMediaMissingError)


def test_owned_media_empty_is_plain_value_error(tmp_path):
    _, reference = _write_media(tmp_path, b"")
    with pytest.raises(ValueError) as caught:
        restore_history_image(reference, tmp_path)
    assert not isinstance(caught.value, OwnedMediaMissingError)


def test_owned_media_oversized_is_plain_value_error(tmp_path, monkeypatch):
    path, reference = _write_media(tmp_path)
    monkeypatch.setattr(owned_media, "_HISTORY_IMAGE_MAX_BYTES", 1)
    with pytest.raises(ValueError, match="checksum mismatch") as caught:
        restore_history_image(reference, tmp_path)
    assert path.exists()
    assert not isinstance(caught.value, OwnedMediaMissingError)


def test_owned_media_checksum_mismatch_is_plain_value_error(tmp_path):
    _, reference = _write_media(tmp_path, b"corrupt", DIGEST)
    with pytest.raises(ValueError) as caught:
        restore_history_image(reference, tmp_path)
    assert not isinstance(caught.value, OwnedMediaMissingError)


@pytest.mark.parametrize("error", [PermissionError("denied"), OSError("io failure")])
def test_owned_media_open_oserrors_are_plain_value_error(tmp_path, monkeypatch, error):
    _write_media(tmp_path)

    def fail_open(*args, **kwargs):
        raise error

    monkeypatch.setattr(Path, "open", fail_open)
    with pytest.raises(ValueError) as caught:
        restore_history_image(URL, tmp_path)
    assert not isinstance(caught.value, OwnedMediaMissingError)


def test_restore_history_json_strict_default_and_lenient_missing(tmp_path, caplog):
    valid_path, valid_reference = _write_media(tmp_path)
    missing_reference = _reference("a" * 64)
    rows = _history(valid_reference, missing_reference, missing_reference)
    serialized = json.dumps(rows)
    with pytest.raises(OwnedMediaMissingError):
        restore_history_json(serialized, root=tmp_path)

    restored = json.loads(
        restore_history_json(serialized, root=tmp_path, allow_missing=True)
    )
    assert restored[0]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert restored[0]["content"][1]["image_url"]["url"] == missing_reference
    assert restored[0]["content"][2]["image_url"]["url"] == missing_reference
    assert sum("missing on disk; preserving reference" in r.message for r in caplog.records) == 1
    assert valid_path.exists()


def test_restore_history_json_lenient_still_rejects_corrupt_sibling(tmp_path):
    _, valid_reference = _write_media(tmp_path)
    _, corrupt_reference = _write_media(tmp_path, b"corrupt", "b" * 64)
    serialized = json.dumps(_history(valid_reference, corrupt_reference))
    with pytest.raises(ValueError) as caught:
        restore_history_json(serialized, root=tmp_path, allow_missing=True)
    assert not isinstance(caught.value, OwnedMediaMissingError)


class _FakeDatabase:
    def __init__(self):
        self.session = SimpleNamespace(execute=AsyncMock())

    @asynccontextmanager
    async def get_db(self):
        yield self.session


def _visuals(tmp_path):
    database = _FakeDatabase()
    sources = SimpleNamespace(
        database=database,
        _scope=lambda event: "scope",
        read_many_in_session=AsyncMock(return_value={}),
        read_external_source=AsyncMock(
            return_value={
                "state": "available",
                "revision": "c" * 64,
                "assets": [{"position": 0, "kind": "image"}],
            }
        ),
    )
    images = SimpleNamespace(root=tmp_path, sources=sources, _closed=False)

    async def disk(function, *args):
        return await asyncio.to_thread(function, *args)

    images._disk = disk
    context = SimpleNamespace(
        sources=sources, companion_visual=None, companion_images=images
    )
    visuals = object.__new__(SourceVisuals)
    visuals.context = context
    visuals.images = images
    visuals.sources = sources
    visuals.database = database
    visuals._closed = False
    visuals._recovered = False
    context.companion_visual = visuals
    return visuals, sources


def _event():
    return SimpleNamespace(
        unified_msg_origin="scope",
        get_extra=lambda key: "persona",
        get_messages=lambda: [],
    )


def _provider():
    return SimpleNamespace(provider_config={"modalities": ["image"]})


def _source_image_ref(namespace="platform"):
    return ImageSourceReference(
        scope="scope",
        persona_id="persona",
        namespace=namespace,
        source_id="source-1",
        revision="c" * 64,
        positions=(0,),
    )


def _bound_message(reference: ImageSourceReference):
    binding = HistorySourceBinding(
        "scope", "persona", (("source-1", "c" * 64),)
    )
    message = Message(
        role="user",
        content=[
            ImageURLPart(
                image_url=ImageURLPart.ImageURL(url=URL),
                source_refs=(
                    SourceReference.model_validate(
                        reference.model_dump(exclude={"positions", "video"})
                    ),
                ),
                source_images=(reference,),
            )
        ],
    )
    message._source_binding = binding
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize("current_text", [None, "continue"])
async def test_source_visuals_missing_degrades_and_preserves_binding(tmp_path, current_text):
    message = _bound_message(_source_image_ref(namespace="external"))
    message.content[0].mark_as_temp()
    visuals, sources = _visuals(tmp_path)

    projected = await visuals.for_messages(
        _event(), [message], _provider(), current_text=current_text
    )

    assert projected is not None
    assert len(projected) == 1
    result = projected[0]
    assert result is not message
    assert result._source_binding is message._source_binding
    placeholder = result.content[0]
    assert isinstance(placeholder, TextPart)
    assert placeholder.text == "[Historical image attachment: original media unavailable]"
    assert placeholder.source_images == ()
    assert placeholder._no_save is True
    assert placeholder.source_refs == tuple(dict.fromkeys(message.content[0].source_refs))
    assert isinstance(message.content[0], ImageURLPart)
    sources.read_many_in_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_source_visuals_projects_source_images_to_source_refs(tmp_path):
    reference = _source_image_ref(namespace="platform")
    message = Message(
        role="user",
        content=[
            ImageURLPart(
                image_url=ImageURLPart.ImageURL(url=URL),
                source_refs=(),
                source_images=(reference,),
            )
        ],
    )
    visuals, sources = _visuals(tmp_path)
    sources.read_many_in_session.return_value = {
        ("source-1", "c" * 64): {
            "state": "available",
            "assets": [{"position": 0, "kind": "image"}],
        }
    }

    projected = await visuals.for_messages(
        _event(), [message], _provider(), current_text=None
    )

    assert projected is not None
    placeholder = projected[0].content[0]
    assert isinstance(placeholder, TextPart)
    assert placeholder.source_images == ()
    assert placeholder.source_refs == (
        SourceReference(
            scope="scope",
            persona_id="persona",
            namespace="platform",
            source_id="source-1",
            revision="c" * 64,
        ),
    )
    sources.read_many_in_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_source_visuals_multipart_deduplicates_missing_url(tmp_path, monkeypatch):
    _write_media(tmp_path)
    reference = _source_image_ref(namespace="platform")
    missing_url = _reference("a" * 64)

    def image_part(url):
        return ImageURLPart(
            image_url=ImageURLPart.ImageURL(url=url),
            source_refs=(),
            source_images=(reference,),
        )

    message = Message(
        role="user",
        content=[
            TextPart(text="hi"),
            image_part(URL),
            image_part(missing_url),
            image_part(missing_url),
        ],
    )
    visuals, sources = _visuals(tmp_path)
    sources.read_many_in_session.return_value = {
        ("source-1", "c" * 64): {
            "state": "available",
            "assets": [{"position": 0, "kind": "image"}],
        }
    }
    calls = []

    def restore(url, root):
        calls.append(url)
        return restore_history_image(url, root=root)

    monkeypatch.setattr(
        "astrbot.core.source_visuals.restore_history_image", restore
    )
    monkeypatch.setattr(
        "astrbot.core.source_visuals.is_animated_visual", lambda url: False
    )

    projected = await visuals.for_messages(
        _event(), [message], _provider(), current_text=None
    )

    assert projected is not None
    result = projected[0]
    assert result is not message
    assert len(result.content) == 4
    assert isinstance(result.content[0], TextPart)
    assert result.content[0].text == "hi"
    assert isinstance(result.content[1], ImageURLPart)
    assert result.content[1].image_url.url.startswith("data:image/png;base64,")
    for placeholder in result.content[2:]:
        assert isinstance(placeholder, TextPart)
        assert placeholder.text == (
            "[Historical image attachment: original media unavailable]"
        )
        assert placeholder.source_images == ()
    assert calls.count(URL) == 1
    assert calls.count(missing_url) == 1
    assert len(calls) == 2
    sources.read_many_in_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_source_visuals_recalled_missing_media_still_fails_recall(tmp_path):
    message = _bound_message(_source_image_ref())
    visuals, _ = _visuals(tmp_path)
    with pytest.raises(ValueError, match="Image source is no longer available"):
        await visuals.for_messages(_event(), [message], _provider(), current_text=None)


@pytest.mark.asyncio
async def test_source_visuals_corrupt_media_is_not_degraded(tmp_path):
    message = _bound_message(_source_image_ref())
    visuals, _ = _visuals(tmp_path)
    _write_media(tmp_path, b"corrupt", DIGEST)
    with pytest.raises(ValueError) as caught:
        await visuals.for_messages(_event(), [message], _provider(), current_text=None)
    assert not isinstance(caught.value, OwnedMediaMissingError)


def _conversation(history):
    return SimpleNamespace(
        platform_id="qq",
        user_id="qq:GroupMessage:test",
        cid="conversation-1",
        title="title",
        persona_id="persona",
        token_usage=0,
        created_at="created",
        updated_at="updated",
        history=history,
    )


def _service(conversation):
    service = object.__new__(ConversationService)
    service.conv_mgr = SimpleNamespace(
        get_conversation=AsyncMock(return_value=conversation),
        update_conversation=AsyncMock(),
        get_filtered_conversations=AsyncMock(return_value=([conversation], 1)),
    )
    service.db_helper = SimpleNamespace(
        get_umo_aliases=AsyncMock(return_value=[]),
        get_platform_sessions_by_ids=AsyncMock(return_value=[]),
    )
    return service


@pytest.mark.asyncio
async def test_conversation_service_reads_survive_missing_media(tmp_path, monkeypatch):
    conversation = _conversation(json.dumps(_history(URL)))
    service = _service(conversation)
    real_restore = restore_history_json

    def restore(history, **kwargs):
        return real_restore(history, root=tmp_path, **kwargs)

    monkeypatch.setattr(
        "astrbot.dashboard.services.conversation_service.restore_history_json", restore
    )
    detail = await service.get_conversation_detail({"user_id": conversation.user_id, "cid": "conversation-1"})
    assert URL in detail["history"]
    listing = await service.list_conversations(
        page=1,
        page_size=20,
        platforms="",
        message_types="",
        search_query="",
        exclude_ids="",
        exclude_platforms="",
        include_history=True,
    )
    assert URL in listing["conversations"][0]["history"]
    exported = await service.export_conversations(
        {"conversations": [{"user_id": conversation.user_id, "cid": "conversation-1"}]}
    )
    record = json.loads(exported.file_obj.getvalue().decode("utf-8"))
    assert URL in record["content"][0]["content"][0]["image_url"]["url"]


@pytest.mark.asyncio
async def test_conversation_service_reads_reject_corrupt_media(tmp_path, monkeypatch):
    conversation = _conversation(json.dumps(_history(URL)))
    _write_media(tmp_path, b"corrupt", DIGEST)
    service = _service(conversation)
    real_restore = restore_history_json

    def restore(history, **kwargs):
        return real_restore(history, root=tmp_path, **kwargs)

    monkeypatch.setattr(
        "astrbot.dashboard.services.conversation_service.restore_history_json", restore
    )
    with pytest.raises(ValueError) as caught:
        await service.get_conversation_detail({"user_id": conversation.user_id, "cid": "conversation-1"})
    assert not isinstance(caught.value, OwnedMediaMissingError)
    with pytest.raises(ValueError):
        await service.list_conversations(
            page=1,
            page_size=20,
            platforms="",
            message_types="",
            search_query="",
            exclude_ids="",
            exclude_platforms="",
            include_history=True,
        )
    with pytest.raises(ConversationServiceError):
        await service.export_conversations(
            {"conversations": [{"user_id": conversation.user_id, "cid": "conversation-1"}]}
        )


def _binding(base=None):
    value = {
        "version": 1,
        "scope": "scope",
        "persona_id": "persona",
        "source_refs": [["source-1", "c" * 64]],
        "complete": True,
    }
    if base is not None:
        value["base"] = base
    return value


def _message(text="hello", binding=None):
    row = {"role": "user", "content": text}
    if binding is not None:
        row["_source_binding"] = binding
    return row


@pytest.mark.parametrize(
    "rows",
    [
        [_message("a"), _message("b"), _message("c", _binding()), _message("d", _binding(7))],
        [_message("a"), _message("b", _binding(0))],
        [_message("a"), _message("b", _binding(True))],
        [_message("a"), _message("b", _binding(-1))],
        [
            _message("a"),
            {"role": "_checkpoint", "content": {"id": "cp-1"}},
            _message("b", _binding()),
            _message("c", _binding(1)),
        ],
    ],
)
def test_update_history_rejects_broken_base(rows):
    with pytest.raises(ConversationServiceError):
        ConversationService._validate_history_update(json.dumps(rows), rows)


@pytest.mark.parametrize("standalone", [False, True])
def test_update_history_rejects_checkpoint_source_binding(standalone):
    existing = None if standalone else json.dumps([
        _message("a"), _message("bound", _binding())
    ])
    smuggled = {
        "role": "_checkpoint",
        "content": {"id": "cp"},
        "_source_binding": None,
    }
    new = [smuggled] if standalone else [_message("a"), smuggled]
    with pytest.raises(
        ConversationServiceError,
        match="_checkpoint 不允许携带 _source_binding",
    ):
        ConversationService._validate_history_update(existing, new)


@pytest.mark.parametrize("single", [False, True])
def test_update_history_rejects_binding_stripping(single):
    existing = json.dumps([_message("a"), _message("b", _binding())])
    new = [_message("a"), _message("b")] if single else [_message("changed")]
    with pytest.raises(ConversationServiceError, match="provenance"):
        ConversationService._validate_history_update(existing, new)


def test_update_history_allows_valid_unbound_clear_and_tail_truncate():
    ConversationService._validate_history_update(None, [_message("valid")])
    ConversationService._validate_history_update(
        json.dumps([_message("bound", _binding())]), []
    )
    ConversationService._validate_history_update(
        json.dumps([_message("a"), _message("b", _binding()), _message("c")]),
        [_message("a"), _message("b", _binding())],
    )


def test_update_history_can_repair_corrupted_db_rows():
    corrupted = [_message("a"), _message("b", _binding(99))]
    repaired = [_message("a"), _message("b", _binding())]
    ConversationService._validate_history_update(json.dumps(corrupted), repaired)


@pytest.mark.parametrize("history", [None, {}, "[not json", "{}", "[1]", [object()]])
def test_normalize_history_rejects_invalid_payloads(history):
    with pytest.raises(ConversationServiceError):
        ConversationService._normalize_history(history)


@pytest.mark.asyncio
async def test_update_history_wires_validation_before_write():
    service = _service(_conversation(json.dumps([_message("a")])) )
    with pytest.raises(ConversationServiceError):
        await service.update_history(
            {"user_id": "qq:GroupMessage:test", "cid": "conversation-1", "history": "{}"}
        )
    service.conv_mgr.update_conversation.assert_not_awaited()

