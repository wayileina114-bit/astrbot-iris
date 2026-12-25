"""Exercise recovered originals through the shared queue and native binding."""

import asyncio
import hashlib
import json
import time
from contextlib import asynccontextmanager
from copy import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiocqhttp import Event

from astrbot.core.companion.input_dispatch import NativeInputDispatch
from astrbot.core.companion.input_journal import (
    HostInputJournal,
    HostInputSubmission,
    NativeInputRecovery,
)
from astrbot.core.companion.participation import DirectAdmission, GroupAdmission
from astrbot.core.companion.soul.service import verified_owner_turn_domain
from astrbot.core.event_bus import EventBus
from astrbot.core.message.components import Plain
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.platform import AstrBotMessage, MessageMember, MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.source_manager import SourceManager


class AccountManager:
    def __init__(self):
        self.platform_insts = []
        self.handlers = set()

    def register_account_ready_handler(self, handler):
        self.handlers.add(handler)

    def unregister_account_ready_handler(self, handler):
        self.handlers.discard(handler)


class RecoveryPlatform:
    def __init__(self):
        self.bot = SimpleNamespace(_wsr_api_clients={"999": object(), "998": object()})

    def meta(self):
        return PlatformMetadata("aiocqhttp", "OneBot", "qq")


class RecoveryRuntime:
    def __init__(self, database, *, maxsize):
        self.sources = SourceManager(database)
        self.queue = asyncio.Queue(maxsize=maxsize)
        self.manager = AccountManager()
        self.platform = RecoveryPlatform()
        self.observations = {}
        meta = self.platform.meta()
        self.context = SimpleNamespace(
            sources=self.sources,
            companion=object(),
            platform_manager=self.manager,
            get_event_queue=lambda: self.queue,
            get_platform_inst=lambda key: self.platform if key == meta.id else None,
            get_config=lambda **kwargs: {},
        )
        self.hooks = SimpleNamespace(active=True, context=self.context)
        self.context.companion_hooks = self.hooks
        self.journal = HostInputJournal(self.hooks)
        self.dispatch = NativeInputDispatch(self.journal)
        self.executed = []
        self.scheduler = PipelineScheduler(
            SimpleNamespace(
                plugin_manager=SimpleNamespace(context=self.context), astrbot_config={}
            )
        )
        self.scheduler.stages = [SimpleNamespace(process=self.process)]
        self.bus = EventBus(
            self.queue,
            {"test": self.scheduler},
            SimpleNamespace(get_conf_info=lambda origin: {"id": "test"}),
        )
        self.pipeline_tasks = asyncio.Queue()
        report_task = self.bus._on_task_done

        def finished(task):
            report_task(task)
            self.pipeline_tasks.put_nowait(task)

        self.bus._on_task_done = finished

    async def process(self, event):
        assert event.get_extra("_source_context_active") is True
        assert event.get_extra("_source_record_task") is None
        self.executed.append(event)

    async def accept(self, message_id, *, sender="200", account="999", text=None):
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.session_id = message.group_id = "300"
        message.self_id, message.message_id = account, message_id
        message.sender = MessageMember(sender, "Human")
        message.message_str = f"Original words {message_id}" if text is None else text
        message.message = [Plain(message.message_str)]
        message.raw_message = Event(
            {
                "post_type": "message",
                "self_id": int(account),
                "user_id": int(sender),
                "group_id": 300,
                "sender": {"user_id": int(sender), "role": "member"},
            }
        )
        event = AiocqhttpMessageEvent.for_platform(self.platform, message)
        observation = self.sources.freeze(event)
        assert json.loads(observation.scope) == [
            "aiocqhttp",
            "qq",
            account,
            MessageType.GROUP_MESSAGE.value,
            "300",
        ]
        await self.sources.record(observation)
        event.set_extra(
            "_companion_group_admission",
            GroupAdmission(
                self.hooks,
                observation.scope,
                str(event.unified_msg_origin),
                observation.source_id,
                observation.revision,
            ),
        )
        identity = await self.journal.accept(event)
        assert identity is not None
        self.observations[identity] = observation
        return identity

    async def run_pipeline(self):
        bus_task = asyncio.create_task(self.bus.dispatch())
        try:
            task = await asyncio.wait_for(self.pipeline_tasks.get(), 5)
            await task
        finally:
            bus_task.cancel()
            await asyncio.gather(bus_task, return_exceptions=True)


