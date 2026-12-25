"""Standalone isolated regression tests for QZone publish/automation fixes."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.cron.manager import BasicJobOutcome, NativeExecution, native_execution
from astrbot.core.external_qzone.actions import HostQzoneActions
from astrbot.core.external_qzone.automation import (
    _DUE_JOB_RETENTION_SECONDS,
    HostQzoneAutomation,
)
from astrbot.core.external_qzone.drafts import HostQzoneDraftStore
from astrbot.core.external_qzone.generation import HostQzoneDrafts
from astrbot.core.external_qzone.patrol import PatrolFailure
from astrbot.core.external_qzone.publication import HostQzonePublication
from astrbot.core.external_qzone.qzone_protocol import QzoneAccount, QzoneError
from astrbot.core.external_qzone.review_commands import run_submission_command
from astrbot.core.external_qzone.service import HostQzoneService
from astrbot.core.external_qzone.video_publish import QzoneVideoPublication
from astrbot.core.external_qzone.video_upload import QzoneVideoUpload
from astrbot.core.provider.provider import Provider
from astrbot.core.source_images import OwnedImage
from astrbot.core.utils.shared_reads import SharedReads


# ---------------------------------------------------------------------------
# Minimal self-contained fakes (zero imports from external test harnesses)
# ---------------------------------------------------------------------------


def _make_event(
    *,
    bot_id="10001",
    sender_id="20002",
    message_id="msg-1",
    message_str="",
    group_id="",
    is_admin=True,
    persona_id="cat",
    bot=None,
):
    extras = {"_trace_persona_id": persona_id}
    if bot is None:
        bot = SimpleNamespace(
            call_action=AsyncMock(
                return_value={"cookies": f"uin=o{bot_id}; p_skey=secret123456"}
            )
        )

    class FakeEvent:
        unified_msg_origin = f"aiocqhttp:FriendMessage:{sender_id}"
        message_obj = SimpleNamespace(message_id=message_id, timestamp=1700000000)

        def __init__(self):
            self.bot = bot
            self.message_str = message_str
            self.stopped = False
            self.sent = []

        def get_self_id(self):
            return bot_id

        def get_sender_id(self):
            return sender_id

        def get_group_id(self):
            return group_id

        def get_platform_name(self):
            return "aiocqhttp"

        def is_admin(self):
            return is_admin

        def stop_event(self):
            self.stopped = True

        def get_extra(self, key, default=None):
            return extras.get(key, default)

        def set_extra(self, key, value):
            extras[key] = value

        def plain_result(self, text):
            return text

        async def send(self, payload):
            self.sent.append(payload)

    return FakeEvent()


def _make_service(qzone_cfg=None, *, transport=None):
    sources = SimpleNamespace(
        database=SimpleNamespace(get_db=MagicMock()),
        external_source_policies={},
        _scope=lambda event: json.dumps(
            ["aiocqhttp", "inst", event.get_self_id(), "private", event.get_sender_id()],
            separators=(",", ":"),
        ),
        read=AsyncMock(
            return_value={
                "state": "available",
                "sender_id": "20002",
                "source_kind": "platform_message",
            }
        ),
        observe_external_source=AsyncMock(return_value={"revision": "rev-1"}),
        read_external_source=AsyncMock(),
    )
    images = SimpleNamespace(
        sources=sources,
        _closed=False,
        image=AsyncMock(),
        visual=AsyncMock(),
        _disk=AsyncMock(),
        _read=MagicMock(),
        _reference=AsyncMock(),
        action_resource=AsyncMock(),
        root=Path("."),
    )
    visual = SimpleNamespace(
        context=None,
        images=images,
        _closed=False,
        _gif_frames_enabled=lambda: False,
        describe=AsyncMock(),
    )
    cfg = {
        "capability_activation": {"qzone": True},
        "qzone": {
            "admin_uins": ["20002"],
            "auto_bind_cookie": True,
            "cookie_domain": "user.qzone.qq.com",
            "max_feed_limit": 150,
            "timeout": 15,
            **(qzone_cfg or {}),
        },
    }
    provider = SimpleNamespace(provider_config={"modalities": ["image"]})
    context = SimpleNamespace(
        sources=sources,
        companion_images=images,
        companion_visual=visual,
        companion_configuration=cfg,
        companion=SimpleNamespace(
            domain=lambda event: json.dumps(
                [
                    "aiocqhttp",
                    "inst",
                    event.get_self_id(),
                    event.get_extra("_trace_persona_id"),
                    "private",
                    event.get_sender_id(),
                ],
                separators=(",", ":"),
            )
        ),
        get_provider_by_id=lambda _id: provider,
        get_using_provider_async=AsyncMock(return_value=provider),
        get_config=lambda *_args, **_kwargs: {"timezone": "UTC", "wake_prefix": ["!"]},
    )
    visual.context = context
    service = HostQzoneService(context, transport=transport)
    return service, context, sources, images, visual


# ---------------------------------------------------------------------------
# 1. service.py: SharedReads account invalidation (P1-8 / P-H6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_invalidates_cached_account_on_auth_required():
    cookie_calls = 0

    async def fake_call_action(action, **_kwargs):
        nonlocal cookie_calls
        assert action == "get_cookies"
        cookie_calls += 1
        return {"cookies": f"uin=o10001; p_skey=cookie_v{cookie_calls}"}

    event = _make_event(bot=SimpleNamespace(call_action=fake_call_action))
    http_calls = 0

    def handler(request):
        nonlocal http_calls
        http_calls += 1
        if http_calls == 1:
            return httpx.Response(200, json={"code": -3000, "message": "not login"})
        return httpx.Response(200, json={"code": 0, "msglist": []})

    service, _ctx, _sources, _images, _visual = _make_service(
        transport=httpx.MockTransport(handler)
    )
    await service.initialize()
    try:
        # Warm cache with v1
        acc1 = await service.account(event)
        assert "cookie_v1" in acc1.cookie
        assert cookie_calls == 1
        # Still cached before auth failure
        acc1_cached = await service.account(event)
        assert acc1_cached is acc1
        assert cookie_calls == 1

        # _read gets -3000 -> qzone_authentication_required -> invalidates cache
        res1 = await service._read(event, "30003", offset=0, count=5, prepare_media=False)
        body1 = json.loads(res1.content[0].text)
        assert body1["state"] == "unavailable"
        assert body1["reason"] == "qzone_authentication_required"

        # Next account() call immediately re-fetches fresh cookies (not poisoned for 300s)
        acc2 = await service.account(event)
        assert "cookie_v2" in acc2.cookie
        assert acc2 is not acc1
        assert cookie_calls == 2
    finally:
        await service.close()


# ---------------------------------------------------------------------------
# 2. service.py: P0-1 defense-in-depth (_view handles FileNotFoundError/OSError)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_view_handles_missing_local_media_gracefully(tmp_path):
    service, _ctx, sources, images, _visual = _make_service()
    await service.initialize()
    try:
        event = _make_event()
        post_payload = {
            "sender_id": "30003",
            "sender_name": "Friend",
            "text": "two photos",
            "occurred_at": 1700000000,
            "assets": [
                {"kind": "image", "uri": "https://img/0.jpg"},
                {"kind": "image", "uri": "https://img/1.jpg"},
            ],
            "origin": {"namespace": "qzone", "post_id": "p1", "comments": []},
        }
        sources.read_external_source = AsyncMock(
            return_value={
                "state": "available",
                "source_id": "30003/p1",
                "revision": "rev-1",
                "payload": post_payload,
            }
        )

        # Position 0 succeeds, position 1 raises FileNotFoundError
        p0 = tmp_path / "img0.media"
        p0.write_bytes(b"pngbytes")
        owned0 = OwnedImage(p0, "a" * 64, "image/png", 100, 100)

        async def fake_image(_ev, _sid, _rev, pos, **_kw):
            if pos == 1:
                raise FileNotFoundError("missing .media")
            return owned0

        images.image = AsyncMock(side_effect=fake_image)
        images._disk = AsyncMock(return_value=(b"pngbytes", "image/png", {"width": 100, "height": 100}))

        res = await service._view(event, ("30003/p1",), prepare_media=True)
        body = json.loads(res.content[0].text)
        assert body["state"] == "available"
        assert body["posts"][0]["visual"]["state"] == "partial_original_pixels"
        assert body["posts"][0]["visual"]["positions"] == [0]
        assert body["posts"][0]["visual"]["unavailable_positions"] == [1]
        assert body["posts"][0]["visual"]["unavailable_count"] == 1
        assert len(res.content) == 2  # TextContent + 1 intact ImageContent

        # All images missing -> clean unavailable visual state, no crash
        images.image = AsyncMock(side_effect=FileNotFoundError("all missing"))
        res_all = await service._view(event, ("30003/p1",), prepare_media=True)
        body_all = json.loads(res_all.content[0].text)
        assert body_all["state"] == "available"
        assert body_all["posts"][0]["visual"]["state"] == "unavailable"
        assert body_all["posts"][0]["visual"]["reason"] == "source_media_missing"
        assert body_all["posts"][0]["visual"]["unavailable_count"] == 2
        assert len(res_all.content) == 1
    finally:
        await service.close()


# ---------------------------------------------------------------------------
# 3. service.py: P2-14 profile pagination null msglist & data: null
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_profile_handles_null_msglist_and_null_data():
    assert HostQzoneService._extract_msglist({"code": 0, "msglist": None}) == []
    assert HostQzoneService._extract_msglist({"code": 0, "data": None}) == []
    assert HostQzoneService._extract_msglist({"code": 0, "data": {"msglist": None}}) == []

    responses = [
        {"code": 0, "msglist": None},
        {"code": 0, "data": None},
    ]

    def handler(_request):
        return httpx.Response(200, json=responses.pop(0))

    service, _ctx, _sources, _images, _visual = _make_service(
        transport=httpx.MockTransport(handler)
    )
    await service.initialize()
    try:
        ev1 = _make_event(message_id="m-null-1")
        res1 = await service._read(
            ev1,
            "30003",
            offset=0,
            count=5,
            prepare_media=False,
            selection={"mode": "range", "start": 1, "end": 5},
        )
        body1 = json.loads(res1.content[0].text)
        assert body1["state"] == "empty"
        assert body1["posts"] == []

        ev2 = _make_event(message_id="m-null-2")
        res2 = await service._read(
            ev2,
            "30003",
            offset=0,
            count=5,
            prepare_media=False,
            selection={"mode": "range", "start": 1, "end": 5},
        )
        body2 = json.loads(res2.content[0].text)
        assert body2["state"] == "empty"
        assert body2["posts"] == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_service_profile_multipage_eof_null_msglist_preserves_earlier_pages():
    page1_rows = [
        {"tid": f"t{i}", "uin": "30003", "content": f"post {i}", "created_time": 1700000000 + i}
        for i in range(100)
    ]
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json={"code": 0, "msglist": page1_rows})
        return httpx.Response(200, json={"code": 0, "msglist": None})

    service, _ctx, sources, _images, _visual = _make_service(
        transport=httpx.MockTransport(handler)
    )
    stored = {}

    async def observe(_ev, _ns, sid, payload):
        stored[sid] = payload
        return {"revision": "r1"}

    async def read_ext(_ev, _ns, sid):
        return {"state": "available", "source_id": sid, "revision": "r1", "payload": stored[sid]}

    sources.observe_external_source = AsyncMock(side_effect=observe)
    sources.read_external_source = AsyncMock(side_effect=read_ext)
    await service.initialize()
    try:
        ev = _make_event(message_id="m-multi")
        res = await service._read(ev, "30003", offset=0, count=120, prepare_media=False)
        body = json.loads(res.content[0].text)
        assert calls == 2
        assert body["state"] == "available"
        assert len(body["posts"]) == 100
    finally:
        await service.close()


# ---------------------------------------------------------------------------
# 4 & 5 & 6. automation.py: P0-2 patrol error forwarding & detail skip, P2-12 :due: hygiene, P3 publish failure propagation
# ---------------------------------------------------------------------------


def _make_automation_stub():
    cron = SimpleNamespace(
        _native_handlers={},
        _running_tasks={},
        list_jobs=AsyncMock(return_value=[]),
        update_job=AsyncMock(),
        delete_job=AsyncMock(),
        add_recurring_native_job=AsyncMock(),
        db=SimpleNamespace(get_cron_job=AsyncMock()),
    )
    grants = SimpleNamespace(
        _policies={},
        register=MagicMock(),
        unregister=MagicMock(),
        is_current=lambda *_a, **_kw: True,
        resolve_account=AsyncMock(),
        prepare=AsyncMock(),
    )
    service = SimpleNamespace(
        context=SimpleNamespace(
            cron_manager=cron,
            companion_configured_actions=grants,
            companion_configuration={
                "capability_activation": {"qzone": True},
                "qzone": {"trigger": {"comment_cron": "0 * * * *", "comment_offset": 0}},
            },
            get_config=lambda *_a, **_kw: {"timezone": "UTC"},
            companion=SimpleNamespace(database=SimpleNamespace(get_db=MagicMock())),
            sources=SimpleNamespace(
                external_source_policies={},
                _scope=lambda _e: '["aiocqhttp","i","10001","private","10001"]',
                read_external_source=AsyncMock(),
            ),
        ),
        configuration={"trigger": {"comment_cron": "0 * * * *", "comment_offset": 0}},
        sources=None,
        images=SimpleNamespace(),
        feeds=SimpleNamespace(list=AsyncMock()),
        _active=True,
    )
    service.sources = service.context.sources
    actions = SimpleNamespace(
        service=service,
        participation=SimpleNamespace(run=AsyncMock()),
    )
    auto = HostQzoneAutomation(actions)
    auto._active = True
    auto.authorize = AsyncMock(return_value=True)
    auto._reconcile_retained_comments = AsyncMock()
    return auto, cron, service, actions


@pytest.mark.asyncio
async def test_automation_cycle_forwards_specific_feed_reason_and_skips_partial_detail_unavailable():
    auto, _cron, service, _actions = _make_automation_stub()
    event = _make_event(bot_id="10001", sender_id="10001")

    # 1) Specific feed reason is preserved (not erased to feed_unavailable)
    service.feeds.list = AsyncMock(
        return_value=SimpleNamespace(
            content=[
                SimpleNamespace(
                    text=json.dumps(
                        {"state": "unavailable", "reason": "qzone_authentication_required"}
                    )
                )
            ]
        )
    )
    with pytest.raises(PatrolFailure) as exc_info:
        await auto._cycle(event, {"trigger": {"comment_latest_count": 1}, "max_feed_limit": 20})
    assert "qzone_authentication_required=1" in str(exc_info.value)

    # 2) Partial detail_unavailable alongside a readable post completes without failing patrol
    service.feeds.list = AsyncMock(
        return_value=SimpleNamespace(
            content=[
                SimpleNamespace(
                    text=json.dumps(
                        {
                            "state": "partial",
                            "primary_source_ids": ["10001/own1"],
                            "unavailable_items": [
                                {"position": 1, "state": "detail_unavailable", "reason": "qzone_http_error"}
                            ],
                            "pagination": {},
                        }
                    )
                )
            ]
        )
    )
    service.sources.read_external_source = AsyncMock(
        return_value={
            "state": "available",
            "revision": "r1",
            "payload": {"sender_id": "10001", "origin": {"comments": []}},
        }
    )
    outcome = await auto._cycle(event, {"trigger": {"comment_latest_count": 1}, "max_feed_limit": 20})
    assert outcome.state == "completed"

    # 3) Systemic detail_unavailable (0 readable posts) still fails patrol
    service.feeds.list = AsyncMock(
        return_value=SimpleNamespace(
            content=[
                SimpleNamespace(
                    text=json.dumps(
                        {
                            "state": "partial",
                            "primary_source_ids": [],
                            "unavailable_items": [
                                {"position": 0, "state": "detail_unavailable", "reason": "qzone_http_error"}
                            ],
                            "pagination": {},
                        }
                    )
                )
            ]
        )
    )
    with pytest.raises(PatrolFailure) as exc_sys:
        await auto._cycle(event, {"trigger": {"comment_latest_count": 1}, "max_feed_limit": 20})
    assert "detail_unavailable=1" in str(exc_sys.value)


@pytest.mark.asyncio
async def test_automation_reconcile_due_job_hygiene_and_unknown_no_churn():
    auto, cron, _service, _actions = _make_automation_stub()
    definition, fingerprint = auto._definition()
    now = datetime.now(UTC)
    old_stamp = (now - timedelta(seconds=_DUE_JOB_RETENTION_SECONDS + 3600)).replace(tzinfo=None)
    recent_stamp = (now - timedelta(hours=2)).replace(tzinfo=None)

    jobs = [
        # Already-disabled historical unknown :due: job -> MUST NOT be rewritten OR deleted
        SimpleNamespace(
            job_id="qzone-comment:due:old_unknown",
            status="unknown",
            enabled=False,
            run_once=True,
            updated_at=old_stamp,
            last_run_at=old_stamp,
            created_at=old_stamp,
            payload={"_native_handler": "qzone.comment.execute", "configuration_hash": "old"},
        ),
        # Crashed running job -> MUST be updated to disabled/unknown
        SimpleNamespace(
            job_id="qzone-comment:due:crashed_running",
            status="running",
            enabled=True,
            run_once=True,
            updated_at=recent_stamp,
            last_run_at=recent_stamp,
            created_at=recent_stamp,
            payload={"_native_handler": "qzone.comment.execute", "configuration_hash": fingerprint},
        ),
        # Orphaned paused child with stale hash -> MUST be deleted
        SimpleNamespace(
            job_id="qzone-comment:due:stale_paused",
            status="paused",
            enabled=False,
            run_once=True,
            updated_at=recent_stamp,
            last_run_at=None,
            created_at=recent_stamp,
            payload={"_native_handler": "qzone.comment.execute", "configuration_hash": "stale-hash"},
        ),
        # Paused child with matching hash -> MUST be revived to scheduled
        SimpleNamespace(
            job_id="qzone-comment:due:valid_paused",
            status="paused",
            enabled=False,
            run_once=True,
            updated_at=recent_stamp,
            last_run_at=None,
            created_at=recent_stamp,
            payload={"_native_handler": "qzone.comment.execute", "configuration_hash": fingerprint},
        ),
        # Expired terminal failed child -> MUST be pruned
        SimpleNamespace(
            job_id="qzone-comment:due:expired_failed",
            status="failed",
            enabled=False,
            run_once=True,
            updated_at=old_stamp,
            last_run_at=old_stamp,
            created_at=old_stamp,
            payload={"_native_handler": "qzone.comment.execute", "configuration_hash": "old"},
        ),
        # Recent failed child (< 24h) -> MUST be retained for self_healing diagnostics
        SimpleNamespace(
            job_id="qzone-comment:due:recent_failed",
            status="failed",
            enabled=False,
            run_once=True,
            updated_at=recent_stamp,
            last_run_at=recent_stamp,
            created_at=recent_stamp,
            payload={"_native_handler": "qzone.comment.execute", "configuration_hash": fingerprint},
        ),
        # Parent recurring job
        SimpleNamespace(
            job_id="qzone-comment:recurring",
            status="scheduled",
            enabled=True,
            run_once=False,
            updated_at=recent_stamp,
            last_run_at=recent_stamp,
            created_at=recent_stamp,
            payload={"_native_handler": "qzone.comment", "configuration_hash": fingerprint},
        ),
    ]
    cron.list_jobs = AsyncMock(return_value=jobs)

    await auto._reconcile_task("comment", definition, fingerprint)

    updated_ids = [call.args[0] for call in cron.update_job.call_args_list]
    deleted_ids = [call.args[0] for call in cron.delete_job.call_args_list]

    assert "qzone-comment:due:old_unknown" not in updated_ids
    assert "qzone-comment:due:old_unknown" not in deleted_ids
    assert "qzone-comment:due:crashed_running" in updated_ids
    assert "qzone-comment:due:valid_paused" in updated_ids
    assert "qzone-comment:due:stale_paused" in deleted_ids
    assert "qzone-comment:due:expired_failed" in deleted_ids
    assert "qzone-comment:due:recent_failed" not in deleted_ids


@pytest.mark.asyncio
async def test_automation_delayed_publish_failure_propagates_to_parent():
    auto, cron, _service, _actions = _make_automation_stub()
    _def, fingerprint = auto._definition()
    child_id = "qzone-publish:due:abc123"
    auto._jobs.add(child_id)
    now = datetime.now(UTC)

    cron.db.get_cron_job = AsyncMock(
        return_value=SimpleNamespace(
            job_id=child_id,
            enabled=True,
            status="running",
            payload={"_native_handler": "qzone.publish.execute", "configuration_hash": fingerprint},
        )
    )
    auto.grants.resolve_account = AsyncMock(
        return_value=(SimpleNamespace(meta=lambda: SimpleNamespace(id="plat-1")), "10001")
    )
    event = _make_event(bot_id="10001", sender_id="10001")
    auto.grants.prepare = AsyncMock(return_value=event)
    auto.publication.run = AsyncMock(
        return_value=BasicJobOutcome("failed", error="publication_http_403")
    )
    auto._record_delayed_patrol_failure = AsyncMock()

    token = native_execution.set(NativeExecution(child_id, "occ-1", now))
    try:
        outcome = await auto.execute(
            configuration_hash=fingerprint,
            occurrence_id="occ-1",
            scheduled_for=now.isoformat(),
            kind="publish",
        )
    finally:
        native_execution.reset(token)

    assert outcome.state == "failed"
    assert outcome.error == "publication_http_403"
    auto._record_delayed_patrol_failure.assert_awaited_once()
    args = auto._record_delayed_patrol_failure.call_args.args
    assert args[0].kind == "publish"
    assert args[1] == "publication_http_403"


# ---------------------------------------------------------------------------
# 7 & 8. video_publish.py, video_upload.py, actions.py: P1-4, P2-16, P3 A-L4
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_video_verify_public_uses_fallback_retries_and_marks_uncertain():
    detail_calls = []

    async def fake_detail(bot_id, fid, *, authorize_fallback=None):
        detail_calls.append((bot_id, fid, authorize_fallback))
        return {"code": 0, "data": {"tid": fid, "vid": "vid-1"}}

    req_calls = 0

    async def fake_request(method, url, bot, **kwargs):
        nonlocal req_calls
        req_calls += 1
        # Simulate transcoding lag on first GET, then ready on second
        if req_calls == 1:
            raise QzoneError("qzone_request_rejected", uncertain=False, code=-100)
        return {"code": 0, "data": {"vid": "vid-1", "video_url": "https://v.qq.com/play.mp4"}}

    account = QzoneAccount.bind("10001", "uin=o10001; p_skey=secret123")
    protocol = SimpleNamespace(account=account, detail=fake_detail, _request=fake_request)
    images = SimpleNamespace(_disk=AsyncMock())
    pub = QzoneVideoPublication(protocol, images)
    pub._verify_retry_delay = 0
    auth = AsyncMock(return_value=True)

    ok = await pub._verify_public("fid-1", "vid-1", authorize=auth)
    assert ok is True
    assert len(detail_calls) == 2
    assert all(cb is auth for _, _, cb in detail_calls)

    # Persistent GET error after retry MUST re-raise with uncertain=True
    protocol._request = AsyncMock(
        side_effect=QzoneError("qzone_transport_error", uncertain=False)
    )
    with pytest.raises(QzoneError) as err:
        await pub._verify_public("fid-1", "vid-1", authorize=auth)
    assert err.value.uncertain is True
    assert str(err.value) == "qzone_transport_error"


@pytest.mark.asyncio
async def test_video_public_album_filters_private_metadata_and_accepts_int_id():
    account = QzoneAccount.bind("10001", "uin=o10001; p_skey=secret123")
    protocol = SimpleNamespace(
        account=account,
        _request=AsyncMock(
            return_value={
                "code": 0,
                "data": {
                    "user": {"id": "not-an-album"},
                    "albumListModeSort": [
                        {"id": "priv-album", "allowAccess": 1, "priv": 3},
                        {"id": "pw-album", "allowAccess": 1, "priv": 5},
                        {"id": 987654, "allowAccess": 1, "priv": 1},
                    ],
                },
            }
        ),
    )
    pub = QzoneVideoPublication(protocol, SimpleNamespace(_disk=AsyncMock()))
    album_id = await pub._public_album(authorize=AsyncMock(return_value=True))
    assert album_id == "987654"


@pytest.mark.asyncio
async def test_video_upload_cover_nested_urls_and_no_lloc_url_leak(tmp_path):
    cover_file = tmp_path / "cover.png"
    data = b"fake-png-bytes" * 4
    cover_file.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    resource = SimpleNamespace(path=cover_file, sha256=digest)

    async def disk(fn, *args):
        return fn(*args)

    account = QzoneAccount.bind("10001", "uin=o10001; p_skey=secret123")

    # Case 1: Parent has lloc + url, nested child has thumb url -> no false conflict
    req_responses = [
        {"code": 0, "data": {"session": "sess-1", "slice_size": 1024}},
        {
            "code": 0,
            "data": {
                "lloc": "V123",
                "url": "https://img.example/origin.jpg",
                "small": {"url": "https://img.example/thumb.jpg"},
            },
        },
    ]
    protocol = SimpleNamespace(
        account=account,
        _request=AsyncMock(side_effect=lambda *_a, **_kw: req_responses.pop(0)),
    )
    uploader = QzoneVideoUpload(protocol, disk)
    res = await uploader.upload_cover(
        resource,
        width=100,
        height=100,
        origin_time=1700000000,
        client_key="job-1",
        authorize=AsyncMock(return_value=True),
    )
    assert res["id"] == "V123"
    assert res["url"] == "https://img.example/origin.jpg"

    # Case 2: lloc-only response -> url must be "" (not "V123")
    req_responses2 = [
        {"code": 0, "data": {"session": "sess-2", "slice_size": 1024}},
        {"code": 0, "data": {"lloc": "V999", "sloc": "V999"}},
    ]
    protocol2 = SimpleNamespace(
        account=account,
        _request=AsyncMock(side_effect=lambda *_a, **_kw: req_responses2.pop(0)),
    )
    uploader2 = QzoneVideoUpload(protocol2, disk)
    res2 = await uploader2.upload_cover(
        resource,
        width=100,
        height=100,
        origin_time=1700000000,
        client_key="job-2",
        authorize=AsyncMock(return_value=True),
    )
    assert res2["id"] == "V999"
    assert res2["url"] == ""


@pytest.mark.asyncio
async def test_video_publish_skips_attached_picture_and_actions_marks_post_submit_unknown(
    tmp_path, monkeypatch
):
    video_path = tmp_path / "clip.mp4"
    video_path.write_bytes(b"video")
    cover_path = tmp_path / "cover.png"
    cover_path.write_bytes(b"cover")
    video_res = SimpleNamespace(path=video_path, sha256=hashlib.sha256(b"video").hexdigest())
    cover_res = SimpleNamespace(path=cover_path, sha256=hashlib.sha256(b"cover").hexdigest())

    captured_dims = {}
    published_fields = {}

    async def fake_probe(_path, *, kind):
        assert kind == "video"
        return {
            "duration_ms": 5000,
            "container_format": "mov,mp4",
            "streams": [
                {"kind": "video", "width": 320, "height": 320, "attached_picture": True},
                {"kind": "video", "width": 1920, "height": 1080, "attached_picture": False},
            ],
        }

    monkeypatch.setattr("astrbot.core.external_qzone.video_publish.probe_media", fake_probe)

    account = QzoneAccount.bind("10001", "uin=o10001; p_skey=secret123")

    async def fake_req(method, url, _bot, **kwargs):
        if "fcg_list_album_v3" in url:
            return {"code": 0, "data": {"albumList": [{"id": "pub1", "priv": 1}]}}
        if "emotion_cgi_publish_v6" in url:
            published_fields.update(kwargs.get("data") or {})
            return {"code": 0, "data": {"tid": "fid-video-1"}}
        raise QzoneError("qzone_request_rejected", uncertain=False)

    protocol = SimpleNamespace(
        account=account,
        _request=fake_req,
        detail=AsyncMock(return_value={"code": 0, "data": {"tid": "fid-video-1"}}),
    )
    images = SimpleNamespace(
        root=tmp_path,
        action_resource=AsyncMock(return_value=cover_res),
        _disk=AsyncMock(return_value=(b"cover", "image/png", (640, 360))),
        _read=MagicMock(),
    )
    pub = QzoneVideoPublication(protocol, images)
    pub._verify_retry_delay = 0

    async def fake_upload_video(_res, **kwargs):
        captured_dims["width"] = kwargs["width"]
        captured_dims["height"] = kwargs["height"]
        pub.transfer.submitted = True
        return {"vid": "vid-99"}

    pub.transfer.upload_video = fake_upload_video
    pub.transfer.upload_cover = AsyncMock(return_value={"id": "lloc-only", "url": ""})

    with pytest.raises(QzoneError) as err:
        await pub.publish(
            _make_event(),
            video_res,
            content="hello video",
            claim="job-v1",
            origin_time=1700000000,
            authorize=AsyncMock(return_value=True),
        )
    # Skipped attached_picture (320x320) and used main stream (1920x1080)
    assert captured_dims == {"width": 1920, "height": 1080}
    # No bogus &cover=lloc-only leaked into richval
    assert "&cover=" not in published_fields["richval"]
    # Post-publish verify GET failure became uncertain=True
    assert err.value.uncertain is True

    # Also verify actions._submit forces state="unknown" even if a QzoneError had uncertain=False once video_work.submitted=True
    actions_obj = HostQzoneActions.__new__(HostQzoneActions)
    fake_service = SimpleNamespace(
        client=None,
        configuration={"native_video_publish": True},
        images=images,
        account=AsyncMock(return_value=account),
        invalidate_account=MagicMock(),
        sources=SimpleNamespace(read_external_source=AsyncMock()),
    )
    actions_obj.service = fake_service
    actions_obj._active = True
    actions_obj._allowed = AsyncMock(return_value=True)

    @asynccontextmanager
    async def fake_db():
        yield SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(state="requested", created_at=1700000000))
        )

    async def run_direct(_ev, _prep, _ns, _req, perform, **_kw):
        return await perform()

    actions_obj.actions = SimpleNamespace(
        _closed=False,
        current_job_id="job-v1",
        database=SimpleNamespace(get_db=fake_db),
        run=run_direct,
    )

    class StubVideoPub:
        def __init__(self, _proto, _imgs):
            self.submitted = False
            self.transfer = SimpleNamespace(submitted=False)

        async def publish(self, *_a, **_kw):
            self.submitted = True
            raise QzoneError("qzone_authentication_required", uncertain=False)

    monkeypatch.setattr("astrbot.core.external_qzone.actions.QzoneVideoPublication", StubVideoPub)
    res = await actions_obj._submit(
        _make_event(),
        SimpleNamespace(),
        {"operation": "publish", "text": "hi", "sync_weibo": False},
        video=video_res,
    )
    assert res["state"] == "unknown"
    assert res["retry_allowed"] is False
    fake_service.invalidate_account.assert_called_once()


# ---------------------------------------------------------------------------
# 9. drafts.py & review_commands.py: P1-5, P2-15, P3 A-L1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_drafts_generated_llm_failure_does_not_save_raw_topic():
    store = HostQzoneDraftStore.__new__(HostQzoneDraftStore)
    store.context = SimpleNamespace(get_config=lambda: {"wake_prefix": ["!", "/"]})
    store.service = SimpleNamespace(configuration={"llm": {"post_prompt": "write"}})
    store.sources = SimpleNamespace(
        read=AsyncMock(return_value={"state": "available", "reply_to": [], "assets": [], "revision": "r1"}),
        _scope=lambda _e: '["aiocqhttp","i","10001","private","20002"]',
    )
    store.publication = SimpleNamespace(
        text=AsyncMock(return_value={"state": "not_submitted", "reason": "publication_rate_limited"}),
        authorized=AsyncMock(return_value=True),
    )
    store.current = MagicMock(return_value=True)
    store._save = AsyncMock()

    source = PreparedSource(
        message_id="m1",
        revision="r1",
        sender_id="20002",
        mentions=(),
        text="!写说说 今天下雨想去咖啡馆",
        sender_name="Admin",
        source_kind="platform_message",
    )
    event = _make_event(message_id="m1", is_admin=True)
    event.set_extra(
        "_companion_prepared",
        PreparedCompanionInput(domain="d", current_id="m1", sources=(source,)),
    )

    res = await store.submit(event, source, generated=True)
    assert res["state"] == "unavailable"
    assert res["reason"] == "publication_rate_limited"
    store._save.assert_not_awaited()

    # Also test state="rejected"
    store.publication.text = AsyncMock(
        return_value={"state": "rejected", "reason": "publication_content_blocked"}
    )
    res2 = await store.submit(event, source, generated=True)
    assert res2["state"] == "unavailable"
    assert res2["reason"] == "publication_content_blocked"
    store._save.assert_not_awaited()


@pytest.mark.asyncio
async def test_drafts_notify_error_does_not_break_committed_update_or_publish():
    store = HostQzoneDraftStore.__new__(HostQzoneDraftStore)
    store.current = MagicMock(return_value=True)
    store.domain = MagicMock(return_value='["a","i","10001","cat","bot_self","qzone_drafts"]')
    store.service = SimpleNamespace(_authorize=AsyncMock(return_value=True))
    store.management = SimpleNamespace(is_current=MagicMock(return_value=False))
    store.publication = SimpleNamespace(
        notifications=SimpleNamespace(notify=AsyncMock(side_effect=RuntimeError("closed")))
    )

    head = SimpleNamespace(revision=1)
    record = SimpleNamespace(source_refs="[]")
    payload = {"state": "pending", "submission": True, "content": "hi", "media": []}

    @asynccontextmanager
    async def fake_tx(_ev, _prep, _refs):
        yield SimpleNamespace(), None

    store.authority = SimpleNamespace(_feedback_transaction=fake_tx)
    store._get = AsyncMock(return_value=(head, record, payload))
    store._visible = AsyncMock(return_value=True)

    async def fake_append(_s, h, _p, _r):
        h.revision += 1

    store._append = fake_append
    event = _make_event()

    # update(reject) succeeds cleanly even when notify raises RuntimeError
    res = await store.update(event, "d1", expected_revision=1, operation="reject", reason="no")
    assert res == {"state": "committed", "draft_id": "d1", "revision": 2}

    # publish() succeeds cleanly even when notify raises RuntimeError
    store.consumer = SimpleNamespace(
        actions=SimpleNamespace(run=AsyncMock(return_value={"state": "acknowledged", "post_id": "p9"}))
    )
    store.read = AsyncMock(
        return_value={"state": "available", "draft": {"submission": True, "state": "published", "revision": 3}}
    )
    pub_res = await store.publish(event, "d1", expected_revision=1)
    assert pub_res == {"state": "acknowledged", "post_id": "p9"}


@pytest.mark.asyncio
async def test_strip_wake_prefix_and_recall_command_with_custom_prefix(monkeypatch):
    ctx = SimpleNamespace(get_config=lambda: {"wake_prefix": ["!", "."]})
    assert HostQzoneDraftStore._strip_wake_prefix(ctx, "!投稿 你好") == "投稿 你好"
    assert HostQzoneDraftStore._strip_wake_prefix(ctx, ".撤稿 5") == "撤稿 5"
    assert HostQzoneDraftStore._strip_wake_prefix(ctx, "/撤稿 5") == "撤稿 5"
    assert HostQzoneDraftStore._strip_wake_prefix(ctx, "投稿 裸命令") == "投稿 裸命令"

    source = PreparedSource(
        message_id="m9",
        revision="r1",
        sender_id="20002",
        mentions=(),
        text="!撤稿 7",
        sender_name="User",
        source_kind="platform_message",
    )
    monkeypatch.setattr(
        "astrbot.core.external_qzone.review_commands.prepare_command_input",
        AsyncMock(return_value=source),
    )
    monkeypatch.setattr(
        "astrbot.core.external_qzone.review_commands._command_reply",
        AsyncMock(return_value={"state": "acknowledged"}),
    )
    store = SimpleNamespace(
        context=ctx,
        current=MagicMock(return_value=True),
        _strip_wake_prefix=HostQzoneDraftStore._strip_wake_prefix,
        recall_submission=AsyncMock(return_value={"state": "committed"}),
        submit=AsyncMock(),
        consumer=SimpleNamespace(),
        publication=SimpleNamespace(notifications=SimpleNamespace(notify=AsyncMock())),
    )
    event = _make_event(message_id="m9")
    res = await run_submission_command(store, event)
    assert res == {"state": "committed"}
    store.recall_submission.assert_awaited_once_with(event, 7)
    store.submit.assert_not_awaited()


# ---------------------------------------------------------------------------
# 10. publication.py: P2-18 client 4xx vs timeout unknown, P3 A-L2 & A-L3
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publication_text_classifies_client_4xx_vs_timeout_unknown():
    pub = HostQzonePublication.__new__(HostQzonePublication)
    provider = MagicMock(spec=Provider)
    provider.get_model.return_value = "m1"
    provider.provider_config = {}
    pub.context = SimpleNamespace(
        get_provider_by_id=lambda _id: provider,
        llm_generate=AsyncMock(),
    )
    async def run_direct(_e, _p, _ns, _r, perform, **_kw):
        return await perform()

    pub.actions = SimpleNamespace(
        drafts=SimpleNamespace(_continuity=AsyncMock(return_value=({}, "bind-1"))),
        actions=SimpleNamespace(run=run_direct),
    )
    req = {
        "provider_id": "p1",
        "prompt": "hi",
        "system": "sys",
        "continuity_binding": "bind-1",
    }
    pub._definition = AsyncMock(return_value=(req, provider))
    pub._allowed = AsyncMock(return_value=True)
    pub._stages = {}

    class ClientBadRequest(RuntimeError):
        status_code = 400

    class RateLimited(RuntimeError):
        status_code = 429

    # 400 -> rejected (deterministic client error)
    pub.context.llm_generate = AsyncMock(side_effect=ClientBadRequest("bad schema sk-secret123"))
    r400 = await pub.text(_make_event(), "post_text", "hi", "sys")
    assert r400["state"] == "rejected"
    assert r400["reason"] == "publication_http_400"
    assert r400["http_status"] == 400

    # 429 -> not_submitted
    pub.context.llm_generate = AsyncMock(side_effect=RateLimited("429"))
    r429 = await pub.text(_make_event(), "post_text", "hi", "sys")
    assert r429["state"] == "not_submitted"
    assert r429["reason"] == "publication_rate_limited"

    # ReadTimeout -> fail-closed unknown (idempotency invariant preserved!)
    pub.context.llm_generate = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
    r_to = await pub.text(_make_event(), "post_text", "hi", "sys")
    assert r_to["state"] == "unknown"
    assert r_to["retry_allowed"] is False


@pytest.mark.asyncio
async def test_publication_life_image_prompt_rejects_non_json_prose_and_extracts_embedded_json():
    pub = HostQzonePublication.__new__(HostQzonePublication)
    drawing = SimpleNamespace(generate=AsyncMock())
    pub.context = SimpleNamespace(
        companion_configuration={"proactive": {"life_enabled": False}},
        companion_drawing=drawing,
    )
    pub.automation = SimpleNamespace()
    pub._life_context = AsyncMock(return_value={"local_date": "2026-12-08"})
    pub._draft_post = AsyncMock(return_value={"state": "acknowledged", "content": "晴天散步"})

    base_settings = {
        "mode": "publish",
        "failure_policy": "skip",
        "use_life_context": True,
        "use_llm_image_prompt": True,
        "use_omnidraw_selfie": True,
        "auto_caption": True,
        "image_prompt_template": "template",
        "caption_prompt": "cap",
        "static_caption": "fallback",
    }

    # Pure prose (non-JSON) with failure_policy="skip" -> skipped, drawing NOT called
    pub.text = AsyncMock(return_value={"state": "acknowledged", "content": "抱歉我无法生成提示词。"})
    res_skip = await pub._life(_make_event(), base_settings, {"post_prompt": "p"})
    assert res_skip == {"state": "skipped", "reason": "life_image_prompt_invalid"}
    drawing.generate.assert_not_awaited()

    # Pure prose with failure_policy="text_only" -> text-only outcome, drawing NOT called
    res_text = await pub._life(
        _make_event(), {**base_settings, "failure_policy": "text_only"}, {"post_prompt": "p"}
    )
    assert res_text == {"state": "acknowledged", "content": "晴天散步", "media": []}
    drawing.generate.assert_not_awaited()

    # Embedded JSON with lead-in prose -> extracts prompt cleanly
    pub.text = AsyncMock(
        return_value={
            "state": "acknowledged",
            "content": 'Here is the plan:\n{"mode": "illustration", "prompt": "sunny park bench"}',
        }
    )
    pub.authorized = AsyncMock(return_value=True)

    @asynccontextmanager
    async def fake_attempt(ev, _n):
        yield ev

    pub.automation.selfie_attempt = fake_attempt
    drawing.generate = AsyncMock(
        return_value={"state": "prepared", "images": [{"reference": {"namespace": "drawing"}}]}
    )
    res_ok = await pub._life(_make_event(), base_settings, {"post_prompt": "p"})
    assert res_ok["state"] == "acknowledged"
    assert res_ok["media"] == [{"namespace": "drawing"}]
    assert drawing.generate.call_args.args[1] == "sunny park bench"
    assert drawing.generate.call_args.kwargs["mode"] == "draw"


@pytest.mark.asyncio
async def test_publication_run_returns_sanitized_error_reason():
    pub = HostQzonePublication.__new__(HostQzonePublication)
    pub._life_context = AsyncMock(return_value={})
    pub._draft_post = AsyncMock(
        return_value={"state": "rejected", "reason": "publication_http_403"}
    )
    outcome = await pub.run(_make_event(), {"life_publish": {"enabled": False}, "llm": {"post_prompt": "hi"}})
    assert outcome.state == "failed"
    assert outcome.error == "publication_http_403"


# ---------------------------------------------------------------------------
# 11. generation.py: P1-11 / P-H8 uniform comment_provider_id fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generation_comment_provider_id_falls_back_uniformly_across_stages():
    dedicated = MagicMock(spec=Provider)
    dedicated.provider_config = {"id": "dedicated-comment"}
    dedicated.meta.return_value = SimpleNamespace(id="dedicated-comment")

    default_chat = MagicMock(spec=Provider)
    default_chat.provider_config = {"id": "default-chat"}
    default_chat.meta.return_value = SimpleNamespace(id="default-chat")

    custom_judge = MagicMock(spec=Provider)
    custom_judge.provider_config = {"id": "custom-judge"}
    custom_judge.meta.return_value = SimpleNamespace(id="custom-judge")

    providers = {
        "dedicated-comment": dedicated,
        "default-chat": default_chat,
        "custom-judge": custom_judge,
    }

    service = SimpleNamespace(
        configuration={
            "llm": {
                "comment_provider_id": "dedicated-comment",
                "comment_prompt": "be friendly",
                "comment_max_length": 100,
            }
        },
        sources=SimpleNamespace(
            read_external_source=AsyncMock(
                return_value={
                    "state": "available",
                    "revision": "rev-1",
                    "payload": {
                        "sender_id": "30003",
                        "content_completeness": "detail",
                        "origin": {"post_id": "p1"},
                        "reposts": [],
                    },
                }
            )
        ),
        context=SimpleNamespace(
            get_provider_by_id=lambda pid: providers.get(pid),
            get_using_provider_async=AsyncMock(return_value=default_chat),
            persona_manager=SimpleNamespace(
                get_persona=AsyncMock(return_value=SimpleNamespace(system_prompt="persona"))
            ),
        ),
    )
    actions = SimpleNamespace(service=service, _allowed=AsyncMock(return_value=True))
    drafts = HostQzoneDrafts(actions)
    event = _make_event()

    # With ONLY comment_provider_id set, ALL stages resolve to dedicated-comment
    for stage in ("decision", "judgment", "reasoning", "execution"):
        definition, prov = await drafts._definition(
            event, "30003/p1", "rev-1", stage=stage, include_continuity=False
        )
        assert definition["provider_id"] == "dedicated-comment"
        assert prov is dedicated

    # Explicit stage override still takes precedence
    service.configuration["llm"]["comment_judgment_provider_id"] = "custom-judge"
    def_j, prov_j = await drafts._definition(
        event, "30003/p1", "rev-1", stage="judgment", include_continuity=False
    )
    assert def_j["provider_id"] == "custom-judge"
    assert prov_j is custom_judge


@pytest.mark.asyncio
async def test_publication_run_replies_preserves_feed_reason_and_handles_detail_unavailable():
    pub = HostQzonePublication.__new__(HostQzonePublication)
    pub._can_generate = AsyncMock(return_value=True)
    pub.service = SimpleNamespace(
        configuration={"max_feed_limit": 20},
        feeds=SimpleNamespace(list=AsyncMock()),
    )
    pub.context = SimpleNamespace(
        sources=SimpleNamespace(
            read_external_source=AsyncMock(
                return_value={
                    "state": "available",
                    "revision": "r1",
                    "payload": {"origin": {"comments": []}},
                }
            )
        )
    )
    event = _make_event()

    # 1) Specific feed reason forwarded to PatrolFailure
    pub.service.feeds.list = AsyncMock(
        return_value=SimpleNamespace(
            content=[
                SimpleNamespace(
                    text=json.dumps({"state": "unavailable", "reason": "qzone_http_error"})
                )
            ]
        )
    )
    with pytest.raises(PatrolFailure) as err:
        await pub.run_replies(event, manual=False)
    assert "qzone_http_error=1" in str(err.value)

    # 2) Partial detail_unavailable with readable post does NOT fail patrol
    pub.service.feeds.list = AsyncMock(
        return_value=SimpleNamespace(
            content=[
                SimpleNamespace(
                    text=json.dumps(
                        {
                            "state": "partial",
                            "primary_source_ids": ["10001/p1"],
                            "unavailable_items": [
                                {"position": 1, "state": "detail_unavailable", "reason": "qzone_http_error"}
                            ],
                        }
                    )
                )
            ]
        )
    )
    outcome, count = await pub.run_replies(event, manual=False)
    assert outcome.state == "completed"
    assert count == 0

    # 3) Systemic detail_unavailable (0 readable posts) DOES fail patrol
    pub.service.feeds.list = AsyncMock(
        return_value=SimpleNamespace(
            content=[
                SimpleNamespace(
                    text=json.dumps(
                        {
                            "state": "partial",
                            "primary_source_ids": [],
                            "unavailable_items": [
                                {"position": 0, "state": "detail_unavailable", "reason": "qzone_http_error"}
                            ],
                        }
                    )
                )
            ]
        )
    )
    with pytest.raises(PatrolFailure) as err_sys:
        await pub.run_replies(event, manual=False)
    assert "detail_unavailable=1" in str(err_sys.value)


@pytest.mark.asyncio
async def test_video_upload_cover_genuine_lloc_conflict_still_raises(tmp_path):
    cover_file = tmp_path / "cover2.png"
    data = b"png2" * 8
    cover_file.write_bytes(data)
    resource = SimpleNamespace(path=cover_file, sha256=hashlib.sha256(data).hexdigest())

    async def disk(fn, *args):
        return fn(*args)

    account = QzoneAccount.bind("10001", "uin=o10001; p_skey=secret123")
    responses = [
        {"code": 0, "data": {"session": "s3", "slice_size": 1024}},
        {"code": 0, "data": {"lloc": "V1", "nested": {"lloc": "V2"}}},
    ]
    protocol = SimpleNamespace(
        account=account,
        _request=AsyncMock(side_effect=lambda *_a, **_kw: responses.pop(0)),
    )
    uploader = QzoneVideoUpload(protocol, disk)
    with pytest.raises(QzoneError) as err:
        await uploader.upload_cover(
            resource,
            width=100,
            height=100,
            origin_time=1700000000,
            client_key="job-conflict",
            authorize=AsyncMock(return_value=True),
        )
    assert str(err.value) == "qzone_video_resource_identity_conflict"
    assert err.value.uncertain is True


@pytest.mark.asyncio
async def test_service_read_returns_permission_denied_on_detail_fallback_revocation(
    monkeypatch,
):
    service, _ctx, _sources, _images, _visual = _make_service()
    await service.initialize()
    try:
        event = _make_event(bot_id="10001", sender_id="20002", message_id="m-perm-1")
        service._read_own_archive = AsyncMock(
            side_effect=AssertionError("archive fallback must not run on permission_denied")
        )

        async def deny_detail(_self, _author, _fid, *, authorize_fallback=None):
            raise QzoneError("permission_denied")

        monkeypatch.setattr(
            "astrbot.core.external_qzone.qzone_protocol.QzoneProtocol.detail",
            deny_detail,
        )
        res = await service._read(
            event,
            "10001",
            post_id="fid-1",
            prepare_media=False,
            allow_archive=True,
        )
        body = json.loads(res.content[0].text)
        assert body == {"state": "permission_denied"}
        service._read_own_archive.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_video_verify_public_propagates_permission_denied_immediately_without_retry():
    account = QzoneAccount.bind("10001", "uin=o10001; p_skey=secret123")
    detail_mock = AsyncMock(side_effect=QzoneError("permission_denied"))
    protocol = SimpleNamespace(account=account, detail=detail_mock, _request=AsyncMock())
    pub = QzoneVideoPublication(protocol, SimpleNamespace(_disk=AsyncMock()))
    pub._verify_retry_delay = 5.0  # Must NOT sleep or retry on permission_denied

    with pytest.raises(QzoneError) as err:
        await pub._verify_public("fid-1", "vid-1", authorize=AsyncMock(return_value=True))
    assert str(err.value) == "qzone_video_permission_changed"
    assert detail_mock.await_count == 1


@pytest.mark.asyncio
async def test_video_publish_accepts_dict_dimensions_from_source_images(tmp_path, monkeypatch):
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    cover_path = tmp_path / "cover.png"
    cover_path.write_bytes(b"cover")
    video_res = SimpleNamespace(path=video_path, sha256=hashlib.sha256(b"video").hexdigest())
    cover_res = SimpleNamespace(path=cover_path, sha256=hashlib.sha256(b"cover").hexdigest())

    async def fake_probe(_path, *, kind):
        return {
            "duration_ms": 5000,
            "container_format": "mov,mp4",
            "streams": [{"kind": "video", "width": 1280, "height": 720, "attached_picture": False}],
        }

    monkeypatch.setattr("astrbot.core.external_qzone.video_publish.probe_media", fake_probe)
    account = QzoneAccount.bind("10001", "uin=o10001; p_skey=secret123")

    async def fake_req(method, url, _bot, **kwargs):
        if "fcg_list_album_v3" in url:
            return {"code": 0, "data": {"albumList": [{"id": "pub1", "priv": 1}]}}
        if "emotion_cgi_publish_v6" in url:
            return {"code": 0, "data": {"tid": "fid-video-dict"}}
        if "video_get_info" in url:
            return {"code": 0, "data": {"vid": "vid-dict", "video_url": "https://v.invalid/v.mp4"}}
        raise QzoneError("qzone_request_rejected", uncertain=False)

    protocol = SimpleNamespace(
        account=account,
        _request=fake_req,
        detail=AsyncMock(return_value={"code": 0, "data": {"tid": "fid-video-dict"}}),
    )
    images = SimpleNamespace(
        root=tmp_path,
        action_resource=AsyncMock(return_value=cover_res),
        _disk=AsyncMock(return_value=(b"cover", "image/png", {"width": 640, "height": 360})),
        _read=MagicMock(),
    )
    pub = QzoneVideoPublication(protocol, images)
    pub._verify_retry_delay = 0
    pub.transfer.upload_video = AsyncMock(return_value={"vid": "vid-dict"})
    pub.transfer.upload_cover = AsyncMock(return_value={"id": "lloc-1", "url": "https://img.invalid/c.jpg"})

    res = await pub.publish(
        object(),
        video_res,
        content="dict dimensions test",
        claim="claim-dict",
        origin_time=1700000000,
        authorize=AsyncMock(return_value=True),
    )
    assert res["data"]["tid"] == "fid-video-dict"
    assert pub.transfer.upload_cover.await_args.kwargs["width"] == 640
    assert pub.transfer.upload_cover.await_args.kwargs["height"] == 360


