import asyncio
import time
from datetime import datetime, timedelta

import pytest

from astrbot.core.companion.life import load_life_wake_inputs
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue
from tests.test_life_chat_reconnection import make_context as make_context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["keep", "revoke", "silent", "origin", "switch", "accept"]
)
async def test_own_reply(tmp_path, monkeypatch, case):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        fact = "我钻进你怀里打盹"
        p.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "我钻进你怀里打盹，想留在这儿。",
            "private": {},
        }
        e = await h.incoming_event(7201, "来我怀里睡一会儿吧。")
        e.message_obj.timestamp = int(time.time())
        e.message_obj.raw_message["time"] = e.message_obj.timestamp
        await s.execute(e)
        ctx = h.ctx
        if ctx.companion_hooks.tasks:
            await asyncio.gather(*tuple(ctx.companion_hooks.tasks))
        ids = e.get_extra("_host_reply_text_ids")
        now = datetime.now().astimezone() + timedelta(minutes=51)
        public, private = await load_life_wake_inputs(ctx, now=now)
        assert ids
        assert fact not in str(public)

        messages = private["owner_private_context"]["recent_owner_messages"]
        assert [(m["sender"], m["text"]) for m in messages] == [
            ("owner", "来我怀里睡一会儿吧。"),
            ("self", p.response["reply"]),
        ]
        assert fact in str(private["owner_private_context"])
        assert fact not in str(private["private_timeline"])
        import json

        from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot

        bot = OfflineOneBot(tmp_path)
        planner = bot.attach(ctx.companion, now.timestamp)
        ctx.companion_configuration["proactive"].update(
            quiet_hours_start=0, quiet_hours_end=0
        )
        sent = list(bot.sends)
        assert len(sent) == 1 and fact in str(sent)
        seen = []

        async def decide(**kw):
            plan = json.loads(kw["prompt"])
            seen.append(fact in str(plan))
            assert "_dialogue_refs" not in str(plan)
            if seen[-1] and case == "accept":
                return json.dumps({"action": "accept_public_plan"})
            if seen[-1] and case == "switch":
                bot._wsr_api_clients.clear()
            if seen[-1] and case == "silent":
                return json.dumps({"action": "stay_silent"})
            if seen[-1] and case in {"revoke", "origin"}:
                await ctx.sources.record(
                    SourceObservation(
                        ctx.sources._scope(e),
                        ids[0] if case == "revoke" else "7201",
                        "revoke",
                    )
                )
            return json.dumps(
                {
                    "action": "live_activity",
                    "life_state": {
                        "current_activity": "听雨翻画册" if seen[-1] else "整理画笔",
                        "location": "画室",
                    },
                }
            )

        planner._llm_call = decide
        try:
            outcome = await planner.run_once(force=True)
        finally:
            await planner.close()
        from astrbot.core.companion.life import list_life_entries

        entries = await list_life_entries(
            ctx.companion.database, include_owner_scene=True
        )
        assert ("听雨翻画册" in str(entries)) == (case == "keep")
        assert ("整理画笔" in str(entries)) == (case == "accept")
        assert bot.sends == sent
        assert seen == [False, True]
        if case == "switch":
            assert outcome == "active_chat_deferred"
        if case in {"revoke", "origin"}:
            assert outcome == "active_chat_deferred"

            _, after = await load_life_wake_inputs(ctx, now=now)
            assert fact not in str(after["owner_private_context"])
            assert ("来我怀里睡一会儿吧。" in str(after["owner_private_context"])) == (
                case == "revoke"
            )


@pytest.mark.asyncio
async def test_separate_preferences(make_context):
    from tests.test_life_chat_reconnection import NOW, OWNER_DOMAIN, _write

    ctx = await make_context("contrast")
    async with ctx.companion.database.get_db() as db:
        for n, (sid, content) in enumerate(
            [("42", "我爱薄荷"), ("123", "我爱桂花"), ("123", "我改喝红茶")]
        ):
            _write(
                db,
                (OWNER_DOMAIN, "memory", str(n)),
                None,
                {
                    "_legacy_import": {"source": "test"},
                    "memory_type": "preference",
                    "subject_id": sid,
                    "_behavior_key": "tea",
                    "content": content,
                },
                NOW.timestamp() - 30 + n,
            )
        await db.commit()
    public, private = await load_life_wake_inputs(ctx, now=NOW)
    assert "薄荷" not in str(public)
    rows = private["owner_private_context"]["recent_memories"]
    assert [(r.get("subject"), r["content"]) for r in rows] == [
        ("owner", "我改喝红茶"),
        ("self", "我爱薄荷"),
    ]


@pytest.mark.asyncio
async def test_light_summary(channels):
    from sqlalchemy import event

    c = channels
    c.page.plugin.services.scheduler = None
    c.page.plugin.tools = []
    queries = []

    def capture(conn, cursor, sql, *args):
        if any(
            t in sql.lower()
            for t in (
                "companion_heads",
                "vector_jobs",
                "visual_jobs",
                "audio_jobs",
                "action_jobs",
                "source_heads",
            )
        ):
            queries.append(sql)

    engine = c.db.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        code, payload = await call_real_page(
            c.page.status, query={"projection": "summary"}
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert code == 200
    records = payload["records"]
    assert all(
        k in records
        for k in (
            "entries",
            "vector_jobs",
            "visual_jobs",
            "audio_jobs",
            "action_jobs",
            "source_records",
        )
    )
    print("COUNTS", len(queries))
    assert 1 <= len(queries) <= 2


@pytest.mark.asyncio
async def test_dream_is_not_a_shared_event(make_context):
    from tests.test_life_chat_reconnection import NOW, OWNER_DOMAIN, _write

    ctx = await make_context("dream")
    async with ctx.companion.database.get_db() as db:
        _write(
            db,
            (OWNER_DOMAIN, "memory", "dream"),
            None,
            {
                "_legacy_import": {"source": "test"},
                "memory_type": "event",
                "subject_id": "42",
                "author_id": "123",
                "reality_level": "dream",
                "content": "我们登上了土星环",
            },
            NOW.timestamp() - 10,
        )
        await db.commit()
    public, private = await load_life_wake_inputs(ctx, now=NOW)
    assert "土星环" not in str(public)
    row = private["owner_private_context"]["recent_memories"][0]
    assert row["content"] == "我们登上了土星环"
    assert row.get("reality_level") == "dream"
    assert row["subject"] == "self" and row["author"] == "owner"
