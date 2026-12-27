"""Deterministic contracts for the NextGen 2.0 living desk and MRI."""

import asyncio
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from starlette.requests import Request

from astrbot.api.web import PluginRequest, bind_request_context
from astrbot.core import companion_hooks
from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.soul import mood_physics, service, store
from astrbot.core.companion.soul.mood_physics import (
    MoodPhysicsEngine,
    MoodVector,
    describe_cat_posture,
    get_sky_phase,
)
from astrbot.core.platform import MessageType
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

PERSONA = "living-cat"
OWNER = "12345"
OWNER_DOMAIN = json.dumps([
    "aiocqhttp", "qq-main", "88888", PERSONA,
    MessageType.FRIEND_MESSAGE.value, OWNER,
], separators=(",", ":"))
NOW = datetime(2030, 1, 15, 14, tzinfo=timezone.utc).timestamp()
NOTE = {"title": "桌边便签", "text": "给你留了一杯茶"}
DREAM = {"title": "纸船的梦", "narrative": "纸船漂过了月光"}
SKY_PHASES = (
    (range(0, 5), "midnight", "深夜"),
    (range(5, 7), "dawn", "黎明"),
    (range(7, 12), "morning", "上午"),
    (range(12, 17), "afternoon", "午后"),
    (range(17, 19), "dusk", "黄昏"),
    (range(19, 24), "night", "夜晚"),
)
VIEWS = (
    Path(__file__).resolve().parents[1]
    / "data/plugins/astrbot_plugin_cat_companion/views/companion"
)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    class UtcClock(datetime):
        @classmethod
        def fromtimestamp(cls, timestamp, tz=None):
            return super().fromtimestamp(timestamp, tz or timezone.utc)

    monkeypatch.setattr(mood_physics, "datetime", UtcClock)
    clock = SimpleNamespace(time=lambda: NOW)
    for module in (store, service, desk_mri_api):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(
        desk_mri_api,
        "_clock",
        lambda: {"tod": "day", "local_time": "14:00", "timezone": "UTC", "timestamp": NOW},
    )


@pytest.fixture
def soul(tmp_path):
    state_store = store.SoulStateStore(tmp_path / "soul.sqlite3")
    try:
        yield service.SoulService(store=state_store)
    finally:
        state_store.close()


def at_hour(hour):
    return datetime(2030, 1, 15, hour, tzinfo=timezone.utc).timestamp()


async def save_mood(soul, *, persona=PERSONA, at=NOW, last_message=0, **axes):
    vector = MoodVector(last_updated_ts=at, last_owner_msg_ts=last_message, **axes)
    return await soul.store.save_mood_state({"persona_id": persona, **vector.to_dict()})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "deltas"),
    [
        ("来贴贴", {"warmth": 0.035, "pout_level": -0.025}),
        ("今天很低落", {"energy": -0.08, "owner_fatigue_est": 0.18, "warmth": 0.025}),
        ("逗逗你", {"curiosity": 0.025, "energy": 0.025, "pout_level": 0.015}),
    ],
)
async def test_chinese_mood_cues(soul, text, deltas):
    engine = MoodPhysicsEngine(soul.store)
    await save_mood(soul, pout_level=0.2)
    await save_mood(soul, persona="control", pout_level=0.2)
    neutral = await engine.on_owner_message(
        persona_id="control", message_text="你好", now_ts=NOW
    )
    observed = await engine.on_owner_message(
        persona_id=PERSONA, message_text=text, now_ts=NOW
    )
    for axis in ("warmth", "energy", "curiosity", "pout_level", "owner_fatigue_est"):
        assert observed[axis] - neutral[axis] == pytest.approx(deltas.get(axis, 0))


