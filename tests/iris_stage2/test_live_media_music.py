"""Only the selected version was sent. Transport never proves playback."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.soul.living_snapshot import (
    LivingSnapshot,
    OwnerScope,
    render_owner_synergy_brief,
)
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.sleep_memory import scope_domain_hash
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import VitalityEventStore
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

_listen_music_models = pytest.importorskip(
    "data.plugins.astrbot_plugin_listen_music.core.models",
    reason="requires optional plugin astrbot_plugin_listen_music",
)
_listen_music_main = pytest.importorskip(
    "data.plugins.astrbot_plugin_listen_music.main",
    reason="requires optional plugin astrbot_plugin_listen_music",
)
BilibiliCandidate = _listen_music_models.BilibiliCandidate
LocalMedia = _listen_music_models.LocalMedia
DeliveryResult = _listen_music_main.DeliveryResult
ListenMusicPlugin = _listen_music_main.ListenMusicPlugin
_DeliveryMode = _listen_music_main._DeliveryMode
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
async def test_same_title_different_versions_no_assumed_playback(tmp_path, monkeypatch):
    """#50. Same title on two real candidate IDs must remain two shares."""
    directory = tmp_path / "desk"
    directory.mkdir()
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: directory)
    monkeypatch.setattr(
        "astrbot.core.companion.soul.service.resolve_owner_rem_domain",
        AsyncMock(return_value=OWNER_DM),
    )
    soul = SoulService(store=SoulStateStore(tmp_path / "soul.db"))
    ctx = SimpleNamespace(
        companion_configuration={"identity": {"owner_ids": [OWNER_ID]}},
        companion=SimpleNamespace(persona_id=PERSONA),
        companion_soul=soul,
    )
    plugin = ListenMusicPlugin(ctx)
    plugin._media = SimpleNamespace(release=AsyncMock())
    event = SimpleNamespace(
        is_private_chat=lambda: True,
        get_sender_id=lambda: OWNER_ID,
        get_self_id=lambda: "bot-1",
        get_group_id=lambda: "",
        get_platform_name=lambda: "aiocqhttp",
        message_obj=SimpleNamespace(
            raw_message={
                "sub_type": "friend",
                "message_type": "private",
                "post_type": "message",
                "user_id": OWNER_ID,
                "self_id": "bot-1",
            }
        ),
    )
    sent = []

    async def send(chain):
        sent.append(chain.chain[0].name)

    event.send = send

    async def share(bvid, uploader):
        candidate = BilibiliCandidate(
            bvid=bvid, cid=101, title="雨巷", uploader=uploader, duration_ms=30000
        )
        sound = tmp_path / (bvid + ".mp3")
        sound.write_bytes(b"offline")
        media = LocalMedia(sound, sound.name, "audio/mpeg", 7)
        await plugin._send_delivery(
            event, DeliveryResult(candidate, media), _DeliveryMode.DOWNLOAD
        )

    try:
        await share("BV1000000001", "原唱版上传者")
        await share("BV1000000002", "翻唱版上传者")
        await share("BV1000000002", "翻唱版上传者")
        assert sent == ["BV1000000001.mp3", "BV1000000002.mp3", "BV1000000002.mp3"]
        assert plugin._media.release.await_count == 3
        cards = await soul.store.list_desk_objects(PERSONA)
        assert len(cards) == 2
        assert {row["payload"]["author"] for row in cards} == {
            "原唱版上传者",
            "翻唱版上传者",
        }
        assert len({row["payload"]["version_key"] for row in cards}) == 2
        assert all(row["payload"]["playback_confirmed"] is False for row in cards)

        now = time.time() + 1
        facts = VitalityEventStore(soul.store.db_path).list_day_facts(
            PERSONA, now - 90, now
        )
        assert len(facts) == 2 and all(f.kind == "music_shared" for f in facts)
        assert all("分享" in f.safe_label and "听了" not in f.safe_label for f in facts)
        clues = desk_mri_api.read_recent_desk_clues(
            directory / "desk_hub.json",
            now_ts=now,
            persona_id=PERSONA,
            domain_hash=scope_domain_hash(OWNER_DM),
        )
        assert len(clues) == 2
        assert all("听过" not in clue and "雨巷" in clue for clue in clues)
        assert any("原唱版上传者" in clue for clue in clues)
        assert any("翻唱版上传者" in clue for clue in clues)
        synergy = await soul.owner_private_synergy_brief(PERSONA, now_ts=now)
        snap = LivingSnapshot(
            scope=OwnerScope(
                instance_id="stage",
                adapter_id="aiocqhttp",
                principal_id=OWNER_ID,
                config_generation=1,
                native_domain=OWNER_DM,
            ),
            generation=1,
            synergy_brief=json.dumps(synergy, ensure_ascii=False),
            updated_at_ts=now,
        )
        text, _ = render_owner_synergy_brief(snap, now_ts=now)
        assert "翻唱版上传者" in text
        assert "一起听过" not in text and "雨巷" in text
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_music_qq_prompt_consumption_legacy_card_and_reexpression(
    tmp_path, monkeypatch
):
    """#50. Real hooks.prepare prompt, legacy card without version_key, and re-expression."""
    directory = tmp_path / "desk"
    directory.mkdir()
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: directory)
    monkeypatch.setattr(
        "astrbot.core.companion.soul.service.resolve_owner_rem_domain",
        AsyncMock(return_value=OWNER_DM),
    )
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    companion.persona_id = PERSONA
    ctx = companion.context
    plugin = ListenMusicPlugin(ctx)
    plugin._media = SimpleNamespace(release=AsyncMock())
    sent = []

    async def send(chain):
        sent.append(chain.chain[0].name)

    async def share(bvid, uploader, *, mid):
        ev = _make_qq_event(
            ctx, OWNER_DM, message_id=mid, sender_id=OWNER_ID, text="发一首歌"
        )
        ev.send = send
        candidate = BilibiliCandidate(
            bvid=bvid, cid=101, title="雨巷", uploader=uploader, duration_ms=30000
        )
        sound = tmp_path / f"{bvid}-{mid}.mp3"
        sound.write_bytes(b"offline")
        media = LocalMedia(sound, sound.name, "audio/mpeg", 7)
        await plugin._send_delivery(
            ev, DeliveryResult(candidate, media), _DeliveryMode.DOWNLOAD
        )

    async def prepare_owner_prompt(mid, text):
        ev = _make_qq_event(
            ctx, OWNER_DM, message_id=mid, sender_id=OWNER_ID, text=text
        )
        await seed_real_source(
            db,
            sources,
            ev,
            mid,
            sender_id=OWNER_ID,
            text=text,
            occurred_at=time.time(),
        )
        req = ProviderRequest(prompt=text)
        await hooks.prepare(ev, req)
        return ev, req

    async def flush_living_cache():
        tasks = list(hooks.owner_living_cache._tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    try:
        # (a) Share original and cover of same title, then consume through real hooks.prepare -> prompt.
        await share("BV1000000001", "原唱版上传者", mid="m1")
        await share("BV1000000002", "翻唱版上传者", mid="m2")
        # Prime and flush living_cache so the second real QQ turn carries the live synergy brief.
        await prepare_owner_prompt("q1", "刚才那首歌怎么样？")
        await flush_living_cache()
        _, req_prompt = await prepare_owner_prompt("q2", "你还记得刚才分享的雨巷吗？")
        evidence = _request_evidence_text(req_prompt)
        assert "最近分享的音乐" in evidence
        assert "雨巷" in evidence
        assert "翻唱版上传者" in evidence
        assert "一起听完" not in evidence
        assert "一起听过" not in evidence
        assert "听了" not in evidence

        # Non-owner group chat must NOT receive owner-private music synergy.
        grp_ev = _make_qq_event(
            ctx, GROUP_WIN, message_id="g1", sender_id="901", text="大家在听什么歌"
        )
        await seed_real_source(
            db,
            sources,
            grp_ev,
            "g1",
            sender_id="901",
            text="大家在听什么歌",
            occurred_at=time.time(),
        )
        grp_req = ProviderRequest(prompt="大家在听什么歌")
        await hooks.prepare(grp_ev, grp_req)
        grp_evidence = _request_evidence_text(grp_req)
        assert "翻唱版上传者" not in grp_evidence and "最近分享的音乐" not in grp_evidence

        # (b) Legacy music card without version_key and without playback_confirmed stays unconfirmed.
        legacy_now = time.time() + 10
        await soul.store.upsert_desk_object(
            "music_legacy_no_vkey",
            PERSONA,
            kind="music_card",
            title="夜航船",
            payload={"title": "夜航船", "author": "老唱片歌手"},
            now=legacy_now,
        )
        legacy_brief = await soul.owner_private_synergy_brief(
            PERSONA, now_ts=legacy_now + 1
        )
        recent_music = legacy_brief.get("recent_music")
        assert isinstance(recent_music, dict)
        assert recent_music["title"] == "夜航船"
        assert "version_key" not in recent_music
        assert recent_music.get("playback_confirmed") is not True

        snap = LivingSnapshot(
            scope=OwnerScope(
                instance_id="stage2-inst",
                adapter_id="aiocqhttp",
                principal_id=OWNER_ID,
                config_generation=1,
                native_domain=OWNER_DM,
            ),
            generation=2,
            synergy_brief=json.dumps(legacy_brief, ensure_ascii=False),
            updated_at_ts=legacy_now + 1,
        )
        legacy_text, _ = render_owner_synergy_brief(snap, now_ts=legacy_now + 1)
        assert "夜航船" in legacy_text
        assert "最近分享的音乐" in legacy_text
        assert "一起听完" not in legacy_text and "一起听过" not in legacy_text

        # Legacy card inside desk_hub.json also remains unconfirmed when read by desk_mri_api.
        hub_path = directory / "desk_hub.json"
        hub_data = json.loads(hub_path.read_text(encoding="utf-8"))
        hub_data.setdefault("items", []).append(
            {
                "id": "legacy-music-card",
                "kind": "music_card",
                "created_at": legacy_now,
                "persona_id": PERSONA,
                "domain_hash": scope_domain_hash(OWNER_DM),
                "payload": {"title": "夜航船", "author": "老唱片歌手"},
            }
        )
        hub_path.write_text(
            json.dumps(hub_data, ensure_ascii=False), encoding="utf-8"
        )
        clues = desk_mri_api.read_recent_desk_clues(
            hub_path,
            now_ts=legacy_now + 2,
            persona_id=PERSONA,
            domain_hash=scope_domain_hash(OWNER_DM),
        )
        assert any("夜航船" in c for c in clues)
        assert all("听过" not in c and "听完" not in c for c in clues)

        # (c) Independent re-expression of the same cover version preserves distinct original/cover
        # version_keys and refreshes synergy without collapsing versions or assuming playback.
        await share("BV1000000002", "翻唱版上传者", mid="m3")
        cards = await soul.store.list_desk_objects(PERSONA)
        versioned = [c for c in cards if c["payload"].get("version_key")]
        assert len(versioned) == 2
        assert {c["payload"]["author"] for c in versioned} == {
            "原唱版上传者",
            "翻唱版上传者",
        }
        assert len({c["payload"]["version_key"] for c in versioned}) == 2
        assert all(c["payload"]["playback_confirmed"] is False for c in versioned)

        # Invalidate owner_living_cache and verify hooks.prepare consumes the re-expressed cover version.
        for cached_scope in tuple(hooks.owner_living_cache._states):
            hooks.owner_living_cache.invalidate(cached_scope)
        await prepare_owner_prompt("q3", "再看看书桌上的歌")
        await flush_living_cache()
        _, req_reexpr = await prepare_owner_prompt("q4", "刚才又分享了一遍对吧")
        reexpr_evidence = _request_evidence_text(req_reexpr)
        assert "最近分享的音乐" in reexpr_evidence
        assert "一起听完" not in reexpr_evidence and "一起听过" not in reexpr_evidence
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
