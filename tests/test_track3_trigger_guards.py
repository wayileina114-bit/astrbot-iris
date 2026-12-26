"""Regression tests for spurious trigger guards and idempotent action outcomes."""

import asyncio
import inspect
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiocqhttp.exceptions import ActionFailed

from astrbot.core.astr_agent_run_util import _suppress_companion_error_notice
from astrbot.core.companion.input_dispatch import (
    REPLAY_TTL_SECONDS,
    NativeInputDispatch,
    replay_expired,
)
from astrbot.core.companion.likes import HostLikes
from astrbot.core.companion.likes_commands import run_like_command
from astrbot.core.companion.likes_daily import HostLikesDaily
from astrbot.core.companion.participation import (
    GroupAdmission,
    _local_passive_guard,
    should_join_group,
)
from astrbot.core.drawing_options import (
    edit_presets,
    is_reserved_drawing_prefix,
    parse_command,
)
from astrbot.core.external_parser.links import parser_links
from astrbot.core.external_parser.service import HostParser
from astrbot.core.external_pixiv.commands import (
    PixivAutoTriggerFilter,
    should_auto_trigger_pixiv,
)
from astrbot.core.message.components import At, Image, Plain
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal


class Event:
    def __init__(self, text="", components=None, *, group="g", self_id="1", sender="2"):
        self.message_str = text
        self.unified_msg_origin = "test:group"
        self.message_obj = SimpleNamespace(
            sender=SimpleNamespace(user_id=sender), message=list(components or [])
        )
        self._components = list(components or [])
        self._extras = {}
        self.sent = []
        self.self_id = self_id
        self.group = group
        self.is_at_or_wake_command = False
        self.bot = SimpleNamespace()

    def get_messages(self):
        return self._components

    def get_group_id(self):
        return self.group

    def get_self_id(self):
        return self.self_id

    def get_sender_id(self):
        return self.message_obj.sender.user_id

    def get_message_str(self):
        return self.message_str

    def get_extra(self, key=None, default=None):
        return self._extras if key is None else self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def plain_result(self, text):
        return text

    async def send(self, value):
        self.sent.append(value)


@pytest.mark.parametrize("kind", ["group", "poke"])
def test_replay_ttl_only_expires_passive_kinds(kind):
    assert REPLAY_TTL_SECONDS == 60
    assert not replay_expired(kind, 100, now=140)
    assert replay_expired(kind, 100, now=161)
    assert not replay_expired(kind, None, now=999)
    submitted = datetime.fromtimestamp(100, UTC)
    assert not replay_expired(kind, submitted, now=160)
    assert replay_expired(kind, submitted, now=161)
    assert not replay_expired(kind, submitted, now=99)


def test_replay_ttl_accepts_naive_datetime_and_strict_ttl():
    submitted = datetime(2026, 1, 1, 12, 0, 0)
    assert replay_expired(
        "group", submitted, now=submitted.timestamp() + 30, ttl=30
    ) is False
    assert replay_expired(
        "poke", submitted, now=submitted.timestamp() + 31, ttl=30
    ) is True


@pytest.mark.parametrize("submitted_at", [True, "100", "invalid", object()])
def test_replay_ttl_rejects_non_numeric_timestamps(submitted_at):
    assert replay_expired("group", submitted_at, now=999) is False


@pytest.mark.parametrize("kind", ["direct", "dm", "wake", None])
def test_replay_ttl_never_drops_direct_turns(kind):
    assert not replay_expired(kind, 1, now=10**12)
    assert not replay_expired(kind, datetime.fromtimestamp(1, UTC), now=10**12)


def test_internal_recovered_passive_is_buffered():
    source = inspect.getsource(internal.InternalAgentSubStage.process)
    buffer = source.split("buffer_chat = (", 1)[1].split("if observation", 1)[0]
    assert "recovered is None" not in buffer
    assert "autonomous is not None or direct is not None" in buffer


def test_file_and_typing_effects_are_after_judge():
    source = inspect.getsource(internal.InternalAgentSubStage.process)
    judge = source.index("join = await should_join_group_poke")
    preparation = source.index("async def prepare_admitted_input")
    assert source.index("await event.send_typing()", preparation) < judge
    assert source.index("await _prepare_file_attachments(", preparation) < judge
    assert source.index("await prepare_admitted_input()", judge) > judge