@pytest.mark.asyncio
@pytest.mark.parametrize("hour", [0, 1, 2, 3, 4, 5])
async def test_midnight_fatigue(soul, hour):
    mood = await soul.mood.on_owner_message(
        persona_id=PERSONA, message_text="你好", now_ts=at_hour(hour)
    )
    daytime = await soul.mood.on_owner_message(
        persona_id="control", message_text="你好", now_ts=NOW
    )
    assert mood["owner_fatigue_est"] - daytime["owner_fatigue_est"] == pytest.approx(
        0.04 if hour < 5 else 0
    )
    assert mood["warmth"] - daytime["warmth"] == pytest.approx(
        0.015 if hour < 5 else 0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", [6 * 3600 - 1, 6 * 3600, 8 * 3600])
async def test_reunion_bonus_starts_at_six_hours(soul, gap):
    await save_mood(soul, last_message=NOW - gap)
    await save_mood(soul, persona="control")
    reunited = await soul.mood.on_owner_message(
        persona_id=PERSONA, message_text="你好", now_ts=NOW
    )
    neutral = await soul.mood.on_owner_message(
        persona_id="control", message_text="你好", now_ts=NOW
    )
    factor = 1.0 - math.exp(-max(0.0, gap / 3600 - 6) / 12)
    assert reunited["warmth"] - neutral["warmth"] == pytest.approx(0.025 * factor)
    assert reunited["curiosity"] - neutral["curiosity"] == pytest.approx(0.02 * factor)
    assert reunited["last_owner_msg_ts"] == NOW


@pytest.mark.parametrize(("hours", "phase", "label"), SKY_PHASES)
def test_sky_phase(hours, phase, label):
    for hour in hours:
        assert get_sky_phase(at_hour(hour)) == {
            "phase": phase,
            "label": label,
            "hour": hour,
        }


@pytest.mark.parametrize(
    ("axes", "posture_id"),
    [
        ({"energy": 0.2}, "curled_up"),
        ({"energy": 0.4, "owner_fatigue_est": 0.5}, "keeping_company"),
        ({"energy": 0.4, "pout_level": 0.35}, "pouting"),
        ({"energy": 0.7, "curiosity": 0.7}, "playful"),
        ({"energy": 0.4, "warmth": 0.7}, "snuggling"),
        ({"energy": 0.4, "warmth": 0.6}, "resting"),
    ],
)
def test_cat_posture_structure(axes, posture_id):
    posture = describe_cat_posture(axes, NOW)
    assert posture == describe_cat_posture(MoodVector(**axes), NOW)
    assert posture["posture_id"] == posture_id
    assert posture["sky_phase"] == {"phase": "afternoon", "label": "午后", "hour": 14}
    for field in ("label", "ears", "tail", "mood_line"):
        assert isinstance(posture[field], str) and posture[field].strip()


@pytest.mark.asyncio
async def test_save_mood_creates_history_and_retains_latest_48(soul):
    first = await save_mood(soul, at=NOW, warmth=0)
    (snapshot,) = await soul.store.get_mood_history(PERSONA)
    assert {field: snapshot[field] for field in first} == first
    assert snapshot["scope_tag"] == "owner_private"

    await save_mood(soul, persona="other-cat", at=NOW, warmth=0.9)
    # Interleave timestamps so ordering and eviction cannot rely on insertion order.
    for offset in [*range(2, 54, 2), *range(1, 54, 2)]:
        await save_mood(soul, at=NOW + offset, warmth=offset / 100)

    history = await soul.store.get_mood_history(PERSONA, limit=100)
    assert [row["last_updated_ts"] for row in history] == [NOW + i for i in range(6, 54)]
    assert [row["warmth"] for row in history] == pytest.approx(
        [i / 100 for i in range(6, 54)]
    )
    assert await soul.store.get_mood_history(PERSONA, limit=3) == history[-3:]
    # The reader caps its output too. Check the table to prove physical eviction.
    counts = await soul.store.run(
        lambda conn: dict(
            conn.execute("SELECT persona_id, count(*) FROM mood_history GROUP BY persona_id")
            .fetchall()
        )
    )
    assert counts == {PERSONA: 48, "other-cat": 1}


@pytest_asyncio.fixture
async def dream(soul):
    cycle = await soul.sleep.maybe_run_sleep_cycle(
        persona_id=PERSONA, domain=OWNER_DOMAIN, scope_tag="owner_private",
        records=[{"memory_id": "paper-boat", "summary": "窗边的纸船", "domain": OWNER_DOMAIN}],
        now_ts=NOW - 60, synthesizer=AsyncMock(return_value=DREAM)
    )
    assert cycle["state"] == "built"
    assert cycle["dream"]["source_memory_ids"] == ["paper-boat"]
    return cycle["dream"]


@pytest_asyncio.fixture
async def living_brief(soul, dream):
    await soul.store.add_desk_inbox(
        "unread", PERSONA, sender_role="owner", kind="note", content=NOTE, now=NOW - 30
    )
    await soul.store.add_desk_inbox(
        "read", PERSONA, sender_role="owner", kind="note", content={"text": "已读"}
    )
    assert await soul.store.mark_desk_inbox_discovered("read", PERSONA)
    await soul.store.add_desk_inbox(
        "expired", PERSONA, sender_role="owner", kind="note", now=NOW - 10, ttl=5
    )
    await soul.store.add_desk_inbox(
        "other", "other-cat", sender_role="owner", kind="note", content={"text": "另一只猫"}
    )
    return {"desk_inbox": [{"kind": "note", **NOTE}], "dreams": [DREAM]}


@pytest.mark.asyncio
async def test_living_brief_is_read_only_and_scoped(soul, living_brief, monkeypatch):
    def dump():
        conn = soul.store.readonly_connection()
        try:
            return list(conn.iterdump())
        finally:
            conn.close()

    before = dump()
    write = AsyncMock(side_effect=AssertionError("Living brief should only read"))
    monkeypatch.setattr(soul.store, "run", write)
    for _ in range(2):
        assert await soul.owner_private_living_brief(PERSONA, now_ts=NOW) == {
            "scope_tag": "owner_private",
            **living_brief,
        }
    write.assert_not_awaited()
    assert dump() == before


class ChatEvent:
    unified_msg_origin = "test-window"

    def __init__(self, sender, group_id):
        self.sender = sender
        self.group_id = group_id
        self.extras = {}
        self.message_obj = SimpleNamespace(group_id=group_id, raw_message={
            "post_type": "message",
            "message_type": "group" if group_id else "private",
            "sub_type": "normal" if group_id else "friend",
            "user_id": int(sender),
            "self_id": 88888,
        })

    def get_extra(self, key):
        return self.extras.get(key)

    def set_extra(self, key, value):
        self.extras[key] = value

    def get_group_id(self):
        return self.group_id

    def is_private_chat(self):
        return not self.group_id

    def get_sender_id(self):
        return self.sender

    def get_self_id(self):
        return "88888"

    def get_message_str(self):
        return "你好"

    def get_platform_name(self):
        return "aiocqhttp"

    def get_platform_id(self):
        return "qq-main"

    def get_message_type(self):
        return MessageType.GROUP_MESSAGE if self.group_id else MessageType.FRIEND_MESSAGE

    def get_sender_name(self):
        return self.sender


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender", "group_id", "inject"),
    [(OWNER, "", True), (OWNER, "group", False), ("54321", "", False)],
    ids=["owner-dm", "owner-in-group", "non-owner-dm"],
)
async def test_living_brief_reaches_only_owner_dm(
    soul, living_brief, monkeypatch, sender, group_id, inject
):
    brief = AsyncMock(wraps=soul.owner_private_living_brief)
    monkeypatch.setattr(soul, "owner_private_living_brief", brief)
    monkeypatch.setattr(companion_hooks, "time", lambda: NOW)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(NOW, tz)

    monkeypatch.setattr(companion_hooks, "datetime", Clock)
    monkeypatch.setattr(
        companion_hooks, "load_chat_life_inputs", AsyncMock(return_value=(None, None))
    )
    monkeypatch.setattr(
        companion_hooks.HostSpeech, "configured_for", AsyncMock(return_value=None)
    )
    event = ChatEvent(sender, group_id)
    prepared = PreparedCompanionInput(
        domain="test-domain",
        current_id="current",
        sources=(PreparedSource("current", "rev", sender, (), event.get_message_str()),),
    )
    companion = SimpleNamespace(
        database=None,
        journal=SimpleNamespace(
            is_diary_owner=lambda event: event.is_private_chat() and event.get_sender_id() == OWNER,
            authority=SimpleNamespace(domain=lambda event: OWNER_DOMAIN),
        ),
        prepare=AsyncMock(return_value=prepared),
        recall=AsyncMock(return_value=[]),
        affect=AsyncMock(return_value={}),
        read_recent_diaries=AsyncMock(return_value=[]),
        interruptions=AsyncMock(return_value=[]),
        core=SimpleNamespace(blocks=AsyncMock(return_value=[])),
        dossier=SimpleNamespace(injected_view=AsyncMock(return_value=None)),
    )
    hooks = companion_hooks.CompanionHooks(
        SimpleNamespace(
            companion=companion,
            sources=SimpleNamespace(database=None),
            companion_soul=soul,
            companion_configuration={"identity": {"owner_ids": [OWNER]}},
            get_config=lambda _: {"timezone": "UTC"},
        )
    )
    # _prepare may yield after scheduling. Hold only the background loader
    # so a cold turn must finish independently of the private refresh.
    cache = hooks.owner_living_cache
    release = asyncio.Event()
    refresh_scope = cache._refresh

    async def refresh_after_turn(scope, state):
        await release.wait()
        await refresh_scope(scope, state)

    if inject:
        monkeypatch.setattr(cache, "_refresh", refresh_after_turn)
    request = ProviderRequest(
        prompt=event.get_message_str(),
        conversation=SimpleNamespace(history=[], persona_id=PERSONA),
    )
    await asyncio.wait_for(hooks._prepare(event, request, asyncio.Event(), ()), 5)

    marker = "[主人私聊近况（参考资料）]"
    parts = [part for part in request.extra_user_content_parts if marker in part.text]
    if inject:
        assert not parts
        brief.assert_not_awaited()
        (refresh,) = cache._tasks
        release.set()
        await refresh

        event = ChatEvent(sender, group_id)
        request = ProviderRequest(
            prompt=event.get_message_str(),
            conversation=SimpleNamespace(history=[], persona_id=PERSONA),
        )
        await hooks._prepare(event, request, asyncio.Event(), ())

        assert not cache._tasks
        brief.assert_awaited_once_with(PERSONA)
        (part,) = [
            part for part in request.extra_user_content_parts if marker in part.text
        ]
        assert part.text.splitlines()[-1] == "记忆余韵：窗边的纸船"
        assert part.model_dump_for_context()["_no_save"] is True
    else:
        brief.assert_not_awaited()
        assert not parts
        rendered = "\n".join([request.system_prompt, *(part.text for part in request.extra_user_content_parts)])
        assert NOTE["text"] not in rendered
        assert DREAM["narrative"] not in rendered
        assert "窗边的纸船" not in rendered
    await hooks.close()


