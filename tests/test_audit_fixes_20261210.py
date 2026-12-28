import asyncio
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from astrbot.core import companion_hooks
from astrbot.core.agent.message import SourceReference
from astrbot.core.companion.evidence import (
    PreparedCompanionInput,
    PreparedSource,
    format_companion_evidence_memo,
    private_turn_context,
)
from astrbot.core.companion.memory_references import RESUME_KIND, MemoryReferences
from astrbot.core.companion.soul.mood_physics import MoodPhysicsEngine, MoodVector
from astrbot.core.exceptions import NativeInputRecalled
from astrbot.core.platform.sources.aiocqhttp import aiocqhttp_message_event
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_angel_eye.services import qq_history_service as history
from data.plugins.astrbot_plugin_angel_eye.services.history_repository import (
    HistoryRepository,
    InsertResult,
    SyncState,
)
from data.plugins.astrbot_plugin_angel_eye.tools import qq_history_tool
from data.plugins.astrbot_plugin_qq_profile_fetcher.main import _read_profile

try:
    from data.plugins.astrbot_plugin_gemini_reborn.params import (
        ProviderOverrideManager,
    )

    _HAS_GEMINI_REBORN = True
except ModuleNotFoundError:
    ProviderOverrideManager = None  # type: ignore[assignment]
    _HAS_GEMINI_REBORN = False

try:
    from data.plugins.astrbot_plugin_listen_music.core import bilibili, media
    from data.plugins.astrbot_plugin_listen_music.core.models import ResolvedAudio

    _HAS_LISTEN_MUSIC = True
except ModuleNotFoundError:
    bilibili = None  # type: ignore[assignment]
    media = None  # type: ignore[assignment]
    ResolvedAudio = None  # type: ignore[assignment]
    _HAS_LISTEN_MUSIC = False

CDN_URL = "https://audio.bilivideo.com/a.mp4"
UNSAFE_URLS = (
    "http://audio.bilivideo.com/a.mp4",
    "https://127.0.0.1/a.mp4",
    "https://192.168.1.1/a.mp4",
    "https://bilivideo.com.example.invalid/a.mp4",
)


@pytest.mark.asyncio
async def test_owner_message_decays_old_mood_before_applying_deltas():
    previous = MoodVector(
        owner_fatigue_est=0.94, pout_level=0.88, last_updated_ts=1, last_owner_msg_ts=1
    ).to_dict()
    store = SimpleNamespace(
        get_mood_state=AsyncMock(return_value=previous),
        save_mood_state=AsyncMock(side_effect=lambda state: state),
    )
    now = 1 + 24 * 3600
    state = await MoodPhysicsEngine(store).on_owner_message(
        persona_id="cat", message_text="别打扰，我累了", now_ts=now
    )

    assert state["owner_fatigue_est"] == pytest.approx(0.94 * math.exp(-12) + 0.305)
    assert state["pout_level"] == pytest.approx(0.08)
    assert state["last_updated_ts"] == state["last_owner_msg_ts"] == now
    store.save_mood_state.assert_awaited_once_with(state)


def read_transaction():
    transaction = MagicMock()
    transaction.__aenter__.return_value = SimpleNamespace(execute=AsyncMock())
    return transaction


