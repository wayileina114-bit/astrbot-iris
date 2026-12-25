"""Regression tests for verified Wave A backend audit fixes."""

from __future__ import annotations

import asyncio
import datetime
import io
import json
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest
from aiocqhttp.exceptions import ActionFailed

from astrbot.core.backup.constants import OPTIONAL_DATA_FILES, get_backup_directories
from astrbot.core.backup.exporter import AstrBotExporter
from astrbot.core.companion.answer_card.renderer import _unwrap_lecture_blocks
from astrbot.core.companion.consolidation_schedule import HostConsolidationSchedule
from astrbot.core.companion.poke_timer import HostPokeTimer
from astrbot.core.companion.telemetry import MindTelemetryObserver
from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
from astrbot.core.db.vec_db.faiss_impl.document_storage import DocumentStorage
from astrbot.core.drawing_characters import align_nai_character_tags
from astrbot.core.drawing_nai import translate_nai_tags
from astrbot.core.external_parser.hls import _uri as hls_uri
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.pipeline.stage import Stage
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.source_images import _ensure_public_http_target
from astrbot.dashboard.api.auth import require_dashboard_user, require_scope
from astrbot.dashboard.plugin_page_auth import PLUGIN_PAGE_TOKEN_TYPE
from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.services.backup_service import BackupService, BackupServiceError
from astrbot.dashboard.services.live_chat_service import (
    LiveChatAuthError,
    LiveChatService,
)

JWT_SECRET = "test-wave-a-jwt-secret-key-32-bytes"


def _make_jwt(payload: dict) -> str:
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def _asset_jwt() -> str:
    return _make_jwt(
        {
            "username": "admin",
            "token_type": PLUGIN_PAGE_TOKEN_TYPE,
            "exp": datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(minutes=5),
        }
    )


def _dashboard_jwt(username: str = "admin") -> str:
    return _make_jwt(
        {
            "username": username,
            "exp": datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(minutes=5),
        }
    )


def _fake_request(token: str):
    return SimpleNamespace(
        state=SimpleNamespace(),
        headers={"Authorization": f"Bearer {token}"},
        cookies={},
        query_params={},
        app=SimpleNamespace(state=SimpleNamespace(jwt_secret=JWT_SECRET)),
    )


# ── 1. plugin_page_asset JWT cross-scope rejection ────────────────────────────


@pytest.mark.asyncio
async def test_require_dashboard_user_rejects_asset_token():
    with pytest.raises(ApiError) as exc_info:
        await require_dashboard_user(_fake_request(_asset_jwt()))
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_require_scope_rejects_asset_token():
    with pytest.raises(ApiError) as exc_info:
        await require_scope(_fake_request(_asset_jwt()), "chat:read")
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_require_dashboard_user_accepts_normal_jwt():
    user = await require_dashboard_user(_fake_request(_dashboard_jwt("alice")))
    assert user == "alice"


def test_backup_prepare_download_rejects_asset_and_nameless_tokens(tmp_path):
    backup_file = tmp_path / "sample.zip"
    backup_file.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    service = BackupService.__new__(BackupService)
    service.backup_dir = str(tmp_path)

    with pytest.raises(BackupServiceError):
        service.prepare_download(
            filename="sample.zip",
            token=_asset_jwt(),
            jwt_secret=JWT_SECRET,
        )

    no_user = _make_jwt(
        {
            "exp": datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(minutes=5)
        }
    )
    with pytest.raises(BackupServiceError):
        service.prepare_download(
            filename="sample.zip",
            token=no_user,
            jwt_secret=JWT_SECRET,
        )

    dl = service.prepare_download(
        filename="sample.zip",
        token=_dashboard_jwt("owner"),
        jwt_secret=JWT_SECRET,
    )
    assert dl.filename == "sample.zip"


def test_live_chat_authenticate_token_rejects_asset_and_missing_username():
    service = LiveChatService.__new__(LiveChatService)
    service.config = {"dashboard": {"jwt_secret": JWT_SECRET}}

    with pytest.raises(LiveChatAuthError):
        service.authenticate_token(_asset_jwt())

    no_user = _make_jwt(
        {
            "exp": datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(minutes=5)
        }
    )
    with pytest.raises(LiveChatAuthError):
        service.authenticate_token(no_user)

    assert service.authenticate_token(_dashboard_jwt("owner")) == "owner"


