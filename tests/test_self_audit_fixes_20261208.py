import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiocqhttp.exceptions import ActionFailed
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.life import (
    _STATE_KEY,
    _load,
    _write,
    load_chat_life_inputs,
    save_life_state,
    sync_life_from_chat,
)
from astrbot.core.companion.participation import (
    DirectAdmission,
    GroupAdmission,
    GroupAdmissionCoordinator,
)
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.external_parser.arbitration import arbitrate
from astrbot.core.external_qzone.qzone_protocol import QzoneError
from astrbot.core.external_qzone.service import HostQzoneService
from astrbot.core.external_search import HostSearch
from astrbot.core.message.components import Image, Plain
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.source_files import OriginalFile, SourceFiles
from astrbot.core.source_images import OwnedImage, OwnedResource
from astrbot.core.utils.shared_reads import SharedReads

TZ = timezone(timedelta(hours=8))


class _StubEvent:
    def __init__(
        self,
        *,
        sender_id="100",
        group_id="900",
        self_id="999",
        message_id="m1",
        text="hi",
        components=None,
    ):
        self._sender_id = sender_id
        self._group_id = group_id
        self._self_id = self_id
        self._text = text
        self.message_str = text
        self._components = (
            list(components) if components is not None else ([Plain(text)] if text else [])
        )
        self._extras = {}
        self._stopped = False
        self.created_at = time.time()
        self.is_at_or_wake_command = False
        self.plugins_name = None
        self.unified_msg_origin = (
            f"default:{'GroupMessage' if group_id else 'FriendMessage'}:{group_id or sender_id}"
        )
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            group_id=group_id,
            self_id=self_id,
            sender=SimpleNamespace(user_id=sender_id, nickname="u"),
            message=self._components,
        )
        self.platform_meta = SimpleNamespace(name="aiocqhttp", id="default")

    def get_sender_id(self):
        return self._sender_id

    def get_group_id(self):
        return self._group_id

    def get_self_id(self):
        return self._self_id

    def get_platform_name(self):
        return "aiocqhttp"

    def get_platform_id(self):
        return "default"

    def is_private_chat(self):
        return not bool(self._group_id)

    def get_message_type(self):
        return (
            MessageType.GROUP_MESSAGE if self._group_id else MessageType.FRIEND_MESSAGE
        )

    def get_messages(self):
        return list(self._components)

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def is_stopped(self):
        return self._stopped

    def should_call_llm(self, _value=None):
        return None

    async def send_typing(self):
        return None

    async def stop_typing(self):
        return None

    async def send(self, _chain):
        return None


def _make_admission_owner(scope_str, monkeypatch=None):
    owner = SimpleNamespace(active=True)
    ctx = SimpleNamespace(
        companion_hooks=owner,
        sources=SimpleNamespace(_scope=lambda _e: scope_str),
        get_config=lambda **_kw: {"provider_settings": {"enable": True}},
    )
    owner.context = ctx
    handler = SimpleNamespace(bound_instance=SimpleNamespace(services=SimpleNamespace(hooks=owner)))
    if monkeypatch is not None:
        from astrbot.core.star.star_handler import star_handlers_registry

        monkeypatch.setattr(
            star_handlers_registry,
            "get_handlers_by_event_type",
            lambda *_a, **_kw: [handler],
        )
    return owner, ctx, handler


class _FakeDB:
    def __init__(self, factory):
        self._factory = factory

    def get_db(self):
        return self._factory()