@pytest.mark.asyncio
async def test_dialogue_impressions_follow_real_speakers_and_authorized_sources():
    from astrbot.core.companion.reflections import read_domain_reflections

    rows = []
    sources = {}
    for i, speaker in enumerate(
        ("other", "other", "third", "peer", "peer", "peer", "peer")
    ):
        mid = str(i)
        row = SimpleNamespace(entry_id=mid, revision=1, created_at=100 - i)
        payload = {
            "scope": "room",
            "text": f"thought-{mid}",
            "mode": "autonomous" if i == 5 else "current",
        }
        refs = [{"message_id": mid, "revision": "r"}]
        rows.append((None, row, payload, refs))
        sources[(mid, "r")] = {
            "state": "unavailable" if i == 4 else "available",
            "sender_id": speaker,
            "source_kind": "platform_message",
            "text": f"quote-{mid}",
        }
    authority = SimpleNamespace(
        context=SimpleNamespace(companion_configuration={}),
        domain=lambda event: "domain",
        database=SimpleNamespace(get_db=read_transaction),
        sources=SimpleNamespace(
            _scope=lambda event: "room",
            read_many_in_session=AsyncMock(return_value=sources),
        ),
        _authorized_records=AsyncMock(return_value=rows),
    )
    event = SimpleNamespace(
        get_sender_id=lambda: "peer",
        get_self_id=lambda: "bot",
        get_group_id=lambda: "room",
        get_platform_name=lambda: "aiocqhttp",
    )
    result = await read_domain_reflections(
        authority, event, for_dialogue=True, include_total=False, limit=3
    )
    assert [r["message_id"] for r in result["source_refs"]] == ["0", "3", "6"]
    memo = format_companion_evidence_memo({"recent_reflections": result["reflections"]})
    assert "另一位群友(other)" in memo and "quote-0" not in memo
    assert "当前发言者(peer)" in memo and "quote-3" in memo
    assert "thought-4" not in memo and "thought-5" not in memo
    result = await read_domain_reflections(authority, event, limit=2)
    assert result["total"] == 7
    assert all("trigger" not in item for item in result["reflections"])
    authority.sources.read_many_in_session.assert_awaited_once()
    event.get_group_id = lambda: ""
    rows[3][3].append({"message_id": "0", "revision": "r"})
    private = await read_domain_reflections(
        authority, event, for_dialogue=True, include_total=False, limit=3
    )
    assert [r["message_id"] for r in private["source_refs"]] == ["6"]


def test_brief_social_exchange_notices_repeated_long_replies():
    peer = {"role": "user", "content": "你好"}
    long = {
        "role": "assistant",
        "content": "刚刚在忙自己的事情。\n\n有什么我能帮忙的吗？",
    }
    current = PreparedSource("id", "rev", "peer", (), "嗯")
    assert "连续展开" in private_turn_context(current, [peer, long, peer, long])
    assert "连续展开" not in private_turn_context(current, [peer, long])


@pytest.mark.parametrize("owner", [True, False, None])
def test_relationship_uses_authenticated_actor(owner):
    actor = {} if owner is None else {"configured_owner": owner}
    participants = {"sender_id": "123", "actors": {"123": actor}}
    memo = format_companion_evidence_memo({"participants": participants})
    assert ("当前发言者是主人" in memo) is (owner is True)
    assert "熟悉程度" not in memo
    assert ("当前发言者身份=非主人" in memo) is (owner is False)
    if owner is None:
        assert "主人" not in memo


def test_private_turn_cues_are_scoped_to_visible_dialogue():
    def source(text, **kwargs):
        return PreparedSource("id", "rev", "peer", (), text, **kwargs)

    notice = source("我们已成功添加为好友，现在可以开始聊天啦～")
    assert "可能自动发出" in private_turn_context(notice, [], onebot=True)
    assert not private_turn_context(notice, [])
    turns = [
        {"role": "user", "content": [{"type": "text", "text": "你好啊"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "think", "think": "hidden"},
                {"type": "text", "text": "吃饭了吗？"},
            ],
        },
    ]
    cue = private_turn_context(source("？"), turns)
    assert "只有标点" in cue and "已问过问题" in cue
    turns[-1]["content"][-1]["text"] += "\n\n我刚吃过。"
    assert "已问过问题" in private_turn_context(source("你好啊"), turns)
    assert "重复" in private_turn_context(source("你好啊"), turns)
    assert "重复" not in private_turn_context(source("你好"), turns)
    assert not private_turn_context(source("？", image_positions=(0,)), turns)
    assert not private_turn_context(source("？", reply_to=("id",)), turns)
    turns[-1]["content"].pop()
    assert not private_turn_context(source("？"), turns)


