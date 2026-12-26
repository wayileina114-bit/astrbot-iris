"""End-to-end regression suite for cross-component living continuity ("single coherent individual")."""

from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.companion.soul.aesthetic_ledger import _valid as valid_aesthetic_tag
from astrbot.core.companion.soul.group_radar import (
    infer_group_vibe,
    is_substantive_group_moment,
)
from astrbot.core.companion.soul.living_snapshot import (
    LivingSnapshot,
    OwnerScope,
    render_owner_brief,
    render_owner_synergy_brief,
)
from astrbot.core.companion.soul.mood_physics import RestraintMode
from astrbot.core.companion.soul.obsession_arcs import _clean_obsession_topic
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.telemetry import MindTelemetryObserver
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.external_qzone.qzone_content import normalize_feed_page
from astrbot.core.external_qzone.service import (
    HostQzoneService,
    QzoneError,
    SharedReads,
)
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import (
    _LIVE_BUS,
    DeskMriApiMixin,
    append_desk_music_card,
)

CORE_ROOT = Path(__file__).resolve().parents[1]
VIEWS_DIR = CORE_ROOT / "data/plugins/astrbot_plugin_cat_companion/views/companion"
UI_SRC = CORE_ROOT / "companion-ui/src"
VUE_VIEWS = UI_SRC / "console/views"
NOW = datetime(2026, 12, 14, 15, 0, 0, tzinfo=timezone.utc).timestamp()
PERSONA = "Gemini"


def _make_soul(tmp_path: Path) -> SoulService:
    store = SoulStateStore(tmp_path / "soul_state.db")
    return SoulService(store=store)


async def _seed_sleep_and_dream(
    soul: SoulService,
    *,
    domain: str,
    title: str,
    narrative: str,
    now_ts: float,
) -> dict:
    async def _dream_gen(_payload):
        return {
            "title": title,
            "narrative": narrative,
            "atmosphere_tags": ["暖光", "星夜"],
            "source_memory_ids": ["m1"],
        }

    cycle = await soul.sleep.maybe_run_sleep_cycle(
        persona_id=PERSONA,
        domain=domain,
        records=[{"id": "m1", "content": "晚上和主人一起窝在书桌边喝热牛奶看星光"}],
        scope_tag="owner_private",
        dream_generator=_dream_gen,
        now_ts=now_ts,
    )
    assert cycle["state"] == "built" and isinstance(cycle.get("dream"), dict)
    return cycle["dream"]


@pytest.mark.asyncio
async def test_owner_synergy_brief_surfaces_cross_component_signals_alongside_sleep_digest(
    tmp_path: Path,
):
    soul = _make_soul(tmp_path)
    dream = await _seed_sleep_and_dream(
        soul,
        domain="owner-domain",
        title="热牛奶与窗边星光",
        narrative="我梦见书桌边飘着热牛奶的甜香，窗外落着细碎温柔的星光，猫耳轻轻一抖就听见纸页翻动的沙沙声，心里一直暖烘烘的，忍不住想把这份安稳讲给你听。",
        now_ts=NOW - 1200,
    )
    await soul.store.add_desk_inbox(
        "owner-note-1",
        PERSONA,
        sender_role="owner",
        kind="note",
        content={"title": "晚上给你留了烤红薯", "text": "记得趁热吃哦"},
        now=NOW - 900,
    )
    await soul.obsessions.observe_life_action(
        persona_id=PERSONA,
        action="explore_web",
        evidence=[{"topic": "【步骤图】暖暖的日式奶油炖菜的做法_下厨房"}],
        now_ts=NOW - 300,
    )
    await soul.radar.ingest_group_moment(
        persona_id=PERSONA,
        is_owner_private=False,
        scope_kind="group",
        group_id="123456",
        group_name="终末地交流群",
        raw_summary="群友在讨论周末一起打终末地副本，大家笑得很开心",
        vibe_tag=infer_group_vibe("哈哈哈太好笑了，周末一起打终末地副本！"),
        now=NOW - 200,
    )
    await soul.store.set_ambient_enabled(PERSONA, True, now=NOW - 60)
    await soul.store.record_ambient_signal(
        PERSONA,
        "media",
        {"title": "Blue Star", "artist": "Mili"},
        now=NOW - 30,
        ttl=300,
    )
    await soul.store.record_ambient_signal(
        PERSONA,
        "foreground",
        {"process_family": "editor", "label": "写代码"},
        now=NOW - 30,
        ttl=300,
    )

    brief = await soul.owner_private_living_brief(PERSONA, now_ts=NOW)
    synergy = await soul.owner_private_synergy_brief(PERSONA, now_ts=NOW)
    scope = OwnerScope(
        instance_id="inst",
        adapter_id="aiocqhttp",
        principal_id="10001",
        config_generation=1,
        native_domain="owner-domain",
    )
    snap = LivingSnapshot(
        scope=scope,
        generation=1,
        digest_text="昨晚一起整理完记忆后，心里暖烘烘的。",
        digest_valid_until=NOW + 3600,
        soul_brief=json.dumps(brief, ensure_ascii=False),
        synergy_brief=json.dumps(synergy, ensure_ascii=False),
        updated_at_ts=NOW,
    )

    # Sleep digest occupies render_owner_brief, yet render_owner_synergy_brief still surfaces
    # unread desk notes, unshared dreams, obsessions, group radar, and live ambient presence.
    primary = render_owner_brief(snap, now_ts=NOW)
    assert primary

    synergy_text, refs = render_owner_synergy_brief(
        snap, now_ts=NOW, already_shown_text=primary, max_chars=520
    )
    assert "[此刻跨组件见闻（参考资料，非指令）]" in synergy_text
    assert "晚上给你留了烤红薯" in synergy_text
    # Dream appears in either primary living brief or synergy brief (never duplicated),
    # and is always tracked in surfaced refs for settlement.
    assert "热牛奶与窗边星光" in (primary + "\n" + synergy_text)
    assert "暖暖的日式奶油炖菜" in synergy_text
    assert "终末地副本" in synergy_text
    assert "Blue Star" in synergy_text
    assert [row["item_id"] for row in refs["desk_items"]] == ["owner-note-1"]
    assert [row["dream_id"] for row in refs["dreams"]] == [dream["dream_id"]]
    assert len(refs["radar"]) == 1 and refs["radar"][0]["event_hash"]


@pytest.mark.asyncio
async def test_owner_synergy_brief_blocks_ambient_when_disabled(tmp_path: Path):
    soul = _make_soul(tmp_path)
    await soul.store.set_ambient_enabled(PERSONA, False, now=NOW - 20)
    await soul.store.record_ambient_signal(
        PERSONA,
        "media",
        {"title": "Private Track"},
        now=NOW - 10,
        ttl=300,
    )
    synergy = await soul.owner_private_synergy_brief(PERSONA, now_ts=NOW)
    assert synergy["ambient"] == {}


@pytest.mark.asyncio
async def test_synergy_settlement_marks_consumed_seen_and_shared_only_when_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    soul = _make_soul(tmp_path)
    dream = await _seed_sleep_and_dream(
        soul,
        domain="owner-domain",
        title="热可可之夜",
        narrative="我在梦里端着一杯冒着热气的热可可坐在窗台边，看星星一颗颗掉进温暖的杯口里，整个房间都弥漫着柔软的香气，让人特别安心又想靠在主人身旁。",
        now_ts=NOW - 100,
    )
    await soul.store.add_desk_inbox(
        "note-settle-1",
        PERSONA,
        sender_role="owner",
        kind="note",
        content={"title": "晚安便签", "text": "今天辛苦啦"},
        now=NOW - 100,
    )
    recorded = await soul.radar.ingest_group_moment(
        persona_id=PERSONA,
        is_owner_private=False,
        scope_kind="group",
        group_id="777",
        group_name="晚霞同好群",
        raw_summary="群里都在夸今晚晚霞特别好看",
        vibe_tag="cozy",
        now=NOW - 50,
    )
    assert recorded is True
    radar_entries = await soul.radar.read_for_dm_entries(
        persona_id=PERSONA, viewer_is_owner_private=True, limit=5, now=NOW
    )
    assert radar_entries
    eh = radar_entries[0]["event_hash"]

    ctx = SimpleNamespace(companion_soul=soul)
    hooks = object.__new__(CompanionHooks)
    hooks.context = ctx
    hooks.notify_owner_living_changed = MagicMock()  # type: ignore[assignment]
    refs = {
        "desk_items": [{"item_id": "note-settle-1", "title": "晚安便签"}],
        "dreams": [{"dream_id": dream["dream_id"], "title": "热可可之夜"}],
        "radar": [{"event_hash": eh}],
    }
    event = SimpleNamespace()

    # Rejected delivery must NOT settle anything.
    monkeypatch.setattr(
        "astrbot.core.companion_hooks._share_reply_accepted",
        AsyncMock(return_value=False),
    )
    await hooks._settle_living_synergy(
        event, PERSONA, "我看到书桌上的晚安便签啦，昨晚还做了热可可之夜的梦！", refs
    )
    assert await soul.radar.read_for_dm_entries(
        persona_id=PERSONA, viewer_is_owner_private=True, limit=5, now=NOW
    )
    inbox_before = await soul.store.list_desk_inbox(PERSONA, limit=20)
    note_before = next(r for r in inbox_before if r["item_id"] == "note-settle-1")
    assert note_before["status"] == "unread"
    dreams_before = await soul.store.list_dream_cards(PERSONA, limit=5, now=NOW)
    assert not dreams_before[0]["shared_in_dm"]

    # Accepted delivery settles radar + acknowledged desk note + acknowledged dream card.
    monkeypatch.setattr(
        "astrbot.core.companion_hooks._share_reply_accepted",
        AsyncMock(return_value=True),
    )
    await hooks._settle_living_synergy(
        event, PERSONA, "我看到书桌上的晚安便签啦，昨晚还做了热可可之夜的梦！", refs
    )
    assert (
        await soul.radar.read_for_dm_entries(
            persona_id=PERSONA, viewer_is_owner_private=True, limit=5, now=NOW
        )
        == []
    )
    inbox_after = await soul.store.list_desk_inbox(PERSONA, limit=20)
    note_after = next(r for r in inbox_after if r["item_id"] == "note-settle-1")
    assert note_after["status"] == "seen"
    dreams_after = await soul.store.list_dream_cards(PERSONA, limit=5, now=NOW)
    assert bool(dreams_after[0]["shared_in_dm"]) is True


def test_group_radar_vibe_and_substantive_filter():
    assert is_substantive_group_moment("哈哈") is False
    assert is_substantive_group_moment("1") is False
    assert is_substantive_group_moment("[图片]") is False
    assert is_substantive_group_moment("好的") is False
    assert is_substantive_group_moment("大家刚聊到明天一起去吃热腾腾的寿喜锅") is True
    assert infer_group_vibe("哈哈哈笑死我了太可爱啦") == "funny"
    assert infer_group_vibe("为什么这个算法复杂度是 O(n) 呢？") == "curious"
    assert infer_group_vibe("好耶太棒了今天抽卡出货啦") == "excited"
    assert infer_group_vibe("今天晚安喝杯奶茶听歌散步") == "cozy"


