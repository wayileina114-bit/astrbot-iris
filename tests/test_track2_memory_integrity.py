"""Track 2 regressions for replay, actor, lineage, dossier and recall integrity."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from astrbot.core.agent.message import HistorySourceBinding, Message, SourceReference
from astrbot.core.companion import continuity as continuity_module
from astrbot.core.companion import dossier as dossier_module
from astrbot.core.companion import memory as memory_module
from astrbot.core.companion.dossier import DossierService
from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.history import HistorySources, filter_history_messages
from astrbot.core.companion.memory import MemoryService
from astrbot.core.companion.memory_references import (
    ACTOR_SCOPED_KINDS,
    NAMESPACE,
    MemoryReferences,
    revision_invalidates,
)
from astrbot.core.companion.notes import CompanionNotes
from astrbot.core.companion.temporal import parse_time_intent
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalSourceGrant,
    ExternalSourceHead,
    ExternalSourceRevision,
    SourceHead,
    SourceRevision,
)
from astrbot.core.platform.message_type import MessageType
from astrbot.core.source_manager import SourceManager


class _Event:
    """Event stub whose extras follow replay copies instead of a stale dict."""

    def __init__(self, *, sender="speaker-a", group="group-1"):
        self.sender = sender
        self.group = group
        self._extras = {"_trace_persona_id": "persona"}
        self.message_obj = SimpleNamespace(
            sender=SimpleNamespace(sender_id=sender), raw_message=""
        )

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_sender_id(self):
        return self.sender

    def get_group_id(self):
        return self.group

    def get_self_id(self):
        return "self"

    def get_platform_name(self):
        return "platform"

    def get_platform_id(self):
        return "platform-id"

    def get_message_type(self):
        return MessageType.GROUP_MESSAGE if self.group else MessageType.FRIEND_MESSAGE

    def get_session_id(self):
        return self.group or self.sender


def _event(*, sender="speaker-a", group="group-1"):
    return _Event(sender=sender, group=group)


def _authority(session):
    @asynccontextmanager
    async def transaction(*_args, **_kwargs):
        yield session, {}

    return SimpleNamespace(
        context=SimpleNamespace(),
        domain=lambda _event: "domain",
        _feedback_transaction=transaction,
    )


def _ref(identifier, revision):
    return identifier, hashlib.sha256(str(revision).encode()).hexdigest()


def _source(head_revision=2, allowed=True):
    return SourceHead(
        scope="scope", source_id="old-message", revision=head_revision, allowed=allowed
    )


async def _replay_database(head, revisions=(1, 2), tombstones=False):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(head)
        for revision in revisions:
            session.add(
                SourceRevision(
                    scope="scope",
                    source_id=head.source_id,
                    revision=str(revision),
                    content=json.dumps({"text": "old assistant reply"}),
                )
            )
        if tombstones:
            for revision in session.new:
                if (
                    isinstance(revision, SourceRevision)
                    and revision.source_id == head.source_id
                    and revision.revision == "1"
                ):
                    revision.content = json.dumps(
                        {"_privacy": {"action": "scrub", "min_valid_revision": "1"}}
                    )
        await session.commit()
    return engine, factory


def test_additive_revision_replay_is_valid_but_redact_and_revocation_fail_closed():
    async def scenario():
        engine, factory = await _replay_database(_source())
        try:
            history = HistorySources(
                SimpleNamespace(
                    database=SimpleNamespace(),
                    sources=SimpleNamespace(_scope=lambda _event: "scope"),
                )
            )
            async with factory() as session:
                refs = (SimpleNamespace(scope="scope", message_id="old-message", revision="1"),)
                assert await history._replay_sources_available(session, refs)
                assert not await history._replay_sources_available(
                    session, (SimpleNamespace(scope="scope", message_id="old-message", revision="3"),)
                )
            engine2, factory2 = await _replay_database(_source(allowed=False))
            try:
                async with factory2() as session:
                    assert not await history._replay_sources_available(session, refs)
            finally:
                await engine2.dispose()
            engine3, factory3 = await _replay_database(_source(), tombstones=True)
            try:
                async with factory3() as session:
                    assert not await history._replay_sources_available(session, refs)
            finally:
                await engine3.dispose()
        finally:
            await engine.dispose()

    asyncio.run(scenario())


async def _add_companion_tombstone(factory, *, payload, allowed=True):
    async with factory() as session:
        session.add(
            CompanionHead(
                domain="domain", kind="memory", entry_id="privacy", revision=1,
                allowed=allowed,
            )
        )
        session.add(
            CompanionRevision(
                domain="domain", kind="memory", entry_id="privacy", revision=1,
                payload=json.dumps(payload),
                source_refs=json.dumps(
                    [{"message_id": "old-message", "revision": "1", "scope": "scope"}]
                ),
                created_at=1.0,
            )
        )
        await session.commit()


def test_native_privacy_floor_invalidates_only_older_replay():
    async def scenario():
        engine, factory = await _replay_database(_source())
        try:
            await _add_companion_tombstone(
                factory,
                payload={"_privacy": {"action": "redact", "min_valid_revision": "2"}},
            )
            history = HistorySources(
                SimpleNamespace(
                    database=SimpleNamespace(),
                    sources=SimpleNamespace(_scope=lambda _event: "scope"),
                )
            )
            async with factory() as session:
                (await session.get(SourceRevision, ("scope", "old-message", "1"))).content = json.dumps({"_privacy": {"action": "scrub", "min_valid_revision": "2"}})
                await session.commit()
                older = (SimpleNamespace(scope="scope", message_id="old-message", revision="1"),)
                boundary = (SimpleNamespace(scope="scope", message_id="old-message", revision="2"),)
                assert not await history._replay_sources_available(session, older)
                assert await history._replay_sources_available(session, boundary)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_denied_native_head_rejects_even_with_stored_revision():
    async def scenario():
        history = HistorySources(
            SimpleNamespace(
                database=SimpleNamespace(),
                sources=SimpleNamespace(_scope=lambda _event: "scope"),
            )
        )
        refs = (SimpleNamespace(scope="scope", message_id="old-message", revision="1"),)
        for allowed in (False,):
            engine, factory = await _replay_database(_source(allowed=allowed))
            try:
                async with factory() as session:
                    assert not await history._replay_sources_available(session, refs)
            finally:
                await engine.dispose()

    asyncio.run(scenario())


def test_later_native_scrub_invalidates_older_history_replay():
    async def scenario():
        engine, factory = await _replay_database(_source())
        try:
            async with factory() as session:
                session.add(
                    SourceRevision(
                        scope="scope", source_id="old-message", revision="3",
                        content=json.dumps({"_privacy": {"action": "scrub"}}),
                    )
                )
                await session.commit()
            history = HistorySources(
                SimpleNamespace(
                    database=SimpleNamespace(),
                    sources=SimpleNamespace(_scope=lambda _event: "scope"),
                )
            )
            async with factory() as session:
                refs = (SimpleNamespace(scope="scope", message_id="old-message", revision="1"),)
                assert not await history._replay_sources_available(session, refs)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_base_chain_is_intra_turn_only():
    async def scenario():
        event = _event()
        authority = SimpleNamespace(
            database=SimpleNamespace(),
            domain=lambda _event: "domain",
            sources=SimpleNamespace(_scope=lambda _event: "scope"),
        )
        history = HistorySources(authority)
        history.sources = SimpleNamespace(_scope=lambda _event: "scope")
        history._injected_refs = lambda *_args: ()
        history._native_injected_refs = lambda *_args: ()
        prepared = PreparedCompanionInput(
            domain="domain",
            current_id="current",
            sources=(PreparedSource(
                message_id="current", revision=_ref("current", 1)[1],
                sender_id="speaker-a", mentions=(), text="question",
            ),),
        )
        event.set_extra("_companion_prepared", prepared)
        old = HistorySourceBinding("scope", "persona", (_ref("old", 1),))
        input_binding = HistorySourceBinding("scope", "persona", (_ref("current", 1),))
        event.set_extra("_companion_history_binding", input_binding)
        cross_turn = [
            Message(role="user", content="old question"),
            Message(role="assistant", content="old answer"),
            Message(role="user", content="new question"),
            Message(role="assistant", content="new answer"),
        ]
        cross_turn[1]._source_binding = old
        history.bind_tail(event, cross_turn, prefix_length=3)
        assert cross_turn[3]._source_binding.base == input_binding
        assert cross_turn[3]._source_binding.base.base is None
        event.set_extra("_companion_history_binding", None)
        intra_turn = [
            Message(role="user", content="new question"),
            Message(role="assistant", content="new partial answer"),
            Message(role="assistant", content="new answer"),
        ]
        intra_turn[1]._source_binding = HistorySourceBinding(
            "scope", "persona", (_ref("partial", 1),), base=old
        )
        history.bind_tail(event, intra_turn, prefix_length=2)
        assert intra_turn[2]._source_binding.base.base is old
        assert set(intra_turn[2]._source_binding.base.source_refs) == {
            _ref("partial", 1), _ref("old", 1)
        }

    asyncio.run(scenario())


def test_provider_view_slices_before_walking_transitive_bindings():
    messages = [
        Message(role="user" if index % 2 == 0 else "assistant", content=str(index))
        for index in range(100)
    ]
    assert HistorySources._recent_history_view(messages) == messages[-40:]
    for message in messages:
        message._source_binding = HistorySourceBinding(
            "other-scope", "persona", (_ref("other", 1),)
        )
    # No transitive walk is needed to compute the bounded view: the prefix
    # above contains 60 older bindings that must never enter provider work.
    assert all("other-scope" == message._source_binding.scope for message in messages[-40:])


def test_actor_scope_group_replay_requires_public_replay_marker():
    references = object.__new__(MemoryReferences)
    group_payload = {
        "memory_kind": next(iter(ACTOR_SCOPED_KINDS)),
        "memory_actor": "speaker-b",
        "replay_mode": "group",
    }
    injection = _event(sender="speaker-a")
    replay = _event(sender="speaker-a")
    replay.set_extra("_companion_history_replay", True)
    replay.set_extra("_companion_group_replay", True)
    assert not references._actor_payload_allowed(group_payload, injection)
    assert references._actor_payload_allowed(group_payload, replay)
    legacy_payload = {key: value for key, value in group_payload.items() if key != "replay_mode"}
    assert references._actor_payload_allowed(legacy_payload, replay)
    assert references._actor_payload_allowed(
        {**group_payload, "memory_actor": "speaker-a"}, injection
    )
    private_event = _event(group=None)
    private_event.set_extra("_companion_history_replay", True)
    private_event.set_extra("_companion_group_replay", True)
    assert not references._actor_payload_allowed(group_payload, private_event)


def test_live_group_issue_marks_actor_payload_for_replay():
    async def scenario():
        event = _event(sender="speaker-a", group="group-1")
        prepared = PreparedCompanionInput(domain="domain", current_id="current", sources=())
        event.set_extra("_companion_prepared", prepared)
        references = object.__new__(MemoryReferences)
        references.current = lambda _event: True
        references.authority = SimpleNamespace(domain=lambda _event: "domain")
        references.sources = SimpleNamespace(
            _scope=lambda _event: "scope",
            observe_external_source=AsyncMock(return_value={"revision": "1"}),
            read_external_source=AsyncMock(
                return_value={"state": "available", "revision": "1"}
            ),
        )
        engine, factory = await _replay_database(_source())
        references.sources.database = SimpleNamespace(get_db=factory)
        references.sources.share_source_validation_rows = (
            SourceManager.share_source_validation_rows
        )
        try:
            issued = await references.issue(
                event,
                [{"memory_id": "memory-id", "revision": 2}],
                kind="reflection",
            )
        finally:
            await engine.dispose()
        assert len(issued) == 1
        payload = references.sources.observe_external_source.await_args.args[3]
        assert payload["replay_mode"] == "group"
        assert references(
            event,
            {"payload": payload},
            {"persona_id": "persona"},
        )
        other_domain = object.__new__(MemoryReferences)
        other_domain.current = lambda _event: True
        other_domain.authority = SimpleNamespace(domain=lambda _event: "other-domain")
        assert not other_domain(event, {"payload": payload}, {"persona_id": "persona"})

    asyncio.run(scenario())


def test_privacy_floor_is_inclusive_at_clean_revision():
    payload = {"_privacy": {"action": "redact", "min_valid_revision": 2}}
    assert revision_invalidates(
        payload, marker_revision=2, ref_revision=1
    )
    assert not revision_invalidates(
        payload, marker_revision=2, ref_revision=2
    )
    assert not revision_invalidates(
        payload, marker_revision=3, ref_revision=3
    )


def test_replay_lineage_keeps_intermediate_privacy_floor_after_additive_update():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                session.add(
                    CompanionHead(
                        domain="domain", kind="memory", entry_id="memory-id", revision=3
                    )
                )
                for revision, payload in (
                    (1, {"content": "old"}),
                    (2, {"_privacy": {"action": "redact", "min_valid_revision": 2}}),
                    (3, {"content": "clean additive update"}),
                ):
                    session.add(
                        CompanionRevision(
                            domain="domain",
                            kind="memory",
                            entry_id="memory-id",
                            revision=revision,
                            payload=json.dumps(payload),
                            source_refs=json.dumps(
                                [{"message_id": "old-message", "revision": "1", "scope": "scope"}]
                            ),
                            created_at=float(revision),
                        )
                    )
                session.add(
                    SourceHead(
                        scope="scope", source_id="old-message", revision="1", allowed=True
                    )
                )
                await session.commit()
                references = object.__new__(MemoryReferences)
                references.sources = SimpleNamespace(_scope=lambda _event: "scope")
                for revision, expected in ((1, False), (2, True), (3, True)):
                    assert await references._replay_lineage_allowed(
                        session,
                        _event(),
                        domain="domain",
                        kind="memory",
                        pairs=(("memory-id", revision),),
                    ) is expected
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_replay_lineage_accepts_cross_scope_native_source_refs():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                session.add(
                    CompanionHead(
                        domain="domain", kind="reflection", entry_id="memory-id", revision=1
                    )
                )
                session.add(
                    CompanionRevision(
                        domain="domain",
                        kind="reflection",
                        entry_id="memory-id",
                        revision=1,
                        payload="{}",
                        source_refs=json.dumps(
                            [{"message_id": "owner-message", "revision": "1", "scope": "owner-scope"}]
                        ),
                        created_at=1.0,
                    )
                )
                head = SourceHead(
                    scope="owner-scope", source_id="owner-message", revision="1", allowed=True
                )
                session.add(head)
                await session.commit()
                references = object.__new__(MemoryReferences)
                references.sources = SimpleNamespace(_scope=lambda _event: "scope")
                assert await references._replay_lineage_allowed(
                    session,
                    _event(),
                    domain="domain",
                    kind="reflection",
                    pairs=(("memory-id", 1),),
                )
                head.allowed = False
                await session.commit()
                assert not await references._replay_lineage_allowed(
                    session,
                    _event(),
                    domain="domain",
                    kind="reflection",
                    pairs=(("memory-id", 1),),
                )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def _dossier_content(char, count=100):
    return "\n".join(
        [f"## {heading}\n{char * count}" for heading in (
            "这个群是什么", "相处与规矩", "重要的事", "最近的状态", "进行中的事"
        )]
    )


def test_dossier_shrink_guard_survives_missing_immediate_revision(monkeypatch):
    async def scenario():
        prior = CompanionRevision(
            domain="domain",
            kind="companion_dossier",
            entry_id="target",
            revision=1,
            payload=json.dumps({"content": _dossier_content("旧")}),
            source_refs="[]",
            created_at=1.0,
        )
        head = CompanionHead(
            domain="domain", kind="companion_dossier", entry_id="target", revision=2
        )

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        session = factory()
        session.add_all((prior, head))
        await session.commit()

        authority = _authority(session)
        service = DossierService(authority)
        authority.memory = MemoryService(authority)
        authority.history = SimpleNamespace(_injected_refs=lambda *_args: ())
        monkeypatch.setattr(service, "_policy", lambda _injection: (True, 10000, 1000, 7))
        monkeypatch.setattr(service, "_target", lambda _event: ("group", "group-1", "target"))
        monkeypatch.setattr(dossier_module, "memory_scope_enabled", AsyncMock(return_value=True))
        evidence = {
            "current": SimpleNamespace(
                source_kind="platform_message", sender_id="speaker-a", revision="1"
            )
        }

        @asynccontextmanager
        async def transaction(*_args, **_kwargs):
            yield session, evidence

        authority._feedback_transaction = transaction
        authority.sources = SimpleNamespace(
            _scope=lambda _event: "scope",
            read_in_session=AsyncMock(return_value={"state": "available"}),
        )
        prepared = SimpleNamespace(current_id="current", sources=(), execution=None)
        result = await service.update(
            _event(), prepared, content=_dossier_content("新", 1), expected_revision=2
        )
        assert result["code"] == "stable_section_shrinkage_blocked"
        assert result["previous_stable_chars"] == 300
        await session.close()
        await engine.dispose()

    asyncio.run(scenario())


def test_dossier_hidden_base_without_clean_ancestor_cannot_be_rewritten():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add(CompanionHead(domain="domain", kind="companion_dossier", entry_id="target", revision=1))
            session.add(CompanionRevision(domain="domain", kind="companion_dossier", entry_id="target", revision=1, payload="broken", source_refs="[]", created_at=1.0))
            await session.commit()
            @asynccontextmanager
            async def transaction(*_args, **_kwargs):
                yield session, {"current": SimpleNamespace(sender_id="speaker-a", source_kind="platform_message", revision="1")}

            authority = _authority(session)
            authority._feedback_transaction = transaction
            authority.context = SimpleNamespace(companion_configuration={})
            authority.sources = SimpleNamespace(
                _scope=lambda _event: "scope",
                read_in_session=AsyncMock(return_value={"state": "available", "scope": "scope", "message_id": "native", "revision": "1", "text": "hello"}),
            )
            service = DossierService(authority)
            authority.memory = SimpleNamespace(_latest_valid_prior_revision=AsyncMock(return_value=None))
            service._policy = lambda _injection: (True, 10000, 1000, 7)
            service._target = lambda _event: ("group", "group-1", "target")
            service._read_in_session = AsyncMock(return_value=None)
            result = await service.update(_event(), SimpleNamespace(current_id="current", sources=()), content=_dossier_content("新"), expected_revision=1, base_visible=False)
            assert result["code"] == "base_not_visible"
        await engine.dispose()

    asyncio.run(scenario())


def test_remember_derivation_does_not_copy_ambient_injection_set():
    async def scenario():
        authority = SimpleNamespace(
            database=SimpleNamespace(),
            domain=lambda _event: "domain",
            sources=SimpleNamespace(
                _scope=lambda _event: "scope",
                read_in_session=AsyncMock(return_value={"state": "available", "sender_id": "speaker-a", "mentions": [], "text": "likes tea"}),
                read_many_in_session=AsyncMock(
                    return_value={_ref("native", 1): {"state": "available"}}
                ),
            ),
            history=SimpleNamespace(_injected_refs=lambda *_args: ()),
            _interpretation_dependencies_available=AsyncMock(return_value=True),
        )
        service = MemoryService(authority)
        event = _event()
        event.set_extra(
            "_companion_history_binding",
            HistorySourceBinding(
                "scope", "persona", (_ref("old", 1),),
                external_refs=(),
            ),
        )
        # A successful state for a different source must not validate "old".
        with pytest.raises(ValueError, match="Consumed native source"):
            await service._consumed_dependencies(None, event, None, "memory-id", None)
        authority.sources.read_many_in_session.return_value = {
            _ref("old", 1): {"state": "available"}
        }
        refs, dependencies = await service._consumed_dependencies(
            None, event, None, "memory-id", None
        )
        assert refs == [{"message_id": "old", "revision": _ref("old", 1)[1]}]
        assert dependencies == {"memory": [], "external": [], "native": []}

    asyncio.run(scenario())


def test_latest_valid_prior_revision_skips_broken_refs():
    async def scenario():
        service = MemoryService(SimpleNamespace())
        valid = SimpleNamespace(revision=1, payload="{}", source_refs="[]")
        broken = SimpleNamespace(revision=2, payload="not-json", source_refs="[]")

        denied = SimpleNamespace(
            source_refs=json.dumps([{"message_id": "native", "revision": "1"}]),
            payload=json.dumps({"content": "denied"}),
        )

        class Result:
            def scalars(self):
                return self.all()

            def all(self):
                return [broken, denied, valid]

        class HeadResult:
            def all(self):
                return [("native", False, False)]

        session = SimpleNamespace(
            execute=AsyncMock(side_effect=[Result(), HeadResult()]),
            get=AsyncMock(
                return_value=SimpleNamespace(
                    allowed=False, conflicted=False, revision="1"
                )
            ),
        )
        assert await service._latest_valid_prior_revision(
            session, "domain", "memory", "memory-id", 3
        ) is valid

    asyncio.run(scenario())


def test_casual_today_does_not_force_empty_temporal_recall():
    casual = parse_time_intent("今天猫咪很可爱")
    assert not casual.active
    explicit = parse_time_intent("今天聊了什么", now=__import__("datetime").datetime(2026, 12, 8))
    assert explicit.active
    assert explicit.source == "today"


def test_legacy_lexical_recall_is_demoted_without_removal():
    from astrbot.core.companion.memory import _lexical_score_multiplier

    now = 1_800_000_000.0
    legacy = _lexical_score_multiplier({"_legacy_import": True}, now - 60, now)
    current = _lexical_score_multiplier({}, now - 60, now)
    assert 0 < legacy < current


def test_history_replay_event_is_callable_from_instance():
    history = HistorySources(
        SimpleNamespace(
            database=SimpleNamespace(),
            sources=SimpleNamespace(_scope=lambda _event: "scope"),
        )
    )
    original = _event(group="group-1")
    replay = history._history_replay_event(original)
    assert replay is not original
    assert replay._extras["_companion_history_replay"] is True
    assert replay._extras["_companion_group_replay"] is True
    assert original.get_extra("_companion_history_replay") is None


@pytest.mark.parametrize("group", [None, "group-1"])
def test_history_replay_event_copies_extras_and_sets_dm_group_flags(group):
    original = _event(group=group)
    original.set_extra("_companion_group_replay", True)
    original.set_extra("custom", 7)
    replay = HistorySources._history_replay_event(original)
    assert replay._extras["_companion_history_replay"] is True
    assert replay._extras.get("_companion_group_replay") is (True if group is not None else None)
    assert replay._extras["custom"] == 7
    assert "_companion_history_replay" not in original._extras


@pytest.mark.parametrize(
    ("head_revision", "native_revision", "allowed", "scrub", "expected"),
    [
        ("2", "1", True, False, True),  # normal native / additive head bump
        ("opaque-a", "opaque-a", True, False, True),
        ("opaque-a", "opaque-b", True, False, False),
        ("2", "1", False, False, False),
        ("2", "1", True, True, False),
    ],
)
def test_replay_sources_available_native_privacy_cases(
    head_revision, native_revision, allowed, scrub, expected
):
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add(SourceHead(scope="scope", source_id="native", revision=head_revision, allowed=allowed))
            session.add(SourceRevision(
                scope="scope", source_id="native", revision=native_revision,
                content=json.dumps({"_privacy": {"action": "scrub", "min_valid_revision": "1"}} if scrub else {}),
            ))
            await session.commit()
            history = HistorySources(SimpleNamespace(database=SimpleNamespace(), sources=SimpleNamespace(_scope=lambda _event: "scope")))
            assert await history._replay_sources_available(
                session, (SimpleNamespace(scope="scope", message_id="native", revision=native_revision),), domain="domain"
            ) is expected
        await engine.dispose()

    asyncio.run(scenario())


def test_replay_sources_available_uses_indexed_keyed_in_reads():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        statements = []
        from sqlalchemy import event as sa_event
        sa_event.listen(engine.sync_engine, "before_cursor_execute", lambda _c, _u, statement, parameters, _ctx, _e: statements.append((statement, parameters)))
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add(SourceHead(scope="scope", source_id="wanted", revision="2", allowed=True))
            session.add(SourceRevision(scope="scope", source_id="wanted", revision="1", content="{}"))
            for index in range(200):
                session.add(SourceRevision(scope="other", source_id=f"unrelated-{index}", revision="1", content="{}"))
            await session.commit()
            statements.clear()
            history = HistorySources(SimpleNamespace(database=SimpleNamespace(), sources=SimpleNamespace(_scope=lambda _event: "scope")))
            assert await history._replay_sources_available(session, (SimpleNamespace(scope="scope", message_id="wanted", revision="1"),))
            revision_reads = [(sql, params) for sql, params in statements if "FROM source_revisions" in sql]
            assert revision_reads
            for sql, params in revision_reads:
                assert " IN " in sql
                if isinstance(params, list):
                    assert len(params) == 1, repr(params)
                    params = params[0]
                if isinstance(params, (tuple, list)) and params and isinstance(params[0], dict):
                    params = params[0]
                async with engine.connect() as connection:
                    rows = (
                        await connection.exec_driver_sql(
                            "EXPLAIN QUERY PLAN " + sql, params
                        )
                    ).all()
                rendered = " ".join(str(row[-1]) for row in rows)
                assert "SEARCH source_revisions" in rendered
                assert "USING COVERING INDEX" in rendered or "USING INDEX" in rendered
                assert "SCAN source_revisions" not in rendered
        await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("include_resolved", [False, True])
def test_continuity_records_resolved_filter_defaults_to_injection_safe(include_resolved, monkeypatch):
    async def scenario(monkeypatch):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            private_domain = json.dumps(["p", "a", "c", "persona", MessageType.FRIEND_MESSAGE.value, "1"], separators=(",", ":"))
            for entry, kind, status, content in (
                ("active", "commitment", "open", "active"),
                ("done", "commitment", "resolved", "done"),
                ("closed", "open_task", "closure", "closed"),
            ):
                session.add(CompanionHead(domain=private_domain, kind="memory", entry_id=entry, revision=1))
                session.add(CompanionRevision(
                    domain=private_domain, kind="memory", entry_id=entry, revision=1,
                    payload=json.dumps({"content": content, "memory_type": kind, "subject_id": "1", "interpretation": "model_memory", "sensitivity": "private", "continuity_status": status, "_continuity_key": "same", "_continuity_group": "all"}),
                    source_refs=json.dumps([{"message_id": entry, "revision": "1"}]), created_at=1.0,
                ))
            await session.commit()
            event = _event(sender="1", group="100")
            event.is_private_chat = lambda: False
            event.get_platform_name = lambda: "aiocqhttp"
            event.get_message_type = lambda: MessageType.GROUP_MESSAGE
            event.message_obj.raw_message = {"post_type": "message"}
            authority = SimpleNamespace(
                context=SimpleNamespace(companion_configuration={"memory": {}, "identity": {"owner_ids": ["1"]}}),
                domain=lambda _event: json.dumps(["p", "a", "c", "persona", MessageType.GROUP_MESSAGE.value, "100"]),
                sources=SimpleNamespace(
                    source_validation_rows=lambda *_args: {},
                    read_many_in_session=AsyncMock(side_effect=lambda _session, _event, refs, **_kwargs: {ref: {"state": "available", "sender_id": "1", "source_kind": "platform_message"} for ref in refs}),
                ),
            )
            monkeypatch.setattr(continuity_module, "memory_scope_enabled", AsyncMock(return_value=True))
            rows = await continuity_module.continuity_records(authority, session, event, ids={"done"}, include_resolved=include_resolved)
            assert [row[2]["content"] for row in rows] == (["done"] if include_resolved else [])
            default_rows = await continuity_module.continuity_records(authority, session, event, ids={"done"})
            assert default_rows == []
        await engine.dispose()

    asyncio.run(scenario(monkeypatch))


@pytest.mark.asyncio
async def test_commitment_uses_the_verified_followup_message_not_ambient_context():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    event = _event(sender="1")
    event.set_extra(
        "_companion_batch_refs", (("next", "r"), ("other", "r"), ("old", "stale"))
    )
    evidence = {
        mid: PreparedSource(mid, "r", actor, ("1",), "meet at noon")
        for mid, actor in (
            ("start", "1"),
            ("next", "1"),
            ("other", "2"),
            ("quote", "1"),
            ("old", "1"),
        )
    }

    @asynccontextmanager
    async def transaction(_event, prepared, _proposals):
        async with factory() as session, session.begin():
            yield session, {src.message_id: src for src in prepared.sources}

    async def read(_session, _event, mid, *, revision):
        assert revision == "r"
        src = evidence[mid]
        return {
            "state": "available",
            "sender_id": src.sender_id,
            "text": src.text,
            "mentions": list(src.mentions),
        }

    service = MemoryService(
        SimpleNamespace(
            context=SimpleNamespace(companion_configuration={"memory": {}}),
            domain=lambda _: "domain",
            _feedback_transaction=transaction,
            sources=SimpleNamespace(read_in_session=read),
        )
    )
    prepared = PreparedCompanionInput("domain", "start", tuple(evidence.values()))
    proposal = {
        "type": "commitment",
        "key": "meeting",
        "content": "meet at noon",
        "subject_id": "1",
        "source_ids": ["next"],
    }
    try:
        for refs in (["other"], ["quote"], ["old"], ["start", "next"]):
            assert not await service.remember(
                event, prepared, [{**proposal, "source_ids": refs}], automatic=True
            )
        first = await service.remember(event, prepared, [proposal], automatic=True)
        assert first[0]["state"] == "committed"
        async with factory() as session:
            row = await session.get(
                CompanionRevision, ("domain", "memory", first[0]["memory_id"], 1)
            )
            assert json.loads(row.source_refs) == [
                {"message_id": "next", "revision": "r"}
            ]
        single = PreparedCompanionInput("domain", "next", (evidence["next"],))
        second = await service.remember(event, single, [proposal], automatic=True)
        assert second[0] == {**first[0], "state": "duplicate"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("destination_group", ["", "100"])
@pytest.mark.parametrize("closing_status", ["resolved", "closure"])
async def test_corrected_commitment_not_revived_by_cross_window_or_cached_reads(
    tmp_path, destination_group, closing_status
):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'continuity.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    event = _event(sender="1", group=destination_group)
    event.is_private_chat = lambda: not destination_group
    event.get_platform_name = lambda: "aiocqhttp"
    event.message_obj.raw_message = {"post_type": "message"}

    def domain(group):
        kind = MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE
        return json.dumps(
            ["aiocqhttp", "platform", "self", "persona", kind.value, group or "1"],
            separators=(",", ":"),
        )

    async def read_sources(_session, _event, refs, **_kwargs):
        return {
            key: {
                "state": "unavailable" if key[0] == "revoked" else "available",
                "sender_id": "1",
                "source_kind": "platform_message",
            }
            for key in refs
        }

    authority = SimpleNamespace(
        context=SimpleNamespace(
            companion_configuration={"memory": {}, "identity": {"owner_ids": ["1"]}}
        ),
        domain=lambda _: domain(destination_group),
        database=SimpleNamespace(get_db=factory),
        sources=SimpleNamespace(
            source_validation_rows=SourceManager.source_validation_rows,
            share_source_validation_rows=SourceManager.share_source_validation_rows,
            read_many_in_session=read_sources,
            _authority_current=lambda *_: True,
        ),
    )

    async def store(entry, status, stamp):
        identity = {
            "domain": domain("" if destination_group else "200"),
            "kind": "memory",
            "entry_id": entry,
            "revision": 1,
        }
        payload = {
            "content": entry,
            "memory_type": "commitment",
            "subject_id": "1",
            "interpretation": "model_memory",
            "sensitivity": "private" if destination_group else "internal",
            "_continuity_key": "visit",
            "continuity_status": status,
            "_continuity_group": "all",
        }
        async with factory() as session:
            session.add(CompanionHead(**identity))
            session.add(
                CompanionRevision(
                    **identity,
                    payload=json.dumps(payload),
                    created_at=stamp,
                    source_refs=json.dumps([{"message_id": entry, "revision": "r"}]),
                )
            )
            await session.commit()

    async def recall(**kwargs):
        async with factory() as session:
            rows = await continuity_module.continuity_records(
                authority, session, event, **kwargs
            )
            return [row[2]["content"] for row in rows]

    try:
        await store("original", "open", 1.0)
        await store("revoked", closing_status, 2.0)
        assert await recall(ids=["original"]) == ["original"]
        await store("finished", closing_status, 3.0)
        assert await recall(ids=["original"]) == []
        assert await recall(terms=["original"]) == []
        assert await recall(ids=["original"], include_resolved=True) == ["original"]
        async with factory() as session:
            await session.execute(text("BEGIN"))
            SourceManager.share_source_validation_rows(session)
            for replay in (True, False):
                rows = await continuity_module._continuity_records_uncached(
                    authority, session, event, ids=["finished"], include_resolved=replay
                )
                assert bool(rows) is replay
        await store("reopened", "open", 4.0)
        await store("changed", "open", 5.0)
        assert await recall(terms=["original"]) == ["changed"]
    finally:
        await engine.dispose()


def test_personal_corrections_filter_before_time_selection_and_ignore_other_speakers():
    def record(entry, actor, status, stamp):
        return (
            SimpleNamespace(entry_id=entry),
            SimpleNamespace(created_at=stamp),
            {
                "memory_type": "open_task",
                "subject_id": actor,
                "_continuity_key": "project",
                "continuity_status": status,
            },
            [],
        )

    original = record("old", "1", "open", 1)
    other = record("other", "2", "open", 4)
    closed = record("closed", "1", "closure", 2)
    reopened = record("new", "1", "open", 3)
    select = continuity_module.current_personal_records
    assert select([original, closed, other], "1") == []
    assert select([original, closed, reopened, other], "1") == [reopened]
    assert select([original, closed, reopened, other], "2") == [other]


def test_owner_private_note_is_blocked_for_non_owner_friend_dm():
    event = _event(sender="stranger", group=None)
    event.get_message_type = lambda: MessageType.FRIEND_MESSAGE
    event.is_private_chat = lambda: True
    event.get_platform_name = lambda: "aiocqhttp"
    event.message_obj.raw_message = {"post_type": "message"}
    notes = CompanionNotes(SimpleNamespace(companion=SimpleNamespace(domain=lambda _event: json.dumps(["p", "a", "c", "persona", "friend", "stranger"])), sources=SimpleNamespace(_scope=lambda _event: "scope"), companion_configuration={"identity": {"owner_ids": ["1"]}}))
    notes.current = lambda _event: True
    notes.personal_domain = lambda _event: None
    assert not notes.is_owner_private(event)
    owner_event = _event(sender="1", group=None)
    owner_event.is_private_chat = lambda: True
    assert notes.is_owner_private(owner_event)


def test_history_filter_trims_leading_orphan_tools_and_strips_stripped_calls():
    def tool(identifier):
        return Message(role="tool", content="result", tool_call_id=identifier)

    orphaned = [tool("orphan"), Message(role="user", content="hello")]
    assert filter_history_messages(orphaned, [False, True]) == [orphaned[1]]
    messages = [Message(role="user", content="hello"), Message(role="assistant", content="", tool_calls=[{"id": "call-1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]), tool("call-1")]
    assert filter_history_messages(messages, [True, False, True]) == [messages[0]]
    denied = [True, False, True]
    assert filter_history_messages(messages, denied) == [messages[0]]
    assert denied == [True, False, False]
    assert filter_history_messages(messages, [True, True, True]) == messages


def test_minimal_remember_excludes_ambient_external_refs(monkeypatch):
    async def scenario(monkeypatch):
        monkeypatch.setattr(memory_module, "memory_scope_enabled", AsyncMock(return_value=True))
        added = []

        class Session:
            async def get(self, *_args):
                return None

            def add(self, row):
                added.append(row)

            async def flush(self):
                return None

        session = Session()
        evidence = {"current": SimpleNamespace(sender_id="speaker-a", source_kind="platform_message", revision="1", action_targets=())}

        @asynccontextmanager
        async def transaction(*_args, **_kwargs):
            yield session, evidence

        authority = SimpleNamespace(
            context=SimpleNamespace(companion_configuration={"memory": {}}),
            domain=lambda _event: "domain",
            sources=SimpleNamespace(
                _scope=lambda _event: "scope",
                read_in_session=AsyncMock(return_value={"state": "available", "sender_id": "speaker-a", "mentions": [], "text": "likes tea"}),
                read_many_in_session=AsyncMock(return_value={_ref("native", 1): {"state": "available"}}),
            ),
            history=SimpleNamespace(_injected_refs=lambda *_args: ()),
            _feedback_transaction=transaction,
            _interpretation_dependencies_available=AsyncMock(return_value=True),
        )
        service = MemoryService(authority)
        prepared = SimpleNamespace(current_id="current", sources=(), execution=None)
        result = await service.remember(_event(), prepared, [{"key": "tea", "source_ids": ["current"], "content": "likes tea", "memory_type": "preference", "subject_id": "speaker-a"}])
        assert result[0]["state"] == "committed"
        revision = next(row for row in added if isinstance(row, CompanionRevision))
        payload = json.loads(revision.payload)
        assert payload["content"] == "likes tea"
        assert payload.get("_derivation", {}).get("external", []) == []
        assert "_derivation" not in payload

    terms, char_terms = memory_module._extract_lexical_terms("咖 Astral")
    assert "astral" in terms
    assert "咖" in char_terms
    assert "" not in terms

    asyncio.run(scenario(monkeypatch))


@pytest.mark.parametrize(("query", "content", "found"), [("Astral", "astral project", True), ("咖 Astral", "咖啡", False)])
def test_recall_ascii_bigram_admitted_and_lone_cjk_pruned(query, content, found, monkeypatch):
    async def scenario(monkeypatch):
        @asynccontextmanager
        async def get_db():
            yield SimpleNamespace(execute=AsyncMock())

        authority = SimpleNamespace(
            context=SimpleNamespace(companion_configuration={}),
            domain=lambda _event: "domain",
            database=SimpleNamespace(get_db=get_db),
            sources=SimpleNamespace(share_source_validation_rows=lambda _session: None),
        )
        service = MemoryService(authority)
        head = CompanionHead(domain="domain", kind="memory", entry_id="m", revision=1)
        revision = CompanionRevision(domain="domain", kind="memory", entry_id="m", revision=1, payload="{}", source_refs="[]", created_at=1.0)
        records = [(head, revision, {"content": content, "memory_type": "observation"}, [])]
        service._recall_records = AsyncMock(return_value=records)
        monkeypatch.setattr(memory_module, "memory_read_policy", AsyncMock(return_value=SimpleNamespace(enabled=True, limit=12, character_budget=10000)))
        result = await service.recall(_event(), query, for_tool=True)
        assert bool(result) is found
        assert all(row["content"] != "咖啡" for row in result)

    asyncio.run(scenario(monkeypatch))


def test_self_action_quality_weight_is_bounded_and_lower_than_preferences():
    from astrbot.core.companion.memory import _MEMORY_TYPE_QUALITY_WEIGHTS

    assert 0 < _MEMORY_TYPE_QUALITY_WEIGHTS["self_action"] < _MEMORY_TYPE_QUALITY_WEIGHTS["preference"]


@asynccontextmanager
async def _real_history_runtime(tmp_path):
    """A fresh SQLite database with real managers and no policy mocks."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'history.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)

    @asynccontextmanager
    async def get_db(**_kwargs):
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session

    @asynccontextmanager
    async def feedback_transaction(*_args, **_kwargs):
        async with get_db() as session:
            yield session, None

    database = SimpleNamespace(get_db=get_db)
    sources = SourceManager(database)
    context = SimpleNamespace(
        companion_configuration={"memory": {"enabled": True}},
        companion_hooks=SimpleNamespace(active=True, context=None),
    )
    context.companion_hooks.context = context
    context.companion = SimpleNamespace(
        context=context,
        sources=sources,
        database=database,
        _feedback_transaction=feedback_transaction,
        domain=SourceManager._scope,
        _legacy_memory_available=lambda _memory: True,
    )
    context.sources = sources
    context.companion_memory_references = MemoryReferences(context)
    context.companion_memory_references.initialize()
    context.companion_hooks = SimpleNamespace(active=True, context=context)
    sources.external_source_policies[NAMESPACE] = context.companion_memory_references
    try:
        yield SimpleNamespace(
            sources=sources,
            context=context,
            history=HistorySources(context.companion),
            database=database,
        ), async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _seed_real_history(factory, event, *, actor_kind=None):
    """Seed a native origin, memory interpretation, and historical reply binding."""
    scope = SourceManager._scope(event)
    sender = event.get_sender_id()
    payload = {
        "source_kind": "memory_interpretation",
        "memory_domain": scope,
        **({"memory_kind": actor_kind, "memory_actor": sender} if actor_kind else {}),
        **({"replay_mode": "group"} if actor_kind and event.get_group_id() else {}),
        "memory_refs": [{"memory_id": "memory-1", "revision": 1}],
        "sender_id": event.get_self_id(),
        "text": "",
        "assets": [],
    }
    encoded = json.dumps(payload, separators=(",", ":"))
    revision = hashlib.sha256(encoded.encode()).hexdigest()
    native_revisions = {}
    native_contents = {}
    for source_id, source_sender in (
        ("origin", sender), ("current", sender), ("assistant-a", "self")
    ):
        content = json.dumps(
            {
                "source_kind": "platform_message",
                "sender_id": source_sender,
                "text": source_id,
                "assets": [],
                "origin_sources": [],
            }
        )
        native_contents[source_id] = content
        native_revisions[source_id] = hashlib.sha256(content.encode()).hexdigest()
    native_revision = native_revisions["origin"]
    external_ref = SourceReference(
        scope=scope,
        namespace=NAMESPACE,
        source_id="memory-source",
        revision=revision,
        persona_id="persona",
    )
    async with factory() as session:
        for source_id, source_sender in (
            ("origin", sender),
            ("current", sender),
            ("assistant-a", "self"),
        ):
            native_revision = native_revisions[source_id]
            session.add(
                SourceHead(
                    scope=scope,
                    source_id=source_id,
                    revision=native_revision,
                    allowed=True,
                    conflicted=False,
                )
            )
            session.add(
                SourceRevision(
                    scope=scope,
                    source_id=source_id,
                    revision=native_revision,
                    content=native_contents[source_id],
                )
            )
        session.add(
            CompanionHead(domain=scope, kind=actor_kind or "memory", entry_id="memory-1", revision=1)
        )
        session.add(
            CompanionRevision(
                domain=scope,
                kind=actor_kind or "memory",
                entry_id="memory-1",
                revision=1,
                payload=json.dumps({"text": "remember this"}),
                source_refs=json.dumps(
                    [
                        {
                            "message_id": "origin",
                            "revision": native_revisions["origin"],
                            "scope": scope,
                        }
                    ]
                ),
                created_at=1.0,
            )
        )
        session.add(
            ExternalSourceHead(
                scope=scope,
                namespace=NAMESPACE,
                source_id="memory-source",
                revision=revision,
                allowed=True,
            )
        )
        session.add(
            ExternalSourceRevision(
                scope=scope,
                namespace=NAMESPACE,
                source_id="memory-source",
                revision=revision,
                payload=encoded,
                observed_at=1.0,
            )
        )
        session.add(
            ExternalSourceGrant(
                scope=scope,
                namespace=NAMESPACE,
                source_id="memory-source",
                persona_id="persona",
                origin_id="origin",
                origin_revision=native_revisions["origin"],
                granted_by="test",
                source_revision=revision,
            )
        )
        await session.commit()
    assistant = Message(role="assistant", content="historical assistant reply")
    assistant._source_binding = HistorySourceBinding(
        scope,
        "persona",
        (
            ("assistant-a", native_revisions["assistant-a"]),
            ("origin", native_revisions["origin"]),
        ),
        external_refs=(external_ref,),
    )
    event.set_extra(
        "_companion_prepared",
        PreparedCompanionInput(
            domain=scope,
            current_id="current",
            sources=(
                PreparedSource(
                    message_id="current",
                    revision=native_revision,
                    sender_id=sender,
                    mentions=(),
                    text="next turn",
                ),
            ),
        ),
    )
    return [assistant], external_ref


