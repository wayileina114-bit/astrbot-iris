"""Model-boundary checks for owner plans under storage delay and revocation."""

import asyncio
import json
import time

import pytest

from astrbot.core.companion import proactive_schedule as schedule
from astrbot.core.companion.life import list_life_entries
from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot, dialogue_transport
from tests.iris_stage2.test_live_autonomy_recovery import seed_owner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "slow",
        "alone",
        "busy",
        "error",
        "changed",
        "recheck",
        "quiet",
        "silent",
        "pool",
        "detached",
        "no_diary",
        "recover",
        "lost_guard",
        "native",
        "rotate",
        "preflight_busy",
    ],
)
async def test_private_plan_pressure(tmp_path, monkeypatch, case):
    async with dialogue_transport(tmp_path, monkeypatch) as t:
        tool = next(x for x in t.plugin.tools if x.name == "memory_companion_thread")

        async def create(runner):
            await tool.handler(
                runner.run_context.context.event,
                action="create",
                text="PERSONAL_PEAR",
                origin_kind="self_originated",
            )

        await t.speak(745, "wait", "", on_tool=create)
        now = time.time() + 600
        bot = OfflineOneBot(tmp_path)
        scheduler = bot.attach(t.ctx.companion, lambda: now)
        try:
            await seed_owner(scheduler, now)
            calls = []
            reads = []
            original = t.ctx.companion.intentions.planning_threads
            if case == "no_diary":

                async def no_domains():
                    raise AssertionError("Should not scan historical diary domains")

                monkeypatch.setattr(
                    t.ctx.companion.journal, "find_owner_diary_domains", no_domains
                )
            if case == "detached":
                monkeypatch.setattr(bot, "_wsr_api_clients", {})

            async def read(*args, **kwargs):
                reads.append(1)
                if case == "slow" or (case == "recheck" and len(reads) > 1):
                    await asyncio.sleep(0.55)
                if case == "pool" and len(reads) == 1:
                    from contextlib import AsyncExitStack

                    engine = t.ctx.companion.database.engine
                    async with AsyncExitStack() as stack:
                        for _ in range(engine.pool.size()):
                            await stack.enter_async_context(engine.connect())

                        async def release():
                            await asyncio.sleep(0.55)
                            await stack.aclose()

                        unlock = asyncio.create_task(release())
                        try:
                            return await original(*args, **kwargs)
                        finally:
                            await unlock
                if case == "preflight_busy" and len(reads) == 3:
                    raise TimeoutError("preflight")
                if (
                    case == "recover"
                    and len(reads) == 1
                    or case == "lost_guard"
                    and len(reads) == 2
                ):
                    raise TimeoutError("temporary")
                if case == "busy":
                    await asyncio.sleep(10)
                if case == "error":
                    raise RuntimeError("test storage failure")
                items = await original(*args, **kwargs)
                if case == "changed":
                    t.ctx.companion_configuration["identity"]["owner_ids"] = ["99999"]
                return items

            monkeypatch.setattr(t.ctx.companion.intentions, "planning_threads", read)
            if case in {"alone", "quiet"}:
                original_load = schedule.load_life_wake_inputs

                async def no_other_cues(*a, **kw):
                    life, state = await original_load(*a, **kw)
                    assert state["owner_domain"]
                    for key in (
                        "owner_private_context",
                        "private_owner_cues",
                        "recent_owner_cues",
                        "private_timeline",
                        "private_life_state",
                        "_shared_scenes",
                        "_review_public_scene",
                    ):
                        state.pop(key, None)
                    return life, state

                monkeypatch.setattr(schedule, "load_life_wake_inputs", no_other_cues)
            monkeypatch.setattr(
                scheduler,
                "_quiet_end",
                lambda *a: now + 600 if case == "quiet" else None,
            )

            async def model(**kw):
                data = json.loads(kw["prompt"])
                calls.append(data)
                if case == "silent":
                    return json.dumps({"action": "stay_silent"})
                return json.dumps(
                    {
                        "action": "live_activity",
                        "life_state": {
                            "current_activity": "在画青梅"
                            if "personal_threads" in data
                            else "洗画笔",
                            "location": "画室",
                        },
                    }
                )

            scheduler._llm_call = model
            if case in {"native", "rotate", "preflight_busy"}:
                from types import SimpleNamespace

                from astrbot.core.provider.entities import LLMResponse
                from astrbot.core.star.context import Context

                provider = t.ctx.get_provider_by_id("offline")
                assert provider is not None

                async def endpoint(**kw):
                    return LLMResponse(
                        role="assistant", completion_text=await model(**kw)
                    )

                async def lookup(pid):
                    assert pid == "offline"
                    if case == "rotate" and calls:
                        t.ctx.companion_configuration["identity"]["owner_ids"] = [
                            "99999"
                        ]
                    return provider

                provider.text_chat = endpoint
                scheduler._llm_call = None
                t.ctx.provider_manager = SimpleNamespace(get_provider_by_id=lookup)
                t.ctx.llm_generate = Context.llm_generate.__get__(t.ctx)
            outcome = await scheduler.run_once(force=True)
            if case == "detached":
                assert "PERSONAL_PEAR" not in str(calls)
                return
            if case in {"recover", "lost_guard"}:
                assert outcome == "private_plan_deferred"
                assert "PERSONAL_PEAR" not in str(calls)
                calls.clear()
                retry = await scheduler._state()
                assert retry["last_outcome"] == "private_plan_deferred"
                assert retry["next_think_at"] > now
                assert await scheduler.run_once() == "waiting"
                now = retry["next_think_at"] + 1
                outcome = await scheduler.run_once()
            rows = await list_life_entries(
                t.ctx.companion.database, include_owner_scene=True
            )
            assert not bot.sends
            if case == "silent":
                assert (
                    len(calls) == 2
                    and "PERSONAL_PEAR" not in str(calls[0])
                    and "PERSONAL_PEAR" in str(calls[1])
                )
                assert "在画青梅" not in str(rows) and "洗画笔" not in str(rows)
                return
            assert reads
            if case in {"busy", "error", "changed", "rotate", "preflight_busy"}:
                assert len(calls) <= 1 and "PERSONAL_PEAR" not in str(calls)
                assert "在画青梅" not in str(rows) and "洗画笔" not in str(rows)
                if case not in {"changed", "rotate"}:
                    assert outcome == "private_plan_deferred"
                return
            assert len(calls) == (1 if case == "quiet" else 2)
            assert "PERSONAL_PEAR" not in str(calls[:-1])
            assert calls[-1]["personal_threads"] == [
                {"text": "PERSONAL_PEAR", "scope_tag": "self_private"}
            ]
            assert "在画青梅" in str(rows), outcome
        finally:
            await scheduler.close()