@pytest_asyncio.fixture
async def runtime(temp_db, request):
    await temp_db.initialize()
    runtime = RecoveryRuntime(temp_db, maxsize=getattr(request, "param", 0))
    await runtime.dispatch.start()
    try:
        yield runtime
    finally:
        await runtime.dispatch.close()


@pytest.mark.asyncio
async def test_late_tool_followup_joins_memory_only_at_verified_transport(
    runtime, monkeypatch
):
    first, second = await runtime.accept("101"), await runtime.accept("102")
    parent = await runtime.journal.reconstruct(first, runtime.platform)
    later = await runtime.journal.reconstruct(second, runtime.platform)
    parent.set_extra("_companion_batch_refs", (("existing", "rev"),))

    def admission(event, identity):
        obs = runtime.observations[identity]
        return DirectAdmission(
            runtime.hooks,
            obs.scope,
            str(event.unified_msg_origin),
            obs.source_id,
            obs.revision,
            event.get_sender_id(),
            object(),
        )

    base, extra = admission(parent, first), admission(later, second)
    continuation = SimpleNamespace(
        event=later, admission=extra, current=Mock(return_value=True)
    )
    ticket = SimpleNamespace(
        native_source=continuation,
        consumed=False,
        native_collected=True,
        resolved=asyncio.Event(),
    )
    runner = SimpleNamespace(
        run_context=SimpleNamespace(context=SimpleNamespace(event=parent)),
        provider=SimpleNamespace(provider_config={"id": "local"}),
        _native_follow_ups=[ticket],
    )
    runtime.context.get_provider_by_id = lambda _: runner.provider
    monkeypatch.setattr(runtime.journal, "_current", lambda *_: True)
    submission = HostInputSubmission(
        runtime.journal,
        runner,
        parent,
        ((parent, "domain", first, base), (later, "domain", second, extra)),
        ((None, None), (None, None)),
    )
    runtime.journal._claimed.add(submission)
    continuation.current.return_value = False
    with pytest.raises(ValueError, match="owner changed"):
        submission.enter_transport(runner)
    assert parent.get_extra("_companion_batch_refs") == (("existing", "rev"),)
    assert not ticket.consumed
    continuation.current.return_value = True
    submission.enter_transport(runner)
    submission.enter_transport(runner)
    assert ticket.consumed and ticket.resolved.is_set()
    assert parent.get_extra("_companion_batch_refs") == (
        ("existing", "rev"),
        (extra.source_id, extra.revision),
    )


@pytest.mark.asyncio
async def test_expired_recovery_rechecks_revision_and_source_before_settlement(
    runtime, monkeypatch
):
    accepted_at = time.time() - 180
    monkeypatch.setattr(
        "astrbot.core.companion.input_journal.time",
        SimpleNamespace(time=lambda: accepted_at),
    )
    identity = await runtime.accept("107")
    event = await runtime.journal.reconstruct(identity, runtime.platform)
    obs = runtime.observations[identity]
    settle = runtime.journal.settle_expired_recovery
    assert not await settle(event, accepted_at=accepted_at - 1)
    await runtime.sources.record(replace(obs, operation="revoke"))
    assert not await settle(event, accepted_at=accepted_at)
    async with runtime.sources.database.get_db() as session:
        domain = json.dumps(["native_input", obs.scope], separators=(",", ":"))
        head, _ = await runtime.journal._load_accepted_input(session, domain, identity)
        assert head.revision == 1


