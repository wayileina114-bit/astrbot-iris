"""Pillar 1 speed, fail-closed cache, framing and telemetry regressions."""

from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from test_native_input_recovery_dispatch import runtime as runtime
from test_track2_memory_integrity import (
    _event,
    _real_history_runtime,
    _seed_real_history,
)

from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.companion import continuity as continuity_module
from astrbot.core.companion.dossier import DossierService
from astrbot.core.companion.prompt_cache import (
    PromptPrefixStabilizer,
    canonical_json,
    canonicalize_tool_schemas,
    extract_cache_usage,
    measure_canonical_prefix,
)
from astrbot.core.companion.read_cache import CompanionReadCache, ScopeKey
from astrbot.core.companion.telemetry import (
    MindTelemetryObserver,
    TurnTelemetryRecord,
    get_default_telemetry,
)
from astrbot.core.companion.turn_framer import TurnFramer, TurnFramerConfig
from astrbot.core.db.po import ExternalSourceHead
from astrbot.core.exceptions import CompanionPreparationError, format_safe_exception
from astrbot.core.message.components import Plain
from astrbot.core.source_manager import SourceManager


def test_prompt_prefix_stabilizer_is_order_independent_and_tail_is_dynamic():
    stabilizer = PromptPrefixStabilizer()
    tools = [{"type": "function", "function": {"name": "a", "parameters": {}}}]
    first = stabilizer.build_frozen_prefix({"z": "last", "a": "first", "b": ""}, tools)
    second = stabilizer.build_frozen_prefix({"a": "first", "z": "last"}, tools)
    assert first == second
    assert first.system_prompt == "first\n\nlast"
    tail = stabilizer.build_dynamic_tail(datetime_reminder="now", memory_block="memory")
    assert "now" in tail.text and "memory" in tail.text
    assert "now" not in first.system_prompt
    assert measure_canonical_prefix({"system_prompt": first.system_prompt, "tools": tools}, first) > first.prefix_chars


def test_tool_schema_canonicalization_and_toolset_openai_export():
    schema_a = {"type": "object", "properties": {"z": {"type": "string"}, "a": {"type": "integer"}}}
    schema_b = {"properties": {"a": {"type": "integer"}, "z": {"type": "string"}}, "type": "object"}
    left = canonicalize_tool_schemas([
        {"type": "function", "function": {"name": "z", "parameters": schema_a}},
        {"type": "function", "function": {"name": "a", "parameters": {}}},
    ])
    right = canonicalize_tool_schemas([
        {"type": "function", "function": {"name": "a", "parameters": {}}},
        {"function": {"parameters": schema_b, "name": "z"}, "type": "function"},
    ])
    assert canonical_json(left) == canonical_json(right)
    tools = ToolSet()
    tools.add_tool(FunctionTool(name="z", parameters=schema_a, description="z", handler=None))
    tools.add_tool(FunctionTool(name="a", parameters={}, description="a", handler=None))
    exported = tools.openai_schema()
    assert [item["function"]["name"] for item in exported] == ["a", "z"]
    assert list(exported[1]["function"]["parameters"]["properties"]) == ["a", "z"]


@pytest.mark.parametrize(
    ("usage", "hit", "cached"),
    [
        ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 40}}, True, 40),
        ({"input_tokens": 90, "input_tokens_details": {"cached_tokens": 0}}, False, 0),
        ({"prompt_tokens": 10}, None, 0),
        ({"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": -1}}, None, 0),
        (None, None, 0),
    ],
)
def test_cache_usage_extraction(usage, hit, cached):
    result = extract_cache_usage(usage)
    assert result["prefix_cache_hit"] is hit
    assert result["cached_tokens"] == cached


def test_read_cache_scope_isolation_copy_and_immediate_invalidation():
    cache = CompanionReadCache()
    group = ScopeKey("group", "scope", "alice", "view")
    private = ScopeKey("private", "scope", "alice", "view")
    value = {"prose": ["original"]}
    cache.set_projection(group, value, scope_epoch=0)
    value["prose"].append("mutated")
    hit = cache.get_projection(group, scope_epoch=0)
    assert hit == {"prose": ["original"]}
    hit["prose"].append("changed")
    assert cache.get_projection(group, scope_epoch=0) == {"prose": ["original"]}
    assert cache.get_projection(private, scope_epoch=0) is None
    assert cache.invalidate_scope("scope") == 1
    assert cache.get_projection(group, scope_epoch=0) is None
    assert cache.get_projection(group, scope_epoch=1) is None


