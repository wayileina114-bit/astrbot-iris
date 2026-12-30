"""Isolated regressions for SOURCE_INLINE_THRESHOLD compaction in source_revisions."""

from __future__ import annotations

import base64
import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from astrbot.core.db.po import SourceHead, SourceRevision
from astrbot.core.platform.message_type import MessageType
from astrbot.core.source_manager import SourceManager
from astrbot.core.utils import owned_media
from astrbot.core.utils.owned_media import (
    _INLINE_THRESHOLD,
    SOURCE_INLINE_THRESHOLD,
    compact_inline_reference,
)


class _MemDB:
    def __init__(self, maker):
        self._maker = maker

    def get_db(self):
        return self._maker()


def _b64_ref(raw_bytes: bytes) -> str:
    return "base64://" + base64.b64encode(raw_bytes).decode("ascii")


def _make_event(scope: str, persona_id: str = "p1"):
    platform_name, platform_id, self_id, kind_name, group_id = json.loads(scope)
    return SimpleNamespace(
        unified_msg_origin=scope,
        message_obj=SimpleNamespace(raw_message={}),
        get_extra=lambda key: persona_id if key == "persona_id" else None,
        get_messages=lambda: [],
        get_message_type=lambda: (
            MessageType.GROUP_MESSAGE
            if kind_name == "GroupMessage"
            else MessageType.FRIEND_MESSAGE
        ),
        get_platform_name=lambda: platform_name,
        get_platform_id=lambda: platform_id,
        get_self_id=lambda: self_id,
        get_group_id=lambda: group_id,
        get_sender_id=lambda: group_id,
        get_session_id=lambda: group_id,
    )


def test_default_threshold_remains_256kb_for_other_callers(tmp_path):
    """Callers that omit threshold still use the 256 KB default."""
    assert _INLINE_THRESHOLD == 256 * 1024
    assert SOURCE_INLINE_THRESHOLD == 8 * 1024

    # 128 KB raw -> ~170 KB base64 (> 8 KB, < 256 KB): kept inline by default.
    mid_bytes = b"\x89PNG\r\n\x1a\n" + (b"M" * (128 * 1024))
    mid_ref = _b64_ref(mid_bytes)
    assert len(mid_ref) > SOURCE_INLINE_THRESHOLD
    assert len(mid_ref) - len("base64://") < _INLINE_THRESHOLD
    assert compact_inline_reference(mid_ref, root=tmp_path) == mid_ref

    # Explicit SOURCE_INLINE_THRESHOLD compacts the same payload to owned://<sha256>.
    compacted = compact_inline_reference(
        mid_ref, root=tmp_path, threshold=SOURCE_INLINE_THRESHOLD
    )
    digest = hashlib.sha256(mid_bytes).hexdigest()
    assert compacted == f"owned://{digest}"
    stored = tmp_path / f"{digest}.media"
    assert stored.is_file()
    assert stored.read_bytes() == mid_bytes


def test_source_threshold_keeps_small_payload_inline(tmp_path):
    """Payloads under SOURCE_INLINE_THRESHOLD stay inline even when passed explicitly."""
    small_bytes = b"S" * 1024  # ~1.37 KB base64 < 8 KB
    small_ref = _b64_ref(small_bytes)
    assert len(small_ref) - len("base64://") <= SOURCE_INLINE_THRESHOLD
    assert (
        compact_inline_reference(
            small_ref, root=tmp_path, threshold=SOURCE_INLINE_THRESHOLD
        )
        == small_ref
    )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_source_manager_compacts_ge_8kb_and_keeps_lt_8kb_inline(
    tmp_path, monkeypatch
):
    """SourceManager.record externalizes >=8KB images to owned_sha256 and keeps <8KB inline."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SourceHead.metadata.create_all)

    maker = async_sessionmaker(engine, expire_on_commit=False)
    manager = SourceManager(_MemDB(maker))
    scope = '["aiocqhttp","default","42","GroupMessage","123"]'
    event = _make_event(scope)

    real_compact = owned_media.compact_inline_reference

    def _compact_in_tmp(
        reference, *, root=None, threshold=owned_media._INLINE_THRESHOLD
    ):
        return real_compact(reference, root=tmp_path, threshold=threshold)

    monkeypatch.setattr(
        "astrbot.core.source_manager.compact_inline_reference",
        _compact_in_tmp,
    )

    try:
        # 1) >= 8 KB image (simulating 161 KB production meme/image below old 256 KB limit).
        large_bytes = b"\x89PNG\r\n\x1a\n" + (b"L" * (120 * 1024))
        large_digest = hashlib.sha256(large_bytes).hexdigest()
        large_obs = manager.freeze_delivery(
            scope,
            "m-large",
            [{"type": "image", "data": {"file": _b64_ref(large_bytes)}}],
            delivery_kind="image",
        )
        large_receipt = await manager.record(large_obs)
        assert large_receipt["state"] == "recorded"

        # 2) < 8 KB image stays inline.
        small_bytes = b"\x89PNG\r\n\x1a\n" + (b"s" * 512)
        small_ref = _b64_ref(small_bytes)
        small_obs = manager.freeze_delivery(
            scope,
            "m-small",
            [{"type": "image", "data": {"file": small_ref}}],
            delivery_kind="image",
        )
        small_receipt = await manager.record(small_obs)
        assert small_receipt["state"] == "recorded"

        async with maker() as session:
            large_head = await session.get(SourceHead, (scope, "m-large"))
            assert large_head is not None
            large_row = await session.get(
                SourceRevision, (scope, "m-large", large_head.revision)
            )
            assert large_row is not None
            assert (
                hashlib.sha256(large_row.content.encode()).hexdigest()
                == large_row.revision
            )
            large_payload = json.loads(large_row.content)
            assert large_payload["wire_revision"]
            asset0 = large_payload["assets"][0]
            assert "reference" not in asset0
            assert asset0["owned_sha256"] == large_digest
            media_file = tmp_path / f"{large_digest}.media"
            assert media_file.is_file()
            assert media_file.read_bytes() == large_bytes

            small_head = await session.get(SourceHead, (scope, "m-small"))
            assert small_head is not None
            small_row = await session.get(
                SourceRevision, (scope, "m-small", small_head.revision)
            )
            assert small_row is not None
            assert (
                hashlib.sha256(small_row.content.encode()).hexdigest()
                == small_row.revision
            )
            small_payload = json.loads(small_row.content)
            assert "owned_sha256" not in small_payload["assets"][0]
            assert small_payload["assets"][0]["reference"] == small_ref

        # Read-back via SourceManager.image_reference returns exact owned:// pointer.
        resolved = await manager.image_reference(
            event, "m-large", large_head.revision, 0, root=tmp_path
        )
        assert resolved == f"owned://{large_digest}"
    finally:
        await engine.dispose()
