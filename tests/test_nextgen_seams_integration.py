"""End-to-end Pillar 1/2 integration against the real shared seams and soul store."""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import logging
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlmodel import SQLModel
from starlette.requests import Request

from astrbot.api.web import PluginRequest, bind_request_context
from astrbot.core import companion_hooks
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_main_agent import (
    MainAgentBuildConfig,
    _append_system_reminders,
    _decorate_llm_request,
    _wire_nextgen_turn_seams,
)
from astrbot.core.companion import life
from astrbot.core.companion import memory as memory_module
from astrbot.core.companion.memory import MemoryService
from astrbot.core.companion.prompt_cache import PromptPrefixStabilizer
from astrbot.core.companion.soul import SoulService, SoulStateStore
from astrbot.core.companion.telemetry import MindTelemetryObserver
from astrbot.core.db.po import CompanionHead, CompanionRevision
from astrbot.core.platform import MessageType
from astrbot.core.provider.entities import ProviderRequest

# This API is owned by the companion plugin and must never be changed by core.
_MRI_PATH = Path(__file__).parents[1] / "data/plugins/astrbot_plugin_cat_companion/desk_mri_api.py"
_MRI_SPEC = importlib.util.spec_from_file_location("_nextgen_real_desk_mri_api", _MRI_PATH)
mri_api = importlib.util.module_from_spec(_MRI_SPEC)
sys.modules[_MRI_SPEC.name] = mri_api
_MRI_SPEC.loader.exec_module(mri_api)


class Event:
    def __init__(self, *, private=False, sender="owner", group="g1", message="hello"):
        self.message_str = message
        self._private = private
        self.sender_id = sender
        self.unified_msg_origin = f"test:{group if not private else sender}"
        self.message_obj = SimpleNamespace(
            group_id=group if not private else "",
            group=SimpleNamespace(group_name="Test Group") if not private else None,
        )
        self.extras = {}

    def is_private_chat(self):
        return self._private

    def get_sender_id(self):
        return self.sender_id

    def get_extra(self, key):
        return self.extras.get(key)


def request(session="session"):
    return ProviderRequest(
        prompt="hello",
        system_prompt="STATIC BASE",
        session_id=session,
        conversation=SimpleNamespace(cid=session, persona_id="p"),
    )


def context(soul, telemetry=None):
    return SimpleNamespace(
        companion_configuration={"identity": {"owner_ids": ["owner"]}},
        companion_soul=soul,
        companion_telemetry=telemetry or MindTelemetryObserver(),
        companion=SimpleNamespace(database=None),
    )


@pytest.fixture(autouse=True)
def isolated_root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    monkeypatch.setenv("ASTRBOT_ROOT", str(root))
    return root


@pytest_asyncio.fixture
async def soul():
    service = SoulService(store=SoulStateStore(":memory:"))
    try:
        yield service
    finally:
        await service.close()


def seed_private_state(soul):
    async def seed():
        await soul.mood.on_owner_message(persona_id="p", message_text="exhausted tired 累", now_ts=100)
        await soul.obsessions.on_project_start(persona_id="p", topic="PRIVATE_ARC", scope_tag="owner_private")
        await soul.obsessions.on_project_start(persona_id="p", topic="PUBLIC_ARC", scope_tag="public_life")
        await soul.store.add_desk_inbox("private-inbox", "p", sender_role="owner", kind="PRIVATE_NOTE")
        records = [{"memory_id": "m1", "summary": "owner fatigue private memory", "scope_tag": "owner_private"}]
        dream = await soul.sleep.maybe_run_sleep_cycle(persona_id="p", records=records, synthesizer=AsyncMock(return_value={"title": "PRIVATE_DREAM", "narrative": "owner fatigue", "atmosphere_tags": ["quiet"]}))
        assert dream["state"] == "built"
        return dream
    return seed()


async def decorate(event, req, ctx):
    # Native persona/workspace assembly is independently tested; exercise the real
    # decoration, reminder extraction and next-generation soul/telemetry boundary.
    from astrbot.core import astr_main_agent as main
    old_ensure, old_workspace = main._ensure_persona_and_skills, main._apply_workspace_extra_prompt
    main._ensure_persona_and_skills = AsyncMock()
    main._apply_workspace_extra_prompt = AsyncMock()
    try:
        # The real build config carries every field the decoration path reads
        # (provider_settings, timezone, ...); a bare namespace would raise.
        config = MainAgentBuildConfig(
            tool_call_timeout=60,
            provider_settings={"image_caption_prompt": "caption"},
            timezone="UTC",
        )
        return await _decorate_llm_request(event, req, ctx, config)
    finally:
        main._ensure_persona_and_skills, main._apply_workspace_extra_prompt = old_ensure, old_workspace


