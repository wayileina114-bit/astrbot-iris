"""Cross-check music recollection through the live desk and provider projection."""

import time
from types import SimpleNamespace

import pytest

from astrbot.core.companion import desk_sources
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_qq_turn import GROUP_WIN


@pytest.mark.asyncio
async def test_music_followup_from_artist(channels, monkeypatch):
    c = channels
    monkeypatch.setattr(
        desk_mri_api, "_desk_directory", lambda: c.soul.store.db_path.parent
    )
    e, _ = await c.ask("origin70", text="给我分享一首歌")
    e.set_extra("_confirmed_media_delivery", "701")
    await desk_mri_api.append_desk_music_card(
        c.ctx, track="蓝色潮汐", uploader="北岸风铃乐团", song_id="vinyl", event=e
    )
    stamp = time.time() + 90 * 86400
    monkeypatch.setattr(desk_sources, "time", SimpleNamespace(time=lambda: stamp))
    _, group = await c.ask("outside70", GROUP_WIN, text="北岸风铃乐团那首歌")
    assert "蓝色潮汐" not in str(group)
    _, initial = await c.ask("artist70", text="北岸风铃乐团那首歌叫什么？")
    assert "蓝色潮汐" in str(initial) and "root_source_id" in str(initial), (
        "artist-only question lost a confirmed share"
    )
    _, later = await c.ask("recall70", text="你上次分享的蓝色潮汐是谁唱的？")
    assert "root_source_id" in str(later) and "北岸风铃乐团" in str(later), (
        "direct follow-up suppressed by incidental recall budget"
    )
    _, silent = await c.ask("background70", text="路上看到蓝色潮汐了")
    assert "root_source_id" not in str(silent)
    _, state = await call_real_page(c.page.page_desk_state)
    card = next(r for r in state["items"] if r["kind"] == "music_card")
    code, _ = await call_real_page(
        c.page.page_desk_item_action, body={"id": card["id"], "action": "dismiss"}
    )
    assert code == 200
    _, gone = await c.ask("removed70", text="你上次分享的蓝色潮汐是谁唱的？")
    assert "root_source_id" not in str(gone) and "北岸风铃乐团" not in str(gone)