def test_friend_notice_and_question_streak_use_adjacent_visible_messages():
    notice = {"role": "user", "content": "我们已成功添加为好友，现在可以开始聊天啦～"}
    first = {"role": "assistant", "content": "找我有事吗？"}
    peer = {"role": "user", "content": "？"}
    second = {"role": "assistant", "content": "怎么了？\n\n我在做饭。"}
    current = PreparedSource("id", "rev", "peer", (), "你好啊")
    assert "好友通知" in private_turn_context(current, [notice], onebot=True)
    assert "先开了口" in private_turn_context(current, [notice, first], onebot=True)
    assert "好友通知" not in private_turn_context(current, [notice, first])
    turns = [notice, first, peer, second]
    cue = private_turn_context(current, turns, onebot=True)
    assert "连续两轮" in cue and "好友通知" not in cue
    transient = [
        {"role": role, "content": "temporary", "_no_save": True}
        for role in ("user", "assistant") * 2
    ]
    mixed = turns + transient
    assert private_turn_context(current, mixed, onebot=True) == cue
    assert mixed == turns + transient
    assert not private_turn_context(current, transient, onebot=True)
    first["content"] = [{"type": "think", "think": "找我有事吗？"}]
    assert "连续两轮" not in private_turn_context(current, turns, onebot=True)
    assert not private_turn_context(current, [*turns, {"role": "tool", "content": "?"}])


@pytest.mark.parametrize("sender", ["123", "456"])
@pytest.mark.asyncio
async def test_group_rest_and_loop_rules_apply_to_everyone(sender, monkeypatch):
    from astrbot.core.companion import participation

    ctx = SimpleNamespace(
        companion_configuration={
            "identity": {"owner_ids": ["123"]},
            "capability_activation": {"identity": True},
        },
        sources=SimpleNamespace(),
    )
    event = SimpleNamespace(get_group_id=lambda: "room", get_self_id=lambda: "bot")
    admission = SimpleNamespace(
        owner=SimpleNamespace(context=ctx),
        actor_id=sender,
        scope="room",
        source_id="poke",
    )
    monkeypatch.setattr(
        participation, "_resolve_local_now", lambda *_: Mock(timestamp=lambda: 30)
    )
    resting = AsyncMock(return_value=True)
    monkeypatch.setattr(participation, "_is_cat_resting_for_group_poke", resting)
    assert not await participation.should_join_group_poke(event, admission)
    resting.assert_awaited_once()
    msg = {
        "source_kind": "platform_message",
        "sender_id": sender,
        "text": "echo message",
    }
    own = {**msg, "sender_id": "bot", "source_kind": "protocol_accepted"}
    visible = [(("m", "1"), msg), (("r", "1"), own)]
    assert participation._is_self_echo_batch(visible, 2, [msg], "bot")
    assert participation._consecutive_bot_exchange_rounds(visible, 2, [msg], "bot") == 1
    addressed = {**msg, "mentions": ["bot"]}
    assert not participation._is_self_echo_batch(visible, 2, [addressed], "bot")
    assert participation._consecutive_bot_exchange_rounds(visible, 2, [addressed], "bot") == 0