# ── 2. Tool permission Fail-Closed ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_check_tool_permission_fails_closed_on_storage_error():
    mgr = FunctionToolManager()
    ctx = SimpleNamespace(
        context=SimpleNamespace(event=SimpleNamespace(is_admin=lambda: True))
    )
    with patch(
        "astrbot.core.provider.func_tool_manager.sp.global_get",
        new=AsyncMock(side_effect=RuntimeError("db down")),
    ):
        err = await mgr._check_tool_permission("any_tool", ctx)
    assert err is not None
    assert "denied" in err.lower()


# ── 3. First-hop SSRF + DNS guard & HLS URI validation ───────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data",
        "http://localhost/admin",
        "http://[::1]/secret",
        "http://10.0.0.1/internal",
        "https://user:pass@93.184.216.34/a.png",
    ],
)
async def test_ensure_public_http_target_blocks_non_public_literals(url):
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError):
            await _ensure_public_http_target(url, client)


@pytest.mark.asyncio
async def test_ensure_public_http_target_blocks_private_dns_resolution():
    async with httpx.AsyncClient() as client:
        fake_loop = SimpleNamespace(
            getaddrinfo=AsyncMock(return_value=[(2, 1, 6, "", ("127.0.0.1", 0))])
        )
        with patch(
            "astrbot.core.source_images.asyncio.get_running_loop",
            return_value=fake_loop,
        ):
            with pytest.raises(ValueError):
                await _ensure_public_http_target(
                    "https://evil.example.com/x.png", client
                )

        fake_loop.getaddrinfo = AsyncMock(
            return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]
        )
        with patch(
            "astrbot.core.source_images.asyncio.get_running_loop",
            return_value=fake_loop,
        ):
            await _ensure_public_http_target("https://public.example.com/x.png", client)


def test_hls_uri_rejects_private_and_userinfo_hosts():
    for bad in (
        "http://127.0.0.1/seg.ts",
        "http://localhost/seg.ts",
        "http://169.254.169.254/seg.ts",
        "https://user:pass@cdn.example.com/seg.ts",
    ):
        with pytest.raises(ValueError):
            hls_uri("https://cdn.example.com/master.m3u8", bad)
    assert (
        hls_uri("https://cdn.example.com/master.m3u8", "seg.ts")
        == "https://cdn.example.com/seg.ts"
    )


# ── 4. DocumentStorage metadata filter key whitelist ─────────────────────────


@pytest.mark.asyncio
async def test_document_storage_rejects_invalid_metadata_filter_keys(tmp_path):
    storage = DocumentStorage(str(tmp_path / "doc.db"))
    await storage.initialize()
    try:
        bad_filters = {"kb_id') OR 1=1 --": "x"}
        with pytest.raises(ValueError, match="Invalid metadata filter key"):
            await storage.get_documents(bad_filters)
        with pytest.raises(ValueError, match="Invalid metadata filter key"):
            await storage.delete_documents(bad_filters)
        with pytest.raises(ValueError, match="Invalid metadata filter key"):
            await storage.count_documents(bad_filters)
        assert await storage.count_documents({"kb_id": "abc"}) == 0
    finally:
        await storage.close()


# ── 5. Backup includes companion_soul (sqlite3.backup) + attribution.json ─────


def test_backup_exports_companion_soul_wal_db_without_sidecars(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    soul_dir = data_dir / "companion_soul"
    soul_dir.mkdir(parents=True)
    db_path = soul_dir / "soul_state.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE state (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO state VALUES ('hello', 'world')")
    conn.commit()
    # Keep connection open so WAL data may reside in -wal file.
    try:
        monkeypatch.setattr(
            "astrbot.core.backup.constants.get_astrbot_data_path",
            lambda: str(data_dir),
        )
        dirs = get_backup_directories()
        assert "companion_soul" in dirs
        assert "companion/attribution.json" in OPTIONAL_DATA_FILES

        exporter = AstrBotExporter.__new__(AstrBotExporter)
        buf = io.BytesIO()
        with (
            patch(
                "astrbot.core.backup.exporter.get_backup_directories",
                return_value={"companion_soul": str(soul_dir)},
            ),
            zipfile.ZipFile(buf, "w") as zf,
        ):
            stats = exporter._export_directories(zf)
        assert stats["companion_soul"]["files"] == 1
        buf.seek(0)
        with zipfile.ZipFile(buf, "r") as zf:
            names = zf.namelist()
            assert names == ["directories/companion_soul/soul_state.db"]
            out_db = tmp_path / "restored.db"
            out_db.write_bytes(zf.read("directories/companion_soul/soul_state.db"))
        rconn = sqlite3.connect(str(out_db))
        try:
            assert rconn.execute("SELECT k, v FROM state").fetchall() == [
                ("hello", "world")
            ]
        finally:
            rconn.close()
    finally:
        conn.close()


