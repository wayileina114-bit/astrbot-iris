"""Integration regressions for the five shared Batch B seams.

Runs entirely against temporary SQLite databases and mocks external effects.
"""

import ast
import importlib
import inspect
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlmodel import SQLModel

from astrbot.core.db.po import CompanionHead, CompanionRevision, ExternalActionJob
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.external_pixiv.commands import should_auto_trigger_pixiv


@pytest.fixture(autouse=True)
def isolated_root(tmp_path, monkeypatch):
    # Plugin/core imports must never discover the instance's live data.
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path / "root"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")


@pytest_asyncio.fixture
async def database(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "seams.db"))
    await db.initialize()
    async with db.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    yield db
    await db.engine.dispose()


def event(text="", *, group=True):
    result = SimpleNamespace(
        message_str=text,
        get_group_id=lambda: "g1" if group else "",
        is_private_chat=lambda: not group,
        unified_msg_origin="aiocqhttp:Message:private:owner" if not group else "aiocqhttp:Message:group:g1",
        message_obj=SimpleNamespace(message_str=text),
        is_at_or_wake_command=False,
        get_sender_id=lambda: "owner",
        get_self_id=lambda: "bot",
        get_extra=lambda key, default=None: default,
        stop_event=lambda: None,
    )
    result.get_messages = lambda: []
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response,expected_calls",
    [
        ('Pixiv review:\n```json\n{"action":"explore_pixiv","params":{"tag":"猫"}}\n```\nDone!', 1),
        ('Noise {"action":"nothing"} then {"action":"explore_pixiv","params":{"tag":"猫"}} trailing', 1),
        ("not JSON at all", 2),  # initial request plus one bounded repair request
    ],
)
async def test_pixiv_react_extracts_wrapped_json_and_retries_once(
    response, expected_calls
):
    from astrbot.core.companion import life

    repaired = '{"action":"explore_pixiv","params":{"tag":"猫"},"thought":"reviewed"}'
    react = AsyncMock(side_effect=[response, repaired])
    result = await life._react(
        react,
        "explore_pixiv",
        [{"title": "artwork", "url": "https://www.pixiv.net/artworks/1"}],
        ["preview.jpg"],
        context_hint={"image_count": 1},
    )
    assert react.await_count == expected_calls
    assert result["params"] == {"tag": "猫"}  # one repair request recovers malformed JSON
    assert react.await_args.kwargs["image_urls"] == ["preview.jpg"]


async def _overlay(session, domain, payload):
    key = {"domain": domain, "kind": "life_state", "entry_id": "current"}
    session.add(CompanionHead(**key, revision=1, allowed=True))
    session.add(
        CompanionRevision(
            **key,
            revision=1,
            source_refs="[]",
            payload=json.dumps(payload),
            created_at=datetime.now(timezone.utc).timestamp(),
        )
    )