@pytest.mark.asyncio
async def test_expired_recovery_is_settled_once_before_live_admission(
    runtime, monkeypatch
):
    monkeypatch.setattr(
        "astrbot.core.companion.input_journal.time",
        SimpleNamespace(time=lambda: time.time() - 180),
    )
    identity = await runtime.accept("108")
    obs = runtime.observations[identity]
    domain = json.dumps(["native_input", obs.scope], separators=(",", ":"))
    reconstruct = AsyncMock(wraps=runtime.journal.reconstruct)
    monkeypatch.setattr(runtime.journal, "reconstruct", reconstruct)
    for _ in range(2):
        await runtime.dispatch._dispatch(runtime.platform, "999")
        assert runtime.queue.empty()
        async with runtime.sources.database.get_db() as session:
            head, row = await runtime.journal._load_accepted_input(
                session, domain, identity
            )
            body = json.loads(row.payload)
            assert body["state"] == "observed"
            assert body["transport_state"] == "not_submitted"
            assert body["model_submitted"] is False
            assert head.revision == 2
    assert reconstruct.await_count == 1


@pytest.mark.asyncio
async def test_old_request_schema_is_reported_once_without_snapshot_data(
    runtime, monkeypatch
):
    warning = Mock()
    monkeypatch.setattr(
        "astrbot.core.companion.prepared_requests.logger.warning", warning
    )
    for _ in range(2):
        with pytest.raises(ValueError, match="field schema changed"):
            await runtime.journal.requests.restore(
                None, {"fields": {"private-test": "secret"}}
            )
    warning.assert_called_once()
    assert "ProviderRequest fields changed" in warning.call_args.args[0]
    assert "private-test" not in str(warning.call_args)
    assert "secret" not in str(warning.call_args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subtype", "raw_sender", "legacy", "is_verified"),
    [
        ("friend", 200, False, True),
        ("friend", 200, True, False),
        ("group", 200, False, False),
        ("friend", 201, False, False),
        (None, 200, False, False),
    ],
)
async def test_recovered_dm_keeps_only_original_friend_proof(
    runtime, monkeypatch, subtype, raw_sender, legacy, is_verified
):
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.session_id = "200"
    message.group_id = ""
    message.self_id, message.message_id = "999", "109"
    message.sender = MessageMember("200", "Human")
    message.message_str = "a new chat"
    message.message = [Plain(message.message_str)]
    message.raw_message = Event(
        {
            "post_type": "message",
            "message_type": "private",
            "sub_type": subtype,
            "self_id": 999,
            "user_id": raw_sender,
            "message_id": 109,
        }
    )
    event = AiocqhttpMessageEvent.for_platform(runtime.platform, message)
    observation = runtime.sources.freeze(event)
    if legacy:
        retry = observation
        payload = json.loads(retry.content)
        assert payload["native_input"].pop("friend_message") is True
        content = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        observation = replace(
            retry,
            content=content,
            revision=hashlib.sha256(content.encode()).hexdigest(),
        )
    await runtime.sources.record(observation)
    if legacy:
        receipt = await runtime.sources.record(retry)
        assert receipt["state"] == "duplicate"
        assert receipt["revision"] == observation.revision
    grant = DirectAdmission(
        runtime.hooks,
        observation.scope,
        str(event.unified_msg_origin),
        observation.source_id,
        observation.revision,
        "200",
        object(),
    )
    runtime.hooks.admit_direct = AsyncMock(return_value=grant)
    monkeypatch.setattr(
        "astrbot.core.companion.input_journal.input_admission", lambda _: grant
    )
    domain = '["aiocqhttp","qq","999","cat","FriendMessage","200"]'
    runtime.context.companion = SimpleNamespace(
        journal=SimpleNamespace(
            is_diary_owner=lambda _: True,
            authority=SimpleNamespace(domain=lambda _: domain),
        )
    )
    identity = await runtime.journal.accept(event)
    assert identity
    recovered = await runtime.journal.reconstruct(identity, runtime.platform)
    result = verified_owner_turn_domain(
        runtime.context, persona_id="cat", event=recovered
    )
    assert result == (domain if is_verified else None)
    assert (
        verified_owner_turn_domain(runtime.context, persona_id="other", event=recovered)
        is None
    )


