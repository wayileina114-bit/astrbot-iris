"""Integration coverage for scheduled consolidation review markers."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from astrbot.core.companion.consolidation import record_consolidation_turn
from astrbot.core.companion.consolidation_schedule import build_domain_event
from astrbot.core.companion.dossier import PERSON_SECTIONS
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.source_manager import SourceManager, SourceObservation

DM = '["aiocqhttp","default","100","Gemini","FriendMessage","200"]'
GROUP = '["aiocqhttp","default","100","Gemini","GroupMessage","300"]'
EMPTY_REVIEW = json.dumps({"memories": [], "memory_reviewed": True})


@pytest_asyncio.fixture
async def companion(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "review.db"))
    await database.initialize()
    sources = SourceManager(database)

    async def read_source(message_id, *, event, revision=None):
        return await sources.read(event, message_id, revision=revision)

    context = SimpleNamespace(
        sources=sources,
        read_source=read_source,
        companion_configuration={"identity": {"owner_ids": [200]}},
        get_config=lambda _origin: {"timezone": "UTC"},
    )
    context.companion = manager = CompanionManager(context)
    manager.journal.consolidation_diary = AsyncMock(return_value=None)
    try:
        yield manager
    finally:
        await database.engine.dispose()


async def add_source(companion, event, source_id, body="I like tea.", *, track=True):
    scope = companion.sources._scope(event)
    content = json.dumps({
        "source_kind": "platform_message",
        "sender_id": "200",
        "text": body,
        "mentions": [],
        "assets": [],
    })
    revision = hashlib.sha256(content.encode()).hexdigest()
    async with companion.database.get_db() as session:
        session.add(SourceHead(scope=scope, source_id=source_id, revision=revision))
        session.add(SourceRevision(scope=scope, source_id=source_id, revision=revision, content=content))
        await session.commit()
    event.message_obj.message_id = source_id
    if not track:
        return revision
    prepared = await companion.prepare(event)
    assert (await record_consolidation_turn(companion, event, prepared))["state"] == "committed"
    return revision


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "private,status",
    [
        ({"reflection": "An unexpected joke."}, "present"),
        ({"reflection": " "}, "empty"),
        ({}, "missing"),
        ({"reflection": ["invalid"]}, "invalid"),
    ],
)
async def test_friend_stream_reflection_and_plain_fallback(companion, private, status):
    from astrbot.core.companion_hooks import CompanionHooks
    from astrbot.core.companion_reply import CompanionReplyFilter
    from astrbot.core.provider.entities import LLMResponse

    companion.context.companion_configuration["identity"]["owner_ids"] = ["999"]
    event = build_domain_event(companion.context, DM)
    await add_source(companion, event, "friend", track=False)
    prepared = await companion.prepare(event)
    event.set_extra("_companion_prepared", prepared)
    hook = CompanionHooks(companion.context)
    event.set_extra("_companion_hook_owner", hook)
    project = CompanionReplyFilter(event)
    envelope = json.dumps(
        {
            "choice": "continue",
            "delivery": "text",
            "reply": "Public.",
            "private": private,
        }
    )
    project(LLMResponse(role="assistant", is_chunk=True, completion_text=envelope[:40]))
    result = project(
        LLMResponse(role="assistant", completion_text=envelope, finish_reason="stop")
    )
    assert result.completion_text == "Public."
    assert event.get_extra("_reflection_decoded") == status
    hook.completed(event, result)
    task = event.get_extra("_companion_commit_task") or event.get_extra(
        "_companion_consolidation_task"
    )
    assert task is not None
    await task
    page = await companion.read_reflections(
        event, for_dialogue=True, include_total=False
    )
    if status == "present":
        assert page["reflections"][0]["text"] == private["reflection"]
        assert page["reflections"][0]["trigger"]["same_speaker"] is True
    else:
        assert page["reflections"] == []
    async with companion.database.get_db() as session:
        saved = (
            await session.scalars(
                select(CompanionHead.kind).where(
                    CompanionHead.kind.in_(("reflection", "consolidation_turn"))
                )
            )
        ).all()
    assert saved == ["reflection" if status == "present" else "consolidation_turn"]


@pytest.mark.asyncio
async def test_reflection_write_failure_preserves_only_authorized_turn(
    companion, monkeypatch
):
    from astrbot.core import companion_hooks

    event = build_domain_event(companion.context, DM)
    await add_source(companion, event, "plain", track=False)
    event.set_extra("_companion_prepared", await companion.prepare(event))
    hooks = companion_hooks.CompanionHooks(companion.context)
    event.set_extra("_companion_hook_owner", hooks)
    monkeypatch.setattr(
        companion_hooks,
        "record_reflection",
        AsyncMock(side_effect=ValueError("failed")),
    )
    await hooks._commit(event, {"reflection": "A real impression."})
    assert event.get_extra("companion_feedback_receipt")["state"] != "committed"
    async with companion.database.get_db() as session:
        kinds = set(await session.scalars(select(CompanionHead.kind)))
    assert "consolidation_turn" in kinds and "reflection" not in kinds


@pytest.mark.asyncio
async def test_plain_group_turn_can_reconnect_to_same_actor_only(companion):
    from astrbot.core.companion.continuity import recent_continuity_context

    group = build_domain_event(companion.context, GROUP)
    await add_source(companion, group, "group-tea")
    original = build_domain_event(companion.context, DM)
    stranger = build_domain_event(companion.context, DM.replace("200", "201"))
    for event in (original, stranger):
        event.message_obj.raw_message = {"post_type": "message"}
    async with companion.database.get_db() as session:
        own = await recent_continuity_context(companion, session, original)
        other = await recent_continuity_context(companion, session, stranger)
    assert len(own) == 1 and own[0][2]["content"] == "I like tea."
    assert not other


async def review_rows(companion):
    async with companion.database.get_db() as session:
        rows = await session.execute(
            select(
                CompanionRevision.domain,
                CompanionRevision.entry_id,
                CompanionRevision.source_refs,
            ).where(CompanionRevision.kind == "memory_reviewed")
        )
        return {(domain, entry_id, refs) for domain, entry_id, refs in rows}


@pytest.mark.asyncio
async def test_capture_ineligible_command_is_not_submitted(companion):
    event = build_domain_event(companion.context, DM)
    await add_source(companion, event, "message", "/help")
    provider = AsyncMock(return_value=json.dumps({
        "memories": [{"key": "help", "content": "Help", "source_ids": ["message"]}],
        "memory_reviewed": True,
    }))

    result = await companion.consolidator.consolidate(event, llm_call=provider)

    assert await review_rows(companion) == set()
    assert result["reviewed_count"] == 0, result
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_plain_turn_resumes_without_fabricating_a_reflection(companion):
    from astrbot.core.companion.memory_references import MemoryReferences

    event = build_domain_event(companion.context, DM)
    await add_source(companion, event, "before", "I like tea.")
    await add_source(companion, event, "current", "Remember?")
    prepared = await companion.prepare(event)
    async with companion.database.get_db() as session:
        recent = await companion.recent_memory_sources(session, event, prepared)
    assert len(recent) == 1
    source, identity, revision, thought, kind = recent[0]
    assert source.message_id == "before" and source.sender_id == event.get_sender_id()
    assert kind == "consolidation_turn" and thought is None
    companion.context.companion_hooks = SimpleNamespace(
        active=True, context=companion.context
    )
    references = MemoryReferences(companion.context)
    references.initialize()
    event.set_extra("_companion_prepared", prepared)
    selected = [(kind, [{"memory_id": identity, "revision": revision}])]
    (issued,) = await references.issue_batch(event, selected)
    assert len(issued) == 1
    async with companion.database.get_db() as session:
        head = await session.get(
            SourceHead, (companion.sources._scope(event), "before")
        )
        head.allowed = False
        await session.commit()
    with pytest.raises(ValueError):
        await references.issue_batch(event, selected)


def _dossier(stable, recent=""):
    return "\n".join(
        f"## {heading}\n- {text}"
        for heading, text in zip(
            PERSON_SECTIONS, (stable, "Polite", "Tea", recent, "None"), strict=True
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [849, 850])
async def test_dossier_budget_tracks_configured_threshold(companion, size):
    event = build_domain_event(companion.context, DM)
    companion.context.companion_configuration["memory"] = {
        "dossier": {"max_chars": 1000}
    }
    await add_source(companion, event, "42")
    content = _dossier("甲" * (size - len(_dossier(""))))
    seed = await companion.dossier.update(
        event, await companion.prepare(event), content=content
    )
    assert seed["ok"]
    provider = AsyncMock(return_value=EMPTY_REVIEW)
    result = await companion.consolidator.consolidate(
        event, llm_call=provider, dry_run=True
    )
    assert result["state"] == "dry_run"
    system, prompt = provider.await_args.args
    assert "dossier_budget.max_chars" in system
    assert json.loads(prompt)["dossier_budget"] == {
        "max_chars": 1000,
        "current_chars": size,
        "remaining_chars": 1000 - size,
        "compress_recommended": size >= 850,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,rejection",
    [
        ("ok", None),
        ("guarded_route", None),
        ("route_changed_before", "provider_changed"),
        ("too_long", "content_too_long"),
        ("shrink", "stable_section_shrinkage_blocked"),
        ("bad_structure", "invalid_structure"),
        ("bad_sources", "invalid_source_ids"),
        ("revoked_before", "source_recalled"),
        ("revoked_during", "source_recalled"),
        ("changed_before", "revision_conflict"),
        ("changed_during", "revision_conflict"),
        ("timeout", "TimeoutError"),
    ],
)
async def test_dossier_compression_is_single_and_guarded(
    companion, monkeypatch, case, rejection
):
    event = build_domain_event(companion.context, DM)
    stable = "茶" * 240
    old = _dossier(stable, "旧" * (5951 - len(_dossier(stable))))
    await add_source(companion, event, "40", track=False)
    write = companion.dossier.update
    seed = await write(event, await companion.prepare(event), content=old)
    assert seed["ok"] and seed["revision"] == 1
    await add_source(companion, event, "42", "I drink tea every morning.")
    draft = _dossier(stable, "冗" * 6001)
    compact = _dossier(stable, "新")
    cited = 999 if case == "bad_sources" else 42
    decision = json.dumps(
        {
            "memory_reviewed": True,
            "memories": [
                {
                    "operation": "remember",
                    "key": "morning-tea",
                    "content": "I drink tea every morning.",
                    "memory_type": "observation",
                    "source_ids": ["42"],
                    "subject_id": "200",
                }
            ],
            "dossier": {"content": draft, "source_ids": [cited]},
        }
    )
    attempts = []
    calls = []

    async def invalidate():
        if case.startswith("revoked"):
            await companion.sources.record(
                SourceObservation(companion.sources._scope(event), "42", "revoke")
            )
        elif case.startswith("changed"):
            other = await write(
                event,
                await companion.prepare(event),
                content=_dossier(stable, "concurrent"),
                expected_revision=1,
            )
            assert other["ok"]

    async def update(*args, **kwargs):
        attempts.append(kwargs)
        result = await write(*args, **kwargs)
        if len(attempts) == 1 and case.endswith("_before"):
            await invalidate()
        return result

    async def generate(system, prompt):
        data = json.loads(prompt)
        calls.append(data)
        if len(calls) == 1:
            return decision
        if case.endswith("_during"):
            await invalidate()
        if case == "timeout":
            raise TimeoutError("sensitive model detail")
        return {
            "too_long": draft,
            "shrink": _dossier("茶"),
            "bad_structure": "## 他是谁\n- Tea",
        }.get(case, compact)

    monkeypatch.setattr(companion.dossier, "update", update)
    if case in ("guarded_route", "route_changed_before"):
        ctx = companion.context
        ctx.companion_configuration["memory"] = {
            "memory_summary": {
                "private_provider_id": "route",
                "use_current_provider_fallback": False,
            }
        }
        provider = SimpleNamespace(provider_config={"id": "route"})
        ctx.get_provider_by_id = {"route": provider}.get

        async def endpoint(**kwargs):
            assert kwargs["chat_provider_id"] == "route"
            assert kwargs["request_max_retries"] == 1 and kwargs["request_timeout"] == 7
            resolved = provider
            if calls and case == "route_changed_before":
                resolved = SimpleNamespace(provider_config={"id": "other"})
            assert await kwargs["provider_guard"](resolved)
            text = await generate(kwargs["system_prompt"], kwargs["prompt"])
            return SimpleNamespace(completion_text=text)

        ctx.llm_generate = endpoint
        result = await companion.consolidator.consolidate(event, provider_timeout=7)
    else:
        result = await companion.consolidator.consolidate(event, llm_call=generate)

    assert calls[0]["dossier_budget"] == {
        "max_chars": 6000,
        "current_chars": 5951,
        "remaining_chars": 49,
        "compress_recommended": True,
    }
    assert len(calls) == (1 if case.endswith("_before") else 2), result
    if len(calls) == 2:
        assert calls[1] == {
            "draft": draft,
            "required_dossier_sections": list(PERSON_SECTIONS),
            "max_chars": 6000,
        }
    assert len(attempts) == (
        1 if case.endswith(("_before", "_during")) or case == "timeout" else 2
    )
    for attempt in attempts:
        assert attempt["source_ids"] == [str(cited)]
        assert attempt["expected_revision"] == 1
        assert attempt["base_visible"] is True and attempt["allow_shrink"] is False
    assert result["state"] == ("partial" if rejection else "completed"), result
    assert result["errors"] == ([f"dossier_rejected: {rejection}"] if rejection else [])
    snapshot, rev = await companion.dossier.consolidation_snapshot(event)
    if case.startswith("changed"):
        assert rev == 2 and "concurrent" in snapshot["content"]
    elif rejection:
        assert rev == 1 and snapshot["content"] == old
    else:
        assert rev == 2 and snapshot["content"] == compact
        assert result["reviewed_count"] == 1 and len(result["memories"]) == 1
        async with companion.database.get_db() as session:
            for kind in ("memory", "memory_reviewed"):
                assert (
                    await session.scalar(
                        select(func.count())
                        .select_from(CompanionRevision)
                        .where(CompanionRevision.kind == kind)
                    )
                    == 1
                )


@pytest.mark.asyncio
async def test_zero_memory_review_commits_marker_and_skips_next_scan(companion):
    event = build_domain_event(companion.context, DM)
    await add_source(companion, event, "message")
    provider = AsyncMock(return_value=EMPTY_REVIEW)
    count_memories = select(func.count()).select_from(CompanionHead).where(
        CompanionHead.kind == "memory"
    )
    async with companion.database.get_db() as session:
        before = await session.scalar(count_memories)

    result = await companion.consolidator.consolidate(event, llm_call=provider)

    provider.assert_awaited_once()
    assert result["reviewed_count"] == 1, result
    assert len(await review_rows(companion)) == 1
    async with companion.database.get_db() as session:
        assert await session.scalar(count_memories) == before

    provider.reset_mock()
    result = await companion.consolidator.consolidate(event, llm_call=provider)

    provider.assert_not_called()
    assert result["reviewed_count"] == 0, result
    assert len(await review_rows(companion)) == 1


@pytest.mark.asyncio
async def test_provider_exception_does_not_commit_review_marker(companion):
    event = build_domain_event(companion.context, DM)
    await add_source(companion, event, "message")
    provider = AsyncMock(side_effect=RuntimeError("Provider unavailable"))

    result = await companion.consolidator.consolidate(event, llm_call=provider)

    provider.assert_awaited_once()
    assert result["reviewed_count"] == 0, result
    assert await review_rows(companion) == set()


@pytest.mark.asyncio
async def test_review_markers_are_scoped_to_dm_and_group_domains(companion):
    dm = build_domain_event(companion.context, DM)
    group = build_domain_event(companion.context, GROUP)
    source_id = "message"
    revision = await add_source(companion, dm, source_id)
    assert await add_source(companion, group, source_id) == revision
    provider = AsyncMock(return_value=EMPTY_REVIEW)

    result = await companion.consolidator.consolidate(dm, llm_call=provider)

    provider.assert_awaited_once()
    assert result["reviewed_count"] == 1, result
    rows = await review_rows(companion)
    assert len(rows) == 1
    domain, marker, refs = rows.pop()
    assert domain == DM
    assert json.loads(refs) == [{"message_id": source_id, "revision": revision}]

    provider.reset_mock()
    result = await companion.consolidator.consolidate(group, llm_call=provider)

    provider.assert_awaited_once()
    assert result["reviewed_count"] == 1, result
    assert await review_rows(companion) == {(DM, marker, refs), (GROUP, marker, refs)}


async def add_group_source(companion, event, source_id, sender_id, body):
    scope = companion.sources._scope(event)
    content = json.dumps({
        "source_kind": "platform_message",
        "sender_id": sender_id,
        "text": body,
        "mentions": [],
        "assets": [],
    })
    revision = hashlib.sha256(content.encode()).hexdigest()
    async with companion.database.get_db() as session:
        session.add(SourceHead(scope=scope, source_id=source_id, revision=revision))
        session.add(SourceRevision(scope=scope, source_id=source_id, revision=revision, content=content))
        await session.commit()
    event.message_obj.message_id = source_id
    event.message_obj.sender.user_id = sender_id
    prepared = await companion.prepare(event)
    assert (await record_consolidation_turn(companion, event, prepared))["state"] == "committed"
    return revision


@pytest.mark.asyncio
async def test_group_multi_speaker_withheld_behavior_still_commits_review_markers(companion):
    group = build_domain_event(companion.context, GROUP)
    await add_group_source(companion, group, "g1", "201", "Alice always jokes about midnight snacks.")
    await add_group_source(companion, group, "g2", "202", "Bob prefers iced coffee in the morning.")
    provider = AsyncMock(return_value=json.dumps({
        "memories": [
            {
                "key": "alice-behavior",
                "operation": "remember",
                "content": "Alice jokes about snacks.",
                "source_ids": ["g1"],
                "subject_id": "201",
                "memory_type": "behavior",
            },
            {
                "key": "bob-coffee",
                "operation": "remember",
                "content": "Bob prefers iced coffee.",
                "source_ids": ["g2"],
                "subject_id": "202",
                "memory_type": "observation",
            },
        ],
        "memory_reviewed": True,
    }))

    result = await companion.consolidator.consolidate(group, all_speakers=True, llm_call=provider)

    provider.assert_awaited_once()
    assert result["state"] == "completed", result
    assert result["reviewed_count"] == 2, result
    assert len(result["memories"]) == 1
    assert len(await review_rows(companion)) == 2

    provider.reset_mock()
    second = await companion.consolidator.consolidate(group, all_speakers=True, llm_call=provider)
    assert second["state"] == "empty", second
    provider.assert_not_called()


@pytest.mark.asyncio
async def test_unreviewed_output_is_partial_and_schedule_backs_off(companion):
    from astrbot.core.companion.consolidation_schedule import HostConsolidationSchedule

    companion.context.companion_configuration = {
        "identity": {"owner_ids": [200]},
        "memory": {
            "enabled": True,
            "memory_summary": {
                "enabled": True,
                "min_events": 1,
                "trigger_event_count": 1,
                "non_transient_retry_cooldown_minutes": 30,
                "transient_retry_cooldown_minutes": 10,
            },
        },
    }
    group = build_domain_event(companion.context, GROUP)
    await add_group_source(companion, group, "g-unrev", "201", "Just chatting in the group.")
    now = [10000.0]
    provider = AsyncMock(return_value=json.dumps({"memories": [], "dossier": None}))
    schedule = HostConsolidationSchedule(
        companion.context, clock=lambda: now[0], llm_call=provider
    )

    first = await schedule.run_once()
    assert len(first) == 1
    assert first[0]["state"] == "partial"
    assert "memory_not_reviewed" in first[0]["batches"][0]["errors"]
    assert provider.await_count == 1
    assert schedule.status()["domains"][GROUP]["cooldown_until"] == 10000.0 + 30 * 60

    # 60 seconds later must NOT re-call the provider (prevents quota burn loop)
    now[0] += 60.0
    assert await schedule.run_once() == []
    assert provider.await_count == 1

    # After 30m cooldown expires, second failure backs off exponentially to 60m
    now[0] = 10000.0 + 30 * 60 + 1.0
    second = await schedule.run_once()
    assert len(second) == 1
    assert provider.await_count == 2
    assert schedule.status()["domains"][GROUP]["cooldown_until"] == now[0] + 60 * 60


@pytest.mark.asyncio
async def test_schedule_zero_progress_completed_result_applies_backoff(companion, monkeypatch):
    from astrbot.core.companion.consolidation_schedule import HostConsolidationSchedule

    companion.context.companion_configuration = {
        "identity": {"owner_ids": [200]},
        "memory": {
            "enabled": True,
            "memory_summary": {
                "enabled": True,
                "min_events": 1,
                "trigger_event_count": 1,
                "non_transient_retry_cooldown_minutes": 30,
            },
        },
    }
    group = build_domain_event(companion.context, GROUP)
    await add_group_source(companion, group, "g-zero", "201", "Group backlog message.")
    now = [20000.0]
    fake_consolidate = AsyncMock(
        return_value={"state": "completed", "batch_size": 1, "reviewed_count": 0, "errors": []}
    )
    monkeypatch.setattr(companion.consolidator, "consolidate", fake_consolidate)
    schedule = HostConsolidationSchedule(companion.context, clock=lambda: now[0])

    first = await schedule.run_once()
    assert len(first) == 1
    assert first[0]["state"] == "no_progress"
    assert schedule.status()["domains"][GROUP]["cooldown_until"] == 20000.0 + 30 * 60

    now[0] += 60.0
    assert await schedule.run_once() == []
    assert fake_consolidate.await_count == 1


@pytest.mark.asyncio
async def test_pending_summary_matches_capture_filters(companion):
    companion.context.companion_configuration = {
        "identity": {"owner_ids": [200]},
        "memory": {
            "enabled": True,
            "memory_capture": {
                "enabled": True,
                "capture_user_messages": True,
                "capture_min_chars": 2,
            },
        },
    }
    dm = build_domain_event(companion.context, DM)
    await add_source(companion, dm, "noise-short", "嗯")
    await add_source(companion, dm, "noise-unicode-ws", "\u3000a\t")
    await add_source(companion, dm, "noise-punct", "。。。")
    await add_source(companion, dm, "noise-cmd", "[CQ:at,qq=100] /help")
    # Also confirm non-string JSON text does not crash pending_summary().
    scope = companion.sources._scope(dm)
    bad_content = json.dumps({
        "source_kind": "platform_message",
        "sender_id": "200",
        "text": 1234,
        "mentions": [],
        "assets": [],
    })
    bad_rev = hashlib.sha256(bad_content.encode()).hexdigest()
    async with companion.database.get_db() as session:
        session.add(SourceHead(scope=scope, source_id="noise-int", revision=bad_rev))
        session.add(
            SourceRevision(
                scope=scope, source_id="noise-int", revision=bad_rev, content=bad_content
            )
        )
        session.add(
            CompanionHead(
                domain=DM, kind="consolidation_turn", entry_id="noise-int-turn", revision=1, allowed=True
            )
        )
        session.add(
            CompanionRevision(
                domain=DM,
                kind="consolidation_turn",
                entry_id="noise-int-turn",
                revision=1,
                payload=json.dumps({"scope": scope}),
                source_refs=json.dumps([{"message_id": "noise-int", "revision": bad_rev}]),
                created_at=1.0,
            )
        )
        # Scope mismatch row should also be ignored just like select_pending_batch().
        mismatch_content = json.dumps({
            "source_kind": "platform_message",
            "sender_id": "200",
            "text": "Should be ignored due to scope mismatch",
            "mentions": [],
            "assets": [],
        })
        mismatch_rev = hashlib.sha256(mismatch_content.encode()).hexdigest()
        other_scope = '["aiocqhttp","default","100","GroupMessage","999"]'
        session.add(SourceHead(scope=other_scope, source_id="mismatch-src", revision=mismatch_rev))
        session.add(
            SourceRevision(
                scope=other_scope,
                source_id="mismatch-src",
                revision=mismatch_rev,
                content=mismatch_content,
            )
        )
        session.add(
            CompanionHead(
                domain=DM, kind="consolidation_turn", entry_id="mismatch-turn", revision=1, allowed=True
            )
        )
        session.add(
            CompanionRevision(
                domain=DM,
                kind="consolidation_turn",
                entry_id="mismatch-turn",
                revision=1,
                payload=json.dumps({"scope": other_scope}),
                source_refs=json.dumps([{"message_id": "mismatch-src", "revision": mismatch_rev}]),
                created_at=1.0,
            )
        )
        await session.commit()

    assert await companion.consolidator.pending_summary() == []

    await add_source(companion, dm, "real-msg", "今天去了书店")
    summary = await companion.consolidator.pending_summary()
    assert len(summary) == 1
    assert summary[0]["domain"] == DM
    assert summary[0]["pending"] == 1
    _, batch = await companion.consolidator.select_pending_batch(dm)
    assert [item["message_id"] for item in batch] == ["real-msg"]

    # Lowering capture_min_chars to 1 exposes both single-char messages ("嗯" and stripped "\u3000a\t").
    companion.context.companion_configuration["memory"]["memory_capture"]["capture_min_chars"] = 1
    summary_min1 = await companion.consolidator.pending_summary()
    assert summary_min1[0]["pending"] == 3
    _, batch_min1 = await companion.consolidator.select_pending_batch(dm)
    assert sorted(item["message_id"] for item in batch_min1) == [
        "noise-short",
        "noise-unicode-ws",
        "real-msg",
    ]

    companion.context.companion_configuration["memory"]["memory_capture"]["capture_user_messages"] = False
    assert await companion.consolidator.pending_summary() == []

    companion.context.companion_configuration["memory"]["memory_capture"]["capture_user_messages"] = True
    companion.context.companion_configuration["memory"]["memory_capture"]["enabled"] = False
    assert await companion.consolidator.pending_summary() == []


@pytest.mark.asyncio
async def test_pending_summary_rejects_compound_json_text_and_wrong_accepted_input_domain(companion):
    from astrbot.core.companion.memory import automatic_capture_source_allowed

    companion.context.companion_configuration = {
        "identity": {"owner_ids": [200]},
        "memory": {
            "enabled": True,
            "memory_capture": {
                "enabled": True,
                "capture_user_messages": True,
                "capture_min_chars": 2,
            },
        },
    }
    dm = build_domain_event(companion.context, DM)
    scope = companion.sources._scope(dm)
    native_domain = json.dumps(["native_input", scope], ensure_ascii=False, separators=(",", ":"))

    assert not automatic_capture_source_allowed(
        dm,
        {"sender_id": "200", "text": ["ab", "cd"]},
        companion.context.companion_configuration["memory"],
        2,
    )
    assert not automatic_capture_source_allowed(
        dm,
        {"sender_id": "200", "text": {"a": "bc"}},
        companion.context.companion_configuration["memory"],
        2,
    )
    assert not automatic_capture_source_allowed(
        dm,
        {"sender_id": "200", "text": 1234},
        companion.context.companion_configuration["memory"],
        2,
    )

    async with companion.database.get_db() as session:
        # Ensure the DM domain is the sole active domain for this scope.
        session.add(
            CompanionHead(
                domain=DM, kind="reflection", entry_id="seed-dom", revision=1, allowed=True
            )
        )
        session.add(
            CompanionRevision(
                domain=DM,
                kind="reflection",
                entry_id="seed-dom",
                revision=1,
                payload=json.dumps({"scope": scope}),
                source_refs="[]",
                created_at=1.0,
            )
        )
        # Compound JSON text values: SQLite json_extract() returns a JSON string,
        # so pending_summary() must check json_type() == 'text'.
        for sid, val in [("noise-arr", ["ab", "cd"]), ("noise-obj", {"a": "bc"})]:
            content = json.dumps(
                {
                    "source_kind": "platform_message",
                    "sender_id": "200",
                    "text": val,
                    "mentions": [],
                    "assets": [],
                }
            )
            rev = hashlib.sha256(content.encode()).hexdigest()
            session.add(SourceHead(scope=scope, source_id=sid, revision=rev))
            session.add(
                SourceRevision(scope=scope, source_id=sid, revision=rev, content=content)
            )
            session.add(
                CompanionHead(
                    domain=DM,
                    kind="consolidation_turn",
                    entry_id=f"turn-{sid}",
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=DM,
                    kind="consolidation_turn",
                    entry_id=f"turn-{sid}",
                    revision=1,
                    payload=json.dumps({"scope": scope}),
                    source_refs=json.dumps([{"message_id": sid, "revision": rev}]),
                    created_at=10.0,
                )
            )
        # Wrong-domain accepted_input (unreviewed): must not inflate pending_summary().
        wrong_content = json.dumps(
            {
                "source_kind": "platform_message",
                "sender_id": "200",
                "text": "wrong domain accepted",
                "mentions": [],
                "assets": [],
            }
        )
        wrong_rev = hashlib.sha256(wrong_content.encode()).hexdigest()
        session.add(SourceHead(scope=scope, source_id="wrong-acc", revision=wrong_rev))
        session.add(
            SourceRevision(
                scope=scope, source_id="wrong-acc", revision=wrong_rev, content=wrong_content
            )
        )
        session.add(
            CompanionHead(
                domain='["other_input","x"]',
                kind="accepted_input",
                entry_id="ai-wrong-open",
                revision=1,
                allowed=True,
            )
        )
        session.add(
            CompanionRevision(
                domain='["other_input","x"]',
                kind="accepted_input",
                entry_id="ai-wrong-open",
                revision=1,
                payload=json.dumps({"scope": scope, "state": "completed"}),
                source_refs=json.dumps([{"message_id": "wrong-acc", "revision": wrong_rev}]),
                created_at=20.0,
            )
        )
        await session.commit()

    assert await companion.consolidator.pending_summary() == []
    _, empty_batch = await companion.consolidator.select_pending_batch(dm)
    assert empty_batch == []

    # Wrong-domain reviewed accepted_input at a later timestamp must not advance
    # reviewed_watermarks and hide a genuine native_input unreviewed message.
    async with companion.database.get_db() as session:
        wm_content = json.dumps(
            {
                "source_kind": "platform_message",
                "sender_id": "200",
                "text": "wrong domain reviewed",
                "mentions": [],
                "assets": [],
            }
        )
        wm_rev = hashlib.sha256(wm_content.encode()).hexdigest()
        session.add(SourceHead(scope=scope, source_id="wrong-wm", revision=wm_rev))
        session.add(
            SourceRevision(
                scope=scope, source_id="wrong-wm", revision=wm_rev, content=wm_content
            )
        )
        session.add(
            CompanionHead(
                domain='["other_input","x"]',
                kind="accepted_input",
                entry_id="ai-wrong-wm",
                revision=1,
                allowed=True,
            )
        )
        session.add(
            CompanionRevision(
                domain='["other_input","x"]',
                kind="accepted_input",
                entry_id="ai-wrong-wm",
                revision=1,
                payload=json.dumps({"scope": scope, "state": "completed"}),
                source_refs=json.dumps([{"message_id": "wrong-wm", "revision": wm_rev}]),
                created_at=100.0,
            )
        )
        session.add(
            CompanionHead(
                domain=DM,
                kind="memory_reviewed",
                entry_id=f"wrong-wm:{wm_rev}",
                revision=1,
                allowed=True,
            )
        )
        real_content = json.dumps(
            {
                "source_kind": "platform_message",
                "sender_id": "200",
                "text": "今天和朋友散步了",
                "mentions": [],
                "assets": [],
            }
        )
        real_rev = hashlib.sha256(real_content.encode()).hexdigest()
        session.add(SourceHead(scope=scope, source_id="real-acc", revision=real_rev))
        session.add(
            SourceRevision(
                scope=scope, source_id="real-acc", revision=real_rev, content=real_content
            )
        )
        session.add(
            CompanionHead(
                domain=native_domain,
                kind="accepted_input",
                entry_id="ai-real",
                revision=1,
                allowed=True,
            )
        )
        session.add(
            CompanionRevision(
                domain=native_domain,
                kind="accepted_input",
                entry_id="ai-real",
                revision=1,
                payload=json.dumps({"scope": scope, "state": "completed"}),
                source_refs=json.dumps([{"message_id": "real-acc", "revision": real_rev}]),
                created_at=50.0,
            )
        )
        await session.commit()

    summary = await companion.consolidator.pending_summary()
    assert len(summary) == 1
    assert summary[0]["domain"] == DM
    assert summary[0]["pending"] == 1
    _, batch = await companion.consolidator.select_pending_batch(dm)
    assert [item["message_id"] for item in batch] == ["real-acc"]


@pytest.mark.asyncio
async def test_schedule_run_domain_respects_recall_scope(companion, monkeypatch):
    from astrbot.core.companion.consolidation_schedule import HostConsolidationSchedule

    companion.context.companion_configuration = {
        "identity": {"owner_ids": [200]},
        "memory": {
            "enabled": True,
            "memory_summary": {
                "enabled": True,
                "min_events": 1,
                "trigger_event_count": 1,
            },
        },
    }
    monkeypatch.setattr(
        companion.consolidator,
        "pending_summary",
        AsyncMock(return_value=[{"domain": DM, "pending": 1, "oldest_at": 1.0, "newest_at": 1.0}]),
    )
    fake_consolidate = AsyncMock()
    fake_diary = AsyncMock()
    monkeypatch.setattr(companion.consolidator, "consolidate", fake_consolidate)
    monkeypatch.setattr(companion.consolidator, "write_missing_diary", fake_diary)
    monkeypatch.setattr(companion.journal, "find_owner_diary_domains", AsyncMock(return_value=[DM]))

    async def fake_scope_enabled(_session, _event, _memory, action):
        return action == "capture"

    monkeypatch.setattr(
        "astrbot.core.companion.consolidation_schedule.memory_scope_enabled",
        fake_scope_enabled,
    )
    schedule = HostConsolidationSchedule(companion.context, clock=lambda: 50000.0)
    assert await schedule.run_once() == []
    assert fake_consolidate.await_count == 0
    assert fake_diary.await_count == 0


@pytest.mark.asyncio
async def test_schedule_empty_consolidation_does_not_starve_missing_diary(companion, monkeypatch):
    from astrbot.core.companion.consolidation_schedule import HostConsolidationSchedule

    companion.context.companion_configuration = {
        "identity": {"owner_ids": [200]},
        "memory": {
            "enabled": True,
            "memory_summary": {
                "enabled": True,
                "min_events": 1,
                "trigger_event_count": 1,
                "non_transient_retry_cooldown_minutes": 30,
            },
        },
    }
    now = [30000.0]
    monkeypatch.setattr(
        companion.consolidator,
        "pending_summary",
        AsyncMock(return_value=[{"domain": DM, "pending": 1, "oldest_at": 1.0, "newest_at": 1.0}]),
    )
    fake_consolidate = AsyncMock(
        return_value={"state": "empty", "batch_size": 0, "reviewed_count": 0, "errors": []}
    )
    fake_diary = AsyncMock(
        return_value={
            "state": "completed",
            "day": "2026-12-24",
            "diary": [{"state": "committed"}],
            "errors": [],
        }
    )
    monkeypatch.setattr(companion.consolidator, "consolidate", fake_consolidate)
    monkeypatch.setattr(companion.consolidator, "write_missing_diary", fake_diary)
    monkeypatch.setattr(companion.journal, "find_owner_diary_domains", AsyncMock(return_value=[DM]))

    schedule = HostConsolidationSchedule(companion.context, clock=lambda: now[0])
    outcomes = await schedule.run_once()
    assert fake_consolidate.await_count == 1
    assert fake_diary.await_count == 1
    assert any(
        o["domain"] == DM and o["state"] == "completed" and o["batches"][0]["day"] == "2026-12-24"
        for o in outcomes
    )


@pytest.mark.asyncio
async def test_schedule_empty_after_diary_skip_not_retried_and_keeps_backoff(companion, monkeypatch):
    from astrbot.core.companion.consolidation_schedule import HostConsolidationSchedule

    companion.context.companion_configuration = {
        "identity": {"owner_ids": [200]},
        "memory": {
            "enabled": True,
            "memory_summary": {
                "enabled": True,
                "min_events": 1,
                "trigger_event_count": 1,
                "non_transient_retry_cooldown_minutes": 30,
            },
        },
    }
    now = [40000.0]
    monkeypatch.setattr(
        companion.consolidator,
        "pending_summary",
        AsyncMock(return_value=[{"domain": DM, "pending": 1, "oldest_at": 1.0, "newest_at": 1.0}]),
    )
    monkeypatch.setattr(companion.journal, "find_owner_diary_domains", AsyncMock(return_value=[DM]))

    # Case A: batch 1 skipped diary, batch 2 was empty -> force=True must not call write_missing_diary again.
    batch_results = iter([
        {"state": "completed", "batch_size": 1, "reviewed_count": 1, "diary_skipped": True, "errors": []},
        {"state": "empty", "batch_size": 0, "reviewed_count": 0, "errors": []},
    ])
    monkeypatch.setattr(
        companion.consolidator,
        "consolidate",
        AsyncMock(side_effect=lambda *a, **kw: next(batch_results)),
    )
    fake_diary = AsyncMock(
        return_value={"state": "invalid_output", "day": "2026-12-24", "diary": None, "errors": ["bad"]}
    )
    monkeypatch.setattr(companion.consolidator, "write_missing_diary", fake_diary)
    schedule = HostConsolidationSchedule(companion.context, clock=lambda: now[0])
    await schedule.run_once(force=True, max_batches_per_domain=2)
    assert fake_diary.await_count == 0

    # Case B: diary failure backoff must not be reset by a subsequent empty consolidation run.
    schedule2 = HostConsolidationSchedule(companion.context, clock=lambda: now[0])
    monkeypatch.setattr(
        companion.consolidator,
        "consolidate",
        AsyncMock(return_value={"state": "empty", "batch_size": 0, "reviewed_count": 0, "errors": []}),
    )
    await schedule2.run_once()
    assert fake_diary.await_count == 1
    assert schedule2.status()["domains"][DM]["diary_cooldown_until"] == 40000.0 + 30 * 60

    now[0] = 40000.0 + 30 * 60 + 1.0
    await schedule2.run_once()
    assert fake_diary.await_count == 2
    assert schedule2.status()["domains"][DM]["consecutive_failures"] == 2
    assert schedule2.status()["domains"][DM]["diary_cooldown_until"] == now[0] + 60 * 60