@pytest.fixture
def page(soul, tmp_path, monkeypatch):
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    companion = SimpleNamespace(
        persona_id=PERSONA,
        telemetry=SimpleNamespace(snapshot=lambda: {"mood_vector": {"valence": 0.91}}),
    )
    hooks = SimpleNamespace(active=True)
    plugin = SimpleNamespace(
        context=SimpleNamespace(companion=companion, companion_soul=soul, companion_hooks=hooks),
        services=SimpleNamespace(hooks=hooks),
    )
    api = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(api, "_life_overview", AsyncMock(return_value={"entries": []}))
    return api


async def call_page(handler, body=None):
    scope = {
        "type": "http",
        "method": "GET" if body is None else "POST",
        "path": "/test",
        "query_string": b"",
        "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
    }
    receive = AsyncMock(
        return_value={"type": "http.request", "body": json.dumps(body).encode()}
    )
    request = PluginRequest(Request(scope, receive), username="owner", plugin_name="cat_companion")
    with bind_request_context(request):
        response = await handler()
    return response.status_code, json.loads(response.body)


@pytest.mark.asyncio
async def test_desk_state_projects_living_fields(page, soul, dream):
    await save_mood(soul, energy=0.2)
    arc = await soul.obsessions.on_project_start(persona_id=PERSONA, topic="折纸船", now_ts=NOW)
    status, data = await call_page(page.page_desk_state)
    assert status == 200 and data["ok"] is True
    assert data["sky_phase"]["phase"] == "afternoon"
    assert data["cat_posture"]["mood_tag"] == "蜷成一团"
    assert all(data["cat_posture"][field] for field in ("ears", "tail", "line"))
    (card,) = data["dream_cards"]
    assert card["dream_id"] == dream["dream_id"]
    assert card["narrative"] == DREAM["narrative"]
    (project,) = data["active_obsessions"]
    assert (project["id"], project["title"], project["stage"]) == (
        arc["arc_id"], arc["topic"], "discovery"
    )