@pytest.mark.parametrize("kind", ["group", "poke"])
def test_error_notice_suppressed_only_for_passive_admissions(monkeypatch, kind):
    import astrbot.core.companion.participation as participation

    monkeypatch.setattr(participation, "group_admission", lambda e: None)
    monkeypatch.setattr(participation, "poke_admission", lambda e: None)
    admission = object()
    monkeypatch.setattr(participation, "group_admission", lambda e: admission if kind == "group" else None)
    monkeypatch.setattr(participation, "poke_admission", lambda e: admission if kind == "poke" else None)
    assert _suppress_companion_error_notice(Event())


def test_error_notice_preserved_for_direct_dm_and_direct_at(monkeypatch):
    import astrbot.core.companion.participation as participation

    monkeypatch.setattr(participation, "group_admission", lambda e: None)
    monkeypatch.setattr(participation, "poke_admission", lambda e: None)
    assert not _suppress_companion_error_notice(Event(group="", text="hi"))
    assert not _suppress_companion_error_notice(Event(text="@bot hi", components=[At(qq="1")]))


@pytest.mark.asyncio
async def test_internal_passive_error_notice_suppressed(monkeypatch):
    import astrbot.core.companion.participation as participation

    monkeypatch.setattr(participation, "group_admission", lambda e: object())
    monkeypatch.setattr(participation, "poke_admission", lambda e: None)
    stage = object.__new__(internal.InternalAgentSubStage)
    event = Event()
    await stage._send_llm_error_message(event, "failed")
    assert event.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text,components,group", [
    ("hi", [], ""),
    ("@bot hi", [At(qq="1")], "g"),
])
async def test_internal_direct_error_notice_delivered(monkeypatch, text, components, group):
    import astrbot.core.companion.participation as participation

    monkeypatch.setattr(participation, "group_admission", lambda e: None)
    monkeypatch.setattr(participation, "poke_admission", lambda e: None)
    stage = object.__new__(internal.InternalAgentSubStage)
    event = Event(text, components, group=group)
    event.is_at_or_wake_command = group == "g"
    await stage._send_llm_error_message(event, "failed")
    assert len(event.sent) == 1


def test_local_guard_defers_media_to_context_and_respects_quiet_hours(monkeypatch):
    from astrbot.core.companion import life

    event = Event(components=[Image.fromURL("https://x/i.png")])
    admission = GroupAdmission(object(), "s", "o", "id", "r")
    waking_now = datetime(2026, 12, 9, 14, 0, 0)
    assert _local_passive_guard([(event, admission)], "1", {}, explicit_join=False, now_local=waking_now) is None
    addressed = Event("@bot", components=[Image.fromURL("https://x/i.png")])
    assert _local_passive_guard([(addressed, admission)], "1", {}, explicit_join=False, now_local=waking_now) is None
    monkeypatch.setattr(life, "_in_quiet_hours", lambda now, cfg: True)
    assert _local_passive_guard([(addressed, admission)], "1", {}, explicit_join=False, now_local=waking_now) == "quiet_hours"
    assert _local_passive_guard([(addressed, admission)], "1", {}, explicit_join=True, now_local=waking_now) is None


def test_join_recovery_does_not_accept_length_verdict():
    source = inspect.getsource(should_join_group)
    assert '"length"' not in source


@pytest.mark.asyncio
@pytest.mark.parametrize("text,components,group,expected", [
    ("来点涩图", [], "", True),
    ("来点涩图", [], "g", False),
    ("@bot 来点涩图", [At(qq="1")], "g", True),
    ("@小明 来点涩图", [At(qq="2")], "g", False),
    ("@bot @小明 来点涩图", [At(qq="1"), At(qq="2")], "g", False),
    ("猫猫来点涩图", [], "g", True),
    ("画一张涩图", [], "g", False),
    ("不要来点涩图", [], "", False),
])
async def test_pixiv_auto_trigger_gate(text, components, group, expected):
    assert should_auto_trigger_pixiv(Event(text, components, group=group)) is expected


