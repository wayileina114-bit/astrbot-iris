"""Offline diary domain binding, non-mutating scoped writes, and rejection-code tests."""

from __future__ import annotations

import copy
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion import diary as diary_mod
from astrbot.core.companion.consolidation import _scoped_write_event
from astrbot.core.companion.consolidation_schedule import build_domain_event
from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.core.db.po import CompanionHead, CompanionRevision
from astrbot.core.exceptions import NativeInputRecalled
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    build_real_qq_runtime,
    seed_real_source,
)

NOW_DT = datetime(2030, 1, 15, 12, tzinfo=UTC)
NOW = NOW_DT.timestamp()
YESTERDAY_DT = NOW_DT - timedelta(days=1)
YESTERDAY = YESTERDAY_DT.date().isoformat()
YESTERDAY_TS = YESTERDAY_DT.timestamp()


async def _seed_reflection(
    db,
    *,
    domain: str,
    scope: str,
    entry_id: str,
    source_id: str,
    revision: str,
    text: str,
    occurred_at: float,
    sender_id: str = OWNER_ID,
) -> None:
    payload = {
        "scope": scope,
        "text": text,
        "sender_id": sender_id,
        "source_kind": "platform_message",
        "occurred_at": occurred_at,
    }
    refs = [{"message_id": source_id, "revision": revision}]
    async with db.get_db() as session:
        session.add(
            CompanionHead(
                domain=domain,
                kind="reflection",
                entry_id=entry_id,
                revision=1,
                allowed=True,
            )
        )
        session.add(
            CompanionRevision(
                domain=domain,
                kind="reflection",
                entry_id=entry_id,
                revision=1,
                payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                source_refs=json.dumps(refs, separators=(",", ":")),
                created_at=occurred_at,
            )
        )
        await session.commit()


def _enable_full_memory(companion) -> None:
    companion.context.companion_configuration = {
        "identity": {"owner_ids": [OWNER_ID]},
        "memory": {
            "enabled": True,
            "memory_capture": {
                "enabled": True,
                "capture_user_messages": True,
                "min_chars": 1,
            },
            "memory_injection": {"enabled": True},
        },
    }
    companion.context.get_config = lambda _origin=None: {"timezone": "UTC"}