@pytest.mark.asyncio
async def test_group_life_state_excludes_newer_owner_private_overlay_but_dm_keeps_it(database):
    from astrbot.core.companion import life

    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    stamp = int(now.timestamp())
    private_fields = {
        key: {"value": value, "at": stamp}
        for key, value in {
            "current_activity": "owner secret",
            "mood": "private mood",
            "outfit": "private outfit",
        }.items()
    }
    private_fields["activity_started_at"] = {"value": "private start", "at": stamp}
    public_fields = {
        "current_activity": {"value": "public reading", "at": stamp - 120},
        "mood": {"value": "calm", "at": stamp - 120},
        "outfit": {"value": "blue", "at": stamp - 120},
        "activity_started_at": {"value": "public start", "at": stamp - 120},
    }
    baseline_stamp = int(now.timestamp()) - 1000
    payload = {
        "current_activity": "baseline",
        "location": "baseline location",
        "mood": "baseline mood",
        "outfit": "baseline outfit",
        "activity_started_at": "baseline start",
        "autonomous_fields": {
            "current_activity": baseline_stamp,
            "location": baseline_stamp,
            "mood": baseline_stamp,
            "outfit": baseline_stamp,
            "activity_started_at": baseline_stamp,
        },
    }
    overlay = {"owner_private": True, "fields": private_fields}
    public_overlay = {"owner_private": False, "fields": public_fields}
    friend_overlay = {
        "owner_private": False,
        "fields": {
            "location": {"value": "friend-only location", "at": stamp},
            "current_activity": {"value": "friend-only activity", "at": stamp},
            "mood": {"value": "friend-only mood", "at": stamp},
        },
    }
    async with database.get_db() as session:
        await _overlay(session, "owner-dm", overlay)
        await _overlay(session, "group-window", public_overlay)
        await _overlay(session, "friend-dm", friend_overlay)
        head, _ = await life._load(session, life._STATE_KEY)
        life._write(session, life._STATE_KEY, head, payload, baseline_stamp)
        await session.commit()
        public, stamps = await life._read_live_life_state_with_stamps(session, now=now)
        # No window overlay, public or private, is global public state.
        assert public["current_activity"] == "baseline"
        assert public["mood"] == "baseline mood"
        assert public["outfit"] == "baseline outfit"
        assert max(stamps.values()) == baseline_stamp
        assert "owner secret" not in json.dumps(public)
        assert "friend-only" not in json.dumps(public)
        assert "public reading" not in json.dumps(public)
        before_change = await life._read_window_live_state(
            session, payload, public_overlay, owner_private=False,
            now=datetime.fromtimestamp(stamp - 1, timezone.utc),
        )
        assert before_change["current_activity"] == "public reading"
        group = await life._read_window_live_state(
            session, payload, public_overlay, owner_private=False, now=now
        )
        assert not group["current_activity"]
        assert not group["location"]
        assert "owner secret" not in json.dumps(group)
        assert group["mood"] == "calm"
        friend = await life._read_window_live_state(
            session, payload, friend_overlay, owner_private=False, now=now
        )
        assert friend["current_activity"] == "friend-only activity"
        assert friend["location"] == "friend-only location"
        assert "owner secret" not in json.dumps(friend)
        owner = await life._read_window_live_state(
            session, payload, overlay, owner_private=True, now=now
        )
        assert owner["current_activity"] == "owner secret"
        assert owner["mood"] == "private mood"
        assert owner["outfit"] == "private outfit"


@pytest.mark.asyncio
@pytest.mark.parametrize("updated_field", ["current_activity", "location"])
async def test_newer_autonomous_activity_clears_stale_scene_note(database, updated_field):
    from astrbot.core.companion import life

    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    old_stamp = int(now.timestamp()) - 120
    new_stamp = int(now.timestamp())
    payload = {
        "current_activity": "old public activity",
        "location": "old public location",
        "scene_note": "stale public scene",
        "autonomous_fields": {
            "current_activity": old_stamp,
            "location": old_stamp,
            "scene_note": old_stamp,
        },
    }
    payload[updated_field] = "new public activity"
    payload["autonomous_fields"][updated_field] = new_stamp
    overlay = {
        "owner_private": False,
        "fields": {"scene_note": {"value": "stale window scene", "at": old_stamp + 60}},
    }
    async with database.get_db() as session:
        public, _ = await life._read_live_life_state_with_stamps(
            session, payload=payload, now=now
        )
        window = await life._read_window_live_state(
            session, payload, overlay, owner_private=False, now=now
        )
    assert public["scene_note"] == ""
    assert window["scene_note"] == ""


@pytest.mark.asyncio
async def test_group_fails_closed_when_only_private_life_state_exists(database):
    from astrbot.core.companion import life

    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    payload = {"current_activity": "public baseline", "updated_at": "2026-12-08T00:00:00+00:00"}
    async with database.get_db() as session:
        await _overlay(
            session,
            "owner-dm",
            {
                "owner_private": True,
                "fields": {"current_activity": {"value": "secret", "at": int(now.timestamp())}},
            },
        )
        await session.commit()
        state = await life._read_live_life_state_with_stamps(session, payload=payload, now=now)
        assert state[0]["current_activity"] == ""
        assert state[1] == {}
        assert state[0]["updated_at"] == "2026-12-08T00:00:00+00:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [True, False])