# ── 6. consolidation_schedule 6-tuple domain matching ────────────────────────


def test_consolidation_schedule_matches_six_tuple_domain():
    domain_6 = json.dumps(
        ["aiocqhttp", "default", "100", "cat", "FRIEND_MESSAGE", "200"],
        separators=(",", ":"),
    )
    scope_5 = json.dumps(
        ["aiocqhttp", "default", "100", "FRIEND_MESSAGE", "200"],
        separators=(",", ":"),
    )
    fake_event = object()
    fake_runner = SimpleNamespace(
        run_context=SimpleNamespace(context=SimpleNamespace(event=fake_event))
    )
    ctx = SimpleNamespace(
        sources=SimpleNamespace(_scope=lambda _e: scope_5),
        companion=SimpleNamespace(domain=lambda _e: domain_6),
    )
    schedule = HostConsolidationSchedule(ctx)
    with patch(
        "astrbot.core.pipeline.process_stage.follow_up._ACTIVE_AGENT_RUNNERS",
        {"k": fake_runner},
    ):
        assert schedule._domain_has_active_runner(domain_6) is True
        assert schedule._domain_has_active_runner(scope_5) is False


# ── 7. telemetry.subscribe continues after ring wraparound ───────────────────


@pytest.mark.asyncio
async def test_telemetry_subscribe_streams_past_ring_limit(tmp_path):
    obs = MindTelemetryObserver(
        jsonl_path=str(tmp_path / "t.jsonl"),
        max_ring=3,
    )
    try:
        for i in range(4):
            obs.record_turn({"ts": 1_700_000_000.0 + i, "prompt_tokens": i + 1})
        sub = obs.subscribe()
        first_batch = [
            await asyncio.wait_for(sub.__anext__(), timeout=1.0) for _ in range(3)
        ]
        assert [r["prompt_tokens"] for r in first_batch] == [2, 3, 4]
        obs.record_turn({"ts": 1_700_000_010.0, "prompt_tokens": 5})
        nxt = await asyncio.wait_for(sub.__anext__(), timeout=1.0)
        assert nxt["prompt_tokens"] == 5
        await sub.aclose()
    finally:
        await obs.flush_and_close()


# ── 8. poke_timer preserves unknown status when transitioning from running ───


@pytest.mark.asyncio
async def test_poke_timer_does_not_delete_running_job_marked_unknown():
    job = SimpleNamespace(
        job_id="poke-timer:abc",
        status="running",
        payload={"_native_handler": "poke.timer"},
    )
    cron = SimpleNamespace(
        db=SimpleNamespace(list_cron_jobs=AsyncMock(return_value=[job])),
        register_native_handler=MagicMock(),
        update_job=AsyncMock(),
        delete_job=AsyncMock(),
        add_recurring_native_job=AsyncMock(),
    )
    timer = HostPokeTimer.__new__(HostPokeTimer)
    timer.cron = cron
    timer.grants = SimpleNamespace(register=MagicMock())
    timer._policy = lambda: {}
    timer._handler = AsyncMock()
    timer.context = SimpleNamespace(companion_configuration={})
    timer._jobs = set()
    timer._lock = asyncio.Lock()
    timer._closed = False
    await timer.initialize()
    cron.update_job.assert_awaited_once_with(
        "poke-timer:abc", enabled=False, status="unknown"
    )
    cron.delete_job.assert_not_awaited()


# ── 9. drawing_nai & drawing_characters preserve quoted text and apostrophes ─


def test_drawing_preserves_quotes_and_apostrophes():
    aligned = align_nai_character_tags('cat\'s ears, "芙芙"')
    assert "cat's ears" in aligned
    assert '"芙芙"' in aligned

    translated = translate_nai_tags('1girl, cat\'s ears, sign saying "猫猫咖啡"')
    assert "cat's ears" in translated
    assert '"猫猫咖啡"' in translated


# ── 10. answer_card nested 4-tilde fence ─────────────────────────────────────


def test_answer_card_nested_tilde_fence_does_not_close_lecture():
    text = "~~~~lecture\nBefore\n~~~~python\nprint(1)\n~~~~\nAfter\n~~~~"
    unwrapped, saw = _unwrap_lecture_blocks(text)
    assert saw is True
    assert "Before" in unwrapped
    assert "print(1)" in unwrapped
    assert "After" in unwrapped


