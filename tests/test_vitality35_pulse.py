"""Privacy and read-only contracts for the Living Vitality pulse."""

import json
import os
import re
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from starlette.requests import Request

from astrbot.core.companion.soul.mood_physics import MoodVector
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.dashboard.api.plugins import _call_plugin_extension
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi

ROUTE = "/astrbot_plugin_cat_companion/page/vitality/pulse"
PERSONA = "pulse-cat"
OTHER_PERSONA = "other-pulse-cat"
OWNER = "12345"
OTHER_OWNER = "54321"
NOW = datetime(2030, 1, 14, 18, 58, 37, tzinfo=UTC).timestamp()
DAY_START = datetime(2030, 1, 14, 16, tzinfo=UTC).timestamp()
OWNER_SCOPE = '["aiocqhttp","pulse-adapter","99999","FriendMessage","12345"]'
CANARIES = (
    "PRIVATE_NOTE_TITLE",
    "PRIVATE_NOTE_TEXT",
    "PRIVATE_DREAM_TITLE",
    "PRIVATE_DREAM_NARRATIVE",
    "PRIVATE_FACT_LABEL",
    "PRIVATE_IMPULSE_LABEL",
    "PRIVATE_MEME_ID",
)


@pytest.fixture
def pulse(tmp_path, monkeypatch):
    monkeypatch.setattr(desk_mri_api, "time", SimpleNamespace(time=lambda: NOW))
    store = SoulStateStore(tmp_path / "soul.sqlite3")
    hooks = SimpleNamespace(active=True)
    memes = Mock()
    memes.recent_window_stats.side_effect = {
        OWNER_SCOPE: {"count": 3, "distinct": 2, "id": CANARIES[6]},
        OWNER_SCOPE.replace(OWNER, OTHER_OWNER): {"count": 7, "distinct": 6},
    }.get
    platform = SimpleNamespace(meta=lambda: SimpleNamespace(id="pulse-adapter"))
    resolve_account = AsyncMock(return_value=(platform, "99999"))
    routes = []
    context = SimpleNamespace(
        companion=SimpleNamespace(persona_id=PERSONA, soul_store=store),
        companion_configuration={"identity": {"owner_ids": [OWNER]}},
        companion_configured_actions=SimpleNamespace(resolve_account=resolve_account),
        companion_hooks=hooks,
        companion_memes=memes,
        registered_web_apis=routes,
        register_web_api=lambda *api: routes.append(api),
    )
    plugin = SimpleNamespace(context=context, services=SimpleNamespace(hooks=hooks))
    plugin.page_api = CompanionPageApi(plugin)
    plugin.page_api.register_routes()
    (route,) = [route for route in routes if route[0] == ROUTE]
    assert route[2] == ["GET"]
    app = SimpleNamespace(state=SimpleNamespace(
        core_lifecycle=SimpleNamespace(star_context=context),
    ))

    async def get(*, username="dashboard-operator", params=None):
        request = Request({
            "type": "http",
            "method": "GET",
            "path": ROUTE,
            "query_string": urlencode(params or {}).encode("ascii"),
            "headers": [],
            "app": app,
        })
        return await _call_plugin_extension(ROUTE.lstrip("/"), request, username)

    try:
        yield SimpleNamespace(
            get=get, hooks=hooks, context=context, store=store, memes=memes,
            resolve_account=resolve_account,
        )
    finally:
        store.close()


