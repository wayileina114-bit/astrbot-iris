import json
import time
from types import SimpleNamespace

import pytest

from astrbot.core.db.po import CompanionHead, CompanionRevision, SourceHead
from astrbot.core.provider.entities import ProviderRequest

from .test_qq_turn import (
    OWNER_DM,
    PERSONA,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
async def test_same_name_and_multiple_windows(tmp_path, monkeypatch):
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        now = time.time()
        events = []
        for i, (kind, window, sender) in enumerate(
            [
                ("FriendMessage", "200", "200"),
                ("FriendMessage", "201", "201"),
                ("FriendMessage", "202", "202"),
                ("GroupMessage", "500", "201"),
                ("GroupMessage", "500", "200"),
            ]
        ):
            parts = json.loads(OWNER_DM)
            parts[4:] = [kind, window]
            domain = json.dumps(parts, separators=(",", ":"))
            mid = f"m{i}"
            ev = _make_qq_event(
                manager.context,
                domain,
                message_id=mid,
                sender_id=sender,
                sender_name="同名",
                text="你主人也戴了",
            )
            events.append(ev)
            rev = await seed_real_source(
                db,
                sources,
                ev,
                mid,
                sender_id=sender,
                sender_name="同名",
                text="你主人也戴了",
                occurred_at=now - 6 + i,
            )
            key = {
                "domain": domain,
                "kind": "reflection",
                "entry_id": mid,
                "revision": 1,
            }
            async with db.get_db() as s:
                s.add(CompanionHead(**key, allowed=True))
                s.add(
                    CompanionRevision(
                        **key,
                        created_at=now - 6 + i,
                        payload=json.dumps(
                            {
                                "text": "聊了一下",
                                "scope": sources._scope(ev),
                                "mode": "current",
                            }
                        ),
                        source_refs=json.dumps([{"message_id": mid, "revision": rev}]),
                    )
                )
                await s.commit()

        async def gather():
            async with db.get_db() as s:
                return await manager.journal._day_other_window_reflections(
                    s,
                    events[0],
                    OWNER_DM,
                    json.loads(OWNER_DM),
                    manager.context.companion_configuration["memory"],
                    start=now - 30,
                    stop=now + 1,
                    zone=None,
                )

        from datetime import UTC, datetime

        from astrbot.core.companion.life import _recent_group_reflections

        manager.context.persona_id = PERSONA
        life = await _recent_group_reflections(manager.context, datetime.now(UTC))
        assert len(life) == 2
        assert [i["speakers"][0]["role"] for i in life] == ["非主人", "主人"]
        assert all("nickname" not in str(i) for i in life)
        assert (
            life[0]["speakers"][0]["actor"]
            == (await gather())[0]["speakers"][0]["actor"]
        )

        rows = await gather()
        assert len(rows) == 4
        speakers = [r["speakers"][0] for r in rows]
        assert [a["role"] for a in speakers] == ["非主人", "非主人", "非主人", "主人"]
        assert speakers[0]["actor"] == speakers[2]["actor"] != speakers[3]["actor"]
        assert speakers[0]["actor"] != speakers[1]["actor"]
        assert rows[0]["window_key"] != rows[1]["window_key"]
        assert "你主人也戴了" not in str(rows)
        async with db.get_db() as s:
            (await s.get(SourceHead, (sources._scope(events[1]), "m1"))).allowed = False
            await s.commit()
        assert len(await gather()) == 3
        zone = manager.consolidator._resolve_zone(events[0])
        end = datetime.fromtimestamp(now, zone).replace(hour=23, minute=59, second=59)
        prompts = []

        async def endpoint(_system, raw):
            prompts.append(json.loads(raw)["diary"])
            return '{"diary":null}'

        result = await manager.consolidator.write_missing_diary(
            events[0], now=end.timestamp(), llm_call=endpoint
        )
        assert result["state"] == "skipped"
        daily = prompts[0]
        assert daily["sources"][0]["speaker"] == {
            "role": "主人",
            "actor": speakers[3]["actor"],
        }
        assert [x["speakers"][0] for x in daily["other_windows"]] == speakers[1:]

    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_qq_friend_at_provider_boundary(tmp_path, monkeypatch):
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            manager.context,
            OWNER_DM.replace('"200"', '"201"'),
            message_id="m55",
            sender_id="201",
            sender_name="主人",
            text="你主人也戴了",
        )
        await seed_real_source(
            db,
            sources,
            ev,
            "m55",
            sender_id="201",
            sender_name="主人",
            text="你主人也戴了",
            occurred_at=time.time() - 1,
        )
        req = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
        )
        await hooks.prepare(ev, req)
        assert "当前发言者身份=非主人" in _request_evidence_text(req)
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_real_scheduler_non_owner_and_free_reply(tmp_path, monkeypatch):
    from .test_qq_scheduler import scheduled_dialogue

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _,
    ):
        host.ctx.companion_configuration["identity"]["owner_ids"] = ["201"]
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "你主人也戴了？",
            "private": {},
        }
        turn = await host.incoming_event(8206, "我可不是你主人")
        await scheduler.execute(turn)
        assert len(host.generations) == 1
        assert "当前发言者身份=非主人" in str(host.generations[0]["contexts"])
        assert turn.get_extra("_host_delivery_done").result()
        assert "你主人也戴了" in str(host.bot.sends)


