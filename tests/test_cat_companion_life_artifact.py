"""Isolated tests for confined companion life image previews."""

import base64
import hashlib
import importlib
import io
import json
import re
from types import SimpleNamespace

import pytest
import pytest_asyncio
from PIL import Image
from sqlmodel import SQLModel
from starlette.requests import Request

from astrbot.api.web import PluginRequest, bind_request_context
from astrbot.core.companion.life import append_life_entry
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.source_images import SourceImages

JPEG_DATA_URL = re.compile(r"^data:image/jpeg;base64,[a-z\d+/]+={0,2}$", re.I)


@pytest.fixture
def isolated_root(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    return tmp_path


@pytest_asyncio.fixture
async def api(isolated_root):
    module = importlib.import_module("data.plugins.astrbot_plugin_cat_companion.main")
    database = SQLiteDatabase(str(isolated_root / "test.db"))
    await database.initialize()
    async with database.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    sources = SimpleNamespace(database=database)
    images = SourceImages(sources, root=isolated_root / "images")
    hooks = SimpleNamespace(active=True)
    plugin = SimpleNamespace(
        context=SimpleNamespace(
            companion=SimpleNamespace(database=database),
            companion_images=images,
            companion_hooks=hooks,
            companion_configuration={"life": {"life_enabled": True}},
        ),
        services=SimpleNamespace(hooks=hooks),
    )
    page_api = module.CompanionPageApi(plugin)
    plugin.page_api = page_api
    yield SimpleNamespace(
        page=page_api,
        plugin=plugin,
        images=images,
        database=database,
        root=isolated_root,
    )
    await images.close()
    await database.engine.dispose()


def image_bytes(format_="JPEG", size=(1200, 800)):
    output = io.BytesIO()
    Image.new("RGB", size, (30, 110, 180)).save(output, format=format_)
    return output.getvalue()


def write_media(root, raw, digest=None, name=None):
    path = (
        root / "images" / (name or f"{digest or hashlib.sha256(raw).hexdigest()}.media")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return str(path), hashlib.sha256(raw).hexdigest()


def artifact(path, digest, **extra):
    return {"path": path, "sha256": digest, "evidence_index": 0, **extra}


def entry(kind="explore_pixiv", artifacts=None, evidence=None, outcome="completed"):
    return {
        "entry_id": "entry-1",
        "kind": kind,
        "outcome": outcome,
        "occurred_at": "2026-01-01T12:00:00+00:00",
        "artifacts": artifacts or [],
        "evidence": evidence or [],
    }


async def add_entry(api, payload):
    return await append_life_entry(api.database, payload)


async def invoke(api, handler, query):
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/page/life/artifact",
            "query_string": query.encode(),
            "headers": [],
            "scheme": "http",
            "server": ("test", 80),
            "client": ("test", 1),
            "root_path": "",
        }
    )
    bound = PluginRequest(request, username="owner", plugin_name="cat_companion")
    with bind_request_context(bound):
        return await handler()


def decoded(response):
    value = json.loads(response)["image"]
    assert JPEG_DATA_URL.fullmatch(value), value[:80]
    return base64.b64decode(value.split(",", 1)[1])


@pytest.mark.asyncio
async def test_life_artifact_explore_pixiv_thumbnail_and_lightbox(api):
    path, digest = write_media(api.root, image_bytes())
    await add_entry(api, entry(artifacts=[artifact(path, digest)]))
    for format_, limit in (("thumbnail", 480), ("lightbox", 960), (None, 480)):
        query = f"entry_id=entry-1&index=0&sha256={digest}"
        if format_:
            query += f"&format={format_}"
        response = await invoke(api, api.page.life_artifact, query)
        assert response.status_code == 200
        with Image.open(io.BytesIO(decoded(response.body))) as image:
            assert image.format == "JPEG"
            assert max(image.size) <= limit


@pytest.mark.asyncio
async def test_life_artifact_explore_pixiv_rejects_original(api):
    path, digest = write_media(api.root, image_bytes())
    await add_entry(api, entry(artifacts=[artifact(path, digest)]))
    response = await invoke(
        api,
        api.page.life_artifact,
        f"entry_id=entry-1&index=0&sha256={digest}&format=original",
    )
    assert response.status_code == 404
    assert json.loads(response.body) == {"state": "not_found"}


