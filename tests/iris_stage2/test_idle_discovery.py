"""Offline checks for idle discovery and the empty safety policy."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event, text

from astrbot.core.companion.diary import DiaryService
from astrbot.core.db.po import CompanionHead
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.pipeline.content_safety_check.stage import ContentSafetyCheckStage
from astrbot.core.pipeline.content_safety_check.strategies.strategy import (
    StrategySelector,
)


@pytest.mark.asyncio
async def test_empty_policy_never_extracts_input_or_dispatches(monkeypatch):
    stage = ContentSafetyCheckStage()
    stage.strategy_selector = StrategySelector(
        {"internal_keywords": {"enable": False}, "baidu_aip": {"enable": False}}
    )
    monkeypatch.setattr("asyncio.to_thread", Mock(side_effect=AssertionError))
    for check in (None, "outgoing"):
        assert [result async for result in stage.process(object(), check)] == []


@pytest.mark.asyncio
async def test_owner_discovery_refreshes_after_revocation_and_config_change(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "idle.db"))
    identity = {"owner_ids": ["200"]}
    context = SimpleNamespace(companion_configuration={"identity": identity})
    diary = DiaryService(SimpleNamespace(database=db, context=context))
    domain = '["aiocqhttp","default","100","test","FriendMessage","200"]'
    scans = []

    @event.listens_for(db.engine.sync_engine, "before_cursor_execute")
    def count_scans(conn, cursor, statement, params, ctx, many):
        if "SELECT DISTINCT companion_heads.domain" in statement:
            scans.append(1)

    try:
        assert await diary.find_owner_diary_domains() == []
        assert await diary.find_owner_diary_domains() == []
        assert len(scans) == 1
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain=domain, kind="reflection", entry_id="m", revision=1
                )
            )
            await session.commit()
        rows = await diary.find_owner_diary_domains()
        assert rows == [domain]
        rows.clear()
        assert await diary.find_owner_diary_domains() == [domain]
        assert len(scans) == 2
        identity["owner_ids"] = ["201"]
        assert await diary.find_owner_diary_domains() == []
        identity["owner_ids"] = ["200"]
        assert await diary.find_owner_diary_domains() == [domain]
        async with db.get_db() as session:
            await session.execute(text("UPDATE companion_heads SET allowed=0"))
            await session.commit()
        assert await diary.find_owner_diary_domains() == []
        async with db.get_db() as session:
            await session.execute(text("DROP TABLE _companion_authority_stamp"))
            await session.commit()
        before = len(scans)
        for _ in range(2):
            assert await diary.find_owner_diary_domains() == []
        assert len(scans) == before + 2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_owner_activity_version_and_time_guards(tmp_path):
    import json

    from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
    from astrbot.core.db.po import SourceHead, SourceRevision

    db = SQLiteDatabase(str(tmp_path / "clocks.db"))
    schedule = HostProactiveSchedule(
        SimpleNamespace(companion=SimpleNamespace(database=db))
    )
    scans = []

    @event.listens_for(db.engine.sync_engine, "before_cursor_execute")
    def count(conn, cursor, statement, params, ctx, many):
        if "max(CASE" in statement and "source_heads" in statement:
            scans.append(1)

    async def insert(sender, ts):
        async with db.get_db() as session:
            scope = json.dumps(["aiocqhttp", "default", "100", "FriendMessage", sender])
            key = {"scope": scope, "source_id": str(ts), "revision": "v1"}
            session.add(SourceHead(**key))
            session.add(
                SourceRevision(
                    **key,
                    content=json.dumps(
                        {
                            "source_kind": "platform_message",
                            "occurred_at": ts,
                            "sender_id": sender,
                        }
                    ),
                )
            )
            await session.commit()

    try:
        when = schedule._last_owner_inbound
        await insert("200", 100)
        await insert("200", 120)
        assert await when(110, {"200"}) == 100
        assert await when(119, {"200"}) == 100
        assert len(scans) == 1
        assert await when(120, {"200"}) == 120
        assert await when(110, {"200"}) == 100
        assert await when(110, {"201"}) is None
        await insert("201", 105)
        assert await when(110, {"201"}) == 105
        async with db.get_db() as session:
            await session.execute(text("UPDATE source_heads SET allowed=0"))
            await session.commit()
        assert await when(110, {"201"}) is None
        assert len(scans) == 6
    finally:
        await db.close()