@pytest.mark.asyncio
async def test_recovered_group_original_reaches_native_binding(runtime, monkeypatch):
    identity = await runtime.accept("101")
    observation = runtime.observations[identity]
    freeze = Mock(wraps=runtime.sources.freeze)
    record = AsyncMock(wraps=runtime.sources.record)
    read = AsyncMock(wraps=runtime.sources.read)
    put = Mock(wraps=runtime.queue.put_nowait)
    get = runtime.queue.get_nowait
    monkeypatch.setattr(runtime.sources, "freeze", freeze)
    monkeypatch.setattr(runtime.sources, "record", record)
    monkeypatch.setattr(runtime.sources, "read", read)
    monkeypatch.setattr(runtime.queue, "put_nowait", put)
    dequeued = []

    def get_original():
        event = get()
        dequeued.append(event)
        return event

    monkeypatch.setattr(runtime.queue, "get_nowait", get_original)

    await runtime.dispatch._dispatch(runtime.platform, "999")
    reconstructed = runtime.journal._reconstructed[identity]
    grant = reconstructed.get_extra("_host_input_recovery")
    assert isinstance(grant, NativeInputRecovery)
    assert grant.current(reconstructed, runtime.sources)
    assert (
        grant.observation.scope,
        grant.observation.source_id,
        grant.observation.revision,
    ) == (
        observation.scope,
        observation.source_id,
        observation.revision,
    )
    put.assert_called_once()
    assert put.call_args.args[0] is reconstructed
    completion = reconstructed.get_extra("_host_execution_completion")
    assert runtime.dispatch._pending[identity][:2] == (reconstructed, completion)
    assert not completion.done()

    await runtime.run_pipeline()

    assert len(dequeued) == 1
    assert dequeued[0] is reconstructed
    assert runtime.queue.empty()
    assert len(runtime.executed) == 1
    assert runtime.executed[0] is reconstructed
    read.assert_awaited_once_with(
        reconstructed, observation.source_id, revision=observation.revision
    )
    freeze.assert_not_called()
    record.assert_not_awaited()
    assert completion.result() == {"state": "completed"}
    assert runtime.dispatch._pending == {}
    assert runtime.journal._reconstructed == {}


@pytest.mark.asyncio
async def test_equal_clock_recovery_uses_acceptance_order(runtime, monkeypatch):
    from astrbot.core.companion import input_journal

    stamp = time.time()
    monkeypatch.setattr(input_journal, "time", SimpleNamespace(time=lambda: stamp))
    ids = [
        await runtime.accept(str(i)) for i in (103, 101, 108, 104, 102, 107, 106, 105)
    ]
    await runtime.dispatch._dispatch(runtime.platform, "999")
    assert list(runtime.journal._reconstructed) == ids
    for _, future, *_ in list(runtime.dispatch._pending.values()):
        future.set_result({"state": "completed"})
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_recovery_keeps_burst_senders_and_accounts_isolated(runtime):
    messages = [
        ("103", "200", "999"),
        ("101", "200", "999"),
        ("104", "201", "999"),
        ("102", "200", "998"),
    ]
    identities = [
        await runtime.accept(message, sender=sender, account=account)
        for message, sender, account in messages
    ]

    await runtime.dispatch._dispatch(runtime.platform, "999")
    assert list(runtime.journal._reconstructed) == identities[:3]
    assert runtime.queue.qsize() == 3
    await runtime.dispatch._dispatch(runtime.platform, "998")
    assert runtime.queue.qsize() == len(messages)

    extras, futures = [], []
    for identity, (message, sender, account) in zip(identities, messages, strict=True):
        event = runtime.queue.get_nowait()
        assert event is runtime.journal._reconstructed[identity]
        assert event.message_obj.message_id == message
        assert event.get_sender_id() == sender
        assert event.get_self_id() == account
        assert event.get_group_id() == "300"
        assert event.message_str == f"Original words {message}"
        assert event.get_messages() == [Plain(event.message_str)]
        grant = event.get_extra("_host_input_recovery")
        assert grant.identity == identity
        assert grant.current(event, runtime.sources)
        assert grant.observation.scope == runtime.observations[identity].scope
        completion = event.get_extra("_host_execution_completion")
        assert runtime.dispatch._pending[identity][:2] == (event, completion)
        assert not completion.done()
        assert not any(key.startswith("coalesced") for key in event._extras)
        assert "_host_dispatch_batch" not in event._extras
        extras.append(event._extras)
        futures.append(completion)

    assert len({id(item) for item in extras}) == len(messages)
    assert len(set(futures)) == len(messages)
    assert runtime.queue.empty()
    for completion in futures:
        completion.set_result({"state": "completed"})
    await asyncio.sleep(0)
    assert runtime.dispatch._pending == {}
    assert runtime.journal._reconstructed == {}