@pytest.fixture
def memory_turn(monkeypatch):
    extras = {"_trace_persona_id": "cat"}

    class _WeakEvent(SimpleNamespace):
        __hash__ = object.__hash__
        __eq__ = object.__eq__

    event = _WeakEvent(
        get_extra=extras.get,
        set_extra=extras.__setitem__,
        get_sender_id=lambda: "owner",
        get_sender_name=lambda: "owner",
        get_self_id=lambda: "bot-1",
        get_messages=lambda: [],
        get_message_str=lambda: "hello",
        get_group_id=lambda: "",
        unified_msg_origin="test:FriendMessage:owner",
    )
    prepared = PreparedCompanionInput("test-domain", "trigger", ())
    extras["_companion_prepared"] = prepared
    database = SimpleNamespace(get_db=Mock(side_effect=read_transaction))
    source_ref = SourceReference(
        scope="scope", persona_id="cat", namespace="core_memory", source_id="core", revision="1"
    )
    sources = SimpleNamespace(
        _scope=Mock(return_value="scope"),
        database=database,
        share_source_validation_rows=Mock(),
        external_revision_access_in_session=AsyncMock(return_value={source_ref: True}),
    )
    memory = {"memory_id": "stale", "revision": 1, "text": "stale private evidence"}
    core = {
        "id": "core",
        "memory_id": "core",
        "revision": 1,
        "label": "core",
        "content": "retained evidence",
        "summary": "retained evidence",
        "text": "retained evidence",
        "source_refs": (),
    }
    authority = SimpleNamespace(
        domain=lambda _event: "test-domain",
        database=database,
        prepare=AsyncMock(return_value=prepared),
        prepare_input=AsyncMock(return_value=prepared),
        recall=AsyncMock(return_value=[memory]),
        affect=AsyncMock(return_value={}),
        read_recent_diaries=AsyncMock(return_value=[]),
        interruptions=AsyncMock(return_value=[]),
        core=SimpleNamespace(blocks=AsyncMock(return_value=[core])),
        dossier=SimpleNamespace(injected_view=AsyncMock(return_value=None)),
        _feedback_transaction=Mock(side_effect=lambda *args, **kwargs: read_transaction()),
    )
    context = SimpleNamespace(
        companion=authority, sources=sources, get_config=lambda _: {}
    )
    references = MemoryReferences(context)
    context.companion_memory_references = references

    async def issue(event, rows, *, kind, verify):
        assert not verify
        if not rows:
            return ()
        if kind == "core_memory":
            return (source_ref,)
        raise ValueError("selected memory is stale")

    async def collect_specs(event, memories, *, kind, prepared, domain, grant_source):
        return await references._issue(event, memories, kind=kind, verify=False)

    monkeypatch.setattr(references, "_issue", AsyncMock(side_effect=issue))
    monkeypatch.setattr(references, "_collect_specs", collect_specs)
    monkeypatch.setattr(references, "current", lambda _: True)
    monkeypatch.setattr(companion_hooks, "load_chat_life_inputs", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(companion_hooks, "participant_context", lambda *args, **kwargs: {})
    monkeypatch.setattr(companion_hooks.HostSpeech, "configured_for", AsyncMock(return_value=None))
    return context, event, extras, memory, core, source_ref


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "group, trigger, enabled",
    [
        ("", "source_message", True),
        ("group", "source_message", False),
        ("", "configured_intention", False),
        ("", "platform_action", False),
    ],
)
async def test_persona_and_private_dialogue(
    memory_turn, monkeypatch, group, trigger, enabled
):
    context, event, extras, *_ = memory_turn
    event.get_group_id = lambda: group
    event.get_platform_name = lambda: "aiocqhttp"
    source = PreparedSource(
        "trigger", "rev", "peer", (), "我们已成功添加为好友，现在可以开始聊天啦～"
    )
    prepared = PreparedCompanionInput("test-domain", "trigger", (source,))
    extras["_companion_prepared"] = prepared
    context.companion.prepare.return_value = prepared
    context.companion.prepare_input.return_value = prepared
    monkeypatch.setattr(
        companion_hooks,
        "participant_context",
        lambda *a, **k: {"trigger_kind": trigger},
    )
    request = ProviderRequest(
        conversation=SimpleNamespace(history=[]), system_prompt="unique persona"
    )
    await companion_hooks.CompanionHooks(context)._prepare(
        event, request, asyncio.Event(), ()
    )
    assert request.system_prompt.count("unique persona") == 1
    assert ("[Conversation]" in request.system_prompt) is (trigger == "source_message")
    assert ("身份核验" in request.system_prompt) is (
        trigger == "source_message"
    )
    assert "[Private conversation]" not in request.system_prompt
    assert ("可能自动发出" in request.extra_user_content_parts[-1].text) is enabled
    assert "[Reply channel]" in request.system_prompt


