"""Standalone regression tests for QZone media orphan recovery, SHA-256
integrity, and SourceFiles verified original file acquisition."""

from __future__ import annotations

import hashlib
import io
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from astrbot.core.db.po import ExternalSourceMedia, SourceHead, SourceRevision
from astrbot.core.message.components import File
from astrbot.core.source_files import SourceFiles
from astrbot.core.source_images import OwnedResource, SourceImages


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=color).save(buf, format="PNG")
    return buf.getvalue()


class _TestDatabase:
    def __init__(self, session_factory):
        self._session_factory = session_factory

    @asynccontextmanager
    async def get_db(self):
        async with self._session_factory() as session:
            yield session


class _StubSources:
    def __init__(
        self, database: _TestDatabase, *, scope: str, current_revision: str = "rev-1"
    ):
        self.database = database
        self._scope_value = scope
        self._current_revision = current_revision
        self.external_sources: dict[tuple[str, str], dict] = {}
        self.platform_refs: dict[tuple[str, str, int], str] = {}

    def _scope(self, _event) -> str:
        return self._scope_value

    async def wait_for_source(self, _event, _source_id: str) -> bool:
        return True

    async def current_revision(self, _event, _source_id: str):
        return self._current_revision

    async def read_external_source(self, _event, namespace: str, source_id: str):
        return self.external_sources[(namespace, source_id)]

    async def image_reference(
        self, _event, source_id: str, revision: str, position: int, *, root=None
    ):
        return self.platform_refs[(source_id, revision, position)]

    async def asset_reference(
        self,
        _event,
        source_id: str,
        revision: str,
        position: int,
        *,
        kind="image",
        root=None,
    ):
        return self.platform_refs[(source_id, revision, position)]


def _stub_event():
    return SimpleNamespace(
        get_platform_name=lambda: "aiocqhttp",
        get_self_id=lambda: "10001",
    )


def _file_event(component: File, *, message_id: str):
    return SimpleNamespace(
        message_obj=SimpleNamespace(message_id=message_id, message=(component,)),
        get_platform_name=lambda: "aiocqhttp",
        get_self_id=lambda: "10001",
    )


async def _make_db(tmp_path: Path):
    db_file = tmp_path / "media_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: SQLModel.metadata.create_all(
                sync_conn,
                tables=[
                    ExternalSourceMedia.__table__,
                    SourceHead.__table__,
                    SourceRevision.__table__,
                ],
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, _TestDatabase(factory)