@pytest.mark.asyncio
async def test_recovered_shallow_copy_is_rejected_before_pipeline_stages(runtime):
    identity = await runtime.accept("101")
    await runtime.dispatch._dispatch(runtime.platform, "999")
    original = runtime.queue.get_nowait()
    clone = copy(original)
    clone._extras = original._extras.copy()
    grant = original.get_extra("_host_input_recovery")
    assert clone.get_extra("_host_input_recovery") is grant
    assert grant.current(original, runtime.sources)
    assert not grant.current(clone, runtime.sources)
    # Give the clone its own result so the failed execution cannot settle the original.
    completion = asyncio.get_running_loop().create_future()
    clone.set_extra("_host_execution_completion", completion)
    runtime.queue.put_nowait(clone)

    with pytest.raises(
        ValueError, match="^Recovered input binding is no longer current$"
    ):
        await runtime.run_pipeline()

    assert runtime.executed == []
    assert completion.result() == {"state": "failed"}
    assert not original.get_extra("_host_execution_completion").done()
    assert runtime.journal._reconstructed[identity] is original


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["source_revoked", "grant_invalidated"])
async def test_recovery_rechecks_source_and_grant_during_binding(
    runtime, monkeypatch, change
):
    identity = await runtime.accept("101")
    await runtime.dispatch._dispatch(runtime.platform, "999")
    original = runtime.journal._reconstructed[identity]
    grant = original.get_extra("_host_input_recovery")
    read_source = runtime.sources.read
    read_states = []

    async def read_during_change(event, message_id, *, revision):
        assert grant.current(event, runtime.sources)
        if change == "source_revoked":
            await runtime.sources.record(
                replace(grant.observation, operation="revoke", content=None)
            )
        result = await read_source(event, message_id, revision=revision)
        read_states.append(result["state"])
        if change == "grant_invalidated":
            del runtime.platform.bot._wsr_api_clients["999"]
            assert not grant.current(event, runtime.sources)
        else:
            assert grant.current(event, runtime.sources)
        return result

    monkeypatch.setattr(runtime.sources, "read", read_during_change)
    with pytest.raises(ValueError, match="^Recovered original source is unavailable$"):
        await runtime.run_pipeline()

    assert read_states == (["revoked"] if change == "source_revoked" else ["available"])
    assert runtime.executed == []
    assert original.get_extra("_host_execution_completion").result() == {
        "state": "failed"
    }
    assert runtime.dispatch._pending == {}
    assert runtime.journal._reconstructed == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", [1], indirect=True)