async def test_wake_inputs_report_shared_cross_route_qzone_cooldown(database, direct):
    from astrbot.core.companion import life

    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    domain = "publish"
    async with database.get_db() as session:
        session.add(
            ExternalActionJob(
                job_id="cron-published",
                account="account",
                namespace="qzone",
                domain=domain,
                fingerprint="published-post",
                source_refs="[]",
                request=json.dumps({"operation": "publish"}),
                claim_token="token",
                state="acknowledged",
                created_at=(now - timedelta(hours=2)).timestamp(),
                updated_at=(now - timedelta(hours=2)).timestamp(),
            )
        )
        await session.commit()
    context = SimpleNamespace(
        companion=SimpleNamespace(database=database),
        companion_configuration={
            "proactive": {},
            # The public toggle is mode, not an ignored `enabled` key:
            # draft mode deliberately excludes the direct publish action.
            "qzone": {"life_publish": {"mode": "publish" if direct else "draft"}},
        },
        companion_qzone=SimpleNamespace(publish_for_life=AsyncMock()),
    )
    wake, _ = await life.load_life_wake_inputs(context, now=now)
    assert wake["qzone_publication_cooldown"] is direct
    assert "publish_qzone" not in wake["available_life_actions"]
    if direct:
        assert wake["qzone_cooldown_reason"] == "recent_qzone_post_cooldown"
    else:
        assert "qzone_cooldown_reason" not in wake
    context.companion_qzone.publish_for_life.assert_not_awaited()


@pytest.mark.parametrize(
    "text,group,at,wake,expected",
    [
        ("来点涩图", True, False, False, False),
        ("画一张猫", True, False, False, False),
        ("!画猫", True, False, False, False),
        ("@bot 画猫", True, True, True, False),
        ("@123 来点涩图", True, False, False, False),
        ("@123", True, False, False, False),
        ("来点涩图", False, False, False, True),
        ("来点涩图", True, True, True, True),
        ("你好", True, True, True, False),
    ],
)
def test_pixiv_auto_trigger_guard_matrix(text, group, at, wake, expected):
    from astrbot.core.message.components import At

    msg = event(text, group=group)
    msg.is_at_or_wake_command = wake
    mentions = []
    if "@bot" in text:
        mentions.append(At(qq="bot"))
    elif "@123" in text:
        mentions.append(At(qq="123"))
    msg.get_messages = lambda: mentions
    assert should_auto_trigger_pixiv(msg) is expected


def _plugin():
    module = importlib.import_module("data.plugins.astrbot_plugin_cat_companion.main")
    plugin = object.__new__(module.CatCompanionPlugin)
    plugin.config = {"drawing": {}}
    plugin.context = SimpleNamespace(
        companion_configuration={"proactive": {}, "drawing": {}},
        get_config=lambda origin: {"provider_settings": {"command_prefix": "/"}},
    )
    plugin.services = SimpleNamespace(
        drawing=SimpleNamespace(command=AsyncMock(return_value={"state": "available"}))
    )
    plugin.likes = None
    plugin.memory = SimpleNamespace(_prepared=AsyncMock(return_value={"public": True}))
    plugin.qzone_actions = SimpleNamespace(publish=AsyncMock(return_value={"state": "published"}))
    return module, plugin


@pytest.mark.asyncio
@pytest.mark.parametrize("group,at", [(True, False), (True, True), (False, False)])
async def test_drawing_command_allow_bare_only_for_direct_context(group, at):
    from astrbot.core.message.components import At

    module, plugin = _plugin()
    # The mention is a separate message component; message_str contains the
    # request itself (as after platform mention normalization).
    msg = event("画 猫", group=group)
    msg.is_at_or_wake_command = at
    msg.get_messages = lambda: [At(qq="bot")] if at else []
    await plugin.drawing_command(msg)
    route = plugin.services.drawing.command
    assert route.await_count == int((not group) or at)
    # Reserved common prefixes stay out of bare handling even when unconfigured.
    route.reset_mock()
    for text in ("cat", "画", "!画猫", ".画猫", "#画猫"):
        await plugin.drawing_command(event(text, group=False))
    route.assert_not_awaited()
    # Explicit wake-prefixed drawing commands use the drawing pipeline again.
    await plugin.drawing_command(event("/画 猫", group=True))
    route.assert_awaited_once_with(
        plugin.services.drawing.command.await_args.args[0],
        {"mode": "draw", "payload": "猫"},
    )
    route.reset_mock()
    msg = event("画 猫", group=False)
    await plugin.drawing_command(msg)
    route.assert_awaited_once_with(msg, {"mode": "draw", "payload": "猫"})


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["很赞 @123", "点赞 @123", "赞同 @小明"])
async def test_like_command_never_fires_on_prose_with_at_mention(monkeypatch, text):
    module, plugin = _plugin()
    plugin.likes = object()
    route = AsyncMock(return_value={"results": []})
    monkeypatch.setattr(module, "run_like_command", route)
    msg = event(text)
    msg.is_at_or_wake_command = True
    await plugin.like_command(msg)
    route.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,group,addressed,expected",
    [
        ("赞", True, False, False),
        ("赞", True, True, True),
        ("/赞", True, False, True),
        ("赞", False, False, True),
        ("赞同 @小明", True, False, False),
    ],
)
async def test_like_command_requires_group_addressing(monkeypatch, text, group, addressed, expected):
    module, plugin = _plugin()
    plugin.likes = object()
    route = AsyncMock(return_value={"results": []})
    monkeypatch.setattr(module, "run_like_command", route)
    msg = event(text, group=group)
    msg.is_at_or_wake_command = addressed
    await plugin.like_command(msg)
    assert route.await_count == int(expected)