@pytest.mark.asyncio
async def test_life_artifact_missing_media_returns_404(api):
    path, digest = write_media(api.root, image_bytes())
    await add_entry(api, entry(artifacts=[artifact(path, digest)]))
    (api.images.root / f"{digest}.media").unlink()
    response = await invoke(api, api.page.life_artifact, "entry_id=entry-1&index=0")
    assert response.status_code == 404
    assert json.loads(response.body) == {"state": "not_found"}


@pytest.mark.asyncio
async def test_life_artifact_visual_review_unavailable_returns_404(api):
    await add_entry(
        api,
        entry(
            evidence=[{"pid": "1", "visual_state": "unavailable"}],
        ),
    )
    response = await invoke(api, api.page.life_artifact, "entry_id=entry-1&index=0")
    assert response.status_code == 404
    assert json.loads(response.body) == {"state": "not_found"}


@pytest.mark.asyncio
async def test_life_artifact_blocks_path_traversal_and_symlink_escape(api):
    raw = image_bytes()
    path, digest = write_media(api.root, raw)
    outside, _ = write_media(api.root.parent / "outside", raw)
    await add_entry(api, entry(artifacts=[artifact(path, digest)]))
    invalid_paths = ["../outside.media", outside]
    mismatch = str(api.images.root / "wrong-stem.media")
    (api.images.root / "wrong-stem.media").write_bytes(raw)
    invalid_paths.append(mismatch)
    link = api.images.root / "escape.media"
    try:
        link.symlink_to(outside)
    except OSError:
        pass
    else:
        invalid_paths.append(str(link))
    async with api.database.get_db() as session:
        from astrbot.core.db.po import CompanionRevision
        from sqlmodel import select

        revision = (await session.scalars(select(CompanionRevision))).one()
        for candidate in invalid_paths:
            revision.payload = json.dumps(
                entry(artifacts=[artifact(candidate, digest)])
            )
            await session.commit()
            response = await invoke(
                api, api.page.life_artifact, "entry_id=entry-1&index=0"
            )
            assert response.status_code == 404, candidate
            assert json.loads(response.body) == {"state": "not_found"}


@pytest.mark.asyncio
async def test_life_artifact_create_art_thumbnail_and_original(api):
    raw = image_bytes("PNG", (600, 400))
    path, digest = write_media(api.root, raw)
    await add_entry(api, entry(kind="create_art", artifacts=[artifact(path, digest)]))
    response = await invoke(
        api,
        api.page.life_artifact,
        f"entry_id=entry-1&index=0&sha256={digest}&format=thumbnail",
    )
    assert response.status_code == 200
    with Image.open(io.BytesIO(decoded(response.body))) as image:
        assert image.format == "JPEG" and max(image.size) <= 480
    response = await invoke(
        api,
        api.page.life_artifact,
        f"entry_id=entry-1&index=0&sha256={digest}&format=original",
    )
    assert response.status_code == 200
    assert response.body == raw
    assert response.media_type == "image/png"


@pytest.mark.asyncio
async def test_life_overview_projects_explore_pixiv_previews_and_skips_missing_media(
    api,
):
    raw = image_bytes()
    path, digest = write_media(api.root, raw)
    await add_entry(
        api,
        entry(
            artifacts=[artifact(path, digest, pid="1")],
            evidence=[{"pid": "1", "visual_state": "available", "image_page": 0}],
        ),
    )
    response = await invoke(api, api.page.life_overview, "limit=100")
    assert response.status_code == 200
    projected = json.loads(response.body)["entries"][0]
    for item in (projected["artifacts"][0], projected["evidence"][0]):
        assert item.get("preview_url")
        assert item.get("lightbox_url")
        assert "path" not in item
    (api.images.root / f"{digest}.media").unlink()
    response = await invoke(api, api.page.life_overview, "limit=100")
    projected = json.loads(response.body)["entries"][0]
    for item in (projected["artifacts"][0], projected["evidence"][0]):
        assert "preview_url" not in item
        assert "lightbox_url" not in item


@pytest.mark.asyncio
async def test_life_artifact_unavailable_when_companion_images_missing(api):
    path, digest = write_media(api.root, image_bytes())
    await add_entry(api, entry(artifacts=[artifact(path, digest)]))
    del api.plugin.context.companion_images
    response = await invoke(api, api.page.life_artifact, "entry_id=entry-1&index=0")
    assert response.status_code == 409
    assert json.loads(response.body) == {"state": "unavailable"}