@pytest.mark.asyncio
async def test_companion_turn_omits_rejected_optional_category(memory_turn):
    context, event, extras, _, core, source_ref = memory_turn
    request = ProviderRequest(conversation=SimpleNamespace(history=[]))

    await companion_hooks.CompanionHooks(context)._prepare(event, request, asyncio.Event(), ())

    evidence = extras["_companion_evidence_data"]
    assert "memory" not in evidence
    assert evidence["core_memory"] == [core]
    assert extras["_companion_injection_sources"][2] == (source_ref,)
    memo = request.extra_user_content_parts[-1].text
    assert "retained evidence" in memo
    assert "stale private evidence" not in memo
    context.companion._feedback_transaction.assert_called_once_with(
        event, extras["_companion_prepared"], [], read_only=True, check_all_sources=True
    )


@pytest.mark.asyncio
async def test_memory_batch_keeps_required_evidence_and_recall_strict(memory_turn):
    context, event, _, memory, core, _ = memory_turn
    references = context.companion_memory_references
    with pytest.raises(ValueError, match="selected memory is stale"):
        await references.issue_batch(event, [("memory", [memory])])
    with pytest.raises(ValueError, match="selected memory is stale"):
        await references.issue_batch(
            event, [(RESUME_KIND, [memory])], optional_kinds=("memory",)
        )
    references.sources.external_revision_access_in_session.return_value = {}
    assert await references.issue_batch(
        event, [("core_memory", [core])], optional_kinds=("core_memory",)
    ) == ((),)
    with pytest.raises(ValueError, match="changed before reference publication"):
        await references.issue_batch(event, [("core_memory", [core])])
    references._issue.side_effect = NativeInputRecalled
    with pytest.raises(NativeInputRecalled):
        await references.issue_batch(event, [("memory", [memory])], optional_kinds=("memory",))