def test_like_command_regex_does_not_wake_on_agreeing_prose():
    path = Path("data/plugins/astrbot_plugin_cat_companion/main.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    handler = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "like_command"
    )
    pattern = next(
        ast.literal_eval(decorator.args[0])
        for decorator in handler.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr == "regex"
    )
    assert re.fullmatch(pattern, "赞")
    assert re.fullmatch(pattern, "/赞")
    assert re.fullmatch(pattern, "赞同 @小明") is None
    assert re.fullmatch(pattern, "赞 @123") is None


def test_plugin_pixiv_filter_supports_host_runtime_call_shape(monkeypatch):
    from astrbot.api.event import filter as host_filter

    module = importlib.import_module("data.plugins.astrbot_plugin_cat_companion.main")
    gate = module.PluginPixivAutoTriggerFilter(False)
    assert isinstance(gate, host_filter.CustomFilter)
    assert not inspect.iscoroutinefunction(gate.filter)
    assert gate.filter(event("来点涩图", group=False), {}) is True
    assert gate.filter(event("来点涩图", group=True), {}) is False
    delegate = Mock(return_value=True)
    monkeypatch.setattr(module, "should_auto_trigger_pixiv", delegate)
    # The host contract is synchronous and accepts the runtime config argument.
    assert gate.filter(event("来点涩图", group=False), {"runtime": True}) is True
    delegate.assert_called_once()


def test_main_preserves_pixiv_filter_and_preview_fix():
    path = Path("data/plugins/astrbot_plugin_cat_companion/main.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    source = path.read_text(encoding="utf-8")
    pixiv = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == "pixiv_auto_trigger")
    decorators = [ast.unparse(node) for node in pixiv.decorator_list]
    assert any("PixivAutoTriggerFilter" in node for node in decorators)
    assert not any("filter.regex" in node for node in decorators)
    assert "CompanionHead" in source and "CompanionRevision" in source
    assert "def _resolve_safe_life_media_path" in source
    assert 'review_mode="literal"' in source
    assert 'review_mode="literal" if verbatim else "auto"' in source
    assert "self.qzone_actions.publish(" in source
    # The real decorator accepts the framework raise_error argument, and the
    # resulting filter also accepts the runtime config argument.
    plugin_filter = getattr(
        importlib.import_module("data.plugins.astrbot_plugin_cat_companion.main"),
        "PluginPixivAutoTriggerFilter",
    )
    assert plugin_filter(False).raise_error is False


@pytest.mark.asyncio
@pytest.mark.parametrize("verbatim,expected_mode", [(False, "auto"), (True, "literal")])
async def test_publish_qzone_post_delegates_review_once_without_manual_gate(monkeypatch, verbatim, expected_mode):
    module, plugin = _plugin()
    actions = plugin.qzone_actions
    msg = event("/qzone post exact wording", group=False)
    text = "exact wording"
    if verbatim:
        text += " [逐字发布]"
    result = json.loads(await plugin.publish_qzone_post(msg, content=text, verbatim=verbatim))
    assert result["state"] == "published"
    actions.publish.assert_awaited_once()
    call = actions.publish.await_args
    assert call.kwargs["review_mode"] == expected_mode
    assert call.args[0] is msg
    assert call.kwargs["text"] == ("exact wording [逐字发布]" if verbatim else "exact wording")
    # actions.publish owns Layer 1+2; the seam must not review a second time.
    assert "review" not in call.kwargs
