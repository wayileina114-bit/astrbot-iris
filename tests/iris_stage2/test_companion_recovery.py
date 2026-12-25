"""End-to-end feedback across the QQ adapter, committed observations and the Soul store."""

import sqlite3
from contextlib import closing

import pytest

from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_live_input_batch import LookupWire, _adapter, _convert
from tests.iris_stage2.test_live_input_effects import _prepare, _private
from tests.iris_stage2.test_qq_turn import PERSONA


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["before_soul", "after_soul", "revoked"])
async def test_missed_owner_affect_recovers_in_process(
    channels, tmp_path, monkeypatch, failure
):
    c = channels
    adapter = _adapter(c.ctx, LookupWire(tmp_path))
    source = await _convert(adapter, _private(471, "今天遇到一点新鲜事"))

    def count():
        with closing(sqlite3.connect(c.soul.store.db_path)) as db:
            return db.execute(
                "SELECT count(*) FROM vitality_event_dedupe WHERE event_id='chat_affect:471' AND persona_id=?",
                (PERSONA,),
            ).fetchone()[0]

    async def pending():
        from sqlalchemy import select

        from astrbot.core.db.po import CompanionPendingAffect

        async with c.companion.database.get_db() as db:
            return list(
                (await db.execute(select(CompanionPendingAffect.entry_id))).scalars()
            )

    async def outage(*args, **kwargs):
        raise OSError("temporary store outage")

    async with c.source.bind(source):
        await _prepare(c, source)
        with monkeypatch.context() as fault:
            if failure == "after_soul":
                fault.setattr(c.companion.emotions, "acknowledge_mirror", outage)
            else:
                fault.setattr(c.soul, "apply_vitality_event", outage)
            await c.hooks._commit(
                source, {"affect": [{"source_id": "471", "mood": {"curiosity": 0.05}}]}
            )
        assert (
            source.get_extra("companion_feedback_receipt")["affect"][0]["state"]
            == "committed"
        )
        assert await pending() == ["471"]
        assert count() == int(failure == "after_soul")
        if failure == "revoked":
            result = await c.source.record(
                SourceObservation(c.source._scope(source), "471", "revoke")
            )
            assert result["state"] == "revoked"

    for mid in (472, 473):
        follow = await _convert(adapter, _private(mid, "接着聊"))
        async with c.source.bind(follow):
            await _prepare(c, follow)
        assert not await pending()
        assert count() == int(failure != "revoked")


def test_delay_keeps_the_same_decay_as_on_time_processing():
    from astrbot.core.companion.soul.mood_physics import apply_vitality_deltas

    start = apply_vitality_deltas(None, {}, now_ts=20_000)
    delta = {"warmth": 0.04, "curiosity": 0.03}
    on_time = apply_vitality_deltas(start, delta, now_ts=20_000)
    after = apply_vitality_deltas(on_time, {}, now_ts=32_000)
    delayed = apply_vitality_deltas(
        apply_vitality_deltas(start, {}, now_ts=32_000), delta, now_ts=20_000
    )
    assert delayed["last_updated_ts"] == 32_000
    for channel in delta:
        assert delayed[channel] == pytest.approx(after[channel])