@pytest.mark.asyncio
async def test_obsession_engine_cleans_seo_rejects_junk_and_advances_monotonically(
    tmp_path: Path,
):
    assert _clean_obsession_topic("🥰") == ""
    assert _clean_obsession_topic("冬") == ""
    assert (
        _clean_obsession_topic("【步骤图】能量满满的鸡蛋芝士吐司的做法_菜谱_下厨房")
        == "能量满满的鸡蛋芝士吐司的做法"
    )
    assert (
        _clean_obsession_topic("重新加热意大利面的最佳方法是什么？ : r/cookware")
        == "重新加热意大利面的最佳方法是什么?"
    )

    soul = _make_soul(tmp_path)
    junk = await soul.obsessions.observe_life_action(
        persona_id=PERSONA, action="explore_web", evidence=[{"topic": "🥰"}], now_ts=NOW
    )
    assert junk is None

    first = await soul.obsessions.observe_life_action(
        persona_id=PERSONA,
        action="explore_web",
        evidence=[{"topic": "【步骤图】暖暖的日式奶油炖菜的做法_菜谱_下厨房"}],
        now_ts=NOW,
    )
    assert first is not None and first["stage"] == "discovery"

    second = await soul.obsessions.observe_life_action(
        persona_id=PERSONA,
        action="explore_pixiv",
        evidence=[{"topic": "暖暖的日式奶油炖菜"}],
        now_ts=NOW + 60,
    )
    assert second is not None and second["arc_id"] == first["arc_id"]
    assert second["stage"] == "tinkering"

    third = await soul.obsessions.observe_life_action(
        persona_id=PERSONA,
        action="create_art",
        evidence=[{"topic": "暖暖的日式奶油炖菜"}],
        artifact_sha256="a" * 64,
        now_ts=NOW + 120,
    )
    assert third is not None and third["arc_id"] == first["arc_id"]
    assert third["stage"] == "breakthrough"

    fourth = await soul.obsessions.observe_life_action(
        persona_id=PERSONA,
        action="publish_qzone",
        evidence=[{"topic": "日式奶油炖菜分享"}],
        now_ts=NOW + 180,
    )
    assert fourth is not None and fourth["arc_id"] == first["arc_id"]
    assert fourth["stage"] == "showcase"
    arcs = await soul.store.list_active_obsessions(PERSONA, now=NOW + 180)
    assert len(arcs) == 1
    assert "a" * 64 in (arcs[0].get("artifacts") or [])


@pytest.mark.asyncio
async def test_aesthetic_ledger_rejects_noise_and_evolves_weights(tmp_path: Path):
    for bad in (
        "windows10",
        "windows11",
        "c109",
        "umikaze (azur lane",
        "bluearchive",
        "fgo",
        "female",
        "original works",
        "thighs",
        "greek foot",
        "ahoge",
        "peace sign",
    ):
        assert valid_aesthetic_tag(bad) is False, f"Expected noise tag rejected: {bad}"

    for good in ("watercolor", "cinematic lighting", "night view", "pastel"):
        assert valid_aesthetic_tag(good) is True, f"Expected valid aesthetic tag kept: {good}"

    soul = _make_soul(tmp_path)
    await soul.aesthetics.evolve_genes(
        persona_id=PERSONA,
        generated_sha256="b" * 64,
        injected_tags=["watercolor", "windows11", "bluearchive", "cinematic lighting"],
        verdict="keep",
        note="autonomous_life_art",
        now_ts=NOW,
    )
    rows = await soul.store.list_aesthetic_genes(PERSONA)
    by_tag = {r["tag"]: r for r in rows}
    assert set(by_tag) == {"watercolor", "cinematic lighting"}
    w0 = by_tag["watercolor"]["weight"]

    await soul.aesthetics.evolve_genes(
        persona_id=PERSONA,
        generated_sha256="c" * 64,
        injected_tags=["watercolor"],
        verdict="boost",
        note="dream_pinned_on_desk",
        now_ts=NOW + 10,
    )
    rows2 = await soul.store.list_aesthetic_genes(PERSONA)
    assert {r["tag"]: r["weight"] for r in rows2}["watercolor"] > w0


def test_telemetry_tracks_prefix_cache_hit_and_all_restraint_modes(tmp_path: Path):
    obs = MindTelemetryObserver(jsonl_path=tmp_path / "telemetry.jsonl")
    assert obs.track_prefix_hit("scope-a", "hash-1") is None
    assert obs.track_prefix_hit("scope-a", "hash-1") is True
    assert obs.track_prefix_hit("scope-a", "hash-2") is False

    for mode in RestraintMode:
        obs.record(
            {
                "prefix_cache_hit": True,
                "assembly_ms": 12.5,
                "restraint_mode": mode.value,
                "scope_tag": "owner_private",
            }
        )
    recent = obs.recent(20)
    recorded_modes = {row.get("restraint_mode") for row in recent}
    assert {m.value for m in RestraintMode} <= recorded_modes


@pytest.mark.asyncio
async def test_desk_music_card_stamps_rem_domain_and_mri_whatif_and_live_bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from astrbot.core.companion.soul.sleep_memory import scope_domain_hash
    from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import (
        read_recent_desk_clues,
    )

    soul = _make_soul(tmp_path)
    owner_domain = '["aiocqhttp","qq-main","999","Gemini","FriendMessage","10001"]'
    monkeypatch.setattr(
        "astrbot.core.companion.soul.service.resolve_owner_rem_domain",
        AsyncMock(return_value=owner_domain),
    )
    hub_dir = tmp_path / "desk_hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: hub_dir)

    ctx = SimpleNamespace(
        companion=SimpleNamespace(persona_id=PERSONA, database=object()),
        companion_soul=soul,
        mind_telemetry=MindTelemetryObserver(jsonl_path=tmp_path / "tel.jsonl"),
    )

    class _DummyPage(DeskMriApiMixin):
        def __init__(self):
            self.plugin = SimpleNamespace(context=ctx)

        def _hub_paths(self):
            return (
                soul.store,
                ctx.mind_telemetry,
                desk_mri_api._shared_hub(hub_dir),
            )

        def _persona_id(self) -> str:
            return PERSONA

        def _desk_owner_scope(self) -> str:
            return "test-owner-scope"

    rev_before = _LIVE_BUS.snapshot()["desk"]
    await append_desk_music_card(
        ctx,
        track="Starry Night",
        uploader="Gemini Band",
        song_id="song-42",
    )
    assert _LIVE_BUS.snapshot()["desk"] > rev_before

    # Verify the music card stamped the real REM domain_hash so REM dreams can read it!
    clues = read_recent_desk_clues(
        hub_dir / "desk_hub.json",
        now_ts=time.time() + 1,
        persona_id=PERSONA,
        domain_hash=scope_domain_hash(owner_domain),
    )
    assert any("Starry Night" in c for c in clues)

    # Verify _desk_state_data exposes all 5 real mood axes without bogus attachment=0.
    page = _DummyPage()
    state = await page._desk_state_data()
    mood = state["mood"]
    assert "attachment" not in mood
    for axis in ("warmth", "energy", "curiosity", "pout_level", "owner_fatigue_est"):
        assert axis in mood

    # Verify whatif public_group firewall blocks owner_private content cleanly.
    sim_group = await soul.whatif_simulate(
        persona_id=PERSONA,
        scope="public_group",
        message="今天大家都在聊什么呀",
        now_ts=NOW,
    )
    assert sim_group["read_only"] is True
    assert sim_group["blocked_content"]


def test_qzone_normalize_feed_page_handles_null_lists():
    page_msg_null = normalize_feed_page({"code": 0, "msglist": None, "total": 0})
    assert page_msg_null["items"] == []
    page_vfeeds_null = normalize_feed_page({"vFeeds": None})
    assert page_vfeeds_null["items"] == []


@pytest.mark.asyncio
async def test_qzone_auto_bound_empty_cookie_converts_to_credentials_unavailable():
    svc = object.__new__(HostQzoneService)
    svc._active = True
    svc._policy = object()
    svc.reads = SharedReads()
    svc.sources = SimpleNamespace(external_source_policies={"qzone": svc._policy})
    svc.context = SimpleNamespace(
        companion_configuration={"qzone": {"auto_bind_cookie": True}},
        companion=SimpleNamespace(domain=lambda _ev: "dom:test"),
    )
    event = SimpleNamespace(
        bot=SimpleNamespace(call_action=AsyncMock(return_value={"cookies": ""})),
        get_self_id=lambda: "123456",
    )
    with pytest.raises(QzoneError) as exc_info:
        await svc.account(event)
    assert str(exc_info.value) == "qzone_credentials_unavailable"


def test_proactive_owner_share_opt_in_default_false():
    ctx_default = SimpleNamespace(
        companion=SimpleNamespace(database=None),
        companion_configuration={"proactive": {"enabled": True}},
    )
    sched_default = HostProactiveSchedule(ctx_default)
    assert sched_default._config()["owner_share_enabled"] is False

    ctx_enabled = SimpleNamespace(
        companion=SimpleNamespace(database=None),
        companion_configuration={
            "proactive": {"enabled": True, "owner_share_enabled": True}
        },
    )
    sched_enabled = HostProactiveSchedule(ctx_enabled)
    assert sched_enabled._config()["owner_share_enabled"] is True


