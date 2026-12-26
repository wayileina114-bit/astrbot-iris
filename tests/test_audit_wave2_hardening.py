"""Wave 2 regression tests for companion, plugins, schedulers, and external protocols."""

import asyncio
import hashlib
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from aiocqhttp.exceptions import ActionFailed

from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.group_signin import HostGroupSignin
from astrbot.core.companion.likes import HostLikes
from astrbot.core.companion.likes_daily import HostLikesDaily
from astrbot.core.companion.participation import strip_non_speaker_supplements
from astrbot.core.cron.manager import CronJobManager
from astrbot.core.external_pixiv.selection_state import PixivSelectionState


class _FakeEvent:
    def __init__(self, group="", sender="10001", self_id="99999"):
        self._group = group
        self._sender = sender
        self._self = self_id
        self.unified_msg_origin = f"qq:{'group' if group else 'friend'}:{group or sender}"
        self.bot = SimpleNamespace()
        self._extras = {}

    def get_group_id(self):
        return self._group

    def get_sender_id(self):
        return self._sender

    def get_self_id(self):
        return self._self

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)


def test_strip_non_speaker_supplements_keeps_voice_transcript():
    raw = (
        "喵喵画一只橘猫\n"
        "[引用目标]\n12345 的历史消息\n"
        "[消息自带内容补充]\n群公告卡片摘要\n"
        "[语音转写（已成功识别）]\n帮我画星空"
    )
    cleaned = strip_non_speaker_supplements(raw)
    assert "历史消息" not in cleaned
    assert "群公告卡片摘要" not in cleaned
    assert "喵喵画一只橘猫" in cleaned
    assert "帮我画星空" in cleaned
    assert strip_non_speaker_supplements(None) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_likes", "expected_times"),
    [
        (10, [10]),
        (25, [10, 10, 5]),
        (50, [10, 10, 10, 10, 10]),
    ],
)
async def test_host_likes_batches_match_daily_target(target_likes, expected_times):
    likes = object.__new__(HostLikes)
    likes.context = SimpleNamespace(
        companion_configuration={"likes": {"daily_target_likes": target_likes}}
    )
    likes._closed = False
    likes._allowed = AsyncMock(return_value=True)

    async def run(event, prepared, namespace, request, perform, **kwargs):
        return await perform()

    likes.actions = SimpleNamespace(run=run)
    event = _FakeEvent()
    calls = []

    async def send_like(*, user_id, times, self_id):
        calls.append(times)

    event.bot.send_like = send_like
    result = await likes.send(event, "12345")
    assert result["state"] == "acknowledged"
    assert result["confirmed"] == sum(expected_times)
    assert calls == expected_times


@pytest.mark.asyncio
async def test_likes_daily_reconcile_resumes_paused_today_and_passes_timezone():
    tz = ZoneInfo("Asia/Shanghai")
    base = "like-daily:" + hashlib.sha256(b"123").hexdigest()[:32]
    today = datetime.now(tz).date().isoformat()
    today_id = f"{base}:{today}"
    recurring = SimpleNamespace(
        job_id=base,
        payload={"_native_handler": "likes.daily"},
        status="scheduled",
        last_run_at=None,
        last_error=None,
        enabled=True,
    )
    paused_today = SimpleNamespace(
        job_id=today_id,
        payload={"_native_handler": "likes.daily"},
        status="paused",
        last_run_at=None,
        last_error=None,
        enabled=False,
    )
    cron = SimpleNamespace(
        db=SimpleNamespace(list_cron_jobs=AsyncMock(return_value=[recurring, paused_today])),
        update_job=AsyncMock(),
        add_recurring_native_job=AsyncMock(),
        add_native_job=AsyncMock(),
        delete_job=AsyncMock(),
    )
    daily = object.__new__(HostLikesDaily)
    daily._closed = False
    daily._lock = asyncio.Lock()
    daily._jobs = set()
    daily.cron = cron
    daily.timezone = tz
    daily._account_manager = None
    daily._configuration = lambda: {"enabled": True, "likes": {"subscribed_users": ["123"]}}

    await daily.reconcile(recover=True)

    cron.add_native_job.assert_not_awaited()
    assert any(
        call.args[0] == base and call.kwargs.get("timezone") == "Asia/Shanghai"
        for call in cron.update_job.await_args_list
    )
    assert any(
        call.args[0] == today_id
        and call.kwargs.get("enabled") is True
        and call.kwargs.get("status") == "scheduled"
        for call in cron.update_job.await_args_list
    )