def test_read_cache_ttl_and_async_validator_revocation_fail_closed():
    now = [0.0]
    cache = CompanionReadCache(clock=lambda: now[0], projection_ttl_s=2)
    key = ScopeKey("private", "scope", "alice", "view")
    cache.set_projection(key, {"state": "available"}, scope_epoch=0)
    now[0] = 3
    assert cache.get_projection(key, scope_epoch=0) is None

    async def scenario():
        cache.set_projection(key, {"state": "available"}, scope_epoch=0)
        revoked = False
        loads = 0

        async def validator(value):
            await asyncio.sleep(0)
            return value["state"] == "available" and not revoked

        def loader():
            nonlocal loads
            loads += 1
            return {"state": "available"}

        assert await cache.read_through(key, scope_epoch=0, loader=loader, validator=validator)
        assert loads == 0
        revoked = True
        assert await cache.read_through(key, scope_epoch=0, loader=loader, validator=validator) is None
        assert loads == 1

    asyncio.run(scenario())


def test_read_cache_rejects_epoch_bump_during_async_load():
    cache = CompanionReadCache()
    key = ScopeKey("group", "scope", "alice", "view")

    async def scenario():
        async def loader():
            cache.invalidate_scope("scope")
            return {"secret": "stale"}

        assert await cache.read_through(
            key, scope_epoch=0, loader=loader, validator=lambda _value: True
        ) is None
        assert cache.stats()["projection_entries"] == 0

    asyncio.run(scenario())


class _FramerEvent:
    def __init__(self, text, *, sender="alice", session="room", extras=None):
        self.message_str = text
        self.message_obj = SimpleNamespace(message=[Plain(text)], self_id="self", group_id=session)
        self.extra = dict(extras or {})
        self.unified_msg_origin = f"platform:platform-id:{session}:{sender}"

    def get_message_str(self):
        return self.message_str

    def get_sender_id(self):
        return self.unified_msg_origin.rsplit(":", 1)[-1]

    def get_session_id(self):
        return self.message_obj.group_id

    def get_platform_name(self):
        return "platform"

    def get_extra(self, name, default=None):
        return self.extra.get(name, default)

    def set_extra(self, name, value):
        self.extra[name] = value


def test_turn_framer_coalesces_same_sender_preserving_intents_and_extras():
    async def scenario():
        emitted = []
        framer = TurnFramer(TurnFramerConfig(debounce_s=60), emitted.append)
        assert await framer.submit(_FramerEvent("hello", extras={"durable": 1}), intent_id="i1", admission_kind="active")
        assert await framer.submit(_FramerEvent("world"), intent_id="i2", admission_kind="active")
        assert not emitted
        await framer.shutdown()
        assert len(emitted) == 1
        merged = emitted[0]
        assert merged.message_str == "hello\nworld"
        assert merged.get_extra("coalesced_count") == 2
        assert merged.get_extra("coalesced_intent_ids") == ("i1", "i2")
        assert merged.get_extra("durable") == 1
        assert merged.get_extra("_turn_framed") is True

    asyncio.run(scenario())


def test_turn_framer_command_bypasses_instantly_and_flushes_pending_fifo():
    async def scenario():
        emitted = []
        framer = TurnFramer(TurnFramerConfig(debounce_s=60), emitted.append)
        await framer.submit(_FramerEvent("first"), intent_id="i1", admission_kind="active")
        assert await framer.submit(_FramerEvent("/help"), intent_id="i2", admission_kind="active")
        assert [event.message_str for event in emitted] == ["first", "/help"]
        await framer.shutdown()

    asyncio.run(scenario())


