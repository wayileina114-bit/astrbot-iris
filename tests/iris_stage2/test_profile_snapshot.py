"""Real host provenance checks for private profiles and replay."""

import asyncio
import json

import pytest

from tests.iris_stage2.test_live_retrieval import _indexed, _message, retrieval_runtime  # noqa: F401
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
async def test_profile_rechecks_config_without_rewriting_history(tmp_path, monkeypatch):
    db, src, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        parts = json.loads(OWNER_DM)
        parts[-1] = "7981"
        event = _make_qq_event(
            manager.context,
            json.dumps(parts, separators=(",", ":")),
            message_id="701",
            sender_id="7981",
            text="你好",
        )
        await seed_real_source(db, src, event, "701", sender_id="7981", text="你好")
        prep = await manager.prepare(event)
        event.set_extra("_companion_prepared", prep)
        event.set_extra("_companion_hook_owner", hooks)
        cfg = manager.context.companion_configuration["identity"]
        cfg["owner_ids"] = ["7981"]
        claim = "- 小鱼（7981），是“猫咪 (Gemini)”的主人。"
        control = (
            "- 知道主人是谁，引用“主人我爱你”。\n- 小鱼（7981），是“另一只猫”的主人。"
        )
        body = "\n".join(
            [
                "## 他是谁",
                claim,
                control,
                "## 怎么相处",
                "- 自然交流",
                "## 重要的事",
                "- 茶",
                "## 最近的状态",
                "- 无",
                "## 进行中的事",
                "- 无",
            ]
        )
        svc = manager.dossier
        assert (await svc.update(event, prep, content=body))["ok"]
        assert claim in (await svc.read(event))["content"]
        cfg["owner_ids"] = [OWNER_ID]
        view = (await svc.read(event))["content"]
        assert claim not in view and control in view and "小鱼（7981）" in view
        async with db.get_db() as session:
            assert (
                claim
                not in (await svc._read_in_session(session, event, for_injection=True))[
                    "content"
                ]
            )
        cfg["owner_ids"] = ["7981"]
        assert claim in (await svc.read(event))["content"]
        cfg["owner_ids"] = [OWNER_ID]
        assert (await svc.update(event, prep, content=body, expected_revision=1))["ok"]
        cfg["owner_ids"] = ["7981"]
        assert claim not in (await svc.read(event))["content"]
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_optional_rank_leaves_time_for_local_results(
    retrieval_runtime,  # noqa: F811
    monkeypatch,
):
    from astrbot.core.companion.memory import chat_recall_budget

    ctx, db, embed, _ = retrieval_runtime
    question = "山野大桥附近有间木屋吗？"
    event = await _message(ctx, db, "8300", question)
    await _indexed(ctx, db, event)
    started = asyncio.Event()

    async def stall(*args, **kwargs):
        started.set()
        await asyncio.sleep(10)

    monkeypatch.setattr("astrbot.core.companion.memory.memory_semantic_scores", stall)
    async with asyncio.timeout(2.7) as limit:
        with chat_recall_budget(limit):
            result = await ctx.companion.recall(event, question, for_injection=True)
    assert started.is_set()
    assert any("VECTOR_BRIDGE" in row["content"] for row in result)


@pytest.mark.asyncio
async def test_preflight_reuse_cannot_mask_revocation(tmp_path, monkeypatch):
    from astrbot.core.agent.message import HistorySourceBinding, Message
    from astrbot.core.db.po import SourceHead

    db, src, m, soul, hooks, refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        event = _make_qq_event(
            m.context, OWNER_DM, message_id="701", sender_id=OWNER_ID, text="new"
        )
        await seed_real_source(db, src, event, "701", sender_id=OWNER_ID, text="new")
        rv = await seed_real_source(
            db, src, event, "700", sender_id=OWNER_ID, text="old"
        )
        event.set_extra("_companion_prepared", await m.prepare(event))
        msg = Message(role="user", content="old")
        key = (src._scope(event), "700")
        msg._source_binding = HistorySourceBinding(
            key[0], event.get_extra("_trace_persona_id"), (("700", rv),)
        )
        assert await m.history.provider_view(event, [msg], record_exposure=False)
        async with db.get_db() as session:
            head = await session.get(SourceHead, key)
            head.allowed = False
            await session.commit()
        assert not await m.history.provider_view(event, [msg])
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_background_external_revision_and_persona(tmp_path, monkeypatch):
    from astrbot.core.companion.authority import domain_derivation_available
    from astrbot.core.db.po import ExternalSourceHead

    db, src, m, soul, hooks, refs = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        ev = _make_qq_event(
            m.context, OWNER_DM, message_id="420", sender_id=OWNER_ID, text="probe"
        )
        origin = {
            "scope": src._scope(ev),
            "namespace": "album",
            "source_id": "cover",
            "revision": "one",
        }
        pointer = {**origin, "persona_id": json.loads(OWNER_DM)[3]}
        payload = {"_derivation": {"external": [pointer]}}
        async with db.get_db() as session:
            head = ExternalSourceHead(**origin, allowed=True)
            session.add(head)
            await session.commit()
            assert await domain_derivation_available(session, OWNER_DM, payload)
            pointer["persona_id"] = "other"
            assert not await domain_derivation_available(session, OWNER_DM, payload)
            pointer["persona_id"] = json.loads(OWNER_DM)[3]
            head.allowed = False
            await session.commit()
            assert not await domain_derivation_available(session, OWNER_DM, payload)
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