async def test_queue_full_retries_with_new_attempt_and_ignores_old_callback(
    runtime, monkeypatch
):
    first_id = await runtime.accept("101")
    second_id = await runtime.accept("102")
    dispatcher = runtime.dispatch
    put = runtime.queue.put_nowait
    attempts = []

    def capture_attempt(event):
        identity = event.get_extra("_host_input_recovery").identity
        if identity == second_id:
            attempts.append(dispatcher._pending[identity])
        put(event)

    monkeypatch.setattr(runtime.queue, "put_nowait", capture_attempt)
    with pytest.raises(asyncio.QueueFull):
        await dispatcher._dispatch(runtime.platform, "999")

    [(old_event, old_future, old_callback, _)] = attempts
    assert old_future.result() == {"state": "unavailable"}
    assert set(dispatcher._pending) == set(runtime.journal._reconstructed) == {first_id}
    first = runtime.queue.get_nowait()
    first_future = first.get_extra("_host_execution_completion")
    assert first is runtime.journal._reconstructed[first_id]
    assert first is dispatcher._pending[first_id][0]
    assert not first_future.done()
    assert runtime.queue.empty()

    await dispatcher.ready(runtime.platform, "999")
    await asyncio.wait_for(dispatcher._tasks[runtime.platform, "999"], 5)
    assert len(attempts) == 2
    new_event, new_future, _, _ = attempts[-1]
    assert runtime.queue.get_nowait() is new_event
    assert new_event is not old_event
    assert new_future is not old_future
    assert new_event.get_extra("_host_input_recovery").current(
        new_event, runtime.sources
    )
    assert not old_event.get_extra("_host_input_recovery").current(
        old_event, runtime.sources
    )

    old_callback(old_future)

    assert dispatcher._pending[second_id] is attempts[-1]
    assert runtime.journal._reconstructed[second_id] is new_event
    assert not new_future.done()
    await dispatcher.close()
    assert first_future.result() == new_future.result() == {"state": "unavailable"}
    assert (
        dispatcher._pending
        == dispatcher._recheck
        == runtime.journal._reconstructed
        == {}
    )


@pytest.mark.asyncio
async def test_concurrent_ready_and_close_only_release_owned_state(
    runtime, monkeypatch
):
    own_id = await runtime.accept("101")
    foreign_id = await runtime.accept("102", account="998")
    dispatcher = runtime.dispatch
    await dispatcher._dispatch(runtime.platform, "999")
    own_event = runtime.journal._reconstructed[own_id]
    own_future = own_event.get_extra("_host_execution_completion")
    foreign_event = await runtime.journal.reconstruct(foreign_id, runtime.platform)
    runtime.queue.put_nowait(foreign_event)
    other_owner = NativeInputDispatch(runtime.journal)
    await other_owner.start()

    entered = asyncio.Event()
    cancelled = asyncio.Event()
    finish_cancel = asyncio.Event()

    async def blocked_recover():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
            await finish_cancel.wait()

    monkeypatch.setattr(runtime.journal, "recover", blocked_recover)
    key = runtime.platform, "999"
    try:
        await dispatcher.ready(*key)
        await asyncio.wait_for(entered.wait(), 5)
        discovery = dispatcher._tasks[key]
        await asyncio.gather(*(dispatcher.ready(*key) for _ in range(3)))
        assert dispatcher._tasks == {key: discovery}
        assert dispatcher._dirty == {key}
        assert dispatcher._recheck == {own_id: key}

        closing = asyncio.create_task(dispatcher.close())
        try:
            await asyncio.wait_for(cancelled.wait(), 5)
            repeated_close = asyncio.create_task(dispatcher.close())
            await asyncio.sleep(0)
            assert not closing.done()
            assert not repeated_close.done()
            await dispatcher.ready(*key)
        finally:
            finish_cancel.set()
        await asyncio.wait_for(asyncio.gather(closing, repeated_close), 5)
        await dispatcher.close()

        assert discovery.cancelled()
        assert dispatcher._pending == dispatcher._recheck == dispatcher._tasks == {}
        assert dispatcher._dirty == set()
        assert runtime.manager.handlers == {other_owner._ready_handler}
        assert own_future.result() == {"state": "unavailable"}
        assert runtime.journal._reconstructed == {foreign_id: foreign_event}
        assert foreign_event.get_extra("_host_input_recovery").current(
            foreign_event, runtime.sources
        )
        assert runtime.queue.get_nowait() is own_event
        assert runtime.queue.get_nowait() is foreign_event
        assert runtime.queue.empty()
    finally:
        finish_cancel.set()
        await other_owner.close()


