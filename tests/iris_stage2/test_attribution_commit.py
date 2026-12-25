"""Test attribution at the durable write boundary, including delayed consolidation."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from astrbot.core.companion.consolidation import record_consolidation_turn
from astrbot.core.db.po import CompanionRevision
from astrbot.core.provider.entities import ProviderRequest
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest_asyncio.fixture
async def runtime(tmp_path, monkeypatch):
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    companion.context.companion_configuration["memory"]["memory_capture"] = {
        "enabled": True,
        "extract_stable_facts": True,
        "capture_user_messages": True,
    }

    async def message(mid, text):
        event = _make_qq_event(
            companion.context, OWNER_DM, message_id=mid, sender_id=OWNER_ID, text=text
        )
        await seed_real_source(
            db,
            sources,
            event,
            mid,
            sender_id=OWNER_ID,
            text=text,
            occurred_at=time.time(),
        )
        return event

    async def read():
        async with db.get_db() as session:
            rows = await session.scalars(
                select(CompanionRevision).where(CompanionRevision.kind == "memory")
            )
            return [
                (json.loads(row.payload), json.loads(row.source_refs), row.entry_id)
                for row in rows
            ]

    try:
        yield companion, hooks, message, read
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_text", "field", "kind", "expected"),
    [
        ("她说我最喜欢桂花茶", "type", "preference", False),
        ("她说我最喜欢桂花茶", "memory_type", "preference", False),
        ("她说我最喜欢桂花茶", "type", "偏好", False),
        ("她说我最喜欢桂花茶", "type", " Preference ", False),
        ("她说：“我最喜欢桂花茶。”我喜欢咖啡。", "type", "preference", False),
        ("她说她爱咖啡。我自己一直最喜欢桂花茶。", "type", "preference", True),
        ("她说她爱咖啡，我最喜欢桂花茶", "type", "偏好", True),
        ("我一直喜欢桂花茶，她说她喜欢咖啡。", "type", "preference", True),
        ("我喜欢咖啡，她最喜欢桂花茶。", "type", "preference", False),
        ("她说，我最喜欢桂花茶。", "type", "preference", False),
        ("她说她最喜欢桂花茶，但我不喜欢桂花茶。", "type", "preference", False),
        ("我最喜欢“桂花茶”", "type", "preference", True),
        ("我说我喜欢桂花茶。", "type", "preference", True),
        ("我喜欢桂花茶。今天暂时没兴致。", "type", "preference", True),
        ("我不是不喜欢桂花茶。", "type", "preference", False),
        ("我最喜欢桂花茶", "type", "preference", True),
        ("我最喜欢桂花茶", "memory_type", "偏好", True),
    ],
)
async def test_attribution_by_cited_claim(runtime, source_text, field, kind, expected):
    companion, hooks, message, read = runtime
    event = await message("tea", source_text)
    request = ProviderRequest(
        conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
    )
    await hooks.prepare(event, request)
    candidate = {
        field: kind,
        "key": "tea",
        "content": "主人最喜欢桂花茶",
        "source_ids": ["tea"],
    }
    await hooks._commit(event, {"memory": [candidate]})
    rows = await read()
    assert len(rows) == int(expected)
    if expected:
        payload, source_refs, _ = rows[0]
        assert payload["subject_id"] == OWNER_ID
        assert payload["memory_type"] == "preference"
        assert source_refs[0]["message_id"] == "tea"
        recalled = await companion.recall(event, "桂花茶", for_injection=True)
        assert any(row["content"] == candidate["content"] for row in recalled)


@pytest.mark.asyncio
async def test_distinct_preferences_survive_same_turn_and_correction(runtime):
    companion, hooks, message, read = runtime
    event = await message("mixed", "朋友说：“我喜欢咖啡。”我自己一直喜欢桂花茶。")
    await hooks.prepare(
        event,
        ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA)),
    )
    await hooks._commit(
        event,
        {
            "memory": [
                {
                    "type": "preference",
                    "key": "tea",
                    "content": "主人喜欢桂花茶",
                    "source_ids": ["mixed"],
                },
                {
                    "memory_type": "偏好",
                    "key": "coffee",
                    "content": "主人喜欢咖啡",
                    "source_ids": ["mixed"],
                },
                {
                    "type": "fact",
                    "key": "discussion",
                    "content": "朋友聊到咖啡",
                    "source_ids": ["mixed"],
                },
            ]
        },
    )
    initial = await read()
    assert {row[0]["content"] for row in initial} == {"主人喜欢桂花茶", "朋友聊到咖啡"}
    identity = next(row[2] for row in initial if row[0]["memory_type"] == "preference")

    event = await message("revise", "她说的是咖啡。我后来更喜欢乌龙茶了。")
    await hooks.prepare(
        event,
        ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA)),
    )
    proposal = {
        "operation": "revise",
        "memory_id": identity,
        "expected_revision": 1,
        "type": "preference",
        "key": "tea",
        "content": "主人更喜欢乌龙茶",
        "source_ids": ["revise"],
    }
    await hooks._commit(event, {"memory": [proposal]})
    assert any(
        row[0]["content"] == "主人更喜欢乌龙茶" and row[2] == identity
        for row in await read()
    )

    event = await message("remove", "那是她说的。请忘记那条喝茶偏好。")
    await hooks.prepare(
        event,
        ProviderRequest(conversation=SimpleNamespace(history="[]", persona_id=PERSONA)),
    )
    await hooks._commit(
        event,
        {
            "memory": [
                {
                    **proposal,
                    "operation": "retract",
                    "expected_revision": 2,
                    "content": "",
                    "source_ids": ["remove"],
                }
            ]
        },
    )
    assert (await companion.read_memory(event, identity))["state"] == "unavailable"


@pytest.mark.asyncio
async def test_consolidation_uses_each_cited_source_not_latest_message(runtime):
    companion, _, message, read = runtime
    for mid, body in (("reported", "她说我爱吃草莓"), ("own", "我一直喜欢吃橘子")):
        event = await message(mid, body)
        prepared = await companion.prepare(event)
        receipt = await record_consolidation_turn(companion, event, prepared)
        assert receipt["state"] == "committed"

    model = AsyncMock(
        return_value=json.dumps(
            {
                "memory_reviewed": True,
                "memories": [
                    {
                        "memory_type": "偏好",
                        "key": "other",
                        "content": "主人爱吃草莓",
                        "source_ids": ["reported"],
                    },
                    {
                        "memory_type": "preference",
                        "key": "own",
                        "content": "主人爱吃橘子",
                        "source_ids": ["own"],
                    },
                ],
            }
        )
    )
    result = await companion.consolidator.consolidate(event, llm_call=model)
    model.assert_awaited_once()
    rows = await read()
    assert [payload["content"] for payload, _, _ in rows] == ["主人爱吃橘子"], result
    assert [ref["message_id"] for ref in rows[0][1]] == ["own"]
    assert result["reviewed_count"] == 2

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    ["revision", "correction", "dream", "plan", "hypothetical_or_quote", "wrong_actor"],
)
async def test_private_consolidation_grounding(runtime, mode):
    companion, _, message, read = runtime

    async def turn(mid, body, proposal):
        event = await message(mid, body)
        await record_consolidation_turn(
            companion, event, await companion.prepare(event)
        )

        async def generate(_system, prompt):
            assert any(row["message_id"] == mid for row in json.loads(prompt)["batch"])
            return json.dumps(
                {
                    "memory_reviewed": True,
                    "memories": [
                        {
                            "key": "trip",
                            "type": "event",
                            "source_ids": [mid],
                            **proposal,
                        }
                    ],
                }
            )

        await companion.consolidator.consolidate(event, llm_call=generate)

    if mode in {"revision", "correction"}:
        await turn("old", "上次去的是南站", {"content": "去了南站"})
        identity = (await read())[0][2]
        await turn(
            "new",
            "后来改去北站了" if mode == "revision" else "你听错了，是北站",
            {
                "content": "去了北站",
                "operation": "revise",
                "memory_id": identity,
                "expected_revision": 1,
                "change_kind": mode,
                "subject": "owner",
                "epistemic_mode": "confirmed_fact",
            },
        )
        rows = await read()
        assert len(rows) == 2
        item = next(row[0] for row in rows if row[0]["content"] == "去了北站")
        assert item["revision_kind"] == mode
        assert item.get("former_claim") == ("去了南站" if mode == "revision" else None)
    else:
        source = {
            "dream": "昨晚梦见我在海上建了座小屋",
            "plan": "明年打算去海边搭小屋",
            "hypothetical_or_quote": "假如能住在海边就好了",
            "wrong_actor": "我去过海边的小屋",
        }[mode]
        await turn(
            "one",
            source,
            {
                "content": source,
                "subject": "self" if mode == "wrong_actor" else "owner",
                "epistemic_mode": "confirmed_fact" if mode == "wrong_actor" else mode,
                "change_kind": "new",
            },
        )
        rows = await read()
        if mode in {"dream", "plan"}:
            assert (
                len(rows) == 1
                and rows[0][0]["reality_level"] == mode
                and rows[0][0]["subject_id"] == OWNER_ID
            )
        else:
            assert not rows