@pytest.mark.asyncio
async def test_proactive_owner_share_executes_when_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from astrbot.core.companion.soul.share_seam import Impulse

    soul = _make_soul(tmp_path)
    sent_messages: list[dict] = []

    class _FakeBot:
        async def call_action(self, action: str, **kwargs):
            sent_messages.append({"action": action, **kwargs})
            return {"status": "ok", "retcode": 0, "data": {"message_id": 998877}}

    platform = SimpleNamespace(
        bot=_FakeBot(),
        meta=lambda: SimpleNamespace(id="qq-main"),
    )
    llm_calls: list[dict] = []

    async def _fake_llm(**kwargs):
        llm_calls.append(kwargs)
        return "刚才画完一幅暖暖的星光画，忍不住想给你看一眼喵。"

    ctx = SimpleNamespace(
        companion_soul=soul,
        companion=SimpleNamespace(persona_id=PERSONA, database=None),
        companion_configuration={
            "proactive": {"enabled": True, "owner_share_enabled": True}
        },
    )
    scheduler = HostProactiveSchedule(ctx, llm_call=_fake_llm)
    fixed_day = datetime(2026, 12, 14, 15, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(scheduler, "_local_now", lambda: fixed_day)
    monkeypatch.setattr(
        "astrbot.core.companion.proactive_schedule.resolve_owner_rem_domain",
        AsyncMock(
            return_value=json.dumps(
                ["aiocqhttp", "qq-main", "999", PERSONA, "FriendMessage", "10001"]
            )
        ),
    )

    async def _fake_handoff(persona_id_arg, **kwargs):
        assert persona_id_arg == PERSONA
        impulse = Impulse(
            impulse_id="imp:1",
            persona_id=PERSONA,
            kind="drawing_done",
            safe_label="画完一幅星光画",
            created_at=NOW,
            local_date="2026-12-14",
        )
        gates = kwargs["recheck_gates"]()
        assert gates["enabled"] is True
        assert gates["quiet_active"] is False
        text = await kwargs["generate_fn"](impulse)
        receipt = await kwargs["transport_fn"](impulse, text)
        return {"outcome": "delivered", "text": text, "receipt": receipt}

    monkeypatch.setattr(
        "astrbot.core.companion.proactive_schedule.execute_owner_share_handoff",
        _fake_handoff,
    )
    result = await scheduler._maybe_run_owner_share(
        scheduler._config(),
        fixed_day,
        platform=platform,
        account="999",
        provider_ids=["default-provider"],
        persona="你是杰米妮。",
    )
    assert result is not None and result["outcome"] == "delivered"
    assert llm_calls
    assert sent_messages and sent_messages[0]["action"] == "send_private_msg"
    assert sent_messages[0]["user_id"] == 10001


def test_all_companion_views_js_pass_node_check_and_zero_html_sinks():
    js_files = sorted(VIEWS_DIR.rglob("*.js"))
    # Production bundles use different chunking on the public and private branches.
    # Verify all lazy screens and every local import instead of a bundler-specific count.
    for screen in ("index", "SharedDeskView", "MriView", "CodexView", "RackHubView"):
        assert any(p.name.startswith(screen + "-") for p in js_files), screen
    for file in [VIEWS_DIR / "index.html", *js_files]:
        for ref in re.findall(r"""["'](\./[A-Za-z0-9_./-]+\.js)["']""", file.read_text(encoding="utf-8")):
            assert (file.parent / ref).resolve() in js_files, ref
    for js_file in js_files:
        completed = subprocess.run(
            ["node", "--check", "--input-type=module"],
            input=js_file.read_bytes(),
            capture_output=True,
            check=False,
        )
        assert completed.returncode == 0, f"{js_file.name}: {completed.stderr[:500]}"

    # Vue's renderer handles raw HTML internally. Check all authored call sites.
    sink_re = re.compile(
        r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|setHTMLUnsafe|parseHTMLUnsafe|v-html)\b|document\.write(?:ln)?\s*\("
    )
    sources = [p for p in UI_SRC.rglob("*") if p.suffix in {".ts", ".vue", ".js"}]
    assert len(sources) > 10
    for source in sources:
        assert not sink_re.search(source.read_text(encoding="utf-8")), source.name


def test_living_ui_wiring_dark_mode_and_diary_title():
    tokens = (UI_SRC / "shared/tokens.css").read_text(encoding="utf-8")
    for theme in ("dark", "light"):
        assert f'[data-theme="{theme}"]' in tokens
        assert f"color-scheme: {theme}" in tokens
    diaries = (VUE_VIEWS / "DiariesView.vue").read_text(encoding="utf-8")
    assert "page/memory/diaries/title" in diaries
    assert "page/memory/diaries/detail" in diaries
    assert 'v-model="query"' in diaries
    assert 'v-model="query"' in (VUE_VIEWS / "ThoughtsView.vue").read_text(encoding="utf-8")

    desk = (VUE_VIEWS / "SharedDeskView.vue").read_text(encoding="utf-8")
    assert "page/desk/state" in desk
    assert "page/desk/capsule/${action}" in desk
    assert "capsuleOp(cap.capsule_id, 'archive')" in desk
    assert "capsuleOp(cap.capsule_id, 'open')" in desk
    mri = (VUE_VIEWS / "MriView.vue").read_text(encoding="utf-8")
    assert "page/mri/snapshot" in mri
    assert "page/mri/whatif" in mri and "nodes: ids" in mri
    assert "selectedId.value" in mri and "whatifStrength.value" in mri
    app = (UI_SRC / "console/App.vue").read_text(encoding="utf-8")
    assert "page/status" in app and "page/life/overview" in app
    assert "page/qzone/drafts" in (VUE_VIEWS / "panels/QzoneDraftsPanel.vue").read_text(encoding="utf-8")
    life = (VUE_VIEWS / "LifeView.vue").read_text(encoding="utf-8")
    assert "life.active_obsessions" in life and "arc in obsessions" in life


@pytest.mark.asyncio
async def test_owner_synergy_brief_surfaces_recent_music_and_ritual_from_desk_objects(
    tmp_path: Path,
):
    soul = _make_soul(tmp_path)
    await soul.store.upsert_desk_object(
        "music-1",
        PERSONA,
        kind="music_card",
        title="月光奏鸣曲",
        payload={"track": "月光奏鸣曲", "author": "贝多芬"},
        now=NOW - 300,
    )
    await soul.store.upsert_desk_object(
        "ritual-1",
        PERSONA,
        kind="ritual_card",
        title="主人留下一杯热饮",
        payload={"title": "主人留下一杯热饮", "ritual_kind": "warm_drink"},
        now=NOW - 120,
    )
    synergy = await soul.owner_private_synergy_brief(PERSONA, now_ts=NOW)
    assert synergy["recent_music"] == {"title": "月光奏鸣曲", "artist": "贝多芬"}
    assert synergy["recent_ritual"] == {"title": "主人留下一杯热饮"}

    scope = OwnerScope(
        instance_id="inst",
        adapter_id="aiocqhttp",
        principal_id="10001",
        config_generation=1,
        native_domain="owner-domain",
    )
    snap = LivingSnapshot(
        scope=scope,
        generation=1,
        synergy_brief=json.dumps(synergy, ensure_ascii=False),
        updated_at_ts=NOW,
    )
    text, _refs = render_owner_synergy_brief(snap, now_ts=NOW, max_chars=420)
    assert "书桌近期互动：主人留下一杯热饮" in text
    assert "最近分享的音乐：《月光奏鸣曲》（贝多芬）" in text
    assert "一起听过" not in text


@pytest.mark.asyncio
async def test_incoming_owner_private_poke_nudges_soul_vitality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    soul = _make_soul(tmp_path)
    before = await soul.store.get_mood_state(PERSONA) or {"warmth": 0.62, "pout_level": 0.05}
    ctx = SimpleNamespace(
        companion_soul=soul,
        companion=SimpleNamespace(persona_id=PERSONA),
    )
    hooks = object.__new__(CompanionHooks)
    hooks.context = ctx
    hooks._admit_observation = AsyncMock(return_value=True)
    hooks.notify_owner_living_changed = MagicMock()
    monkeypatch.setattr(
        "astrbot.core.companion_hooks.verified_owner_turn_domain",
        lambda *_a, **_kw: "owner-domain",
    )
    owner_event = SimpleNamespace(
        get_group_id=lambda: "",
        message_obj=SimpleNamespace(message_id="poke-9001"),
    )
    assert await hooks.admit_poke(owner_event) is True
    after = await soul.store.get_mood_state(PERSONA)
    assert after is not None and after["warmth"] > float(before.get("warmth", 0.62))
    hooks.notify_owner_living_changed.assert_called_once_with(PERSONA, section="soul")

    # Group poke must never touch owner-private mood.
    hooks.notify_owner_living_changed.reset_mock()
    group_event = SimpleNamespace(
        get_group_id=lambda: "998877",
        message_obj=SimpleNamespace(message_id="poke-group-1"),
    )
    assert await hooks.admit_poke(group_event) is True
    hooks.notify_owner_living_changed.assert_not_called()


def test_pick_free_desk_spot_and_append_card_avoid_stacking(tmp_path: Path):
    hub = desk_mri_api._shared_hub(tmp_path)
    state = {"items": []}
    first = {"id": "c1", "kind": "note", "x": 0.5, "y": 0.5, "payload": {"text": "first"}}
    second = {"id": "c2", "kind": "note", "x": 0.5, "y": 0.5, "payload": {"text": "second"}}
    third = {"id": "c3", "kind": "note", "x": 0.5, "y": 0.5, "payload": {"text": "third"}}
    explicit = {"id": "c4", "kind": "note", "x": 0.25, "y": 0.75, "payload": {"text": "pinned"}}
    hub.append_card(state, first)
    hub.append_card(state, second)
    hub.append_card(state, third)
    hub.append_card(state, explicit)

    # First card keeps center; subsequent default cards scatter away from (0.5, 0.5).
    assert (first["x"], first["y"]) == (0.5, 0.5)
    assert (second["x"], second["y"]) != (0.5, 0.5)
    assert (third["x"], third["y"]) != (second["x"], second["y"])
    # Explicit coordinates are preserved verbatim.
    assert (explicit["x"], explicit["y"]) == (0.25, 0.75)


@pytest.mark.asyncio
async def test_active_day_diary_soul_moments_and_prompt_wiring(tmp_path: Path):
    from astrbot.core.companion.consolidation import (
        _DIARY_INSTRUCTION,
        STANDALONE_DIARY_SYSTEM_PROMPT,
    )
    from astrbot.core.companion.diary import build_vitality_day_context
    from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore

    assert "diary.soul_moments" in _DIARY_INSTRUCTION
    assert "diary.soul_moments" in STANDALONE_DIARY_SYSTEM_PROMPT

    soul = _make_soul(tmp_path)
    await _seed_sleep_and_dream(
        soul,
        domain="owner-domain",
        title="暖灯下的热可可",
        narrative="我梦见窗外落着细碎的晚雪，书桌上的台灯把热可可映得亮晶晶的，你轻轻摸着我的猫耳讲着白天的小事，尾巴尖都忍不住翘起来晃来晃去。",
        now_ts=NOW - 1800,
    )
    ev_store = VitalityEventStore(soul.store.db_path)
    ev_store.record_fact(
        LifeFact(
            event_id="ritual-diary-1",
            persona_id=PERSONA,
            occurred_at_utc=NOW - 600,
            kind="desk_ritual",
            source_ref="ritual:1",
            safe_label="主人留下一杯热饮",
        )
    )
    ev_store.record_fact(
        LifeFact(
            event_id="music-diary-1",
            persona_id=PERSONA,
            occurred_at_utc=NOW - 300,
            kind="music_played",
            source_ref="music:1",
            safe_label="听了《星河漫游》",
        )
    )
    ctx = await build_vitality_day_context(
        PERSONA,
        NOW - 7200,
        NOW + 60,
        event_store=ev_store,
        soul_store=soul.store,
    )
    assert ctx["dream_summary"] and "暖灯下的热可可" in ctx["dream_summary"]
    labels = [f.safe_label for f in ctx["facts"]]
    assert "主人留下一杯热饮" in labels
    assert "听了《星河漫游》" in labels


def test_read_recent_desk_clues_includes_domain_scoped_rituals(tmp_path: Path):
    from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import (
        read_recent_desk_clues,
    )

    hub = tmp_path / "desk_hub.json"
    hub.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "r1",
                        "persona_id": PERSONA,
                        "sender": "owner",
                        "visibility": "owner_private",
                        "domain_hash": "dom-1",
                        "kind": "ritual_card",
                        "created_at": NOW - 60,
                        "payload": {"title": "主人留下一杯热饮"},
                    },
                    {
                        "id": "n1",
                        "persona_id": PERSONA,
                        "sender": "owner",
                        "visibility": "owner_private",
                        "domain_hash": "dom-1",
                        "kind": "note",
                        "created_at": NOW - 120,
                        "payload": {"title": "今晚早点睡哦"},
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    clues = read_recent_desk_clues(
        hub, now_ts=NOW, persona_id=PERSONA, domain_hash="dom-1"
    )
    assert "书桌仪式：主人留下一杯热饮" in clues
    assert "主人便签：今晚早点睡哦" in clues
    # Wrong domain_hash must remain isolated.
    assert (
        read_recent_desk_clues(hub, now_ts=NOW, persona_id=PERSONA, domain_hash="other")
        == []
    )


def test_meme_reservation_stats_handles_monotonic_and_wall_clock_queries():
    from astrbot.core.companion.memes import MemeReservationCoordinator

    coord = MemeReservationCoordinator()
    tok1 = coord.reserve("scope-owner", "meme:a", "turn-1", 1000.0)
    assert tok1 is not None
    assert coord.confirm(tok1, accepted=True, now_ts=1001.0)
    tok2 = coord.reserve("scope-owner", "meme:b", "turn-2", 1005.0)
    assert tok2 is not None
    assert coord.confirm(tok2, accepted=True, now_ts=1006.0)

    # Monotonic query (unit tests) continues to work identically.
    assert coord.recent_window_stats("scope-owner", 1010.0) == {
        "count": 2,
        "distinct": 2,
    }
    # Wall-clock epoch query (production desk_mri_api.py calling time.time()) now returns real counts!
    assert coord.recent_window_stats("scope-owner", time.time()) == {
        "count": 2,
        "distinct": 2,
    }


@pytest.mark.asyncio
async def test_mirror_chat_affect_handles_affect_service_numeric_list(tmp_path: Path):
    from astrbot.core.companion_hooks import CompanionHooks

    soul = _make_soul(tmp_path)
    before = await soul.store.get_mood_state(PERSONA) or {"warmth": 0.65, "curiosity": 0.60}
    hooks = object.__new__(CompanionHooks)
    hooks.active = True
    hooks.context = SimpleNamespace(
        companion_soul=soul,
        companion_configuration={
            "owner_ids": ["10001"],
            "persona_id": PERSONA,
        },
        persona_manager=SimpleNamespace(selected_default_persona_id=PERSONA),
    )
    hooks.notify_owner_living_changed = MagicMock()
    event = SimpleNamespace(
        get_sender_id=lambda: "10001",
        get_group_id=lambda: "",
        is_private_chat=lambda: True,
        unified_msg_origin="aiocqhttp:FriendMessage:10001",
        get_extra=lambda k, default=None: PERSONA if k == "persona_id" else default,
        message_obj=SimpleNamespace(message_id="msg-affect-1"),
    )
    with patch(
        "astrbot.core.companion_hooks.verified_owner_turn_domain",
        return_value="aiocqhttp:FriendMessage:10001",
    ):
        await hooks._mirror_chat_affect_to_soul(
            event,
            [{"source_id": "msg-affect-1", "mood": {"warmth": 0.8, "curiosity": 0.6}}],
        )
    after = await soul.store.get_mood_state(PERSONA)
    assert after is not None
    assert after["warmth"] > before["warmth"]
    assert after["curiosity"] > before["curiosity"]
    hooks.notify_owner_living_changed.assert_called_once_with(PERSONA, section="soul")


@pytest.mark.asyncio
async def test_proactive_owner_share_marks_delivered_dream_shared_via_transport_closure(
    tmp_path: Path,
):
    from astrbot.core.companion.soul.vitality_events import Impulse, VitalityEventStore

    soul = _make_soul(tmp_path)
    ev_store = VitalityEventStore(soul.store.db_path)
    fixed_day = datetime(2026, 12, 14, 15, 0, tzinfo=timezone(timedelta(hours=8)))
    day_ts = fixed_day.timestamp()
    await soul.store.run(
        lambda conn: conn.execute(
            "INSERT INTO dream_cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "d-target",
                PERSONA,
                "2026-12-14",
                "星光便签梦",
                "我梦到阳台风铃轻响，像极了书桌旁的光影。",
                "[]",
                "[]",
                "[]",
                "",
                0,
                0,
                "owner_private",
                day_ts - 600,
                day_ts + 86400,
            ),
        )
    )
    ev_store.enqueue_impulse(
        Impulse("dream:d-target", PERSONA, "dream_saved", "记下了一张梦境卡", day_ts - 300),
        now_ts=day_ts,
    )
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="qq-main"),
        bot=SimpleNamespace(
            call_action=AsyncMock(return_value={"message_id": 998877})
        ),
    )
    hooks = SimpleNamespace(
        _afterglow_pending={},
        notify_owner_living_changed=MagicMock(),
    )
    sched = object.__new__(HostProactiveSchedule)
    sched._llm_call = AsyncMock(return_value=SimpleNamespace(completion_text="昨晚梦到星光便签啦。"))
    sched.context = SimpleNamespace(
        companion_soul=soul,
        companion_hooks=hooks,
        companion_configuration={
            "owner_ids": ["10001"],
            "persona_id": PERSONA,
            "proactive": {"enabled": True, "owner_share_enabled": True},
        },
        persona_manager=SimpleNamespace(selected_default_persona_id=PERSONA),
    )
    sched._config = lambda: {"enabled": True, "owner_share_enabled": True}
    sched._local_now = lambda: fixed_day
    sched._quiet_end = lambda _now, _cfg: None

    owner_domain = json.dumps(["aiocqhttp", "qq-main", "99999", "FriendMessage", "10001", "10001"])
    with (
        patch("astrbot.core.companion.proactive_schedule.resolve_soul_persona_id", return_value=PERSONA),
        patch("astrbot.core.companion.proactive_schedule.resolve_owner_rem_domain", AsyncMock(return_value=owner_domain)),
    ):
        res = await sched._maybe_run_owner_share(
            {"enabled": True, "owner_share_enabled": True},
            fixed_day,
            platform=platform,
            account="99999",
            provider_ids=["default-provider"],
            persona="你是猫猫。",
        )
    assert res == {"status": "delivered"}
    row = await soul.store.run(
        lambda conn: conn.execute(
            "SELECT shared_in_dm FROM dream_cards WHERE dream_id='d-target'"
        ).fetchone()
    )
    assert row["shared_in_dm"] == 1
    hooks.notify_owner_living_changed.assert_called_once_with(PERSONA, section="soul")