def test_turn_framer_failed_emission_keeps_bucket_for_retry():
    async def scenario():
        emitted = []
        available = False

        async def emit(event):
            if not available:
                return False
            emitted.append(event)
            return True

        framer = TurnFramer(TurnFramerConfig(debounce_s=60), emit)
        await framer.submit(_FramerEvent("durable"), intent_id="i1", admission_kind="active")
        assert await framer.flush_key(framer._key(_FramerEvent("durable"))) is False
        available = True
        await framer.shutdown()
        assert [event.message_str for event in emitted] == ["durable"]

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_recovery_bypass_completes_all_originals_without_stale_framer_entries(
    runtime,
):
    texts = ["first", "second", "/help"]
    identities = [
        await runtime.accept(str(index), text=text)
        for index, text in enumerate(texts, start=101)
    ]
    dispatcher = runtime.dispatch
    await dispatcher._dispatch(runtime.platform, "999")
    assert runtime.queue.qsize() == 3
    originals = []
    for identity, text in zip(identities, texts, strict=True):
        event = runtime.queue.get_nowait()
        assert event is runtime.journal._reconstructed[identity]
        assert event.message_str == text
        assert event.get_extra("_host_input_recovery").current(event, runtime.sources)
        assert event.get_extra("coalesced_count") is None
        completion = event.get_extra("_host_execution_completion")
        assert dispatcher._pending[identity][:2] == (event, completion)
        assert not completion.done()
        originals.append((event, completion))

    for index in reversed(range(len(identities))):
        event, completion = originals[index]
        completion.set_result({"state": "completed"})
        await asyncio.sleep(0)
        assert completion.result() == {"state": "completed"}
        assert not event.get_extra("_host_input_recovery").current(
            event, runtime.sources
        )
        assert (
            set(dispatcher._pending)
            == set(runtime.journal._reconstructed)
            == set(identities[:index])
        )
        for identity, (remaining_event, remaining_future) in zip(
            identities[:index], originals[:index], strict=True
        ):
            assert runtime.journal._reconstructed[identity] is remaining_event
            assert dispatcher._pending[identity][:2] == (
                remaining_event,
                remaining_future,
            )
            assert not remaining_future.done()

    assert runtime.queue.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", [1], indirect=True)
async def test_recovery_flush_failure_and_shutdown_exception_settle_every_future(
    runtime, monkeypatch
):
    first_id = await runtime.accept("101", text="first")
    second_id = await runtime.accept("102", text="second")
    dispatcher = runtime.dispatch
    put = runtime.queue.put_nowait
    rejected = []

    def put_or_capture_full(event):
        try:
            put(event)
        except asyncio.QueueFull:
            rejected.append(event)
            raise

    monkeypatch.setattr(runtime.queue, "put_nowait", put_or_capture_full)
    with pytest.raises(asyncio.QueueFull):
        await dispatcher._dispatch(runtime.platform, "999")

    [rollback] = rejected
    assert rollback.get_extra("_host_input_recovery").identity == second_id
    rolled_back = rollback.get_extra("_host_execution_completion")
    assert rolled_back.result() == {"state": "unavailable"}
    assert second_id not in dispatcher._pending
    assert second_id not in runtime.journal._reconstructed
    first = runtime.queue.get_nowait()
    assert first is runtime.journal._reconstructed[first_id]
    first_completion = first.get_extra("_host_execution_completion")
    assert not first_completion.done()

    key = runtime.platform, "999"
    await dispatcher.ready(*key)
    await asyncio.wait_for(dispatcher._tasks[key], 5)
    assert runtime.queue.qsize() == 1
    second = runtime.journal._reconstructed[second_id]
    assert second is not rollback
    assert second.get_extra("_host_input_recovery").current(second, runtime.sources)
    second_completion = second.get_extra("_host_execution_completion")
    assert second_completion is not rolled_back
    assert not second_completion.done()

    entered = asyncio.Event()

    async def blocked_recover():
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(runtime.journal, "recover", blocked_recover)
    await dispatcher.ready(*key)
    await asyncio.wait_for(entered.wait(), 5)
    discovery = dispatcher._tasks[key]
    await dispatcher.close()
    await dispatcher.close()

    assert discovery.cancelled()
    assert (
        first_completion.result()
        == second_completion.result()
        == {"state": "unavailable"}
    )
    assert dispatcher._pending == dispatcher._recheck == dispatcher._tasks == {}
    assert dispatcher._dirty == set()
    assert runtime.journal._reconstructed == {}
    assert runtime.queue.get_nowait() is second
    assert runtime.queue.empty()