# ── 11. desk_capsules state='running' CAS guard ──────────────────────────────


@pytest.mark.asyncio
async def test_desk_capsules_finish_unavailable_requires_running(tmp_path):
    import sys

    plugin_dir = str(
        Path(__file__).resolve().parents[1]
        / "data"
        / "plugins"
        / "astrbot_plugin_cat_companion"
    )
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    from desk_capsules import DeskCapsuleService

    store = DeskCapsuleService(tmp_path / "capsules.db")
    with store._transaction(write=True) as conn:
        conn.execute(
            """INSERT INTO desk_capsule_seal_requests
               (owner_scope, persona_id, client_request_id, fingerprint, local_week_key,
                tz_name, state, capsule_id, reason_code, created_at, updated_at)
               VALUES ('s', 'p', 'r1', 'fp1', '2026-W52', 'UTC', 'sealed', 'cap1', '', 1.0, 1.0)"""
        )
    store._finish_unavailable(("s", "p", "r1"), 2.0)
    with store._transaction(write=False) as conn:
        state = conn.execute(
            "SELECT state FROM desk_capsule_seal_requests WHERE client_request_id='r1'"
        ).fetchone()[0]
    assert state == "sealed"


# ── 12. PipelineScheduler does not double-run after yielding stage ───────────


@pytest.mark.asyncio
async def test_scheduler_no_double_execution_and_silent_gen_continues():
    calls: list[str] = []

    class YieldingStage(Stage):
        async def initialize(self, ctx):
            pass

        async def process(self, event):
            calls.append("yield_before")
            yield
            calls.append("yield_after")

    class SilentGenStage(Stage):
        async def initialize(self, ctx):
            pass

        async def process(self, event):
            calls.append("silent_gen")
            if False:
                yield

    class DownstreamStage(Stage):
        async def initialize(self, ctx):
            pass

        async def process(self, event):
            calls.append("downstream")

    event = SimpleNamespace(is_stopped=lambda: False)
    sched = PipelineScheduler.__new__(PipelineScheduler)
    sched.stages = [SilentGenStage(), YieldingStage(), DownstreamStage()]
    await sched._process_stages(event)
    assert calls == ["silent_gen", "yield_before", "downstream", "yield_after"]


# ── 13. RespondStage streaming branch catches ActionFailed ───────────────────


@pytest.mark.asyncio
async def test_respond_stage_streaming_catches_action_failed():
    stage = RespondStage.__new__(RespondStage)
    stage.config = {
        "provider_settings": {"unsupported_streaming_strategy": "realtime_segmenting"}
    }
    stage.ctx = SimpleNamespace(plugin_manager=SimpleNamespace(context=None))

    extras: dict = {}

    async def empty_stream():
        if False:
            yield MessageChain()

    async def failing_send_streaming(_stream, _seg):
        raise ActionFailed({"retcode": 1200})

    event = SimpleNamespace(
        get_result=lambda: MessageEventResult(
            result_content_type=ResultContentType.STREAMING_RESULT
        ).set_async_stream(empty_stream()),
        get_extra=lambda k, d=None: extras.get(k, d),
        set_extra=lambda k, v: extras.__setitem__(k, v),
        get_sender_name=lambda: "u",
        get_sender_id=lambda: "1",
        get_platform_id=lambda: "p",
        _outline_chain=lambda _c: "",
        streams_report_receipts=False,
        send_streaming=failing_send_streaming,
        trace=SimpleNamespace(record=lambda *a, **kw: None),
    )
    await stage._deliver(event)
    assert extras.get("_streaming_finished") is True


# ── 14. core_lifecycle drains event_bus before closing platform_state ────────