def test_pixiv_filter_uses_same_gate_synchronously():
    assert not inspect.iscoroutinefunction(PixivAutoTriggerFilter.filter)
    pixiv_filter = PixivAutoTriggerFilter()
    assert pixiv_filter.filter(Event("来点涩图", group="")) is True
    assert pixiv_filter.filter(Event("来点涩图")) is False
    assert pixiv_filter.filter(Event("画一张涩图", group="")) is False


@pytest.mark.parametrize("expected", [False, True])
def test_pixiv_filter_delegates_to_pure_helper(monkeypatch, expected):
    import astrbot.core.external_pixiv.commands as commands

    event = Event("arbitrary")
    calls = []

    def gate(actual):
        calls.append(actual)
        return expected

    monkeypatch.setattr(commands, "should_auto_trigger_pixiv", gate)
    assert PixivAutoTriggerFilter().filter(event) is expected
    assert calls == [event]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,submitted_at,expired,current",
    [
        ("group", 100.0, True, True),
        ("poke", datetime.fromtimestamp(100, UTC), True, True),
        ("group", None, False, True),
        ("direct", datetime.fromtimestamp(1, UTC), False, True),
        ("group", 100.0, True, False),
    ],
)
async def test_dispatch_settles_only_current_expired_passive_rows(
    kind, submitted_at, expired, current
):
    import json

    # Collection can precede this test by more than the passive replay TTL.
    if submitted_at is None:
        submitted_at = datetime.now(UTC)
    event = Event("passive")
    grant = SimpleNamespace(
        admission_kind=kind, current=lambda actual, sources: current
    )
    event.set_extra("_host_input_recovery", grant)
    identity = "entry"
    session = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
        execute=AsyncMock(
            return_value=SimpleNamespace(
                all=lambda: [
                    (identity, json.dumps(["aiocqhttp", "qq", "1"]), submitted_at)
                ]
            )
        )
    )

    @asynccontextmanager
    async def get_db():
        yield session

    journal = SimpleNamespace(
        context=SimpleNamespace(),
        hooks=SimpleNamespace(active=True),
        sources=object(),
        database=SimpleNamespace(get_db=get_db),
        recover=AsyncMock(),
        reconstruct=AsyncMock(return_value=event),
        settle_expired_recovery=AsyncMock(return_value=True),
        _reconstructed={},
    )
    dispatch = NativeInputDispatch(journal)
    dispatch._current = lambda platform, account: True
    dispatch._queue = SimpleNamespace(put_nowait=MagicMock())
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="aiocqhttp", id="qq")
    )

    await dispatch._dispatch(platform, "1")

    if expired and current:
        journal.settle_expired_recovery.assert_awaited_once_with(
            event, accepted_at=submitted_at
        )
    else:
        journal.settle_expired_recovery.assert_not_awaited()
    if expired or not current:
        dispatch._queue.put_nowait.assert_not_called()
    else:
        dispatch._queue.put_nowait.assert_called_once_with(event)
        assert isinstance(
            event.get_extra("_host_execution_completion"), asyncio.Future
        )
    query = session.execute.call_args.args[0]
    assert [column.name for column in query.selected_columns] == [
        "entry_id",
        "json_extract",
        "created_at",
    ]


def test_like_command_ignores_mentions_outside_literal_command():
    async def run():
        likes = SimpleNamespace(context=SimpleNamespace(companion_configuration={}), send=AsyncMock(return_value={"state": "acknowledged", "confirmed": 10}))
        event = Event("赞同 @小明", [Plain("赞同 "), At(qq="2")])
        assert await run_like_command(likes, event) == {"state": "invalid_target", "results": []}
        likes.send.assert_not_called()
        event = Event("/赞", [At(qq="2")])
        result = await run_like_command(likes, event)
        assert result["state"] == "completed"
        likes.send.assert_awaited_once_with(event, "2")
    import asyncio
    asyncio.run(run())


