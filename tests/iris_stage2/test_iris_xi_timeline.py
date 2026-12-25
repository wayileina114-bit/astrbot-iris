"""Replay the timing and topic sequence of a private QQ incident offline."""

import asyncio
import json
import time
from datetime import datetime

import pytest
from sqlalchemy import select

from astrbot.core.db.po import CompanionRevision
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue


@pytest.mark.asyncio
async def test_evening(tmp_path, monkeypatch):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        from astrbot.core import source_manager

        now = int(time.time())

        class Clock:
            def __getattr__(self, name):
                return getattr(time, name)

            def time(self):
                return now - delta + (1 if delta else 0)

        monkeypatch.setattr(source_manager, "time", Clock())
        story = [
            (22323, "饭后甜点想吃布丁", "我也想尝一口。"),
            (21828, "我哪有偷偷溜走", "知道你会回来。"),
            (7915, "刚才打游戏回慢了", "没事呀。"),
            (4819, "选中辣吧", "好呀。"),
            (489, "我跟你喝一样的", "那就两瓶豆奶。"),
            (384, "给你顺顺毛", "舒服。"),
            (216, "抱抱你", "抱紧了。"),
            (107, "想抱多久都行", "那我再靠一会儿。"),
            (0, "嗯嗯~", "我忽然想起午后的布丁。"),
        ]
        mixed = "主人一边解释打游戏回慢了一边给我顺顺毛，我想起饭后甜点。"
        for i, (delta, a, b) in enumerate(story):
            p.response = {
                "choice": "continue",
                "delivery": "text",
                "reply": b,
                "private": {"reflection": mixed if i == 8 else "窝着很暖和"},
            }
            e = await h.incoming_event(7700 + i, a)
            e.message_obj.raw_message["time"] = e.message_obj.timestamp = now - delta
            await s.execute(e)
            if h.ctx.companion_hooks.tasks:
                await asyncio.gather(*tuple(h.ctx.companion_hooks.tasks))

        def body(m):
            return (
                "".join(getattr(x, "text", "") for x in m.content)
                if isinstance(m.content, list)
                else m.content
            )

        from tests.iris_stage2.test_autonomy_pipeline import _UMO

        saved = await h.ctx.conversation_manager.get_conversation(_UMO, h.cid)
        assert saved and "嗯嗯" in str(json.loads(saved.history))
        assert "[QQ " not in str(json.loads(saved.history)) and "short_ack" not in str(
            json.loads(saved.history)
        )
        wire = h.generations[-1]["contexts"]
        users = [body(m) for m in wire if m.role == "user"]
        assert len(users) == 9
        for (delta, a, _), txt in zip(story[:-1], users[:-1], strict=True):
            assert (
                a in txt
                and datetime.fromtimestamp(now - delta).astimezone().isoformat() in txt
            )
        metrics = e.get_extra("_timeline_last_attempt")
        assert metrics["short"] and metrics["focus"] and metrics["answered"] == 8
        assert metrics["timed_inputs"] == 8 and metrics["attempt"] == 1
        assert "打游戏" not in str(metrics)
        assert "short_ack" in users[-1] and "我再靠一会儿" not in users[-1]
        assert users[-1].count("窝着很暖和") <= 1
        assert "午后的布丁" in str(h.bot.sends[-1])
        async with h.ctx.companion.database.get_db() as db:
            rows = (
                await db.scalars(
                    select(CompanionRevision).where(
                        CompanionRevision.kind == "reflection"
                    )
                )
            ).all()
            row = next(x for x in rows if json.loads(x.payload)["text"] == mixed)
            refs = json.loads(row.source_refs)
            assert refs[0]["message_id"] == "7708"
            assert {"7700", "7702"} <= {
                x["message_id"] for x in refs if x.get("relation") == "recalled"
            }
            assert json.loads(row.payload)["time_basis"] == "impression"
        from astrbot.core.companion.life import load_life_wake_inputs

        _, private = await load_life_wake_inputs(h.ctx, now=datetime.now().astimezone())
        assert mixed in str(private["owner_private_context"])
        assert "recalled_at" in str(private["owner_private_context"])
        journal = h.ctx.companion.journal
        async with h.ctx.companion.database.get_db() as db:
            entries = await journal._day_domain_reflections(
                db,
                e,
                h.ctx.companion.domain(e),
                start=now - 30000,
                stop=now + 3600,
                zone=datetime.now().astimezone().tzinfo,
            )
            assert any(x.get("recalled_at") and mixed in x["text"] for x in entries)
        await h.ctx.sources.record(
            SourceObservation(h.ctx.sources._scope(e), "7702", "revoke")
        )
        _, after = await load_life_wake_inputs(h.ctx, now=datetime.now().astimezone())
        assert mixed not in str(after["owner_private_context"])
        async with h.ctx.companion.database.get_db() as db:
            remaining = await journal._day_domain_reflections(
                db,
                e,
                h.ctx.companion.domain(e),
                start=now - 30000,
                stop=now + 3600,
                zone=datetime.now().astimezone().tzinfo,
            )
            assert mixed not in str(remaining)
            assert "窝着很暖和" in str(remaining)


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "quote",
        "missing",
        "other",
        "late",
        "batch",
        "different",
        "repeat",
        "dict",
    ],
)
def test_temporal_boundary(case):
    from types import SimpleNamespace

    from astrbot.core.agent.message import HistorySourceBinding, Message, TextPart
    from astrbot.core.companion.turn_timeline import project, recalled

    data = {
        ("a", "1" * 64): ("user", "在院里赏花", 1700001000, None),
        ("b", "1" * 64): (
            "assistant",
            "喜欢吗",
            1700001010,
            "a" if case != "different" else "x",
        ),
    }
    if case == "missing":
        del data[("b", "1" * 64)]
    source = SimpleNamespace(
        message_id="c",
        sender_id="200",
        occurred_at=1700001005 if case == "late" else 1700001200,
        reply_to=("a",) if case == "quote" else (),
        media_parts=(),
        text="嗯嗯~",
    )
    prep = SimpleNamespace(domain="d", execution=None, current_id="c", sources=[source])
    d = {
        "_timeline_owner": "d",
        "_timeline_verified": ("s", "p", data),
        "_trace_persona_id": "q" if case == "other" else "p",
        "_companion_prepared": prep,
        "_companion_batch_refs": [("a", "1" * 64)] if case == "batch" else [],
    }
    ev = SimpleNamespace(
        get_extra=d.get, set_extra=d.__setitem__, get_sender_id=lambda: "200"
    )

    def msg(role, body, ref):
        m = Message(role=role, content=[TextPart(text=body)])
        m._source_binding = HistorySourceBinding("s", "p", ((ref, "1" * 64),))
        return m

    messages = [
        msg("user", "在院里赏花", "a"),
        msg("assistant", "喜欢吗", "b"),
        msg("user", "嗯嗯~", "c"),
    ]
    messages[-1]._current_model_turn = True
    if case == "repeat":
        messages.insert(0, msg("user", "在院里赏花", "z"))
        data[("z", "1" * 64)] = data[("a", "1" * 64)]
    before = str(messages)
    wire = (
        project(ev, [x.model_dump() for x in messages], messages)
        if case == "dict"
        else project(ev, messages)
    )
    assert ("short_ack" in str(wire)) == (case in {"normal", "repeat", "dict"})
    assert before == str(messages)
    if case in {"quote", "other", "repeat", "batch"}:
        assert not recalled(ev, prep, "我在院里赏花")
    if case == "other":
        assert "[QQ " not in str(wire)


