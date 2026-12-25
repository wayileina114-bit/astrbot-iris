"""Verify route handoff at model boundaries using synthetic QQ inputs."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from astrbot.core.companion.consolidation_schedule import build_domain_event
from astrbot.core.companion.soul.vitality_events import LifeFact
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_live_autonomy_recovery import owner_runtime, seed_owner
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue
from tests.iris_stage2.test_qq_turn import PERSONA


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["withdraw", "owner", "blank", "valid", "disabled", "reroute", "late"]
)
async def test_review_route_freshness(tmp_path, monkeypatch, case):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        p.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "我记得那间蓝色的小屋。",
            "private": {},
        }
        e = await h.incoming_event(59301, "今天路过了蓝色的小屋。")
        await s.execute(e)
        if h.ctx.companion_hooks.tasks:
            await asyncio.gather(*tuple(h.ctx.companion_hooks.tasks))
        ctx = h.ctx
        c = ctx.companion
        event = build_domain_event(ctx, c.domain(e))
        cfg = {
            "private_provider_id": "alpha",
            "private_fallback_provider_id": "beta",
            "use_current_provider_fallback": False,
        }
        ctx.companion_configuration["memory"]["memory_summary"] = cfg
        ctx.get_provider_by_id = lambda pid: (
            SimpleNamespace(provider_config={"id": pid})
            if pid in {"alpha", "beta"} and case != "disabled"
            else None
        )
        calls = []

        async def endpoint(**kw):
            pid = kw["chat_provider_id"]
            calls.append(pid)
            if pid == "alpha":
                if case == "withdraw":
                    await ctx.sources.record(
                        SourceObservation(ctx.sources._scope(e), "59301", "revoke")
                    )
                if case in ("owner", "late"):
                    ctx.companion_configuration["identity"]["owner_ids"] = ["99999"]
                if case == "reroute":
                    cfg["private_fallback_provider_id"] = ""
                if case == "blank":
                    return SimpleNamespace(completion_text="  ")
                if case != "late":
                    raise TimeoutError()
            return SimpleNamespace(
                completion_text=json.dumps({"memory_reviewed": True, "memories": []})
            )

        ctx.llm_generate = endpoint
        result = await c.consolidator.consolidate(event)
        expected = (
            ["alpha", "beta"]
            if case in ("blank", "valid")
            else []
            if case == "disabled"
            else ["alpha"]
        )
        assert calls == expected, "unexpected provider received private evidence"
        assert result["reviewed_count"] == int(case in ("blank", "valid")), (
            "stale batch marked reviewed"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [True, False, "removed", "lookup", "switch"])
async def test_private_share_retry(tmp_path, monkeypatch, changed):
    async with owner_runtime(tmp_path, monkeypatch) as (planner, wire, now, store):
        await seed_owner(planner, now[0])
        fact = LifeFact("art:iris", PERSONA, now[0] - 8, "drawing_done", "ink", "纸船")
        store.record_shareable_fact(fact)
        ctx = planner.context
        old = ctx.get_config

        def config(*a, **kw):
            return {
                **old(*a, **kw),
                "agent_runner": {
                    "config": {"model": {"fallback_provider_ids": ["beta"]}}
                },
            }

        ctx.get_config = config
        calls = []

        async def endpoint(**kw):
            if kw["prompt"].startswith("{"):
                return await wire.model(**kw)
            calls.append(kw["chat_provider_id"])
            if len(calls) == 1:
                if changed == "removed":
                    ctx.get_config = old
                elif changed is True:
                    ctx.companion_configuration["identity"]["owner_ids"] = ["99999"]
                raise ValueError("invalid provider result")
            return "纸船画好了。"

        planner._llm_call = None
        from unittest.mock import Mock

        from astrbot.core.provider.entities import LLMResponse
        from astrbot.core.star.context import Context, Provider

        clients = {}
        for name in ("offline", "beta"):
            client = Mock(spec=Provider)
            client.provider_config = {"id": name}
            client.default_params = {}

            async def text_chat(pid=name, **kwargs):
                assert "provider_guard" not in kwargs
                answer = await endpoint(chat_provider_id=pid, **kwargs)
                return LLMResponse(role="assistant", completion_text=answer)

            client.text_chat = text_chat
            clients[name] = client
        seen = []

        async def lookup(name):
            seen.append(name)
            if name == "beta" and changed == "lookup":
                ctx.get_config = old
            if name == "beta" and changed == "switch":
                return clients["offline"]
            return clients.get(name)

        ctx.get_provider_by_id = clients.get
        ctx.provider_manager = SimpleNamespace(get_provider_by_id=lookup)
        ctx.llm_generate = Context.llm_generate.__get__(ctx)
        await planner.run_once(force=True)
        if changed in ("lookup", "switch"):
            assert "beta" in seen
        assert calls == (["offline"] if changed else ["offline", "beta"]), (
            "share fallback ignored updated identity or route"
        )
        assert len(wire.sends) == int(not changed)


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw", [True, False, "owner", "retry", "replace"])
async def test_private_plan_late_withdrawal(tmp_path, monkeypatch, withdraw):
    import time

    from astrbot.core.companion.life import list_life_entries
    from tests.iris_stage2.test_autonomy_pipeline import (
        OfflineOneBot,
        dialogue_transport,
    )

    async with dialogue_transport(tmp_path, monkeypatch) as t:
        tool = next(x for x in t.plugin.tools if x.name == "memory_companion_thread")
        scopes = []

        async def create(runner):
            ev = runner.run_context.context.event
            await tool.handler(ev, action="create", text="PRIVATE_PLUM")
            scopes.append(t.sources._scope(ev))

        await t.speak(644, "wait", "", on_tool=create)
        bot = OfflineOneBot(tmp_path)
        now = time.time() + 600
        planner = bot.attach(t.ctx.companion, lambda: now)
        try:
            await seed_owner(planner, now)
            plans = []

            async def endpoint(**kw):
                plan = json.loads(kw["prompt"])
                private = "personal_threads" in plan
                if private:
                    assert "PRIVATE_PLUM" in str(plan["personal_threads"])
                    assert set(plan["personal_threads"][0]) == {"text", "scope_tag"}
                    plans.append(plan)
                    if withdraw == "owner":
                        t.ctx.companion_configuration["identity"]["owner_ids"] = [
                            "99999"
                        ]
                    if withdraw == "retry":
                        t.ctx.companion_configuration["identity"]["owner_ids"] = [
                            "99999"
                        ]
                        raise ValueError("retry")
                    if withdraw == "replace":
                        from sqlalchemy import select

                        from astrbot.core.db.po import CompanionHead, CompanionRevision

                        async with t.ctx.companion.database.get_db() as session:
                            row = (
                                await session.execute(
                                    select(CompanionRevision).where(
                                        CompanionRevision.kind == "personal_thread"
                                    )
                                )
                            ).scalar_one()
                            head = (
                                await session.execute(
                                    select(CompanionHead).where(
                                        CompanionHead.kind == "personal_thread"
                                    )
                                )
                            ).scalar_one()
                            head.revision += 1
                            session.add(
                                CompanionRevision(
                                    **{**row.model_dump(), "revision": head.revision}
                                )
                            )
                            await session.commit()
                        scopes.append("updated")
                    if withdraw is True:
                        await t.sources.record(
                            SourceObservation(scopes[0], "644", "revoke")
                        )
                return json.dumps(
                    {
                        "action": "live_activity",
                        "life_state": {
                            "current_activity": "在画青梅" if private else "洗画笔",
                            "location": "画室",
                        },
                    }
                )

            if withdraw == "retry":
                original = t.ctx.get_config
                t.ctx.get_config = lambda *a, **k: {
                    **original(*a, **k),
                    "agent_runner": {
                        "config": {"model": {"fallback_provider_ids": ["beta"]}}
                    },
                }
                t.ctx.get_provider_by_id = lambda pid: SimpleNamespace(
                    provider_config={"id": pid}
                )

                async def dispatch(**kw):
                    if kw["chat_provider_id"] == "beta":
                        plans.append("unauthorized_retry")
                        return json.dumps({"action": "stay_silent"})
                    return await endpoint(**kw)

                planner._llm_call = None
                t.ctx.llm_generate = dispatch
            else:
                planner._llm_call = endpoint
            outcome = await planner.run_once(force=True)
            rows = await list_life_entries(
                t.ctx.companion.database, include_owner_scene=True
            )
            if withdraw == "replace":
                assert scopes[-1] == "updated"
            assert len(plans) == 1
            assert ("在画青梅" in str(rows)) == (not withdraw), outcome
            assert not bot.sends
        finally:
            await planner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "owner",
        "withdraw",
        "stable",
        "reroute",
        "capture_off",
        "history",
        "bad_optional",
    ],
)
async def test_native_provider_lookup_race(tmp_path, monkeypatch, change):
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.star.context import Context

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        p.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "我想再读一遍。",
            "private": {},
        }
        e = await h.incoming_event(59701, "今天读了新的童话。")
        await s.execute(e)
        ctx = h.ctx
        if ctx.companion_hooks.tasks:
            await asyncio.gather(*tuple(ctx.companion_hooks.tasks))
        if change in {"history", "bad_optional"}:
            await ctx.companion.remember(
                e,
                await ctx.companion.prepare(e),
                [
                    {
                        "type": "fact",
                        "key": "fairytale",
                        "content": "今天读了新的童话。",
                        "source_ids": ["59701"],
                    }
                ],
                automatic=False,
            )
        event = build_domain_event(ctx, ctx.companion.domain(e))
        ctx.companion_configuration["memory"]["memory_summary"] = {
            "private_provider_id": "offline",
            "use_current_provider_fallback": False,
        }
        if change in {"history", "bad_optional"}:
            assert await ctx.companion.recall(event, "", limit=20)
        if change == "bad_optional":

            async def unavailable(**kw):
                raise ValueError("invalid session provider type")

            ctx.get_using_provider_async = unavailable
            ctx.companion_configuration["memory"]["memory_summary"][
                "use_current_provider_fallback"
            ] = True
        wire = []
        lookups = []

        async def endpoint(**kwargs):
            wire.append(kwargs)
            return LLMResponse(
                role="assistant",
                completion_text=json.dumps({"memory_reviewed": True, "memories": []}),
            )

        async def lookup(pid):
            lookups.append(pid)
            if change == "owner":
                ctx.companion_configuration["identity"]["owner_ids"] = ["99999"]
            if change == "withdraw":
                await ctx.sources.record(
                    SourceObservation(ctx.sources._scope(e), "59701", "revoke")
                )
            if change == "reroute":
                ctx.companion_configuration["memory"]["memory_summary"][
                    "private_provider_id"
                ] = "missing"
            if change == "capture_off":
                ctx.companion_configuration["memory"].setdefault("memory_capture", {})[
                    "capture_bot_responses"
                ] = False
            return p

        p.text_chat = endpoint
        ctx.provider_manager = SimpleNamespace(get_provider_by_id=lookup)
        ctx.llm_generate = Context.llm_generate.__get__(ctx)
        result = await ctx.companion.consolidator.consolidate(event)
        assert lookups == ["offline"]
        assert len(wire) == int(change in {"stable", "history", "bad_optional"}), (
            "stale data reached the actual provider"
        )
        assert result["reviewed_count"] == int(
            change in {"stable", "history", "bad_optional"}
        ), result
