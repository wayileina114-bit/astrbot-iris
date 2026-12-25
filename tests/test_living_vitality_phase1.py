"""Deterministic coverage for the native owner REM domain and digest."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core import companion_hooks
from astrbot.core.astr_main_agent import _wire_nextgen_turn_seams
from astrbot.core.companion.authority import CompanionAuthority
from astrbot.core.companion.diary import DiaryService
from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.soul import SoulService, SoulStateStore, sleep_memory
from astrbot.core.companion.soul.service import resolve_owner_rem_domain
from astrbot.core.platform import MessageType
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceManager
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

PERSONA = "cat"
OWNER = "12345"
ACCOUNT = "67890"
PLATFORM = "qq-main"
LOCAL_TZ = timezone(timedelta(hours=8))
BEFORE_MIDNIGHT = datetime(2030, 1, 15, 23, 55, tzinfo=LOCAL_TZ).timestamp()
AFTER_MIDNIGHT = BEFORE_MIDNIGHT + 600
RECORDS = [{"memory_id": "paper-boat", "summary": "主人记得窗边的纸船"}]
LIVING_HEADER = "[主人私聊近况（参考资料）]"
DREAM = {
    "title": "窗边纸船",
    "narrative": "我看见窗边的纸船漂过月光。" * 6,
    "atmosphere_tags": ["安静", "月色"],
}


class NativeEvent:
    def __init__(self, **attributes):
        vars(self).update(attributes)


@pytest.fixture
def rem(tmp_path, monkeypatch):
    monkeypatch.setattr(sleep_memory, "_LOCAL_TZ", LOCAL_TZ)
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path)
    context = SimpleNamespace(
        companion_configuration={"identity": {"owner_ids": [OWNER]}},
        sources=SimpleNamespace(_scope=SourceManager._scope, database=None),
        companion_telemetry=Mock(),
        companion_configured_actions=SimpleNamespace(
            resolve_account=AsyncMock(return_value=(
                SimpleNamespace(meta=lambda: SimpleNamespace(id=PLATFORM)), ACCOUNT,
            )),
        ),
    )
    authority = CompanionAuthority(context)
    journal = DiaryService(authority)
    context.companion = SimpleNamespace(journal=journal)

    def event(*, persona=PERSONA, account=ACCOUNT, sender=OWNER, group=""):
        origin = f"{PLATFORM}:{group or sender}"
        extras = {"_trace_persona_id": persona}
        return NativeEvent(
            unified_msg_origin=origin,
            message_obj=SimpleNamespace(group_id=group, raw_message={
                "post_type": "message",
                "message_type": "group" if group else "private",
                "sub_type": "normal" if group else "friend",
                "user_id": int(sender),
                "self_id": int(account),
            }),
            message_str="hello",
            get_message_str=lambda: "hello",
            get_sender_name=lambda: sender,
            get_extra=extras.get,
            set_extra=extras.__setitem__,
            get_platform_name=lambda: "aiocqhttp",
            get_platform_id=lambda: PLATFORM,
            get_self_id=lambda: account,
            get_sender_id=lambda: sender,
            get_group_id=lambda: group,
            get_message_type=lambda: (
                MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE
            ),
            is_private_chat=lambda: not group,
        )

    domain = authority.domain(event())
    journal.find_owner_diary_domains = AsyncMock(return_value=[
        authority.domain(event(account="67891")), domain,
    ])
    store = SoulStateStore(tmp_path / "soul.sqlite3")
    soul = context.companion_soul = SoulService(context, store=store)
    soul._dream_records = AsyncMock(return_value=RECORDS)
    soul._generate_dream = AsyncMock(return_value=DREAM)
    try:
        yield SimpleNamespace(soul=soul, context=context, domain=domain, event=event)
    finally:
        store.close()


@pytest.fixture
def living_turn(rem, monkeypatch):
    context = rem.context
    context.get_config = lambda _: {"timezone": "UTC"}
    companion = context.companion
    companion.database = None
    companion.recall = AsyncMock(return_value=[])
    companion.affect = AsyncMock(return_value={})
    companion.read_recent_diaries = AsyncMock(return_value=[])
    companion.interruptions = AsyncMock(return_value=[])
    companion.core = SimpleNamespace(blocks=AsyncMock(return_value=[]))
    companion.dossier = SimpleNamespace(injected_view=AsyncMock(return_value=None))
    companion.prepare = AsyncMock(side_effect=lambda event, **kwargs: PreparedCompanionInput(
        domain=companion.journal.authority.domain(event),
        current_id="current",
        sources=(PreparedSource("current", "rev", event.get_sender_id(), (), "hello"),),
    ))
    monkeypatch.setattr(companion_hooks, "load_chat_life_inputs", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(companion_hooks.HostSpeech, "configured_for", AsyncMock(return_value=None))
    monkeypatch.setattr(companion_hooks, "time", lambda: AFTER_MIDNIGHT)
    monkeypatch.setattr(sleep_memory, "time", SimpleNamespace(time=lambda: AFTER_MIDNIGHT))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(AFTER_MIDNIGHT, tz)

    monkeypatch.setattr(companion_hooks, "datetime", Clock)
    return companion_hooks.CompanionHooks(context)


async def assemble_living_turn(rem, hooks, event, *, session=None):
    request = ProviderRequest(
        prompt="hello", system_prompt="STATIC BASE", session_id=session or rem.domain,
        conversation=SimpleNamespace(history=[], persona_id=event.get_extra("_trace_persona_id")),
    )
    await _wire_nextgen_turn_seams(event, request, rem.context)
    await hooks._prepare(event, request, asyncio.Event(), ())
    return request


def living_parts(request):
    return [part for part in request.extra_user_content_parts if part.text.startswith(LIVING_HEADER)]


@pytest.mark.asyncio
async def test_cold_owner_request_finishes_while_private_reader_is_blocked(rem, living_turn, monkeypatch):
    reader_started = asyncio.Event()
    release_reader = asyncio.Event()

    async def read_brief(persona_id):
        reader_started.set()
        await release_reader.wait()
        return {"desk_inbox": [{"title": "COLD_PRIVATE_NOTE"}]}

    reader = AsyncMock(side_effect=read_brief)
    monkeypatch.setattr(rem.soul, "owner_private_living_brief", reader)
    hooks = living_turn
    try:
        request = await asyncio.wait_for(assemble_living_turn(rem, hooks, rem.event()), timeout=2)
        assert not living_parts(request)
        await asyncio.wait_for(reader_started.wait(), timeout=2)
        (refresh,) = hooks.owner_living_cache._tasks
        assert not refresh.done()
        reader.assert_awaited_once_with(PERSONA)
        release_reader.set()
        await refresh
        (part,) = living_parts(await assemble_living_turn(rem, hooks, rem.event()))
        assert part.text.splitlines()[-1] == "书桌留有一则：COLD_PRIVATE_NOTE"
    finally:
        release_reader.set()
        await hooks.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw_changes", "marker"), [
    ({"sub_type": "group"}, None),
    ({"post_type": "notice"}, None),
    ({"user_id": 54321}, None),
    ({}, "_qzone_automation_run"),
    ({}, "_companion_configured_action"),
    ({}, "companion_technical_wake"),
    ({}, "_companion_poke_admission"),
], ids=["temporary-session", "non-message", "mismatched-sender", "qzone", "configured-action",
        "technical-wake", "poke"])
async def test_non_native_or_automated_owner_events_cannot_read_private_snapshot(
    rem, living_turn, monkeypatch, raw_changes, marker,
):
    event = rem.event()
    event.message_obj.raw_message.update(raw_changes)
    if marker:
        event.set_extra(marker, object())
    hooks = living_turn
    peek = Mock(wraps=hooks.owner_living_cache.peek)
    refresh = Mock(wraps=hooks.owner_living_cache.schedule_refresh)
    private_read = AsyncMock()
    digest_read = AsyncMock()
    mood_write = AsyncMock()
    monkeypatch.setattr(hooks.owner_living_cache, "peek", peek)
    monkeypatch.setattr(hooks.owner_living_cache, "schedule_refresh", refresh)
    monkeypatch.setattr(rem.soul, "owner_private_living_brief", private_read)
    monkeypatch.setattr(rem.soul, "get_frozen_digest", digest_read)
    monkeypatch.setattr(rem.soul.mood, "on_owner_message", mood_write)
    request = ProviderRequest(prompt="hello", conversation=SimpleNamespace(persona_id=PERSONA))
    try:
        assert await hooks._owner_living_part(event, request) is None
        await _wire_nextgen_turn_seams(event, request, rem.context)
        assert not living_parts(request)
        peek.assert_not_called()
        refresh.assert_not_called()
        private_read.assert_not_called()
        digest_read.assert_not_called()
        mood_write.assert_not_called()
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_owner_and_group_receive_scoped_parts_with_identical_prefix_bytes(rem, living_turn):
    group = rem.event(group="24680")
    public_domain = rem.context.companion.journal.authority.domain(group)
    for domain, scope, memory_id, text in (
        (rem.domain, "owner_private", "private-id", "PRIVATE_REM_CANARY"),
        (public_domain, "public_group", "public-id", "PUBLIC_REM_CANARY"),
    ):
        cycle = await rem.soul.sleep.maybe_run_sleep_cycle(
            persona_id=PERSONA, domain=domain, scope_tag=scope, now_ts=BEFORE_MIDNIGHT,
            records=[{"memory_id": memory_id, "summary": text, "scope_tag": scope}],
        )
        assert cycle["state"] == "built"

    hooks = living_turn
    try:
        cold = await assemble_living_turn(rem, hooks, rem.event())
        (refresh,) = hooks.owner_living_cache._tasks
        await refresh
        owner = await assemble_living_turn(rem, hooks, rem.event())
        group_request = await assemble_living_turn(rem, hooks, group, session=public_domain)
        (private_part,) = living_parts(owner)
        assert private_part.text.splitlines()[-1] == "记忆余韵：PRIVATE_REM_CANARY"
        assert private_part.model_dump_for_context()["_no_save"] is True
        owner_tail = "\n".join(part.text for part in owner.extra_user_content_parts)
        group_tail = "\n".join(part.text for part in group_request.extra_user_content_parts)
        assert "PUBLIC_REM_CANARY" not in owner_tail
        assert "<Soul Digest>\nPUBLIC_REM_CANARY\n</Soul Digest>" in group_tail
        assert "PRIVATE_REM_CANARY" not in group_tail
        assert not living_parts(group_request)
        assert cold.system_prompt.encode() == owner.system_prompt.encode() == group_request.system_prompt.encode()
        assert cold._nextgen_prefix_hash == owner._nextgen_prefix_hash == group_request._nextgen_prefix_hash
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_owner_turn_uses_current_scene_before_and_after_background_refresh(
    rem,
    living_turn,
    monkeypatch,
):
    hooks = living_turn
    monkeypatch.setattr(
        companion_hooks,
        "read_owner_activity_card",
        AsyncMock(return_value={"current_activity": "old-public-rest"}),
    )
    current = {"current_activity": "private-making-tea", "energy": 73}
    monkeypatch.setattr(
        companion_hooks,
        "load_chat_life_inputs",
        AsyncMock(return_value=("", current)),
    )
    try:
        cold = await assemble_living_turn(rem, hooks, rem.event())
        assert "private-making-tea" in living_parts(cold)[0].text
        await asyncio.gather(*hooks.owner_living_cache._tasks)
        current["current_activity"] = "private-tea-ready"
        warm = await assemble_living_turn(rem, hooks, rem.event())
        (part,) = living_parts(warm)
        assert "private-tea-ready" in part.text
        assert "old-public-rest" not in part.text
        assert "private-making-tea" not in part.text
        assert part.model_dump_for_context()["_no_save"] is True
        assert not living_parts(
            await assemble_living_turn(rem, hooks, rem.event(group="456"))
        )
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_native_life_tool_and_recall_share_the_verified_turn_scope(rem, tmp_path):
    from astrbot.core.companion.life import execute_life_action, sync_life_from_chat
    from astrbot.core.companion.memory_tools import CompanionMemoryTools
    from astrbot.core.db.sqlite import SQLiteDatabase

    database = SQLiteDatabase(str(tmp_path / "timeline.db"))
    context = rem.context
    context.companion.database = database
    context.companion.recall = AsyncMock(return_value=[])
    tools = CompanionMemoryTools(context)
    domain = context.companion.journal.authority.domain
    tools._prepared = AsyncMock(
        side_effect=lambda event: SimpleNamespace(domain=domain(event))
    )
    now = datetime.fromtimestamp(AFTER_MIDNIGHT, LOCAL_TZ)
    owner = rem.event()
    group = rem.event(group="24680")
    try:
        await database.initialize()
        await execute_life_action(
            context,
            {
                "action": "journal",
                "action_params": {
                    "content": "private-drawing",
                    "activity": "private-sketching",
                },
            },
            private_plan=True,
            now=now,
        )
        await sync_life_from_chat(
            database,
            context.companion_configuration,
            domain=domain(group),
            now=now,
            life_update={"current_activity": "group-guessing"},
        )
        snapshot = await tools.life(owner)
        assert snapshot["life_state"]["current_activity"] == "private-sketching"
        assert snapshot["entries"][0]["thought"] == "private-drawing"
        recalled = await tools.recall(owner, "drawing")
        assert recalled["life_entries"][0]["thought"] == "private-drawing"
        assert (await tools.life(group))["life_state"][
            "current_activity"
        ] == "group-guessing"
        automated = rem.event()
        automated.set_extra("companion_technical_wake", object())
        temporary = rem.event()
        temporary.message_obj.raw_message["sub_type"] = "group"
        for event in (group, rem.event(sender="54321"), automated, temporary):
            assert "private-" not in repr(await tools.life(event))
            assert "private-" not in repr(await tools.recall(event, "drawing"))
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_automatic_rem_survives_midnight_in_the_same_owner_domain(rem, monkeypatch, living_turn):
    soul, domain = rem.soul, rem.domain
    legacy_rows = [
        (PERSONA, key, "owner_private", text, f"historical-{key}", 1, "{}",
         BEFORE_MIDNIGHT - 600, BEFORE_MIDNIGHT + 86400)
        for key, text in [("", "historical empty domain"), ("life", "historical life domain")]
    ]
    await soul.store.run(lambda conn: conn.executemany(
        "INSERT INTO sleep_digests VALUES (?,?,?,?,?,?,?,?,?)", legacy_rows,
    ))
    now = BEFORE_MIDNIGHT
    monkeypatch.setattr(sleep_memory, "time", SimpleNamespace(time=lambda: now))

    scheduled_domain = await resolve_owner_rem_domain(rem.context, persona_id=PERSONA)
    assert scheduled_domain == domain
    assert await soul.get_frozen_digest(persona_id=PERSONA, domain=domain) is None
    result = await soul.maybe_run_sleep_cycle(
        persona_id=PERSONA, domain=scheduled_domain, now_ts=now,
    )
    assert result["state"] == "built"
    assert result["day_key"] == "2030-01-15"
    assert result["digest_text"] == RECORDS[0]["summary"]
    assert result["valid_until"] == BEFORE_MIDNIGHT + 24 * 3600
    assert result["dream"]["source_memory_ids"] == ["paper-boat"]
    soul._dream_records.assert_awaited_once_with(BEFORE_MIDNIGHT, domain)
    soul._generate_dream.assert_awaited_once()

    now = AFTER_MIDNIGHT
    assert sleep_memory.day_key(now) == "2030-01-16"
    assert now < result["valid_until"]
    owner_event = rem.event()
    live_domain = await resolve_owner_rem_domain(rem.context, persona_id=PERSONA, event=owner_event)
    assert live_domain == scheduled_domain
    saved = await soul.get_frozen_digest(persona_id=PERSONA, domain=live_domain)
    assert saved is not None
    assert {key: saved[key] for key in (
        "digest_text", "digest_hash", "memory_count", "built_at", "valid_until",
    )} == {key: result[key] for key in (
        "digest_text", "digest_hash", "memory_count", "built_at", "valid_until",
    )}

    await soul.store.add_desk_inbox(
        "unread-note", PERSONA, sender_role="owner", kind="note",
        content={"title": "UNREAD_DESK_NOTE"}, now=AFTER_MIDNIGHT,
    )
    hooks = living_turn
    try:
        assert not living_parts(await assemble_living_turn(rem, hooks, owner_event))
        (refresh,) = hooks.owner_living_cache._tasks
        await refresh
        owner_event = rem.event()
        request = await assemble_living_turn(rem, hooks, owner_event)
        (part,) = living_parts(request)
        assert part.text.splitlines()[-1] == f"记忆余韵：{saved['digest_text']}"
        assert part.model_dump_for_context()["_no_save"] is True
        assert "UNREAD_DESK_NOTE" not in part.text

        # Re-enter both request seams for the same turn and check the final request.
        await _wire_nextgen_turn_seams(owner_event, request, rem.context)
        await hooks._prepare(owner_event, request, asyncio.Event(), ())
        tail = "\n".join(part.text for part in request.extra_user_content_parts)
        assert living_parts(request) == [part]
        assert tail.count(saved["digest_text"]) == 1
        assert "<Soul Digest>" not in tail
        assert saved["digest_text"] not in request.system_prompt

        for event in (
            rem.event(group="24680"), rem.event(sender="54321"),
            rem.event(persona="other-cat"), rem.event(account="67891"),
        ):
            # Even a group request carrying the private session key cannot read the REM.
            other_request = await assemble_living_turn(rem, hooks, event)
            tail = "\n".join(part.text for part in other_request.extra_user_content_parts)
            assert saved["digest_text"] not in tail
            assert "<Soul Digest>" not in tail
    finally:
        await hooks.close()

    assert await soul.get_frozen_digest(persona_id=PERSONA, domain="") is None
    assert await soul.get_frozen_digest(persona_id=PERSONA, domain="life") is None
    persisted = await soul.store.run(lambda conn: [tuple(row) for row in conn.execute(
        "SELECT * FROM sleep_digests WHERE domain_hash IN ('', 'life') ORDER BY domain_hash",
    )])
    assert persisted == legacy_rows
    assert await soul.get_frozen_digest(
        persona_id=PERSONA, domain=domain, now_ts=result["valid_until"],
    ) is None


@pytest.mark.asyncio
async def test_digest_text_refs_and_statistics_share_the_retained_candidates(rem):
    summaries = {0: "甲" * 190, 1: "乙" * 190, 2: "丙" * 190, 3: "主人不喜欢甜饮料", 4: "丁" * 190}
    retained = [0, 1, 2, 3, 5, 6, 7, 8]
    records = [
        {
            "memory_id": f"m{index}",
            "summary": summaries.get(index, f"短句{index}"),
            "timestamp": BEFORE_MIDNIGHT - 60 + index,
            "importance": 20 - index,
            "warmth": 0 if index == 3 else (0.25 if index in retained else 1),
            "source_refs": [{"message_id": f"src-{index}", "revision": index + 1}],
            "aesthetic_tag": "Paper_Boat" if index in retained else "watercolor",
        }
        for index in range(12)
    ]
    digest = await rem.soul.sleep.compile_memory_digest(
        persona_id=PERSONA, domain=rem.domain, scope_tag="owner_private",
        records=list(reversed(records)), now_ts=BEFORE_MIDNIGHT,
    )

    assert digest is not None
    assert digest["digest_text"] == " | ".join(
        [
            *(v * 89 + "…" + v * 90 for v in ("甲", "乙", "丙")),
            "主人不喜欢甜饮料",
            "短句5",
            "短句6",
            "短句7",
            "短句8",
        ]
    )
    assert len(digest["digest_text"]) <= 600
    assert digest["memory_ids"] == [records[index]["memory_id"] for index in retained]
    assert digest["memory_refs"] == [
        {**records[index]["source_refs"][0], "revision_kind": "memory"}
        for index in retained
    ]
    assert digest["memory_count"] == 8
    assert digest["atmosphere_summary"] == {"valence": 0.219, "label": "reflective"}
    assert digest["aesthetic_tags"] == ["paper boat"]


@pytest.mark.asyncio
async def test_empty_candidates_skip_dream_generation(rem):
    rem.soul._dream_records.return_value = []

    assert await rem.soul.maybe_run_sleep_cycle(
        persona_id=PERSONA, domain=rem.domain, now_ts=BEFORE_MIDNIGHT,
    ) == {"state": "empty"}
    rem.soul._generate_dream.assert_not_called()
    assert await rem.soul.get_frozen_digest(
        persona_id=PERSONA, domain=rem.domain, now_ts=BEFORE_MIDNIGHT,
    ) is None
    assert await rem.soul.store.list_dream_cards(PERSONA, now=BEFORE_MIDNIGHT) == []


@pytest.mark.asyncio
async def test_automatic_dream_uses_only_bounded_same_domain_continuity(rem, tmp_path):
    other_domain = rem.context.companion.journal.authority.domain(rem.event(account="67891"))
    for age, dream_domain, title in [
        (7 * 86400 + 1, rem.domain, "太早的梦"),
        (3 * 86400 + 300, rem.domain, "第三近的梦"),
        (2 * 86400 + 250, rem.domain, "第二近的梦"),
        (1 * 86400 + 200, rem.domain, "最近的同域梦"),
        (1 * 86400 + 150, other_domain, "其他账号的梦"),
        (1 * 86400 + 100, None, "旧域的梦"),
    ]:
        generator = AsyncMock(return_value={**DREAM, "title": title})
        card = await rem.soul.sleep.dream_now(
            persona_id=PERSONA, domain=dream_domain, records=RECORDS,
            dream_generator=generator, now_ts=BEFORE_MIDNIGHT - age,
        )
        assert card is not None

    path = tmp_path / "desk_hub.json"
    items = [
        {
            "kind": "note", "persona_id": PERSONA, "sender": "owner",
            "visibility": "owner_private", "created_at": BEFORE_MIDNIGHT - age,
            "payload": {"title": title}, **scope,
        }
        for age, title, scope in [
            (1, "旧便签", {}),
            (2, "其他账号的便签", {"domain_hash": sleep_memory.scope_domain_hash(other_domain)}),
            (3, "本账号最新便签", {"domain_hash": sleep_memory.scope_domain_hash(rem.domain)}),
            (4, "本账号第二张便签", {"domain_hash": sleep_memory.scope_domain_hash(rem.domain)}),
        ]
    ]
    path.write_text(json.dumps({"items": items}), encoding="utf-8")
    assert desk_mri_api.read_recent_desk_clues(path, now_ts=BEFORE_MIDNIGHT) == ["主人便签：旧便签"]
    assert desk_mri_api.read_recent_desk_clues(
        path, now_ts=BEFORE_MIDNIGHT, domain_hash=sleep_memory.scope_domain_hash(rem.domain),
    ) == ["主人便签：本账号最新便签", "主人便签：本账号第二张便签"]

    result = await rem.soul.maybe_run_sleep_cycle(
        persona_id=PERSONA, domain=rem.domain, now_ts=BEFORE_MIDNIGHT,
    )

    assert result["state"] == "built"
    assert result["dream"]["title"] == DREAM["title"]
    rem.soul._generate_dream.assert_awaited_once()
    (payload,) = rem.soul._generate_dream.await_args.args
    assert payload["previous_titles"] == ("最近的同域梦", "第二近的梦")
    assert payload["desk_clues"] == ("主人便签：本账号最新便签",)



def test_project_life_energy_boundaries_and_invalid_inputs():
    from astrbot.core.companion.soul.mood_physics import project_life_energy

    for energy, expected in [(0, 0.0), (1, 0.01), (35, 0.35), (80, 0.80), (100, 1.0)]:
        assert project_life_energy(energy) == pytest.approx(expected), repr(energy)

    for energy in (True, False, None, float("nan"), float("inf"), -5, 105, "invalid"):
        assert project_life_energy(energy) == pytest.approx(0.65), repr(energy)
        assert project_life_energy(energy, fallback=0.42) == pytest.approx(0.42), repr(energy)


@pytest.mark.asyncio
async def test_private_energy_modifier_clamps_and_expires_to_public_baseline(tmp_path):
    from sqlalchemy import func, select

    from astrbot.core.companion.life import read_life_state, save_life_state
    from astrbot.core.companion.soul.mood_physics import MoodVector, project_owner_mood
    from astrbot.core.db.po import CompanionRevision
    from astrbot.core.db.sqlite import SQLiteDatabase

    database = SQLiteDatabase(str(tmp_path / "life.sqlite3"))
    now = datetime.fromtimestamp(BEFORE_MIDNIGHT, LOCAL_TZ)
    try:
        await database.initialize()
        await save_life_state(database, {"energy": 35})
        baseline = await read_life_state(database, now=now, include_owner_timing=False)
        assert baseline["energy"] == 35
        revision_count = select(func.count()).select_from(CompanionRevision)
        async with database.get_db() as session:
            before = await session.scalar(revision_count)
        assert before == 1

        for energy, expected in [(0.0, 0.20), (1.0, 0.50)]:
            mood = MoodVector(energy=energy, last_owner_msg_ts=BEFORE_MIDNIGHT)
            for elapsed, projected in [(0, expected), (1799, expected), (1800, 0.35), (1801, 0.35)]:
                owner = project_owner_mood(
                    baseline["energy"], mood, now_ts=BEFORE_MIDNIGHT + elapsed,
                )
                assert owner.energy == pytest.approx(projected), (energy, elapsed)

        assert await read_life_state(database, now=now, include_owner_timing=False) == baseline
        async with database.get_db() as session:
            assert await session.scalar(revision_count) == before
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_public_group_judge_isolated_from_private_owner_mood_and_energy(rem, tmp_path):
    from astrbot.core.companion.life import (
        build_group_judge_status,
        read_life_state,
        save_life_state,
    )
    from astrbot.core.companion.soul.living_snapshot import (
        LivingSnapshot,
        OwnerScope,
        render_owner_brief,
    )
    from astrbot.core.companion.soul.mood_physics import MoodVector
    from astrbot.core.db.sqlite import SQLiteDatabase

    database = SQLiteDatabase(str(tmp_path / "life.sqlite3"))
    now = datetime.fromtimestamp(BEFORE_MIDNIGHT, LOCAL_TZ)
    group = rem.event(group=True)
    scope = OwnerScope("phase1", "test-adapter", OWNER, 0)
    try:
        await database.initialize()
        await save_life_state(database, {"energy": 35, "current_activity": "公开基线活动"})
        public_states = []
        group_statuses = []
        owner_views = []
        for energy, fatigue, mode, sentinel in [
            (0.0, 0.9, "sleepy_cozy", "PRIVATE_OWNER_MOOD_A"),
            (1.0, 0.1, "normal", "PRIVATE_OWNER_MOOD_B"),
        ]:
            mood = MoodVector(
                energy=energy, owner_fatigue_est=fatigue, restraint_mode=mode,
                last_owner_msg_ts=BEFORE_MIDNIGHT, last_updated_ts=BEFORE_MIDNIGHT,
            )
            await rem.soul.store.save_mood_state({"persona_id": PERSONA, **mood.to_dict()})
            private_state = await rem.soul.store.get_mood_state(PERSONA)
            assert private_state["restraint_mode"] == mode
            public = await read_life_state(database, now=now, include_owner_timing=False)
            public_states.append(public)
            group_statuses.append(await build_group_judge_status(database, {}, event=group, now=now))
            snapshot = LivingSnapshot(
                scope=scope, generation=0, life_energy=public["energy"],
                private_mood=MoodVector.from_dict(private_state),
            )
            owner_views.append(render_owner_brief(snapshot, now_ts=BEFORE_MIDNIGHT))

        assert public_states[0] == public_states[1]
        assert [state["energy"] for state in public_states] == [35, 35]
        assert group_statuses[0] == group_statuses[1]
        assert "35/100" in group_statuses[0]
        assert "公开基线活动" in group_statuses[0]
        public_output = json.dumps(public_states, ensure_ascii=False) + "\n".join(group_statuses)
        for private_marker in (
            "PRIVATE_OWNER_MOOD_A", "PRIVATE_OWNER_MOOD_B", "精力：20%", "精力：50%", "有一点困倦",
        ):
            assert private_marker not in public_output
        assert "精力：20%" in owner_views[0]
        assert "精力：50%" in owner_views[1]
        assert owner_views[0] != owner_views[1]
    finally:
        await database.engine.dispose()
