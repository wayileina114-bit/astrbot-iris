import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from astrbot.core.db.po import CompanionRevision
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.star.context import Context
from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot, dialogue_transport
from tests.iris_stage2.test_live_autonomy_recovery import seed_owner
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue

NAME = "memory_companion_thread"


async def records(t):
    async with t.db.get_db() as db:
        return (
            await db.scalars(
                select(CompanionRevision)
                .where(CompanionRevision.kind == "personal_thread")
                .order_by(CompanionRevision.created_at)
            )
        ).all()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    ["create", "decline", "rotate", "stale", "invalid", "unsupported", "day", "pause"],
)
async def test_private_life_choice(tmp_path, monkeypatch, mode):
    async with dialogue_transport(tmp_path, monkeypatch) as t:
        now = time.time() + 600
        bot = OfflineOneBot(tmp_path)
        scheduler = bot.attach(t.ctx.companion, lambda: now)
        try:
            await seed_owner(scheduler, now)
            monkeypatch.setattr(
                scheduler, "_quiet_end", lambda *a: None if mode == "day" else now + 600
            )
            provider = t.ctx.get_provider_by_id("offline")
            calls = []

            async def endpoint(**kw):
                calls.append(kw)
                if mode == "day" and len(calls) == 1:
                    return LLMResponse(
                        role="assistant",
                        completion_text='{"action":"live_activity","life_state":{"current_activity":"画画","location":"画室"}}',
                    )
                if mode == "unsupported" and len(calls) == 1:
                    error = ValueError("unsupported")
                    error.status_code = 400
                    error.param = "tools"
                    raise error
                if mode in ("decline", "unsupported"):
                    return LLMResponse(
                        role="assistant", completion_text='{"action":"stay_silent"}'
                    )
                if mode == "rotate":
                    t.ctx.companion_configuration["identity"]["owner_ids"] = ["99999"]
                args = {"action": "create", "text": "PRIVATE_CLAY"}
                if mode == "invalid":
                    args["target_id"] = "not-a-destination"
                if len(calls) > 1 and mode != "day":
                    item = json.loads(kw["prompt"])["personal_thread_details"][0]
                    args = {
                        "action": "update",
                        "identity": item["identity"],
                        "revision": 0 if mode == "stale" else item["revision"],
                        "text": "PRIVATE_GLAZE",
                    }
                    if mode == "pause":
                        args = {
                            "action": "pause" if len(calls) == 2 else "resume",
                            "identity": item["identity"],
                            "revision": item["revision"],
                        }
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=[NAME],
                    tools_call_args=[args],
                    tools_call_ids=["test"],
                )

            async def lookup(pid):
                return provider

            provider.text_chat = endpoint
            scheduler._llm_call = None
            t.ctx.provider_manager = SimpleNamespace(get_provider_by_id=lookup)
            t.ctx.llm_generate = Context.llm_generate.__get__(t.ctx)
            await scheduler.run_once(force=True)
            if mode == "day":
                assert (
                    len(calls) == 2
                    and not calls[0].get("func_tool")
                    and calls[1]["func_tool"].get_tool(NAME)
                )
                assert len(await records(t)) == 1 and not bot.sends
                return
            if mode == "unsupported":
                assert (
                    len(calls) == 2
                    and calls[0].get("func_tool")
                    and not calls[1].get("func_tool")
                )
                assert not await records(t)
                return
            assert (
                calls
                and calls[0].get("func_tool")
                and calls[0]["func_tool"].get_tool(NAME)
            )
            assert len(calls) == 1
            rows = await records(t)
            if mode not in ("create", "stale", "pause"):
                assert not rows
                return
            assert len(rows) == 1
            row = rows[0]
            assert json.loads(row.payload)["origin_kind"] == "self_originated"
            assert not json.loads(row.source_refs)
            now += 3600
            await scheduler.run_once(force=True)
            assert len(calls) == 2
            rows = await records(t)
            assert len(rows) == (1 if mode == "stale" else 2)
            assert not bot.sends
            if mode == "pause":
                assert json.loads(rows[-1].payload)["state"] == "paused"
                assert not await t.ctx.companion.intentions.planning_threads(
                    row.domain, now=now
                )
                now += 3600
                await scheduler.run_once(force=True)
                assert "personal_threads" not in json.loads(calls[-1]["prompt"])
                assert json.loads((await records(t))[-1].payload)["state"] == "active"
            if mode == "create":
                assert rows[-1].entry_id == row.entry_id
                assert "PRIVATE_GLAZE" in rows[-1].payload
                read = t.ctx.companion.intentions.planning_threads
                assert (await read(row.domain, now=now + 185 * 86400))[0][
                    "text"
                ] == "PRIVATE_GLAZE"
        finally:
            await scheduler.close()