@pytest.mark.asyncio
async def test_core_lifecycle_stop_drains_event_bus_before_closing_platform_state():
    order: list[str] = []

    async def pending_job():
        await asyncio.sleep(0.05)
        order.append("task_done")

    task = asyncio.create_task(pending_job())

    class FakePlatformState:
        async def close(self):
            order.append("platform_state_closed")

    lc = AstrBotCoreLifecycle.__new__(AstrBotCoreLifecycle)
    lc.temp_dir_cleaner = None
    lc.curr_tasks = []
    lc.cron_manager = None
    lc.event_bus = SimpleNamespace(_pending_tasks={task: object()})
    lc.star_context = SimpleNamespace(platform_state=FakePlatformState())
    lc.plugin_manager = SimpleNamespace(
        context=SimpleNamespace(get_all_stars=lambda: [])
    )
    lc.provider_manager = SimpleNamespace(terminate=AsyncMock())
    lc.platform_manager = SimpleNamespace(terminate=AsyncMock())
    lc.kb_manager = SimpleNamespace(terminate=AsyncMock())
    lc.dashboard_shutdown_event = MagicMock()
    lc.db = SimpleNamespace(close=AsyncMock())

    with (
        patch("astrbot.core.core_lifecycle.shutdown_local_booter", new=AsyncMock()),
        patch("astrbot.core.utils.trace_store.close_trace_store"),
    ):
        await lc.stop()

    assert order == ["task_done", "platform_state_closed"]


# ── 15. core_lifecycle.restart cleans up cleaner/bus/cron/plugins ────────────


@pytest.mark.asyncio
async def test_core_lifecycle_restart_performs_full_cleanup():
    calls: list[str] = []

    async def pending_job():
        await asyncio.sleep(0.02)
        calls.append("bus_drained")

    task = asyncio.create_task(pending_job())
    plugin = SimpleNamespace(name="p1")

    lc = AstrBotCoreLifecycle.__new__(AstrBotCoreLifecycle)
    lc.temp_dir_cleaner = SimpleNamespace(
        stop=AsyncMock(side_effect=lambda: calls.append("cleaner_stopped"))
    )
    lc.curr_tasks = []
    lc.cron_manager = SimpleNamespace(
        shutdown=AsyncMock(side_effect=lambda: calls.append("cron_shutdown"))
    )
    lc.event_bus = SimpleNamespace(_pending_tasks={task: object()})
    lc.star_context = SimpleNamespace(
        platform_state=SimpleNamespace(
            close=AsyncMock(side_effect=lambda: calls.append("platform_state_closed"))
        )
    )
    lc.plugin_manager = SimpleNamespace(
        context=SimpleNamespace(get_all_stars=lambda: [plugin]),
        _terminate_plugin=AsyncMock(side_effect=lambda _p: calls.append("plugin_term")),
    )
    lc.provider_manager = SimpleNamespace(terminate=AsyncMock())
    lc.platform_manager = SimpleNamespace(terminate=AsyncMock())
    lc.kb_manager = SimpleNamespace(terminate=AsyncMock())
    lc.dashboard_shutdown_event = MagicMock()
    lc.db = SimpleNamespace(close=AsyncMock())

    with (
        patch("astrbot.core.core_lifecycle.shutdown_local_booter", new=AsyncMock()),
        patch("astrbot.core.utils.trace_store.close_trace_store"),
        patch("astrbot.core.core_lifecycle.restart_process") as mock_restart,
    ):
        await lc.restart()
        await asyncio.sleep(0.05)
        mock_restart.assert_called_once()

    assert calls == [
        "cleaner_stopped",
        "bus_drained",
        "cron_shutdown",
        "platform_state_closed",
        "plugin_term",
    ]


# ── 16. desk_mri_api shutdown cancels in-flight cat_reply tasks ──────────────


@pytest.mark.asyncio
async def test_desk_mri_shutdown_cancels_cat_reply_tasks():
    import sys

    plugin_dir = str(
        Path(__file__).resolve().parents[1]
        / "data"
        / "plugins"
        / "astrbot_plugin_cat_companion"
    )
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    import desk_mri_api

    cancelled = asyncio.Event()

    async def hanging_reply():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(hanging_reply())
    await asyncio.sleep(0)
    fake_hub = SimpleNamespace(
        ritual_reactions={},
        cat_reply_inflight={("s", "p", "n", "v"): task},
        cat_reply_inflight_requests={("s", "p", "r"): task},
    )
    with desk_mri_api._ACTIVE_HUBS_LOCK:
        desk_mri_api._ACTIVE_HUBS.append(fake_hub)
    await desk_mri_api.shutdown_desk_mri_runtime()
    assert cancelled.is_set()
    assert task.cancelled()
    assert not fake_hub.cat_reply_inflight
    assert not fake_hub.cat_reply_inflight_requests


# ── 17. wake_executor handles non-dict result and returns unknown ────────────