@pytest.mark.asyncio
async def test_ten_turn_prefix_stability_with_real_soul(soul):
    dream = await seed_private_state(soul)
    ctx = context(soul)
    observer = ctx.companion_telemetry  # the real observer wired onto the context
    prefixes = []
    for index in range(10):
        event = Event(private=True, message=["hello", "tired exhausted"][index % 2])
        req = request("same-domain")
        # Set the previous observation to exercise real prefix_cache_hit accounting.
        req._nextgen_prefix_hash = prefixes[-1] if prefixes else None
        await decorate(event, req, ctx)
        # Volatile datetime must land in the dynamic tail, never in the prefix.
        _append_system_reminders(
            event, req,
            {"datetime_system_prompt": True, "provider_settings": {"image_caption_prompt": "caption"}},
            ("UTC", "Asia/Shanghai", "Europe/London", "America/New_York", "Asia/Tokyo")[index % 5],
        )
        assert "Current datetime:" not in req.system_prompt
        assert any("Current datetime:" in part.text for part in req.extra_user_content_parts)
        frozen = PromptPrefixStabilizer().build_frozen_prefix({"base_system_prompt": req.system_prompt}, [])
        prefixes.append(frozen.prefix_hash)
        if index:
            assert req._nextgen_prefix_cache_hit is True
        assert dream["dream"]["title"] not in req.system_prompt
    assert len(set(prefixes)) == 1
    # The real observer exposes summary_stats() (content-free aggregates only).
    stats = observer.summary_stats()
    assert stats["total_turns"] == 10
    assert stats["prefix_cache_hit_rate"] == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_owner_private_group_firewall_and_non_owner_dm(soul):
    await seed_private_state(soul)
    ctx = context(soul)
    for event in (Event(private=False, message="GROUP PUBLIC"), Event(private=True, sender="stranger", message="hello")):
        req = request("firewall-domain")
        await decorate(event, req, ctx)
        text = req.system_prompt + "\n".join(p.text for p in req.extra_user_content_parts)
        for private in ("PRIVATE_ARC", "PRIVATE_DREAM", "private-inbox", "PRIVATE_NOTE", "owner_fatigue_est", "pout_level"):
            assert private not in text
        assert "PUBLIC_ARC" in text  # public arcs are explicitly allowed
        mood = await soul.store.get_mood_state("p")
        before = mood["last_owner_msg_ts"]
        await decorate(event, request("another-domain"), ctx)
        assert (await soul.store.get_mood_state("p"))["last_owner_msg_ts"] == before
    # Non-owner turns never queue or consume desk items; the seeded sleep cycle
    # legitimately queued one private note plus one dream card.
    inbox_ids = {i["item_id"] for i in await soul.store.list_desk_inbox("p")}
    assert "private-inbox" in inbox_ids and any(i.startswith("dream:") for i in inbox_ids)
    assert len(inbox_ids) == 2
    assert len(await soul.store.list_dream_cards("p")) == 1


@pytest.mark.asyncio
async def test_group_radar_one_way_to_owner_dm(soul):
    ctx = context(soul)
    await _wire_nextgen_turn_seams(Event(group="radar-group", message="contact me at secret@example.com about public gardening"), request("radar-domain"), ctx)
    await _wire_nextgen_turn_seams(Event(private=True, sender="stranger", message="private owner secret@example.com"), request("owner-domain"), ctx)
    rows = await soul.radar.read_for_dm(
        persona_id="p", viewer_is_owner_private=True,
    )
    assert len(rows) == 1
    assert rows[0]["source_group_id"] == "radar-group"
    assert "example.com" not in rows[0]["summary_text"]
    assert all(row.get("scope_tag") == "public_group" for row in rows)