@pytest_asyncio.fixture
async def seeded_pulse(pulse):
    events = VitalityEventStore(pulse.store.db_path)
    for index in range(14):
        events.record_fact(LifeFact(
            f"fact-{index}", PERSONA, DAY_START + (index * 10 + 14) * 60 + 59,
            "desk_note" if index % 2 == 0 else "dream_saved", f"ref-{index}",
            f"便签 {CANARIES[4]}",
        ))
    for event_id, persona, timestamp in (
        ("yesterday", PERSONA, DAY_START - 1),
        ("tomorrow", PERSONA, DAY_START + 86400),
        ("other-persona", OTHER_PERSONA, NOW),
    ):
        events.record_fact(LifeFact(
            event_id, persona, timestamp, "music_played", event_id, "音乐",
        ))
    for index, (warmth, energy, curiosity, pout) in enumerate((
        (0.5, 0.5, 0.5, 0.0),
        (0.5, 0.5, 0.5, 0.0),
        (0.5, 0.2, 0.5, 0.0),
        (0.5, 0.5, 0.5, 0.4),
        (0.5, 0.5, 0.7, 0.0),
        (0.5, 0.7, 0.7, 0.0),
        (0.8, 0.5, 0.5, 0.0),
    )):
        vector = MoodVector(
            warmth=warmth, energy=energy, curiosity=curiosity, pout_level=pout,
            last_updated_ts=DAY_START + (index * 15 + 14) * 60 + 59,
        )
        await pulse.store.save_mood_state({"persona_id": PERSONA, **vector.to_dict()})
    await pulse.store.save_mood_state({
        "persona_id": OTHER_PERSONA, **MoodVector(last_updated_ts=NOW).to_dict(),
    })
    await pulse.store.add_desk_inbox(
        "private-note", PERSONA, sender_role="owner", kind="note", now=NOW,
        content={"title": CANARIES[0], "text": CANARIES[1]},
    )

    def seed_private_rows(conn):
        with conn:
            conn.execute(
                """INSERT INTO dream_cards
                   (dream_id, persona_id, day_key, title, narrative, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                ("private-dream", PERSONA, "2030-01-15", *CANARIES[2:4], NOW, NOW + 3600),
            )
            conn.executemany(
                """INSERT INTO vitality_impulses
                   (impulse_id, persona_id, kind, safe_label, created_at, state,
                    lease_token, delivered_at)
                   VALUES (?, ?, 'desk_note', ?, ?, ?, '', ?)""",
                [
                    ("pending", PERSONA, CANARIES[5], NOW, "pending", None),
                    ("delivered", PERSONA, CANARIES[5], DAY_START - 60, "delivered", DAY_START),
                    ("old", PERSONA, CANARIES[5], DAY_START - 60, "delivered", DAY_START - 1),
                    ("other", OTHER_PERSONA, CANARIES[5], NOW, "pending", None),
                ],
            )

    await pulse.store.run(seed_private_rows)
    return pulse


@pytest.mark.asyncio
async def test_pulse_exact_schema_caps_bucketing_and_privacy(seeded_pulse):
    with closing(seeded_pulse.store.readonly_connection()) as conn:
        stored = "\n".join(conn.iterdump())
        assert all(canary in stored for canary in CANARIES[:-1])

    response = await seeded_pulse.get()

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["Content-Type"] == "application/json"
    payload = json.loads(response.body)
    assert type(payload["v"]) is int
    assert payload == {
        "v": 1,
        "as_of_utc": "2030-01-14T18:58:37Z",
        "local_date": "2030-01-15",
        "timezone": "Asia/Shanghai",
        "facts": [
            {"kind": kind, "bucket_min": bucket}
            for kind, bucket in zip(
                ["desk_note", "dream_saved"] * 6,
                [30, 30, 45, 60, 60, 75, 90, 90, 105, 120, 120, 135],
                strict=True,
            )
        ],
        "mood": [
            {"bucket_min": 30, "tone": "tired"},
            {"bucket_min": 45, "tone": "pout"},
            {"bucket_min": 60, "tone": "curious"},
            {"bucket_min": 75, "tone": "playful"},
            {"bucket_min": 90, "tone": "warm"},
        ],
        "impulse": {"pending": 1, "accepted_today": 1},
        "memes_recent_window": {"count": 3, "distinct": 2},
    }
    assert all(canary.encode("ascii") not in response.body for canary in CANARIES)
    seeded_pulse.memes.recent_window_stats.assert_called_once_with(OWNER_SCOPE, NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("username", "active", "status", "state"),
    [("", True, 401, "unauthenticated"), ("dashboard-operator", False, 409, "unavailable")],
    ids=["anonymous", "inactive-owner-hooks"],
)
async def test_pulse_guard_rejects_before_store_reads(
    pulse, monkeypatch, username, active, status, state
):
    pulse.hooks.active = active
    read_soul = Mock()
    monkeypatch.setattr(desk_mri_api, "_pulse_soul", read_soul)
    response = await pulse.get(username=username, params={"owner_id": OWNER, "username": "owner"})

    assert response.status_code == status
    assert response.headers["Cache-Control"] == "private, no-store"
    assert json.loads(response.body) == {"state": state}
    read_soul.assert_not_called()
    pulse.resolve_account.assert_not_awaited()
    pulse.memes.recent_window_stats.assert_not_called()


@pytest.mark.asyncio
async def test_pulse_query_cannot_override_runtime_owner_or_persona(seeded_pulse):
    baseline = await seeded_pulse.get()
    seeded_pulse.memes.recent_window_stats.reset_mock()
    response = await seeded_pulse.get(params={
        "owner": OTHER_OWNER, "owner_id": OTHER_OWNER,
        "persona": OTHER_PERSONA, "persona_id": OTHER_PERSONA,
        "scope": OWNER_SCOPE.replace(OWNER, OTHER_OWNER),
    })

    assert response.status_code == 200
    assert response.body == baseline.body
    seeded_pulse.memes.recent_window_stats.assert_called_once_with(OWNER_SCOPE, NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["mood-table", "meme-store", "missing-db"])
async def test_pulse_fails_soft_when_a_substore_is_unavailable(seeded_pulse, tmp_path, failure):
    baseline = json.loads((await seeded_pulse.get()).body)
    missing_db = tmp_path / "missing" / "soul.sqlite3"
    if failure == "mood-table":
        await seeded_pulse.store.run(lambda conn: conn.execute("DROP TABLE mood_history"))
        baseline["mood"] = []
    elif failure == "meme-store":
        seeded_pulse.memes.recent_window_stats.side_effect = RuntimeError("offline")
        baseline["memes_recent_window"] = None
    else:
        seeded_pulse.context.companion.soul_store = SimpleNamespace(db_path=missing_db)
        baseline.update(facts=[], mood=[], impulse={"pending": 0, "accepted_today": None})

    response = await seeded_pulse.get()

    assert response.status_code == 200
    assert json.loads(response.body) == baseline
    assert not missing_db.parent.exists()


@pytest.mark.asyncio
async def test_pulse_uses_readonly_sqlite_and_makes_zero_db_writes(seeded_pulse, monkeypatch):
    store = seeded_pulse.store
    with closing(store.readonly_connection()) as observer:
        before = list(observer.iterdump())
        (version,) = observer.execute("PRAGMA data_version").fetchone()
        connect = Mock(wraps=desk_mri_api.sqlite3.connect)
        monkeypatch.setattr(desk_mri_api.sqlite3, "connect", connect)

        response = await seeded_pulse.get()

        assert response.status_code == 200
        connect.assert_called_once_with(store.db_path.resolve().as_uri() + "?mode=ro", uri=True)
        assert tuple(observer.execute("PRAGMA data_version").fetchone()) == (version,)
        assert list(observer.iterdump()) == before


def test_subconscious_mri_has_no_html_sinks_and_passes_node_check():
    core = Path(__file__).resolve().parents[1]
    stage_env = os.environ.get("COMPANION_UI_STAGE_DIR", "").strip()
    assets = (
        (core / stage_env / "companion/assets").resolve()
        if stage_env
        else core / "data/plugins/astrbot_plugin_cat_companion/views/companion/assets"
    )
    chunks = list(assets.glob("MriView-*.js"))
    assert chunks
    for script in chunks:
        assert not re.search(
            r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|setHTMLUnsafe|parseHTMLUnsafe",
            script.read_text(encoding="utf-8"),
        )
        result = subprocess.run(
            ["node", "--check", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
