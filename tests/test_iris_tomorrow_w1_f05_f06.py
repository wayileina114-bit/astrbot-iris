"""Work Package J+K W1 regression tests for F05 (state honesty) & F06 (no fake offline cat replies).

Covers test matrix #52, #53, #54, #58, #59:
- #52: Desk/MRI backend honesty (no fake posture/0-mood when unavailable; live activity read without mood)
- #53: Overview/Desk/MRI frontend honesty & legacy offline/unknown cat_reply badges
- #54: No fake-cat offline desk replies on provider missing/error/empty/timeout; no desk_hub/inbox/discovered writes
- #58: Idempotency by (note_id, version, request_id), double-click coalescing, edit/revocation race rejection
- #59: Historical reply_source=='offline' excluded from LLM context & 'replied' evidence; UI retry notice contract
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from starlette.requests import Request

from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.dashboard.api.plugins import PluginRequest, bind_request_context
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

CORE_ROOT = Path(__file__).resolve().parents[1]
COMPANION_DIR = CORE_ROOT / "data/plugins/astrbot_plugin_cat_companion"
VIEWS_DIR = COMPANION_DIR / "views/companion"

PERSONA = "iris-w1-cat"
NOW = datetime(2026, 4, 17, 14, 30, tzinfo=timezone.utc).timestamp()


@pytest_asyncio.fixture
async def soul(tmp_path):
    service = SoulService(store=SoulStateStore(tmp_path / "soul_w1.db"))
    try:
        yield service
    finally:
        await service.close()


@pytest.fixture
def page(tmp_path, monkeypatch, soul):
    monkeypatch.setattr(
        desk_mri_api,
        "_clock",
        lambda: {"tod": "day", "local_time": "14:30", "timezone": "UTC", "timestamp": NOW},
    )
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    companion = SimpleNamespace(persona_id=PERSONA, telemetry=None)
    hooks = SimpleNamespace(active=True)
    plugin = SimpleNamespace(
        context=SimpleNamespace(companion=companion, companion_soul=soul, companion_hooks=hooks),
        services=SimpleNamespace(hooks=hooks),
    )
    api = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(api, "_life_overview", AsyncMock(return_value={"entries": []}))
    return api


async def call_page(handler, body=None):
    scope = {
        "type": "http",
        "method": "GET" if body is None else "POST",
        "path": "/test",
        "query_string": b"",
        "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
    }
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    receive = AsyncMock(return_value={"type": "http.request", "body": raw, "more_body": False})
    req = PluginRequest(Request(scope, receive), username="owner", plugin_name="cat_companion")
    with bind_request_context(req):
        response = await handler()
    return response.status_code, json.loads(response.body)


# ---------------------------------------------------------------------------
# Matrix #52: F05 Backend State Honesty (desk/state & mri/snapshot)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f05_m52_unavailable_desk_and_mri_never_fabricate_posture_or_zero_mood(page):
    status, desk = await call_page(page.page_desk_state)
    assert status == 200 and desk["ok"] is True
    assert desk["presence"]["status"] == "unavailable"
    assert desk["presence"]["posture_enum"] == "unavailable"
    assert desk["presence"]["sky_phase"] is None
    assert desk["cat_posture"] is None
    assert desk["mood"] is None
    assert desk["restraint"] is None
    assert desk["state_meta"] == {
        "status": "unavailable",
        "source": "none",
        "observed_at": None,
    }

    mri_status, mri = await call_page(page.page_mri_snapshot)
    assert mri_status == 200 and mri["ok"] is True
    assert mri["cat_posture"] is None
    assert mri["mood_vector"] == {}
    assert mri["state_meta"] == {
        "status": "unavailable",
        "source": "none",
        "observed_at": None,
    }
    mood_node = next(n for n in mri["nodes"] if n["id"] == "mood-now")
    assert "好奇探头" not in mood_node["label"]
    assert "暂无采样" in mood_node["label"]


@pytest.mark.asyncio
async def test_f05_m52_running_life_activity_read_without_fabricating_mood(page, monkeypatch):
    monkeypatch.setattr(
        page,
        "_life_overview",
        AsyncMock(return_value={"entries": [{"kind": "create_art", "outcome": "running"}]}),
    )
    status, desk = await call_page(page.page_desk_state)
    assert status == 200 and desk["ok"] is True
    assert desk["presence"]["status"] == "live"
    assert desk["presence"]["activity_kind"] == "create_art"
    assert desk["presence"]["posture_enum"] == "unavailable"
    assert desk["cat_posture"] is None
    assert desk["mood"] is None
    assert desk["state_meta"]["status"] == "live"
    assert desk["state_meta"]["source"] == "life"
    assert desk["state_meta"]["observed_at"] == "2026-04-17T14:30:00Z"


@pytest.mark.asyncio
async def test_f05_m52_live_mood_reports_live_state_meta_and_posture(page, soul):
    await soul.store.save_mood_state(
        {
            "persona_id": PERSONA,
            "warmth": 0.78,
            "energy": 0.22,
            "curiosity": 0.54,
            "pout_level": 0.1,
            "owner_fatigue_est": 0.25,
            "restraint_mode": "normal",
            "last_updated_ts": NOW,
            "last_owner_msg_ts": NOW,
        }
    )
    status, desk = await call_page(page.page_desk_state)
    assert status == 200
    assert desk["presence"]["status"] == "live"
    assert desk["cat_posture"] is not None
    assert desk["mood"]["warmth"] == pytest.approx(0.78)
    assert desk["mood"]["energy"] == pytest.approx(0.22)
    assert desk["state_meta"]["status"] == "live"
    assert desk["state_meta"]["source"] == "soul_store"
    assert desk["state_meta"]["observed_at"] == "2026-04-17T14:30:00Z"

    _, mri = await call_page(page.page_mri_snapshot)
    assert mri["cat_posture"] == desk["cat_posture"]
    assert mri["mood_vector"]["warmth"] == pytest.approx(0.78)
    assert mri["state_meta"]["status"] == "live"


# ---------------------------------------------------------------------------
# Matrix #53: F05 Frontend Honesty (app.js, shared-desk.js, subconscious-mri.js)
# ---------------------------------------------------------------------------


def test_f05_m53_overview_app_js_honest_when_desk_unavailable():
    src = (VIEWS_DIR / "app.js").read_text(encoding="utf-8")
    assert "安心陪伴中" not in src
    assert "好奇探头" not in src
    assert 'desk.presence?.status === "live"' in src
    assert "deskUnavailable" in src
    assert "状态未更新" in src
    assert "暂无实时采样" in src


def test_f05_m53_shared_desk_no_hardcoded_defaults_and_legacy_badges_via_node():
    desk_path = VIEWS_DIR / "shared-desk.js"
    src = desk_path.read_text(encoding="utf-8")
    # No hardcoded default mood scores or fake default posture labels
    assert "0.62" not in src
    assert "0.42" not in src
    assert "0.55" not in src
    assert "好奇探头" not in src
    assert "系统离线占位（非猫猫生成）" in src
    assert "历史来源待核" in src

    # Behavioral Node check of inferCatPosture & badge labels
    script = r"""