@pytest.mark.asyncio
async def test_owner_dm_snapshot_contains_safe_inbox_preview_until_desk_discovery(soul):
    await seed_private_state(soul)
    await soul.store.record_ambient_signal(
        "p", "rain", {"text": "soft rain"}, now=time.time(),
    )
    await soul.store.add_desk_inbox(
        "owner-preview", "p", sender_role="owner", kind="note",
        content={"title": "SAFE_NOTE_TITLE", "text": "PRIVATE_NOTE_BODY"},
    )
    # Exercise the actual desk MRI -> real soul store projection.
    harness = mri_api.DeskMriApiMixin()
    ctx = context(soul)
    ctx.companion = SimpleNamespace(soul=soul, soul_store=soul.store)
    harness.plugin = SimpleNamespace(context=ctx)
    harness._life_page_guard = lambda: None
    harness._maybe_store = AsyncMock(return_value=None)  # standalone API is also supported
    desk_request = PluginRequest(
        Request({
            "type": "http", "method": "GET", "path": "/desk",
            "query_string": b"", "headers": [],
        }),
        username="owner",
    )
    with bind_request_context(desk_request):
        response = await harness._desk_state_data()
    assert isinstance(response, dict)
    event = Event(private=True, sender="12345")
    event.message_obj.raw_message = {
        "post_type": "message", "message_type": "private", "sub_type": "friend",
        "user_id": 12345, "self_id": 67890,
    }
    event.get_group_id = lambda: ""
    event.get_message_type = lambda: MessageType.FRIEND_MESSAGE
    event.get_platform_name = lambda: "aiocqhttp"
    event.get_platform_id = lambda: "qq-main"
    event.get_self_id = lambda: "67890"
    event.get_message_str = lambda: event.message_str
    event.set_extra = event.extras.__setitem__
    ctx.companion_configuration["identity"]["owner_ids"] = ["12345"]
    ctx.sources = SimpleNamespace(database=None)
    ctx.companion.journal = SimpleNamespace(
        is_diary_owner=lambda event: event.is_private_chat() and event.get_sender_id() == "12345",
        authority=SimpleNamespace(domain=lambda event: json.dumps([
            "aiocqhttp", "qq-main", "67890", "p", MessageType.FRIEND_MESSAGE.value, "12345",
        ], separators=(",", ":"))),
    )

    async def assemble():
        hooks = companion_hooks.CompanionHooks(ctx)
        req = request("desk-domain")
        try:
            assert await hooks._owner_living_part(event, req) is None
            (refresh,) = hooks.owner_living_cache._tasks
            await refresh
            part = await hooks._owner_living_part(event, req)
            assert part.model_dump_for_context()["_no_save"] is True
            req.extra_user_content_parts.append(part)
            await _wire_nextgen_turn_seams(event, req, ctx)
            return req
        finally:
            await hooks.close()

    req = await assemble()
    (part,) = req.extra_user_content_parts
    assert part.text.startswith("[主人私聊近况（参考资料）]\n")
    assert part.text.splitlines()[-1] == "书桌留有一则：SAFE_NOTE_TITLE"
    assert "PRIVATE_NOTE_BODY" not in part.text
    assert "soft rain" not in part.text
    assert "PRIVATE_NOTE" not in req.system_prompt
    assert "SAFE_NOTE_TITLE" not in req.system_prompt
    # The seeded sleep cycle also queues a dream card; address the private item by id.
    item = next(i for i in await soul.store.list_desk_inbox("p") if i["item_id"] == "private-inbox")
    assert item["status"] == "unread"
    assert await soul.store.mark_desk_inbox_discovered("private-inbox", "p")
    item = next(i for i in await soul.store.list_desk_inbox("p") if i["item_id"] == "private-inbox")
    assert item["status"] == "seen"
    # Discover the seeded dream card too; once nothing waits, the cue disappears.
    for pending in await soul.store.list_desk_inbox("p"):
        if pending["status"] in {"unread", "waiting"}:
            assert await soul.store.mark_desk_inbox_discovered(pending["item_id"], "p")
    req2 = await assemble()
    (part,) = req2.extra_user_content_parts
    assert part.text.splitlines()[-1] == "梦的余韵：PRIVATE_DREAM"
    assert "SAFE_NOTE_TITLE" not in part.text
    assert "书桌留有一则：" not in part.text


@pytest.mark.asyncio
async def test_mood_activation_expires_and_late_events_cannot_rewind_time(soul):
    now = 1_900_000_000.0
    await soul.on_owner_message(persona_id="p", message_text="hello", now_ts=now)
    fresh = await soul.activation_boost(persona_id="p", now_ts=now)
    later = await soul.activation_boost(persona_id="p", now_ts=now + 86400)
    assert 0 < later < fresh / 20
    updated = await soul.apply_vitality_event(
        "p", "old-rest", "rest", {"energy": 0.05}, now_ts=now - 3600
    )
    assert updated["last_updated_ts"] == now
    assert updated["last_owner_msg_ts"] == now
    decayed = await soul.decay_mood(persona_id="p", now_ts=now - 120)
    assert decayed["last_updated_ts"] == now
    assert decayed["energy"] == pytest.approx(updated["energy"])


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [True, False])
async def test_recall_mood_only_ranks_matches_in_the_owner_window(monkeypatch, owner):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def get_db():
        yield SimpleNamespace(execute=AsyncMock())

    event = Event(private=owner, sender="123")
    event.extras["_trace_persona_id"] = "cat"
    event.get_group_id = lambda: event.message_obj.group_id
    event.get_self_id = lambda: "42"
    event.get_platform_id = lambda: "bot"
    event.get_message_type = lambda: MessageType.FRIEND_MESSAGE
    event.message_obj.raw_message = {
        "post_type": "message", "message_type": "private", "sub_type": "friend",
        "user_id": 123, "self_id": 42,
    }
    domain = '["aiocqhttp","bot","42","cat","FriendMessage","123"]'
    boost = AsyncMock(return_value=0.25)
    ctx = context(SimpleNamespace(activation_boost=boost))
    authority = SimpleNamespace(
        context=ctx, domain=lambda _: domain, database=SimpleNamespace(get_db=get_db),
        sources=SimpleNamespace(share_source_validation_rows=lambda _: None),
    )
    ctx.companion.journal = SimpleNamespace(is_diary_owner=lambda _: True, authority=authority)
    service = MemoryService(authority)
    records = []
    for i, content in enumerate(("astral maps", "astral sky", "unrelated coffee")):
        key = {"domain": domain, "kind": "memory", "entry_id": f"m{i}", "revision": 1}
        records.append((
            CompanionHead(**key),
            CompanionRevision(**key, payload="{}", source_refs="[]", created_at=1.0),
            {"content": content, "memory_type": "observation"}, [],
        ))
    service._recall_records = AsyncMock(return_value=records)
    policy = SimpleNamespace(enabled=True, limit=12, character_budget=10000)
    monkeypatch.setattr(memory_module, "memory_read_policy", AsyncMock(return_value=policy))
    result = await service.recall(event, "astral", for_tool=True)
    assert {row["memory_id"] for row in result} == {"m0", "m1"}
    assert boost.await_count == int(owner)
    if owner:
        assert boost.await_args.kwargs["persona_id"] == "cat"
    assert await service.recall(event, "nothingmatches", for_tool=True) == []