def test_role_is_not_a_mention_or_a_nickname():
    from astrbot.core.companion.attribution import participants

    parts = json.loads(OWNER_DM)
    data = participants(
        parts,
        [
            {
                "source_kind": "platform_message",
                "sender_id": "201",
                "sender_name": "主人",
                "mentions": ["200"],
            },
            {"source_kind": "protocol_accepted", "sender_id": "100"},
        ],
        ["200"],
    )
    assert [x["role"] for x in data["speakers"]] == ["非主人"]
    assert data["mentions"][0]["role"] == "主人"
    assert data["mentions"][0]["actor"] != data["speakers"][0]["actor"]


@pytest.mark.asyncio
async def test_exact_read_projection_and_revocation(tmp_path, monkeypatch):
    from astrbot.core.companion import attribution
    from astrbot.core.companion.diary import diary_entry_id, read_panel_diary

    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            manager.context, OWNER_DM, message_id="m1", sender_id="200", text="你好"
        )
        revision = await seed_real_source(
            db,
            sources,
            ev,
            "m1",
            sender_id="200",
            text="你好",
            occurred_at=time.time() - 2,
        )
        day = "2026-01-01"
        eid = diary_entry_id(OWNER_DM, day)
        text = "主人说「你主人也戴了」"
        raw = json.dumps({"content": text, "day": day})
        origins = json.dumps([{"message_id": "m1", "revision": revision}])
        sig = attribution.signature(OWNER_DM, "diary", eid, 1, raw, origins)
        monkeypatch.setattr(
            attribution, "_edits", lambda root: {sig: [0, 2, "一位朋友"]}
        )
        key = {"domain": OWNER_DM, "kind": "diary", "entry_id": eid, "revision": 1}
        async with db.get_db() as s:
            s.add(CompanionHead(**key, allowed=True))
            s.add(
                CompanionRevision(
                    **key, payload=raw, source_refs=origins, created_at=time.time()
                )
            )
            await s.commit()
        panel = await read_panel_diary(db, eid, expected_revision=1)
        assert panel["text"] == "一位朋友说「你主人也戴了」"
        assert (await manager.read_diary(ev, day=day))[0]["content"] == panel["text"]
        assert (
            attribution.corrected_text(OWNER_DM, "diary", eid, 2, raw, origins, text)
            == text
        )
        async with db.get_db() as s:
            (await s.get(SourceHead, (sources._scope(ev), "m1"))).allowed = False
            await s.commit()
        assert not await manager.read_diary(ev, day=day)
        assert (await read_panel_diary(db, eid, expected_revision=1))[
            "state"
        ] != "available"
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


def test_poke_direction_is_not_speech():
    from astrbot.core.companion.attribution import participants

    parts = json.loads(OWNER_DM)
    parts[4:] = ["GroupMessage", "500"]
    action = {"kind": "poke", "actor_id": "201", "target_id": "200"}
    msg = {
        "source_kind": "platform_action",
        "sender_id": "201",
        "platform_action": action,
    }
    people = participants(parts, [msg], ["200"])
    assert not people["speakers"]
    assert people["pokes"][0]["by"]["role"] == "非主人"
    assert people["pokes"][0]["target"]["role"] == "主人"
    action["actor_id"] = "200"
    assert "pokes" not in participants(parts, [msg], ["200"])
