"""Regression tests for the host's idle consolidation scan."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import text

from astrbot.core.companion.consolidation_schedule import HostConsolidationSchedule
from astrbot.core.companion.input_journal import HostInputJournal
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.db.po import CompanionHead, SourceHead, SourceRevision
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.source_manager import SourceManager

DOMAIN = '["aiocqhttp","default","100","test","FriendMessage","200"]'


@pytest.fixture
def tick():
    summary = {"enabled": True, "trigger_interval_minutes": 60}
    memory = {"memory_summary": summary, "memory_capture": {}}
    pending = [
        {"domain": DOMAIN, "pending": 2, "oldest_at": 1000.0, "newest_at": 1050.0}
    ]
    scan = AsyncMock(return_value=pending)
    diary = AsyncMock(return_value=[])
    context = SimpleNamespace(
        companion_configuration={"memory": memory},
        companion=SimpleNamespace(
            consolidator=SimpleNamespace(pending_summary=scan),
            journal=SimpleNamespace(find_owner_diary_domains=diary),
        ),
    )
    clock = Mock(return_value=1100.0)
    schedule = HostConsolidationSchedule(context, clock=clock)
    schedule._database_fingerprint = AsyncMock(return_value=(1, 2, 3))
    schedule._run_domain = AsyncMock(return_value=None)
    return SimpleNamespace(
        schedule=schedule, clock=clock, scan=scan, diary=diary, config=summary
    )


@pytest.mark.asyncio
async def test_idle_ticks_recheck_at_deadline_and_defer_active_runner(tick):
    schedule = tick.schedule
    for now in (1100, 1160, 1220, 1280, 4599.99):
        tick.clock.return_value = now
        assert await schedule.run_once() == []
    tick.scan.assert_awaited_once()
    assert tick.diary.await_count == 5
    schedule._run_domain.assert_not_awaited()

    tick.clock.return_value = 4600
    schedule._domain_has_active_runner = Mock(return_value=True)
    await schedule.run_once()
    schedule._run_domain.assert_not_awaited()
    schedule._domain_has_active_runner.return_value = False
    await schedule.run_once()
    schedule._run_domain.assert_awaited_once()
    assert schedule._run_domain.await_args.args[0] == DOMAIN
    assert tick.scan.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,config,deadline",
    [
        ({"cooldown_until": 1400}, {"trigger_event_count": 2}, 1400),
        ({"last_success_at": 1090}, {"min_events": 2}, 4690),
        ({"cooldown_until": 1500, "last_success_at": 1090}, {}, 4690),
        ({"last_success_at": 500}, {}, 4600),
    ],
)
async def test_deadlines_preserve_cooldowns_and_last_success(
    tick, state, config, deadline
):
    schedule = tick.schedule
    schedule._domain_state[DOMAIN] = state
    tick.config.update(config)
    await schedule.run_once()
    tick.clock.return_value = deadline - 0.01
    await schedule.run_once()
    tick.scan.assert_awaited_once()
    schedule._run_domain.assert_not_awaited()
    tick.clock.return_value = deadline
    await schedule.run_once()
    assert tick.scan.await_count == 2
    schedule._run_domain.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setting,value",
    [("min_events", 2), ("trigger_event_count", 2), ("trigger_interval_minutes", 1)],
)
async def test_live_threshold_change_takes_effect_without_new_writes(
    tick, setting, value
):
    await tick.schedule.run_once()
    tick.config[setting] = value
    await tick.schedule.run_once()
    tick.schedule._run_domain.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_runs_bypass_idle_state_and_diary_can_still_complete(tick):
    schedule = tick.schedule
    await schedule.run_once()
    await schedule.run_once(domains={"other"})
    await schedule.run_once(force=True)
    assert tick.scan.await_count == 3
    schedule._run_domain.assert_awaited_once()
    await schedule.run_once()
    tick.diary.return_value = [DOMAIN]
    schedule._run_missing_diary = AsyncMock(
        return_value={"domain": DOMAIN, "state": "completed"}
    )
    tick.clock.return_value = 1200
    result = await schedule.run_once()
    assert result == [{"domain": DOMAIN, "state": "completed"}]
    assert tick.scan.await_count == 4
    tick.diary.return_value = []
    await schedule.run_once()
    assert tick.scan.await_count == 5


@pytest.mark.asyncio
async def test_activity_during_scan_cannot_be_lost_to_an_idle_result(tick):
    started, release = asyncio.Event(), asyncio.Event()

    async def scan():
        started.set()
        await release.wait()
        return tick.scan.return_value

    tick.scan.side_effect = scan
    schedule = tick.schedule
    first = asyncio.create_task(schedule.run_once())
    await asyncio.wait_for(started.wait(), 2)
    schedule.notify_activity(DOMAIN)
    second = asyncio.create_task(schedule.run_once())
    release.set()
    await asyncio.gather(first, second)
    await schedule.run_once()
    assert tick.scan.await_count == 2


@pytest.mark.asyncio
async def test_notification_during_fingerprint_and_unreadable_versions(tick):
    schedule = tick.schedule
    await schedule.run_once()

    async def notify():
        schedule.notify_activity()
        return (1, 2, 3)

    schedule._database_fingerprint.side_effect = notify
    await schedule.run_once()
    assert tick.scan.await_count == 2
    schedule._database_fingerprint.side_effect = None
    schedule._database_fingerprint.return_value = None
    await schedule.run_once()
    await schedule.run_once()
    assert tick.scan.await_count == 4


@pytest.mark.asyncio
async def test_failed_scan_cannot_publish_or_reuse_stale_idle_state(tick):
    schedule = tick.schedule
    await schedule.run_once()
    tick.clock.return_value = 4600
    tick.scan.side_effect = RuntimeError("interrupted")
    with pytest.raises(RuntimeError):
        await schedule.run_once()
    tick.scan.side_effect = None
    tick.scan.return_value = []
    await schedule.run_once()
    schedule._run_domain.assert_not_awaited()
    await schedule.run_once()
    assert tick.scan.await_count == 3


@pytest.mark.asyncio
async def test_earliest_deadline_rechecks_all_domains_and_not_stale_counts(tick):
    other = {"domain": "second", "pending": 1, "oldest_at": 800.0}
    tick.scan.return_value.append(other)
    await tick.schedule.run_once()
    tick.clock.return_value = 4399
    await tick.schedule.run_once()
    tick.scan.assert_awaited_once()
    # The next full scan finds that the oldest item has already been reviewed.
    tick.scan.return_value = [tick.scan.return_value[0]]
    tick.clock.return_value = 4400
    await tick.schedule.run_once()
    assert tick.scan.await_count == 2
    tick.schedule._run_domain.assert_not_awaited()
    tick.clock.return_value = 4600
    await tick.schedule.run_once()
    tick.schedule._run_domain.assert_awaited_once()
    assert tick.schedule._run_domain.await_args.args[0] == DOMAIN


@pytest.mark.asyncio
async def test_close_cancels_an_inflight_wakeup_without_scheduling_work(tick):
    started = asyncio.Event()

    async def wait_for_scan():
        started.set()
        await asyncio.Event().wait()

    tick.scan.side_effect = wait_for_scan
    await tick.schedule.initialize()
    try:
        tick.schedule.notify_activity(DOMAIN)
        await asyncio.wait_for(started.wait(), 2)
    finally:
        await tick.schedule.close()
    assert not tick.schedule.active
    assert await tick.schedule.run_once(force=True) == []
    tick.scan.assert_awaited_once()
    tick.schedule._run_domain.assert_not_awaited()
    tick.diary.assert_not_awaited()


@pytest_asyncio.fixture
async def backlog(tick, tmp_path):
    db = SQLiteDatabase(str(tmp_path / "backlog.db"))
    context = tick.schedule.context
    context.sources = SourceManager(db)
    context.companion = companion = CompanionManager(context)
    journal = HostInputJournal(SimpleNamespace(context=context))
    companion.journal.find_owner_diary_domains = tick.diary
    tick.scan = AsyncMock(wraps=companion.consolidator.pending_summary)
    companion.consolidator.pending_summary = tick.scan
    tick.schedule = HostConsolidationSchedule(context, clock=tick.clock)
    tick.schedule._run_domain = AsyncMock(return_value=None)
    scope = '["aiocqhttp","default","100","FriendMessage","200"]'
    native = json.dumps(["native_input", scope], separators=(",", ":"))
    head = CompanionHead(domain=native, kind="accepted_input", entry_id="i", revision=0)
    source = SourceHead(scope=scope, source_id="first", revision="v1")

    async def append(state, *, admission_kind="direct"):
        async with db.get_db() as session:
            await journal._append(
                session,
                head,
                {
                    "scope": scope,
                    "state": state,
                    "admission_kind": admission_kind,
                    "transport_state": "not_submitted" if state == "observed" else None,
                },
                '[{"message_id":"first","revision":"v1"}]',
            )
            await session.commit()

    try:
        async with db.get_db() as session:
            session.add(
                CompanionHead(domain=DOMAIN, kind="memory", entry_id="m", revision=1)
            )
            session.add(source)
            session.add(
                SourceRevision(
                    scope=scope,
                    source_id="first",
                    revision="v1",
                    content=json.dumps(
                        {
                            "source_kind": "platform_message",
                            "sender_id": "200",
                            "text": "hello",
                        }
                    ),
                )
            )
            await session.commit()
        tick.db, tick.source, tick.append = db, source, append
        yield tick
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_real_input_append_and_review_invalidate_without_notifications(backlog):
    schedule = backlog.schedule
    await backlog.append("accepted")
    await schedule.run_once()
    await schedule.run_once()
    backlog.scan.assert_awaited_once()

    # The journal deliberately bypasses the authority triggers.
    await backlog.append("completed")
    for _ in range(5):
        await schedule.run_once()
    assert backlog.scan.await_count == 2
    schedule._run_domain.assert_not_awaited()

    async with backlog.db.get_db() as session:
        session.add(
            CompanionHead(
                domain=DOMAIN, kind="memory_reviewed", entry_id="first:v1", revision=1
            )
        )
        await session.commit()
    await schedule.run_once()
    await schedule.run_once()
    assert backlog.scan.await_count == 3


@pytest.mark.asyncio
async def test_in_place_revocation_and_clean_source_insert_change_eligibility(backlog):
    schedule = backlog.schedule
    await backlog.append("completed")
    await schedule.run_once()
    async with backlog.db.get_db() as session:
        backlog.source.allowed = False
        session.add(backlog.source)
        await session.commit()
    await schedule.run_once()
    assert backlog.scan.await_count == 2
    backlog.config["trigger_event_count"] = 1
    await schedule.run_once()
    schedule._run_domain.assert_not_awaited()
    async with backlog.db.get_db() as session:
        backlog.source.allowed = True
        session.add(backlog.source)
        await session.commit()
    await schedule.run_once()
    schedule._run_domain.assert_awaited_once()

    async with backlog.db.get_db() as session:
        await session.delete(backlog.source)
        await session.commit()
    await schedule.run_once()
    await schedule.run_once()
    # A clean source insert only advances the all-scopes stamp.
    async with backlog.db.get_db() as session:
        session.add(
            SourceHead(scope=backlog.source.scope, source_id="first", revision="v1")
        )
        await session.commit()
    await schedule.run_once()
    assert schedule._run_domain.await_count == 2


@pytest.mark.asyncio
async def test_live_capture_filters_invalidate_an_empty_result(backlog):
    await backlog.append("completed")
    schedule = backlog.schedule
    backlog.config["trigger_event_count"] = 1
    capture = schedule.context.companion_configuration["memory"]["memory_capture"]
    for key, disabled, enabled in (
        ("capture_min_chars", 6, 2),
        ("capture_user_messages", "false", "true"),
        ("enabled", False, True),
    ):
        schedule._run_domain.reset_mock()
        capture[key] = disabled
        await schedule.run_once()
        await schedule.run_once()
        schedule._run_domain.assert_not_awaited()
        capture[key] = enabled
        await schedule.run_once()
        schedule._run_domain.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_stamp_falls_back_to_full_scans(backlog):
    await backlog.schedule.run_once()
    async with backlog.db.get_db() as session:
        await session.execute(
            text("DELETE FROM _companion_scope_stamp WHERE scope='__all__'")
        )
        await session.commit()
    await backlog.schedule.run_once()
    await backlog.schedule.run_once()
    assert backlog.scan.await_count == 3


@pytest.mark.asyncio
async def test_only_unsubmitted_group_observation_can_reuse_idle_scan(backlog):
    schedule = backlog.schedule
    await backlog.append("accepted", admission_kind="group")
    await schedule.run_once()
    await backlog.append("observed", admission_kind="group")
    await schedule.run_once()
    backlog.scan.assert_awaited_once()
    await backlog.append("completed", admission_kind="group")
    await schedule.run_once()
    assert backlog.scan.await_count == 2
    await backlog.append("observed", admission_kind="group")
    await schedule.run_once()
    assert backlog.scan.await_count == 3
    await backlog.append("accepted")
    await schedule.run_once()
    await backlog.append("observed")
    await schedule.run_once()
    assert backlog.scan.await_count == 5