def test_provenance_dedup():
    from astrbot.core.companion.turn_timeline import compact_evidence

    a = {"content": "喝茶", "subject_id": "1", "revision": 1}
    data = {"memory": [a, dict(a), dict(a, subject_id="2"), dict(a, revision=2)]}
    assert compact_evidence(data)["duplicates"] == 1
    assert len(data["memory"]) == 3


@pytest.mark.asyncio
async def test_decision_log_excludes_payload_and_preserves_errors(monkeypatch):
    from astrbot.core.provider import decision

    calls = []

    from unittest.mock import AsyncMock, MagicMock

    async def ask(questions, state):
        if state:
            raise TimeoutError("private failure")
        return questions

    adapter = MagicMock(spec=decision.DecisionProvider)
    adapter.ask = AsyncMock(side_effect=ask)

    monkeypatch.setattr(
        decision.logger, "info", lambda fmt, *args: calls.append(fmt % args)
    )
    service = decision.DecisionService(None)
    kwargs = {"provider_id": "private route", "provider": adapter}
    questions = {"private topic": "private body"}
    assert await service.ask(questions, **kwargs) is questions
    with pytest.raises(TimeoutError, match="private failure"):
        await service.ask(questions, True, **kwargs)
    assert len(calls) == 2 and "private" not in str(calls)
    assert "outcome=returned" in calls[0] and "questions=1" in calls[0]
    assert "outcome=TimeoutError" in calls[1]