@pytest.mark.asyncio
async def test_wrapped_tools_and_old_arguments(tmp_path, monkeypatch):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        tm = h.ctx.get_llm_tool_manager()
        Context.add_llm_tools(
            SimpleNamespace(provider_manager=SimpleNamespace(llm_tools=tm)),
            *h.plugin.tools,
        )
        calls = []

        async def chat(**kw):
            calls.append(kw)
            if len(calls) == 1:
                return LLMResponse(
                    role="assistant",
                    tools_call_name=[NAME],
                    tools_call_ids=["private"],
                    tools_call_args=[
                        {
                            "action": "create",
                            "text": "PRIVATE_CLAY",
                            "origin_kind": "self_originated",
                        }
                    ],
                )
            return LLMResponse(
                role="assistant",
                completion_text=json.dumps(
                    {"choice": "wait", "delivery": "text", "reply": "", "private": {}}
                ),
            )

        monkeypatch.setattr(p, "text_chat", chat)
        await s.execute(await h.incoming_event(7321, "午好"))
        assert len(await records(h)) == 1
        assert calls[0]["func_tool"].get_tool(NAME)
        h.ctx.companion_configuration["identity"]["owner_ids"] = ["8888888"]
        await s.execute(await h.incoming_event(7322, "晚上好"))
        assert len(calls) == 3
        assert not calls[-1]["func_tool"].get_tool(NAME)
        assert "PRIVATE_CLAY" not in str(calls[-1]["contexts"])
        assert not h.bot.sends


@pytest.mark.asyncio
async def test_window_pages_and_cold_chat(tmp_path, monkeypatch):
    now = int(time.time())
    start = now + 180 * 86400
    for resume in (False, True):
        async with scheduled_dialogue(
            tmp_path, monkeypatch, stream=False, resume=resume
        ) as (h, s, p, _):
            tm = h.ctx.get_llm_tool_manager()
            Context.add_llm_tools(
                SimpleNamespace(provider_manager=SimpleNamespace(llm_tools=tm)),
                *h.plugin.tools,
            )
            calls = []

            async def generate(**kw):
                calls.append(str(kw["contexts"]))
                turn = len(calls) - 1
                if turn < (2 if resume else 6):
                    args = (
                        {"action": "list", "offset": turn * 4}
                        if resume
                        else {
                            "action": "create",
                            "text": f"DAY_{turn}",
                            "origin_kind": "self_originated",
                            "target_start": start + turn * 10,
                            "target_end": start + 1000,
                        }
                    )
                    return LLMResponse(
                        role="assistant",
                        tools_call_name=[NAME],
                        tools_call_ids=[f"thread-{resume}-{turn}"],
                        tools_call_args=[args],
                    )
                return LLMResponse(
                    role="assistant",
                    completion_text=json.dumps(
                        {
                            "choice": "wait",
                            "delivery": "text",
                            "reply": "",
                            "private": {},
                        }
                    ),
                )

            monkeypatch.setattr(p, "text_chat", generate)
            await s.execute(await h.incoming_event(602 + int(resume), "过来坐一会儿"))
            rows = await records(h)
            assert len(rows) == 6
            domain = rows[0].domain
            read = h.ctx.companion.intentions.planning_threads
            assert not await read(domain, now=now + 86400)
            assert [x["text"] for x in await read(domain, now=start + 1)] == ["DAY_0"]
            assert not await read(domain, now=start + 1000)
            if resume:
                assert "DAY_" not in calls[0]
                assert "next_offset" in calls[1]
                assert all(f"DAY_{i}" in calls[-1] for i in range(6))
            assert not h.bot.sends