@pytest.mark.skipif(
    not _HAS_LISTEN_MUSIC,
    reason="requires optional plugin astrbot_plugin_listen_music",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("url", UNSAFE_URLS)
async def test_bilibili_download_blocks_unsafe_url_and_redirect(tmp_path, url):
    assert not bilibili.is_safe_bilibili_url(url)
    response = MagicMock()
    response.__aenter__.return_value = SimpleNamespace(status=302, headers={"Location": url})
    session = SimpleNamespace(get=Mock(return_value=response))
    store = media.MediaStore(session, tmp_path)

    async def download(target):
        return await store._download_one(
            target, headers={}, fallback_mime=None, token="test", limits=media.VOICE_MEDIA_LIMITS
        )

    with pytest.raises(media.MediaDownloadError, match="无效地址"):
        await download(url)
    session.get.assert_not_called()
    with pytest.raises(media.MediaDownloadError, match="无效地址或跳转"):
        await download(CDN_URL)
    assert len(session.get.call_args_list) == 1
    assert session.get.call_args.args == (CDN_URL,)
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(
    not _HAS_LISTEN_MUSIC,
    reason="requires optional plugin astrbot_plugin_listen_music",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("url", UNSAFE_URLS)
async def test_bilibili_qr_ignores_unsafe_callback_and_its_cookies(monkeypatch, url):
    session = SimpleNamespace(get=Mock(side_effect=AssertionError("unexpected HTTP call")))
    client = bilibili.BilibiliClient(session)
    request = AsyncMock(side_effect=[
        ({"code": 0, "data": {"qrcode_key": "key", "url": "https://passport.bilibili.com/login"}}, {}),
        ({"code": 0, "data": {"code": 0, "url": f"{url}?bili_jct=fake"}}, {"SESSDATA": "trusted"}),
    ])
    monkeypatch.setattr(client, "_request_json", request)
    qr = await client.start_qr_login()

    result = await client.poll_qr_login(qr.poll_token)

    assert result.state == "confirmed"
    assert result.cookies == {"SESSDATA": "trusted"}
    session.get.assert_not_called()


@pytest.mark.skipif(
    not _HAS_LISTEN_MUSIC,
    reason="requires optional plugin astrbot_plugin_listen_music",
)
@pytest.mark.asyncio
async def test_ffmpeg_timeout_kills_reaps_and_cleans_media(monkeypatch, tmp_path):
    assert bilibili.is_safe_bilibili_url(CDN_URL)

    async def chunks(_size):
        yield b"fake audio"

    response = MagicMock()
    response.__aenter__.return_value = SimpleNamespace(
        status=200, headers={"Content-Type": "audio/mp4"}, content=SimpleNamespace(iter_chunked=chunks)
    )
    session = SimpleNamespace(get=Mock(return_value=response))
    monkeypatch.setattr(media.shutil, "which", lambda _: "fake-ffmpeg")
    store = media.MediaStore(session, tmp_path, max_concurrent_deliveries=1)
    killed = asyncio.Event()

    async def communicate():
        await killed.wait()
        return b"", b""

    process = SimpleNamespace(
        returncode=None, kill=Mock(side_effect=killed.set),
        communicate=AsyncMock(side_effect=communicate), wait=AsyncMock(return_value=-1),
    )

    async def launch(*args, **kwargs):
        Path(args[-1]).write_bytes(b"partial output")
        return process

    real_wait_for = asyncio.wait_for

    async def wait_for(awaitable, timeout):
        if timeout == 120.0:
            awaitable.cancel()  # The shielded communication remains available for reaping.
            raise TimeoutError
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(media.asyncio, "create_subprocess_exec", AsyncMock(side_effect=launch))
    monkeypatch.setattr(media.asyncio, "wait_for", wait_for)

    with pytest.raises(media.MediaRemuxError, match="ffmpeg 封装音频超时"):
        await store.prepare(ResolvedAudio(CDN_URL, needs_remux=True), filename_stem="song")

    process.kill.assert_called_once_with()
    process.communicate.assert_awaited_once_with()
    process.wait.assert_awaited_once_with()
    assert not store._delivery_slots.locked()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_qq_history_enforces_retention_cap_and_marks_partial(monkeypatch):
    state = SyncState(
        group_id="123", oldest_seq=100, covered_from=100, covered_to=200,
        history_exhausted=False, last_sync_at=None,
    )
    stored = [0]

    def _insert(_group_id, messages):
        stored[0] += len(messages)
        return InsertResult(len(messages), None)

    repo = SimpleNamespace(
        max_messages_per_group=50,
        get_sync_state=Mock(return_value=state),
        count_messages=Mock(side_effect=lambda *_: stored[0]),
        insert_messages=Mock(side_effect=_insert),
        upsert_sync_state=Mock(),
        extract_anchor=HistoryRepository.extract_anchor,
        update_coverage_from_messages=Mock(return_value=state),
        query_messages=Mock(return_value=[]),
        count_messages_in_range=Mock(return_value=0),
        pending_forward_messages=Mock(return_value=[]),
    )
    monkeypatch.setattr(history, "HistoryRepository", lambda: repo)
    service = history.QQChatHistoryService()
    service.self_id = "42"
    service.config.server_call_delay = 0
    cursors = []

    async def call_action(action, *, group_id, message_seq, reverseOrder):
        assert (action, group_id, reverseOrder) == ("get_group_msg_history", 123, True)
        cursors.append(message_seq)
        assert len(cursors) <= 50, "history sync exceeded retention_cap page bound"
        return {"messages": [{"message_seq": 1000 - len(cursors), "time": 1000 - len(cursors)}]}

    class _WeakBot:
        def __init__(self, api):
            self.api = api

    bot = _WeakBot(SimpleNamespace(call_action=call_action))
    result = await service.get_messages(bot, "123", start_time=50, end_time=1000)

    assert cursors == [0, *range(999, 950, -1)]
    assert result.stop_reasons == ["head:retention_cap", "tail:retention_cap"]
    assert result.coverage_status == "PARTIAL"
    assert result.history_exhausted is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "hint"),
    [
        (ValueError, "查询聊天记录失败，请检查时间范围、切片格式等查询条件。"),
        (RuntimeError, "查询聊天记录时发生错误，请稍后再试。"),
    ],
)
async def test_qq_history_tool_redacts_internal_errors(monkeypatch, error_type, hint):
    secret = "internal session token=TEST_ONLY"
    service = SimpleNamespace(get_messages=AsyncMock(side_effect=error_type(secret)))
    monkeypatch.setattr(qq_history_tool, "QQChatHistoryService", lambda: service)

    class FakeQQEvent:
        bot = object()

        def get_platform_name(self):
            return "aiocqhttp"

        def get_group_id(self):
            return "123"

    monkeypatch.setattr(aiocqhttp_message_event, "AiocqhttpMessageEvent", FakeQQEvent)

    result = await qq_history_tool.QQHistorySearchTool().run(FakeQQEvent())

    assert result == hint
    assert secret not in result
    service.get_messages.assert_awaited_once()