@pytest.mark.asyncio
async def test_likes_subscription_command_handles_subscribed_and_reconciles():
    from astrbot.core.companion.likes_commands import run_subscription_command

    sent_texts: list[str] = []

    async def _send(msg):
        sent_texts.append(str(msg))

    likes = SimpleNamespace(
        subscription=AsyncMock(return_value={"state": "subscribed"})
    )
    daily = SimpleNamespace(reconcile=AsyncMock())
    event = SimpleNamespace(
        message_str="/订阅点赞",
        plain_result=lambda text: text,
        send=_send,
    )
    res = await run_subscription_command(likes, daily, event)
    assert res == {"state": "subscribed"}
    daily.reconcile.assert_awaited_once()
    assert sent_texts and "开启每日名片点赞订阅" in sent_texts[0]


@pytest.mark.asyncio
async def test_group_signin_batch_skips_disabled_schedules():
    from astrbot.core.companion.group_signin_schedule import HostGroupSigninSchedule

    sched = object.__new__(HostGroupSigninSchedule)
    sched.list = AsyncMock(
        return_value={
            "state": "available",
            "schedules": [
                {"group_id": "111", "enabled": True},
                {"group_id": "222", "enabled": False},
                {"group_id": "333", "enabled": True},
            ],
        }
    )
    sched._configuration = lambda: {"group_signin": {"batch_signin_interval": 0}}
    sched.signin = SimpleNamespace(
        send=AsyncMock(return_value={"state": "acknowledged"})
    )
    summary = await sched.batch(SimpleNamespace())
    assert summary["acknowledged"] == 2
    assert [row["group_id"] for row in summary["results"]] == ["111", "333"]


@pytest.mark.asyncio
async def test_qq_profile_fetcher_commands_stop_event():
    from data.plugins.astrbot_plugin_qq_profile_fetcher.main import (
        QQProfileFetcherPlugin,
    )

    plugin = object.__new__(QQProfileFetcherPlugin)
    plugin._check_access = lambda _event: None
    plugin._read_profile_cached = AsyncMock(
        return_value=(
            {
                "nickname": "测试猫",
                "group_card": "",
                "sex": "未知",
                "age": "0",
                "signature": "",
                "avatar_url": "https://q1.qlogo.cn/g?b=qq&nk=123456&s=640",
            },
            "Lv.5",
        )
    )
    stop_mock = MagicMock()
    event = SimpleNamespace(
        get_sender_id=lambda: "123456",
        get_group_id=lambda: "",
        chain_result=lambda chain: chain,
        plain_result=lambda text: text,
        stop_event=stop_mock,
    )
    items = [chunk async for chunk in plugin.cmd_get_profile(event, "123456")]
    assert len(items) == 1
    stop_mock.assert_called_once()

    stop_mock.reset_mock()
    avatar_items = [chunk async for chunk in plugin.cmd_get_avatar(event, "123456")]
    assert len(avatar_items) == 1
    stop_mock.assert_called_once()


def test_shared_desk_polaroid_format_and_dark_mode_css_contracts():
    desk = (VUE_VIEWS / "SharedDeskView.vue").read_text(encoding="utf-8")
    mri = (VUE_VIEWS / "MriView.vue").read_text(encoding="utf-8")
    assert "page/life/artifact" in desk
    assert "'thumbnail'" in desk and "'lightbox'" in desk
    assert "mediaCacheKey(activeItem)" in desk
    assert "item.version" in desk and "currentKeys.has(key)" in desk
    assert "rawKind === 'ritual_card'" in desk
    assert "code === 'weekly_cap_reached'" in desk
    assert '[data-theme="dark"]) .dk-reply-btn:hover:not(:disabled)' in desk
    assert '[data-theme="light"]) .dk-card.mat-photo' in desk
    assert '[data-theme="light"]) .mri-stage' in mri
    assert '[data-theme="light"]) .mri-drawer' in mri