def test_legacy_mixed_private_calls():
    from astrbot.core.companion.history import _refresh_contact_history

    def msg(role, **kw):
        return (
            SimpleNamespace(role=role, content="", tool_calls=None, **kw)
            if "tool_calls" not in kw
            else SimpleNamespace(role=role, content="", **kw)
        )

    a = msg(
        "assistant",
        tool_calls=[
            {"id": "p", "function": {"name": NAME, "arguments": "PRIVATE_CLAY"}},
            {"id": "k", "function": {"name": "keep"}},
        ],
    )
    old = [a, msg("tool", tool_call_id="p"), msg("tool", tool_call_id="k")]
    live = [
        msg("user"),
        a,
        msg("tool", tool_call_id="p"),
        msg("tool", tool_call_id="k"),
    ]
    result = _refresh_contact_history(old + live)
    assert len(result) == 6
    assert "PRIVATE_CLAY" not in str(result[:2])
    assert result[1].tool_call_id == "k"
    assert result[2:] == live and len(a.tool_calls) == 2


@pytest.mark.asyncio
async def test_stream_wire_with_real_registration(tmp_path, monkeypatch):
    from openai.types.chat import ChatCompletionChunk

    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=True) as (h, s, p, _):
        manager = h.ctx.get_llm_tool_manager()
        Context.add_llm_tools(
            SimpleNamespace(provider_manager=SimpleNamespace(llm_tools=manager)),
            *h.plugin.tools,
        )
        model = "ai-studio/gemini-helium"
        provider = ProviderOpenAIOfficial(
            {
                "id": "offline",
                "key": ["placeholder"],
                "type": "openai_chat_completion",
                "api_base": "http://127.0.0.1:1/v1",
                "model": model,
                "modalities": ["text", "tool_use"],
            },
            {},
        )
        seen = []

        async def completion(**kw):
            seen.append(kw)

            async def chunks():
                deltas = [
                    {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "choice": "wait",
                                "delivery": "text",
                                "reply": "",
                                "private": {},
                            }
                        ),
                    }
                ]
                if len(seen) == 1:
                    args = json.dumps(
                        {
                            "action": "create",
                            "text": "PRIVATE_WIRE",
                            "origin_kind": "self_originated",
                        }
                    )
                    deltas = [
                        {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "local",
                                    "type": "function",
                                    "function": {"name": NAME, "arguments": args[:8]},
                                }
                            ],
                        },
                        {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": args[8:]}}
                            ]
                        },
                    ]
                for i, d in enumerate(deltas):
                    finish = (
                        None
                        if i + 1 < len(deltas)
                        else ("tool_calls" if "tool_calls" in d else "stop")
                    )
                    yield ChatCompletionChunk(
                        id="synthetic",
                        created=1,
                        model=model,
                        object="chat.completion.chunk",
                        choices=[{"index": 0, "delta": d, "finish_reason": finish}],
                    )

            return chunks()

        monkeypatch.setattr(provider.client.chat.completions, "create", completion)
        monkeypatch.setattr(p, "text_chat_stream", provider.text_chat_stream)
        try:
            await s.execute(await h.incoming_event(941, "还醒着呀"))
            assert len(seen) == 2
            assert seen[0]["tool_choice"] == "auto"
            assert NAME in [x["function"]["name"] for x in seen[0]["tools"]]
            assert "PRIVATE_WIRE" in str(seen[1]["messages"])
            assert len(await records(h)) == 1
            h.ctx.companion_configuration["identity"]["owner_ids"] = ["8888888"]
            await s.execute(await h.incoming_event(942, "在吗"))
            assert len(seen) == 3
            assert NAME not in [
                x["function"]["name"] for x in seen[-1].get("tools", [])
            ]
            assert "PRIVATE_WIRE" not in str(seen[-1]["messages"])
            assert not h.bot.sends
        finally:
            await provider.client.close()