@pytest.mark.skipif(
    not _HAS_GEMINI_REBORN,
    reason="requires optional plugin astrbot_plugin_gemini_reborn",
)
@pytest.mark.asyncio
async def test_same_session_coroutines_isolate_gemini_overrides_and_release():
    session_id = "shared-session"
    provider = SimpleNamespace(
        provider_config={"type": "openai"},
        text_chat=AsyncMock(side_effect=lambda **kwargs: kwargs.get("temperature")),
        text_chat_stream=Mock(),
    )
    manager = ProviderOverrideManager()
    first_ready, second_ready, first_released = (asyncio.Event() for _ in range(3))

    async def first():
        override = manager.install(provider, session_id, {"temperature": 0.2}, "model")
        assert override is not None
        first_ready.set()
        await second_ready.wait()
        before = await provider.text_chat(session_id=session_id)
        manager.release(override)
        first_released.set()
        return before, await provider.text_chat(session_id=session_id)

    async def second():
        await first_ready.wait()
        override = manager.install(provider, session_id, {"temperature": 0.8}, "model")
        assert override is not None
        before = await provider.text_chat(session_id=session_id)
        second_ready.set()
        await first_released.wait()
        after_other_release = await provider.text_chat(session_id=session_id)
        manager.release(override)
        return before, after_other_release, await provider.text_chat(session_id=session_id)

    try:
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            a = tasks.create_task(first())
            b = tasks.create_task(second())
        assert a.result() == (0.2, None)
        assert b.result() == (0.8, 0.8, None)
        assert await provider.text_chat(session_id=session_id) is None
    finally:
        manager.restore_all()


@pytest.mark.skipif(
    not _HAS_GEMINI_REBORN,
    reason="requires optional plugin astrbot_plugin_gemini_reborn",
)
@pytest.mark.asyncio
async def test_gemini_wrapped_stream_closes_inner_before_restoring_provider():
    original_extra = {"temperature": 0.7}
    provider_config = {"type": "gemini", "custom_extra_body": original_extra}
    cleanup = []

    async def original_stream(**kwargs):
        try:
            yield "first chunk"
        finally:
            await asyncio.sleep(0)
            cleanup.append((asyncio.current_task(), provider_config["custom_extra_body"]))

    provider = SimpleNamespace(
        provider_config=provider_config,
        text_chat=AsyncMock(),
        text_chat_stream=original_stream,
    )
    manager = ProviderOverrideManager()
    override = manager.install(provider, "session", {"temperature": 0.2}, "model")
    assert override is not None

    try:
        stream = provider.text_chat_stream(session_id="session")
        try:
            assert await anext(stream) == "first chunk"
        finally:
            await stream.aclose()

        assert cleanup == [(asyncio.current_task(), {"temperature": 0.2})]
        assert provider_config == {"type": "gemini", "custom_extra_body": original_extra}
        assert provider_config["custom_extra_body"] is original_extra
    finally:
        manager.restore_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_action", ["stranger", "member"])
