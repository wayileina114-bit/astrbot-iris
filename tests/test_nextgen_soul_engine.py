"""Pillar 2 soul engine contracts and adversarial isolation regressions."""

from __future__ import annotations

import asyncio
import hashlib
import time
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.soul import (
    SoulService, SoulStateStore, resolve_soul_persona_id,
)
from astrbot.core.companion.soul.aesthetic_ledger import normalize_tag, sanitize_tags
from astrbot.core.companion.soul.group_radar import scrub_secrets_and_pii
from astrbot.core.companion.soul.mood_physics import MoodVector, render_dynamic_tail, route_restraint
from astrbot.core.companion.soul.sleep_memory import day_key


@pytest.mark.asyncio
async def test_store_is_lazy_wal_and_never_opens_original_database(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path / "isolated"))
    store = SoulStateStore()
    assert not store.db_path.exists()
    assert not (tmp_path / "isolated" / "data").exists()
    await store.run(lambda conn: conn.execute("SELECT 1").fetchone())
    assert store.db_path.is_file()
    assert store.db_path.name == "soul_state.db"
    conn = store.readonly_connection()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].casefold() == "wal"
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"mood_state", "obsession_arcs", "aesthetic_ledger", "aesthetic_reflections", "dream_cards", "sleep_digests", "group_radar", "desk_objects", "desk_inbox", "ambient_state"} <= tables
    finally:
        conn.close()
        store.close()
    assert not (tmp_path / "isolated" / "data" / "data_v4.db").exists()


@pytest.mark.asyncio
async def test_mood_clamped_routed_and_group_tail_empty():
    store = SoulStateStore(":memory:")
    soul = SoulService(store=store)
    try:
        state = await soul.on_owner_message(persona_id="p", message_text="I am exhausted and tired 累", now_ts=time.time())
        state = await soul.on_owner_message(persona_id="p", message_text="so exhausted and tired 累", now_ts=time.time())
        assert 0 <= state["energy"] <= 1 and 0 <= state["owner_fatigue_est"] <= 1
        assert state["restraint_mode"] in {"sleepy_cozy", "gentle_brief"}
        assert await soul.render_dynamic_tail(viewer_scope="public_group", persona_id="p") == ""
        assert await soul.render_dynamic_tail(viewer_scope="public_life", persona_id="p") == ""
        assert render_dynamic_tail("sleepy_cozy", viewer_scope="owner_private").startswith("[Soul Vibe: sleepy_cozy")
        assert len(render_dynamic_tail("sleepy_cozy")) <= 400
        assert route_restraint(MoodVector(energy=0.1, owner_fatigue_est=0.8)).value == "sleepy_cozy"
        assert route_restraint(MoodVector()).value == "playful"
        await asyncio.sleep(0)
        before = await store.get_mood_state("p")
        await soul.on_owner_message(persona_id="p", message_text="hello", now_ts=time.time() + 7200)
        after = await store.get_mood_state("p")
        assert after["energy"] >= before["energy"]
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_sleep_day_cache_dream_dedup_and_owner_scope():
    store = SoulStateStore(":memory:")
    soul = SoulService(store=store)
    now = time.time()
    records = [{"memory_id": "m1", "summary": "We built a rain garden", "scope_tag": "owner_private", "warmth": 0.8, "aesthetic_tag": "soft lighting"}, {"memory_id": "m2", "summary": "GROUP SECRET", "scope_tag": "public_group"}]
    calls = 0
    async def synth(payload):
        nonlocal calls
        calls += 1
        return {"title": "Rain glass", "narrative": "A garden grew inside a raindrop.", "atmosphere_tags": ["quiet"]}
    try:
        first = await soul.sleep.maybe_run_sleep_cycle(persona_id="p", records=records, synthesizer=synth, now_ts=now)
        assert first["state"] == "built" and first["memory_ids"] == ["m1"]
        assert first["dream"]["source_memory_ids"] == ["m1"]
        assert "public_group" not in first["dream"]["atmosphere_tags"]
        second = await soul.sleep.maybe_run_sleep_cycle(persona_id="p", records=records, synthesizer=synth, now_ts=now + 1)
        assert second["state"] == "cached" and calls == 1
        assert len(await store.list_dream_cards("p")) == 1
        assert (await store.get_latest_sleep_digest("p", first["domain_hash"], viewer_scope="public_group")) is None
        next_day = datetime.combine(datetime.fromisoformat(day_key(now)).date(), datetime.min.time()).timestamp() + 86400
        third = await soul.sleep.maybe_run_sleep_cycle(persona_id="p", records=records, synthesizer=synth, now_ts=next_day)
        assert third["state"] == "built" and calls == 2
        assert len(await store.list_dream_cards("p", now=next_day)) == 2
    finally:
        await soul.close()