@pytest.mark.asyncio
async def test_private_plan_source_query_count(tmp_path, monkeypatch):
    from sqlalchemy import event

    from astrbot.core.source_manager import SourceObservation

    async with dialogue_transport(tmp_path, monkeypatch) as t:
        tool = next(x for x in t.plugin.tools if x.name == "memory_companion_thread")
        scopes = []

        async def create(runner):
            ev = runner.run_context.context.event
            scopes.append((t.sources._scope(ev), t.ctx.companion.domain(ev)))
            await tool.handler(ev, action="create", text=f"PLAN_{len(scopes)}")

        for i in range(6):
            await t.speak(610 + i, "wait", "", on_tool=create)
        assert len(scopes) == 6
        scope, domain = scopes[0]
        bot = OfflineOneBot(tmp_path)
        now = time.time() + 600
        planner = bot.attach(t.ctx.companion, lambda: now)
        try:
            await seed_owner(planner, now)
            sql = []

            task = asyncio.current_task()

            def before(conn, cursor, statement, *a):
                if (
                    "source_heads" in statement.lower()
                    and asyncio.current_task() is task
                ):
                    sql.append(1)

            engine = t.ctx.companion.database.engine.sync_engine
            event.listen(engine, "before_cursor_execute", before)
            try:
                read = t.ctx.companion.intentions.planning_threads
                items = await read(domain, now=now)
                first = len(sql)
                assert [i["text"] for i in items] == [
                    "PLAN_6",
                    "PLAN_5",
                    "PLAN_4",
                    "PLAN_3",
                ]
                await t.sources.record(SourceObservation(scope, "615", "revoke"))
                sql.clear()
                after = await read(domain, now=now)
                assert [i["text"] for i in after] == [
                    "PLAN_5",
                    "PLAN_4",
                    "PLAN_3",
                    "PLAN_2",
                ]
                print("HEAD_LOOKUPS", first, len(sql))
                assert first == len(sql) == 1
            finally:
                event.remove(engine, "before_cursor_execute", before)
        finally:
            await planner.close()