def _record(**updates):
    values = {
        "ts": 1.0,
        "realm_kind": "private",
        "prefix_hash": "abcdef0123456789",
        "prefix_cache_hit": True,
        "cached_tokens": 40,
        "prompt_tokens": 100,
        "prefix_chars": 1000,
        "dynamic_chars": 20,
        "assembly_ms": 2,
        "history_ms": 3,
        "memory_ms": 4,
        "coalesced_count": 3,
    }
    values.update(updates)
    return values


def test_telemetry_redacts_persists_rotates_and_supports_reuse_after_flush(tmp_path):
    observer = MindTelemetryObserver(
        jsonl_path=str(tmp_path / "mind_telemetry.jsonl"),
        max_bytes=900,
    )
    secret = "sk-" + "live-cookie-private-prose"
    observer.record_turn({**_record(), "api_key": secret, "messages": [secret], "recalled_nodes": [secret]})
    assert observer.flush()
    assert observer.summary_stats()["total_turns"] == 1
    assert observer.summary_stats()["prefix_cache_hit_rate"] == 1.0
    assert observer.summary_stats()["avg_history_ms"] == 3.0
    assert observer.summary_stats()["coalesced_messages_saved"] == 2
    observer.record_turn(_record(ts=2.0, prefix_cache_hit=False))
    assert observer.flush()
    persisted = observer.jsonl_path.read_text(encoding="utf-8")
    assert secret not in persisted
    assert "api_key" not in persisted
    assert len(observer.recent_records()) == 2
    asyncio.run(observer.flush_and_close())
    assert observer.jsonl_path.exists()


def test_telemetry_rotates_two_megabyte_jsonl(tmp_path):
    path = tmp_path / "nested" / "mind_telemetry.jsonl"
    path.parent.mkdir()
    path.write_bytes(b"x" * (2 * 1024 * 1024 - 100))
    observer = MindTelemetryObserver(jsonl_path=str(path))
    observer.record_turn(_record())
    assert observer.flush()
    asyncio.run(observer.flush_and_close())
    assert path.with_suffix(".jsonl.1").stat().st_size == 2 * 1024 * 1024 - 100
    assert path.stat().st_size < 2 * 1024 * 1024
    assert get_default_telemetry() is get_default_telemetry()


def test_flush_after_idle_and_during_write(tmp_path, monkeypatch):
    import threading

    observer = MindTelemetryObserver(jsonl_path=str(tmp_path / "drain.jsonl"))
    entered = threading.Event()
    release = threading.Event()
    original = observer._write_line

    def block(path, line):
        entered.set()
        release.wait(3)
        original(path, line)

    monkeypatch.setattr(observer, "_write_line", block)
    try:
        observer.record_turn(_record())
        assert entered.wait(2)
        assert not observer.flush(timeout=0.01)
        release.set()
        assert observer.flush(timeout=1)
        assert observer.flush(timeout=0.05)
        assert (
            len((tmp_path / "drain.jsonl").read_text(encoding="utf8").splitlines()) == 1
        )
    finally:
        release.set()
        asyncio.run(observer.flush_and_close())


def test_turn_telemetry_record_is_supported(tmp_path):
    record = TurnTelemetryRecord(**_record())
    observer = MindTelemetryObserver(jsonl_path=str(tmp_path / "record.jsonl"))
    observer.record_turn(record)
    assert observer.recent_records()[0]["cached_tokens"] == 40
    assert observer.flush()
    asyncio.run(observer.flush_and_close())