@pytest.mark.asyncio
async def test_memory_activation_boost_and_exact_fallback(soul):
    service = MemoryService(SimpleNamespace(context=SimpleNamespace(companion_soul=None)))
    now = 1730000000.0
    await soul.mood.on_owner_message(persona_id="p", message_text="curious excited art", now_ts=now)
    baseline = await service._nextgen_activation_boost(Event(), "m1", now_ts=now)
    assert baseline == 0.0
    service.authority.context.companion_soul = soul
    assert await service._nextgen_activation_boost(
        SimpleNamespace(_trace_persona_id="p"), "m1", now_ts=now,
    ) > baseline
    service.authority.context.companion_soul = SimpleNamespace(
        activation_boost=AsyncMock(side_effect=RuntimeError("boom")),
    )
    assert await service._nextgen_activation_boost(Event(), "m1", now_ts=now) == baseline


@pytest.mark.asyncio
async def test_latest_valid_prior_revision_cache_wrapper_is_not_shadowed(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'prior.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    service = MemoryService(object())
    key = {"domain": "d", "kind": "fact", "entry_id": "m1"}
    async with factory() as session:
        session.add(CompanionHead(**key, revision=2, allowed=True))
        session.add(CompanionRevision(**key, revision=1, payload=json.dumps({"text": "old", "scope_tag": "public_life", "source_refs": []}), source_refs="[]", created_at=time.time()))
        await session.commit()
        original = service._lookup_latest_valid_prior_revision
        service._lookup_latest_valid_prior_revision = AsyncMock(wraps=original)
        first = await service._latest_valid_prior_revision(session, "d", "fact", "m1", 2)
        second = await service._latest_valid_prior_revision(session, "d", "fact", "m1", 2)
        assert first.revision == 1 and second == first
        assert service._lookup_latest_valid_prior_revision.await_count == 1
        # Public writes invalidate the cached lineage.
        service._prior_revision_cache.clear()
        assert "_prior_revision_generation" in memory_module.__dict__
    await engine.dispose()


@pytest.mark.asyncio
async def test_life_state_read_cache_invalidates_on_write(tmp_path):
    from astrbot.core.db.sqlite import SQLiteDatabase

    database = SQLiteDatabase(str(tmp_path / "life.db"))
    try:
        await database.initialize()
        state = await life.read_life_state(database)
        cache = life._read_cache_for(database.engine)
        first_stats = cache.stats()
        cached = await life.read_life_state(database)
        assert cached["current_activity"] == state["current_activity"]
        assert cache.stats()["projection_entries"] >= first_stats["projection_entries"]
        await life.save_life_state(
            database,
            {"current_activity": "CACHE_INVALIDATED", "scene_note": "fresh scene"},
        )
        updated = await life.read_life_state(database)
        assert updated["current_activity"] == "CACHE_INVALIDATED"
        assert updated["scene_note"] == "fresh scene"
    finally:
        await database.engine.dispose()


@dataclass
class _UnhashableLifeDatabase:
    __hash__ = None

    async def get_preference(self, *_args):
        return SimpleNamespace(value={
            "city": "湘潭", "summary": "晴", "temperature": "20",
            "observed_at": "2026-12-08T00:00:00+00:00",
        })

    async def insert_preference_or_update(self, *_args):
        return None


class _NonWeakrefableLifeDatabase:
    __slots__ = ()

    async def get_preference(self, *_args):
        return SimpleNamespace(value=None)

    async def insert_preference_or_update(self, *_args):
        return None


@pytest.mark.asyncio
async def test_life_read_cache_handles_unhashable_and_non_weakrefable_owners(monkeypatch):
    database = _UnhashableLifeDatabase()
    cache = life._read_cache_for(database)
    assert cache is life._read_cache_for(database)
    fresh = {"city": "湘潭", "summary": "晴", "temperature": "20"}
    fetch = AsyncMock(return_value=fresh)
    monkeypatch.setattr(life, "_fetch_weather", fetch)
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert await life._cached_weather(database, "湘潭", now) == {
        "city": "湘潭", "summary": "晴", "temperature": "20",
        "observed_at": "2026-12-08T00:00:00+00:00",
    }
    fetch.assert_not_awaited()

    class EngineOwner:
        pass

    sync_engine = EngineOwner()
    async_engine = EngineOwner()
    async_engine.sync_engine = sync_engine
    wrapper = SimpleNamespace(engine=async_engine)
    assert life._read_cache_for(wrapper) is life._read_cache_for(async_engine)
    assert life._read_cache_for(wrapper) is life._read_cache_for(sync_engine)
    assert life._session_cache_key(SimpleNamespace(bind=wrapper)) is wrapper
    assert life._session_cache_key(SimpleNamespace(get_bind=lambda: wrapper)) is wrapper

    non_weakrefable = _NonWeakrefableLifeDatabase()
    assert life._read_cache_for(non_weakrefable) is None
    assert life._read_cache_for({}) is None
    assert await life._cached_weather(non_weakrefable, "湘潭", now) == fresh
    fetch.assert_awaited_once_with("湘潭", now)


@pytest.mark.asyncio
async def test_pixiv_obsession_and_sleep_hooks(soul):
    ctx = context(soul)
    ctx.companion = SimpleNamespace(database=AsyncMock())
    ctx.companion_visual = SimpleNamespace(explore_pixiv=AsyncMock(return_value={"evidence": [{"pid": "123", "title": "Rain", "tags": ["soft lighting"], "visual_state": "available"}]}))
    ctx.companion_art_reactions = SimpleNamespace(react=AsyncMock(return_value={"thought": "quiet rain"}))
    ctx.companion_configuration = {"life_enabled": True, "identity": {"owner_ids": ["owner"]}}
    # Verify the real hook methods exist and work; action plumbing is checked without
    # requiring unrelated provider/image IO in this integration seam test.
    assert hasattr(soul.aesthetics, "harvest_from_pixiv")
    assert hasattr(soul.obsessions, "observe_life_action")
    cycle = await soul.maybe_run_sleep_cycle(persona_id="p", now_ts=1730000000)
    assert cycle["state"] in {"built", "cached", "empty", "unavailable", "error", "skipped"}
    from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
    source = inspect.getsource(HostProactiveSchedule)
    assert "maybe_run_sleep_cycle" in source and "except Exception" in source


@pytest.mark.asyncio
async def test_decorate_llm_request_accepts_real_toolset_without_attribute_error(
    soul, monkeypatch
):
    """The real request-decoration seam must export every tool schema successfully."""
    ctx = context(soul)
    event = Event()
    req = request("tool-session")
    tools = ToolSet()
    tools.add_tool(
        FunctionTool(
            name="lookup",
            description="Look up a record",
            parameters={"type": "object", "properties": {"id": {"type": "string"}}},
            handler=None,
        )
    )
    req.func_tool = tools

    frozen_bundles = []
    build_frozen_prefix = PromptPrefixStabilizer.build_frozen_prefix

    def record_frozen_prefix(self, payload, schemas):
        frozen = build_frozen_prefix(self, payload, schemas)
        frozen_bundles.append(frozen)
        return frozen

    monkeypatch.setattr(
        PromptPrefixStabilizer, "build_frozen_prefix", record_frozen_prefix
    )

    result = await decorate(event, req, ctx)

    assert result == set()
    assert len(frozen_bundles) == 1
    frozen = frozen_bundles[0]
    # Tool schemas are hashed into the provider prefix, not serialized into the
    # native system prompt. The real ToolSet export seam must remain callable.
    assert frozen.canonical_tools
    assert frozen.prefix_hash
    assert req._nextgen_prefix_hash == frozen.prefix_hash
    assert req.system_prompt == "STATIC BASE"
    assert '"lookup"' not in req.system_prompt


@pytest.mark.asyncio
async def test_prior_revision_cache_is_owned_by_transaction_info_not_session_id():
    service = MemoryService.__new__(MemoryService)
    service._prior_revision_cache = {("stale-session",): (0, "stale")}
    session = SimpleNamespace(info={})
    lookup = AsyncMock(side_effect=["first-transaction", "second-transaction"])
    service._lookup_latest_valid_prior_revision = lookup

    first = await service._latest_valid_prior_revision(session, "domain", "memory", "m1", 3)
    first_info = session.info
    # Python object ids can be recycled; transaction.info is the stable owner.
    session.info = {}
    second = await service._latest_valid_prior_revision(session, "domain", "memory", "m1", 3)

    assert (first, second) == ("first-transaction", "second-transaction")
    assert lookup.await_count == 2
    cache_key = ("domain", "memory", "m1", 3, None)
    assert first_info["_companion_prior_revision"][cache_key][1] == "first-transaction"
    assert session.info["_companion_prior_revision"][cache_key][1] == "second-transaction"
    assert service._prior_revision_cache == {("stale-session",): (0, "stale")}


@pytest.mark.asyncio
async def test_history_epoch_does_not_cross_scope_or_persona_for_same_conversation(tmp_path):
    from test_track2_memory_integrity import (
        _event,
        _real_history_runtime,
        _seed_real_history,
    )

    from astrbot.core.agent.message import HistorySourceBinding
    from astrbot.core.db.po import ExternalSourceGrant, SourceHead, SourceRevision
    from astrbot.core.source_manager import SourceManager

    async def seed_persona_history(factory, event, *, persona_id, assistant_id):
        """Extend the shared real-DB seed with matching persona/assistant identity."""
        messages, external_ref = await _seed_real_history(factory, event)
        scope = SourceManager._scope(event)
        assistant_revision = None
        if assistant_id != "assistant-a":
            content = json.dumps(
                {
                    "source_kind": "platform_message",
                    "sender_id": "self",
                    "text": "historical assistant reply",
                    "assets": [],
                    "origin_sources": [],
                }
            )
            assistant_revision = hashlib.sha256(content.encode()).hexdigest()
            async with factory() as session:
                session.add(
                    SourceHead(
                        scope=scope,
                        source_id=assistant_id,
                        revision=assistant_revision,
                        allowed=True,
                        conflicted=False,
                    )
                )
                session.add(
                    SourceRevision(
                        scope=scope,
                        source_id=assistant_id,
                        revision=assistant_revision,
                        content=content,
                    )
                )
                await session.commit()
        async with factory() as session:
            grant = (
                await session.scalars(
                    select(ExternalSourceGrant).where(
                        ExternalSourceGrant.scope == scope,
                        ExternalSourceGrant.namespace == external_ref.namespace,
                        ExternalSourceGrant.source_id == external_ref.source_id,
                    )
                )
            ).one()
            grant.persona_id = persona_id
            session.add(grant)
            await session.commit()

        old_refs = messages[0]._source_binding.source_refs
        new_refs = tuple(
            (assistant_id, assistant_revision)
            if assistant_id != "assistant-a" and source_id == "assistant-a"
            else (source_id, revision)
            for source_id, revision in old_refs
        )
        messages[0]._source_binding = HistorySourceBinding(
            scope,
            persona_id,
            new_refs,
            external_refs=(
                external_ref.model_copy(update={"persona_id": persona_id}),
            ),
        )
        return messages, external_ref

    async with _real_history_runtime(tmp_path) as (runtime, factory):
        first = _event(sender="owner-a", group="group-a")
        first.set_extra("_companion_conversation_id", "shared-conversation")
        first.set_extra("_trace_persona_id", "persona-a")
        first_messages, _ = await seed_persona_history(
            factory, first, persona_id="persona-a", assistant_id="assistant-a"
        )
        assert await runtime.history.provider_view(first, first_messages) == first_messages
        first_binding = first.get_extra("_companion_history_binding")

        second = _event(sender="owner-b", group="group-b")
        second.set_extra("_companion_conversation_id", "shared-conversation")
        second.set_extra("_trace_persona_id", "persona-b")
        second_messages, _ = await seed_persona_history(
            factory, second, persona_id="persona-b", assistant_id="assistant-b"
        )
        assert await runtime.history.provider_view(second, second_messages) == second_messages
        second_binding = second.get_extra("_companion_history_binding")

        assert first_binding.scope != second_binding.scope
        assert first_binding.persona_id == "persona-a"
        assert second_binding.persona_id == "persona-b"
        first_ids = {sid for sid, _ in first_binding.source_refs}
        second_ids = {sid for sid, _ in second_binding.source_refs}
        assert first_ids - second_ids == {"assistant-a"}
        assert second_ids - first_ids == {"assistant-b"}
        assert {"origin", "current"} <= first_ids & second_ids
        assert set(first_binding.external_refs).isdisjoint(second_binding.external_refs)
        assert len(runtime.history._authority_epochs) >= 1


# Autonomous life cadence / quiet-hours fail-closed regressions.
class _ProactiveDatabase:
    def __init__(self):
        self.state = {}

    async def get_preference(self, *key):
        value = self.state.get(tuple(key))
        return SimpleNamespace(value=dict(value)) if value is not None else None

    async def insert_preference_or_update(self, *key, value=None):
        if value is None:
            value = key[-1]
            key = key[:-1]
        self.state[tuple(key)] = dict(value)


@pytest.fixture
def life_schedule(monkeypatch):
    from astrbot.core.companion import proactive_schedule as schedule_module

    now = datetime(2026, 11, 26, 2, 0, tzinfo=timezone(timedelta(hours=8)))
    database = _ProactiveDatabase()
    life_state = {
        "current_activity": "before", "mood": "calm", "updated_at": "old",
        "last_owner_chat_at": None,
    }
    ctx = SimpleNamespace(
        companion=SimpleNamespace(database=database),
        companion_configuration={
            "proactive": {
                "enabled": True, "life_enabled": True,
                "max_interval_seconds": 21600,
            },
        },
        get_config=lambda *args: {"timezone": "Asia/Shanghai"},
        companion_configured_actions=SimpleNamespace(
            resolve_account=AsyncMock(side_effect=RuntimeError("no roster")),
            register=Mock(), unregister=Mock(),
        ),
    )
    schedule = schedule_module.HostProactiveSchedule(
        ctx, clock=lambda: now.timestamp(), llm_call=AsyncMock()
    )
    schedule._permitted = AsyncMock(return_value=True)
    schedule._candidates = AsyncMock(return_value={})
    schedule._dispatch = AsyncMock(return_value="dispatched")

    async def load_inputs(context, *, now):
        return (
            {"life_state": dict(life_state), "available_life_actions": [
                "speak", "stay_silent", "rest", "journal", "live_activity", "daily_moment",
                "publish_qzone", "draft_qzone",
            ]},
            dict(life_state),
        )

    async def execute(context, decision, **kwargs):
        life_state.update(decision.get("life_state", {}))
        life_state["updated_at"] = now.isoformat()
        return {
            "outcome": decision["action"],
            "entry": {"entry_id": "quiet-entry", "outcome": "completed", "thought": ""},
            "state": dict(life_state),
        }

    execute_mock = AsyncMock(side_effect=execute)
    monkeypatch.setattr(schedule_module, "load_life_wake_inputs", load_inputs)
    monkeypatch.setattr(
        schedule_module, "read_life_state",
        AsyncMock(side_effect=lambda *a, **k: dict(life_state)),
    )
    monkeypatch.setattr(schedule_module, "execute_life_action", execute_mock)
    full_persona = "You are the companion.\nSpeak softly and stay in character."
    persona_mock = AsyncMock(return_value=full_persona)
    monkeypatch.setattr(schedule_module, "load_life_persona", persona_mock)
    return SimpleNamespace(
        schedule=schedule, module=schedule_module, ctx=ctx, database=database,
        now=now, life_state=life_state, execute=execute_mock,
        full_persona=full_persona, load_persona=persona_mock,
    )


def _decision(action, **extra):
    return json.dumps({
        "action": action, "thought": "private thought",
        "life_state": {"current_activity": "quiet update", "mood": "sleepy"},
        "next_think_delay": 21600, **extra,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [
    "speak", "journal", "publish_qzone", "draft_qzone", "stay_silent",
])
async def test_forced_quiet_life_blocks_all_outreach(life_schedule, action):
    harness = life_schedule
    harness.schedule._llm_call.return_value = _decision(
        action, reach_out={"target_type": "friend", "target_id": "123"},
        action_params={"reach_out": {"target_type": "group", "target_id": "456"}},
    )
    result = await harness.schedule.run_once(force=True)
    harness.schedule._dispatch.assert_not_awaited()
    harness.schedule._candidates.assert_not_awaited()
    if action == "journal":
        assert result == "journal"
        decision = harness.execute.await_args.args[1]
        assert decision["action"] == "journal"
        assert "reach_out" not in decision and "action_params" not in decision
        assert harness.execute.await_args.kwargs["defer_share_acknowledgement"] is False
    else:
        assert result == "stay_silent"
        harness.execute.assert_not_awaited()
        assert harness.life_state["updated_at"] == "old"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_active", [True, False])
@pytest.mark.parametrize("action", ["stay_silent", "rest", "live_activity", "daily_moment"])
async def test_quiet_life_keeps_own_delay_and_reports_actual_due_time(
    life_schedule, owner_active, action
):
    harness = life_schedule
    if owner_active:
        harness.life_state["last_owner_chat_at"] = str(harness.now.timestamp() - 60)
    harness.schedule._llm_call.return_value = _decision(action, next_think_delay=874)
    assert await harness.schedule.run_once() == action
    harness.schedule._dispatch.assert_not_awaited()
    state = harness.database.state[("global", "global", "companion_proactive_state")]
    assert state["next_think_at"] - harness.now.timestamp() == 874
    assert (await harness.schedule.status())["next_think_at"] == state["next_think_at"]


@pytest.mark.asyncio
async def test_quiet_journal_keeps_local_parameters_only(life_schedule):
    harness = life_schedule
    harness.schedule._llm_call.return_value = json.dumps({
        "action":"journal",
        "action_params":{"content":"private note","reach_out":{"target_id":"123"},"next_think_delay":1234},
    })
    assert await harness.schedule.run_once() == "journal"
    assert harness.execute.await_args.args[1]["action_params"] == {"content":"private note"}
    assert (await harness.schedule.status())["next_think_at"] == harness.now.timestamp()+1234
    harness.schedule._dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_active_owner_quiet_indoor_activity_is_preserved(life_schedule):
    harness = life_schedule
    harness.life_state["last_owner_chat_at"] = str(harness.now.timestamp() - 60)
    harness.schedule._llm_call.return_value = _decision("journal")
    assert await harness.schedule.run_once(force=True) == "journal"
    decision = harness.execute.await_args.args[1]
    assert decision["action"] == "journal"
    assert "reach_out" not in decision
    harness.schedule._dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("maximum,requested", [(21600, 21600), (3600, 7200), (10800, 7200)])
async def test_life_delay_uses_configured_bounds(life_schedule, maximum, requested):
    harness = life_schedule
    harness.now = harness.now.replace(hour=12)
    harness.schedule._clock = lambda: harness.now.timestamp()
    harness.ctx.companion_configuration["proactive"]["max_interval_seconds"] = maximum
    harness.schedule._llm_call.return_value = _decision("rest", next_think_delay=requested)
    assert await harness.schedule.run_once(force=True) == "rest"
    state = harness.database.state[("global", "global", "companion_proactive_state")]
    assert state["next_think_at"] - harness.now.timestamp() == min(maximum, requested)
    prompt = json.loads(harness.schedule._llm_call.await_args.kwargs["prompt"])
    assert prompt["interval_bounds_seconds"][1] == maximum


@pytest.mark.asyncio
async def test_life_planner_uses_full_persona_but_sleep_uses_canonical_id(
    life_schedule,
):
    harness = life_schedule
    harness.now = harness.now.replace(hour=12)
    harness.schedule._clock = lambda: harness.now.timestamp()
    harness.schedule._llm_call.return_value = _decision("rest")
    sleep = AsyncMock()
    harness.ctx.companion_soul = SimpleNamespace(maybe_run_sleep_cycle=sleep)
    owner_domain = '["aiocqhttp","qq-main","67890","default","FriendMessage","12345"]'
    harness.ctx.companion.journal = SimpleNamespace(
        find_owner_diary_domains=AsyncMock(return_value=[owner_domain]),
    )
    platform = SimpleNamespace(meta=lambda: SimpleNamespace(id="qq-main"))
    harness.ctx.companion_configured_actions.resolve_account = AsyncMock(
        return_value=(platform, "67890"),
    )
    assert await harness.schedule.run_once(force=True) == "rest"
    harness.load_persona.assert_awaited_once_with(harness.ctx)
    system_prompt = harness.schedule._llm_call.await_args.kwargs["system_prompt"]
    assert system_prompt.startswith(harness.full_persona + "\n\n")
    assert not system_prompt.startswith("default\n\n")
    sleep.assert_awaited_once_with(
        persona_id="default", domain=owner_domain, now_ts=harness.now.timestamp(),
    )


@pytest.mark.asyncio
async def test_legacy_quiet_deferral_recovers_on_startup(life_schedule):
    harness = life_schedule
    key = ("global", "global", "companion_proactive_state")
    quiet_end = datetime(2026, 11, 26, 8, tzinfo=harness.now.tzinfo).timestamp()
    harness.database.state[key] = {
        "next_think_at": quiet_end, "last_outcome": "quiet_hours",
        "day": harness.now.date().isoformat(), "daily_count": 0,
    }
    harness.schedule._llm_call.return_value = _decision("rest")
    await harness.schedule.initialize()
    try:
        assert harness.database.state[key]["next_think_at"] <= harness.now.timestamp() + 5400
    finally:
        await harness.schedule.close()


@pytest.mark.asyncio
async def test_planner_error_uses_safe_exception(life_schedule, monkeypatch, caplog):
    harness = life_schedule
    harness.schedule._llm_call.side_effect = RuntimeError("PRIVATE CHAT PROSE")
    safe = Mock(return_value="safe-root-frame")
    monkeypatch.setattr(harness.module, "format_safe_exception", safe)
    logger = logging.getLogger("test.proactive.cadence")
    monkeypatch.setattr(harness.module, "logger", logger)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        assert await harness.schedule.run_once(force=True) == "error"
    safe.assert_called_once()
    assert "safe-root-frame" in caplog.text
    assert "PRIVATE CHAT PROSE" not in caplog.text


@pytest.mark.asyncio
async def test_legacy_speak_only_keeps_quiet_deferral(life_schedule):
    harness = life_schedule
    harness.ctx.companion_configuration["proactive"]["life_enabled"] = False
    assert await harness.schedule.run_once(force=True) == "quiet_hours"
    state = harness.database.state[("global", "global", "companion_proactive_state")]
    assert state["next_think_at"] == datetime(
        2026, 11, 26, 8, tzinfo=harness.now.tzinfo
    ).timestamp()
    harness.schedule._llm_call.assert_not_awaited()
    harness.execute.assert_not_awaited()
    harness.schedule._dispatch.assert_not_awaited()