@pytest.mark.asyncio
async def test_desk_reply_and_mri_use_owner_activity_and_life_energy(
    page, soul, monkeypatch
):
    await save_mood(soul, energy=0.85)
    context = page.plugin.context
    context.companion.database = object()
    monkeypatch.setattr(
        desk_mri_api,
        "read_owner_activity_card",
        AsyncMock(
            return_value={
                "current_activity": "正在泡茶",
                "life_energy": 18,
            }
        ),
    )
    provider = SimpleNamespace(text_chat=AsyncMock(return_value="茶泡好啦。"))
    monkeypatch.setattr(
        context,
        "get_using_provider_async",
        AsyncMock(return_value=provider),
        raising=False,
    )
    _, desk = await call_page(page.page_desk_state)
    _, mri = await call_page(page.page_mri_snapshot)
    assert desk["presence"]["activity_kind"] == "正在泡茶"
    assert desk["mood"]["arousal"] == mri["mood_vector"]["arousal"] == 0.18
    assert (
        desk["cat_posture"]["mood_tag"] == mri["cat_posture"]["mood_tag"] == "蜷成一团"
    )
    await call_page(page.page_desk_cat_reply, {})
    scene = json.loads(provider.text_chat.await_args.kwargs["prompt"].splitlines()[-1])
    assert scene["此刻正在做"] == "正在泡茶"
    assert scene["五维情绪"]["energy"] == 0.18
    assert (await soul.store.get_mood_state(PERSONA))["energy"] == 0.85