@pytest.mark.asyncio
async def test_group_signin_reads_action_failed_result_and_logs_warning(caplog):
    signin = object.__new__(HostGroupSignin)
    signin.context = SimpleNamespace(companion_configuration={})
    signin._closed = False
    signin._allowed = AsyncMock(return_value=True)

    async def run(event, prepared, namespace, request, perform, **kwargs):
        return await perform()

    signin.actions = SimpleNamespace(run=run)
    event = _FakeEvent(group="88888")

    class _CompatActionFailed(ActionFailed):
        def __init__(self, result):
            self.result = result

    event.bot.call_action = AsyncMock(
        side_effect=_CompatActionFailed({"retcode": 1205})
    )
    caplog.set_level(logging.WARNING)
    result = await signin.send(event, "88888")
    assert result["state"] == "rejected"
    assert result["retcode"] == 1205
    assert "send_group_sign failed" in caplog.text


def test_listen_music_group_llm_search_respects_sender_ownership():
    if not (Path(__file__).resolve().parents[1] / "data/plugins/astrbot_plugin_listen_music").is_dir():
        pytest.skip("The optional music plugin is not bundled in the public distribution")
    from data.plugins.astrbot_plugin_listen_music.core.media import (
        FfmpegUnavailableError,
        MediaStore,
    )
    from data.plugins.astrbot_plugin_listen_music.main import ListenMusicPlugin

    plugin = object.__new__(ListenMusicPlugin)
    plugin._llm_searches = {}
    lease = plugin._begin_llm_search("qq:group:100", requester_id="userA")

    other_user_event = _FakeEvent(group="100", sender="userB")
    plugin._clear_llm_search("qq:group:100", other_user_event)
    assert plugin._llm_searches.get("qq:group:100") is lease

    owner_event = _FakeEvent(group="100", sender="userA")
    plugin._clear_llm_search("qq:group:100", owner_event)
    assert "qq:group:100" not in plugin._llm_searches

    async def _check_ffmpeg():
        store = object.__new__(MediaStore)
        store._ffmpeg_path = None
        store._media_dir = Path(".")
        with pytest.raises(FfmpegUnavailableError):
            await store._remux_to_m4a(Path("in.m4s"), "tok")

    asyncio.run(_check_ffmpeg())


@pytest.mark.asyncio
async def test_pixiv_settle_force_release_allows_cleanup_after_auth_revoked():
    row = SimpleNamespace(state="claimed", updated_at=0.0)
    db_session = SimpleNamespace(
        get=AsyncMock(return_value=row),
        add=MagicMock(),
        execute=AsyncMock(),
        commit=AsyncMock(),
    )

    @asynccontextmanager
    async def get_db():
        yield db_session

    service = SimpleNamespace(
        _authorize=AsyncMock(return_value=False),
        sources=SimpleNamespace(
            _scope=lambda _e: "scope1",
            database=SimpleNamespace(get_db=get_db),
        ),
    )
    state = PixivSelectionState(service)
    state._valid_prepared = lambda _e, _p: True

    denied = await state.settle(_FakeEvent(), object(), "req1", "item1", "failed")
    assert denied == {"state": "permission_denied"}
    assert row.state == "claimed"

    released = await state.settle(
        _FakeEvent(), object(), "req1", "item1", "failed", force_release=True
    )
    assert released == {"state": "failed"}
    assert row.state == "failed"


@pytest.mark.asyncio
async def test_actions_recover_failure_keeps_recovered_false_and_cron_tracks_bg_tasks():
    @asynccontextmanager
    async def failing_db():
        raise RuntimeError("db offline")
        yield

    actions = object.__new__(HostActions)
    actions._recovery_lock = asyncio.Lock()
    actions._recovered = False
    actions.database = SimpleNamespace(AsyncSessionLocal=failing_db)

    with pytest.raises(RuntimeError):
        await actions.recover()
    assert actions._recovered is False

    mgr = CronJobManager(SimpleNamespace(update_cron_job=AsyncMock()))
    mgr._started = True
    mgr.scheduler = SimpleNamespace(running=True, add_job=MagicMock())
    mgr._build_trigger = lambda _job: "trigger"
    mgr._get_next_run_time = lambda _job_id: None
    job = SimpleNamespace(job_id="job-1")
    mgr._schedule_job(job)
    assert len(mgr._bg_tasks) == 1
    await asyncio.gather(*list(mgr._bg_tasks), return_exceptions=True)
    assert len(mgr._bg_tasks) == 0