@pytest.mark.asyncio
async def test_parser_arbitration_uses_shared_reads_scope(monkeypatch):
    from astrbot.core.external_parser import arbitration as arb_mod

    monkeypatch.setattr(arb_mod, "_sleep", AsyncMock())

    event = object.__new__(AiocqhttpMessageEvent)
    event.message_obj = SimpleNamespace(message_id="12345", group_id="821258664", self_id="100000002")
    event.platform_meta = SimpleNamespace(name="aiocqhttp", id="default")
    event.unified_msg_origin = "default:GroupMessage:821258664"
    voted = set()

    async def fake_bot_action(action, **kwargs):
        emoji = str(kwargs.get("emoji_id", ""))
        if action == "set_msg_emoji_like":
            voted.add(emoji)
            return {"status": "ok"}
        if action == "fetch_emoji_like":
            if emoji in voted:
                return {"emojiLikesList": [{"tinyId": "100000002"}]}
            return {"emojiLikesList": []}
        return {}

    event.bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_bot_action))
    event.get_group_id = lambda: "821258664"
    event.get_self_id = lambda: "100000002"

    prepared = PreparedCompanionInput(
        domain='["aiocqhttp","default","100000002","Gemini","GroupMessage","821258664"]',
        current_id="12345",
        sources=(
            PreparedSource(
                message_id="12345",
                revision="rev-1",
                sender_id="3372286194",
                mentions=(),
                text="",
            ),
        ),
    )
    settings = {"arbiter": True}
    reads = SharedReads()

    async def fake_run(_event, _prepared, _ns, _req, perform, **_kwargs):
        return await perform()

    parser = SimpleNamespace(
        reads=reads,
        sources=SimpleNamespace(
            _scope=lambda _e: '["aiocqhttp","default","100000002","GroupMessage","821258664"]',
            before_send=AsyncMock(),
            read=AsyncMock(
                return_value={
                    "state": "available",
                    "revision": "rev-1",
                    "source_kind": "platform_message",
                    "occurred_at": 1796700000,
                }
            ),
        ),
        actions=SimpleNamespace(run=AsyncMock(side_effect=fake_run)),
        _authorized=AsyncMock(return_value=prepared),
        _settings=lambda _e: settings,
    )
    result = await arbitrate(parser, event, settings)
    assert result == {"state": "selected"}
    await reads.close()