@pytest.mark.asyncio
async def test_cat_reply_is_saved_and_refers_to_owner_note(page, soul, monkeypatch):
    status, dropped = await call_page(page.page_desk_drop, {"kind": "note", **NOTE})
    assert status == 201
    await save_mood(soul, energy=0.2)
    provider = SimpleNamespace(
        text_chat=AsyncMock(
            return_value=SimpleNamespace(completion_text=f"看见你的便签啦：{NOTE['text']}")
        )
    )
    monkeypatch.setattr(
        page.plugin.context,
        "get_using_provider_async",
        AsyncMock(return_value=provider),
        raising=False,
    )
    status, data = await call_page(page.page_desk_cat_reply, {})
    assert status == 201 and data["ok"] is True
    item = data["item"]
    assert item["kind"] == "cat_reply"
    assert item["visibility"] == "owner_private"
    payload = item["payload"]
    assert payload["reply_to"] == dropped["item"]["id"]
    assert NOTE["text"] in payload["text"]
    _, desk = await call_page(page.page_desk_state)
    assert payload["sky_phase"] == desk["sky_phase"]
    assert payload["mood_tag"] == desk["cat_posture"]["mood_tag"]
    assert any(card["id"] == item["id"] and card["kind"] == "cat_reply" for card in desk["items"])