async def _seed_file_revision(
    db: _TestDatabase,
    scope: str,
    source_id: str,
    revision: str,
    *,
    kind: str = "File",
    name: str = "notes.txt",
) -> None:
    content = json.dumps(
        {
            "source_kind": "native_message",
            "assets": [{"position": 0, "kind": kind, "name": name}],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    async with db.get_db() as session:
        session.add(
            SourceRevision(
                scope=scope,
                source_id=source_id,
                revision=revision,
                content=content,
            )
        )
        await session.commit()


class _RecordingImages:
    """Captures SourceFiles.resource hand-off arguments; never bypasses checks."""

    def __init__(self, owned: OwnedResource):
        self._owned = owned
        self.calls: list[dict] = []

    async def resource(
        self, _event, source_id, revision, position, *, kind, timeout=None, **kwargs
    ):
        self.calls.append(
            {
                "source_id": source_id,
                "revision": revision,
                "position": position,
                "kind": kind,
                "timeout": timeout,
            }
        )
        return self._owned


@pytest.mark.asyncio
async def test_resource_prunes_orphaned_db_row_and_redownloads_remote_media(tmp_path):
    engine, db = await _make_db(tmp_path)
    scope = '["aiocqhttp","default","10001","FriendMessage","10001"]'
    sources = _StubSources(db, scope=scope)
    media_root = tmp_path / "media"
    media_root.mkdir()

    fresh_bytes = _png_bytes((20, 140, 220))
    fresh_sha = hashlib.sha256(fresh_bytes).hexdigest()
    stale_sha = "a" * 64
    stale_path = media_root / f"{stale_sha}.media"
    assert not stale_path.exists()

    source_id = "qzone-post-1"
    revision = "rev-1"
    url = "https://cdn.example.test/qzone/pic1.png"
    sources.external_sources[("qzone", source_id)] = {
        "state": "available",
        "revision": revision,
        "payload": {
            "assets": [{"kind": "image", "uri": url, "backup_uris": []}],
        },
    }

    async with db.get_db() as session:
        session.add(
            ExternalSourceMedia(
                scope=scope,
                namespace="qzone",
                source_id=source_id,
                revision=revision,
                position=0,
                sha256=stale_sha,
                media_type="application/octet-stream",
                owned_path=str(stale_path),
            )
        )
        await session.commit()

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert str(request.url) == url
        return httpx.Response(200, content=fresh_bytes)

    images = SourceImages(
        sources, root=media_root, transport=httpx.MockTransport(handler)
    )
    try:
        event = _stub_event()
        owned = await images.image(event, source_id, revision, 0, namespace="qzone")
        assert calls == 1
        assert owned.sha256 == fresh_sha
        assert owned.path == media_root / f"{fresh_sha}.media"
        assert owned.path.is_file()
        assert owned.width == 8 and owned.height == 8

        async with db.get_db() as session:
            row = await session.get(
                ExternalSourceMedia, (scope, "qzone", source_id, revision, 0)
            )
            assert row is not None
            assert row.sha256 == fresh_sha
            assert Path(row.owned_path) == owned.path

        # Subsequent read uses retained on-disk media without extra HTTP download.
        owned_again = await images.image(
            event, source_id, revision, 0, namespace="qzone"
        )
        assert owned_again.sha256 == fresh_sha
        assert calls == 1
    finally:
        await images.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_resource_recovers_after_in_memory_cached_file_deleted(tmp_path):
    engine, db = await _make_db(tmp_path)
    scope = '["aiocqhttp","default","10001","FriendMessage","10001"]'
    sources = _StubSources(db, scope=scope)
    media_root = tmp_path / "media"

    payload_bytes = _png_bytes((220, 80, 40))
    expected_sha = hashlib.sha256(payload_bytes).hexdigest()
    url = "https://cdn.example.test/qzone/pic2.png"
    sources.external_sources[("qzone", "post-2")] = {
        "state": "available",
        "revision": "rev-2",
        "payload": {"assets": [{"kind": "image", "uri": url}]},
    }

    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=payload_bytes)

    images = SourceImages(
        sources, root=media_root, transport=httpx.MockTransport(handler)
    )
    try:
        event = _stub_event()
        first = await images.resource(
            event, "post-2", "rev-2", 0, kind="image", namespace="qzone"
        )
        assert calls == 1
        assert first.path.is_file()

        # Simulate external deletion while SharedReads still holds the cached entry.
        first.path.unlink()
        assert not first.path.exists()

        second = await images.resource(
            event, "post-2", "rev-2", 0, kind="image", namespace="qzone"
        )
        assert calls == 2
        assert second.sha256 == expected_sha
        assert second.path.is_file()
    finally:
        await images.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_resource_preserves_sha256_integrity_check_for_corrupted_file(tmp_path):
    engine, db = await _make_db(tmp_path)
    scope = '["aiocqhttp","default","10001","FriendMessage","10001"]'
    sources = _StubSources(db, scope=scope)
    media_root = tmp_path / "media"

    good_bytes = _png_bytes((10, 200, 10))
    good_sha = hashlib.sha256(good_bytes).hexdigest()
    url = "https://cdn.example.test/qzone/pic3.png"
    sources.external_sources[("qzone", "post-3")] = {
        "state": "available",
        "revision": "rev-3",
        "payload": {"assets": [{"kind": "image", "uri": url}]},
    }

    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=good_bytes)

    images = SourceImages(
        sources, root=media_root, transport=httpx.MockTransport(handler)
    )
    try:
        event = _stub_event()
        first = await images.resource(
            event, "post-3", "rev-3", 0, kind="image", namespace="qzone"
        )
        assert calls == 1

        # Tamper with on-disk bytes (file exists, SHA-256 no longer matches).
        first.path.write_bytes(b"corrupted-bytes-tampered")

        # Warm SharedReads must detect corruption and fail hard without re-downloading.
        with pytest.raises(ValueError, match="integrity changed"):
            await images.resource(
                event, "post-3", "rev-3", 0, kind="image", namespace="qzone"
            )
        assert calls == 1
    finally:
        await images.close()

    # Cold SourceImages instance reading from DB must also fail hard and NOT prune row.
    images_cold = SourceImages(
        sources, root=media_root, transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(ValueError, match="integrity changed"):
            await images_cold.resource(
                _stub_event(), "post-3", "rev-3", 0, kind="image", namespace="qzone"
            )
        assert calls == 1
        async with db.get_db() as session:
            row = await session.get(
                ExternalSourceMedia, (scope, "qzone", "post-3", "rev-3", 0)
            )
            assert row is not None
            assert row.sha256 == good_sha
    finally:
        await images_cold.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_resource_missing_local_and_owned_prunes_stale_row_and_raises_value_error(
    tmp_path,
):
    engine, db = await _make_db(tmp_path)
    scope = '["aiocqhttp","default","10001","FriendMessage","10001"]'
    sources = _StubSources(db, scope=scope)
    media_root = tmp_path / "media"
    media_root.mkdir()

    # Case A: owned:// reference whose .media file is missing on disk.
    owned_sha = "b" * 64
    missing_owned_path = media_root / f"{owned_sha}.media"
    sources.external_sources[("qzone_life", "life-1")] = {
        "state": "available",
        "revision": "rev-life",
        "payload": {"assets": [{"kind": "image", "uri": f"owned://{owned_sha}"}]},
    }
    async with db.get_db() as session:
        session.add(
            ExternalSourceMedia(
                scope=scope,
                namespace="qzone_life",
                source_id="life-1",
                revision="rev-life",
                position=0,
                sha256=owned_sha,
                media_type="application/octet-stream",
                owned_path=str(missing_owned_path),
            )
        )
        # Case B: platform local file:// whose both owned copy and original vanished.
        local_missing = tmp_path / "vanished-origin.png"
        local_sha = "c" * 64
        sources.platform_refs[("msg-1", "rev-msg", 0)] = local_missing.as_uri()
        session.add(
            ExternalSourceMedia(
                scope=scope,
                namespace="platform",
                source_id="msg-1",
                revision="rev-msg",
                position=0,
                sha256=local_sha,
                media_type="application/octet-stream",
                owned_path=str(media_root / f"{local_sha}.media"),
            )
        )
        await session.commit()

    images = SourceImages(sources, root=media_root)
    try:
        event = _stub_event()
        with pytest.raises(ValueError, match="unavailable"):
            await images.resource(
                event, "life-1", "rev-life", 0, kind="image", namespace="qzone_life"
            )
        with pytest.raises(ValueError, match="unavailable"):
            await images.resource(
                event, "msg-1", "rev-msg", 0, kind="image", namespace="platform"
            )

        async with db.get_db() as session:
            assert (
                await session.get(
                    ExternalSourceMedia, (scope, "qzone_life", "life-1", "rev-life", 0)
                )
                is None
            )
            assert (
                await session.get(
                    ExternalSourceMedia, (scope, "platform", "msg-1", "rev-msg", 0)
                )
                is None
            )
    finally:
        await images.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_action_resource_prunes_orphaned_db_row_and_rematerializes(tmp_path):
    engine, db = await _make_db(tmp_path)
    scope = '["aiocqhttp","default","10001","FriendMessage","10001"]'
    sources = _StubSources(db, scope=scope)
    media_root = tmp_path / "media"
    media_root.mkdir()

    stale_sha = "d" * 64
    identity = (scope, "action:qzone-cover", "job-1", "rev-1", 0)
    async with db.get_db() as session:
        session.add(
            ExternalSourceMedia(
                scope=scope,
                namespace="action:qzone-cover",
                source_id="job-1",
                revision="rev-1",
                position=0,
                sha256=stale_sha,
                media_type="application/octet-stream",
                owned_path=str(media_root / f"{stale_sha}.media"),
            )
        )
        await session.commit()

    cover_bytes = _png_bytes((90, 60, 210))
    cover_sha = hashlib.sha256(cover_bytes).hexdigest()
    materialized = 0
    temp_origin = tmp_path / "temp-cover.png"

    async def materialize():
        nonlocal materialized
        materialized += 1
        temp_origin.write_bytes(cover_bytes)
        return temp_origin

    async def authorize():
        return True

    images = SourceImages(sources, root=media_root)
    try:
        res = await images.action_resource(
            _stub_event(),
            "qzone-cover",
            "job-1",
            "rev-1",
            materialize,
            authorize=authorize,
            consume=True,
        )
        assert materialized == 1
        assert res.sha256 == cover_sha
        assert res.path.is_file()
        assert not temp_origin.exists()

        async with db.get_db() as session:
            row = await session.get(ExternalSourceMedia, identity)
            assert row is not None
            assert row.sha256 == cover_sha
            assert Path(row.owned_path) == res.path

        # Existing corrupted action file must STILL fail SHA-256 integrity without pruning.
        res.path.write_bytes(b"tampered-cover")
    finally:
        await images.close()

    images_cold = SourceImages(sources, root=media_root)
    try:
        with pytest.raises(ValueError, match="integrity changed"):
            await images_cold.action_resource(
                _stub_event(),
                "qzone-cover",
                "job-1",
                "rev-1",
                materialize,
                authorize=authorize,
                consume=True,
            )
        assert materialized == 1
        async with db.get_db() as session:
            row = await session.get(ExternalSourceMedia, identity)
            assert row is not None
            assert row.sha256 == cover_sha
    finally:
        await images_cold.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_resource_root_escape_still_rejected_without_pruning(tmp_path):
    engine, db = await _make_db(tmp_path)
    scope = '["aiocqhttp","default","10001","FriendMessage","10001"]'
    sources = _StubSources(db, scope=scope)
    media_root = tmp_path / "media"
    media_root.mkdir()
    outside = tmp_path / "outside.media"

    sources.external_sources[("qzone", "post-escape")] = {
        "state": "available",
        "revision": "rev-e",
        "payload": {"assets": [{"kind": "image", "uri": "https://cdn.example.test/x.png"}]},
    }
    async with db.get_db() as session:
        session.add(
            ExternalSourceMedia(
                scope=scope,
                namespace="qzone",
                source_id="post-escape",
                revision="rev-e",
                position=0,
                sha256="e" * 64,
                media_type="application/octet-stream",
                owned_path=str(outside),
            )
        )
        await session.commit()

    images = SourceImages(sources, root=media_root)
    try:
        with pytest.raises(ValueError, match="outside its resource root"):
            await images.resource(
                _stub_event(),
                "post-escape",
                "rev-e",
                0,
                kind="image",
                namespace="qzone",
            )
        async with db.get_db() as session:
            assert (
                await session.get(
                    ExternalSourceMedia, (scope, "qzone", "post-escape", "rev-e", 0)
                )
                is not None
            )
    finally:
        await images.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_source_files_resource_passes_lowercase_file_kind_to_images(tmp_path):
    engine, db = await _make_db(tmp_path)
    scope = '["aiocqhttp","default","10001","FriendMessage","10001"]'
    sources = _StubSources(db, scope=scope, current_revision="rev-sf-1")

    payload = b"verified original file bytes"
    payload_sha = hashlib.sha256(payload).hexdigest()
    local = tmp_path / "notes.txt"
    local.write_bytes(payload)
    await _seed_file_revision(db, scope, "msg-sf-1", "rev-sf-1", kind="File")

    component = File(name="notes.txt")
    event = _file_event(component, message_id="msg-sf-1")
    owned = OwnedResource(
        path=local, sha256=payload_sha, size=len(payload), file_signature=(0, 0, 0, 0)
    )
    images = _RecordingImages(owned)
    files = SourceFiles(
        SimpleNamespace(sources=sources), actions=SimpleNamespace(), images=images
    )
    try:
        original = await files.resource(event, component)
    finally:
        await files.close()
        await engine.dispose()

    # SourceImages.resource() only accepts lowercase kinds; an uppercase "File"
    # would raise ValueError("Unsupported original source resource kind").
    assert images.calls == [
        {
            "source_id": "msg-sf-1",
            "revision": "rev-sf-1",
            "position": 0,
            "kind": "file",
            "timeout": 60,
        }
    ]
    assert original.source_id == "msg-sf-1"
    assert original.revision == "rev-sf-1"
    assert original.position == 0
    assert original.name == "notes.txt"
    assert original.resource is owned


@pytest.mark.asyncio
@pytest.mark.parametrize("asset_kind", ["File", "file", "FILE"])
async def test_source_files_matches_file_asset_metadata_case_insensitively(
    tmp_path, asset_kind
):
    engine, db = await _make_db(tmp_path)
    scope = '["aiocqhttp","default","10001","FriendMessage","10001"]'
    sources = _StubSources(db, scope=scope, current_revision="rev-sf-2")

    payload = b"casefold matching bytes"
    local = tmp_path / "doc.pdf"
    local.write_bytes(payload)
    await _seed_file_revision(
        db, scope, "msg-sf-2", "rev-sf-2", kind=asset_kind, name="doc.pdf"
    )

    component = File(name="doc.pdf")
    event = _file_event(component, message_id="msg-sf-2")
    owned = OwnedResource(
        path=local,
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
        file_signature=(0, 0, 0, 0),
    )
    images = _RecordingImages(owned)
    files = SourceFiles(
        SimpleNamespace(sources=sources), actions=SimpleNamespace(), images=images
    )
    try:
        original = await files.resource(event, component)
    finally:
        await files.close()
        await engine.dispose()

    assert original.name == "doc.pdf"
    assert original.resource is owned
    assert len(images.calls) == 1
    assert images.calls[0]["kind"] == "file"


@pytest.mark.asyncio
async def test_source_files_resource_end_to_end_with_real_source_images(tmp_path):
    engine, db = await _make_db(tmp_path)
    scope = '["aiocqhttp","default","10001","FriendMessage","10001"]'
    sources = _StubSources(db, scope=scope, current_revision="rev-sf-3")
    media_root = tmp_path / "media"

    payload = b"%PDF-1.4 verified original attachment bytes"
    payload_sha = hashlib.sha256(payload).hexdigest()
    origin = tmp_path / "original-attachment.bin"
    origin.write_bytes(payload)
    sources.platform_refs[("msg-sf-3", "rev-sf-3", 0)] = origin.as_uri()
    await _seed_file_revision(
        db, scope, "msg-sf-3", "rev-sf-3", kind="File", name="report.pdf"
    )

    component = File(name="report.pdf")
    event = _file_event(component, message_id="msg-sf-3")
    images = SourceImages(sources, root=media_root)
    files = SourceFiles(
        SimpleNamespace(sources=sources), actions=SimpleNamespace(), images=images
    )
    try:
        # End-to-end through the real SourceImages.resource() kind validation,
        # platform asset_reference resolution and SHA-256 verified local copy.
        original = await files.resource(event, component)
        assert original.name == "report.pdf"
        assert original.source_id == "msg-sf-3"
        assert original.revision == "rev-sf-3"
        assert original.position == 0
        assert original.resource.sha256 == payload_sha
        assert original.resource.path.is_file()
        assert original.resource.path.read_bytes() == payload

        async with db.get_db() as session:
            row = await session.get(
                ExternalSourceMedia, (scope, "platform", "msg-sf-3", "rev-sf-3", 0)
            )
        assert row is not None
        assert row.sha256 == payload_sha
        assert Path(row.owned_path) == original.resource.path
    finally:
        await files.close()
        await images.close()
        await engine.dispose()