@pytest.mark.asyncio
async def test_wake_executor_non_dict_completion_returns_unknown():
    from astrbot.core.companion.wake_executor import HostWakeExecutor

    queue: asyncio.Queue = asyncio.Queue()

    async def consumer():
        ev = await queue.get()
        ev.get_extra("_host_execution_completion").set_result("not-a-dict")

    consumer_task = asyncio.create_task(consumer())
    event = SimpleNamespace(
        _extras={},
        get_extra=lambda k, d=None: event._extras.get(k, d),
        set_extra=lambda k, v: event._extras.__setitem__(k, v),
        stop_event=MagicMock(),
    )
    prepared = SimpleNamespace(sources=())
    exec_obj = HostWakeExecutor(
        SimpleNamespace(
            companion_hooks=SimpleNamespace(active=True),
            companion=SimpleNamespace(prepare_wake=AsyncMock(return_value=prepared)),
            get_event_queue=lambda: queue,
        )
    )

    with patch(
        "astrbot.core.companion.wake_executor._get_session_conv",
        new=AsyncMock(return_value=None),
    ):
        state = await exec_obj(event, {"intent_id": "i1"})
    await consumer_task
    assert state == "unknown"


# ── 18. provider/manager TTS default checks provider_tts_settings ────────────


def test_provider_manager_tts_default_uses_tts_settings():
    mgr_src = (
        Path(__file__).resolve().parents[1]
        / "astrbot"
        / "core"
        / "provider"
        / "manager.py"
    ).read_text(encoding="utf-8")
    assert 'self.provider_tts_settings.get("provider_id")' in mgr_src
    assert (
        'self.tts_provider_insts.append(inst)\n                    if (\n                        self.provider_tts_settings.get("provider_id")'
        in mgr_src
    )


# ── 19. DNS SSRF blocks 0.0.0.0/8, 6to4, RFC 6890 while allowing fake-IP ────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resolved_ip",
    [
        "0.1.2.3",
        "::ffff:0.1.2.3",
        "2002:7f00:0001::1",
        "192.0.0.1",
        "192.0.2.1",
        "198.51.100.1",
        "203.0.113.1",
        "2001:db8::1",
    ],
)
async def test_ensure_public_http_target_blocks_special_dns_ranges(resolved_ip):
    async with httpx.AsyncClient() as client:
        fake_loop = SimpleNamespace(
            getaddrinfo=AsyncMock(return_value=[(2, 1, 6, "", (resolved_ip, 0))])
        )
        with patch(
            "astrbot.core.source_images.asyncio.get_running_loop",
            return_value=fake_loop,
        ):
            with pytest.raises(ValueError):
                await _ensure_public_http_target(
                    "https://evil.example.com/x.png", client
                )


@pytest.mark.asyncio
async def test_ensure_public_http_target_allows_dns_fake_ip_only():
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError):
            await _ensure_public_http_target("http://198.18.0.1/x.png", client)
        fake_loop = SimpleNamespace(
            getaddrinfo=AsyncMock(return_value=[(2, 1, 6, "", ("198.18.0.1", 0))])
        )
        with patch(
            "astrbot.core.source_images.asyncio.get_running_loop",
            return_value=fake_loop,
        ):
            await _ensure_public_http_target("https://proxy.example.com/x.png", client)


# ── 20. HLS URI rejects malformed ports and CRLF ──────────────────────────────


@pytest.mark.parametrize(
    "bad_uri",
    [
        "http://example.com:badport/seg.ts",
        "https://cdn.example.com:99999/a.ts",
        "https://cdn.example.com/a\r\n.ts",
    ],
)
def test_hls_uri_rejects_malformed_port_and_crlf(bad_uri):
    with pytest.raises(ValueError):
        hls_uri("https://cdn.example.com/master.m3u8", bad_uri)


# ── 21. answer_card backtick fence containing ~~~~ does not close lecture ─────


def test_answer_card_backtick_fence_does_not_close_lecture():
    text = "~~~~lecture\nBefore\n```markdown\n~~~~\n```\nAfter\n~~~~"
    unwrapped, saw = _unwrap_lecture_blocks(text)
    assert saw is True
    assert unwrapped == "Before\n```markdown\n~~~~\n```\nAfter"


# ── 22. drawing_nai preserves spacing around quotes and unmatched quotes ──────


def test_drawing_nai_preserves_spacing_around_quotes():
    assert (
        translate_nai_tags("1girl, 猫耳, \"猫耳\", '猫耳'")
        == "1girl, cat ears, \"猫耳\", '猫耳'"
    )
    assert translate_nai_tags('1girl, "芙芙" and 芙芙') == '1girl, "芙芙" and 芙芙'
    assert (
        translate_nai_tags('1girl, unmatched "quote and 猫')
        == '1girl, unmatched "quote and 猫'
    )