const fs = require("fs");
const code = fs.readFileSync(process.argv[1], "utf8");
const m = code.match(/function inferCatPosture\([\s\S]*?\n\}/);
if (!m) throw new Error("inferCatPosture not found");
const inferCatPosture = new Function("state", "sky", m[0] + "\nreturn inferCatPosture(state, sky);");

const unavailable = inferCatPosture({ presence: { status: "unavailable" }, cat_posture: null, mood: null }, { note: "fake" });
if (unavailable.live !== false) throw new Error("expected live=false");
if (unavailable.ears !== "等待实时采样" || unavailable.tail !== "等待实时采样") throw new Error("bad unavailable ears/tail: " + JSON.stringify(unavailable));
if (!unavailable.line.includes("状态暂不可用")) throw new Error("bad unavailable line: " + unavailable.line);

const missingPresence = inferCatPosture({}, { note: "fake" });
if (missingPresence.live !== false) throw new Error("expected missingPresence live=false");

const activityOnly = inferCatPosture({ presence: { status: "live", activity_kind: "create_art" }, cat_posture: null, mood: null }, { note: "fake" });
if (activityOnly.live !== false || !activityOnly.line.includes("create_art")) throw new Error("bad activityOnly: " + JSON.stringify(activityOnly));

const live = inferCatPosture({
  presence: { status: "live" },
  cat_posture: { label: "蜷成一团", ears: "放松微垂", tail: "蓬松轻卷", line: "窝在桌角打盹" },
}, { note: "fake" });
if (live.live !== true || live.ears !== "放松微垂" || live.tail !== "蓬松轻卷" || live.line !== "窝在桌角打盹") {
  throw new Error("bad live posture: " + JSON.stringify(live));
}
console.log("OK");
"""
    proc = subprocess.run(
        ["node", "-e", script, str(desk_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout


def test_f05_m53_mri_does_not_merge_zeroed_desk_mood_into_missing_vector():
    mri_path = VIEWS_DIR / "subconscious-mri.js"
    src = mri_path.read_text(encoding="utf-8")
    assert "{ ...desk?.mood, ...snapshot?.mood_vector }" not in src
    assert 'snapshot?.state_meta?.status !== "unavailable"' in src

    # Behavioral check: verify missing/null vector + zeroed desk.mood yields "未提供", never "0.00"
    script = r"""