def test_dossier_float_created_at_cache_hit_is_isolated(monkeypatch):
    async def scenario():
        @asynccontextmanager
        async def get_db():
            yield object()

        content = "\n\n".join(
            f"## {heading}\n- {text}"
            for heading, text in (
                ("这个群是什么", "测试群"),
                ("相处与规矩", "友善交流"),
                ("重要的事", "保持简洁"),
                ("最近的状态", "2026-12-03：运行回归测试"),
                ("进行中的事", "验证缓存隔离"),
            )
        )
        records = [
            (
                SimpleNamespace(entry_id="dossier-id", revision=1),
                SimpleNamespace(created_at=1764547200.0),
                {
                    "scope_kind": "group",
                    "target_id": "group-1",
                    "content": content,
                },
                [{"source": "native", "revision": "1"}],
            )
        ]
        authority = SimpleNamespace(
            context=SimpleNamespace(companion_configuration={}),
            domain=lambda _event: "domain",
            database=SimpleNamespace(get_db=get_db),
            _authorized_records=AsyncMock(return_value=records),
        )
        service = DossierService(authority)
        monkeypatch.setattr(service, "_policy", lambda _injection: (True, 10000, 1000, 7))
        event = _event(sender="owner", group="group-1")

        first = await service.injected_view(event, today="2026-12-03")
        assert first["updated_at"] == 1764547200.0
        second = await service.injected_view(event, today="2026-12-03")
        assert second is not first
        second["source_refs"][0]["revision"] = "mutated"
        second["source_refs"].append({"source": "injected"})
        third = await service.injected_view(event, today="2026-12-03")

        assert third["source_refs"] == [{"source": "native", "revision": "1"}]
        assert service._read_cache.stats()["projection_entries"] == 1

    asyncio.run(scenario())


def test_format_safe_exception_restores_root_frames_and_redacts_credentials():
    def root_failure():
        raise AttributeError(
            "failed Bearer bearer-value api_key=key-value token=token-value "
            "secret=secret-value password=password-value authorization=auth-value "
            "sk-openai-value ghp_github-value AIzaGoogle-value"
        )

    try:
        root_failure()
    except AttributeError as exc:
        try:
            raise CompanionPreparationError(str(exc)) from exc
        except CompanionPreparationError as wrapped:
            summary = format_safe_exception(wrapped)

    assert "chain=[CompanionPreparationError <- AttributeError]" in summary
    assert "test_nextgen_perf_cache.py:" in summary
    assert ":root_failure" in summary
    assert "[REDACTED]" in summary
    for secret in (
        "bearer-value",
        "key-value",
        "token-value",
        "secret-value",
        "password-value",
        "auth-value",
        "sk-openai-value",
        "ghp_github-value",
        "AIzaGoogle-value",
    ):
        assert secret not in summary


def test_real_unmocked_source_manager_history_provider_view_cache_is_fail_closed(tmp_path):
    """Real SQLite/authority/provenance path, including the two-tuple read API."""
    async def scenario():
        async with _real_history_runtime(tmp_path) as (runtime, factory):
            event = _event(sender="owner", group=None)
            event.set_extra("_companion_conversation_id", "cached-conversation")
            messages, _external_ref = await _seed_real_history(factory, event)
            assert isinstance(runtime.sources, SourceManager)
            expected = await runtime.history.provider_view(event, messages, record_exposure=False)
            assert expected == messages
            first = await runtime.history.provider_view(event, messages)
            second = await runtime.history.provider_view(event, copy.deepcopy(messages))
            assert first == second == messages
            assert runtime.history._read_cache.stats()["projection_entries"] == 1
            # Revocation is not hidden by the warm read cache: live authority fails.
            async with factory() as session:
                await session.execute(update(ExternalSourceHead).values(allowed=False))
                await session.commit()
            assert await runtime.history.provider_view(event, messages) == []

    asyncio.run(scenario())