def test_live_provider_owner_dm_real_external_history_and_fail_closed(tmp_path):
    async def scenario():
        async with _real_history_runtime(tmp_path) as (runtime, factory):
            event = _event(sender="owner", group=None)
            messages, external_ref = await _seed_real_history(factory, event)
            view = await runtime.history.provider_view(event, messages, record_exposure=False)
            assert view == messages

            # Additive memory revisions remain valid historical evidence.
            async with factory() as session:
                head = await session.get(
                    CompanionHead, (SourceManager._scope(event), "memory", "memory-1")
                )
                head.revision = 2
                session.add(
                    CompanionRevision(
                        domain=head.domain,
                        kind=head.kind,
                        entry_id=head.entry_id,
                        revision=2,
                        payload=json.dumps({"text": "expanded memory"}),
                        source_refs=json.dumps(
                            [
                                {
                                    "message_id": "origin",
                                    "revision": messages[0]._source_binding._refs[-1][1],
                                    "scope": head.domain,
                                }
                            ]
                        ),
                        created_at=2.0,
                    )
                )
                await session.commit()
            assert await runtime.history.provider_view(event, messages, record_exposure=False) == messages

            # A privacy floor invalidates the cited older memory revision.
            async with factory() as session:
                head.revision = 3
                session.add(
                    CompanionRevision(
                        domain=head.domain,
                        kind=head.kind,
                        entry_id=head.entry_id,
                        revision=3,
                        payload=json.dumps(
                            {"_privacy": {"action": "scrub", "min_valid_revision": 2}}
                        ),
                        source_refs=json.dumps(
                            [
                                {
                                    "message_id": "origin",
                                    "revision": messages[0]._source_binding._refs[-1][1],
                                    "scope": head.domain,
                                }
                            ]
                        ),
                        created_at=3.0,
                    )
                )
                await session.commit()
            assert await runtime.history.provider_view(event, messages, record_exposure=False) == []

            # Each live head can independently revoke replay, fail closed.
            async with factory() as session:
                await session.execute(
                    text(
                        "DELETE FROM companion_revisions WHERE revision = 2 "
                        "AND payload LIKE '%_privacy%'"
                    )
                )
                for model, identity in (
                    (CompanionHead, (head.domain, head.kind, head.entry_id)),
                    (SourceHead, (head.domain, "origin")),
                    (ExternalSourceHead, (head.domain, NAMESPACE, "memory-source")),
                ):
                    row = await session.get(model, identity)
                    row.allowed = False
                    await session.commit()
                    assert await runtime.history.provider_view(event, messages, record_exposure=False) == []
                    row.allowed = True
                    await session.commit()

                native = await session.get(SourceHead, (head.domain, "origin"))
                native.conflicted = True
                await session.commit()
                assert await runtime.history.provider_view(event, messages, record_exposure=False) == []
                native.conflicted = False
                await session.commit()

    asyncio.run(scenario())


