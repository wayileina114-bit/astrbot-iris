"""Runtime boundaries using the production database and request adapters, offline."""

import asyncio
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from astrbot.core.companion.settings import memory_scope_enabled
from tests.iris_stage2.test_live_retrieval import (
    _archive,
    _message,
)
from tests.iris_stage2.test_live_retrieval import (
    retrieval_runtime as retrieval_runtime,
)


@pytest.mark.asyncio
async def test_scope_reads_share_rows_but_not_policy_or_next_transaction(
    retrieval_runtime,
):
    ctx, db, *_ = retrieval_runtime
    ev = await _message(ctx, db, "31210", "周末好吗")
    checks = []

    def observe(conn, cursor, stmt, parameters, *_):
        if "companion_memory_access" in str(parameters):
            checks.append(stmt)

    sql_event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    try:
        async with db.get_db() as session:
            for _ in range(2):
                await session.execute(text("BEGIN"))
                ctx.sources.share_source_validation_rows(session)
                for flag in [True, False, True]:
                    assert (
                        await memory_scope_enabled(
                            session,
                            ev,
                            {"scope_control": {"private_recall_enabled": flag}},
                            "recall",
                        )
                        is flag
                    )
                await session.rollback()
        assert len(checks) == 2
    finally:
        sql_event.remove(db.engine.sync_engine, "before_cursor_execute", observe)


@pytest.mark.asyncio
async def test_vector_tail_survives_same_clock_and_cancelled_page(
    retrieval_runtime, monkeypatch
):
    ctx, db, *_ = retrieval_runtime
    ev = await _message(ctx, db, "32108", "周末去河边吗")
    rows = await _archive(
        db,
        "many",
        datetime.now(UTC).isoformat(),
        [(f"k{i}", f"桥下的灯笼 {i}", "approved") for i in range(67)],
    )
    keys = [v["memory_id"] for v in rows["memories"].values()]
    assert len(keys) == 67
    ctx.companion_configuration["memory"]["retrieval"]["embedding_enabled"] = True
    idx = ctx.companion_vectors.indexer
    await idx.index(ev, keys)
    async with db.get_db() as session:
        await session.execute(text("UPDATE companion_vector_jobs SET updated_at=1"))
        await session.commit()
    original = AsyncSession.execute
    pages = []

    async def page(session, stmt, *args, **kwargs):
        value = await original(session, stmt, *args, **kwargs)
        if "FROM companion_vector_jobs" in str(
            stmt
        ) and "companion_vector_jobs.memory_id" in str(stmt):
            pages.append(stmt)
            if len(pages) == 2:
                raise asyncio.CancelledError
        return value

    monkeypatch.setattr(AsyncSession, "execute", page)
    with pytest.raises(asyncio.CancelledError):
        await idx.available(ev)
    monkeypatch.setattr(AsyncSession, "execute", original)
    current = await idx.available(ev)
    assert len(current) == 67 and {item["memory_id"] for item in current} == set(keys)


@pytest.mark.asyncio
async def test_loopback_client_leaves_remote_https_proxy_and_explicit_headers_alone(
    monkeypatch,
):
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    monkeypatch.setattr(sys, "platform", "win32")
    for endpoint, proxy, explicit, close in [
        ("http://127.0.0.1:4001/v1", "", {}, True),
        ("http://[::1]:4001/v1", "", {}, True),
        ("http://localhost/api", "", {"connection": "keep-alive"}, False),
        ("https://127.0.0.1:4001/api", "", {}, False),
        ("http://127.0.0.1:4001/api", "http://127.0.0.1:4300", {}, False),
        ("https://example.invalid/api", "", {}, False),
    ]:
        client = ProviderOpenAIOfficial._create_http_client(
            SimpleNamespace(custom_headers=explicit),
            {"api_base": endpoint, "proxy": proxy},
        )
        async with client:
            request = client.build_request("POST", endpoint, json={"stream": True})
            assert (request.headers.get("connection") == "close") == close