# ── 23. desk_capsules raced commit & cancel cleanup error handling ────────────


@pytest.mark.asyncio
async def test_desk_capsules_raced_commit_and_cancel_cleanup_error(tmp_path):
    import sys
    import time
    from zoneinfo import ZoneInfo

    plugin_dir = str(
        Path(__file__).resolve().parents[1]
        / "data"
        / "plugins"
        / "astrbot_plugin_cat_companion"
    )
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    import desk_capsules
    from desk_capsules import DeskCapsuleService

    store = DeskCapsuleService(tmp_path / "capsules.db")
    now = time.time()
    dstr = (
        datetime.datetime.fromtimestamp(now, ZoneInfo("Asia/Shanghai"))
        .date()
        .isoformat()
    )
    fk = next(k for k in desk_capsules._OBJECTIVE_FACT_KINDS if k != "desk_note")
    facts = [
        {
            "owner_scope": "s",
            "persona_id": "p",
            "source_kind": "life_fact",
            "source_id": "d1",
            "source_local_date": dstr,
            "fact_kind": fk,
            "label": "A good day",
        }
    ]

    # Case A: request becomes unavailable while generation is in flight -> no orphan rows.
    started = asyncio.Event()
    release = asyncio.Event()

    async def gen_raced(_facts):
        started.set()
        await release.wait()
        return "Late reflection"

    t_race = asyncio.create_task(
        store.seal_capsule(
            "s",
            "p",
            "req_race",
            eligible_facts=facts,
            generate_fn=gen_raced,
            now_ts=now,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    store._finish_unavailable(("s", "p", "req_race"), now + 1)
    release.set()
    code, body = await t_race
    assert code == 200
    assert body["state"] == "unavailable"
    with store._transaction(write=False) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM desk_time_capsules").fetchone()[0] == 0
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM desk_capsule_sources").fetchone()[0] == 0
        )

    # Case B: cancel during generation while cleanup fails -> still raises CancelledError.
    started2 = asyncio.Event()
    release2 = asyncio.Event()

    async def gen_slow(_facts):
        started2.set()
        await release2.wait()
        return "Quiet memory"

    def boom_finish(*_args, **_kwargs):
        raise RuntimeError("sqlite busy during cleanup")

    store._finish_unavailable = boom_finish
    t_cancel = asyncio.create_task(
        store.seal_capsule(
            "s",
            "p",
            "req_cancel",
            eligible_facts=facts,
            generate_fn=gen_slow,
            now_ts=now + 86400 * 10,
        )
    )
    await asyncio.wait_for(started2.wait(), timeout=2.0)
    t_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancel


# ── 24. backup restore replaces stale WAL & creates attribution parent dir ────


def test_backup_restore_replaces_stale_wal_and_attribution(tmp_path):
    from astrbot.core.backup.importer import AstrBotImporter

    root = tmp_path / "src"
    soul_dir = root / "companion_soul"
    soul_dir.mkdir(parents=True)
    db_path = soul_dir / "soul_state.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE t (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO t VALUES ('in_db', '1')")
    conn.commit()
    conn.execute("INSERT INTO t VALUES ('only_in_wal', '2')")
    conn.commit()

    zip_path = tmp_path / "backup.zip"
    try:
        exporter = AstrBotExporter.__new__(AstrBotExporter)
        exporter._checksums = {}
        with (
            patch(
                "astrbot.core.backup.exporter.get_backup_directories",
                return_value={"companion_soul": str(soul_dir)},
            ),
            zipfile.ZipFile(zip_path, "w") as zf,
        ):
            exporter._export_directories(zf)
            zf.writestr(
                "config/companion_attribution.json", json.dumps({"sig": [0, 1, "ok"]})
            )
    finally:
        conn.close()

    restore_root = tmp_path / "restore"
    restore_soul = restore_root / "companion_soul"
    restore_soul.mkdir(parents=True)
    stale_conn = sqlite3.connect(str(restore_soul / "soul_state.db"))
    stale_conn.execute("PRAGMA journal_mode=WAL")
    stale_conn.execute("PRAGMA wal_autocheckpoint=0")
    stale_conn.execute("CREATE TABLE t (k TEXT PRIMARY KEY, v TEXT)")
    stale_conn.execute("INSERT INTO t VALUES ('stale', '999')")
    stale_conn.commit()
    stale_conn.close()
    (restore_soul / "soul_state.db-wal").write_bytes(b"stale-wal-garbage")

    importer = AstrBotImporter.__new__(AstrBotImporter)
    manifest = {
        "version": "1.1",
        "directories": ["companion_soul"],
        "statistics": {"directories": {"companion_soul": {"files": 1}}},
    }
    result = SimpleNamespace(
        errors=[],
        warnings=[],
        add_error=lambda m: result.errors.append(m),
        add_warning=lambda m: result.warnings.append(m),
    )
    published = []
    with (
        patch(
            "astrbot.core.backup.importer.get_backup_directories",
            return_value={"companion_soul": str(restore_soul)},
        ),
        zipfile.ZipFile(zip_path, "r") as zf,
    ):
        importer._restore_directories(zf, manifest, result, published=published)
        attr_dest = restore_root / "companion" / "attribution.json"
        importer._publish_file(zf, "config/companion_attribution.json", attr_dest, [])

    assert not result.errors
    assert sorted(p.name for p in restore_soul.iterdir()) == ["soul_state.db"]
    rconn = sqlite3.connect(str(restore_soul / "soul_state.db"))
    try:
        assert rconn.execute("SELECT k, v FROM t ORDER BY k").fetchall() == [
            ("in_db", "1"),
            ("only_in_wal", "2"),
        ]
    finally:
        rconn.close()
    assert json.loads(attr_dest.read_text(encoding="utf-8")) == {"sig": [0, 1, "ok"]}