@pytest.mark.asyncio
async def test_write_missing_diary_offline_chat_and_quiet_day(tmp_path, monkeypatch):
    db, sources, companion, soul, _hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    _enable_full_memory(companion)
    try:
        event = build_domain_event(companion.context, OWNER_DM)
        assert event.message_obj.raw_message is None
        assert event.message_obj.message_id == ""
        assert not hasattr(event, "_diary_binding")
        assert companion.journal.is_diary_owner(event) is True

        sentinel_binding = object()
        sentinel_injection = ("src-0",)
        event.set_extra("_companion_history_binding", sentinel_binding)
        event.set_extra("_companion_injection_sources", sentinel_injection)

        # 1) Quiet-day path via real build_domain_event (no chat sources)
        events = VitalityEventStore(soul.store.db_path)
        fact = LifeFact(
            "draw-offline-1",
            PERSONA,
            YESTERDAY_TS,
            "drawing_done",
            "art-1",
            "画了一只纸船",
        )
        assert events.record_fact(fact)
        monkeypatch.setattr(diary_mod, "VitalityEventStore", lambda *_a, **_kw: events)
        monkeypatch.setattr(diary_mod, "SoulStateStore", lambda *_a, **_kw: soul.store)
        companion.context.companion_hooks.vitality_event_store = events

        quiet_result = await companion.consolidator.write_missing_diary(
            event,
            now=NOW,
            llm_call=AsyncMock(
                return_value=json.dumps(
                    {"diary": {"title": "纸船", "content": "昨晚画了一只纸船。"}}
                )
            ),
        )
        assert quiet_result["state"] == "completed"
        assert quiet_result["diary"][0]["state"] == "committed"
        assert event.message_obj.message_id == ""
        assert event.get_extra("_companion_history_binding") is sentinel_binding
        assert event.get_extra("_companion_injection_sources") is sentinel_injection

        # 2) Chat-source path for an earlier missing day (2 days ago)
        chat_day = (NOW_DT - timedelta(days=2)).date().isoformat()
        chat_ts = (NOW_DT - timedelta(days=2)).timestamp()
        rev = await seed_real_source(
            db,
            sources,
            event,
            "chat-msg-1",
            sender_id=OWNER_ID,
            text="今天晚饭吃了番茄牛腩面。",
            occurred_at=chat_ts,
        )
        await _seed_reflection(
            db,
            domain=OWNER_DM,
            scope=sources._scope(event),
            entry_id="refl-chat-1",
            source_id="chat-msg-1",
            revision=rev,
            text="今天晚饭吃了番茄牛腩面。",
            occurred_at=chat_ts,
        )

        chat_result = await companion.consolidator.write_missing_diary(
            event,
            now=NOW,
            llm_call=AsyncMock(
                return_value=json.dumps(
                    {
                        "diary": {
                            "title": "番茄面",
                            "content": "他晚上吃了番茄牛腩面。",
                            "source_ids": ["chat-msg-1"],
                        }
                    }
                )
            ),
        )
        assert chat_result["state"] == "completed"
        assert chat_result["day"] == chat_day
        assert chat_result["errors"] == []
        assert chat_result["diary"][0]["state"] == "committed"
        [saved] = await companion.read_diary(event, day=chat_day)
        assert saved["content"] == "他晚上吃了番茄牛腩面。"
        assert event.message_obj.message_id == ""
        assert event.message_obj.sender.user_id == OWNER_ID
        assert event.get_extra("_companion_history_binding") is sentinel_binding
        assert event.get_extra("_companion_injection_sources") is sentinel_injection
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_consolidate_preserves_owner_memory_rejects_spoofed_third_party_and_commits_diary(
    tmp_path, monkeypatch
):
    db, sources, companion, _soul, _hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    _enable_full_memory(companion)
    try:
        event = build_domain_event(companion.context, OWNER_DM)
        sentinel_binding = object()
        sentinel_injection = ("outer-src",)
        event.set_extra("_companion_history_binding", sentinel_binding)
        event.set_extra("_companion_injection_sources", sentinel_injection)

        rev = await seed_real_source(
            db,
            sources,
            event,
            "m-owner-1",
            sender_id=OWNER_ID,
            text="我最喜欢喝乌龙茶。",
            occurred_at=YESTERDAY_TS,
        )
        await _seed_reflection(
            db,
            domain=OWNER_DM,
            scope=sources._scope(event),
            entry_id="refl-owner-1",
            source_id="m-owner-1",
            revision=rev,
            text="我最喜欢喝乌龙茶。",
            occurred_at=YESTERDAY_TS,
        )

        llm_response = json.dumps(
            {
                "memory_reviewed": True,
                "memories": [
                    {
                        "key": "pref-tea",
                        "content": "喜欢喝乌龙茶",
                        "memory_type": "preference",
                        "subject": "owner",
                        "epistemic_mode": "preference",
                        "change_kind": "new",
                        "source_ids": ["m-owner-1"],
                    },
                    {
                        "key": "spoof-third-party",
                        "content": "冒充owner的第三方记忆",
                        "memory_type": "fact",
                        "subject": "third_party",
                        "subject_id": OWNER_ID,
                        "epistemic_mode": "confirmed_fact",
                        "change_kind": "new",
                        "source_ids": ["m-owner-1"],
                    },
                ],
                "diary": {
                    "title": "乌龙茶",
                    "content": "他说自己最喜欢喝乌龙茶。",
                    "source_ids": ["m-owner-1"],
                },
            },
            ensure_ascii=False,
        )

        result = await companion.consolidator.consolidate(
            event,
            now=NOW,
            llm_call=AsyncMock(return_value=llm_response),
        )
        assert result["state"] == "completed"
        assert result["errors"] == []
        assert result["diary"][0]["state"] == "committed"
        assert result["reviewed_count"] == 1
        committed_contents = [m.get("content", "") for m in result["memories"]]
        recalled = await companion.recall(event, "乌龙茶", limit=10)
        assert any("乌龙茶" in (row.get("content") or "") for row in recalled)
        assert all("冒充owner的第三方记忆" not in c for c in committed_contents)
        assert all(
            "冒充owner的第三方记忆" not in (row.get("content") or "")
            for row in recalled
        )
        [saved_diary] = await companion.read_diary(event, day=YESTERDAY)
        assert saved_diary["content"] == "他说自己最喜欢喝乌龙茶。"

        # Original event must remain completely unmutated.
        assert event.message_obj.message_id == ""
        assert event.message_obj.sender.user_id == OWNER_ID
        assert event.get_extra("_companion_history_binding") is sentinel_binding
        assert event.get_extra("_companion_injection_sources") is sentinel_injection
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_offline_binding_negative_control_matrix(tmp_path, monkeypatch):
    db, _sources, companion, _soul, _hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    _enable_full_memory(companion)
    try:
        # A1: Unbound offline event (not registered in _BOUND_DIARY_DOMAINS)
        unbound = build_domain_event(companion.context, OWNER_DM)
        diary_mod._BOUND_DIARY_DOMAINS.pop(unbound, None)
        assert companion.journal.is_diary_owner(unbound) is False
        assert (
            await companion.consolidator.write_missing_diary(
                unbound, now=NOW, llm_call=AsyncMock()
            )
        )["state"] == "empty"

        # A2: Native raw_message missing required fields or carrying group_id
        for bad_raw in (
            {"post_type": "message", "message_type": "private", "user_id": OWNER_ID, "self_id": SELF_ID},
            {"post_type": "message", "message_type": "private", "sub_type": "group", "user_id": OWNER_ID, "self_id": SELF_ID},
            {"post_type": "message", "message_type": "private", "sub_type": "friend", "user_id": OWNER_ID, "self_id": SELF_ID, "group_id": "123"},
            {"post_type": "message", "message_type": "private", "sub_type": "friend", "user_id": OWNER_ID, "self_id": SELF_ID, "group_id": 123},
            {"post_type": "message", "message_type": "private", "sub_type": "friend", "user_id": OWNER_ID, "self_id": SELF_ID, "group_id": True},
            {"post_type": "message", "message_type": "private", "sub_type": "friend", "user_id": OWNER_ID, "self_id": SELF_ID, "group_id": False},
        ):
            ev = build_domain_event(companion.context, OWNER_DM)
            ev.message_obj.raw_message = bad_raw
            assert companion.journal.is_diary_owner(ev) is False

        # Valid private raw_message group_id sentinels remain allowed.
        for ok_gid in (None, "", 0, "0"):
            ev = build_domain_event(companion.context, OWNER_DM)
            raw = {
                "post_type": "message",
                "message_type": "private",
                "sub_type": "friend",
                "user_id": OWNER_ID,
                "self_id": SELF_ID,
            }
            if ok_gid is not None:
                raw["group_id"] = ok_gid
            ev.message_obj.raw_message = raw
            assert companion.journal.is_diary_owner(ev) is True

        # A3: Group chat domain even if group_id/type are tampered after binding
        grp = build_domain_event(companion.context, GROUP_WIN)
        assert companion.journal.is_diary_owner(grp) is False
        grp.message_obj.group_id = ""
        grp.message_obj.type = MessageType.FRIEND_MESSAGE
        grp.message_obj.sender.user_id = OWNER_ID
        grp.session_id = OWNER_ID
        assert companion.journal.is_diary_owner(grp) is False

        # A4: Mutating self_id, platform_meta.id, persona, or sender breaks WeakKey domain match
        for mutator in (
            lambda e: setattr(e.message_obj, "self_id", "999"),
            lambda e: setattr(e.platform_meta, "id", "other-inst"),
            lambda e: e.set_extra("_trace_persona_id", "OtherPersona"),
            lambda e: setattr(e.message_obj.sender, "user_id", "201"),
            lambda e: setattr(e, "session_id", "201"),
        ):
            ev = build_domain_event(companion.context, OWNER_DM)
            assert companion.journal.is_diary_owner(ev) is True
            mutator(ev)
            assert companion.journal.is_diary_owner(ev) is False

        # Copying a legacy _diary_binding attribute grants no privilege.
        forged = build_domain_event(companion.context, OWNER_DM)
        diary_mod._BOUND_DIARY_DOMAINS.pop(forged, None)
        forged._diary_binding = object()
        assert companion.journal.is_diary_owner(forged) is False

        # A5: Non-empty or non-string message_id rejected on bound event
        for bad_mid in ("spoofed", 0, False):
            ev = build_domain_event(companion.context, OWNER_DM)
            ev.message_obj.message_id = bad_mid
            assert companion.journal.is_diary_owner(ev) is False

        # A6: _scoped_write_event clone is isolated and rejected by is_diary_owner
        orig = build_domain_event(companion.context, OWNER_DM)
        orig.set_extra("_companion_history_binding", "keep-binding")
        orig.set_extra("_companion_injection_sources", ("keep-src",))
        clone = _scoped_write_event(orig, "turn-123", sender_id="201")
        assert companion.journal.is_diary_owner(orig) is True
        assert companion.journal.is_diary_owner(clone) is False
        assert orig.message_obj.message_id == ""
        assert orig.message_obj.sender.user_id == OWNER_ID
        assert orig.get_extra("_companion_history_binding") == "keep-binding"
        assert clone.message_obj.message_id == "turn-123"
        assert clone.message_obj.sender.user_id == "201"
        assert clone.get_extra("_companion_history_binding") is None
        assert clone.get_extra("_companion_injection_sources") is None

        # A7: message_obj is None with session message_type fallback
        no_msg = build_domain_event(companion.context, OWNER_DM)
        no_msg.message_obj = None
        no_msg.session = SimpleNamespace(message_type=MessageType.FRIEND_MESSAGE)
        no_msg.get_sender_id = lambda: OWNER_ID
        no_msg.get_self_id = lambda: SELF_ID
        no_msg.get_group_id = lambda: ""
        no_msg.is_private_chat = lambda: True
        assert companion.journal.is_diary_owner(no_msg) is False

        # A8: Custom __eq__/__hash__ subclass cannot be bound or matched
        class EqOverrideEvent(AstrMessageEvent):
            def __eq__(self, other):
                return True

            def __hash__(self):
                return 42

        base = build_domain_event(companion.context, OWNER_DM)
        bad_eq = EqOverrideEvent(
            "",
            copy.copy(base.message_obj),
            base.platform_meta,
            session_id=OWNER_ID,
        )
        bad_eq.set_extra("_trace_persona_id", PERSONA)
        with pytest.raises(ValueError):
            diary_mod.bind_diary_domain_event(bad_eq, OWNER_DM)
        assert companion.journal.is_diary_owner(bad_eq) is False

        # A9: write_quiet_day_diary returns distinct closed reason codes
        fact = LifeFact("f1", PERSONA, YESTERDAY_TS, "drawing_done", "a1", "秘密画作内容")
        no_facts = await companion.journal.write_quiet_day_diary(
            orig,
            {"day": YESTERDAY, "domain": OWNER_DM, "facts": [], "rendered": "", "dream_summary": "", "mood_points": []},
            generate=AsyncMock(),
        )
        assert no_facts["errors"] == ["diary_rejected: no_facts"]
        not_owner = await companion.journal.write_quiet_day_diary(
            unbound,
            {"day": YESTERDAY, "domain": OWNER_DM, "facts": [fact], "rendered": "", "dream_summary": "", "mood_points": []},
            generate=AsyncMock(),
        )
        assert not_owner["errors"] == ["diary_rejected: not_owner"]
        wrong_domain = await companion.journal.write_quiet_day_diary(
            orig,
            {"day": YESTERDAY, "domain": GROUP_WIN, "facts": [fact], "rendered": "", "dream_summary": "", "mood_points": []},
            generate=AsyncMock(),
        )
        assert wrong_domain["errors"] == ["diary_rejected: domain_mismatch"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_diary_rejection_codes_no_secret_leak_and_vitality_cleanup(
    tmp_path, monkeypatch, caplog
):
    db, _sources, companion, _soul, _hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    _enable_full_memory(companion)
    try:
        event = build_domain_event(companion.context, OWNER_DM)
        src = PreparedSource("s1", "r1", OWNER_ID, "platform_message", YESTERDAY_TS, "私密聊天内容")
        prepared = PreparedCompanionInput(OWNER_DM, "s1", (src,), None)
        day_input = {"day": YESTERDAY, "sources": [{"message_id": "s1", "text": "私密聊天内容"}]}

        async def _fake_prep(_event, **_kw):
            companion.journal._prepared_day_vitality[(OWNER_DM, YESTERDAY)] = {
                "vitality_fact_ids": ["v1"],
                "vitality_source_refs": [],
            }
            return (day_input, prepared)

        monkeypatch.setattr(companion.journal, "consolidation_diary", _fake_prep)

        # 1) Non-dict diary proposal -> invalid_proposal, staged vitality cleared
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            res = await companion.consolidator.write_missing_diary(
                event,
                now=NOW,
                llm_call=AsyncMock(return_value=json.dumps({"diary": "私密正文oops"})),
            )
        assert res["state"] == "partial"
        assert res["errors"] == ["diary_rejected: invalid_proposal"]
        assert "私密正文" not in json.dumps(res)
        assert "私密正文" not in caplog.text
        assert (OWNER_DM, YESTERDAY) not in companion.journal._prepared_day_vitality

        # 2) NativeInputRecalled -> source_recalled without raw exception text
        caplog.clear()
        monkeypatch.setattr(
            companion,
            "write_diary",
            AsyncMock(side_effect=NativeInputRecalled("绝对不能泄漏的撤回正文")),
        )
        with caplog.at_level(logging.WARNING):
            res = await companion.consolidator.write_missing_diary(
                event,
                now=NOW,
                llm_call=AsyncMock(
                    return_value=json.dumps(
                        {"diary": {"title": "t", "content": "c", "source_ids": ["s1"]}}
                    )
                ),
            )
        assert res["errors"] == ["diary_rejected: source_recalled"]
        assert "绝对不能泄漏的撤回正文" not in json.dumps(res)
        assert "绝对不能泄漏的撤回正文" not in caplog.text
        assert (OWNER_DM, YESTERDAY) not in companion.journal._prepared_day_vitality

        # 3) Arbitrary ValueError -> validation_failed without raw exception text
        caplog.clear()
        monkeypatch.setattr(
            companion,
            "write_diary",
            AsyncMock(side_effect=ValueError("super secret diary body")),
        )
        with caplog.at_level(logging.WARNING):
            res = await companion.consolidator.write_missing_diary(
                event,
                now=NOW,
                llm_call=AsyncMock(
                    return_value=json.dumps(
                        {"diary": {"title": "t", "content": "c", "source_ids": ["s1"]}}
                    )
                ),
            )
        assert res["errors"] == ["diary_rejected: validation_failed"]
        assert "super secret diary body" not in json.dumps(res)
        assert "super secret diary body" not in caplog.text
        assert (OWNER_DM, YESTERDAY) not in companion.journal._prepared_day_vitality

        # 4) Parallel write already exists -> no error, sanitized INFO, diary stays None
        caplog.clear()
        monkeypatch.setattr(
            companion,
            "read_diary",
            AsyncMock(return_value=[{"day": YESTERDAY, "content": "existing"}]),
        )
        with caplog.at_level(logging.INFO):
            res = await companion.consolidator.write_missing_diary(
                event,
                now=NOW,
                llm_call=AsyncMock(
                    return_value=json.dumps(
                        {"diary": {"title": "t", "content": "c", "source_ids": ["s1"]}}
                    )
                ),
            )
        assert res["errors"] == []
        assert res["diary"] is None
        assert "already exists" in caplog.text
        assert "super secret diary body" not in caplog.text

        # 5) Owner flipped False after prep -> not_owner even if read_diary would be non-empty
        orig_is_owner = companion.journal.is_diary_owner
        monkeypatch.setattr(companion.journal, "is_diary_owner", lambda _e: False)
        res = await companion.consolidator.write_missing_diary(
            event,
            now=NOW,
            llm_call=AsyncMock(
                return_value=json.dumps(
                    {"diary": {"title": "t", "content": "c", "source_ids": ["s1"]}}
                )
            ),
        )
        assert res["errors"] == ["diary_rejected: not_owner"]
        monkeypatch.setattr(companion.journal, "is_diary_owner", orig_is_owner)

        # 6) skipped / invalid_output / consolidate empty all clear staged vitality
        res_skip = await companion.consolidator.write_missing_diary(
            event, now=NOW, llm_call=AsyncMock(return_value=json.dumps({"diary": None}))
        )
        assert res_skip["state"] == "skipped"
        assert (OWNER_DM, YESTERDAY) not in companion.journal._prepared_day_vitality

        res_bad = await companion.consolidator.write_missing_diary(
            event, now=NOW, llm_call=AsyncMock(return_value="not-json")
        )
        assert res_bad["state"] == "invalid_output"
        assert (OWNER_DM, YESTERDAY) not in companion.journal._prepared_day_vitality

        res_empty = await companion.consolidator.consolidate(
            event, now=NOW, llm_call=AsyncMock()
        )
        assert res_empty["state"] == "empty"
        assert (OWNER_DM, YESTERDAY) not in companion.journal._prepared_day_vitality

        # 7) consolidate diary_rejected paths also emit closed codes without secret leak
        batch = [{"message_id": "s1", "sender_id": OWNER_ID, "occurred_at": YESTERDAY_TS, "text": "x"}]
        monkeypatch.setattr(
            companion.consolidator,
            "select_pending_batch",
            AsyncMock(return_value=(prepared, batch)),
        )
        monkeypatch.setattr(
            companion,
            "read_diary",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            companion,
            "remember",
            AsyncMock(return_value=[]),
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            res_c = await companion.consolidator.consolidate(
                event,
                now=NOW,
                llm_call=AsyncMock(
                    return_value=json.dumps(
                        {
                            "memory_reviewed": True,
                            "memories": [],
                            "diary": {"title": "t", "content": "c", "source_ids": ["s1"]},
                        }
                    )
                ),
            )
        assert res_c["state"] == "partial"
        assert res_c["errors"] == ["diary_rejected: validation_failed"]
        assert "super secret diary body" not in json.dumps(res_c)
        assert "super secret diary body" not in caplog.text
        assert (OWNER_DM, YESTERDAY) not in companion.journal._prepared_day_vitality
    finally:
        await db.engine.dispose()