@pytest.mark.asyncio
async def test_external_search_read_uses_shared_reads_scope(monkeypatch, tmp_path):
    from astrbot.core import external_search as search_mod

    domain = '["aiocqhttp","default","100000002","Gemini","FriendMessage","100000001"]'
    observed = []

    class _FakeCompanion:
        def domain(self, _e):
            return domain

    class _FakeSources:
        def __init__(self):
            self.external_source_policies = {}

        def _scope(self, _e):
            return '["aiocqhttp","default","100000002","FriendMessage","100000001"]'

        async def observe_external_source(self, _e, namespace, sid, payload, **_kw):
            observed.append((namespace, sid, payload))
            return {"revision": "rev-s1"}

    img_path = tmp_path / "img.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\n")

    class _FakeImages:
        async def image(self, *_a, **_kw):
            return OwnedImage(
                path=img_path,
                sha256="a" * 64,
                media_type="image/png",
                width=1,
                height=1,
            )

        def _read(self, _path, _sha):
            return b"\x89PNG\r\n\x1a\n", "image/png", (1, 1)

        async def _disk(self, fn, *args):
            return fn(*args)

    context = SimpleNamespace(
        sources=_FakeSources(),
        companion=_FakeCompanion(),
        companion_images=_FakeImages(),
        companion_hooks=SimpleNamespace(active=True),
        companion_configuration={
            "capability_activation": {"search": True},
            "search": {"api_key": "k-test", "timeout": 10},
        },
    )
    search = HostSearch(context)
    search.initialize()

    prepared = PreparedCompanionInput(
        domain=domain,
        current_id="m1",
        sources=(
            PreparedSource(
                message_id="m1",
                revision="rev-1",
                sender_id="100000001",
                mentions=(),
                text="",
            ),
        ),
    )
    search._authorized = AsyncMock(return_value=prepared)
    monkeypatch.setattr(
        search_mod.SearchProtocol,
        "call",
        AsyncMock(
            return_value={
                "content": [
                    {"type": "text", "text": "ok"},
                    {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"},
                ]
            }
        ),
    )

    event = _StubEvent(group_id="")
    event.set_extra("_trace_persona_id", "Gemini")
    try:
        res = await search.read(event, "search", {"query": "weather"})
        data = json.loads(res.content[0].text)
        assert data["state"] == "available"
        assert len(observed) == 1
        assert len(res.content) == 2
        assert res.content_sources[1][0].positions == (0,)
    finally:
        await search.close()


@pytest.mark.asyncio
async def test_source_files_extract_uses_shared_reads_scope(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    db = _FakeDB(factory)

    domain = '["aiocqhttp","default","100000002","Gemini","FriendMessage","100000001"]'
    f = tmp_path / "sample.txt"
    f.write_text("hello", encoding="utf-8")

    import hashlib

    sha = hashlib.sha256(b"hello").hexdigest()
    encoded = json.dumps(
        {"route": "moonshotai", "sha256": sha, "name": "sample.txt"},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    fp = hashlib.sha256(encoded.encode()).hexdigest()
    sig = hashlib.sha256(b"msh-key").hexdigest()

    async with db.get_db() as session:
        session.add(
            ExternalActionJob(
                job_id="job-1",
                account="acct-1",
                namespace="file_extract_upload",
                domain=domain,
                fingerprint=fp,
                source_refs="[]",
                request="{}",
                claim_token="tok-1",
                state="acknowledged",
                receipt=json.dumps(
                    {"key_sig": sig, "file_id": "f-1", "extracted_text": "extracted ok"}
                ),
                created_at=1.0,
                updated_at=1.0,
            )
        )
        await session.commit()

    context = SimpleNamespace(
        sources=SimpleNamespace(
            database=db,
            current_revision=AsyncMock(return_value="rev-1"),
        ),
        companion=SimpleNamespace(domain=lambda _e: domain),
        companion_actions=SimpleNamespace(_closed=False, _account=lambda _e: "acct-1"),
        companion_images=SimpleNamespace(),
        companion_hooks=SimpleNamespace(active=True),
    )
    sf = SourceFiles(
        context,
        actions=context.companion_actions,
        images=context.companion_images,
    )
    context.companion_files = sf

    original = OriginalFile(
        source_id="m1",
        revision="rev-1",
        position=0,
        name="sample.txt",
        resource=OwnedResource(
            path=f,
            sha256=sha,
            size=5,
            media_type="text/plain",
            file_signature="sig-1",
        ),
    )
    prepared = PreparedCompanionInput(
        domain=domain,
        current_id="m1",
        sources=(
            PreparedSource(
                message_id="m1",
                revision="rev-1",
                sender_id="100000001",
                mentions=(),
                text="",
            ),
        ),
    )
    event = _StubEvent(group_id="")
    try:
        text = await sf._extract(event, prepared, original, domain, "msh-key", "moonshotai")
        assert text == "extracted ok"
    finally:
        await sf.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_wait_for_burst_works_after_start_and_captionless_image(monkeypatch):
    from astrbot.core.companion import participation as part_mod

    monkeypatch.setattr(part_mod, "_QUIET_SECONDS", 0.12)
    monkeypatch.setattr(part_mod, "_BURST_MAX_SECONDS", 0.6)
    monkeypatch.setattr(part_mod, "_FRAGMENT_QUIET_SECONDS", 0.30)
    monkeypatch.setattr(part_mod, "_FRAGMENT_BURST_MAX_SECONDS", 0.8)

    coord = GroupAdmissionCoordinator()
    scope = '["aiocqhttp","default","999","GroupMessage","900"]'
    owner, _ctx, _handler = _make_admission_owner(scope, monkeypatch)
    e1 = _StubEvent(
        sender_id="100",
        group_id="900",
        message_id="m1",
        text="",
        components=[Image(file="a.png")],
    )
    e1.set_extra(
        "_companion_group_admission",
        GroupAdmission(owner, scope, e1.unified_msg_origin, "m1", "r1"),
    )
    coord.add(e1)
    started = asyncio.get_running_loop().time()
    burst_task = asyncio.ensure_future(coord.wait_for_burst(e1, started_at=started))
    # Mirror internal.py: start(e1) runs synchronously BEFORE burst_task gets its first turn.
    coord.start(e1)

    async def send_followup():
        await asyncio.sleep(0.18)
        e2 = _StubEvent(
            sender_id="100",
            group_id="900",
            message_id="m2",
            text="这是刚才拍的",
        )
        e2.set_extra(
            "_companion_group_admission",
            GroupAdmission(owner, scope, e2.unified_msg_origin, "m2", "r2"),
        )
        coord.add(e2)
        return e2

    followup_task = asyncio.create_task(send_followup())
    await burst_task
    e2 = await followup_task
    elapsed = asyncio.get_running_loop().time() - started
    # Because e1 is a captionless image (fragment grace=0.30s), burst_task MUST NOT exit at 0ms
    # or 0.12s; it waits for e2 at 0.18s and then quiet (0.12s) -> ~0.30s.
    assert elapsed >= 0.25
    claimed = coord.claim_all_pending(e1)
    assert claimed == (e2,)


@pytest.mark.asyncio
async def test_wait_for_burst_wakes_immediately_on_close(monkeypatch):
    from astrbot.core.companion import participation as part_mod

    monkeypatch.setattr(part_mod, "_QUIET_SECONDS", 2.0)
    monkeypatch.setattr(part_mod, "_BURST_MAX_SECONDS", 5.0)
    coord = GroupAdmissionCoordinator()
    scope = '["aiocqhttp","default","999","FriendMessage","100"]'
    owner, _ctx, handler = _make_admission_owner(scope, monkeypatch)
    e1 = _StubEvent(sender_id="100", group_id="", message_id="m1", text="hi")
    e1.set_extra(
        "_companion_direct_admission",
        DirectAdmission(owner, scope, e1.unified_msg_origin, "m1", "r1", "100", handler),
    )
    coord.add(e1)
    started = asyncio.get_running_loop().time()
    t = asyncio.create_task(coord.wait_for_burst(e1, started_at=started))
    await asyncio.sleep(0.05)
    coord.close()
    await asyncio.wait_for(t, timeout=0.5)


@pytest.mark.asyncio
async def test_private_window_updates_never_leak_into_group_state():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    db = _FakeDB(factory)

    config = {
        "identity": {"enabled": True, "owner_ids": ["100"]},
        "proactive": {"life_enabled": True, "life_inject_into_chat": True},
    }
    t0 = datetime(2026, 12, 8, 10, 32, tzinfo=TZ)
    t1 = datetime(2026, 12, 8, 11, 8, tzinfo=TZ)
    t2 = datetime(2026, 12, 8, 11, 24, tzinfo=TZ)
    t3 = datetime(2026, 12, 8, 11, 30, tzinfo=TZ)

    await save_life_state(
        db,
        {
            "location": "家里卫生间与厨房",
            "current_activity": "起床洗漱并准备早午饭",
            "mood": "清醒、慵懒",
            "scene_note": "上午十点半准备早午饭",
            "updated_at": t0.isoformat(),
        },
    )
    async with db.get_db() as session:
        head, payload = await _load(session, _STATE_KEY)
        payload["autonomous_fields"] = {
            k: t0.timestamp() for k in payload.get("autonomous_fields", {})
        }
        _write(session, _STATE_KEY, head, payload, t0.timestamp())
        await session.commit()

    group_evt = _StubEvent(sender_id="200", group_id="655127877", self_id="100000002")
    group_evt.set_extra("_trace_persona_id", "Gemini")
    owner_evt = _StubEvent(sender_id="100", group_id="", self_id="100000002")
    owner_evt.set_extra("_trace_persona_id", "Gemini")
    friend_evt = _StubEvent(sender_id="200", group_id="", self_id="100000002")
    friend_evt.set_extra("_trace_persona_id", "Gemini")

    await sync_life_from_chat(
        db,
        config,
        life_update={"scene_note": "十一点出头去准备早午饭"},
        is_owner_private=False,
        event=group_evt,
        now=t1,
    )
    _, observed = await load_chat_life_inputs(db, config, event=group_evt, now=t1)
    assert observed["location"] == "家里卫生间与厨房"
    assert observed["current_activity"] == "起床洗漱并准备早午饭"
    assert observed["scene_note"] == "十一点出头去准备早午饭"
    await sync_life_from_chat(
        db,
        config,
        life_update={
            "location": "家里客厅",
            "current_activity": "窝在主人旁边等KFC外卖",
            "mood": "期待、暖呼呼",
            "scene_note": "和主人窝在客厅等KFC外卖",
        },
        is_owner_private=True,
        event=owner_evt,
        now=t2,
    )
    await sync_life_from_chat(
        db,
        config,
        life_update={
            "location": "朋友秘密地点",
            "current_activity": "朋友秘密活动",
            "mood": "朋友秘密心情",
        },
        is_owner_private=False,
        event=friend_evt,
        now=t2,
    )

    group_ctx, group_state = await load_chat_life_inputs(
        db, config, event=group_evt, now=t3
    )
    # The later private move retires the public scene without disclosing its replacement.
    assert group_state["location"] == ""
    assert group_state["current_activity"] == ""
    assert group_state["scene_note"] == ""
    assert group_state["mood"] == "清醒、慵懒"
    for detail in (
        "家里卫生间与厨房",
        "起床洗漱并准备早午饭",
        "家里客厅",
        "期待、暖呼呼",
        "朋友秘密",
    ):
        assert detail not in group_ctx
    assert "和主人窝在客厅等KFC外卖" not in group_ctx
    assert "朋友秘密" not in group_ctx

    friend_ctx, friend_state = await load_chat_life_inputs(
        db, config, event=friend_evt, now=t3
    )
    assert friend_state["location"] == "朋友秘密地点"
    assert friend_state["current_activity"] == "朋友秘密活动"
    assert friend_state["mood"] == "朋友秘密心情"
    assert "和主人窝在客厅等KFC外卖" not in friend_ctx

    owner_ctx, owner_state = await load_chat_life_inputs(
        db, config, event=owner_evt, now=t3
    )
    assert owner_state["scene_note"] == "和主人窝在客厅等KFC外卖"
    assert "和主人窝在客厅等KFC外卖" in owner_ctx
    assert owner_state["updated_at"].startswith("2026-12-08T11:24:00")
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("updated_field", ["current_activity", "location"])
async def test_newer_autonomous_activity_clears_stale_scene_note(updated_field):
    from astrbot.core.companion.life import (
        _chat_life_key,
        _read_live_life_state_with_stamps,
        _read_window_live_state,
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    db = _FakeDB(factory)
    config = {
        "identity": {"enabled": True, "owner_ids": ["100"]},
        "proactive": {"life_enabled": True, "life_inject_into_chat": True},
    }
    t0 = datetime(2026, 12, 8, 10, 32, tzinfo=TZ)
    t1 = datetime(2026, 12, 8, 11, 8, tzinfo=TZ)
    t2 = datetime(2026, 12, 8, 11, 24, tzinfo=TZ)
    t3 = datetime(2026, 12, 8, 11, 30, tzinfo=TZ)

    await save_life_state(
        db,
        {
            "location": "家里卫生间与厨房",
            "current_activity": "起床洗漱并准备早午饭",
            "scene_note": "上午十点半准备早午饭",
            "updated_at": t0.isoformat(),
        },
    )
    group_evt = _StubEvent(sender_id="200", group_id="655127877", self_id="100000002")
    group_evt.set_extra("_trace_persona_id", "Gemini")
    await sync_life_from_chat(
        db,
        config,
        life_update={"scene_note": "十一点出头去准备早午饭"},
        is_owner_private=False,
        event=group_evt,
        now=t1,
    )
    async with db.get_db() as session:
        head, payload = await _load(session, _STATE_KEY)
        payload[updated_field] = "新的公共活动"
        payload["autonomous_fields"][updated_field] = t2.timestamp()
        _write(session, _STATE_KEY, head, payload, t2.timestamp())
        _, overlay = await _load(session, _chat_life_key(group_evt, None))
        await session.commit()
        public, _ = await _read_live_life_state_with_stamps(session, now=t3)
        window = await _read_window_live_state(
            session, payload, overlay, owner_private=False, now=t3
        )
    assert public["scene_note"] == ""
    assert window["scene_note"] == ""
    await engine.dispose()


@pytest.mark.asyncio
async def test_qzone_account_wraps_onebot_action_failed_as_qzone_error():
    domain = '["aiocqhttp","default","100000002","Gemini","FriendMessage","100000002"]'
    sources = SimpleNamespace(external_source_policies={}, database=None)
    images = SimpleNamespace(sources=sources, _closed=False)
    context = SimpleNamespace(
        sources=sources,
        companion=SimpleNamespace(domain=lambda _e: domain),
        companion_images=images,
        companion_configuration={
            "cookies_str": "",
            "qzone": {
                "cookies_str": "",
                "auto_bind_cookie": True,
                "cookie_domain": "user.qzone.qq.com",
                "timeout": 15.0,
            },
        },
    )
    context.companion_visual = SimpleNamespace(
        context=context, images=images, _closed=False
    )
    svc = HostQzoneService(context)
    await svc.initialize()
    event = _StubEvent(sender_id="100000002", group_id="", self_id="100000002")
    event.bot = SimpleNamespace(
        call_action=AsyncMock(
            side_effect=ActionFailed(100)
        )
    )
    try:
        with pytest.raises(QzoneError, match="qzone_credentials_unavailable"):
            await svc.account(event)
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_internal_direct_burst_merges_and_passive_group_cancels_burst(monkeypatch):
    from astrbot.core.astr_main_agent import MainAgentBuildConfig
    from astrbot.core.companion import participation as part_mod
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal

    monkeypatch.setattr(part_mod, "_QUIET_SECONDS", 0.15)
    monkeypatch.setattr(part_mod, "_BURST_MAX_SECONDS", 0.5)
    monkeypatch.setattr(part_mod, "_FRAGMENT_QUIET_SECONDS", 0.25)
    monkeypatch.setattr(part_mod, "_FRAGMENT_BURST_MAX_SECONDS", 0.6)

    coord = GroupAdmissionCoordinator()
    journal = SimpleNamespace(
        accept=AsyncMock(return_value="accepted"),
        followup=AsyncMock(return_value=None),
        settle_passive_group=AsyncMock(return_value=True),
    )
    scope_priv = '["aiocqhttp","default","999","FriendMessage","100"]'
    scope_grp = '["aiocqhttp","default","999","GroupMessage","900"]'
    hooks, ctx, handler = _make_admission_owner(scope_priv, monkeypatch)
    ctx.sources._scope = lambda ev: scope_grp if ev.get_group_id() else scope_priv
    hooks.group_coordinator = coord
    hooks.input_journal = journal

    async def admit_direct(ev):
        adm = ev.get_extra("_companion_direct_admission")
        if adm is None:
            adm = DirectAdmission(
                hooks,
                scope_priv,
                ev.unified_msg_origin,
                ev.message_obj.message_id,
                "r1",
                "100",
                handler,
            )
            ev.set_extra("_companion_direct_admission", adm)
        return adm

    hooks.admit_direct = admit_direct
    hooks.admit_group = AsyncMock(return_value=True)

    seen_pending = []

    async def fake_build_main_agent(*, event, **_kwargs):
        seen_pending.append(
            [item.message_obj.message_id for item, _ in (event.get_extra("_companion_group_pending_inputs") or ())]
        )
        return None

    monkeypatch.setattr(internal, "build_main_agent", fake_build_main_agent)
    monkeypatch.setattr(internal, "stop_changed_model_runs", AsyncMock())
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal.SessionServiceManager,
        "should_process_llm_request",
        AsyncMock(return_value=True),
    )

    stage = internal.InternalAgentSubStage()
    stage.main_agent_cfg = MainAgentBuildConfig(tool_call_timeout=30)
    stage.streaming_response, stage.show_reasoning = True, False
    stage.ctx = SimpleNamespace(
        plugin_manager=SimpleNamespace(context=ctx)
    )

    e1 = _StubEvent(sender_id="100", group_id="", message_id="dm1", text="猫猫")
    e1.is_at_or_wake_command = True
    e2 = _StubEvent(sender_id="100", group_id="", message_id="dm2", text="点了个外卖")
    e2.is_at_or_wake_command = True

    async def run_ev(ev):
        return [f async for f in stage.process(ev, "")]

    t1 = asyncio.create_task(run_ev(e1))
    await asyncio.sleep(0.05)
    t2 = asyncio.create_task(run_ev(e2))
    await asyncio.gather(t1, t2)
    # dm1 waited in direct wait_for_burst and claimed dm2 before build_main_agent;
    # since fake_build_main_agent returned None (started=False), finish() cleanly
    # released dm2 so it was not dropped.
    assert seen_pending == [["dm2"], []]

    # Passive group turn with fast join=False cancels burst immediately without full quiet wait.
    monkeypatch.setattr(part_mod, "_QUIET_SECONDS", 2.0)
    monkeypatch.setattr(part_mod, "_BURST_MAX_SECONDS", 5.0)
    monkeypatch.setattr(part_mod, "should_join_group", AsyncMock(return_value=False))
    g1 = _StubEvent(sender_id="200", group_id="900", message_id="gm1", text="哈哈")
    g_adm = GroupAdmission(
        hooks, '["aiocqhttp","default","999","GroupMessage","900"]', g1.unified_msg_origin, "gm1", "r1"
    )
    g1.set_extra("_companion_group_admission", g_adm)
    started = asyncio.get_running_loop().time()
    await run_ev(g1)
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed < 0.5
    assert journal.settle_passive_group.await_count == 1


@pytest.mark.asyncio
async def test_parser_background_error_logs_leaf_location(monkeypatch):
    from astrbot.core.external_parser import service as svc_mod
    from astrbot.core.utils import active_event_registry as aer_mod

    logged = []
    monkeypatch.setattr(
        svc_mod.logger,
        "error",
        lambda msg, *args: logged.append(msg % args if args else msg),
    )
    monkeypatch.setattr(
        svc_mod, "prepare_command_input", AsyncMock(return_value=SimpleNamespace())
    )
    monkeypatch.setattr(
        aer_mod.active_event_registry,
        "register_background_task",
        lambda *_a, **_kw: None,
    )

    async def boom(*_a, **_kw):
        raise RuntimeError("sensitive_secret_should_not_appear")

    ctx = SimpleNamespace(
        sources=SimpleNamespace(
            external_source_policies={},
            _scope=lambda _e: '["aiocqhttp","default","999","GroupMessage","900"]',
        ),
        companion_actions=SimpleNamespace(),
        companion_images=SimpleNamespace(),
        companion_hooks=SimpleNamespace(),
        companion_configuration={
            "capability_activation": {"parser": True},
            "parser": {
                "arbiter": True,
                "parsers_template": [
                    {"__template_key": "bilibili", "enable": True}
                ],
            },
        },
    )
    parser = svc_mod.HostParser(ctx)
    parser.initialize()
    monkeypatch.setattr(svc_mod, "arbitrate", boom)
    parser._route = AsyncMock(return_value=(object(), object(), object(), {}))

    ev = _StubEvent(
        sender_id="200",
        group_id="900",
        message_id="pm1",
        text="https://www.bilibili.com/video/BV1Wz1tzJEhp/",
    )
    ev.get_extra = lambda k=None, d=None: (
        dict(ev._extras) if k is None else ev._extras.get(k, d)
    )

    try:
        scheduled = await parser.observe(ev)
        assert scheduled is True
        job = ev.get_extra("parser_auto_job")
        assert job is not None
        with pytest.raises(RuntimeError):
            await job["task"]
        await asyncio.sleep(0)
        assert len(logged) == 1
        assert "RuntimeError at test_self_audit_fixes_20261208.py:boom:" in logged[0]
        assert "sensitive_secret_should_not_appear" not in logged[0]
    finally:
        await parser.close()