@pytest.mark.asyncio
async def test_cat_reply_uses_persona_provider_and_preserves_long_reply(page, soul, monkeypatch):
    note_text = "今天很低落，给你留了一杯茶。"
    status, dropped = await call_page(
        page.page_desk_drop, {"kind": "note", **NOTE, "text": note_text}
    )
    assert status == 201
    before = await save_mood(soul, energy=0.35, owner_fatigue_est=0.1)
    on_owner_message = AsyncMock(wraps=soul.on_owner_message)
    monkeypatch.setattr(soul, "on_owner_message", on_owner_message)

    reply_text = f"{('我把热茶抱在爪边，听着窗外的雨，想陪你坐到天晴。' * 12)[:268]}\n\n晚安，我就在这里。"
    assert 240 < len(reply_text) <= 280
    provider = SimpleNamespace(text_chat=AsyncMock(
        return_value=SimpleNamespace(completion_text=f"「{reply_text}」")
    ))
    persona_prompt = "你是住在窗边的小猫，给主人写回条时只说真心话。"
    persona_manager = SimpleNamespace(get_persona=AsyncMock(
        return_value=SimpleNamespace(system_prompt=persona_prompt)
    ))
    context = page.plugin.context
    monkeypatch.setattr(context, "get_using_provider_async", AsyncMock(return_value=provider), raising=False)
    monkeypatch.setattr(context, "persona_manager", persona_manager, raising=False)

    status, data = await call_page(page.page_desk_cat_reply, {})

    assert status == 201 and data["ok"] is True
    context.get_using_provider_async.assert_awaited_once_with()
    persona_manager.get_persona.assert_awaited_once_with(PERSONA)
    provider.text_chat.assert_awaited_once()
    chat = provider.text_chat.await_args.kwargs
    assert chat["system_prompt"] == persona_prompt
    assert chat["image_urls"] is None
    scene = json.loads(chat["prompt"].splitlines()[-1])
    assert scene["最新主人卡片"]["text"] == note_text
    on_owner_message.assert_awaited_once_with(
        persona_id=PERSONA,
        message_text=note_text,
        event_id=f"desk_note:{dropped['item']['id']}:{dropped['version']}",
    )
    mood = await soul.store.get_mood_state(PERSONA)
    assert mood["last_owner_msg_ts"] > 0
    assert mood["owner_fatigue_est"] > before["owner_fatigue_est"]
    assert scene["五维情绪"]["owner_fatigue_est"] == mood["owner_fatigue_est"]

    item = data["item"]
    payload = item["payload"]
    assert data["reply_source"] == item["reply_source"] == payload["reply_source"] == "llm"
    assert payload["text"] == reply_text
    assert payload["reply_to"] == dropped["item"]["id"]
    status, desk = await call_page(page.page_desk_state)
    assert status == 200
    (saved_reply,) = [card for card in desk["items"] if card["id"] == item["id"]]
    assert saved_reply["payload"] == payload
    assert data["cat_posture"] == payload["cat_posture"] == desk["cat_posture"]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_fails", [False, True], ids=["no-provider", "provider-error"])
async def test_cat_reply_falls_back_to_offline(page, monkeypatch, provider_fails):
    """F06: missing/failing provider must never fabricate a first-person offline cat reply."""
    text_chat = AsyncMock(side_effect=RuntimeError("provider unavailable"))
    provider = SimpleNamespace(text_chat=text_chat) if provider_fails else None
    get_provider = AsyncMock(return_value=provider)
    monkeypatch.setattr(page.plugin.context, "get_using_provider_async", get_provider, raising=False)
    status, dropped = await call_page(page.page_desk_drop, {"kind": "note", **NOTE})
    assert status == 201

    status, data = await call_page(page.page_desk_cat_reply, {})

    assert status == 503 and data["ok"] is False
    get_provider.assert_awaited_once_with()
    if provider_fails:
        text_chat.assert_awaited_once()
    assert data["error"] == "desk_reply_unavailable"
    assert data["reply_source"] == "unavailable"
    assert data["note_saved"] is True
    assert data["retryable"] is True
    assert data["note_id"] == dropped["item"]["id"]
    _, desk = await call_page(page.page_desk_state)
    assert not any(card["kind"] == "cat_reply" for card in desk["items"])