def test_resolve_soul_persona_id_rejects_prompts_and_owner():
    prompt = "You are a cat.\n" * 70
    assert len(prompt) > 64
    assert resolve_soul_persona_id() == "default"
    assert resolve_soul_persona_id(req={"persona_id": prompt}) == "default"
    assert resolve_soul_persona_id(context={"persona_id": "owner"}) == "default"
    assert resolve_soul_persona_id(event={"get_extra": lambda _: "owner"}) == "default"
    assert resolve_soul_persona_id(req={"persona_id": "  owner "}, fallback="safe") == "safe"
    assert resolve_soul_persona_id(req={"persona_id": "  persona-a "}) == "persona-a"
    assert resolve_soul_persona_id(req={"conversation": {"persona_id": "req-b"}}) == "req-b"
    event = SimpleNamespace(get_extra=lambda key: {"_trace_persona_id": "event-c"}.get(key))
    assert resolve_soul_persona_id(event=event, req={"conversation": {"persona_id": prompt}}) == "event-c"
    context = SimpleNamespace(companion=SimpleNamespace(persona_id="owner"),
                              persona_manager=SimpleNamespace(default_persona_id="manager-d"))
    assert resolve_soul_persona_id(context) == "manager-d"
    assert resolve_soul_persona_id(req="string-persona") == "string-persona"
    assert resolve_soul_persona_id(req=prompt) == "default"
    assert resolve_soul_persona_id(req="owner") == "default"
    traced = SimpleNamespace(_trace_persona_id="trace-persona")
    assert resolve_soul_persona_id(context=traced) == "trace-persona"