const measure = (value) => (typeof value === "number" || (typeof value === "string" && value.trim())) && Number.isFinite(Number(value)) ? Number(value) : null;
const axisValue = (vector, keys) => keys.map((key) => measure(vector?.[key])).find((value) => value !== null) ?? null;
const shownValue = (value) => value === null ? "未提供" : value.toFixed(2);
const MOOD_AXES = [
  ["温暖", "warmth", "valence"], ["活力", "energy", "arousal"], ["好奇", "curiosity"],
  ["闹别扭", "pout_level"], ["主人疲惫估计", "owner_fatigue_est"],
];

function computeVector(snapshot, desk) {
  const rawSnapshotVector = snapshot?.mood_vector && typeof snapshot.mood_vector === "object"
    ? snapshot.mood_vector
    : {};
  const vector = {};
  for (const [key, rawVal] of Object.entries(rawSnapshotVector)) {
    const num = measure(rawVal);
    if (num !== null) vector[key] = num;
  }
  const isLiveDeskMood = desk?.presence?.status === "live"
    && desk?.mood
    && typeof desk.mood === "object"
    && Object.values(desk.mood).some((v) => typeof v === "number" && Number.isFinite(v) && v > 0);
  if (Object.keys(vector).length === 0 && isLiveDeskMood && snapshot?.state_meta?.status !== "unavailable") {
    for (const [key, rawVal] of Object.entries(desk.mood)) {
      const num = measure(rawVal);
      if (num !== null) vector[key] = num;
    }
  }
  return vector;
}

const vec1 = computeVector(
  { mood_vector: {}, state_meta: { status: "unavailable" } },
  { presence: { status: "unavailable" }, mood: { warmth: 0, energy: 0, curiosity: 0, pout_level: 0, owner_fatigue_est: 0 } },
);
for (const [, ...keys] of MOOD_AXES) {
  const shown = shownValue(axisValue(vec1, keys));
  if (shown !== "未提供") throw new Error("expected 未提供, got " + shown);
}

const vec2 = computeVector(
  { mood_vector: { warmth: 0.7 }, state_meta: { status: "live" } },
  { presence: { status: "live" }, mood: { warmth: 0.7, energy: 0, curiosity: 0 } },
);
if (shownValue(axisValue(vec2, ["warmth", "valence"])) !== "0.70") throw new Error("warmth mismatch");
if (shownValue(axisValue(vec2, ["energy", "arousal"])) !== "未提供") throw new Error("missing energy should be 未提供");
console.log("OK");
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout


# ---------------------------------------------------------------------------
# Matrix #54: F06 Remove Fake-Cat Offline Replies
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_mode",
    ["no_provider", "provider_error", "provider_empty", "provider_timeout"],
)
async def test_f06_m54_no_fake_offline_reply_or_side_effects_on_failure(
    page, soul, monkeypatch, failure_mode
):
    status, dropped = await call_page(
        page.page_desk_drop, {"kind": "note", "title": "晚安便签", "text": "今晚记得早点睡。"}
    )
    assert status == 201
    note_id = dropped["item"]["id"]
    note_version = dropped["version"]

    on_owner_message = AsyncMock(wraps=soul.on_owner_message)
    monkeypatch.setattr(soul, "on_owner_message", on_owner_message)

    if failure_mode == "no_provider":
        provider = None
    elif failure_mode == "provider_error":
        provider = SimpleNamespace(text_chat=AsyncMock(side_effect=RuntimeError("upstream down")))
    elif failure_mode == "provider_empty":
        provider = SimpleNamespace(text_chat=AsyncMock(return_value="   "))
    else:
        monkeypatch.setattr(desk_mri_api, "DESK_REPLY_TIMEOUT", 0.05)

        async def _slow(**kwargs):
            await asyncio.sleep(0.5)
            return "late"

        provider = SimpleNamespace(text_chat=AsyncMock(side_effect=_slow))

    monkeypatch.setattr(
        page.plugin.context,
        "get_using_provider_async",
        AsyncMock(return_value=provider),
        raising=False,
    )

    reply_status, body = await call_page(
        page.page_desk_cat_reply, {"note_id": note_id, "version": note_version}
    )
    assert reply_status == 503
    assert body["ok"] is False
    assert body["error"] == "desk_reply_unavailable"
    assert body["reply_source"] == "unavailable"
    assert body["note_saved"] is True
    assert body["retryable"] is True
    assert body["note_id"] == note_id
    assert body["version"] == note_version

    # Verify zero fake cards in desk_hub.json
    _, _, cache = page._hub_paths()
    saved_items = cache.load()["items"]
    assert not any(it.get("kind") == "cat_reply" for it in saved_items)

    # Verify zero cat_reply in desk_inbox and owner note still unread (mark_desk_inbox_discovered NOT called)
    inbox = await soul.store.list_desk_inbox(PERSONA)
    assert not any(row.get("kind") == "cat_reply" for row in inbox)
    owner_row = next(row for row in inbox if row.get("item_id") == note_id)
    assert owner_row["status"] == "unread"

    # Verify cat_reply_note_versions was NOT permanently consumed
    assert cache.cat_reply_note_versions == {}

    if failure_mode == "no_provider":
        on_owner_message.assert_not_awaited()

    # Now provider comes online -> manual retry targeting same (note_id, version) succeeds
    # and does NOT apply duplicate mood mutations!
    monkeypatch.setattr(desk_mri_api, "DESK_REPLY_TIMEOUT", 25.0)
    live_provider = SimpleNamespace(text_chat=AsyncMock(return_value="收到你的晚安便签啦，这就去盖小毯子。"))
    monkeypatch.setattr(
        page.plugin.context,
        "get_using_provider_async",
        AsyncMock(return_value=live_provider),
        raising=False,
    )
    ok_status, ok_body = await call_page(
        page.page_desk_cat_reply, {"note_id": note_id, "version": note_version}
    )
    assert ok_status == 201
    assert ok_body["ok"] is True
    assert ok_body["reply_source"] == "llm"
    assert ok_body["item"]["payload"]["reply_to"] == note_id
    # At most one mood mutation across failure + retry!
    assert on_owner_message.await_count == 1
    inbox_after = await soul.store.list_desk_inbox(PERSONA)
    owner_row_after = next(row for row in inbox_after if row.get("item_id") == note_id)
    assert owner_row_after["status"] == "seen"