def test_continuity_cache_hit_passes_same_transaction_checks_to_authority(monkeypatch):
    async def scenario():
        domain = json.dumps(["aiocqhttp", "platform-id", "MessageSession", "room", "private", "123"])
        ref = ("message-1", "revision-1")
        head = SimpleNamespace(entry_id="memory-1", domain=domain)
        revision = SimpleNamespace(revision=2)
        records = [(head, revision, {"text": "private"}, False)]
        read_ids = []
        authority_checks = []

        class Session:
            async def execute(self, query):
                if str(query) == "BEGIN":
                    return SimpleNamespace(all=lambda: [])
                return SimpleNamespace(
                    all=lambda: [("memory-1", domain, 2, True, json.dumps([{"message_id": ref[0], "revision": ref[1]}]))]
                )

        @asynccontextmanager
        async def get_db():
            yield Session()

        class Sources:
            def source_validation_rows(self, _session, _kind):
                return {}

            def share_source_validation_rows(self, _session):
                pass

            async def read_many_in_session(_self, _session, _event, refs, *, _checks, _provenance_scope):
                assert isinstance(refs, tuple)
                assert isinstance(_checks, list)
                read_ids.append(refs)
                for item in refs:
                    _checks.append(item)
                return {item: {"state": "available", "sender_id": "123", "source_kind": "platform_message"} for item in refs}

            def _authority_current(_self, _event, checks):
                authority_checks.append(checks)
                return checks == [ref]

        event = SimpleNamespace(
            message_obj=SimpleNamespace(raw_message={"post_type": "message"}),
            get_sender_id=lambda: "123",
            get_platform_name=lambda: "aiocqhttp",
            get_self_id=lambda: "999",
            is_private_chat=lambda: True,
        )
        authority = SimpleNamespace(
            context=SimpleNamespace(
                companion_configuration={"memory": {"enabled": True}}
            ),
            domain=lambda _event: domain,
            database=SimpleNamespace(get_db=get_db),
            sources=Sources(),
        )
        cache = CompanionReadCache(projection_ttl_s=60)
        monkeypatch.setattr(continuity_module, "_read_cache", cache)
        loader = AsyncMock(return_value=records)
        monkeypatch.setattr(continuity_module, "_continuity_records_uncached", loader)

        assert await continuity_module.continuity_records(authority, object(), event, ids=["memory-1"]) == records
        assert await continuity_module.continuity_records(authority, object(), event, ids=["memory-1"]) == records
        assert loader.await_count == 1  # Second call exercised live cache validation.
        assert len(read_ids) == 2 and all(items == (ref,) for items in read_ids)
        assert authority_checks == [[ref], [ref]]
        assert cache.stats()["projection_entries"] == 1

    asyncio.run(scenario())


def test_provider_view_cache_validate_uses_replay_event_and_shared_snapshot(tmp_path):
    """Cached history validation keeps replay semantics and transaction row sharing."""
    async def scenario():
        async with _real_history_runtime(tmp_path) as (runtime, _factory):
            event = _event(sender="owner", group=None)
            event.set_extra("_companion_conversation_id", "cached-replay-validation")
            messages, external_ref = await _seed_real_history(runtime.sources.database.get_db, event)

            orig_access = runtime.sources.external_revision_access_in_session
            observed = []

            async def check_access(session, access_event, references):
                if external_ref in references:
                    observed.append(
                        (
                            bool(access_event.get_extra("_companion_history_replay")),
                            runtime.sources.source_validation_rows(session, "external") is not None,
                        )
                    )
                return await orig_access(session, access_event, references)

            runtime.sources.external_revision_access_in_session = check_access
            first = await runtime.history.provider_view(event, messages)
            second = await runtime.history.provider_view(event, copy.deepcopy(messages))
            assert first == second == messages
            assert runtime.history._read_cache.stats()["projection_entries"] == 1
            # Miss builds once without redundant immediate re-validation; hit validates once with shared snapshot.
            assert len(observed) == 2
            assert observed[0][0] is True
            assert observed[-1] == (True, True)

    asyncio.run(scenario())


def test_companion_manager_telemetry_and_deferred_usage_flush(tmp_path):
    """CompanionManager.telemetry resolves cleanly and deferred turns record token usage."""
    from astrbot.core.astr_main_agent import (
        _wire_nextgen_turn_seams,
        finalize_nextgen_turn_telemetry,
        flush_nextgen_turn_telemetry,
    )
    from astrbot.core.companion.lifecycle import CompanionLifecycle
    from astrbot.core.companion.manager import CompanionManager
    from astrbot.core.provider.entities import ProviderRequest, TokenUsage

    observer = MindTelemetryObserver(jsonl_path=str(tmp_path / "usage.jsonl"))
    ctx = SimpleNamespace(
        sources=SimpleNamespace(_scope=lambda _e: "scope", database=None),
        database=None,
        companion_telemetry=observer,
        companion_soul=None,
        companion_hooks=None,
        get_config=lambda **_kw: {},
    )
    manager = CompanionManager(ctx)
    assert manager.telemetry is observer

    # Observer is optional on bare CompanionManager without lifecycle attachment.
    ctx_default = SimpleNamespace(
        sources=SimpleNamespace(_scope=lambda _e: "scope", database=None),
        database=None,
        get_config=lambda **_kw: {},
    )
    assert CompanionManager(ctx_default).telemetry is None
    lifecycle = object.__new__(CompanionLifecycle)
    lifecycle._telemetry = None
    assert isinstance(lifecycle.telemetry, MindTelemetryObserver)

    event = _event(sender="owner", group=None)
    event.set_extra("_nextgen_defer_telemetry", True)
    req = ProviderRequest(prompt="hi", session_id="owner", system_prompt="sys")
    asyncio.run(_wire_nextgen_turn_seams(event, req, ctx))
    finalize_nextgen_turn_telemetry(event, req, ctx, defer_until_usage=True)
    assert observer.recent_records() == []

    flush_nextgen_turn_telemetry(req, TokenUsage(input_other=500, input_cached=1500, output=80))
    records = observer.recent_records()
    assert len(records) == 1
    assert records[0]["prompt_tokens"] == 2000
    assert records[0]["cached_tokens"] == 1500
    assert observer.flush()
    asyncio.run(observer.flush_and_close())


