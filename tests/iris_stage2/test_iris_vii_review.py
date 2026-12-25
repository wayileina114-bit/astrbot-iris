"""Exercise paired private review from delivered messages under a bounded backlog."""

import asyncio
import json

import pytest

from astrbot.core.companion.consolidation_schedule import build_domain_event
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["oldest", "newest"])
async def test_backlog_preserves_each_speakers_turn(tmp_path, monkeypatch, order):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        pairs = []
        for i in range(4):
            p.response = {
                "choice": "continue",
                "delivery": "text",
                "reply": f"我想种第{i}盆月季。",
                "private": {},
            }
            e = await h.incoming_event(59000 + i, f"我想种第{i}盆茉莉。")
            await s.execute(e)
            if h.ctx.companion_hooks.tasks:
                await asyncio.gather(*tuple(h.ctx.companion_hooks.tasks))
            (reply,) = e.get_extra("_host_reply_text_ids")
            pairs.append((str(59000 + i), str(reply)))
        c = h.ctx.companion
        evt = build_domain_event(h.ctx, c.domain(e))
        seen = []

        async def model(system, prompt):
            batch = json.loads(prompt)["batch"]
            seen.append([item["message_id"] for item in batch])
            return json.dumps({"memory_reviewed": True, "memories": []})

        if order == "newest":
            pairs.reverse()
        # Read-only probes must not consume pending work.
        capture = h.ctx.companion_configuration["memory"].setdefault(
            "memory_capture", {}
        )
        with monkeypatch.context() as patch:
            patch.setitem(capture, "capture_bot_responses", False)
            _, solo = await c.consolidator.select_pending_batch(
                evt, batch_size=4, order=order
            )
            assert [row["message_id"] for row in solo] == [pair[0] for pair in pairs]
        prepared, odd = await c.consolidator.select_pending_batch(
            evt, batch_size=3, order=order
        )
        assert [row["message_id"] for row in odd] == list(pairs[0])
        assert prepared.current_id == pairs[0][0]
        for k in range(2):
            result = await c.consolidator.consolidate(
                evt, batch_size=4, order=order, llm_call=model
            )
            assert seen[k] == [
                source for pair in pairs[k * 2 : k * 2 + 2] for source in pair
            ], "review separated a reply from its owner turn"
            assert result["reviewed_count"] == 2
        assert (await c.consolidator.consolidate(evt, batch_size=4, llm_call=model))[
            "state"
        ] == "empty"
        assert len(seen) == 2