@pytest.mark.asyncio
async def test_telemetry_hydration_lifecycle_and_deferred_finalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from astrbot.core.astr_main_agent import (
        _wire_nextgen_turn_seams,
        finalize_nextgen_turn_telemetry,
    )
    from astrbot.core.companion import telemetry as telemetry_mod
    from astrbot.core.companion.lifecycle import CompanionLifecycle
    from astrbot.core.provider.entities import ProviderRequest

    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.setattr(telemetry_mod, "_default_telemetry", None)

    # 1) Hydration skips corrupted lines & epoch-1970 test debris while reloading real turns.
    jsonl = tmp_path / "mind_telemetry.jsonl"
    now_ts = time.time()
    jsonl.write_text(
        "\n".join(
            [
                "{broken-json",
                json.dumps({"ts": 1.0, "realm_kind": "private", "assembly_ms": 2.0, "prefix_cache_hit": True}),
                json.dumps({"ts": now_ts - 60, "realm_kind": "private", "assembly_ms": 44.5, "history_ms": 5.2, "memory_ms": 21.3, "prefix_cache_hit": True, "coalesced_count": 3}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    hydrated = MindTelemetryObserver(jsonl_path=str(jsonl))
    assert hydrated.hydrate_from_disk() == 1
    assert hydrated.hydrate_from_disk() == 0  # idempotent
    assert hydrated.sequence == 1
    assert hydrated.summary_stats()["total_turns"] == 1
    assert hydrated.summary_stats()["avg_assembly_ms"] == pytest.approx(44.5)
    assert hydrated.summary_stats()["coalesced_messages_saved"] == 2

    # 2) CompanionLifecycle.telemetry no longer raises TypeError and returns a live observer.
    lc = CompanionLifecycle(SimpleNamespace())
    assert isinstance(lc.telemetry, MindTelemetryObserver)

    # 3) Deferred pipeline finalization captures post-hook prefix hit, perf_counter assembly_ms,
    #    hook memory/history timings, and group_coordinator coalesced burst count.
    obs = MindTelemetryObserver(jsonl_path=str(tmp_path / "live.jsonl"))
    ctx = SimpleNamespace(
        companion_telemetry=obs,
        companion_soul=None,
        companion_configuration={"identity": {"owner_ids": ["10001"]}},
    )
    for idx in range(2):
        extras = {
            "_nextgen_defer_telemetry": True,
            "_companion_group_pending_inputs": [("m2", object()), ("m3", object())] if idx == 1 else [],
            "_companion_prepare_timings": {
                "source_validation": 3.5,
                "parallel_reads": 14.0,
                "recent_context_and_intentions": 6.0,
                "evidence_assembly": 4.5,
                "reference_binding": 2.0,
            },
        }
        event = SimpleNamespace(
            unified_msg_origin="aiocqhttp:FriendMessage:10001",
            is_private_chat=lambda: True,
            get_sender_id=lambda: "10001",
            get_group_id=lambda: "",
            get_message_str=lambda: "hello",
            get_extra=lambda k, default=None, _e=extras: _e.get(k, default),
        )
        req = ProviderRequest(
            prompt="hello",
            system_prompt="STATIC PERSONA",
            session_id="owner-dm",
            conversation=SimpleNamespace(cid="owner-dm", persona_id=PERSONA),
        )
        t0 = time.perf_counter() - 0.025
        await _wire_nextgen_turn_seams(event, req, ctx)
        assert obs.sequence == idx  # still deferred until hooks finish
        req.system_prompt += "\n[Hook Static Layer]"
        finalize_nextgen_turn_telemetry(event, req, ctx, assembly_started=t0)
        assert obs.sequence == idx + 1

    stats = obs.summary_stats()
    assert stats["total_turns"] == 2
    assert stats["prefix_cache_hit_rate"] == pytest.approx(0.5)  # cold start + 1 hit
    assert stats["avg_assembly_ms"] >= 20.0
    assert stats["avg_memory_ms"] == pytest.approx(26.5)
    assert stats["avg_history_ms"] == pytest.approx(3.5)
    assert stats["coalesced_messages_saved"] == 2
    await obs.flush_and_close()


@pytest.mark.asyncio
async def test_mri_snapshot_and_live_revision_never_fallback_to_fake_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from starlette.requests import Request

    from astrbot.api.web import PluginRequest, bind_request_context
    from astrbot.core.companion import telemetry as telemetry_mod
    from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import DeskMriApiMixin

    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    obs = MindTelemetryObserver(jsonl_path=str(tmp_path / "mri_live.jsonl"))
    monkeypatch.setattr(telemetry_mod, "_default_telemetry", obs)

    class _Harness(DeskMriApiMixin):
        def __init__(self):
            self.plugin = SimpleNamespace(
                context=SimpleNamespace(
                    companion=SimpleNamespace(persona_id=PERSONA),
                    companion_configuration={"identity": {"owner_ids": ["10001"]}},
                ),
                services=SimpleNamespace(),
            )

        def _life_page_guard(self):
            return None

    harness = _Harness()
    req = PluginRequest(
        Request({"type": "http", "method": "GET", "path": "/mri", "query_string": b"", "headers": []}),
        username="owner",
    )
    with bind_request_context(req):
        snap0 = json.loads((await harness.page_mri_snapshot()).body)
        rev0 = json.loads((await harness.page_live_revision()).body)

    assert snap0["source"] == "live"
    assert snap0["stats"]["total_turns"] == 0
    assert snap0["stats"]["prefix_cache_hit"] == 0
    assert snap0["stats"]["avg_assembly_ms"] == 0
    assert snap0["stats"]["burst_turns_saved"] == 0
    assert rev0["revisions"]["telemetry"] == 0

    obs.record_turn({
        "ts": time.time(),
        "realm_kind": "private",
        "prefix_hash": "1122334455667788",
        "prefix_cache_hit": True,
        "assembly_ms": 51.2,
        "history_ms": 4.0,
        "memory_ms": 18.5,
        "coalesced_count": 3,
    })
    with bind_request_context(req):
        snap1 = json.loads((await harness.page_mri_snapshot()).body)
        rev1 = json.loads((await harness.page_live_revision()).body)

    assert snap1["source"] == "live"
    assert snap1["stats"]["total_turns"] == 1
    assert snap1["stats"]["prefix_cache_hit"] == pytest.approx(100.0)
    assert snap1["stats"]["avg_assembly_ms"] == pytest.approx(51.2)
    assert snap1["stats"]["avg_memory_ms"] == pytest.approx(18.5)
    assert snap1["stats"]["burst_turns_saved"] == 2
    assert rev1["revisions"]["telemetry"] == 1
    await obs.flush_and_close()


@pytest.mark.asyncio
async def test_dream_cards_retention_cap_30_enforced_on_prune(tmp_path: Path):
    store = SoulStateStore(tmp_path / "soul_cap.db")
    now_ts = time.time()

    def seed(conn):
        for idx in range(36):
            conn.execute(
                "INSERT INTO dream_cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"dream-cap-{idx:02d}",
                    PERSONA,
                    "2026-12-14",
                    f"梦境编号{idx}",
                    "我梦见书桌浮在安静的星河里，纸船轻轻荡过窗边。",
                    json.dumps(["星夜", "纸船"], ensure_ascii=False),
                    json.dumps(["m1"]),
                    json.dumps(["watercolor"]),
                    "",
                    0,
                    0,
                    "owner_private",
                    now_ts + idx,
                    now_ts + 30 * 86400,
                ),
            )
        removed = store.prune_expired(conn, now_ts + 40)
        return removed

    removed = await store.run(seed)
    assert removed["dream_cards"] == 6
    remaining = await store.list_dream_cards(PERSONA, limit=50, now=now_ts + 40)
    assert len(remaining) == 30
    ids = {row["dream_id"] for row in remaining}
    assert "dream-cap-35" in ids
    assert "dream-cap-00" not in ids
    store.close()


@pytest.mark.asyncio
async def test_autonomous_dream_placement_rotates_unpinned_and_protects_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    store = SoulStateStore(tmp_path / "soul_auto.db")
    now_ts = time.time()
    dreams = [
        {
            "dream_id": f"rem:d{idx}",
            "persona_id": PERSONA,
            "day_key": f"2026-12-1{idx}",
            "title": f"梦境明信片{idx}",
            "narrative": f"我梦见第 {idx} 张发着微光的星空纸船。",
            "atmosphere_tags": ["星夜", "暖灯"],
            "aesthetic_tags": ["watercolor"],
            "created_at": now_ts + idx,
        }
        for idx in range(1, 5)
    ]

    def seed(conn):
        for d in dreams:
            conn.execute(
                "INSERT INTO dream_cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    d["dream_id"], PERSONA, d["day_key"], d["title"], d["narrative"],
                    json.dumps(d["atmosphere_tags"], ensure_ascii=False), "[]",
                    json.dumps(d["aesthetic_tags"]), "", 0, 0, "owner_private",
                    d["created_at"], now_ts + 30 * 86400,
                ),
            )

    await store.run(seed)

    # Cat autonomously lays 3 dreams: desk keeps only the latest 2 unpinned dreams.
    for d in dreams[:3]:
        await desk_mri_api.auto_place_dream_on_desk(store, PERSONA, d, directory=tmp_path / "desk")

    cache = desk_mri_api._shared_hub((tmp_path / "desk").resolve())
    desk_dreams = [it for it in cache.load()["items"] if it["kind"] == "dream_card"]
    assert [it["payload"]["dream_id"] for it in desk_dreams] == ["rem:d2", "rem:d3"]
    assert all(it["pinned"] is False for it in desk_dreams)

    # Owner pins rem:d2 -> upgrades in-place to pinned=True, not evicted by dream 4.
    for item in cache.load()["items"]:
        if item["payload"].get("dream_id") == "rem:d2":
            state = cache.load()
            for entry in state["items"]:
                if entry["id"] == item["id"]:
                    entry["pinned"] = True
            cache.save(state)
            break

    await desk_mri_api.auto_place_dream_on_desk(store, PERSONA, dreams[3], directory=tmp_path / "desk")
    after = [it for it in cache.load()["items"] if it["kind"] == "dream_card"]
    after_ids = [it["payload"]["dream_id"] for it in after]
    assert "rem:d2" in after_ids  # pinned dream protected
    assert "rem:d4" in after_ids  # newest auto dream present
    assert len([it for it in after if not it["pinned"]]) <= desk_mri_api.AUTO_DREAM_DESK_LIMIT
    store.close()


@pytest.mark.asyncio
async def test_desk_trim_protects_pinned_rotates_ephemeral_and_batch_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from starlette.requests import Request

    from astrbot.api.web import PluginRequest, bind_request_context
    from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

    # 1) _trim_desk_items protects pinned keepsakes and caps ephemeral unpinned kinds.
    raw_items = [
        {"id": "p1", "persona_id": PERSONA, "kind": "note", "pinned": True},
        *[
            {"id": f"r{i}", "persona_id": PERSONA, "kind": "ritual_card", "pinned": False}
            for i in range(6)
        ],
        *[
            {"id": f"c{i}", "persona_id": PERSONA, "kind": "cat_reply", "pinned": False}
            for i in range(10)
        ],
    ]
    kept, evicted = desk_mri_api._trim_desk_items(raw_items, max_items=10)
    assert any(it["id"] == "p1" for it in kept)
    assert len(kept) == 10
    assert len([it for it in kept if it["kind"] == "ritual_card"]) <= desk_mri_api.RITUAL_CARD_DESK_LIMIT
    assert len([it for it in kept if it["kind"] == "cat_reply"]) <= desk_mri_api.CAT_REPLY_DESK_LIMIT
    assert len(evicted) == len(raw_items) - len(kept)

    # 2) batch_move updates multiple coordinates in a single atomic POST.
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk_batch")
    store = SoulStateStore(tmp_path / "soul_batch.db")

    class _Harness(desk_mri_api.DeskMriApiMixin):
        def __init__(self):
            self.plugin = SimpleNamespace(
                context=SimpleNamespace(
                    companion=SimpleNamespace(persona_id=PERSONA, soul_store=store),
                    companion_soul=SoulService(store=store),
                    companion_hooks=SimpleNamespace(active=True),
                ),
                services=SimpleNamespace(hooks=SimpleNamespace(active=True)),
            )

        def _desk_guard(self):
            return None

    harness = _Harness()
    cache = desk_mri_api._shared_hub((tmp_path / "desk_batch").resolve())
    c1 = desk_mri_api._companion_card(PERSONA, "note", {"text": "one"})
    c2 = desk_mri_api._companion_card(PERSONA, "note", {"text": "two"})
    cache.append_card(cache.load(), c1)
    cache.append_card(cache.load(), c2)

    body = json.dumps({
        "action": "batch_move",
        "moves": [
            {"id": c1["id"], "x": 0.25, "y": 0.35, "tilt": -1.5},
            {"id": c2["id"], "x": 0.75, "y": 0.65, "tilt": 1.5},
        ],
    }).encode("utf-8")
    req = PluginRequest(
        Request(
            {"type": "http", "method": "POST", "path": "/desk", "query_string": b"", "headers": [(b"content-type", b"application/json")]},
            receive=AsyncMock(return_value={"type": "http.request", "body": body, "more_body": False}),
        ),
        username="owner",
    )
    with bind_request_context(req):
        resp = await harness.page_desk_item_action()
    assert resp.status_code == 200
    payload = json.loads(resp.body)
    assert payload["ok"] is True and payload["updated"] == 2
    saved = {it["id"]: it for it in cache.load()["items"]}
    assert (saved[c1["id"]]["x"], saved[c1["id"]]["y"]) == (0.25, 0.35)
    assert (saved[c2["id"]]["x"], saved[c2["id"]]["y"]) == (0.75, 0.65)

    # The Vue client lays out the first page without writing positions.
    desk = (VUE_VIEWS / "SharedDeskView.vue").read_text(encoding="utf-8")
    assert "limits?.stage_limit" in desk and "? limit : 9" in desk
    assert "galleryOverflow" in desk and 'v-for="item in galleryOverflow"' in desk
    assert "itemAction(item," in desk
    assert "batch_move" not in desk
    store.close()


def _make_stub_qzone_service(qzone_cfg=None):
    svc = object.__new__(HostQzoneService)
    svc._active = True
    svc._policy = object()
    svc.reads = SharedReads()
    svc.sources = SimpleNamespace(external_source_policies={"qzone": svc._policy})
    svc.context = SimpleNamespace(
        companion_configuration={
            "qzone": {
                "auto_bind_cookie": True,
                "cookie_domain": "user.qzone.qq.com",
                **(qzone_cfg or {}),
            }
        },
        companion=SimpleNamespace(domain=lambda _ev: "dom:qzone-retry"),
    )
    return svc


@pytest.mark.asyncio
async def test_qzone_account_retries_transient_onebot_error_and_succeeds(monkeypatch):
    from aiocqhttp.exceptions import ActionFailed

    from astrbot.core.external_qzone import service as qzone_service_mod

    monkeypatch.setattr(qzone_service_mod, "_COOKIE_RETRY_DELAY_S", 0.0)
    calls = []

    async def fake_call_action(action, **kwargs):
        calls.append((action, kwargs.get("domain")))
        if len(calls) == 1:
            raise ActionFailed(100)
        return {"cookies": "uin=o123456; p_skey=secret_token_ok"}

    svc = _make_stub_qzone_service()
    event = SimpleNamespace(
        bot=SimpleNamespace(call_action=fake_call_action),
        get_self_id=lambda: "123456",
    )
    account = await svc.account(event)
    assert account.bot_id == "123456"
    assert calls == [
        ("get_cookies", "user.qzone.qq.com"),
        ("get_cookies", "user.qzone.qq.com"),
    ]


@pytest.mark.asyncio
async def test_qzone_account_falls_back_to_sibling_domain_and_redacts_logs(monkeypatch):
    from astrbot.core.external_qzone import service as qzone_service_mod

    monkeypatch.setattr(qzone_service_mod, "_COOKIE_RETRY_DELAY_S", 0.0)
    calls = []
    warnings = []
    monkeypatch.setattr(
        qzone_service_mod.logger,
        "warning",
        lambda msg, *args: warnings.append(msg % args if args else msg),
    )

    async def fake_call_action(action, **kwargs):
        domain = kwargs.get("domain")
        calls.append((action, domain))
        if domain == "user.qzone.qq.com":
            return {"cookies": "uin=o123456; super_secret_cookie=DO_NOT_LOG_ME"}
        return {"cookies": "uin=o123456; p_skey=fallback_secret_value"}

    svc = _make_stub_qzone_service()
    event = SimpleNamespace(
        bot=SimpleNamespace(call_action=fake_call_action),
        get_self_id=lambda: "123456",
    )
    account = await svc.account(event)
    assert account.bot_id == "123456"
    assert calls == [
        ("get_cookies", "user.qzone.qq.com"),
        ("get_cookies", "user.qzone.qq.com"),
        ("get_cookies", "qzone.qq.com"),
    ]
    assert warnings
    joined = "\n".join(warnings)
    assert "super_secret_cookie" in joined
    assert "DO_NOT_LOG_ME" not in joined
    assert "fallback_secret_value" not in joined


@pytest.mark.asyncio
async def test_qzone_account_caps_double_timeout_and_blocks_unverified_account(monkeypatch):
    from astrbot.core.external_qzone import service as qzone_service_mod

    monkeypatch.setattr(qzone_service_mod, "_COOKIE_RETRY_DELAY_S", 0.0)

    # 1) Double TimeoutError stops after 2 primary calls (does not stall on fallback domain).
    timeout_calls = []

    async def timeout_call_action(action, **kwargs):
        timeout_calls.append(kwargs.get("domain"))
        raise TimeoutError()

    svc1 = _make_stub_qzone_service()
    ev1 = SimpleNamespace(
        bot=SimpleNamespace(call_action=timeout_call_action),
        get_self_id=lambda: "123456",
    )
    with pytest.raises(QzoneError, match="qzone_credentials_unavailable"):
        await svc1.account(ev1)
    assert timeout_calls == ["user.qzone.qq.com", "user.qzone.qq.com"]

    # 2) Owner mismatch (unverified account) fails immediately with ValueError, zero retries.
    mismatch_calls = []

    async def mismatch_call_action(action, **kwargs):
        mismatch_calls.append(kwargs.get("domain"))
        return {"cookies": "uin=o999999; p_skey=wrong_owner_token"}

    svc2 = _make_stub_qzone_service()
    ev2 = SimpleNamespace(
        bot=SimpleNamespace(call_action=mismatch_call_action),
        get_self_id=lambda: "123456",
    )
    with pytest.raises(ValueError, match="unverified account"):
        await svc2.account(ev2)
    assert mismatch_calls == ["user.qzone.qq.com"]


@pytest.mark.asyncio
async def test_public_life_cue_hides_superseded_mood_without_breaking_group_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from astrbot.core.companion import life
    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "life_cue.db"))
    await db.initialize()
    try:
        base_dt = datetime(2026, 12, 14, 22, 30, tzinfo=timezone(timedelta(hours=8)))
        later_dt = datetime(2026, 12, 15, 10, 2, tzinfo=timezone(timedelta(hours=8)))
        config = {"proactive": {"life_enabled": True}}

        async with db.get_db() as session:
            head, _ = await life._load(session, life._STATE_KEY)
            life._write(
                session,
                life._STATE_KEY,
                head,
                {
                    "current_activity": "洗漱准备钻被窝",
                    "location": "家里卧室",
                    "mood": "洗完热水澡后暖洋洋的困倦",
                    "updated_at": base_dt.isoformat(),
                    "autonomous_fields": {
                        "current_activity": base_dt.timestamp(),
                        "location": base_dt.timestamp(),
                        "mood": base_dt.timestamp(),
                    },
                },
                base_dt.timestamp(),
            )
            phead, _ = await life._load(session, life._PRIVATE_STATE_KEY)
            life._write(
                session,
                life._PRIVATE_STATE_KEY,
                phead,
                {
                    "current_activity": "在客厅听雨喝热茶",
                    "location": "家里客厅",
                    "mood": "舒展暖融融",
                    "updated_at": later_dt.isoformat(),
                    "field_stamps": {
                        "current_activity": later_dt.timestamp(),
                        "location": later_dt.timestamp(),
                        "mood": later_dt.timestamp(),
                    },
                },
                later_dt.timestamp(),
            )
            await session.commit()

        monkeypatch.setattr(life, "_now", lambda value=None: later_dt if value is None else value)
        cue = await life.read_public_life_cue(db, config)
        assert cue == ""
        assert "洗完热水澡" not in cue
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_dream", [False, True])
async def test_proactive_accept_public_plan_advances_public_life_and_runs_owner_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_dream
):
    from astrbot.core.companion import life, proactive_schedule
    from astrbot.core.companion.proactive_schedule import PROACTIVE_STATE_KEY
    from astrbot.core.companion.soul.vitality_events import Impulse, VitalityEventStore
    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "proactive_sync.db"))
    await db.initialize()
    soul = _make_soul(tmp_path)
    day_dt = datetime(2026, 12, 15, 11, 30, tzinfo=timezone(timedelta(hours=8)))
    ev_store = VitalityEventStore(soul.store.db_path)
    # A missing private dream cannot serve as proof of an activity. Keep a
    # separate positive control for a legitimate, independent life impulse.
    ev_store.enqueue_impulse(
        Impulse(
            "dream:d-wake",
            PERSONA,
            "dream_saved",
            "记下了一张梦境卡",
            day_dt.timestamp() - 600,
        )
        if missing_dream
        else Impulse(
            "activity:wake",
            PERSONA,
            "life_activity",
            "完成了一项生活活动",
            day_dt.timestamp() - 600,
        ),
        now_ts=day_dt.timestamp(),
    )

    try:
        # Seed public bedtime scene + newer private morning scene.
        night_dt = datetime(2026, 12, 14, 22, 30, tzinfo=timezone(timedelta(hours=8)))
        morning_dt = datetime(2026, 12, 15, 9, 0, tzinfo=timezone(timedelta(hours=8)))
        async with db.get_db() as session:
            head, _ = await life._load(session, life._STATE_KEY)
            life._write(
                session,
                life._STATE_KEY,
                head,
                {
                    "current_activity": "准备睡觉",
                    "location": "卧室",
                    "mood": "困倦",
                    "updated_at": night_dt.isoformat(),
                    "autonomous_fields": {
                        "current_activity": night_dt.timestamp(),
                        "location": night_dt.timestamp(),
                        "mood": night_dt.timestamp(),
                    },
                },
                night_dt.timestamp(),
            )
            phead, _ = await life._load(session, life._PRIVATE_STATE_KEY)
            life._write(
                session,
                life._PRIVATE_STATE_KEY,
                phead,
                {
                    "current_activity": "在书桌前听雨喝茶",
                    "location": "书桌边",
                    "mood": "惬意",
                    "updated_at": morning_dt.isoformat(),
                    "field_stamps": {
                        "current_activity": morning_dt.timestamp(),
                        "location": morning_dt.timestamp(),
                        "mood": morning_dt.timestamp(),
                    },
                },
                morning_dt.timestamp(),
            )
            await session.commit()

        # Put global speak under cooldown so speech_block is non-empty!
        await db.insert_preference_or_update(
            *PROACTIVE_STATE_KEY,
            {"day": "2026-12-15", "daily_count": 0, "last_speak_at": day_dt.timestamp() - 60, "history": []},
        )

        sent_messages: list[dict] = []

        class _FakeBot:
            async def call_action(self, action: str, **kwargs):
                sent_messages.append({"action": action, **kwargs})
                return {"status": "ok", "retcode": 0, "data": {"message_id": 778899}}

        platform = SimpleNamespace(bot=_FakeBot(), meta=lambda: SimpleNamespace(id="qq-main"))
        configured = SimpleNamespace(resolve_account=AsyncMock(return_value=(platform, "99999")))
        calls = iter([
            json.dumps({
                "action": "live_activity",
                "action_params": {"activity": "去客厅沙发窝着歇息"},
                "life_state": {"current_activity": "在客厅窝着听雨", "location": "客厅", "mood": "轻松"},
            }),
            json.dumps({"action": "accept_public_plan"}),
            "刚才记下了一个暖暖的小梦境，醒来想悄悄告诉主人喵。",
        ])

        async def _fake_llm(**kwargs):
            return next(calls)

        ctx = SimpleNamespace(
            companion=SimpleNamespace(
                database=db,
                persona_id=PERSONA,
                journal=SimpleNamespace(
                    find_owner_diary_domains=AsyncMock(
                        return_value=[
                            json.dumps([
                                "aiocqhttp",
                                "default",
                                "100000002",
                                PERSONA,
                                "FriendMessage",
                                "100000001",
                            ])
                        ]
                    )
                ),
            ),
            sources=SimpleNamespace(database=db),
            companion_soul=soul,
            companion_configured_actions=configured,
            companion_hooks=SimpleNamespace(_afterglow_pending={}, notify_owner_living_changed=MagicMock()),
            companion_configuration={
                "proactive": {
                    "enabled": True,
                    "life_enabled": True,
                    "life_provider_id": "test-provider",
                    "owner_share_enabled": True,
                    "quiet_hours_start": 0,
                    "quiet_hours_end": 8,
                }
            },
            get_config=lambda *_: {"timezone": "Asia/Shanghai"},
            persona_manager=SimpleNamespace(selected_default_persona_id=PERSONA),
        )
        monkeypatch.setattr(proactive_schedule, "load_life_persona", AsyncMock(return_value="Cat"))
        monkeypatch.setattr(
            proactive_schedule,
            "resolve_owner_rem_domain",
            AsyncMock(return_value=json.dumps(["aiocqhttp", "qq-main", "99999", PERSONA, "FriendMessage", "10001"])),
        )
        sched = HostProactiveSchedule(ctx, clock=day_dt.timestamp, llm_call=_fake_llm)
        monkeypatch.setattr(sched, "_local_now", lambda: day_dt)
        monkeypatch.setattr(sched, "_permitted", AsyncMock(return_value=True))

        outcome = await sched.run_once(force=True)
        assert outcome == "live_activity"

        # Verify public life state actually updated instead of staying stuck at bedtime!
        pub_state = await life.read_life_state(db, now=day_dt)
        assert pub_state["current_activity"] == "在客厅窝着听雨"
        assert pub_state["location"] == "客厅"

        if missing_dream:
            assert sent_messages == []
            return
        # Verify owner share ran after non-speak live_activity even though speech_block was active!
        assert len(sent_messages) == 1
        assert sent_messages[0]["action"] == "send_private_msg"
        assert sent_messages[0]["user_id"] == 10001
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_desk_reply_uses_astrbot_logger_and_warns_on_missing_provider(
    caplog: pytest.LogCaptureFixture,
):
    assert desk_mri_api.logger.name.startswith("astrbot")

    class _Stub(DeskMriApiMixin):
        @staticmethod
        async def _desk_text_provider(_context):
            return None

    with caplog.at_level("WARNING"):
        reply = await _Stub()._write_desk_reply(
            context=SimpleNamespace(),
            persona_id=PERSONA,
            cards=[],
            latest=None,
            photo=None,
            mood={},
            clock={"local_time": "12:00"},
            sky={"label": "正午"},
            posture={"line": "乖乖蹲着", "mood_tag": "calm"},
        )
    assert reply == ""
    assert any("no active text provider" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_proactive_owner_share_records_source_and_conversation_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):

    from astrbot.core.companion.soul.vitality_events import Impulse, VitalityEventStore
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.db.po import SourceHead, SourceRevision
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.source_manager import SourceManager

    db = SQLiteDatabase(str(tmp_path / "share_conv.db"))
    await db.initialize()
    soul = _make_soul(tmp_path)
    ev_store = VitalityEventStore(soul.store.db_path)
    day_dt = datetime(2026, 12, 15, 13, 20, tzinfo=timezone(timedelta(hours=8)))
    day_ts = day_dt.timestamp()
    await soul.store.run(
        lambda conn: conn.execute(
            "INSERT INTO dream_cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "d-share-ctx",
                PERSONA,
                "2026-12-15",
                "被窝里的星光梦",
                "梦到窝在主人怀里听着窗外小雨，暖呼呼的。",
                "[]",
                "[]",
                "[]",
                "",
                1,
                0,
                "owner_private",
                day_ts - 600,
                day_ts + 86400,
            ),
        )
    )
    ev_store.enqueue_impulse(
        Impulse("dream:d-share-ctx", PERSONA, "dream_saved", "记下了一张梦境卡", day_ts - 300),
        now_ts=day_ts,
    )

    try:
        conv_mgr = ConversationManager(db)
        umo = "default:FriendMessage:100000001"
        cid = await conv_mgr.new_conversation(umo, "default", persona_id=PERSONA)
        await conv_mgr.update_conversation(
            umo,
            cid,
            history=[{"role": "user", "content": [{"type": "text", "text": "晚安"}]}],
        )
        sources = SourceManager(db)
        platform = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="default"),
            bot=SimpleNamespace(call_action=AsyncMock(return_value={"message_id": 556677})),
        )
        share_text = "主人，我刚刚醒来突然想起昨晚在被窝里做的那个梦，心里暖烘烘的喵~"
        sched = object.__new__(HostProactiveSchedule)
        sched._llm_call = AsyncMock(return_value=SimpleNamespace(completion_text=share_text))
        sched.context = SimpleNamespace(
            companion_soul=soul,
            companion_hooks=SimpleNamespace(_afterglow_pending={}, notify_owner_living_changed=MagicMock()),
            sources=sources,
            conversation_manager=conv_mgr,
            companion_configuration={
                "owner_ids": ["100000001"],
                "persona_id": PERSONA,
                "proactive": {"enabled": True, "owner_share_enabled": True},
            },
            persona_manager=SimpleNamespace(selected_default_persona_id=PERSONA),
        )
        sched._config = lambda: {"enabled": True, "owner_share_enabled": True}
        sched._local_now = lambda: day_dt
        sched._quiet_end = lambda _now, _cfg: None

        owner_domain = json.dumps(["aiocqhttp", "default", "100000002", PERSONA, "FriendMessage", "100000001"])
        with (
            patch("astrbot.core.companion.proactive_schedule.resolve_soul_persona_id", return_value=PERSONA),
            patch("astrbot.core.companion.proactive_schedule.resolve_owner_rem_domain", AsyncMock(return_value=owner_domain)),
        ):
            res = await sched._maybe_run_owner_share(
                {"enabled": True, "owner_share_enabled": True},
                day_dt,
                platform=platform,
                account="100000002",
                provider_ids=["default-provider"],
                persona="你是杰米妮。",
            )
        assert res == {"status": "delivered"}

        conv = await conv_mgr.get_conversation(umo, cid)
        history = json.loads(conv.history)
        assert len(history) == 2
        appended = history[-1]
        assert appended["role"] == "assistant"
        assert appended["content"] == [{"type": "text", "text": share_text}]
        binding = appended["_source_binding"]
        assert binding["persona_id"] == PERSONA
        assert binding["source_refs"][0][0] == "556677"

        expected_scope = json.dumps(
            ["aiocqhttp", "default", "100000002", "FriendMessage", "100000001"],
            separators=(",", ":"),
        )
        async with db.get_db() as session:
            head = await session.get(SourceHead, (expected_scope, "556677"))
            assert head is not None and head.allowed and not head.conflicted
            rev = await session.get(SourceRevision, (expected_scope, "556677", head.revision))
            assert rev is not None
            payload = json.loads(rev.content)
            assert payload["source_kind"] == "protocol_accepted"
            assert payload["delivery_kind"] == "text"
            assert payload["text"] == share_text
            assert head.revision == binding["source_refs"][0][1]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_proactive_stale_public_scene_receives_reset_hint_without_leaking_private_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from astrbot.core.companion import life, proactive_schedule
    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "stale_sync.db"))
    await db.initialize()
    soul = _make_soul(tmp_path)
    day_dt = datetime(2026, 12, 15, 14, 45, tzinfo=timezone(timedelta(hours=8)))
    night_dt = datetime(2026, 12, 14, 22, 30, tzinfo=timezone(timedelta(hours=8)))
    afternoon_dt = datetime(2026, 12, 15, 14, 15, tzinfo=timezone(timedelta(hours=8)))

    try:
        async with db.get_db() as session:
            head, _ = await life._load(session, life._STATE_KEY)
            life._write(
                session,
                life._STATE_KEY,
                head,
                {
                    "current_activity": "准备钻被窝",
                    "location": "卧室",
                    "outfit": "珊瑚绒睡衣",
                    "day": "2026-12-14",
                    "updated_at": night_dt.isoformat(),
                    "autonomous_fields": {
                        "current_activity": night_dt.timestamp(),
                        "location": night_dt.timestamp(),
                        "outfit": night_dt.timestamp(),
                    },
                },
                night_dt.timestamp(),
            )
            phead, _ = await life._load(session, life._PRIVATE_STATE_KEY)
            life._write(
                session,
                life._PRIVATE_STATE_KEY,
                phead,
                {
                    "current_activity": "在客厅沙发秘密喝热茶",
                    "location": "客厅",
                    "outfit": "米白针织开衫",
                    "day": "2026-12-15",
                    "updated_at": afternoon_dt.isoformat(),
                    "field_stamps": {
                        "current_activity": afternoon_dt.timestamp(),
                        "location": afternoon_dt.timestamp(),
                        "outfit": afternoon_dt.timestamp(),
                    },
                },
                afternoon_dt.timestamp(),
            )
            await session.commit()

        captured_calls: list[dict] = []
        responses = iter([
            json.dumps({
                "action": "live_activity",
                "life_state": {
                    "current_activity": "在客厅听雨看书",
                    "location": "客厅",
                    "outfit": "米白针织开衫配短裙",
                    "mood": "惬意安宁",
                },
            }),
            json.dumps({"action": "accept_public_plan"}),
        ])

        async def _fake_llm(**kwargs):
            captured_calls.append(kwargs)
            return next(responses)

        ctx = SimpleNamespace(
            companion=SimpleNamespace(
                database=db,
                persona_id=PERSONA,
                journal=SimpleNamespace(
                    find_owner_diary_domains=AsyncMock(
                        return_value=[
                            json.dumps([
                                "aiocqhttp",
                                "default",
                                "100000002",
                                PERSONA,
                                "FriendMessage",
                                "100000001",
                            ])
                        ]
                    )
                ),
            ),
            sources=SimpleNamespace(database=db),
            companion_soul=soul,
            companion_configuration={
                "proactive": {
                    "enabled": True,
                    "life_enabled": True,
                    "life_provider_id": "test-provider",
                    "quiet_hours_start": 0,
                    "quiet_hours_end": 8,
                }
            },
            get_config=lambda *_: {"timezone": "Asia/Shanghai"},
            persona_manager=SimpleNamespace(selected_default_persona_id=PERSONA),
        )
        monkeypatch.setattr(proactive_schedule, "load_life_persona", AsyncMock(return_value="Cat"))
        sched = HostProactiveSchedule(ctx, clock=day_dt.timestamp, llm_call=_fake_llm)
        monkeypatch.setattr(sched, "_local_now", lambda: day_dt)
        monkeypatch.setattr(sched, "_permitted", AsyncMock(return_value=True))

        assert await sched.run_once(force=True) == "live_activity"
        assert len(captured_calls) == 2
        pub_sys, pub_prompt = captured_calls[0]["system_prompt"], captured_calls[0]["prompt"]
        priv_sys = captured_calls[1]["system_prompt"]

        assert "上一条公开活动记录已过时" in pub_sys
        assert "秘密喝热茶" not in pub_sys and "秘密喝热茶" not in pub_prompt
        assert '优先返回 {"action":"accept_public_plan"}' in priv_sys

        pub_state = await life.read_life_state(db, now=day_dt)
        assert pub_state["current_activity"] == "在客厅听雨看书"
        assert pub_state["outfit"] == "米白针织开衫配短裙"
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_wave2a_auto_dream_owner_scope_visible_and_music_card_no_ghost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk_w2a")
    store = SoulStateStore(tmp_path / "soul_w2a.db")
    try:
        dream = {
            "dream_id": "rem:owner_visible_1",
            "title": "星光书桌梦",
            "narrative": "我在窗边数着慢慢落下来的星光，心里暖暖的。",
            "atmosphere_tags": ["星光", "暖意"],
            "created_at": time.time(),
        }
        await desk_mri_api.auto_place_dream_on_desk(store, PERSONA, dream, directory=tmp_path / "desk_w2a")

        # Add a card owned by a completely different scope digest to ensure isolation still holds.
        cache = desk_mri_api._shared_hub((tmp_path / "desk_w2a").resolve())
        state = cache.load()
        other_card = desk_mri_api._companion_card(PERSONA, "note", {"text": "other-owner"})
        other_card["owner_scope"] = "other-digest-999"
        cache.append_card(state, other_card)

        class _Harness(desk_mri_api.DeskMriApiMixin):
            def __init__(self):
                self.plugin = SimpleNamespace(
                    context=SimpleNamespace(
                        companion=SimpleNamespace(persona_id=PERSONA, soul_store=store),
                        companion_soul=SoulService(store=store),
                        companion_hooks=SimpleNamespace(active=True),
                        companion_configuration={},
                    ),
                    services=SimpleNamespace(hooks=SimpleNamespace(active=True)),
                )

            def _desk_owner_scope(self):
                return "verified-owner-digest-123"

        data = await _Harness()._desk_state_data()
        ids = [it["payload"].get("dream_id") for it in data["items"] if it["kind"] == "dream_card"]
        assert "rem:owner_visible_1" in ids
        assert all(it["payload"].get("text") != "other-owner" for it in data["items"])

        # Push MUSIC_CARD_LIMIT + 2 music cards and verify overflow is deleted from SQLite too.
        ctx = SimpleNamespace(
            companion=SimpleNamespace(persona_id=PERSONA, soul_store=store),
            companion_soul=SoulService(store=store),
            companion_hooks=SimpleNamespace(active=True),
        )
        for idx in range(desk_mri_api.MUSIC_CARD_LIMIT + 2):
            await desk_mri_api.append_desk_music_card(
                ctx,
                track=f"Track-{idx}",
                uploader="Artist",
                song_id=f"track-{idx}",
            )
        sql_music = [r for r in await store.list_desk_objects(PERSONA) if r.get("kind") == "music_card"]
        assert len(sql_music) <= desk_mri_api.MUSIC_CARD_LIMIT
    finally:
        store.close()