async def test_qq_profile_keeps_other_response_on_timeout(timeout_action):
    basic = AsyncMock(return_value={"nickname": "basic", "age": 21, "sign": "hello"})
    member = AsyncMock(return_value={"nickname": "group", "card": "group card", "level": "7"})
    timed_out = basic if timeout_action == "stranger" else member
    timed_out.side_effect = TimeoutError
    event = SimpleNamespace(
        bot=SimpleNamespace(get_stranger_info=basic, get_group_member_info=member),
        get_group_id=lambda: "12345",
    )

    profile, level = await _read_profile(event, "67890")

    basic.assert_awaited_once_with(user_id=67890, no_cache=False)
    member.assert_awaited_once_with(user_id=67890, no_cache=False, group_id=12345)
    assert profile["qq"] == "67890"
    if timeout_action == "stranger":
        assert (profile["nickname"], profile["group_card"], level) == ("group", "group card", "7")
        assert profile["notice"] == "基础资料暂未取得。"
    else:
        assert (profile["nickname"], profile["age"], profile["signature"]) == ("basic", "21", "hello")
        assert level is None
        assert profile["notice"] == "群资料暂未取得。"


@pytest.mark.asyncio
async def test_wave2b_provider_manager_terminates_all_provider_categories():
    from astrbot.core.provider.manager import ProviderManager

    terminated = []

    def _make_prov(name):
        async def _term():
            terminated.append(name)

        return SimpleNamespace(terminate=_term)

    mgr = object.__new__(ProviderManager)
    mgr._mcp_init_task = None
    p_chat = _make_prov("chat")
    p_stt = _make_prov("stt")
    p_tts = _make_prov("tts")
    p_emb = _make_prov("emb")
    p_rerank = _make_prov("rerank")
    p_dec = _make_prov("dec")
    mgr.provider_insts = [p_chat]
    mgr.decision_provider_insts = [p_dec]
    mgr.stt_provider_insts = [p_stt]
    mgr.tts_provider_insts = [p_tts]
    mgr.embedding_provider_insts = [p_emb]
    mgr.rerank_provider_insts = [p_rerank]
    mgr.inst_map = {"chat": p_chat, "emb": p_emb}
    mgr.llm_tools = SimpleNamespace(disable_mcp_server=AsyncMock())

    await mgr.terminate()
    assert set(terminated) == {"chat", "dec", "stt", "tts", "emb", "rerank"}
    assert len(terminated) == 6  # deduplicated


def test_wave2b_windows_atomic_replace_identical_bytes_on_permission_error(
    tmp_path, monkeypatch
):
    from astrbot.core.external_parser import media as parser_media

    src = tmp_path / "src.tmp"
    dst = tmp_path / "dst.mp4"
    src.write_bytes(b"identical-media-bytes")
    dst.write_bytes(b"identical-media-bytes")

    monkeypatch.setattr(
        parser_media.os,
        "replace",
        Mock(side_effect=PermissionError(13, "Access is denied")),
    )
    parser_media._atomic_replace_win_safe(src, dst, attempts=2)
    assert dst.read_bytes() == b"identical-media-bytes"
    assert not src.exists()

    # Different bytes must still raise PermissionError.
    src2 = tmp_path / "src2.tmp"
    src2.write_bytes(b"different-bytes")
    with pytest.raises(PermissionError):
        parser_media._atomic_replace_win_safe(src2, dst, attempts=2)


@pytest.mark.asyncio
async def test_wave2b_content_safety_stage_offloads_to_thread(monkeypatch):
    from astrbot.core.pipeline.content_safety_check.stage import ContentSafetyCheckStage

    stage = ContentSafetyCheckStage()
    stage.strategy_selector = SimpleNamespace(check=Mock(return_value=(True, "")))
    called_via_thread = []
    orig_to_thread = asyncio.to_thread

    async def fake_to_thread(fn, *args, **kwargs):
        called_via_thread.append(fn)
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", fake_to_thread)
    event = SimpleNamespace(
        get_message_str=lambda: "hello",
        get_messages=lambda: [],
        stop_event=Mock(),
        is_at_or_wake_command=False,
    )
    results = [item async for item in stage.process(event)]
    assert results == []
    assert called_via_thread == [stage.strategy_selector.check]
    event.stop_event.assert_not_called()