@pytest.mark.asyncio
async def test_like_quota_is_confirmed_not_failed():
    likes = object.__new__(HostLikes)
    likes.context = SimpleNamespace(companion_configuration={})
    likes._closed = False
    likes._allowed = AsyncMock(return_value=True)
    async def run(event, prepared, namespace, request, perform, **kwargs):
        return await perform()

    likes.actions = SimpleNamespace(run=run)
    event = Event(group="")
    event.bot.send_like = AsyncMock(side_effect=ActionFailed({"retcode": 100, "wording": "好友名片点赞已达上限", "msg": "failed"}))
    result = await likes.send(event, "12345")
    assert result["state"] == "rejected"
    assert result["operations"][0]["reason"] == "profile_like_quota"
    assert result["operations"][0]["retcode"] == 100
    event.bot.send_like.assert_awaited_once()


@pytest.mark.asyncio
async def test_like_unknown_status_is_not_resent():
    likes = object.__new__(HostLikes)
    likes.context = SimpleNamespace(companion_configuration={})
    likes._closed = False
    likes._allowed = AsyncMock(return_value=True)
    likes.actions = SimpleNamespace(run=AsyncMock(return_value={"state": "unknown"}))
    event = Event(group="")
    event.bot.send_like = AsyncMock()
    result = await likes.send(event, "12345")
    assert result["state"] == "unknown"
    event.bot.send_like.assert_not_awaited()
    likes.actions.run.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [0, 10])
async def test_daily_quota_is_completed_and_marks_event(confirmed):
    import astrbot.core.companion.likes_daily as module

    event = Event(group="")
    daily = object.__new__(HostLikesDaily)
    daily._closed = False
    daily._handler = AsyncMock()
    daily.cron = SimpleNamespace(
        _native_handlers={"likes.daily": daily._handler},
        add_native_job=AsyncMock(),
        add_recurring_native_job=AsyncMock(),
    )
    daily._configuration = lambda: {"enabled": True, "likes": {"subscribed_users": ["123"]}}
    daily.grants = SimpleNamespace(resolve_account=AsyncMock(return_value=(SimpleNamespace(meta=lambda: SimpleNamespace(id="qq")), "1")), prepare=AsyncMock(return_value=event))
    daily.likes = SimpleNamespace(send=AsyncMock(return_value={
        "state": "rejected",
        "confirmed": confirmed,
        "operations": [{"reason": "profile_like_quota"}],
    }))
    execution = SimpleNamespace(job_id="like-daily:" + __import__("hashlib").sha256(b"123").hexdigest()[:32], occurrence_id="o", started_at=datetime.now(UTC))
    token = module.native_execution.set(execution)
    try:
        outcome = await daily.dispatch(target_id="123")
    finally:
        module.native_execution.reset(token)
    # A confirmed cap is not a failed run, so cron never enters its failed
    # one-shot/catch-up path (including when zero likes were confirmed).
    assert outcome.state == "completed"
    assert outcome.retry_at is None
    assert outcome.error is None
    assert event.get_extra("_host_likes_quota_exhausted") is True
    daily.cron.add_native_job.assert_not_awaited()
    daily.cron.add_recurring_native_job.assert_not_awaited()
    daily.likes.send.assert_awaited_once_with(event, "123")


@pytest.mark.asyncio
async def test_daily_reconcile_skips_success_and_prunes_stale():
    import hashlib

    base = "like-daily:" + hashlib.sha256(b"123").hexdigest()[:32]
    recurring = SimpleNamespace(job_id=base, payload={"_native_handler": "likes.daily"}, status="scheduled", last_run_at=datetime.now(UTC), last_error=None)
    stale_id = base + ":2020-01-01"
    stale = SimpleNamespace(job_id=stale_id, payload={"_native_handler": "likes.daily"}, status="scheduled", last_run_at=None, last_error=None)
    cron = SimpleNamespace(db=SimpleNamespace(list_cron_jobs=AsyncMock(return_value=[recurring, stale])), update_job=AsyncMock(), add_recurring_native_job=AsyncMock(), add_native_job=AsyncMock(), delete_job=AsyncMock())
    daily = object.__new__(HostLikesDaily)
    daily._closed = False
    daily._lock = __import__("asyncio").Lock()
    daily._jobs = set()
    daily.cron = cron
    daily.timezone = UTC
    daily._account_manager = None
    daily._configuration = lambda: {"enabled": True, "likes": {"subscribed_users": ["123"]}}
    await daily.reconcile(recover=True)
    cron.add_native_job.assert_not_awaited()
    cron.delete_job.assert_awaited_once_with(stale_id, cancel_running=False)