@pytest.mark.asyncio
async def test_owner_group_words_reach_actual_qq_model_and_tool_and_expire(
    tmp_path, monkeypatch
):
    import hashlib
    import json
    import time

    from astrbot.core.companion.history import HistorySources
    from astrbot.core.db.po import SourceHead, SourceRevision
    from data.plugins.astrbot_plugin_angel_eye.services.history_repository import (
        StarTools,
    )
    from data.plugins.astrbot_plugin_angel_eye.tools.qq_history_tool import (
        QQHistorySearchTool,
    )
    from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue

    monkeypatch.setattr(StarTools, "get_data_dir", lambda *a, **kw: tmp_path)
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _,
    ):
        ctx = host.ctx
        ctx.companion_configuration["memory"]["visibility"] = {
            "allow_self_timeline_everywhere": True,
            "allow_group_public_in_private": False,
            "owner_continuity_groups": ["55777"],
        }
        scope = '["aiocqhttp","default","100","GroupMessage","55777"]'
        async with host.db.get_db() as session:
            ref = None
            for i in range(3):
                payload = {
                    "assets": [],
                    "source_kind": "platform_message" if not i else "protocol_accepted",
                    "sender_id": "600" if not i else "100",
                    "occurred_at": time.time() - 50 + i,
                    "message_id": str(i + 1),
                    "text": [
                        "Other speaker hidden",
                        "I played chess",
                        "I won the game",
                    ][i],
                }
                if i:
                    payload.update(
                        origin_source=ref, origin_sources=[ref], persona_id="Gemini"
                    )
                body = json.dumps(payload)
                rev = hashlib.sha256(body.encode()).hexdigest()
                if not i:
                    ref = {"message_id": "1", "revision": rev}
                attrs = {"scope": scope, "source_id": str(i + 1), "revision": rev}
                session.add(SourceHead(**attrs))
                session.add(SourceRevision(**attrs, content=body))
            await session.commit()
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "知道了。",
            "private": {},
        }
        incoming = await host.incoming_event(86140, "你在群里的表现怎么回事")
        await scheduler.execute(incoming)
        prompt = str(host.generations[-1]["contexts"])
        assert (
            "I played chess" in prompt
            and "I won the game" in prompt
            and "Other speaker hidden" not in prompt
        )
        check = await host.incoming_event(86141, "那个群（55777）")
        tool = QQHistorySearchTool()
        tool.companion_context = ctx
        results = []
        original = provider.text_chat

        async def endpoint(**kw):
            results.append(await tool.run(check, query="", slice=":1"))
            results.append(await tool.run(check, query="", slice=":20", group_id=55000))
            return await original(**kw)

        monkeypatch.setattr(provider, "text_chat", endpoint)
        try:
            await scheduler.execute(check)
        finally:
            tool.history_service.close()
        assert (
            "I won the game" in results[0]
            and "I played chess" not in results[0]
            and "I won the game" not in results[1]
        )
        assert "I played chess" in str(host.generations[-1]["contexts"])
        async with host.db.get_db() as session:
            old = await session.get(SourceHead, (scope, "2"))
            old.allowed = False
            await session.commit()
        view = await HistorySources(ctx.companion).provider_view(
            check, host.generations[-1]["contexts"], record_exposure=False
        )
        assert "I played chess" not in str(view) and "I won the game" in str(view)
        async with host.db.get_db() as session:
            old = await session.get(SourceHead, (scope, "1"))
            old.allowed = False
            await session.commit()
        view = await HistorySources(ctx.companion).provider_view(
            check, host.generations[-1]["contexts"], record_exposure=False
        )
        assert "I played chess" not in str(view) and "I won the game" not in str(view)


@pytest.mark.asyncio
async def test_rerank_with_tight_chat_deadline_can_finish_and_reorder(
    retrieval_runtime, monkeypatch
):
    from astrbot.core.companion.memory import chat_recall_budget

    ctx, db, _, rank = retrieval_runtime
    config = ctx.companion_configuration["memory"]
    config["retrieval"]["mode"] = "rerank"
    config["retrieval_advanced"]["rerank_timeout_ms"] = 2500
    await _archive(
        db,
        "late-rank",
        datetime.now(UTC).isoformat(),
        [(str(i), f"车站旁边的梅花树 记号{i:02}", "approved") for i in range(31)],
    )
    query = "车站旁边的梅花树还记得吗"
    ev = await _message(ctx, db, "9527", query)
    ev.set_extra("_companion_prepared", await ctx.companion.prepare(ev))
    chosen = []

    async def local_rank(query, documents, top_n=None):
        chosen.append(documents[-1])
        await asyncio.sleep(1.031)
        return [
            SimpleNamespace(index=len(documents) - 1 - i, relevance_score=1.0 - i / 50)
            for i in range(min(len(documents), top_n or 8))
        ]

    original = ctx.companion_vectors.rerank

    async def with_admission(*args, **kwargs):
        await asyncio.sleep(0.516)
        return await original(*args, **kwargs)

    monkeypatch.setattr(rank, "rerank", local_rank)
    monkeypatch.setattr(ctx.companion_vectors, "rerank", with_admission)
    async with asyncio.timeout(2.766) as budget:
        with chat_recall_budget(budget):
            hits = await ctx.companion.memory.recall(ev, query, for_injection=True)
    assert len(chosen) == 1 and hits
    assert hits[0]["content"] in chosen[0]