@pytest.mark.asyncio
async def test_soul_state_startup_migration_idempotent_no_pk_collision(tmp_path):
    path = tmp_path / "soul_state.db"
    store = SoulStateStore(path)
    await store.run(lambda conn: None)
    await store.run(lambda conn: None)  # initialize schema before seeding legacy data
    bad = "legacy prompt\n" * 50
    required = {
        "mood_state": {"last_updated_ts": 1.0},
        "dream_cards": {"dream_id": "dream", "day_key": "2026-01-01", "title": "t", "narrative": "n", "created_at": 1.0, "expires_at": 9999999999.0},
        "sleep_digests": {"domain_hash": "domain", "scope_tag": "owner_private", "digest_text": "d", "digest_hash": "h", "built_at": 1.0, "valid_until": 9999999999.0},
        "desk_inbox": {"item_id": "item", "sender_role": "owner", "kind": "note", "created_at": 1.0, "expires_at": 9999999999.0},
        "obsession_arcs": {"arc_id": "arc", "topic": "t", "stage": "discovery", "started_at": 1.0, "stage_updated_at": 1.0, "expires_at": 9999999999.0},
        "aesthetic_ledger": {"tag": "light", "category": "lighting", "last_seen_ts": 1.0},
    }
    def seed(conn):
        for table, fields in required.items():
            # A default row plus colliding owner and prompt rows exercise both
            # UPDATE OR IGNORE conflict handling and safe duplicate cleanup.
            for persona in ("default", "owner", bad):
                values = {"persona_id": persona, **fields}
                columns = ",".join(values)
                placeholders = ",".join("?" for _ in values)
                conn.execute(f"INSERT OR IGNORE INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values()))
    await store.run(seed)
    store.close()
    for _ in range(2):
        migrated = SoulStateStore(path)
        await migrated.run(lambda conn: None)
        migrated.close()
    with sqlite3.connect(path) as conn:
        for table in required:
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE persona_id='default'").fetchone()[0] == 1
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE persona_id='owner' OR length(persona_id)>64").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_obsession_no_replay_no_rewind_and_public_private_filter():
    store = SoulStateStore(":memory:")
    soul = SoulService(store=store)
    now = time.time()
    try:
        arc = await soul.obsessions.on_project_start(persona_id="p", topic="Rain Garden", now_ts=now, scope_tag="owner_private")
        await soul.obsessions.on_milestone(persona_id="p", arc_id=arc["arc_id"], stage="tinkering", last_action_id="action-1", now_ts=now + 1)
        assert await soul.obsessions.on_milestone(persona_id="p", arc_id=arc["arc_id"], stage="tinkering", last_action_id="action-1", now_ts=now + 2) is None
        assert await soul.obsessions.on_milestone(persona_id="p", arc_id=arc["arc_id"], stage="discovery", last_action_id="rewind", now_ts=now + 3) is None
        assert await store.list_active_obsessions("p", include_owner_private=False) == []
        assert len(await store.list_active_obsessions("p")) == 1
        await soul.obsessions.on_milestone(persona_id="p", arc_id=arc["arc_id"], stage="showcase", artifact_sha256="abc", now_ts=now + 4)
        assert (await store.list_active_obsessions("p"))[0]["artifacts"] == ["abc"]
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_gene_hygiene_weight_and_explicit_bypass():
    assert sanitize_tags(["soft lighting", "soft_lighting", "by artist_name", "artist:foo", "水彩", "nsfw", "watermark", "[dreamy]", "1girl", "<b>glow</b>"]) == ["soft lighting"]
    assert normalize_tag("Dreamy") == "dreamy"
    store = SoulStateStore(":memory:")
    soul = SoulService(store=store)
    try:
        clean = await soul.aesthetics.candidate_genes(persona_id="p", source_tags=["soft lighting", "dreamy", "水彩", "nsfw"], source_pid="1", now_ts=time.time())
        assert clean == ["soft lighting", "dreamy"]
        assert set(await soul.aesthetics.prompt_genes(persona_id="p")) == {"soft lighting", "dreamy"}
        assert await soul.aesthetics.prompt_genes(persona_id="p", scope_tag="owner_private") == []
        before = await store.list_aesthetic_genes("p")
        result = await soul.aesthetics.evolve_genes(persona_id="p", generated_sha256="a" * 64, injected_tags=["soft lighting"], verdict="boost")
        after = await store.list_aesthetic_genes("p")
        assert next(g for g in after if g["tag"] == "soft lighting")["weight"] > next(g for g in before if g["tag"] == "soft lighting")["weight"]
        assert result["verdict"] == "boost"
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_group_radar_fail_closed_cross_group_and_scrubbing():
    store = SoulStateStore(":memory:")
    soul = SoulService(store=store)
    now = time.time()
    try:
        assert not await soul.radar.ingest_group_moment(persona_id="p", is_owner_private=True, scope_kind="group", group_id="A", group_name="A", raw_summary="secret", now=now)
        assert not await soul.radar.ingest_group_moment(persona_id="p", is_owner_private=False, scope_kind="dm", group_id="A", group_name="A", raw_summary="secret", now=now)
        assert await soul.radar.ingest_group_moment(persona_id="p", is_owner_private=False, scope_kind="group", group_id="A", group_name="A", raw_summary="mail a@b.com token=abcdef", now=now)
        assert await soul.radar.read_for_dm(persona_id="p", viewer_is_owner_private=False) == []
        assert await soul.radar.read_for_dm(persona_id="p", viewer_is_owner_private=True, source_group_id="A") == []
        rows = await soul.radar.read_for_dm(persona_id="p", viewer_is_owner_private=True, source_group_id="B")
        assert len(rows) == 1 and "a@b.com" not in rows[0]["summary_text"] and "abcdef" not in rows[0]["summary_text"]
        assert len(rows[0]["summary_text"]) <= 200
        for i in range(7):
            await soul.radar.ingest_group_moment(persona_id="p", is_owner_private=False, scope_kind="group", group_id="A", group_name="A", raw_summary=f"moment {i}", now=now + i + 1)
        assert len(await soul.radar.read_for_dm(persona_id="p", viewer_is_owner_private=True, source_group_id="C")) <= 5
        assert await soul.radar.read_for_dm(persona_id="p", viewer_is_owner_private=True, source_group_id="C", now=now + 86410) == []
        assert "abc" in scrub_secrets_and_pii("abc")
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_desk_and_ambient_crud():
    store = SoulStateStore(":memory:")
    try:
        obj = await store.upsert_desk_object("o1", "p", kind="dream", payload={"x": 1})
        assert obj["object_id"] == "o1"
        assert await store.update_desk_object("o1", "p", pinned=True, title="new")
        assert (await store.list_desk_objects("p"))[0]["title"] == "new"
        assert not await store.update_desk_object("o1", "other", title="leak")
        item = await store.add_desk_inbox("i1", "p", sender_role="companion", kind="dream")
        assert item["item_id"] == "i1"
        assert await store.mark_desk_inbox_discovered("i1", "p")
        assert not await store.mark_desk_inbox_discovered("i1", "p")
        await store.set_ambient_enabled("p", True)
        await store.record_ambient_signal("p", "rain", {"level": 0.5}, scope_tag="public_life")
        assert len(await store.get_ambient_state("p")) == 2
        assert len(await store.get_ambient_state("p", include_public=False)) == 1
        token = await store.get_or_create_ambient_token("p")
        assert await store.get_or_create_ambient_token("p") == token
        assert len(await store.get_ambient_state("p")) == 3
        assert len(await store.get_ambient_state("p", include_public=False)) == 2
        assert await store.delete_desk_object("o1", "p")
        assert await store.list_desk_objects("p") == []
    finally:
        store.close()


@pytest.mark.asyncio
async def test_whatif_is_byte_for_byte_read_only_and_constellation_filters(tmp_path):
    path = tmp_path / "soul.db"
    store = SoulStateStore(path)
    soul = SoulService(store=store)
    now = time.time()
    await soul.on_owner_message(persona_id="p", message_text="hello", now_ts=now)
    await soul.obsessions.on_project_start(persona_id="p", topic="private", now_ts=now, scope_tag="owner_private")
    await soul.obsessions.on_project_start(persona_id="p", topic="public", now_ts=now, scope_tag="public_life")
    store.close()
    before = path.read_bytes()
    digest = hashlib.sha256(before).hexdigest()
    existing_connection = store._conn
    public = await soul.whatif_simulate(persona_id="p", scope="public_group", message="hi", now_ts=now + 1)
    private = await soul.whatif_simulate(persona_id="p", scope="owner_private", message="tired", now_ts=now + 1)
    assert public["allowed"] and public["read_only"]
    assert public["firewall"]["allowed"] and public["firewall"]["blocked_scopes"] == ["owner_private"]
    assert all(node["scope_tag"] != "owner_private" for node in public["activated_nodes"])
    assert private["predicted_mode"] in {"sleepy_cozy", "gentle_brief"}
    assert public["cache_prefix_stable"]
    assert path.read_bytes() == before
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert store._conn is existing_connection
    visible = await soul.constellation_snapshot(persona_id="p", include_owner_private=False)
    assert visible["nodes"] and all(n["scope_tag"] == "public_life" for n in visible["nodes"])
    hidden = await soul.constellation_snapshot(persona_id="p")
    assert len(hidden["nodes"]) > len(visible["nodes"])
    store.close()
    # A simulator on a nonexistent DB must not create even the directory/schema.
    absent = tmp_path / "absent" / "soul.db"
    fresh = SoulService(store=SoulStateStore(absent))
    result = await fresh.whatif_simulate(persona_id="none", scope="owner_private", message="hi")
    assert result["read_only"] and not absent.parent.exists()
    await fresh.close()


@pytest.mark.asyncio
async def test_ttl_and_lifecycle_facade_properties():
    from astrbot.core.companion.lifecycle import CompanionLifecycle
    from astrbot.core.companion.manager import CompanionManager
    from types import SimpleNamespace

    store = SoulStateStore(":memory:")
    soul = SoulService(store=store)
    try:
        await soul.radar.ingest_group_moment(persona_id="p", is_owner_private=False, scope_kind="group", group_id="A", group_name="A", raw_summary="old", now=time.time() - 86401)
        await store.run(lambda conn: conn.execute("SELECT 1"))
        assert await soul.radar.read_for_dm(persona_id="p", viewer_is_owner_private=True) == []
        lifecycle = object.__new__(CompanionLifecycle)
        lifecycle.soul = soul
        lifecycle._telemetry = None
        assert lifecycle.soul_store is store
        context = SimpleNamespace(companion_soul=soul)
        manager = object.__new__(CompanionManager)
        manager.context = context
        manager._telemetry_owner = None
        assert manager.soul is soul and manager.soul_store is store
        assert manager.telemetry is None  # observer is optional
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_life_payload_envelope_and_cache_revision_validator(monkeypatch):
    """A read-through hit and reload must both retain the revision envelope."""
    from astrbot.core.companion import life

    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    class Database:
        pass

    bind = Database()
    session = SimpleNamespace(bind=bind)
    revisions = iter([1, 1, 1, 2, 2, 2])

    async def fake_load(_session, _key):
        revision = next(revisions)
        return (
            SimpleNamespace(revision=revision, allowed=True),
            {"current_activity": f"revision-{revision}"},
        )

    @asynccontextmanager
    async def get_db():
        yield session

    bind.get_db = get_db
    loader = AsyncMock(side_effect=fake_load)
    monkeypatch.setattr(life, "_load", loader)
    cache = life._read_cache_for(bind)
    cache.invalidate_all()

    first = await life._load_life_payload(session, now=now)
    assert first == (1, {"current_activity": "revision-1"})
    # The second call is a cache hit validated against the same revision.
    assert await life._load_life_payload(session, now=now) == first
    assert loader.await_count == 3
    # A stale revision must fail validation and reload the current envelope.
    assert await life._load_life_payload(session, now=now) == (
        2, {"current_activity": "revision-2"}
    )
    assert loader.await_count == 6

    cache.invalidate_all()
    monkeypatch.setattr(life, "_load", AsyncMock(return_value=(None, None)))
    assert await life._load_life_payload(session, now=now) == (None, None)


@pytest.mark.asyncio
async def test_life_planner_never_reads_or_attaches_owner_private_context(
    tmp_path, monkeypatch
):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlmodel import SQLModel

    from astrbot.core.companion import life

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        class Database:
            def get_db(self):
                return factory()

            async def get_preference(self, *_args, **_kwargs):
                return None

        store = SoulStateStore(":memory:")
        soul = SoulService(store=store)
        try:
            now = time.time()
            await soul.obsessions.on_project_start(
                persona_id="p", topic="OWNER PRIVATE ARC",
                scope_tag="owner_private", now_ts=now,
            )
            await soul.obsessions.on_project_start(
                persona_id="p", topic="PUBLIC LIFE ARC",
                scope_tag="public_life", now_ts=now,
            )
            await store.add_desk_inbox(
                "desk-secret", "p", sender_role="companion", kind="dream",
                content={"text": "OWNER PRIVATE DESK"}, now=now,
            )
            original_list = store.list_active_obsessions

            async def public_only(*args, **kwargs):
                assert kwargs.get("include_owner_private") is False
                return await original_list(*args, **kwargs)

            monkeypatch.setattr(store, "list_active_obsessions", public_only)
            monkeypatch.setattr(
                store, "list_desk_inbox",
                AsyncMock(side_effect=AssertionError("public Life read desk inbox")),
            )
            context = SimpleNamespace(
                companion=SimpleNamespace(database=Database(), persona_id="p"),
                companion_configuration={"proactive": {}},
                companion_soul=soul,
            )
            monkeypatch.setattr(life, "load_life_persona", AsyncMock(return_value="p"))
            monkeypatch.setattr(life, "_cached_weather", AsyncMock(return_value=None))
            monkeypatch.setattr(
                life, "_owner_private_context",
                AsyncMock(return_value=({"owner_secret": "PRIVATE"}, [])),
            )
            monkeypatch.setattr(life, "_recent_group_reflections", AsyncMock(return_value=[]))
            planner, _ = await life.load_life_wake_inputs(
                context, now=datetime.now(timezone.utc)
            )
            serialized = repr(planner)
            assert "owner_private_context" not in planner
            assert "PUBLIC LIFE ARC" in serialized
            assert "OWNER PRIVATE ARC" not in serialized
            assert "OWNER PRIVATE DESK" not in serialized
            assert "PRIVATE" not in serialized
        finally:
            await soul.close()
    finally:
        await engine.dispose()


def test_desk_inbox_match_requires_explicit_non_none_evidence_id():
    from astrbot.core.companion.life import _desk_item_references

    unrelated = {"item_id": "desk-1", "content": {}}
    assert not _desk_item_references(unrelated, [], {})
    assert not _desk_item_references(
        {"item_id": None, "content": {"entry_id": None}},
        [{"entry_id": None}], {"entry_id": None},
    )
    assert _desk_item_references(
        {"item_id": "desk-1", "content": {}},
        [], {"entry_id": "desk-1"},
    )
    assert _desk_item_references(
        {"item_id": "desk-2", "content": {"event_msg_id": "msg-1"}},
        [{"entry_id": "msg-1"}], {},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("style", [None, "literal_prompt", "preset", "artist"])
async def test_public_drawing_gene_injection_honors_explicit_style_and_sanitizes(
    monkeypatch, style
):
    from astrbot.core.companion import drawing

    route = SimpleNamespace(
        node_id="node-1", model="nai-v4-original", size="1024x1024",
        square_lock=False, extra_body={},
    )
    configuration = {
        "providers": [{"id": "node-1"}],
        "optimizer_config": {"enable_optimizer": False},
    }
    prompt_genes = AsyncMock(
        return_value=["soft lighting", "by artist_name", "nsfw"]
    )
    context = SimpleNamespace(
        companion_configuration={"drawing": configuration},
        companion_soul=SimpleNamespace(prompt_genes=prompt_genes),
        companion=SimpleNamespace(persona_id="p", domain=lambda _event: drawing.LIFE_DOMAIN),
    )
    images = SimpleNamespace(_disk=AsyncMock(return_value={"prompt": "artist recipe"}))
    service = drawing.HostDrawing(context, actions=object(), images=images)
    monkeypatch.setattr(drawing, "select_drawing", lambda *_args, **_kwargs: route)
    monkeypatch.setattr(drawing, "is_nai_model", lambda _model: True)
    monkeypatch.setattr(drawing, "nai_prompt", lambda prompt, **_kwargs: prompt)
    monkeypatch.setattr(drawing, "match_character_hints", lambda *_args, **_kwargs: [])
    selection = {"mode": "draw", "prompt": "a quiet room", "count": 1, "references": []}
    if style == "artist":
        selection["artist"] = "123"
    elif style == "literal_prompt":
        selection["literal_prompt"] = True
    elif style == "preset":
        selection["preset"] = "cinematic"

    _, _, request, _ = await service._definition(None, selection)
    if style is None:
        prompt_genes.assert_awaited_once_with(
            persona_id="p", scope_tag="public_life"
        )
        assert request["soul_injected_genes"] == ["soft lighting"]
        assert request["prompt"] == "a quiet room, soft lighting"
    else:
        prompt_genes.assert_not_awaited()
        assert request["soul_injected_genes"] == []
        assert request["prompt"] == "a quiet room"
    assert "by artist_name" not in request["prompt"]
    assert "nsfw" not in request["prompt"]


@pytest.mark.asyncio
async def test_soul_store_prune_expired_desk_inbox_over_cap(tmp_path):
    from astrbot.core.companion.soul.store import SoulStateStore

    store = SoulStateStore(tmp_path / "soul_inbox.db")
    now = __import__("time").time()
    base_ts = now - 100.0
    for i in range(55):
        await store.add_desk_inbox(
            f"inbox-{i}",
            "Gemini",
            sender_role="owner",
            kind="note",
            content={"text": f"note {i}"},
            now=base_ts + i,
            ttl=86400.0,
        )
    removed = await store.run(lambda conn: store.prune_expired(conn, now=now))
    assert removed.get("desk_inbox") == 5
    remaining = await store.list_desk_inbox("Gemini", limit=100)
    assert len(remaining) == 50
    assert remaining[0]["item_id"] == "inbox-54"


def test_telemetry_rotate_survives_transient_permission_error(tmp_path, monkeypatch):
    from astrbot.core.companion.telemetry import MindTelemetryObserver

    path = tmp_path / "mind_telemetry.jsonl"
    path.write_text('{"ts": 1}\n', encoding="utf-8")
    obs = MindTelemetryObserver(jsonl_path=path, max_bytes=10)
    attempts = {"count": 0}
    real_replace = __import__("os").replace

    def flaky_replace(src, dst):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError(5, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr("astrbot.core.companion.telemetry.os.replace", flaky_replace)
    monkeypatch.setattr("astrbot.core.companion.telemetry.time.sleep", lambda _s: None)
    obs._write_line(path, '{"ts": 2}\n')
    assert attempts["count"] == 3
    assert path.exists()
    assert (tmp_path / "mind_telemetry.jsonl.1").exists()
