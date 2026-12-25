"""Exercise source withdrawals at the final history projection, including cached reads."""

import time
from types import SimpleNamespace

import pytest

from astrbot.core.agent.message import Message
from astrbot.core.companion.history import StaleInjectedEvidenceError
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["anchor", "neighbor"])
@pytest.mark.parametrize("warm", [False, True])
async def test_revoke_between_recall_and_provider_projection(
    tmp_path, monkeypatch, target, warm
):
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        now = time.time()
        ev = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="anchor",
            sender_id=OWNER_ID,
            text="歪台灯",
        )
        for i, (key, sender, message) in enumerate(
            [
                ("anchor", OWNER_ID, "歪台灯 ANCHOR_CANARY"),
                ("neighbor", SELF_ID, "月亮向日葵 NEIGHBOR_CANARY"),
                ("other", OWNER_ID, "夜班的花 INDEPENDENT_CANARY"),
            ]
        ):
            await seed_real_source(
                db,
                sources,
                ev,
                key,
                sender_id=sender,
                text=message,
                occurred_at=now - 86400 + i,
            )
        for key, content in (
            ("anchor", "歪台灯又歪了"),
            ("other", "夜班的花又歪了 INDEPENDENT_FACT"),
        ):
            ev.message_obj.message_id = key
            await companion.remember(
                ev,
                await companion.prepare(ev),
                [
                    {
                        "type": "event",
                        "key": key,
                        "content": content,
                        "source_ids": [key],
                    }
                ],
                automatic=False,
            )
        question = "夜班的花和歪台灯又歪了"
        ev = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="ask",
            sender_id=OWNER_ID,
            text=question,
        )
        await seed_real_source(
            db, sources, ev, "ask", sender_id=OWNER_ID, text=question, occurred_at=now
        )
        req = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
        )
        await hooks.prepare(ev, req)
        ev.set_extra("_companion_conversation_id", "withdrawal")
        msgs = [
            Message(
                role="user",
                content=[
                    part.model_copy(deep=True) for part in req.extra_user_content_parts
                ],
            )
        ]
        assert "ANCHOR_CANARY" in str(msgs) and "NEIGHBOR_CANARY" in str(msgs)
        if warm:
            assert "NEIGHBOR_CANARY" in str(
                await companion.history.provider_view(ev, msgs)
            )
        receipt = await sources.record(
            SourceObservation(sources._scope(ev), target, "revoke")
        )
        assert receipt["state"] == "revoked"
        assert (await sources.read(ev, target))["state"] == "revoked"
        try:
            view = await companion.history.provider_view(ev, msgs)
        except StaleInjectedEvidenceError:
            assert await hooks.refresh_stale_injected_context(ev)
            view = await companion.history.provider_view(ev, msgs)
        for result in (
            view,
            await companion.history.provider_view(ev, msgs),
            req.extra_user_content_parts,
        ):
            assert target.upper() + "_CANARY" not in str(result)
            assert "INDEPENDENT_FACT" in str(result)
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