def test_read_cache_validate_on_miss_false_and_copy_value_false():
    """read_through skips redundant validation on miss when validate_on_miss=False."""
    cache = CompanionReadCache()
    key = ScopeKey("private", "scope", "alice", "view")
    validations = 0

    async def scenario():
        nonlocal validations
        payload = {"items": [1, 2, 3]}

        async def loader():
            return payload

        async def validator(_value):
            nonlocal validations
            validations += 1
            return True

        first = await cache.read_through(
            key,
            scope_epoch=0,
            loader=loader,
            validator=validator,
            validate_on_miss=False,
            copy_value=False,
        )
        assert first is payload
        assert validations == 0

        second = await cache.read_through(
            key,
            scope_epoch=0,
            loader=loader,
            validator=validator,
            validate_on_miss=False,
            copy_value=False,
        )
        assert second is payload
        assert validations == 1

    asyncio.run(scenario())


def test_soul_store_run_readonly_file_and_memory(tmp_path):
    """SoulStateStore.run_readonly serves reads without writer locks on file and memory DBs."""
    from astrbot.core.companion.soul.store import SoulStateStore

    sample_state = {
        "persona_id": "p1",
        "warmth": 0.72,
        "energy": 0.85,
        "curiosity": 0.61,
        "pout_level": 0.05,
        "owner_fatigue_est": 0.1,
        "restraint_mode": "normal",
        "last_updated_ts": 1000.0,
        "last_owner_msg_ts": 990.0,
    }

    async def scenario():
        mem_store = SoulStateStore(":memory:")
        try:
            await mem_store.save_mood_state(sample_state)
            row = await mem_store.get_mood_state("p1")
            assert row is not None and row["warmth"] == pytest.approx(0.72)
        finally:
            mem_store.close()

        file_store = SoulStateStore(str(tmp_path / "soul_ro.db"))
        try:
            await file_store.save_mood_state({**sample_state, "warmth": 0.88, "energy": 0.91})
            rows = await asyncio.gather(
                file_store.get_mood_state("p1"),
                file_store.get_mood_state("p1"),
                file_store.run_readonly(
                    lambda conn: conn.execute("SELECT COUNT(*) FROM mood_state").fetchone()[0]
                ),
            )
            assert rows[0]["warmth"] == pytest.approx(0.88)
            assert rows[1]["energy"] == pytest.approx(0.91)
            assert rows[2] == 1
        finally:
            file_store.close()

    asyncio.run(scenario())


def test_sqlite_initialize_creates_wave1_hot_path_indexes(tmp_path):
    """SQLiteDatabase.initialize creates the companion hot-path composite indexes."""
    import sqlite3

    from astrbot.core.db.sqlite import SQLiteDatabase

    db_path = tmp_path / "wave1_idx.db"

    async def scenario():
        db = SQLiteDatabase(str(db_path))
        try:
            await db.initialize()
        finally:
            await db.engine.dispose()

    asyncio.run(scenario())
    conn = sqlite3.connect(str(db_path))
    try:
        names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
    finally:
        conn.close()
    expected = {
        "ix_companion_heads_kind_entry",
        "ix_companion_vector_jobs_lookup",
        "ix_companion_vector_jobs_state",
        "ix_history_summary_domain_conv_state",
    }
    assert expected <= names