def test_live_provider_group_replay_keeps_other_actor_reply_but_injection_denies(tmp_path):
    async def scenario():
        async with _real_history_runtime(tmp_path) as (runtime, factory):
            event_a = _event(sender="speaker-a", group="group-1")
            messages, external_ref = await _seed_real_history(
                factory, event_a, actor_kind="reflection"
            )
            event_b = _event(sender="speaker-b", group="group-1")
            current_content = json.dumps(
                {
                    "source_kind": "platform_message",
                    "sender_id": "speaker-b",
                    "text": "current",
                    "assets": [],
                    "origin_sources": [],
                }
            )
            current_revision = hashlib.sha256(current_content.encode()).hexdigest()
            async with factory() as session:
                head = await session.get(
                    SourceHead, (SourceManager._scope(event_b), "current")
                )
                head.revision = current_revision
                head.allowed = True
                head.conflicted = False
                session.add(
                    SourceRevision(
                        scope=SourceManager._scope(event_b),
                        source_id="current",
                        revision=current_revision,
                        content=current_content,
                    )
                )
                await session.commit()
            event_b.set_extra(
                "_companion_prepared",
                PreparedCompanionInput(
                    domain=SourceManager._scope(event_b),
                    current_id="current",
                    sources=(
                        PreparedSource(
                            message_id="current",
                            revision=current_revision,
                            sender_id="speaker-b",
                            mentions=(),
                            text="speaker-b continues",
                        ),
                    ),
                ),
            )
            assert await runtime.history.provider_view(event_b, messages, record_exposure=False) == messages
            async with runtime.database.get_db() as session:
                await session.execute(text("BEGIN"))
                runtime.sources.share_source_validation_rows(session)
                strict = await runtime.sources.external_revision_access_in_session(
                    session, event_b, {external_ref}
                )
                replay_event = runtime.history._history_replay_event(event_b)
                replay = await runtime.sources.external_revision_access_in_session(
                    session, replay_event, {external_ref}
                )
            assert not strict.get(external_ref, False)
            assert replay.get(external_ref, False)

    asyncio.run(scenario())