# ── 25. proactive_schedule shielded rollback completes on cancellation ────────


@pytest.mark.asyncio
async def test_proactive_schedule_rollback_completes_when_cancelled():
    from astrbot.core.companion.proactive_schedule import HostProactiveSchedule

    cancel_started = asyncio.Event()
    cancel_finished = asyncio.Event()
    refund_done = asyncio.Event()
    ops: list[str] = []

    async def fake_schedule(_event, _prepared, proposals):
        op = proposals[0]["operation"]
        ops.append(op)
        if op == "schedule":
            return [{"intent_id": "int-1", "revision": 1, "state": "committed"}]
        cancel_started.set()
        await asyncio.sleep(0.05)
        cancel_finished.set()
        return [{"intent_id": "int-1", "revision": 2, "state": "committed"}]

    async def fake_insert(_scope, _scope_id, _key, value):
        if value.get("daily_count") == 0:
            refund_done.set()

    sched = HostProactiveSchedule.__new__(HostProactiveSchedule)
    sched._local_now = lambda: datetime.datetime(
        2026, 12, 25, 12, 0, tzinfo=datetime.UTC
    )
    sched._config = lambda: {
        "max_daily_proactive_messages": 5,
        "global_speak_cooldown_seconds": 0,
        "target_cooldown_seconds": 0,
    }
    sched._quiet_end = lambda _now, _cfg: None
    sched._clock = lambda: 1_700_000_000.0
    sched._authorize_wake = AsyncMock(return_value=True)
    sched.database = SimpleNamespace(insert_preference_or_update=fake_insert)
    fake_event = SimpleNamespace(
        get_extra=lambda _k, d=None: d,
        message_obj=SimpleNamespace(message_id="m1"),
    )
    sched.context = SimpleNamespace(
        companion_configured_actions=SimpleNamespace(
            prepare=AsyncMock(return_value=fake_event)
        ),
        companion=SimpleNamespace(schedule_intents=fake_schedule),
        companion_scheduler=SimpleNamespace(arm=AsyncMock(return_value=None)),
    )
    platform = SimpleNamespace(meta=lambda: SimpleNamespace(id="aiocqhttp"))
    state = {"day": "2026-12-25", "daily_count": 0, "target_speaks": {}}

    task = asyncio.create_task(
        sched._dispatch(platform, "100", "friend", "200", {"impulse": "hi"}, state)
    )
    await asyncio.wait_for(cancel_started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancel_finished.is_set()
    assert refund_done.is_set()
    assert state["daily_count"] == 0
    assert ops == ["schedule", "cancel"]


# ── 26. vector_index kind='note' preserves prior consistency checks ───────────


def test_vector_index_note_preserves_consistency_guard():
    src = (
        Path(__file__).resolve().parents[1]
        / "astrbot"
        / "core"
        / "companion"
        / "vector_index.py"
    ).read_text(encoding="utf-8")
    assert 'if kind == "note":' in src and (
        'current_route is None' in src
        and 'current_route[0] is not provider' in src
        and 'current_route[1] != fingerprint' in src
    )
