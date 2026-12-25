"""Offline autonomous life regression tests."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip(
    "tests.test_companion_plugin_adapter",
    reason="External upstream test harness module not bundled in core snapshot",
)
from tests.test_companion_plugin_adapter import (
    isolated_registration as isolated_registration,
)
from tests.test_companion_proactive_schedule import planner as planner
from tests.test_source_authority import event_factory as event_factory
from tests.test_source_authority import sources as sources

NOW = datetime(2026, 11, 26, 11, tzinfo=ZoneInfo("Asia/Shanghai"))


@pytest.mark.asyncio
async def test_durable_life_across_days(sources):
    from astrbot.core.companion.life import (
        append_life_entry,
        read_life_overview,
        read_life_state,
        save_life_state,
        update_life_interests,
    )

    database = sources[1]
    first = await update_life_interests(database, add="Baking")
    assert first["active_interests"][0]["topic"] == "Baking"
    await save_life_state(
        database, {**first, "location": "Kitchen", "day": "2026-11-24"}
    )
    row = await append_life_entry(
        database,
        {
            "kind": "live_activity",
            "title": "A first loaf",
            "activity_category": "cooking",
        },
    )
    updated = await update_life_interests(
        database, add={"topic": "baking", "progress": "Prepared starter"}
    )
    assert updated["active_interests"][0]["progress"] == "Prepared starter"
    assert len(updated["active_interests"]) == 1
    assert (await read_life_state(database))["location"] == "Kitchen"
    overview = await read_life_overview(database)
    assert overview["entries"] == [row]
    assert overview["counts_by_kind"] == {"live_activity": 1}
    assert (await update_life_interests(database, remove="Baking"))[
        "active_interests"
    ] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,params,service_name,method,receipt,expected_kind",
    [
        (
            "create_art",
            {"prompt": "a pen sketch", "mode": "selfie"},
            "companion_drawing",
            "generate_for_life",
            {"state": "prepared", "path": "life/sketch.png"},
            "create_art",
        ),
        (
            "draft_qzone",
            {"content": "An afternoon drawing", "source_entry_id": "actual"},
            "companion_qzone",
            "draft_for_life",
            {"state": "acknowledged", "draft_id": "draft", "display_id": 3},
            "draft_qzone",
        ),
        (
            "journal",
            {"title": "Notes", "content": "I will try it again", "save_note": True},
            "companion_notes",
            "save_life_note",
            {"note_id": "note"},
            "journal",
        ),
    ],
)
async def test_completed_digital_artifacts(
    sources, action, params, service_name, method, receipt, expected_kind
):
    from astrbot.core.companion.life import append_life_entry, execute_life_action

    database = sources[1]
    await append_life_entry(database, {"entry_id": "actual", "kind": "create_art"})
    call = AsyncMock(return_value=receipt)
    context = SimpleNamespace(
        companion=SimpleNamespace(database=database),
        companion_configuration={"proactive": {}},
        **{service_name: SimpleNamespace(**{method: call})},
    )
    result = await execute_life_action(
        context, {"action": action, "action_params": params}, now=NOW
    )
    assert result["outcome"] == action
    assert result["entry"]["kind"] == expected_kind
    assert result["entry"]["grounding"] == "real_action"
    assert result["entry"]["evidence"] or result["entry"]["artifacts"]
    assert result["state"]["daily_actions_count"] == 1
    call.assert_awaited_once()


@pytest.mark.asyncio
async def test_open_ended_rhythm_does_not_claim_delivery(sources):
    from astrbot.core.companion.life import execute_life_action, list_life_entries

    context = SimpleNamespace(
        companion=SimpleNamespace(database=sources[1]),
        companion_configuration={"proactive": {}},
    )
    moment = await execute_life_action(
        context,
        {
            "action": "live_activity",
            "action_params": {
                "title": "Kneading dough",
                "activity_category": "cooking",
            },
            "life_state": {
                "location": "Kitchen",
                "outfit": "Floury apron",
                "current_activity": "Making sourdough",
                "ongoing_arc": "Try the second rise tomorrow",
                "active_interests": [{"topic": "Bread", "why": "I like the texture"}],
            },
        },
        now=NOW,
    )
    assert moment["entry"]["grounding"] == "personal_rhythm"
    assert moment["state"]["activity_started_at"] == NOW.isoformat()
    await execute_life_action(
        context, {"action": "rest", "thought": "I want a break."}, now=NOW
    )
    moment = await execute_life_action(
        context, {"action": "daily_moment", "life_state": {"mood": "Curious"}}, now=NOW
    )
    assert moment["state"]["ongoing_arc"] == "Try the second rise tomorrow"
    assert moment["state"]["location"] == "Kitchen"
    assert moment["state"]["outfit"] == "Floury apron"
    unavailable = await execute_life_action(
        context, {"action": "create_art", "life_state": {"location": "Mars"}}, now=NOW
    )
    assert unavailable["outcome"] == "unavailable"
    assert unavailable["state"]["location"] == "Kitchen"
    speak = await execute_life_action(
        context,
        {"action": "speak", "thought": "Maybe tell a friend"},
        now=NOW,
        reachout_outcome="dispatched",
    )
    assert speak["entry"]["kind"] == "proactive_reachout"
    assert speak["entry"]["outcome"] == "dispatched"
    assert speak["entry"]["grounding"] == "personal_rhythm"
    assert len(await list_life_entries(sources[1])) == 5


@pytest.mark.asyncio
async def test_proactive_life_runs_during_speech_cooldown_and_loads_persona(
    planner, sources
):
    import json

    from astrbot.core.companion.life import list_life_entries

    planner.context.persona_manager.get_default_persona_v3 = AsyncMock(
        return_value={"prompt": "I am Gemini and curious about unusual recipes."}
    )
    planner.model.return_value = (
        '{"action":"speak","target_type":"friend","target_id":"200"}'
    )
    assert await planner.schedule.run_once(force=True) == "dispatched"
    planner.model.return_value = json.dumps(
        {
            "action": "live_activity",
            "thought": "I made a loaf",
            "life_state": {"location": "Kitchen"},
        }
    )
    assert await planner.schedule.run_once(force=True) == "live_activity"
    request = planner.model.await_args.kwargs
    assert "curious about unusual recipes" in request["system_prompt"]
    payload = json.loads(request["prompt"])
    assert "speak" not in payload["available_life_actions"]
    assert payload["life_entries"][0]["kind"] == "proactive_reachout"
    entries = await list_life_entries(sources[1], kinds="live_activity")
    assert entries[0]["location"] == "Kitchen"


@pytest.mark.asyncio
async def test_life_context_reaches_chat_and_the_memory_tool(sources, event_factory):
    from tests.test_companion_hooks import hooks_for

    from astrbot.core.companion.life import append_life_entry, save_life_state
    from astrbot.core.companion.memory_tools import CompanionMemoryTools
    from astrbot.core.provider.entities import ProviderRequest

    event = event_factory()
    event.set_extra("_trace_persona_id", "cat")
    await sources[0].record(sources[0].freeze(event))
    hooks = hooks_for(sources)
    await save_life_state(sources[1], {"location": "Kitchen"})
    await append_life_entry(sources[1], {"title": "A loaf", "kind": "live_activity"})
    await append_life_entry(
        sources[1], {"thought": "Confidential journal", "kind": "journal"}
    )
    request = ProviderRequest(prompt="What happened today?")
    try:
        await hooks.prepare(event, request)
        part = next(
            part
            for part in request.extra_user_content_parts
            if "Today's moments".lower() in part.text.lower()
        )
        assert "Kitchen" in part.text and "A loaf" in part.text
        assert "Confidential journal" not in part.text
        assert part._no_save
        result = await CompanionMemoryTools(hooks.context).life(event)
        assert result["life_state"]["location"] == "Kitchen"
        assert [row["title"] for row in result["entries"]] == ["A loaf"]
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_qzone_publication_reads_public_life_entries(sources, event_factory):
    from tests.test_companion_hooks import hooks_for

    from astrbot.core.companion.life import append_life_entry
    from astrbot.core.external_qzone.generation import publication_context

    event = event_factory()
    event.set_extra("_trace_persona_id", "cat")
    hooks = hooks_for(sources)
    hooks.context.sources = sources[0]
    await append_life_entry(sources[1], {"title": "A loaf", "kind": "live_activity"})
    await append_life_entry(sources[1], {"thought": "Private note", "kind": "journal"})
    await append_life_entry(
        sources[1],
        {"title": "Unconfirmed upload", "kind": "create_art", "outcome": "failed"},
    )
    try:
        result = await publication_context(hooks.context, event, datetime.now().date())
        assert [item["title"] for item in result["life_entries"]] == ["A loaf"]
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_diary_backfill_supports_lived_day_with_one_unreflected_owner_message(
    sources, event_factory
):
    import json
    from datetime import timedelta

    from tests.test_companion_hooks import hooks_for

    from astrbot.core.companion.life import append_life_entry
    from astrbot.core.provider.entities import ProviderRequest

    yesterday = NOW - timedelta(days=1)
    event = event_factory(
        group="",
        sender="200",
        identity="actual-owner-message",
        body="Good morning",
        timestamp=int(yesterday.timestamp()),
    )
    event.set_extra("_trace_persona_id", "cat")
    await sources[0].record(sources[0].freeze(event))
    hooks = hooks_for(sources)
    authority = hooks.context.companion
    authority.context.companion_configuration = {"identity": {"owner_ids": [200]}}
    await append_life_entry(
        sources[1],
        {
            "title": "Made a loaf",
            "kind": "live_activity",
            "occurred_at": yesterday.isoformat(),
        },
    )
    await hooks.prepare(event, ProviderRequest(prompt="Good morning"))

    async def write(system, prompt):
        assert "life_events" in system
        material = json.loads(prompt)["diary"]
        assert material["life_events"][0]["title"] == "Made a loaf"
        assert [source["message_id"] for source in material["sources"]] == [
            "actual-owner-message"
        ]
        return json.dumps(
            {
                "diary": {
                    "content": "I baked a fragrant loaf.",
                    "source_ids": ["actual-owner-message"],
                }
            }
        )

    try:
        result = await authority.consolidator.write_missing_diary(
            event, now=NOW.timestamp(), lookback_days=1, llm_call=write
        )
        assert result["state"] == "completed"
        assert result["diary"][0]["state"] == "committed"
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_real_draft_store_saves_one_reviewable_life_draft_without_post(
    sources, event_factory, isolated_registration
):
    from tests.test_host_qzone_drafts import draft_host

    from astrbot.core.companion.life import append_life_entry, execute_life_action

    async with draft_host(sources, event_factory) as host:
        source = await append_life_entry(
            sources[1], {"kind": "live_activity", "title": "Freshly baked bread"}
        )
        decision = {
            "action": "draft_qzone",
            "action_params": {
                "content": "I baked bread this afternoon.",
                "source_entry_id": source["entry_id"],
            },
        }
        first = await execute_life_action(host.context, decision)
        assert first["outcome"] == "draft_qzone"
        draft_id = first["entry"]["artifacts"][0]["draft_id"]
        second = await execute_life_action(host.context, decision)
        assert second["entry"]["artifacts"][0]["draft_id"] == draft_id
        stored = await host.drafts.read(host.event, draft_id)
        assert stored["draft"]["state"] == "pending"
        assert stored["draft"]["content"] == "I baked bread this afternoon."
        assert len((await host.drafts.list(host.event))["drafts"]) == 2
        assert host.draft_posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["draw", "selfie"])
async def test_native_drawing_prepares_real_local_pixels_without_a_chat_event(
    sources, event_factory, tmp_path, monkeypatch, mode
):
    from pathlib import Path

    from tests.test_host_drawing_business import drawing_host

    from astrbot.core.companion.life import execute_life_action

    context, event, _, _, requests, _ = await drawing_host(
        sources, event_factory, tmp_path, monkeypatch
    )
    result = await execute_life_action(
        context,
        {
            "action": "create_art",
            "action_params": {"prompt": "Painting in the kitchen", "mode": mode},
            "life_state": {
                "things_to_share": [{"summary": "A painting", "target_hint": "owner"}]
            },
        },
    )
    assert result["outcome"] == "create_art"
    assert result["entry"]["target_hint"] == "owner"
    assert Path(result["entry"]["artifacts"][0]["path"]).is_file()
    assert len(requests) == 1 and requests[0].method == "POST"
    assert b"Painting in the kitchen" in requests[0].content
    if mode == "selfie":
        assert b"Exact configured appearance" in requests[0].content
    event.bot.send_group_msg.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_search_projects_public_protocol_results(sources):
    import json

    import httpx

    from astrbot.core.companion.life import execute_life_action
    from astrbot.core.external_search import HostSearch

    def reply(request):
        call = json.loads(request.content)["params"]
        assert call["name"] == "search" and call["arguments"]["query"] == "loaf"
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [{"type": "text", "text": "Search finished"}],
                    "structuredContent": {
                        "web": {
                            "results": [
                                {
                                    "title": "Loaves",
                                    "description": "A useful article",
                                    "url": "https://example.org/loaf?token=private",
                                },
                            ]
                        }
                    },
                },
            },
        )

    context = SimpleNamespace(
        companion=SimpleNamespace(database=sources[1]),
        sources=sources[0],
        companion_configuration={"search": {}},
    )
    search = HostSearch(context, transport=httpx.MockTransport(reply))
    search.initialize()
    try:
        result = await execute_life_action(
            context, {"action": "explore_web", "action_params": {"query": "loaf"}}
        )
        assert result["entry"]["evidence"] == [
            {
                "title": "Loaves",
                "snippet": "A useful article",
                "url": "https://example.org/loaf",
            }
        ]
    finally:
        await search.close()


@pytest.mark.asyncio
async def test_action_limit_serializes_concurrent_wakes_and_resets_the_next_day(
    sources,
):
    import asyncio
    from datetime import timedelta

    from astrbot.core.companion.life import execute_life_action

    search = AsyncMock(
        return_value=[{"title": "A loaf", "url": "https://example.org/loaf"}]
    )
    context = SimpleNamespace(
        companion=SimpleNamespace(database=sources[1]),
        companion_configuration={"proactive": {"life_daily_action_limit": 1}},
        companion_search=SimpleNamespace(search_for_life=search),
    )
    decision = {"action": "explore_web", "action_params": {"query": "loaf"}}
    first, second = await asyncio.gather(
        execute_life_action(context, decision, now=NOW),
        execute_life_action(context, decision, now=NOW),
    )
    assert {first["outcome"], second["outcome"]} == {"explore_web", "rest"}
    assert search.await_count == 1
    next_day = await execute_life_action(context, decision, now=NOW + timedelta(days=1))
    assert next_day["outcome"] == "explore_web"
    assert next_day["state"]["daily_actions_count"] == 1


@pytest.mark.asyncio
async def test_native_pixiv_enforces_general_audience_and_preserves_public_metadata(
    sources, event_factory
):
    import httpx
    from tests.test_host_pixiv_service import pixiv_host

    from astrbot.core.companion.life import execute_life_action

    service, context, _, _, _ = await pixiv_host(sources, event_factory)
    await service.client.aclose()

    def reply(request):
        assert request.url.host == "api.lolicon.app"
        assert request.url.params["tag"] == "cloud"
        assert request.url.params["r18"] == "0"
        common = {"uid": 42, "author": "Artist", "p": 0, "urls": {}}
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        **common,
                        "pid": 123,
                        "title": "Clouds",
                        "r18": False,
                        "tags": ["cloud"],
                    },
                    {
                        **common,
                        "pid": 456,
                        "title": "Other material",
                        "r18": True,
                        "tags": ["cloud"],
                    },
                ]
            },
        )

    service.client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    try:
        result = await execute_life_action(
            context, {"action": "explore_pixiv", "action_params": {"tag": "cloud"}}
        )
        assert result["outcome"] == "image_unavailable"
        assert result["entry"]["evidence"] == [
            {
                "pid": "123",
                "title": "Clouds",
                "author": "Artist",
                "tags": ["cloud"],
                "url": "https://www.pixiv.net/artworks/123",
                "image_page": 1,
                "visual_state": "unavailable",
            }
        ]
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_chat_sync_scoped_shares_midnight_carryover_and_search(
    sources, event_factory
):
    from datetime import timedelta

    from astrbot.core.companion.life import (
        append_life_entry,
        build_chat_life_context,
        life_state_context,
        read_public_life_cue,
        save_life_state,
        search_life_entries,
        sync_life_from_chat,
    )

    db = sources[1]
    config = {
        "identity": {"enabled": True, "owner_ids": ["100"]},
        "proactive": {"life_enabled": True, "life_inject_into_chat": True},
    }
    await save_life_state(
        db,
        {
            "location": "厨房",
            "current_activity": "烤焦糖布丁",
            "mood": "开心",
            "things_to_share": [
                {
                    "summary": "给你留了一碗布丁",
                    "source_entry_id": "e-owner",
                    "target_hint": "owner",
                },
                {"summary": "今天云朵像棉花糖", "source_entry_id": "e-pub"},
                {
                    "summary": "主人专属星空画",
                    "source_entry_id": "e-yest",
                    "target_hint": "owner",
                },
            ],
        },
    )
    yesterday = NOW - timedelta(days=1)
    await append_life_entry(
        db,
        {
            "entry_id": "e-yest",
            "day": yesterday.date().isoformat(),
            "occurred_at": yesterday.isoformat(),
            "kind": "create_art",
            "grounding": "real_action",
            "outcome": "completed",
            "title": "画了一张星空下的橘猫",
            "thought": "星空和焦糖布丁都很治愈",
            "artifacts": [{"path": "private.media", "sha256": "a" * 64}],
        },
    )

    owner_evt = event_factory(sender="100", group=None)
    group_evt = event_factory(sender="200", group="900")
    owner_ctx = await build_chat_life_context(db, config, now=NOW, event=owner_evt)
    group_ctx = await build_chat_life_context(db, config, now=NOW, event=group_evt)
    assert "昨天：画了一张星空下的橘猫" in owner_ctx
    assert "有画作" in owner_ctx and "e-yest" in owner_ctx
    assert "e-yest" not in group_ctx
    assert "private.media" not in owner_ctx
    assert "想和主人分享：" in owner_ctx
    assert "[e-owner] 给你留了一碗布丁" in owner_ctx
    assert "[e-pub] 今天云朵像棉花糖" in owner_ctx
    assert "给你留了一碗布丁" not in group_ctx
    assert "最近想分享的小事：" in group_ctx
    assert "[e-pub] 今天云朵像棉花糖" in group_ctx

    cue = await read_public_life_cue(db, config)
    assert cue == "在厨房，正在烤焦糖布丁，心情开心"

    hits = await search_life_entries(
        db, "你之前画的那张星空怎么样了", owner_private=True
    )
    assert hits and hits[0]["entry_id"] == "e-yest"
    assert hits[0]["has_artwork"] is True and "artifacts" not in hits[0]
    assert not await search_life_entries(db, "星空")

    synced_group = await sync_life_from_chat(
        db,
        config,
        life_update={"location": "客厅", "energy": 0},
        is_owner_private=False,
        now=NOW,
    )
    assert synced_group["location"] == "客厅"
    assert synced_group["energy"] == 0
    assert not synced_group["last_owner_chat_at"]

    synced_owner = await sync_life_from_chat(
        db,
        config,
        life_update={
            "current_activity": "窝着听歌",
            "add_interest": "手冲咖啡",
            "shared_entry_ids": ["e-owner"],
        },
        is_owner_private=True,
        now=NOW,
    )
    assert synced_owner["last_owner_chat_at"]
    assert any(
        item["source_entry_id"] == "e-owner" and item["shared"]
        for item in synced_owner["things_to_share"]
    )
    assert any(item["topic"] == "手冲咖啡" for item in synced_owner["active_interests"])
    projected = life_state_context(synced_owner)
    assert "last_chat_at" not in projected
    assert "last_owner_chat_at" not in projected


@pytest.mark.asyncio
async def test_owner_private_context_extracts_dossier_and_respects_isolation(
    sources,
    monkeypatch,
):
    import json
    from datetime import timedelta

    from astrbot.core.companion.life import (
        build_life_wake_context,
        sync_life_from_chat,
    )
    from astrbot.core.db.po import CompanionHead, CompanionRevision, SourceHead

    db = sources[1]
    owner_domain = '["aiocqhttp","instance","999","Gemini","FriendMessage","100"]'
    owner_scope = '["aiocqhttp","instance","999","FriendMessage","100"]'
    yesterday = (NOW - timedelta(days=1)).date().isoformat()
    stamp = NOW.timestamp()
    valid_ref = json.dumps([{"message_id": "m-src-1", "revision": "rev-1"}])
    rows = [
        ("reflection", "r1", valid_ref, {"text": "刚才聊完心情特别轻松"}),
        (
            "diary",
            "d1",
            valid_ref,
            {"day": yesterday, "content": "昨天一起听了雨声并画了画。"},
        ),
        (
            "memory",
            "m1",
            "[]",
            {
                "memory_type": "commitment",
                "continuity_status": "open",
                "content": "记得提醒主人早点睡觉",
                "_derivation": {
                    "native": [{"message_id": "m-src-1", "revision": "rev-1"}]
                },
            },
        ),
        (
            "memory",
            "m2",
            valid_ref,
            {
                "memory_type": "open_task",
                "continuity_status": "open",
                "sensitivity": "restricted",
                "content": "绝不能出现的受限内容",
            },
        ),
        (
            "companion_dossier",
            "dos1",
            valid_ref,
            {
                "content": (
                    "## 他是谁\n主人\n\n"
                    "## 最近的状态\n- 2026-11-26：熬夜调试项目\n\n"
                    "## 进行中的事\n- 完善自主生活系统"
                )
            },
        ),
    ]
    rows += [
        (
            "reflection",
            f"older-{index}",
            valid_ref,
            {"text": f"older reflection {index}"},
        )
        for index in range(40)
    ]
    rows.append(("accepted_input", "unused", valid_ref, {"text": "unused"}))
    async with db.get_db() as session:
        session.add(
            SourceHead(
                scope=owner_scope,
                source_id="m-src-1",
                revision="rev-1",
                allowed=True,
                conflicted=False,
            )
        )
        for kind, entry_id, srefs, payload in rows:
            session.add(
                CompanionHead(
                    domain=owner_domain,
                    kind=kind,
                    entry_id=entry_id,
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=owner_domain,
                    kind=kind,
                    entry_id=entry_id,
                    revision=1,
                    payload=json.dumps(payload, ensure_ascii=False),
                    source_refs=srefs,
                    created_at=stamp - int(entry_id.startswith("older-")),
                )
            )
        await session.commit()

    await sync_life_from_chat(
        db,
        {"proactive": {"life_enabled": True}},
        life_update={"mood": "安稳"},
        is_owner_private=True,
        now=NOW - timedelta(minutes=15),
    )

    async def _find_owner_domains():
        return [owner_domain]

    context = SimpleNamespace(
        companion=SimpleNamespace(
            database=db,
            journal=SimpleNamespace(find_owner_diary_domains=_find_owner_domains),
        ),
        companion_configuration={"proactive": {"life_enabled": True}},
    )
    from astrbot.core.companion import diary

    validate_source = AsyncMock(wraps=diary._sources_valid)
    monkeypatch.setattr(diary, "_sources_valid", validate_source)
    wake = await build_life_wake_context(context, now=NOW)
    assert validate_source.await_count == 7
    private_ctx = wake["owner_private_context"]
    assert len(private_ctx["recent_chat_reflections"]) == 4
    assert private_ctx["recent_chat_reflections"][0]["text"] == "刚才聊完心情特别轻松"
    assert "听了雨声" in private_ctx["yesterday_diary_excerpt"]
    assert [item["content"] for item in private_ctx["open_followups"]] == [
        "记得提醒主人早点睡觉"
    ]
    assert "熬夜调试项目" in private_ctx["owner_highlights"]["dossier"]
    assert "完善自主生活系统" in private_ctx["owner_highlights"]["dossier"]
    assert private_ctx["recent_owner_chat_ago"] == "0小时15分钟前"

    # Unconfigured owner domains must yield no owner_private_context.
    async def _no_domains():
        return []

    isolated_ctx = SimpleNamespace(
        companion=SimpleNamespace(
            database=db,
            journal=SimpleNamespace(find_owner_diary_domains=_no_domains),
        ),
        companion_configuration={"proactive": {"life_enabled": True}},
    )
    wake_isolated = await build_life_wake_context(isolated_ctx, now=NOW)
    assert "owner_private_context" not in wake_isolated

    # Revoking the underlying platform source must hide derived records immediately.
    async with db.get_db() as session:
        src = await session.get(SourceHead, (owner_scope, "m-src-1"))
        src.allowed = False
        await session.commit()
    wake_revoked = await build_life_wake_context(context, now=NOW)
    revoked_ctx = wake_revoked.get("owner_private_context", {})
    assert "recent_chat_reflections" not in revoked_ctx
    assert "open_followups" not in revoked_ctx
    assert "owner_highlights" not in revoked_ctx


@pytest.mark.asyncio
async def test_chat_sync_clears_stale_scene_note_and_exposes_pending_owner_intentions(
    sources,
):
    import json

    from astrbot.core.companion.life import (
        build_life_wake_context,
        save_life_state,
        sync_life_from_chat,
    )
    from astrbot.core.db.po import (
        CompanionHead,
        CompanionRevision,
        SourceHead,
        SourceRevision,
    )

    db = sources[1]
    config = {"proactive": {"life_enabled": True}}
    await save_life_state(
        db,
        {
            "location": "客厅餐桌旁",
            "current_activity": "喝温水醒神",
            "scene_note": "早上八点四十坐在桌边喝温水",
        },
    )
    synced = await sync_life_from_chat(
        db,
        config,
        life_update={
            "location": "厨房",
            "current_activity": "给主人煎饺子",
            "outfit": "日常短装外系浅色围裙",
        },
        is_owner_private=True,
        now=NOW,
    )
    assert synced["location"] == "厨房"
    assert synced["scene_note"] == ""
    assert synced["outfit"] == "日常短装外系浅色围裙"

    owner_scope = '["aiocqhttp","default","bot","FriendMessage","100"]'
    owner_domain = '["aiocqhttp","default","bot","Gemini","FriendMessage","100"]'
    async with db.get_db() as session:
        session.add(
            SourceHead(
                scope=owner_scope,
                source_id="m-intent-1",
                revision="rev-i1",
                allowed=True,
                conflicted=False,
            )
        )
        session.add(
            SourceRevision(
                scope=owner_scope,
                source_id="m-intent-1",
                revision="rev-i1",
                content=json.dumps({"text": "好了叫主人"}),
                assets="[]",
            )
        )
        session.add(
            CompanionHead(
                domain=owner_domain,
                kind="intention",
                entry_id="intent_dumpling",
                revision=1,
                allowed=True,
            )
        )
        session.add(
            CompanionRevision(
                domain=owner_domain,
                kind="intention",
                entry_id="intent_dumpling",
                revision=1,
                payload=json.dumps(
                    {
                        "key": "dumpling",
                        "state": "pending",
                        "reason": "煎饺出锅后叫主人吃早饭",
                        "due_at": NOW.timestamp() + 900,
                    },
                    ensure_ascii=False,
                ),
                source_refs=json.dumps(
                    [{"message_id": "m-intent-1", "revision": "rev-i1"}]
                ),
                created_at=NOW.timestamp(),
            )
        )
        await session.commit()

    async def _find_domains():
        return [owner_domain]

    context = SimpleNamespace(
        companion=SimpleNamespace(
            database=db,
            journal=SimpleNamespace(find_owner_diary_domains=_find_domains),
        ),
        companion_configuration=config,
    )
    wake = await build_life_wake_context(context, now=NOW)
    pending = wake["owner_private_context"]["pending_intentions"]
    assert len(pending) == 1
    assert "煎饺出锅后叫主人吃早饭" in pending[0]["reason"]
    assert pending[0]["due_at"]


@pytest.mark.asyncio
async def test_chat_life_context_keeps_create_art_activity_and_reachout_receipt(
    sources,
):
    from datetime import timedelta

    from astrbot.core.companion.life import (
        append_life_entry,
        build_chat_life_context,
        life_entry_context,
        list_life_entries,
        record_life_reachout,
    )

    database = sources[1]
    art = await append_life_entry(
        database,
        {
            "entry_id": "art-entry-1",
            "occurred_at": NOW.isoformat(),
            "kind": "create_art",
            "title": "完成了一张画",
            "activity": "尝试画一张Q版贴纸风格的猫娘小图",
            "grounding": "real_action",
            "outcome": "completed",
        },
    )
    later = await append_life_entry(
        database,
        {
            "entry_id": "later-entry-2",
            "occurred_at": (NOW + timedelta(minutes=15)).isoformat(),
            "kind": "live_activity",
            "title": "在厨房准备午饭",
            "outcome": "completed",
        },
    )
    updated = await record_life_reachout(database, art["entry_id"], "target_cooldown")
    assert updated is not None and updated["reachout_outcome"] == "target_cooldown"
    assert life_entry_context(updated)["reachout_outcome"] == "target_cooldown"
    # Recording reachout_outcome must keep the entry's original chronological order.
    entries = await list_life_entries(database, limit=5)
    assert [item["entry_id"] for item in entries] == [
        later["entry_id"],
        art["entry_id"],
    ]
    assert entries[1]["reachout_outcome"] == "target_cooldown"

    chat_ctx = await build_chat_life_context(
        database, {"proactive": {"life_enabled": True}}, now=NOW
    )
    assert "完成了一张画（尝试画一张Q版贴纸风格的猫娘小图）" in chat_ctx


@pytest.mark.asyncio
async def test_life_planner_keeps_unpublished_artwork_outside_recent_activity(sources):
    import json
    from datetime import timedelta

    from astrbot.core.companion.life import (
        append_life_entry,
        build_life_wake_context,
        save_life_state,
    )
    from astrbot.core.db.po import CompanionHead, CompanionRevision, ExternalActionJob

    database = sources[1]
    digest = "f" * 64
    candidate_ids = (
        "still-public",
        "private-art",
        "targeted-art",
        "sent-art",
        "unknown-art",
        "reviewed-art",
    )
    for offset, name in enumerate(candidate_ids):
        await append_life_entry(
            database,
            {
                "entry_id": name,
                "occurred_at": (NOW - timedelta(hours=2, minutes=offset)).isoformat(),
                "kind": "create_art",
                "title": name,
                "thought": "Private thought about the piece.",
                "target_hint": "owner" if name == "private-art" else "",
                "artifacts": [{"path": f"C:/private/{digest}.media", "sha256": digest}],
            },
        )
    await save_life_state(
        database,
        {
            "things_to_share": [
                {
                    "summary": "Owner only",
                    "target_hint": "owner",
                    "source_entry_id": "targeted-art",
                }
            ]
        },
    )
    for minutes in range(10):
        await append_life_entry(
            database,
            {
                "kind": "live_activity",
                "activity": f"Daily activity {minutes}",
                "occurred_at": (NOW - timedelta(minutes=minutes)).isoformat(),
            },
        )
    async with database.get_db() as session, session.begin():
        for identity, outcome in (
            ("sent-art", "acknowledged"),
            ("unknown-art", "unknown"),
        ):
            session.add(
                ExternalActionJob(
                    job_id=identity,
                    account="account",
                    namespace="qzone",
                    domain="domain",
                    fingerprint=identity,
                    source_refs="[]",
                    request=json.dumps(
                        {
                            "operation": "publish",
                            "parent_intent": f"qzone-life:{identity}",
                        }
                    ),
                    claim_token=identity,
                    state=outcome,
                    created_at=NOW.timestamp(),
                    updated_at=NOW.timestamp(),
                )
            )
        # Existing drafts may have been created before direct publishing was enabled.
        # Their original confirmed parent action must also hide the artwork.
        draft_key = {
            "domain": "review-window",
            "kind": "qzone_draft",
            "entry_id": "old-draft",
        }
        session.add(CompanionHead(**draft_key, revision=1))
        session.add(
            CompanionRevision(
                **draft_key,
                revision=1,
                source_refs="[]",
                payload=json.dumps(
                    {
                        "life_source_entry_id": "reviewed-art",
                        "publication_job_id": "reviewed-effect",
                    }
                ),
                created_at=NOW.timestamp(),
            )
        )
        session.add(
            ExternalActionJob(
                job_id="reviewed-effect",
                account="account",
                namespace="qzone_draft_publish",
                domain="review-window",
                fingerprint="reviewed-effect",
                source_refs="[]",
                request=json.dumps(
                    {"draft_domain": "review-window", "draft_id": "old-draft"}
                ),
                claim_token="reviewed-effect",
                state="acknowledged",
                created_at=NOW.timestamp(),
                updated_at=NOW.timestamp(),
            )
        )
    context = SimpleNamespace(
        companion=SimpleNamespace(database=database),
        companion_configuration={
            "proactive": {},
            "qzone": {"life_publish": {"enabled": True, "mode": "publish"}},
        },
        companion_qzone=SimpleNamespace(publish_for_life=AsyncMock()),
    )
    wake = await build_life_wake_context(context, now=NOW)
    assert "publish_qzone" in wake["available_life_actions"]
    assert len(wake["life_entries"]) == 8
    assert all(row["kind"] == "live_activity" for row in wake["life_entries"])
    (candidate,) = wake["qzone_artwork_candidates"]
    assert candidate["entry_id"] == "still-public"
    assert candidate["title"] == "still-public"
    assert set(candidate) == {"entry_id", "title", "occurred_at"}
    context.companion_qzone.publish_for_life.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_keeps_complete_current_outfit_despite_long_scene(sources):
    from astrbot.core.companion.life import load_chat_life_inputs, save_life_state

    db = sources[1]
    outfit = "蓝色棉布衬衫搭深灰长裤，脚穿白色短袜和棕色室内拖鞋。"
    stored = await save_life_state(
        db,
        {
            "location": "书房",
            "current_activity": "整理桌上的手稿",
            "scene_note": "在窗边将不同日期的手稿轻轻归拢，再把封面摆正。" * 14,
            "outfit": outfit,
        },
    )
    prompt, snapshot = await load_chat_life_inputs(
        db, {"proactive": {"life_enabled": True}}, now=NOW
    )
    assert "当前装扮：" + outfit in prompt
    assert "整理桌上的手稿" in prompt
    assert len(prompt) <= 1100
    assert snapshot == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("writer", ["chat", "planner"])
async def test_life_merges_outfit_without_a_contradictory_scene(
    sources, concurrent, writer
):
    from astrbot.core.companion.life import (
        execute_life_action,
        save_life_state,
        sync_life_from_chat,
    )

    db = sources[1]
    config = {"proactive": {"life_enabled": True}}
    baseline = await save_life_state(
        db,
        {
            "current_activity": "坐在书房阅读",
            "scene_note": "在围裙口袋里找铅笔。"
            if not concurrent
            else "坐在窗边翻看手稿。",
            "outfit": "黄色围裙",
        },
    )
    if concurrent:
        # A newer turn changes the outfit while leaving the same backdrop.
        await save_life_state(db, {**baseline, "outfit": "蓝色衬衫"})
        update = {
            "outfit": "红色外套",
            "scene_note": "暖和的红色外套搭着肩头。",
            "mood": "放松",
        }
    else:
        update = {"outfit": "蓝色衬衫", "mood": "放松"}
    if writer == "chat":
        state = await sync_life_from_chat(
            db, config, life_update=update, planned_state=baseline, now=NOW
        )
    else:
        context = SimpleNamespace(
            companion=SimpleNamespace(database=db),
            companion_configuration=config,
        )
        result = await execute_life_action(
            context,
            {"action": "live_activity", "life_state": update},
            planned_state=baseline,
            now=NOW,
        )
        assert result["outcome"] == "live_activity"
        state = result["state"]
    assert state["outfit"] == "蓝色衬衫"
    assert state["current_activity"] == "坐在书房阅读"
    assert state["mood"] == "放松"
    assert state["scene_note"] == (baseline["scene_note"] if concurrent else "")


@pytest.mark.asyncio
async def test_owner_private_outfit_syncs_into_proactive_life_and_group_window(
    sources, event_factory
):
    from datetime import timedelta

    from astrbot.core.companion.life import (
        _read_life_state,
        execute_life_action,
        load_chat_life_inputs,
        load_life_wake_inputs,
        save_life_state,
        sync_life_from_chat,
    )

    db = sources[1]
    config = {
        "identity": {"enabled": True, "owner_ids": ["100"]},
        "proactive": {"life_enabled": True, "life_inject_into_chat": True},
    }
    t0 = NOW - timedelta(hours=4)
    t1 = NOW - timedelta(hours=3)
    t2 = NOW - timedelta(hours=2)
    t3 = NOW - timedelta(hours=1)
    t4 = NOW
    await save_life_state(
        db,
        {
            "location": "家里卧室",
            "current_activity": "赖床",
            "outfit": "旧睡衣",
            "scene_note": "昨晚窝在被窝里",
        },
    )
    # Rewind autonomous stamps to t0 so later window updates are strictly newer.
    async with db.get_db() as session:
        from astrbot.core.companion.life import _STATE_KEY, _load, _write

        head, payload = await _load(session, _STATE_KEY)
        payload["autonomous_fields"] = {
            k: t0.timestamp() for k in payload.get("autonomous_fields", {})
        }
        _write(session, _STATE_KEY, head, payload, t0.timestamp())
        await session.commit()

    group_evt = event_factory(sender="200", group="900")
    owner_evt = event_factory(sender="100", group=None)
    group_evt.set_extra("_trace_persona_id", "Gemini")
    owner_evt.set_extra("_trace_persona_id", "Gemini")
    # Older group overlay must not clobber a newer owner-private outfit.
    await sync_life_from_chat(
        db,
        config,
        life_update={"outfit": "旧群聊穿搭", "location": "旧位置"},
        is_owner_private=False,
        event=group_evt,
        now=t1,
    )
    await sync_life_from_chat(
        db,
        config,
        life_update={
            "outfit": "淡紫色吊带睡裙、厚毛绒开衫、毛绒拖鞋",
            "scene_note": "私聊专属场景不进群",
        },
        is_owner_private=True,
        event=owner_evt,
        now=t2,
    )
    prompt, group_snapshot = await load_chat_life_inputs(
        db, config, now=t3, event=group_evt
    )
    assert "淡紫色吊带睡裙、厚毛绒开衫、毛绒拖鞋" in prompt
    assert "旧群聊穿搭" not in prompt
    assert "私聊专属场景不进群" not in prompt
    assert group_snapshot["outfit"] == "淡紫色吊带睡裙、厚毛绒开衫、毛绒拖鞋"

    # Group chat sync using planned_state must not hit a false outfit conflict.
    synced_group = await sync_life_from_chat(
        db,
        config,
        life_update={"location": "家里客厅", "current_activity": "在群里聊天"},
        is_owner_private=False,
        planned_state=group_snapshot,
        event=group_evt,
        now=t3,
    )
    assert synced_group["outfit"] == "淡紫色吊带睡裙、厚毛绒开衫、毛绒拖鞋"
    assert synced_group["location"] == "家里客厅"
    assert synced_group["current_activity"] == "在群里聊天"

    # Proactive wake sees the live outfit and persists it alongside the new scene.
    context = SimpleNamespace(
        companion=SimpleNamespace(database=db),
        companion_configuration=config,
    )
    planner_ctx, planned_state = await load_life_wake_inputs(context, now=t4)
    assert planner_ctx["life_state"]["outfit"] == "淡紫色吊带睡裙、厚毛绒开衫、毛绒拖鞋"
    assert planned_state["outfit"] == "淡紫色吊带睡裙、厚毛绒开衫、毛绒拖鞋"
    result = await execute_life_action(
        context,
        {
            "action": "live_activity",
            "life_state": {
                "location": "家里客厅",
                "current_activity": "在客厅沙发上画画",
                "scene_note": "猫猫裹着厚毛绒开衫窝在客厅沙发上画画",
            },
        },
        planned_state=planned_state,
        now=t4,
    )
    assert result["state"]["outfit"] == "淡紫色吊带睡裙、厚毛绒开衫、毛绒拖鞋"
    assert result["state"]["location"] == "家里客厅"
    assert "私聊专属场景不进群" not in result["state"]["scene_note"]
    async with db.get_db() as session:
        shared = await _read_life_state(session, shared_only=True, now=t4)
    assert shared["outfit"] == "淡紫色吊带睡裙、厚毛绒开衫、毛绒拖鞋"
    assert shared["location"] == "家里客厅"
    assert "私聊专属场景不进群" not in shared["scene_note"]