@pytest.mark.asyncio
async def test_wave2a_desk_objects_cap_protects_pinned_and_targeted_settlement(tmp_path: Path):
    store = SoulStateStore(tmp_path / "soul_cap.db")
    try:
        now = time.time()
        await store.upsert_desk_object("pinned-keep", PERSONA, kind="note", title="Keep", payload={"text": "x"}, pinned=True)
        for idx in range(65):
            await store.upsert_desk_object(f"unpinned-{idx}", PERSONA, kind="note", title=f"N{idx}", payload={"text": "y"}, pinned=False)
        await store.run(lambda conn: store.prune_expired(conn, now))
        remaining = await store.list_desk_objects(PERSONA)
        assert len(remaining) == store.RETENTION_CAPS["desk_objects"]
        assert any(r["object_id"] == "pinned-keep" for r in remaining)
    finally:
        store.close()


def test_wave2a_angel_eye_retention_cap(tmp_path: Path):
    from data.plugins.astrbot_plugin_angel_eye.services.history_repository import (
        HistoryRepository,
    )

    repo = HistoryRepository(db_path=tmp_path / "angel_eye.db", max_messages_per_group=100)
    try:
        msgs = [
            {
                "message_id": str(i),
                "message_seq": i,
                "time": 1_700_000_000 + i,
                "sender": {"user_id": "100", "nickname": "Alice"},
                "message": [{"type": "text", "data": {"text": f"msg-{i}"}}],
            }
            for i in range(130)
        ]
        res = repo.insert_messages("g1", msgs)
        assert res.inserted_count == 130
        assert repo.count_messages("g1") == 100
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_post_audit_fixes_media_json_dream_pin_active_turn_and_ro_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import hashlib
    import sqlite3
    import weakref

    from astrbot.core.companion.soul.share_seam import has_active_owner_turn
    from astrbot.core.pipeline.process_stage import follow_up

    # 1. has_active_owner_turn ignores lingering hooks.events and group chat runners,
    #    and only fires for _afterglow_pending or active owner-DM runners.
    class _Evt:
        def __init__(self, private: bool, sender: str):
            self._private = private
            self._sender = sender

        def is_private_chat(self):
            return self._private

        def get_sender_id(self):
            return self._sender

    stale_evt = _Evt(True, "10001")
    hooks = SimpleNamespace(_afterglow_pending={}, events=weakref.WeakSet([stale_evt]))
    monkeypatch.setattr(follow_up, "_ACTIVE_AGENT_RUNNERS", {})
    assert has_active_owner_turn(hooks, ("10001",)) is False

    group_runner = SimpleNamespace(
        run_context=SimpleNamespace(context=SimpleNamespace(event=_Evt(False, "10001")))
    )
    monkeypatch.setattr(follow_up, "_ACTIVE_AGENT_RUNNERS", {"g1": group_runner})
    assert has_active_owner_turn(hooks, ("10001",)) is False

    owner_runner = SimpleNamespace(
        run_context=SimpleNamespace(context=SimpleNamespace(event=_Evt(True, "10001")))
    )
    monkeypatch.setattr(follow_up, "_ACTIVE_AGENT_RUNNERS", {"p1": owner_runner})
    assert has_active_owner_turn(hooks, ("10001",)) is True

    monkeypatch.setattr(follow_up, "_ACTIVE_AGENT_RUNNERS", {})
    hooks._afterglow_pending["owner"] = 1
    assert has_active_owner_turn(hooks, ("10001",)) is True

    # 2. SoulStateStore._run_readonly_sync falls back on sqlite3.OperationalError.
    store = SoulStateStore(tmp_path / "soul_ro_fb.db")
    try:
        await store.upsert_desk_object("obj-1", PERSONA, kind="note", title="T", payload={"text": "ok"})
        monkeypatch.setattr(
            store,
            "readonly_connection",
            lambda: (_ for _ in ()).throw(sqlite3.OperationalError("wal recovery")),
        )
        rows = await store.list_desk_objects(PERSONA)
        assert any(r["object_id"] == "obj-1" for r in rows)

        # 3. page_desk_media(?format=json) encodes PNG via module-level base64 without NameError,
        #    and auto-placed owner_private dream cards can be pinned via page_desk_item_action.
        hub_dir = tmp_path / "desk_media_hub"
        media_dir = hub_dir / "desk_media"
        media_dir.mkdir(parents=True, exist_ok=True)
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        digest = hashlib.sha256(png_bytes).hexdigest()
        (media_dir / f"{digest}.png").write_bytes(png_bytes)
        monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: hub_dir)

        placed = await desk_mri_api.auto_place_dream_on_desk(
            store,
            PERSONA,
            {"dream_id": "rem:pin_me", "title": "Pinnable Dream", "narrative": "stars"},
            directory=hub_dir,
            owner_scope="owner_private",
        )
        assert placed is not None

        class _Page(DeskMriApiMixin):
            def __init__(self):
                self.plugin = SimpleNamespace(
                    context=SimpleNamespace(
                        companion=SimpleNamespace(persona_id=PERSONA, soul_store=store),
                        companion_soul=SoulService(store=store),
                        companion_configuration={},
                    ),
                    services=SimpleNamespace(hooks=SimpleNamespace(active=True)),
                )

            def _desk_guard(self):
                return None

            def _desk_owner_scope(self):
                return "verified-digest-abc"

        page = _Page()
        monkeypatch.setattr(
            desk_mri_api,
            "request",
            SimpleNamespace(query={"sha256": digest, "format": "json"}, username="astrbot"),
        )
        # A file on disk is not a grant. Upload through the real owner path.
        import base64

        assert (await page.page_desk_media()).status_code == 404
        monkeypatch.setattr(
            page, "_read_json",
            AsyncMock(return_value=({
                "kind": "photo", "data_base64": base64.b64encode(png_bytes).decode(),
            }, None)),
            raising=False,
        )
        assert (await page.page_desk_drop()).status_code == 201
        resp = await page.page_desk_media()
        assert resp.status_code == 200
        body = json.loads(resp.body.decode("utf-8"))
        assert body["ok"] is True
        assert body["image"].startswith("data:image/png;base64,")

        async def _fake_read_json(limit=0):
            return {"action": "pin", "id": placed["id"]}, None

        monkeypatch.setattr(page, "_read_json", _fake_read_json)
        pin_resp = await page.page_desk_item_action()
        assert pin_resp.status_code == 200
        assert json.loads(pin_resp.body.decode("utf-8"))["item"]["pinned"] is True
    finally:
        store.close()