@pytest.mark.asyncio
async def test_pin_dream_is_persistent_and_idempotent(page, soul, dream):
    body = {"dream_id": dream["dream_id"]}
    status, first = await call_page(page.page_desk_pin_dream, body)
    assert status == 201 and first["deduplicated"] is False
    item = first["item"]
    assert item["kind"] == "dream_card" and item["pinned"] is True
    assert item["payload"]["dream_id"] == dream["dream_id"]
    assert item["payload"]["shown_on_desk"] is True

    status, again = await call_page(page.page_desk_pin_dream, body)
    assert status == 200 and again["deduplicated"] is True
    assert again["item"]["id"] == item["id"]
    (stored,) = await soul.store.list_dream_cards(PERSONA)
    assert stored["shown_on_desk"]
    _, desk = await call_page(page.page_desk_state)
    assert [card["id"] for card in desk["items"] if card["kind"] == "dream_card"] == [item["id"]]


@pytest.mark.asyncio
async def test_mri_snapshot_projects_history_posture_dreams_and_genes(page, soul, dream):
    await save_mood(soul, at=NOW - 60, warmth=0.34)
    latest = await save_mood(
        soul, warmth=0.72, energy=0.24, curiosity=0.6, pout_level=0.31, owner_fatigue_est=0.45
    )
    assert await soul.aesthetics.candidate_genes(
        persona_id=PERSONA, source_tags=["watercolor"], now_ts=NOW
    ) == ["watercolor"]
    status, data = await call_page(page.page_mri_snapshot)
    assert status == 200 and data["ok"] is True
    assert [row["ts"] for row in data["mood_history"]] == [NOW - 60, NOW]
    assert [row["warmth"] for row in data["mood_history"]] == [0.34, 0.72]
    assert data["cat_posture"]["mood_tag"] == "蜷成一团"
    (card,) = data["dream_cards"]
    assert card["dream_id"] == dream["dream_id"] and card["title"] == DREAM["title"]
    (gene,) = data["aesthetic_genes"]
    assert (gene["tag"], gene["weight"], gene["hits"]) == ("watercolor", 1.0, 1)
    # The SVG radar combines telemetry with the latest stored mood for all five axes.
    vector = data["mood_vector"]
    assert vector["valence"] == 0.91
    assert vector["arousal"] == latest["energy"]
    for axis in ("curiosity", "pout_level", "owner_fatigue_est"):
        assert vector[axis] == latest[axis]


def test_static_desk_controls_and_sky_styles():
    desk = (VIEWS / "shared-desk.js").read_text(encoding="utf-8")
    css = (VIEWS / "nextgen.css").read_text(encoding="utf-8")
    assert '"data-sky"' in desk and re.search(r"\.dataset\.sky\s*=\s*sky\.phase", desk)
    for _, phase, _ in SKY_PHASES:
        assert f'[data-sky="{phase}"]' in css
    assert re.search(r'apiPost\("page/desk/cat-reply"', desk)
    assert re.search(r'apiPost\("page/desk/pin-dream",\s*\{\s*dream_id:', desk)
    assert ".cat-reply-body" in css


def test_static_mri_svg_radar_and_mood_history():
    mri = (VIEWS / "subconscious-mri.js").read_text(encoding="utf-8")
    css = (VIEWS / "nextgen.css").read_text(encoding="utf-8")
    assert 'createElementNS("http://www.w3.org/2000/svg", tag)' in mri
    assert re.search(r'svgEl\("svg",\s*\{\s*class:\s*"mri-radar"', mri)
    assert re.search(r"replaceChildren\(radar\(vector\)\)", mri)
    assert "snapshot?.mood_history" in mri
    assert re.search(r"moodTrace\.replaceChildren\(samples\.length\s*\?\s*sparkline\(samples,", mri)
    assert 'createElementNS(ns, "polyline")' in mri
    assert ".mri-radar" in css


@pytest.mark.parametrize("filename", ["shared-desk.js", "subconscious-mri.js", "nextgen.css"])
def test_living_assets_never_use_inner_html(filename):
    assert "innerHTML" not in (VIEWS / filename).read_text(encoding="utf-8")
