import json

import pytest

from tests.iris_stage2.test_autonomy_pipeline import dialogue_transport


@pytest.mark.asyncio
async def test_real_turn_personal_thread_is_not_a_wake(tmp_path, monkeypatch):
    async with dialogue_transport(tmp_path, monkeypatch) as t:
        tool = next(
            (x for x in t.plugin.tools if x.name == "memory_companion_thread"), None
        )
        assert tool is not None
        results = []

        async def handle(runner):
            event = runner.run_context.context.event

            async def call(**args):
                response = await tool.handler(event, **args)
                if isinstance(response, str):
                    return json.loads(response)
                data = json.loads(response.content[0].text)
                if data.get("items"):
                    assert response.content_sources[0]
                return data

            first = await call(action="create", text="给小陶杯画一朵云")
            assert first["revision"] == 1
            identity = first["id"]
            assert (await call(action="list"))["items"][0]["text"] == "给小陶杯画一朵云"
            owner = t.ctx.companion_configuration["identity"]
            original = owner["owner_ids"]
            owner["owner_ids"] = ["999999"]
            try:
                with pytest.raises(ValueError):
                    await call(action="list")
            finally:
                owner["owner_ids"] = original
            paused = await call(action="pause", identity=identity, revision=1)
            assert paused["revision"] == 2
            assert (await call(action="paused"))["items"][0]["memory_id"] == identity
            assert (await call(action="list"))["items"] == []
            with pytest.raises(ValueError):
                await call(action="resume", identity=identity, revision=1)
            assert (await call(action="resume", identity=identity, revision=2))[
                "revision"
            ] == 3
            assert (await call(action="changed_mind", identity=identity, revision=3))[
                "revision"
            ] == 4
            assert (await call(action="list"))["items"] == []
            assert not await t.ctx.companion.intentions.pending(event)
            results.append(identity)

        await t.speak(441, "wait", "", on_tool=handle)
        assert len(results) == 1
        assert not t.bot.sends

        from astrbot.core.source_manager import SourceObservation

        scope = []

        async def remember(runner):
            ev = runner.run_context.context.event
            await tool.handler(ev, action="create", text="PRIVATE_ROOT_19")
            scope.append(t.sources._scope(ev))

        await t.speak(442, "wait", "", on_tool=remember)
        observed = []

        async def read(runner):
            ev = runner.run_context.context.event
            response = await tool.handler(ev, action="list")
            observed.append("PRIVATE_ROOT_19" in response.content[0].text)

        await t.speak(443, "wait", "", on_tool=read)
        assert (await t.sources.record(SourceObservation(scope[0], "442", "revoke")))[
            "state"
        ] == "revoked"
        await t.speak(444, "wait", "", on_tool=read)
        assert observed == [True, False]
        assert not t.bot.sends


@pytest.mark.asyncio
async def test_scheduler_uses_optional_thread_without_qq(tmp_path, monkeypatch, caplog):
    from sqlalchemy import select

    from astrbot.core.db.po import CompanionHead
    from astrbot.core.provider.entities import LLMResponse
    from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        name = "memory_companion_thread"
        tool = next(x for x in h.plugin.tools if x.name == name)
        h.ctx.get_llm_tool_manager().func_list.append(tool)
        calls = []

        async def generate(**kw):
            calls.append(kw)
            if len(calls) == 1:
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=[name],
                    tools_call_ids=["thread01"],
                    tools_call_args=[
                        {"action": "create", "text": "PRIVATE_ORBIT_1903"}
                    ],
                )
            return LLMResponse(
                role="assistant",
                completion_text=json.dumps(
                    {"choice": "wait", "delivery": "text", "reply": "", "private": {}}
                ),
            )

        monkeypatch.setattr(p, "text_chat", generate)
        turn = await h.incoming_event(671, "刚才在想什么？")
        await s.execute(turn)
        assert calls[0]["func_tool"].get_tool(name)
        async with h.db.get_db() as session:
            heads = (
                await session.scalars(
                    select(CompanionHead).where(CompanionHead.kind == "personal_thread")
                )
            ).all()
        assert len(heads) == 1 and len(calls) == 2
        assert not h.bot.sends
        assert "PRIVATE_ORBIT_1903" not in caplog.text


@pytest.mark.asyncio
async def test_private_thread_window_and_scope_do_not_schedule(tmp_path, monkeypatch):
    import time

    async with dialogue_transport(tmp_path, monkeypatch) as t:
        tool = next(x for x in t.plugin.tools if x.name == "memory_companion_thread")
        checks = []

        async def handle(runner):
            ev = runner.run_context.context.event

            async def call(**args):
                result = await tool.handler(ev, **args)
                return json.loads(
                    result if isinstance(result, str) else result.content[0].text
                )

            start = int(time.time()) + 86400
            end = start + 7200
            for a, b in [(end, start), (True, end), (-1, end), (start, float("nan"))]:
                with pytest.raises(ValueError):
                    await call(
                        action="create", text="invalid", target_start=a, target_end=b
                    )
            created = await call(
                action="create",
                text="给自己做一只小陶杯",
                target_start=start,
                target_end=end,
            )
            await call(
                action="create", text="一起看看杯子", scope_tag="owner_shared_context"
            )
            shared = (await call(action="list", scope_tag="owner_shared_context"))[
                "items"
            ]
            assert [item["text"] for item in shared] == ["一起看看杯子"]
            own = (await call(action="list", scope_tag="self_private"))["items"]
            assert (
                len(own) == 1
                and own[0]["target_start"] == start
                and own[0]["target_end"] == end
            )
            ident = created["id"]
            await call(
                action="update",
                identity=ident,
                revision=1,
                target_start=end,
                target_end=end + 3600,
            )
            moved = (await call(action="list", identity=ident))["items"][0]
            assert (
                moved["target_start"] == end and moved["text"] == "给自己做一只小陶杯"
            )
            await call(action="update", identity=ident, revision=2, clear_window=True)
            item = (await call(action="list", identity=ident))["items"][0]
            assert "target_start" not in item and "target_end" not in item
            assert not await t.ctx.companion.intentions.pending(ev)
            checks.append(True)

        await t.speak(445, "wait", "", on_tool=handle)
        assert checks == [True] and not t.bot.sends