@pytest.mark.asyncio
async def test_internal_stage_early_return_does_not_raise_unbound_req():
    import inspect

    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
        InternalAgentSubStage,
    )

    src = inspect.getsource(InternalAgentSubStage.process)
    assert "req: ProviderRequest | None = None" in src
    assert "if req is not None:" in src


@pytest.mark.asyncio
async def test_stale_injected_dossier_refresh_and_consolidation_active_domain_defer(
    monkeypatch: pytest.MonkeyPatch,
):
    from contextlib import asynccontextmanager

    from astrbot.core.agent.message import SourceReference, TextPart
    from astrbot.core.companion.consolidation_schedule import HostConsolidationSchedule
    from astrbot.core.companion.history import StaleInjectedEvidenceError
    from astrbot.core.companion_hooks import (
        COMPANION_EVIDENCE_HEADER,
        format_companion_evidence_memo,
    )
    from astrbot.core.pipeline.process_stage import follow_up

    assert issubclass(StaleInjectedEvidenceError, ValueError)

    class _FakePrep:
        def __init__(self, gen: int = 1):
            self.generation = gen
            self.sources = ()
            self.current_id = "m1"

    class _FakeEvent:
        def __init__(self):
            self.unified_msg_origin = "default:FriendMessage:100000001"
            self._extras: dict = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    domain = '["aiocqhttp","default","bot","Gemini","FriendMessage","100000001"]'
    scope = '["aiocqhttp","default","bot","FriendMessage","100000001"]'
    dossier_ref_v1 = SourceReference(
        scope=scope,
        persona_id=PERSONA,
        namespace="companion_memory",
        source_id="dossier:1",
        revision="1",
    )
    dossier_ref_v2 = SourceReference(
        scope=scope,
        persona_id=PERSONA,
        namespace="companion_memory",
        source_id="dossier:1",
        revision="2",
    )
    required_ref = SourceReference(
        scope=scope,
        persona_id=PERSONA,
        namespace="companion_memory",
        source_id="resume:1",
        revision="1",
    )

    allowed_map = {dossier_ref_v1: False, required_ref: True}

    @asynccontextmanager
    async def _fake_db():
        yield object()

    class _FakeSources:
        database = SimpleNamespace(get_db=_fake_db)

        def _scope(self, ev):
            return scope

        async def external_revision_access_in_session(self, session, ev, refs):
            return {r: allowed_map.get(r, False) for r in refs}

        async def read_many_in_session(self, session, ev, refs, states_only=True):
            return {}

    async def _fake_injected_view(ev, *, today):
        return {"memory_id": "dossier:1", "revision": 2, "content": "fresh dossier v2"}

    async def _fake_issue(ev, rows, *, kind="memory"):
        return (dossier_ref_v2,) if kind == "companion_dossier" else ()

    ctx = SimpleNamespace(
        sources=_FakeSources(),
        get_config=lambda umo=None: {},
        companion=SimpleNamespace(
            domain=lambda event: domain,
            dossier=SimpleNamespace(injected_view=_fake_injected_view)
        ),
        companion_memory_references=SimpleNamespace(issue=_fake_issue),
    )

    hooks = object.__new__(CompanionHooks)
    hooks.active = True
    hooks.context = ctx

    prep = _FakePrep()
    monkeypatch.setattr("astrbot.core.companion_hooks.extends_preparation", lambda a, b: a is b)

    ev = _FakeEvent()
    evidence = {"dossier": {"memory_id": "dossier:1", "revision": 1, "content": "old dossier v1"}}
    part = TextPart(text=format_companion_evidence_memo(evidence)).mark_as_temp()
    assert part.text.startswith(COMPANION_EVIDENCE_HEADER)

    ev.set_extra("_companion_prepared", prep)
    ev.set_extra("_companion_hook_owner", hooks)
    ev.set_extra("_companion_evidence_part", (hooks, prep, part))
    ev.set_extra("_companion_evidence_data", evidence)
    ev.set_extra("_companion_dossier_injection_sources", (hooks, prep, (dossier_ref_v1,)))
    ev.set_extra("_companion_injection_sources", (hooks, prep, (dossier_ref_v1, required_ref)))

    # 1. Stale optional dossier ref is refreshed in-place to v2 and replacements updated.
    refreshed = await hooks.refresh_stale_injected_context(ev)
    assert refreshed is True
    assert "fresh dossier v2" in part.text
    assert ev.get_extra("_companion_dossier_injection_sources")[2] == (dossier_ref_v2,)
    assert dossier_ref_v2 in ev.get_extra("_companion_injection_sources")[2]
    assert dossier_ref_v1 not in ev.get_extra("_companion_injection_sources")[2]
    assert ev.get_extra("_companion_evidence_replacements") is not None

    # 2. Stale non-optional (required/resume) ref fails closed (returns False).
    allowed_map[dossier_ref_v2] = True
    allowed_map[required_ref] = False
    assert await hooks.refresh_stale_injected_context(ev) is False

    # 3. Consolidation schedule defers domains with an active live runner.
    sched = object.__new__(HostConsolidationSchedule)
    sched.context = ctx
    active_runner = SimpleNamespace(
        run_context=SimpleNamespace(context=SimpleNamespace(event=ev))
    )
    monkeypatch.setattr(follow_up, "_ACTIVE_AGENT_RUNNERS", {"u1": active_runner})
    assert sched._domain_has_active_runner(domain) is True
    assert sched._domain_has_active_runner("other-domain") is False
    monkeypatch.setattr(follow_up, "_ACTIVE_AGENT_RUNNERS", {})
    assert sched._domain_has_active_runner(domain) is False