@pytest.mark.asyncio
async def test_cold_life_chat_life_sdk_boundary(tmp_path, monkeypatch):
    from openai.types.chat import ChatCompletion
    from sqlalchemy import text

    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    name = "memory_companion_thread"
    marker = "INDIGO_COLD_1"
    model = "ai-studio/gemini-4-neon"
    provider = ProviderOpenAIOfficial(
        {
            "id": "offline",
            "key": ["placeholder"],
            "type": "openai_chat_completion",
            "api_base": "http://127.0.0.1:1/v1",
            "model": model,
            "modalities": ["text", "tool_use"],
        },
        {},
    )
    calls = []

    async def completion(**kw):
        calls.append(kw)
        i = len(calls)
        if i in (1, 2, 4):
            opts = {
                1: {"action": "create", "text": marker},
                2: {"action": "list"},
                4: {"action": "complete", "identity": identity, "revision": 1},
            }[i]
            msg = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "local" + str(i),
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(opts)},
                    }
                ],
            }
        else:
            msg = {
                "role": "assistant",
                "content": json.dumps(
                    {"action": "stay_silent"}
                    if i == 5
                    else {
                        "choice": "wait",
                        "delivery": "text",
                        "reply": "",
                        "private": {},
                    }
                ),
            }
        return ChatCompletion(
            id="local",
            created=1,
            model=model,
            object="chat.completion",
            choices=[
                {
                    "index": 0,
                    "message": msg,
                    "finish_reason": "tool_calls" if i in (1, 2, 4) else "stop",
                }
            ],
        )

    identity = None
    monkeypatch.setattr(provider.client.chat.completions, "create", completion)
    try:
        for stage in (0, 1, 2):
            async with scheduled_dialogue(
                tmp_path, monkeypatch, stream=False, resume=stage != 0
            ) as (h, s, p, _):
                if stage == 1:
                    tm = h.ctx.get_llm_tool_manager()
                    Context.add_llm_tools(
                        SimpleNamespace(provider_manager=SimpleNamespace(llm_tools=tm)),
                        *h.plugin.tools,
                    )
                    monkeypatch.setattr(p, "text_chat", provider.text_chat)
                    await s.execute(await h.incoming_event(7621, "最近在想些什么呀"))
                    assert len(calls) == 3
                    assert marker not in str(calls[1]["messages"])
                    assert marker in str(calls[2]["messages"])
                    assert not h.bot.sends
                    continue
                bot = OfflineOneBot(tmp_path)
                now = time.time() + 600 + stage * 3600
                planner = bot.attach(h.ctx.companion, lambda: now)
                monkeypatch.setattr(planner, "_quiet_end", lambda *a: now + 600)

                async def lookup(pid):
                    return provider

                h.ctx.get_provider_by_id = lambda pid: provider
                h.ctx.provider_manager = SimpleNamespace(get_provider_by_id=lookup)
                h.ctx.llm_generate = Context.llm_generate.__get__(h.ctx)
                planner._llm_call = None
                try:
                    outcome = await planner.run_once(force=True)
                    assert len(calls) == (1 if stage == 0 else 4), outcome
                    assert name in [
                        x["function"]["name"] for x in calls[-1].get("tools", [])
                    ]
                    assert calls[-1]["tool_choice"] == "auto"
                    async with h.db.get_db() as db:
                        rows = (
                            await db.execute(
                                text(
                                    "select entry_id,revision,payload from companion_revisions where kind='personal_thread' order by revision"
                                )
                            )
                        ).all()
                    assert len(rows) == (1 if stage == 0 else 2), outcome
                    identity = rows[0][0]
                    assert json.loads(rows[-1][2])["state"] == (
                        "active" if stage == 0 else "completed"
                    )
                    if stage == 2:
                        assert marker in str(calls[3]["messages"])
                        now += 3600
                        await planner.run_once(force=True)
                        assert len(calls) == 5
                        assert marker not in str(calls[4]["messages"])
                    assert not bot.sends
                finally:
                    await planner.close()
    finally:
        await provider.client.close()
