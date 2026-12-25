"""Observe decisions at the scheduler, SQLite history and OneBot transport boundaries."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.companion.configured_actions import ConfiguredActions
from astrbot.core.companion.life import list_life_entries
from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.provider.provider import Provider
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)

_EVENING = datetime(2026, 12, 7, 22, tzinfo=timezone(timedelta(hours=8)))
_UMO = f"default:FriendMessage:{OWNER_ID}"
_SHARE = "月亮好圆呀"


class OfflineOneBot:
    """Append every transport submission before replying, even when the caller is cancelled."""

    def __init__(self, tmp_path: Path, *, response: str = "accepted"):
        self._wsr_api_clients = {SELF_ID: object()}
        self.log = tmp_path / "onebot.jsonl"
        self.response = response
        self.generations = []
        self.plan = json.dumps({"action": "daily_moment", "thought": "收好画笔"})

    @property
    def sends(self):
        if not self.log.exists():
            return []
        return [
            json.loads(row) for row in self.log.read_text(encoding="utf8").splitlines()
        ]

    async def call_action(self, action, **payload):
        """Record wire payloads without deciding permission, uniqueness, or retry policy."""
        if action == "get_friend_list":
            return [{"user_id": int(OWNER_ID), "nickname": "owner"}]
        if action == "get_group_list":
            return []
        with self.log.open("a", encoding="utf8") as stream:
            print(json.dumps([action, payload], ensure_ascii=False), file=stream)
        if self.response == "interrupted":
            raise asyncio.CancelledError
        if self.response == "unknown":
            return {"status": "ok", "retcode": 0, "data": {}}
        return {"message_id": 8100 + len(self.sends)}

    async def send_private_msg(self, **payload):
        return await self.call_action("send_private_msg", **payload)

    async def model(self, *, prompt, **kwargs):
        """Return synthetic protocol input only at the model boundary."""
        self.generations.append(prompt)
        if prompt.startswith("{"):
            if "pending_public_plan" in json.loads(prompt):
                return '{"action":"accept_public_plan"}'
            return self.plan
        return _SHARE

    def attach(self, companion, clock, *, sharing=True):
        """Bind a single synthetic account to the native policy and scheduling services.

        Args:
            companion: Real temporary companion manager.
            clock: Test wall clock returning seconds.
            sharing: Whether the synthetic account has enabled owner sharing.

        Returns:
            A foreground scheduler with no running daemon.
        """
        ctx = companion.context
        companion.persona_id = PERSONA
        ctx.companion_configuration["proactive"] = {
            "enabled": True,
            "life_enabled": True,
            "owner_share_enabled": sharing,
            "provider_id": "offline",
        }
        ctx.platform_manager = SimpleNamespace(
            platform_insts=[
                SimpleNamespace(
                    bot=self,
                    meta=lambda: SimpleNamespace(id="default", name="aiocqhttp"),
                )
            ]
        )
        ctx.persona_manager = SimpleNamespace(
            selected_default_persona=SimpleNamespace(
                persona_id=PERSONA, system_prompt="Test"
            )
        )
        ctx.conversation_manager = ConversationManager(companion.database)
        ctx.companion_configured_actions = ConfiguredActions(ctx)
        return HostProactiveSchedule(ctx, clock=clock, llm_call=self.model)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"action":"stay_silent","next_think_delay":901}', "stay_silent"),
        ('{"action":"rest","thought":"nap","next_think_delay":901}', "rest"),
        (
            '{"action":"live_activity","thought":"tuning","next_think_delay":901}',
            "live_activity",
        ),
        (
            '{"action":"daily_moment","thought":"rain","next_think_delay":901}',
            "daily_moment",
        ),
        (
            '{"action":"journal","action_params":{"content":"page"},"next_think_delay":901}',
            "journal",
        ),
        ("", "error"),
        ('{"action":"speak","target_id":"200"', "error"),
        ('{"action":"speak"} {"action":"stay_silent"}', "error"),
        ('{"example":{"action":"rest"}}', "error"),
    ],
)
async def test_planner_consumes_protocol_and_persists_effects(
    tmp_path, monkeypatch, raw, expected
):
    """Check #38 at the real planner exit, including malformed decisions and retries."""
    db, _, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    bot = OfflineOneBot(tmp_path)
    bot.plan = raw
    scheduler = bot.attach(companion, _EVENING.timestamp)
    try:
        assert await scheduler.run_once() == expected
        assert bot.sends == []
        state = await scheduler._state()
        assert state["last_outcome"] == expected
        entries = await list_life_entries(db)
        if expected == "error":
            assert 1 <= len(bot.generations) <= 2
            assert not entries and not state.get("history")
        else:
            assert len(bot.generations) == 1
            assert state["next_think_at"] == _EVENING.timestamp() + 901
            assert await scheduler.run_once() == "waiting"
            assert len(bot.generations) == 1
            if expected == "stay_silent":
                assert not entries and not state.get("history")
            else:
                (entry,) = entries
                assert entry["kind"] == expected
                assert entry["outcome"] == "completed"
                assert entry["entry_id"] == state["history"][-1]["life_entry_id"]
                assert entry["thought"] == json.loads(raw).get("thought", "page")
    finally:
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["accepted", "interrupted"])
async def test_share_replay_across_reopen_and_new_identical_text(
    tmp_path, monkeypatch, response
):
    """Observe #83 on the owner-share path, including a crash-window cancellation."""
    now = [_EVENING.timestamp()]
    first = LifeFact(
        "draw:one", PERSONA, now[0] - 30, "drawing_done", "sketch:one", "夜景"
    )
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    bot = OfflineOneBot(tmp_path, response=response)
    scheduler = bot.attach(companion, lambda: now[0])
    try:
        event = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="before-share",
            sender_id=OWNER_ID,
            text="原画在这儿",
        )
        await seed_real_source(
            db,
            sources,
            event,
            "before-share",
            sender_id=OWNER_ID,
            text="原画在这儿",
            occurred_at=now[0] - 3600,
        )
        await companion.remember(
            event,
            await companion.prepare(event),
            [
                {
                    "type": "fact",
                    "key": "original",
                    "content": "原画",
                    "source_ids": ["before-share"],
                }
            ],
            automatic=False,
        )
        cid = await companion.context.conversation_manager.new_conversation(
            _UMO, "default", persona_id=PERSONA
        )
        store = VitalityEventStore(soul.store.db_path)
        store.record_shareable_fact(first)
        if response == "interrupted":
            with pytest.raises(asyncio.CancelledError):
                await scheduler.run_once()
        else:
            assert await scheduler.run_once() == "daily_moment"
        assert bot.sends == [
            ["send_private_msg", {"user_id": int(OWNER_ID), "message": _SHARE}]
        ]
        with closing(sqlite3.connect(soul.store.db_path)) as conn:
            assert conn.execute(
                "SELECT state FROM vitality_impulses WHERE impulse_id=?",
                (first.event_id,),
            ).fetchone() == ("delivered" if response == "accepted" else "attempting",)
    finally:
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()

    # Re-open both databases. At restart the persisted timer is still in the future.
    db, _, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    bot = OfflineOneBot(tmp_path)
    scheduler = bot.attach(companion, lambda: now[0])
    try:
        await scheduler.initialize()
        await scheduler.close()
        scheduler = bot.attach(companion, lambda: now[0])
        store = VitalityEventStore(soul.store.db_path)
        # New local day, old event still within its twelve-hour validity window.
        # Neither the daily cap nor expiry can hide an accidental replay.
        now[0] += 10.5 * 3600
        for _ in range(3):
            store.record_shareable_fact(first)
            assert await scheduler.run_once(force=True) == "daily_moment"
        assert len(bot.sends) == 1
        with closing(sqlite3.connect(soul.store.db_path)) as conn:
            assert conn.execute(
                "SELECT state FROM vitality_impulses WHERE impulse_id=?",
                (first.event_id,),
            ).fetchone() == ("delivered" if response == "accepted" else "uncertain",)
        second = LifeFact(
            "draw:two", PERSONA, now[0] - 10, "drawing_done", "sketch:two", "夜景"
        )
        store.record_shareable_fact(second)
        assert await scheduler.run_once(force=True) == "daily_moment"
        assert (
            bot.sends
            == [["send_private_msg", {"user_id": int(OWNER_ID), "message": _SHARE}]] * 2
        )
        assert await scheduler.reconcile_unrecorded_owner_shares(PERSONA) == 0
        saved = await companion.context.conversation_manager.get_conversation(_UMO, cid)
        expected_ids = (
            ["draw:one", "draw:two"] if response == "accepted" else ["draw:two"]
        )
        assert [
            r["_delivery_intent_id"] for r in json.loads(saved.history)
        ] == expected_ids
        for key in expected_ids:
            assert store.get_share_receipt(PERSONA, key)["history_recorded"]
        if response == "interrupted":
            assert store.get_share_receipt(PERSONA, first.event_id) is None
    finally:
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@asynccontextmanager
async def dialogue_transport(tmp_path, monkeypatch, *, full_context=False, resume=False):
    """Exercise the real dispatcher with local provider and transport endpoints."""
    from contextlib import aclosing

    from aiocqhttp import Event

    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.astr_agent_hooks import MainAgentHooks
    from astrbot.core.astr_agent_run_util import run_agent
    from astrbot.core.pipeline.respond.stage import RespondStage
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )
    from astrbot.core.star.star import StarMetadata, star_map
    from astrbot.core.star.star_handler import (
        EventType,
        StarHandlerMetadata,
        star_handlers_registry,
    )
    from data.plugins.astrbot_plugin_cat_companion.main import CatCompanionPlugin

    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch, full_context=full_context
    )
    bot = OfflineOneBot(tmp_path)
    scheduler = bot.attach(companion, _EVENING.timestamp, sharing=False)
    preferences = None
    try:
        ctx = companion.context
        if full_context:
            from astrbot.core import conversation_mgr
            from astrbot.core.utils.shared_preferences import SharedPreferences

            preferences = SharedPreferences(db, str(tmp_path / "isolated-prefs.json"))
            await preferences.initialize()
            monkeypatch.setattr(conversation_mgr, "sp", preferences)
        ctx.get_config = lambda umo=None: {"timezone": "Asia/Shanghai"}
        plugin = CatCompanionPlugin(ctx, config=ctx.companion_configuration)
        plugin.services.hooks = hooks
        module = type(plugin).__module__
        monkeypatch.setitem(
            star_map,
            module,
            StarMetadata(
                name="astrbot_plugin_cat_companion", star_cls=plugin, module_path=module
            ),
        )
        handler = StarHandlerMetadata(
            EventType.OnLLMRequestEvent,
            module + "_prepare_reply",
            "prepare_reply",
            module,
            plugin.prepare_reply,
            [],
        )
        post = StarHandlerMetadata(
            EventType.OnLLMResponseEvent,
            module + "_complete_reply",
            "complete_reply",
            module,
            plugin.complete_reply,
            [],
        )
        monkeypatch.setattr(star_handlers_registry, "_handlers", [handler, post])
        adapter = AiocqhttpAdapter(
            {"id": "default", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 0},
            {},
            asyncio.Queue(),
        )
        adapter.bot = bot
        ctx.platform_manager.platform_insts = [adapter]

        # Both the model and the transport are local endpoints. No application-side
        # component may see how many submissions the transport has recorded.
        class OfflineProvider(Provider):
            def get_current_key(self):
                return ""

            def set_key(self, key):
                raise AssertionError("Unexpected provider switch")

            async def get_models(self):
                return ["offline"]

            async def text_chat(self, **kwargs):
                generations.append(kwargs)
                if self.offer_tool:
                    self.offer_tool = False
                    return LLMResponse(
                        role="assistant",
                        completion_text="",
                        tools_call_name=["observe_turn"],
                        tools_call_ids=["offline-tool"],
                        tools_call_args=[{}],
                    )
                return LLMResponse(
                    role="assistant",
                    completion_text=json.dumps(self.response, ensure_ascii=False),
                )

            async def text_chat_stream(self, **kwargs):
                result = await self.text_chat(**kwargs)
                text = result.completion_text
                for i in range(0, len(text), 9):
                    yield LLMResponse(
                        role="assistant", completion_text=text[i : i + 9], is_chunk=True
                    )
                    await asyncio.sleep(0)
                yield result

        generations = []
        provider = OfflineProvider(
            {"id": "offline", "type": "openai_chat_completion"}, {}
        )
        provider.set_model("offline")
        ctx.get_provider_by_id = lambda pid: provider if pid == "offline" else None
        stage = RespondStage()
        await stage.initialize(
            SimpleNamespace(
                plugin_manager=SimpleNamespace(context=ctx),
                astrbot_config={
                    "platform_settings": {
                        "reply_with_mention": False,
                        "reply_with_quote": False,
                        "segmented_reply": {
                            "enable": False,
                            "only_llm_result": True,
                            "interval_method": "random",
                            "log_base": 2,
                        },
                    }
                },
            )
        )
        if resume:
            assert preferences is not None
            cid = await ctx.conversation_manager.get_curr_conversation_id(_UMO)
            assert cid, "No conversation survived the cold start"
        else:
            cid = await ctx.conversation_manager.new_conversation(
                _UMO, "default", persona_id=PERSONA
            )

        from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
        from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

        monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
        page = plugin.page_api = CompanionPageApi(plugin)
        async def incoming_event(mid,text,images=()):
            incoming = Event(
                {
                    "post_type": "message",
                    "message_type": "private",
                    "sub_type": "friend",
                    "time": int(_EVENING.timestamp()) + mid,
                    "self_id": int(SELF_ID),
                    "user_id": int(OWNER_ID),
                    "message_id": mid,
                    "sender": {"user_id": int(OWNER_ID), "nickname": "owner"},
                    "message": [{"type": "text", "data": {"text": text}}, *images],
                }
            )
            event = adapter.create_event(await adapter.convert_message(incoming))
            if not full_context:
                event.set_extra("_trace_persona_id", PERSONA)
            return event

        async def speak(
            mid,
            choice,
            reply,
            text="同一条输入",
            images=(),
            *,
            collect=False,
            private=None,
            on_tool=None,
            before_send=None,
            stream=False,
        ):
            from astrbot.core.pipeline.process_stage.follow_up import (
                register_active_runner,
                unregister_active_runner,
            )

            nonlocal hooks
            hooks = ctx.companion_hooks
            provider.response = {
                "choice": choice,
                "delivery": "text",
                "reply": reply,
                "private": private or {},
            }
            provider.offer_tool = on_tool is not None
            event = await incoming_event(mid, text, images)
            async with sources.bind(event):
                assert await hooks.admit_direct(event)
                ticket = await hooks.input_journal.accept(event)
                if ticket is None:
                    return None

                if collect:
                    from astrbot.core.astr_main_agent import (
                        MainAgentBuildConfig,
                        collect_initial_request,
                    )

                    req, _ = await collect_initial_request(event,ctx,MainAgentBuildConfig(tool_call_timeout=30))
                    assert req is not None
                else:
                    req = ProviderRequest(prompt=event.message_str,session_id=str(event.unified_msg_origin),
                        conversation=await ctx.conversation_manager.get_conversation(_UMO,cid))
                executor = SimpleNamespace()
                if on_tool is not None:
                    from mcp.types import CallToolResult, TextContent

                    from astrbot.core.agent.tool import FunctionTool, ToolSet

                    async def execute(*args, **kwargs):
                        await on_tool(runner)
                        yield CallToolResult(
                            content=[TextContent(type="text", text="tool finished")]
                        )

                    executor.execute = execute
                    req.func_tool = ToolSet(
                        tools=[
                            FunctionTool(
                                name="observe_turn",
                                description="Offline observation",
                                parameters={"type": "object", "properties": {}},
                                handler=execute,
                            )
                        ]
                    )
                await handler.handler(event, req)
                runner = ToolLoopAgentRunner()
                await runner.reset(
                    provider=provider,
                    request=req,
                    run_context=ContextWrapper(
                        context=SimpleNamespace(context=ctx, event=event)
                    ),
                    tool_executor=executor,
                    agent_hooks=MainAgentHooks(),
                    streaming=stream,
                )
                submission = hooks.input_journal.bind(event, runner)
                runner._host_input_submission = submission
                register_active_runner(event.unified_msg_origin, runner)
                try:
                    responses = run_agent(
                        runner,
                        max_step=2,
                        show_tool_use=False,
                        show_tool_call_result=False,
                    )
                    if stream:
                        from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
                            InternalAgentSubStage,
                        )

                        delivery = InternalAgentSubStage()
                        delivery.conv_manager = ctx.conversation_manager
                        async with delivery._stream_response(
                            event, req, runner, responses
                        ):
                            await stage.process(event)
                    else:
                        async with aclosing(responses):
                            async for _ in responses:
                                if before_send is not None:
                                    await before_send(event)
                                await stage.process(event)
                    assert not event.get_extra("llm_reply_failure_reason")
                    assert event.get_extra("companion_choice") == choice
                    assert event.get_extra("companion_terminal") == "completed"
                    if collect and (not event.is_stopped() or runner.was_aborted()):
                        from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
                            InternalAgentSubStage,
                        )
                        writer=InternalAgentSubStage()
                        writer.conv_manager=ctx.conversation_manager
                        await writer._save_to_history(event,req,runner.get_final_llm_resp(),runner.run_context.messages,
                            runner.stats,user_aborted=runner.was_aborted(),canonical_prefix_length=runner.canonical_prefix_length,
                            context_is_projected=runner.context_is_projected)
                finally:
                    unregister_active_runner(event.unified_msg_origin, runner)
                    await submission.finish(runner)
                return event

        yield SimpleNamespace(
            speak=speak,
            incoming_event=incoming_event,
            adapter=adapter,
            ctx=ctx,
            db=db,
            sources=sources,
            bot=bot,
            generations=generations,
            page=page,
            cid=cid,
            plugin=plugin,
            preferences=preferences,
        )
    finally:
        if preferences is not None:
            await preferences.close()
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_dialogue_replay_and_free_choice_reach_onebot(tmp_path, monkeypatch):
    """Run #10/#88 from raw synthetic QQ events through the native request and send boundaries."""
    from sqlalchemy import text

    from tests.iris_stage2.test_detail_contract import call_real_page

    async with dialogue_transport(tmp_path,monkeypatch) as t:
        db, sources, bot, page, generations=t.db,t.sources,t.bot,t.page,t.generations
        # A replay of 101 must not even ask the model. A new turn with identical
        # input and output has a new id and may speak again, including after a pause.
        decisions = [
            (101, "continue", "接着聊"),
            (101, "continue", "重复一"),
            (101, "continue", "重复二"),
            (102, "continue", "换个话题"),
            (103, "wait", ""),
            (104, "silent", ""),
            (105, "continue", "接着聊"),
            (106, "end", "晚安"),
        ]
        desk_marker = "REAL_DESK_WIRE"
        note_id = None
        accepted = []
        for mid, choice, reply in decisions:
            if mid == 106:
                status, saved = await call_real_page(
                    page.page_desk_drop, body={"kind": "note", "text": desk_marker}
                )
                assert status == 201
                note_id = saved["item"]["id"]
            if event_now:=await t.speak(mid,choice,reply):
                event=event_now
                accepted.append(mid)
        assert accepted == [101, 102, 103, 104, 105, 106]
        assert len(generations) == 6
        assert [row[0] for row in bot.sends] == ["send_private_msg"] * 4
        assert [row[1]["user_id"] for row in bot.sends] == [int(OWNER_ID)] * 4
        assert [row[1]["message"][0]["data"]["text"] for row in bot.sends] == [
            "接着聊",
            "换个话题",
            "接着聊",
            "晚安",
        ]
        async with db.get_db() as session:
            saved = (
                (
                    await session.execute(
                        text(
                            "SELECT json_extract(r.payload,'$.state') FROM companion_heads AS h "
                            "JOIN companion_revisions AS r USING(domain,kind,entry_id,revision) "
                            "WHERE h.kind='accepted_input'"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert saved == ["completed"] * 6
        for protocol_id, expected_text in enumerate(
            ("接着聊", "换个话题", "接着聊", "晚安"), start=8101
        ):
            source = await sources.read(event, str(protocol_id))
            assert source["state"] == "available"
            assert source["text"] == expected_text
            assert source["sender_id"] == SELF_ID
        assert desk_marker in str(generations[-1])
        assert all(desk_marker not in str(call) for call in generations[:-1])
        status, _ = await call_real_page(
            page.page_desk_item_action, body={"action": "dismiss", "id": note_id}
        )
        assert status == 200
        assert (await sources.read(event, "8104"))["state"] != "available"
        assert (await sources.read(event, "8103"))["state"] == "available"