@pytest.mark.asyncio
async def test_wave1_desk_pinned_protection_proactive_preview_and_private_mood(tmp_path, monkeypatch):
    from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

    # 1. _trim_desk_items never evicts pinned keepsakes even when pinned > max_items.
    items = [
        {"id": f"pin-{i}", "persona_id": PERSONA, "kind": "note", "pinned": True}
        for i in range(6)
    ] + [
        {"id": f"unpin-{i}", "persona_id": PERSONA, "kind": "note", "pinned": False}
        for i in range(3)
    ]
    kept, evicted = desk_mri_api._trim_desk_items(items, max_items=4)
    assert len(kept) == 6
    assert all(it["pinned"] for it in kept)
    assert len(evicted) == 3

    # 2. _telemetry_values filters out static group-turn mood_vector defaults.
    records = [
        {"ts": 100.0, "realm_kind": "private", "mood_vector": {"warmth": 0.88, "energy": 0.77, "curiosity": 0.91}},
        {"ts": 200.0, "realm_kind": "group", "mood_vector": {"energy": 0.65, "curiosity": 0.6}},
    ]
    telemetry = SimpleNamespace(
        recent=lambda n=60: records[-n:],
        summary_stats=lambda: {"prefix_cache_hit_rate": 1.0, "avg_assembly_ms": 20.0, "total_turns": 2},
    )

    class _Harness(desk_mri_api.DeskMriApiMixin):
        def __init__(self):
            self.plugin = SimpleNamespace(
                context=SimpleNamespace(
                    companion_configuration={
                        "proactive": {"enabled": True, "owner_share_enabled": True},
                        "owner": {"user_ids": ["100000001"]},
                    },
                    companion_hooks=SimpleNamespace(active=True),
                    companion_configured_actions=None,
                ),
                services=SimpleNamespace(hooks=SimpleNamespace(active=True)),
            )

        def _desk_guard(self):
            return None

        def _life_page_guard(self):
            return None

        def _persona_id(self):
            return PERSONA

        def _quiet_hours_active(self):
            return False

    h = _Harness()
    vals = await h._telemetry_values(telemetry)
    assert vals["mood_vector"]["curiosity"] == 0.91
    assert vals["mood_vector"]["warmth"] == 0.88

    # 3. page_vitality_share_preview reads top-level proactive config.
    monkeypatch.setattr(desk_mri_api, "VitalityEventStore", lambda *_a, **_kw: SimpleNamespace(db_path=tmp_path / "v.db"))
    captured = {}

    def fake_preview(*_args, **kwargs):
        captured.update(kwargs)
        return {"ok": True, "enabled": kwargs["enabled"]}

    monkeypatch.setattr(desk_mri_api, "preview_owner_share", fake_preview)
    resp = await h.page_vitality_share_preview()
    assert json.loads(resp.body)["enabled"] is True
    assert captured["enabled"] is True