@pytest.mark.parametrize("text,prefixes,expected", [
    ("画", (), None),
    ("画 猫", (), {"mode": "draw", "payload": "猫"}),
    ("!画猫", ("!",), None),
    (".画猫", (), None),
    ("?画猫", (), None),
    ("!cat", ("/",), None),
    ("cat", (), None),
])
def test_drawing_command_tightening(text, prefixes, expected):
    assert parse_command(text, prefixes=prefixes, allow_bare=True) == expected


def test_drawing_preset_collision_and_prefix_helper():
    assert parse_command("cat", allow_bare=True, configuration={"presets": [{"name": "cat", "prompt": "p"}]}) is None
    assert parse_command("cat 猫", allow_bare=True, configuration={"presets": [{"name": "cat", "prompt": "p"}]})["preset"] == "cat"
    assert is_reserved_drawing_prefix("!cat")
    assert is_reserved_drawing_prefix(".cat")
    assert not is_reserved_drawing_prefix("cat")
    with pytest.raises(ValueError):
        edit_presets({"presets": []}, "preset_add", "!cat:p", prefixes=("/",))


@pytest.mark.parametrize("text,valid", [
    ("1234567890123456789", True),
    ("123456789012345678", False),
    ("12345678901234567890", False),
    ("aweme_id=1234567890123456789", True),
    ("订单号 1234567890123456789", False),
])
def test_douyin_bare_id_tightened(text, valid):
    assert bool(parser_links(text)) is valid


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_reply_parse_disabled_cannot_be_bypassed_by_at(enabled, monkeypatch):
    parser = object.__new__(HostParser)
    parser._settings = lambda event: {
        "enable_reply_parse": enabled,
        "arbiter": False,
        "parsers_template": [{"__template_key": "bilibili"}],
    }
    links = parser_links("https://www.bilibili.com/video/BV1YJwWzyEM1")
    parser.quoted_links = AsyncMock(return_value=links)
    parser.context = object()
    parser._background = set()
    parser.parse_and_send = AsyncMock(return_value={"state": "acknowledged"})
    monkeypatch.setattr(
        "astrbot.core.external_parser.service.prepare_command_input",
        AsyncMock(return_value=object()),
    )
    monkeypatch.setattr(
        "astrbot.core.external_parser.service.active_event_registry",
        SimpleNamespace(register_background_task=lambda *_: None),
    )
    parser.sources = SimpleNamespace(_scope=lambda e: "s")
    parser._debounce = {}
    event = Event("@bot", [At(qq="1")])
    if enabled:
        assert await parser.observe(event) is True
        assert await event.get_extra("parser_auto_job")["task"] == {
            "state": "acknowledged"
        }
        parser.quoted_links.assert_awaited_once()
        parser.parse_and_send.assert_awaited_once()
        assert parser.parse_and_send.await_args.args[1] == links[0].url
    else:
        assert await parser.observe(event) is False
        parser.quoted_links.assert_not_awaited()
        parser.parse_and_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_reconcile_treats_naive_utc_last_run_at_as_local_today(monkeypatch):
    import hashlib
    from zoneinfo import ZoneInfo
    import astrbot.core.companion.likes_daily as module

    tz = ZoneInfo("Asia/Shanghai")
    # 2026-12-16 00:00:00+08:00 == 2026-12-15 16:00:00 UTC (stored naive in SQLite).
    naive_utc_run = datetime(2026, 12, 15, 16, 0, 0)
    fixed_now = datetime(2026, 12, 15, 16, 30, 0, tzinfo=UTC)  # 00:30+08:00 on 2026-12-16

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(module, "datetime", FixedDateTime)

    base = "like-daily:" + hashlib.sha256(b"123").hexdigest()[:32]
    recurring = SimpleNamespace(
        job_id=base,
        payload={"_native_handler": "likes.daily"},
        status="completed",
        last_run_at=naive_utc_run,
        last_error=None,
    )
    cron = SimpleNamespace(
        db=SimpleNamespace(list_cron_jobs=AsyncMock(return_value=[recurring])),
        update_job=AsyncMock(),
        add_recurring_native_job=AsyncMock(),
        add_native_job=AsyncMock(),
        delete_job=AsyncMock(),
    )
    daily = object.__new__(HostLikesDaily)
    daily._closed = False
    daily._lock = __import__("asyncio").Lock()
    daily._jobs = set()
    daily.cron = cron
    daily.timezone = tz
    daily._account_manager = None
    daily._configuration = lambda: {"enabled": True, "likes": {"subscribed_users": ["123"]}}

    await daily.reconcile(recover=True)
    cron.add_native_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_catchup_completion_prevents_restart_replay(monkeypatch):
    import hashlib
    from zoneinfo import ZoneInfo
    import astrbot.core.companion.likes_daily as module

    tz = ZoneInfo("Asia/Shanghai")
    fixed_now = datetime(2026, 12, 16, 4, 0, 0, tzinfo=UTC)  # 12:00+08:00 on 2026-12-16

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(module, "datetime", FixedDateTime)

    base = "like-daily:" + hashlib.sha256(b"123").hexdigest()[:32]
    today_id = f"{base}:2026-12-16"
    recurring = SimpleNamespace(
        job_id=base,
        payload={"_native_handler": "likes.daily", "target_id": "123"},
        status="scheduled",
        last_run_at=datetime(2026, 12, 14, 16, 0, 0),  # yesterday
        last_error=None,
    )

    async def fake_update_job(job_id, **kwargs):
        if job_id == base and "payload" in kwargs:
            recurring.payload = kwargs["payload"]

    cron = SimpleNamespace(
        _native_handlers={},
        db=SimpleNamespace(
            get_cron_job=AsyncMock(return_value=recurring),
            list_cron_jobs=AsyncMock(return_value=[recurring]),
        ),
        update_job=AsyncMock(side_effect=fake_update_job),
        add_recurring_native_job=AsyncMock(),
        add_native_job=AsyncMock(),
        delete_job=AsyncMock(),
    )
    event = Event(group="")
    daily = object.__new__(HostLikesDaily)
    daily._closed = False
    daily._lock = __import__("asyncio").Lock()
    daily._jobs = set()
    daily._handler = daily.dispatch
    cron._native_handlers["likes.daily"] = daily._handler
    daily.cron = cron
    daily.timezone = tz
    daily._account_manager = None
    daily._configuration = lambda: {"enabled": True, "likes": {"subscribed_users": ["123"]}}
    daily.grants = SimpleNamespace(
        resolve_account=AsyncMock(return_value=(SimpleNamespace(meta=lambda: SimpleNamespace(id="qq")), "1")),
        prepare=AsyncMock(return_value=event),
    )
    daily.likes = SimpleNamespace(send=AsyncMock(return_value={
        "state": "rejected",
        "confirmed": 0,
        "operations": [{"reason": "profile_like_quota"}],
    }))

    execution = SimpleNamespace(job_id=today_id, occurrence_id="occ", started_at=fixed_now)
    token = module.native_execution.set(execution)
    try:
        outcome = await daily.dispatch(target_id="123")
    finally:
        module.native_execution.reset(token)

    assert outcome.state == "completed"
    assert recurring.payload["last_completed_date"] == "2026-12-16"

    # After CronJobManager deletes the run_once catch-up job, a restart reconcile() must not re-add it.
    await daily.reconcile(recover=True)
    cron.add_native_job.assert_not_awaited()


def test_addresses_cat_ignores_angel_eye_non_speaker_supplements():
    from astrbot.core.companion.participation import addresses_cat

    assert addresses_cat("猫猫在吗") is True
    assert addresses_cat("[引用目标]\n[回复消息ID:1]\n[语音转写（已成功识别）]\n猫猫在吗") is True
    assert addresses_cat("哈哈\n[引用目标]\n[回复消息ID:1]\n[引用消息正文]\n喂，猫猫") is False
    assert addresses_cat("[消息自带内容补充]\n[JSON卡片：测试，猫猫]") is False