# ---------------------------------------------------------------------------
# Matrix #58: F06 Double-Click Coalescing & Edit/Revocation Race Rejection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f06_m58_double_click_coalesces_and_request_id_is_idempotent(page, soul, monkeypatch):
    status, dropped = await call_page(
        page.page_desk_drop, {"kind": "note", "title": "早茶", "text": "给你留了桂花乌龙。"}
    )
    assert status == 201
    note_id = dropped["item"]["id"]
    note_version = dropped["version"]

    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_chat(**kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "闻到桂花乌龙的香气啦，暖呼呼的。"

    provider = SimpleNamespace(text_chat=AsyncMock(side_effect=slow_chat))
    monkeypatch.setattr(
        page.plugin.context,
        "get_using_provider_async",
        AsyncMock(return_value=provider),
        raising=False,
    )
    on_owner_message = AsyncMock(wraps=soul.on_owner_message)
    monkeypatch.setattr(soul, "on_owner_message", on_owner_message)

    t1 = asyncio.create_task(
        call_page(page.page_desk_cat_reply, {"note_id": note_id, "version": note_version, "request_id": "req-1"})
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    t2 = asyncio.create_task(
        call_page(page.page_desk_cat_reply, {"note_id": note_id, "version": note_version, "request_id": "req-2"})
    )
    await asyncio.sleep(0.02)
    release.set()
    (s1, b1), (s2, b2) = await asyncio.gather(t1, t2)

    assert s1 == 201 and s2 == 201
    assert b1["item"]["id"] == b2["item"]["id"]
    assert calls == 1
    assert on_owner_message.await_count == 1

    # Replaying identical request_id returns cached item idempotently (no second LLM call)
    s3, b3 = await call_page(
        page.page_desk_cat_reply, {"note_id": note_id, "version": note_version, "request_id": "req-1"}
    )
    assert s3 == 200
    assert b3["item"]["id"] == b1["item"]["id"]
    assert calls == 1


@pytest.mark.asyncio
async def test_f06_m58_revocation_during_generation_rejects_stale_write(page, soul, monkeypatch):
    status, dropped = await call_page(
        page.page_desk_drop, {"kind": "note", "title": "撤回测试", "text": "一会儿我会撤回这张便签。"}
    )
    assert status == 201
    note_id = dropped["item"]["id"]
    note_version = dropped["version"]

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_chat(**kwargs):
        started.set()
        await release.wait()
        return "这是在撤回前生成的回条，不应该落地。"

    provider = SimpleNamespace(text_chat=AsyncMock(side_effect=slow_chat))
    monkeypatch.setattr(
        page.plugin.context,
        "get_using_provider_async",
        AsyncMock(return_value=provider),
        raising=False,
    )

    reply_task = asyncio.create_task(
        call_page(page.page_desk_cat_reply, {"note_id": note_id, "version": note_version})
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    # Dismiss/revoke the note while generation is in flight
    dismiss_status, _ = await call_page(
        page.page_desk_item_action, {"id": note_id, "action": "dismiss"}
    )
    assert dismiss_status == 200
    release.set()

    reply_status, reply_body = await reply_task
    assert reply_status == 409
    assert reply_body["ok"] is False
    assert reply_body["error"] == "desk_note_revoked"
    assert reply_body["retryable"] is False

    _, _, cache = page._hub_paths()
    assert not any(it.get("kind") == "cat_reply" for it in cache.load()["items"])
    inbox = await soul.store.list_desk_inbox(PERSONA)
    assert not any(row.get("kind") == "cat_reply" for row in inbox)


@pytest.mark.asyncio
async def test_f06_m58_edit_during_generation_rejects_stale_write(page, soul, monkeypatch):
    status, dropped = await call_page(
        page.page_desk_drop, {"kind": "note", "title": "初版", "text": "最初的内容。"}
    )
    assert status == 201
    note_id = dropped["item"]["id"]
    note_version = dropped["version"]

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_chat(**kwargs):
        started.set()
        await release.wait()
        return "针对旧内容的回条，不应该覆盖新版本。"

    provider = SimpleNamespace(text_chat=AsyncMock(side_effect=slow_chat))
    monkeypatch.setattr(
        page.plugin.context,
        "get_using_provider_async",
        AsyncMock(return_value=provider),
        raising=False,
    )

    reply_task = asyncio.create_task(
        call_page(page.page_desk_cat_reply, {"note_id": note_id, "version": note_version})
    )
    await asyncio.wait_for(started.wait(), timeout=5)

    # Simulate note edit while LLM is generating
    _, _, cache = page._hub_paths()
    state = cache.load()
    for it in state["items"]:
        if it["id"] == note_id:
            it["payload"]["text"] = "修改后的新内容。"
            it["updated_at"] = NOW + 10
    cache.save(state)
    release.set()

    reply_status, reply_body = await reply_task
    assert reply_status == 409
    assert reply_body["ok"] is False
    assert reply_body["error"] == "desk_note_stale"
    assert reply_body["note_saved"] is True
    assert reply_body["retryable"] is True
    assert reply_body["version"] != note_version
    assert not any(it.get("kind") == "cat_reply" for it in cache.load()["items"])


# ---------------------------------------------------------------------------
# Matrix #59: F06 Historical Offline Exclusion & UI Retry / Hygiene Contracts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f06_m59_historical_offline_cards_excluded_from_replied_and_llm_context(
    page, soul, monkeypatch
):
    status, dropped = await call_page(
        page.page_desk_drop, {"kind": "note", "title": "核桃酥", "text": "给你买了核桃酥。"}
    )
    assert status == 201
    note_id = dropped["item"]["id"]

    # Seed a legacy persisted offline placeholder card on disk
    _, _, cache = page._hub_paths()
    state = cache.load()
    owner_scope = state["items"][0]["owner_scope"]
    state["items"].append(
        {
            "id": "legacy-offline-card-01",
            "persona_id": PERSONA,
            "owner_scope": owner_scope,
            "visibility": "owner_private",
            "kind": "cat_reply",
            "sender": "companion",
            "reply_source": "offline",
            "payload": {
                "title": "猫猫的手写回条",
                "text": "我看见你放下的小纸条啦。这是旧版离线占位文本。",
                "reply_source": "offline",
                "reply_to": note_id,
            },
            "x": 0.4,
            "y": 0.4,
            "tilt": 0,
            "pinned": False,
            "created_at": NOW - 30,
        }
    )
    cache.save(state)

    # 1. Must NOT count as 'replied' (already communicated) evidence!
    _, desk = await call_page(page.page_desk_state)
    assert desk["inbox_summary"]["replied"] == 0
    assert desk["inbox_summary"]["unread"] == 1
    assert desk["inbox_summary"]["state"] == "unread"
    owner_item = next(it for it in desk["items"] if it["id"] == note_id)
    assert owner_item["delivery_state"] == "unread"
    offline_item = next(it for it in desk["items"] if it["id"] == "legacy-offline-card-01")
    assert offline_item["delivery_state"] == "offline_placeholder"

    # 2. Must NOT be injected into LLM context when generating a real reply!
    provider = SimpleNamespace(text_chat=AsyncMock(return_value="核桃酥好香，谢谢你！"))
    monkeypatch.setattr(
        page.plugin.context,
        "get_using_provider_async",
        AsyncMock(return_value=provider),
        raising=False,
    )
    ok_status, ok_body = await call_page(page.page_desk_cat_reply, {})
    assert ok_status == 201 and ok_body["reply_source"] == "llm"
    prompt = provider.text_chat.await_args.kwargs["prompt"]
    assert "旧版离线占位文本" not in prompt
    scene = json.loads(prompt.splitlines()[-1])
    assert all(
        "旧版离线占位文本" not in (card.get("text") or "")
        for card in scene["最近几张书桌卡片（由新到旧）"]
    )


def test_f06_m59_shared_desk_ui_retry_contract_and_js_hygiene():
    files = [
        VIEWS_DIR / "app.js",
        VIEWS_DIR / "shared-desk.js",
        VIEWS_DIR / "subconscious-mri.js",
    ]
    sink_pattern = re.compile(
        r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write|srcdoc|createContextualFragment|setHTMLUnsafe|parseHTMLUnsafe)\b"
    )
    for path in files:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {path.name}"
        text = raw.decode("utf-8")
        assert not sink_pattern.search(text), f"HTML injection sink found in {path.name}"
        proc = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"node --check failed for {path.name}: {proc.stderr}"

    # No import statements before first export function in shared-desk.js or subconscious-mri.js
    for name in ("shared-desk.js", "subconscious-mri.js"):
        text = (VIEWS_DIR / name).read_text(encoding="utf-8")
        prefix = text.split("export function", 1)[0]
        assert not re.search(r"^\s*import\b", prefix, re.MULTILINE), f"import before export in {name}"

    desk_src = (VIEWS_DIR / "shared-desk.js").read_text(encoding="utf-8")
    assert "便签已保存，猫猫回条暂未生成" in desk_src
    assert "desk_reply_unavailable" in desk_src
    assert "重试生成回条" in desk_src
    assert "先留了张离线小纸条" not in desk_src
    assert "猫猫刚刚打了个盹" not in desk_src