@pytest.mark.asyncio
async def test_close_during_reconstruction_session_exit_leaves_no_registration(
    runtime, monkeypatch
):
    identity = await runtime.accept("101")
    foreign_id = await runtime.accept("102", account="998")
    foreign = await runtime.journal.reconstruct(foreign_id, runtime.platform)
    session_exiting = asyncio.Event()
    get_db = runtime.journal.database.get_db
    read_source = runtime.sources.read_in_session
    reconstruction_session = None

    async def mark_reconstruction_read(session, event, message_id, **kwargs):
        nonlocal reconstruction_session
        assert str(message_id) == runtime.observations[identity].source_id
        reconstruction_session = session
        return await read_source(session, event, message_id, **kwargs)

    @asynccontextmanager
    async def pause_reconstruction_exit():
        async with get_db() as session:
            yield session
        if session is reconstruction_session:
            session_exiting.set()
            await asyncio.Future()

    monkeypatch.setattr(runtime.sources, "read_in_session", mark_reconstruction_read)
    monkeypatch.setattr(runtime.journal.database, "get_db", pause_reconstruction_exit)
    key = runtime.platform, "999"
    await runtime.dispatch.ready(*key)
    await asyncio.wait_for(session_exiting.wait(), 5)
    reconstructed = runtime.journal._reconstructed[identity]
    discovery = runtime.dispatch._tasks[key]
    await asyncio.wait_for(runtime.dispatch.close(), 5)

    assert discovery.cancelled()
    assert (
        runtime.dispatch._pending
        == runtime.dispatch._recheck
        == runtime.dispatch._tasks
        == {}
    )
    assert not runtime.dispatch._dirty
    assert runtime.queue.empty()
    assert identity not in runtime.journal._reconstructed
    assert runtime.journal._reconstructed[foreign_id] is foreign
    assert reconstructed.get_extra("_host_input_recovery") is None


@pytest.mark.asyncio
async def test_incompatible_prepared_recovery_is_retired_once(runtime, monkeypatch):
    from astrbot.core.db.po import CompanionHead, CompanionRevision

    identity = await runtime.accept("110")
    obs = runtime.observations[identity]
    domain = json.dumps(["native_input", obs.scope], separators=(",", ":"))
    snapshot = json.dumps(
        {"fields": {"legacy_field_only": "value"}, "persona": "default"},
        separators=(",", ":"),
    )
    ref = hashlib.sha256(snapshot.encode()).hexdigest()

    async with runtime.sources.database.get_db() as session:
        head = await session.get(CompanionHead, (domain, "accepted_input", identity))
        row = await session.get(
            CompanionRevision, (domain, "accepted_input", identity, head.revision)
        )
        payload = json.loads(row.payload)
        payload["resume_point"] = "prepared_provider_request"
        payload["request_ref"] = ref
        head.revision = 2
        session.add(
            CompanionHead(
                domain=domain,
                kind="native_prepared_request",
                entry_id=ref,
                revision=1,
                allowed=True,
            )
        )
        session.add(
            CompanionRevision(
                domain=domain,
                kind="native_prepared_request",
                entry_id=ref,
                revision=1,
                payload=snapshot,
                source_refs="[]",
                created_at=time.time(),
            )
        )
        session.add(
            CompanionRevision(
                domain=domain,
                kind="accepted_input",
                entry_id=identity,
                revision=2,
                payload=json.dumps(payload, separators=(",", ":")),
                source_refs=row.source_refs,
                created_at=time.time(),
            )
        )
        await session.commit()

    warning = Mock()
    monkeypatch.setattr("astrbot.core.companion.prepared_requests.logger.warning", warning)
    reconstruct = AsyncMock(wraps=runtime.journal.reconstruct)
    monkeypatch.setattr(runtime.journal, "reconstruct", reconstruct)

    for _ in range(2):
        await runtime.dispatch._dispatch(runtime.platform, "999")
        assert runtime.queue.empty()

    assert reconstruct.await_count == 1
    warning.assert_called_once()
    async with runtime.sources.database.get_db() as session:
        head, row = await runtime.journal._load_accepted_input(session, domain, identity)
        body = json.loads(row.payload)
        assert head.revision == 3
        assert body["state"] == "observed"
        assert body["transport_state"] == "not_submitted"
        assert body["reason"] == "prepared_request_schema_changed"
        assert body["model_submitted"] is False
