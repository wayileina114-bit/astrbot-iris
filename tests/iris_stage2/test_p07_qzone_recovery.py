"""P07 / X11 isolated verification: narrow recovery of old judgment unknown rows.

Exercises the real SQLiteDatabase, SourceManager, CompanionManager, HostActions,
ConfiguredActions, HostQzoneActions, HostQzoneDrafts, HostQzoneParticipation,
and HostQzoneAutomation code paths with only external LLM and Qzone HTTP stubbed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.configured_actions import ConfiguredActions
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.db.po import (
    ExternalActionJob,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.external_qzone.actions import HostQzoneActions
from astrbot.core.external_qzone.automation import HostQzoneAutomation, _Run
from astrbot.core.external_qzone.qzone_protocol import QzoneProtocol
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.provider import Provider
from astrbot.core.source_manager import SourceManager

BOT_ID = "10001"
PLATFORM_ID = "default"
TARGET_AUTHOR = "20001"
OTHER_AUTHOR = "20002"
TARGET_POST_ID = "post_alpha"
TARGET_SOURCE_ID = f"{TARGET_AUTHOR}/{TARGET_POST_ID}"
OTHER_SOURCE_ID = f"{OTHER_AUTHOR}/{TARGET_POST_ID}"
PERSONA_A = "persona_a"
ACCOUNT_KEY = json.dumps(["aiocqhttp", PLATFORM_ID, BOT_ID], separators=(",", ":"))
SCOPE_KEY = json.dumps(
    ["aiocqhttp", PLATFORM_ID, BOT_ID, MessageType.FRIEND_MESSAGE.value, BOT_ID],
    separators=(",", ":"),
)
DOMAIN_KEY = json.dumps(
    [
        "aiocqhttp",
        PLATFORM_ID,
        BOT_ID,
        PERSONA_A,
        MessageType.FRIEND_MESSAGE.value,
        BOT_ID,
    ],
    separators=(",", ":"),
)
OWNER_ORIGIN = f"{PLATFORM_ID}:FriendMessage:{BOT_ID}"


class _FakeProvider(Provider):
    """Minimal Provider subclass satisfying isinstance(p, Provider)."""

    def __init__(self, provider_id: str):
        self.provider_config = {"id": provider_id, "type": "openai_chat_completion"}
        self._id = provider_id

    def meta(self):
        return SimpleNamespace(id=self._id, type="openai_chat_completion")

    def get_current_key(self) -> str:
        return "fake-key"

    async def get_models(self):
        return ["fake-model"]

    def set_key(self, key: str):
        pass

    async def text_chat(self, *args, **kwargs):
        raise NotImplementedError


def _fake_llm_response(text: str):
    return SimpleNamespace(
        usage=None,
        reasoning_content=None,
        reasoning_signature=None,
        finish_reason="stop",
        role="assistant",
        is_chunk=False,
        tools_call_name=None,
        tools_call_args=None,
        tools_call_ids=None,
        completion_text=text,
    )


def _sha256_json(obj) -> str:
    return hashlib.sha256(
        json.dumps(
            obj,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


class _FakeCronDB:
    def __init__(self, parent_hash_ref: list[str]):
        self._parent_hash_ref = parent_hash_ref
        self.jobs: dict[str, SimpleNamespace] = {}

    async def get_cron_job(self, job_id: str):
        return self.jobs.get(job_id)


def _make_fake_platform(platform_id: str = PLATFORM_ID, bot_id: str = BOT_ID):
    async def call_action(action: str, **kwargs):
        if action == "get_login_info":
            return {"user_id": int(bot_id)}
        raise AssertionError(f"Unexpected platform call_action: {action}")

    bot = SimpleNamespace(
        _wsr_api_clients={bot_id: object()},
        call_action=AsyncMock(side_effect=call_action),
    )
    platform = SimpleNamespace(
        bot=bot,
        meta=lambda: SimpleNamespace(name="aiocqhttp", id=platform_id),
    )
    return platform


async def _seed_external_post(
    stack,
    source_id: str,
    author_id: str,
    post_id: str,
    text: str,
    comments: list[dict] | None = None,
    *,
    tag: str = "seed",
) -> str:
    payload_obj = {
        "source_id": source_id,
        "sender_id": author_id,
        "text": text,
        "content_completeness": "detail",
        "origin": {
            "author_id": author_id,
            "post_id": post_id,
            "content": text,
            "comments": list(comments or []),
        },
        "reposts": [],
        "image_count": 0,
    }
    digest = hashlib.sha256(text.encode()).hexdigest()[:8]
    seed_event = await _prepare_occurrence(
        stack, f"seed-{author_id}-{post_id}-{tag}-{digest}"
    )
    observed = await stack.sources.observe_external_source(
        seed_event, "qzone", source_id, payload_obj
    )
    stack.automation._events.pop(seed_event, None)
    return observed["revision"]


async def _seed_configured_revision(
    db: SQLiteDatabase,
    scope: str,
    *,
    occurrence_id: str,
    config_hash: str,
    namespace: str = "qzone.comment",
    scheduled_for: datetime | None = None,
    source_kind: str = "configured_intention",
    tamper_sha256: bool = False,
) -> tuple[str, str]:
    when = (scheduled_for or datetime(2026, 12, 18, 12, 0, tzinfo=UTC)).astimezone(UTC)
    source_id = (
        "configured:"
        + hashlib.sha256(
            json.dumps(
                [
                    scope,
                    namespace,
                    config_hash,
                    occurrence_id,
                    BOT_ID,
                    when.isoformat(),
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
    )
    content = json.dumps(
        {
            "assets": [],
            "configuration": {
                "namespace": namespace,
                "occurrence_id": occurrence_id,
                "revision": config_hash,
            },
            "mentions": [],
            "message_id": source_id,
            "occurred_at": when.timestamp(),
            "planned_target_id": BOT_ID,
            "reply_to": [],
            "sender_id": BOT_ID,
            "sender_name": "",
            "source_kind": source_kind,
            "text": "",
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    rev = hashlib.sha256(content.encode()).hexdigest()
    stored_content = (content + " ") if tamper_sha256 else content
    async with db.get_db() as session, session.begin():
        existing = await session.get(SourceRevision, (scope, source_id, rev))
        if existing is None:
            session.add(
                SourceRevision(
                    scope=scope,
                    source_id=source_id,
                    revision=rev,
                    content=stored_content,
                )
            )
    return source_id, rev


async def _snapshot_jobs(
    db: SQLiteDatabase, job_ids: set[str] | None = None
) -> dict[str, tuple]:
    async with db.get_db() as session:
        stmt = select(ExternalActionJob).order_by(
            ExternalActionJob.created_at, ExternalActionJob.job_id
        )
        if job_ids is not None:
            stmt = stmt.where(ExternalActionJob.job_id.in_(job_ids))
        rows = (await session.scalars(stmt)).all()
    return {
        row.job_id: (
            row.job_id,
            row.parent_job_id,
            row.account,
            row.namespace,
            row.domain,
            row.fingerprint,
            row.source_refs,
            row.request,
            row.claim_token,
            row.state,
            row.receipt,
            row.created_at,
            row.updated_at,
        )
        for row in rows
    }


async def _seed_history_rows(
    db: SQLiteDatabase,
    scope: str,
    domain: str,
    account: str,
    rev_v1: str,
    rev_v2: str,
    count: int = 17,
) -> dict[str, str]:
    """Replay the handover history and optionally one more blocked decision."""
    cfg_a = hashlib.sha256(b"config-a").hexdigest()
    cfg_b = hashlib.sha256(b"config-b").hexdigest()
    base_ts = 1797598800.0  # 2026-12-18 13:00:00Z
    ids: dict[str, str] = {}
    rows: list[ExternalActionJob] = []

    async def add_gen_row(
        label: str,
        idx: int,
        *,
        cfg_hash: str,
        stage: str,
        provider_id: str,
        post_rev: str,
        state: str,
        receipt_obj: dict | None,
        occurrence_id: str,
    ):
        src_id, src_rev = await _seed_configured_revision(
            db,
            scope,
            occurrence_id=occurrence_id,
            config_hash=cfg_hash,
            scheduled_for=datetime.fromtimestamp(base_ts + idx * 3600, tz=UTC),
        )
        req_obj = {
            "operation": "comment",
            "source_id": TARGET_SOURCE_ID,
            "source_revision": post_rev,
            "target_author_id": TARGET_AUTHOR,
            "target_post_id": TARGET_POST_ID,
            "sources": [[TARGET_SOURCE_ID, post_rev]],
            "provider_id": provider_id,
            "persona_id": PERSONA_A,
            "system": "sys",
            "prompt": "prompt",
            "max_length": 0,
            "configuration_hash": cfg_hash,
            "stage": stage,
            "previous": [],
            "continuity_binding": None,
        }
        req_json = json.dumps(
            req_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        fp = hashlib.sha256(req_json.encode()).hexdigest()
        job_id = hashlib.sha256(
            f"hist:{label}:{idx}:{occurrence_id}".encode()
        ).hexdigest()
        ids[label] = job_id
        rows.append(
            ExternalActionJob(
                job_id=job_id,
                parent_job_id=None,
                account=account,
                namespace="qzone_generation",
                domain=domain,
                fingerprint=fp,
                source_refs=json.dumps([[src_id, src_rev]]),
                request=req_json,
                claim_token=f"tok-{label}",
                state=state,
                receipt=(
                    json.dumps(receipt_obj, ensure_ascii=False, separators=(",", ":"))
                    if receipt_obj is not None
                    else None
                ),
                created_at=base_ts + idx * 3600,
                updated_at=base_ts + idx * 3600 + 0.3,
            )
        )

    # Rows 1-2: config A, route A (judgment), V1, acknowledged skip
    for i in (1, 2):
        await add_gen_row(
            f"row_{i}",
            i,
            cfg_hash=cfg_a,
            stage="judgment",
            provider_id="prov_judge",
            post_rev=rev_v1,
            state="acknowledged",
            receipt_obj={
                "state": "acknowledged",
                "content": json.dumps({"action": "skip", "reason": f"skip_{i}"}),
                "decision": {"action": "skip", "reason": f"skip_{i}"},
            },
            occurrence_id=f"occ-hist-{i}",
        )
    # Row 3: config A, route A (judgment), V1, unknown / comment_model_response_unknown / retry_allowed=False
    await add_gen_row(
        "row_3",
        3,
        cfg_hash=cfg_a,
        stage="judgment",
        provider_id="prov_judge",
        post_rev=rev_v1,
        state="unknown",
        receipt_obj={
            "state": "unknown",
            "reason": "comment_model_response_unknown",
            "retry_allowed": False,
        },
        occurrence_id="occ-hist-3",
    )
    # Rows 4-15: config B, route B (decision), V1, 12x not_submitted
    for i in range(4, 16):
        await add_gen_row(
            f"row_{i}",
            i,
            cfg_hash=cfg_b,
            stage="decision",
            provider_id="prov_single",
            post_rev=rev_v1,
            state="not_submitted",
            receipt_obj={
                "state": "not_submitted",
                "reason": "unresolved_comment_generation",
                "retry_allowed": False,
            },
            occurrence_id=f"occ-hist-{i}",
        )
    # Rows from 16 onward use config B, route B (decision) and V2.
    for i in range(16, count + 1):
        await add_gen_row(
            f"row_{i}",
            i,
            cfg_hash=cfg_b,
            stage="decision",
            provider_id="prov_single",
            post_rev=rev_v2,
            state="not_submitted",
            receipt_obj={
                "state": "not_submitted",
                "reason": "unresolved_comment_generation",
                "retry_allowed": False,
            },
            occurrence_id=f"occ-hist-{i}",
        )
    async with db.get_db() as session, session.begin():
        session.add_all(rows)
    return ids


async def _build_stack(
    tmp_path: Path,
    monkeypatch,
    *,
    db_path: Path | None = None,
    llm_handler=None,
    qzone_request_handler=None,
    pipeline_providers: dict[str, str] | None = None,
    primary_source_ids: list[str] | None = None,
    like_when_comment: bool = False,
):
    db = SQLiteDatabase(str(db_path or (tmp_path / "p07.db")))
    await db.initialize()
    sources = SourceManager(db)
    sources.external_source_policies["qzone"] = lambda *_: True
    platform = _make_fake_platform()
    providers = {
        "prov_single": _FakeProvider("prov_single"),
        "prov_judge": _FakeProvider("prov_judge"),
        "prov_reason": _FakeProvider("prov_reason"),
        "prov_exec": _FakeProvider("prov_exec"),
    }
    llm_calls: list[dict] = []
    qzone_calls: list[dict] = []

    async def default_llm(**kwargs):
        llm_calls.append(kwargs)
        if llm_handler is not None:
            return await llm_handler(kwargs)
        return _fake_llm_response(
            json.dumps({"action": "skip", "reason": "voluntary_skip"})
        )

    async def fake_qzone_request(self, method, url, owner, *, data=None, params=None):
        qzone_calls.append(
            {"method": method, "url": url, "owner": owner, "data": dict(data or {})}
        )
        if qzone_request_handler is not None:
            return await qzone_request_handler(method, url, owner, data)
        return {"code": 0, "data": {"commentid": f"cmt_{len(qzone_calls)}"}}

    monkeypatch.setattr(QzoneProtocol, "_request", fake_qzone_request)

    llm_cfg = {
        "comment_pipeline_enabled": True,
        "comment_provider_id": "prov_single",
        "comment_prompt": "Keep it natural.",
        "comment_max_length": 200,
    }
    if pipeline_providers:
        llm_cfg.update(pipeline_providers)

    qzone_cfg = {
        "max_feed_limit": 20,
        "llm": llm_cfg,
        "trigger": {
            "comment_cron": "0 * * * *",
            "comment_offset": 0,
            "comment_latest_count": 2,
            "like_when_comment": like_when_comment,
            "send_admin": False,
        },
    }
    companion_cfg = {
        "identity": {"owner_ids": ["99999"]},
        "capabilities": {"qzone": {"enabled": True}},
        "memory": {"enabled": True, "memory_injection": {"enabled": True}},
        "qzone": qzone_cfg,
    }

    conv_mgr = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value=None),
        get_conversation=AsyncMock(return_value=None),
    )
    persona_mgr = SimpleNamespace(
        resolve_selected_persona=AsyncMock(return_value=(PERSONA_A, {}, False, None)),
        get_persona=AsyncMock(
            return_value=SimpleNamespace(system_prompt="You are a test cat.")
        ),
    )
    parent_hash_ref = [""]
    cron_db = _FakeCronDB(parent_hash_ref)
    cron_mgr = SimpleNamespace(
        db=cron_db,
        _native_handlers={},
        _running_tasks={},
        register_native_handler=lambda name, handler: (
            cron_mgr._native_handlers.__setitem__(name, handler)
        ),
        unregister_native_handler=lambda name, handler: cron_mgr._native_handlers.pop(
            name, None
        ),
        list_jobs=AsyncMock(return_value=[]),
    )

    async def read_source(message_id, *, event, revision=None):
        return await sources.read(event, message_id, revision=revision)

    context = SimpleNamespace(
        sources=sources,
        read_source=read_source,
        companion_configuration=companion_cfg,
        conversation_manager=conv_mgr,
        persona_manager=persona_mgr,
        cron_manager=cron_mgr,
        get_config=lambda _origin=None: {"timezone": "UTC"},
        get_platform_inst=lambda pid: platform if pid == PLATFORM_ID else None,
        get_provider_by_id=lambda pid: providers.get(pid),
        get_using_provider_async=AsyncMock(return_value=providers["prov_single"]),
        llm_generate=default_llm,
        platform_manager=SimpleNamespace(platform_insts=[platform]),
        companion_hooks=SimpleNamespace(active=True),
    )
    companion = CompanionManager(context)
    context.companion = companion
    host_actions = HostActions(companion)
    context.companion_actions = host_actions
    grants = ConfiguredActions(context)
    context.companion_configured_actions = grants

    feed_ids = list(primary_source_ids or [TARGET_SOURCE_ID])

    async def fake_list(_event, **_kwargs):
        return SimpleNamespace(
            content=[
                SimpleNamespace(
                    text=json.dumps(
                        {
                            "state": "available",
                            "primary_source_ids": feed_ids,
                            "unavailable_items": [],
                            "pagination": {},
                        }
                    )
                )
            ]
        )

    async def fake_view(event, source_ids, **_kwargs):
        posts = []
        for sid in source_ids:
            res = await sources.read_external_source(event, "qzone", sid)
            if res.get("state") == "available":
                posts.append(
                    {
                        "source_id": sid,
                        "text": res["payload"]["text"],
                        "image_count": 0,
                    }
                )
        return SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="text",
                    text=json.dumps({"state": "available", "posts": posts}),
                )
            ]
        )

    service = SimpleNamespace(
        context=context,
        sources=sources,
        database=db,
        _active=True,
        configuration=qzone_cfg,
        client=object(),
        images=None,
        account=AsyncMock(return_value=SimpleNamespace(bot_id=BOT_ID)),
        feeds=SimpleNamespace(list=fake_list),
        _view=fake_view,
        _authorize=AsyncMock(return_value=True),
    )
    qzone_actions = HostQzoneActions(service)
    automation = HostQzoneAutomation(qzone_actions)
    for kind in (*automation.parents, "life"):
        grants.register("qzone." + kind, automation._policy)
    for name, handler in automation._handlers.items():
        cron_mgr.register_native_handler(name, handler)
    qzone_actions.automation = service.automation = automation
    automation._active = True
    _, cfg_hash = automation._definition()
    parent_hash_ref[0] = cfg_hash
    cron_db.jobs[automation.parent_id] = SimpleNamespace(
        job_id=automation.parent_id,
        enabled=True,
        status="running",
        payload={
            "_native_handler": "qzone.comment",
            "configuration_hash": cfg_hash,
        },
    )
    automation._jobs.add(automation.parent_id)

    return SimpleNamespace(
        db=db,
        sources=sources,
        companion=companion,
        host_actions=host_actions,
        grants=grants,
        service=service,
        qzone_actions=qzone_actions,
        automation=automation,
        providers=providers,
        cron_db=cron_db,
        qzone_cfg=qzone_cfg,
        companion_cfg=companion_cfg,
        llm_calls=llm_calls,
        qzone_calls=qzone_calls,
        feed_ids=feed_ids,
    )


async def _prepare_occurrence(
    stack,
    occurrence_id: str,
    *,
    scheduled_for: datetime | None = None,
    override_cfg_hash: str | None = None,
):
    auto = stack.automation
    _, cfg_hash = auto._definition()
    when = scheduled_for or datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
    event = await stack.grants.prepare(
        "qzone.comment",
        occurrence_id=occurrence_id,
        scheduled_for=when,
        platform_id=PLATFORM_ID,
        bot_id=BOT_ID,
        group_id="",
        target_id=BOT_ID,
    )
    run = _Run(
        auto.parent_id,
        json.dumps(
            stack.cron_db.jobs[auto.parent_id].payload,
            sort_keys=True,
            separators=(",", ":"),
        ),
        override_cfg_hash or cfg_hash,
        occurrence_id,
        when,
        "comment",
    )
    auto._events[event] = run
    event.set_extra("_qzone_automation_run", run)
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("model_action", ["skip", "comment"])
@pytest.mark.parametrize("count", [17, 18])
async def test_history_rows_plus_independent_opportunity(
    tmp_path, monkeypatch, model_action, count
):
    """Previous rows stay unchanged on the next independent opportunity."""
    seen_stages: list[str] = []

    async def llm(kwargs):
        seen_stages.append("decision")
        if model_action == "skip":
            return _fake_llm_response(
                json.dumps({"action": "skip", "reason": "not_interested"})
            )
        return _fake_llm_response(
            json.dumps(
                {
                    "action": "comment",
                    "reason": "nice_post",
                    "intent": "reply",
                    "comment": "Looks lovely today!",
                }
            )
        )

    stack = await _build_stack(tmp_path, monkeypatch, llm_handler=llm)
    rev_v1 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "Post V1", tag="v1"
    )
    rev_v2 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "Post V2", tag="v2"
    )
    hist_ids = await _seed_history_rows(
        stack.db, SCOPE_KEY, DOMAIN_KEY, ACCOUNT_KEY, rev_v1, rev_v2, count
    )
    before = await _snapshot_jobs(stack.db, set(hist_ids.values()))
    assert len(before) == count

    event = await _prepare_occurrence(stack, f"occ-{count + 1}-independent")
    outcome = await stack.automation._cycle(event, stack.qzone_cfg)
    assert outcome.state == "completed"
    assert len(stack.llm_calls) == 1
    if model_action == "skip":
        assert len(stack.qzone_calls) == 0
        assert outcome.receipt["confirmed"] == 0
        assert outcome.receipt["skipped_unresolved"] == 0
    else:
        assert len(stack.qzone_calls) == 1
        assert stack.qzone_calls[0]["data"]["content"] == "Looks lovely today!"
        assert outcome.receipt["confirmed"] == 1
        assert outcome.receipt["skipped_unresolved"] == 0

    after = await _snapshot_jobs(stack.db, set(hist_ids.values()))
    assert after == before


@pytest.mark.asyncio
async def test_route_switch_decision_to_multistage_judgment_and_back(
    tmp_path, monkeypatch
):
    """Switching from old judgment to new decision and back to multi-stage works cleanly."""
    call_idx = 0

    async def llm(kwargs):
        nonlocal call_idx
        call_idx += 1
        prompt = kwargs["prompt"]
        if "Do not write a public comment yet" in prompt:
            return _fake_llm_response(
                json.dumps({"action": "comment", "reason": "engage"})
            )
        if "internal reasoning plan" in prompt:
            return _fake_llm_response("warm and brief")
        return _fake_llm_response("Nice photo!")

    stack = await _build_stack(
        tmp_path,
        monkeypatch,
        llm_handler=llm,
        pipeline_providers={
            "comment_judgment_provider_id": "prov_judge",
            "comment_reasoning_provider_id": "prov_reason",
            "comment_execution_provider_id": "prov_exec",
        },
    )
    rev_v1 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V1", tag="v1"
    )
    rev_v2 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V2", tag="v2"
    )
    hist_ids = await _seed_history_rows(
        stack.db, SCOPE_KEY, DOMAIN_KEY, ACCOUNT_KEY, rev_v1, rev_v2
    )
    before_17 = await _snapshot_jobs(stack.db, set(hist_ids.values()))

    event_18 = await _prepare_occurrence(stack, "occ-18-multistage")
    outcome = await stack.automation._cycle(event_18, stack.qzone_cfg)
    assert outcome.state == "completed"
    assert call_idx == 3
    assert len(stack.qzone_calls) == 1
    assert stack.qzone_calls[0]["data"]["content"] == "Nice photo!"
    assert await _snapshot_jobs(stack.db, set(hist_ids.values())) == before_17


@pytest.mark.asyncio
@pytest.mark.parametrize("judgment_earlier", [True, False])
async def test_neg_old_judgment_plus_real_qzone_unknown_either_order(
    tmp_path, monkeypatch, caplog, judgment_earlier
):
    """Real qzone unknown always beats recoverable judgment unknown regardless of created_at order."""
    stack = await _build_stack(tmp_path, monkeypatch)
    rev_v1 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V1", tag="v1"
    )
    hist_ids = await _seed_history_rows(
        stack.db, SCOPE_KEY, DOMAIN_KEY, ACCOUNT_KEY, rev_v1, rev_v1
    )
    qzone_ts = 1797600000.0 + (20000 if judgment_earlier else -20000)
    async with stack.db.get_db() as session, session.begin():
        session.add(
            ExternalActionJob(
                job_id="real-qzone-unknown",
                parent_job_id=None,
                account=ACCOUNT_KEY,
                namespace="qzone",
                domain=DOMAIN_KEY,
                fingerprint="fp-real-unknown",
                source_refs="[]",
                request=json.dumps(
                    {
                        "operation": "comment",
                        "target_author_id": TARGET_AUTHOR,
                        "target_post_id": TARGET_POST_ID,
                    }
                ),
                claim_token="tok-real",
                state="unknown",
                receipt=json.dumps({"state": "unknown", "retry_allowed": False}),
                created_at=qzone_ts,
                updated_at=qzone_ts,
            )
        )
    before_17 = await _snapshot_jobs(stack.db, set(hist_ids.values()))
    event = await _prepare_occurrence(stack, "occ-neg-real-unknown")
    with caplog.at_level(logging.WARNING):
        outcome = await stack.automation._cycle(event, stack.qzone_cfg)
    assert outcome.state == "completed"
    assert outcome.receipt["status"] == "sticky_unresolved"
    assert outcome.receipt["skipped_unresolved"] == 1
    assert len(stack.llm_calls) == 0
    assert len(stack.qzone_calls) == 0
    assert "reason=unresolved_comment" in "\n".join(
        r.getMessage() for r in caplog.records
    )
    assert await _snapshot_jobs(stack.db, set(hist_ids.values())) == before_17


@pytest.mark.asyncio
async def test_neg_real_qzone_unknown_overrides_earlier_acknowledged(
    tmp_path, monkeypatch
):
    """Fixes LIMIT 1 ordering hazard: later unknown beats earlier acknowledged."""
    stack = await _build_stack(tmp_path, monkeypatch)
    await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V1", tag="v1"
    )
    async with stack.db.get_db() as session, session.begin():
        session.add_all(
            [
                ExternalActionJob(
                    job_id="real-ack-earlier",
                    parent_job_id=None,
                    account=ACCOUNT_KEY,
                    namespace="qzone",
                    domain=DOMAIN_KEY,
                    fingerprint="fp-ack",
                    source_refs="[]",
                    request=json.dumps(
                        {
                            "operation": "comment",
                            "target_author_id": TARGET_AUTHOR,
                            "target_post_id": TARGET_POST_ID,
                        }
                    ),
                    claim_token="tok-ack",
                    state="acknowledged",
                    receipt=json.dumps({"state": "acknowledged"}),
                    created_at=100.0,
                    updated_at=100.0,
                ),
                ExternalActionJob(
                    job_id="real-unk-later",
                    parent_job_id=None,
                    account=ACCOUNT_KEY,
                    namespace="qzone",
                    domain=DOMAIN_KEY,
                    fingerprint="fp-unk",
                    source_refs="[]",
                    request=json.dumps(
                        {
                            "operation": "comment",
                            "target_author_id": TARGET_AUTHOR,
                            "target_post_id": TARGET_POST_ID,
                        }
                    ),
                    claim_token="tok-unk",
                    state="unknown",
                    receipt=json.dumps({"state": "unknown", "retry_allowed": False}),
                    created_at=200.0,
                    updated_at=200.0,
                ),
            ]
        )
    event = await _prepare_occurrence(stack, "occ-limit1-fix")
    outcome = await stack.automation._cycle(event, stack.qzone_cfg)
    assert outcome.receipt["status"] == "sticky_unresolved"
    assert outcome.receipt["skipped_unresolved"] == 1
    assert len(stack.llm_calls) == 0
    assert len(stack.qzone_calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    [
        "second_requested",
        "recovered_unknown_no_receipt",
        "unknown_wrong_reason",
        "unknown_retry_allowed_true",
        "unknown_non_judgment_stage",
        "row3_has_child",
        "bad_source_sha256",
        "wrong_source_kind",
        "wrong_source_namespace",
        "empty_occurrence_id",
        "missing_configured_ref",
        "same_occurrence_id_new_route_and_v2",
    ],
)
async def test_neg_strict_six_conditions_fail_closed(tmp_path, monkeypatch, variant):
    """Any single violation of the 6 strict conditions fails closed as unresolved_comment_generation."""
    stack = await _build_stack(tmp_path, monkeypatch)
    rev_v1 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V1", tag="v1"
    )
    rev_v2 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V2", tag="v2"
    )
    hist_ids = await _seed_history_rows(
        stack.db, SCOPE_KEY, DOMAIN_KEY, ACCOUNT_KEY, rev_v1, rev_v2
    )
    occ = "occ-18-neg"
    if variant == "same_occurrence_id_new_route_and_v2":
        occ = "occ-hist-3"
    elif variant in {
        "second_requested",
        "recovered_unknown_no_receipt",
        "unknown_wrong_reason",
        "unknown_retry_allowed_true",
        "unknown_non_judgment_stage",
    }:
        state = "requested" if variant == "second_requested" else "unknown"
        stage = "decision" if variant == "unknown_non_judgment_stage" else "judgment"
        receipt_map = {
            "second_requested": None,
            "recovered_unknown_no_receipt": None,
            "unknown_wrong_reason": json.dumps(
                {"state": "unknown", "reason": "other_error", "retry_allowed": False}
            ),
            "unknown_retry_allowed_true": json.dumps(
                {
                    "state": "unknown",
                    "reason": "comment_model_response_unknown",
                    "retry_allowed": True,
                }
            ),
            "unknown_non_judgment_stage": json.dumps(
                {
                    "state": "unknown",
                    "reason": "comment_model_response_unknown",
                    "retry_allowed": False,
                }
            ),
        }
        async with stack.db.get_db() as session, session.begin():
            session.add(
                ExternalActionJob(
                    job_id=f"extra-{variant}",
                    parent_job_id=None,
                    account=ACCOUNT_KEY,
                    namespace="qzone_generation",
                    domain=DOMAIN_KEY,
                    fingerprint=f"fp-{variant}",
                    source_refs="[]",
                    request=json.dumps(
                        {
                            "operation": "comment",
                            "stage": stage,
                            "target_author_id": TARGET_AUTHOR,
                            "target_post_id": TARGET_POST_ID,
                        }
                    ),
                    claim_token="tok-extra",
                    state=state,
                    receipt=receipt_map[variant],
                    created_at=1797690000.0,
                    updated_at=1797690000.0,
                )
            )
    elif variant == "row3_has_child":
        async with stack.db.get_db() as session, session.begin():
            session.add(
                ExternalActionJob(
                    job_id="child-of-row3",
                    parent_job_id=hist_ids["row_3"],
                    account=ACCOUNT_KEY,
                    namespace="qzone_generation",
                    domain=DOMAIN_KEY,
                    fingerprint="fp-child",
                    source_refs="[]",
                    request=json.dumps({"operation": "comment", "stage": "reasoning"}),
                    claim_token="tok-child",
                    state="rejected",
                    receipt=json.dumps({"state": "rejected"}),
                    created_at=1797690000.0,
                    updated_at=1797690000.0,
                )
            )
    else:
        cfg_a = hashlib.sha256(b"config-a").hexdigest()
        async with stack.db.get_db() as session, session.begin():
            row3 = await session.get(ExternalActionJob, hist_ids["row_3"])
            if variant == "missing_configured_ref":
                row3.source_refs = json.dumps([["plain_msg_1", "abc"]])
            else:
                src_id, src_rev = await _seed_configured_revision(
                    stack.db,
                    SCOPE_KEY,
                    occurrence_id="" if variant == "empty_occurrence_id" else "occ-bad",
                    config_hash=cfg_a,
                    namespace="qzone.reply"
                    if variant == "wrong_source_namespace"
                    else "qzone.comment",
                    source_kind="platform_message"
                    if variant == "wrong_source_kind"
                    else "configured_intention",
                    tamper_sha256=(variant == "bad_source_sha256"),
                )
                row3.source_refs = json.dumps([[src_id, src_rev]])

    before_count = len(await _snapshot_jobs(stack.db))
    event = await _prepare_occurrence(stack, occ)
    outcome = await stack.automation._cycle(event, stack.qzone_cfg)
    assert outcome.state == "completed"
    assert outcome.receipt["status"] == "sticky_unresolved"
    assert outcome.receipt["skipped_unresolved"] == 1
    assert len(stack.llm_calls) == 0
    assert len(stack.qzone_calls) == 0
    # Precheck must NOT spam extra not_submitted rows for unchanged blocks.
    assert len(await _snapshot_jobs(stack.db)) == before_count


@pytest.mark.asyncio
async def test_cycle_precheck_dedups_warn_and_avoids_not_submitted_spam(
    tmp_path, monkeypatch, caplog
):
    """Repeated blocked cycles emit WARN once per unchanged reason and add 0 ledger rows."""
    stack = await _build_stack(tmp_path, monkeypatch)
    await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V1", tag="v1"
    )
    async with stack.db.get_db() as session, session.begin():
        session.add(
            ExternalActionJob(
                job_id="blocked-gen-no-reason",
                parent_job_id=None,
                account=ACCOUNT_KEY,
                namespace="qzone_generation",
                domain=DOMAIN_KEY,
                fingerprint="fp-no-reason",
                source_refs="[]",
                request=json.dumps(
                    {
                        "operation": "comment",
                        "stage": "decision",
                        "target_author_id": TARGET_AUTHOR,
                        "target_post_id": TARGET_POST_ID,
                    }
                ),
                claim_token="tok-nr",
                state="unknown",
                receipt=None,
                created_at=100.0,
                updated_at=100.0,
            )
        )
    with caplog.at_level(logging.WARNING):
        for i in range(3):
            event = await _prepare_occurrence(stack, f"occ-spam-{i}")
            outcome = await stack.automation._cycle(event, stack.qzone_cfg)
            assert outcome.receipt["status"] == "sticky_unresolved"
    blocked_warns = [
        r
        for r in caplog.records
        if "target blocked by existing record" in r.getMessage()
    ]
    assert len(blocked_warns) == 1
    assert blocked_warns[0].levelno == logging.WARNING
    assert TARGET_AUTHOR not in blocked_warns[0].getMessage()
    assert TARGET_POST_ID not in blocked_warns[0].getMessage()
    assert len(await _snapshot_jobs(stack.db)) == 1


@pytest.mark.asyncio
async def test_unrelated_target_participates_normally_while_blocked_target_skips(
    tmp_path, monkeypatch
):
    """Same post_id with different author_id is unaffected and participates normally."""

    async def llm(kwargs):
        return _fake_llm_response(
            json.dumps(
                {
                    "action": "comment",
                    "reason": "ok",
                    "intent": "hi",
                    "comment": "Hello other author!",
                }
            )
        )

    stack = await _build_stack(
        tmp_path,
        monkeypatch,
        llm_handler=llm,
        primary_source_ids=[TARGET_SOURCE_ID, OTHER_SOURCE_ID],
    )
    await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "Blocked", tag="blk"
    )
    await _seed_external_post(
        stack, OTHER_SOURCE_ID, OTHER_AUTHOR, TARGET_POST_ID, "Unrelated", tag="oth"
    )
    async with stack.db.get_db() as session, session.begin():
        session.add(
            ExternalActionJob(
                job_id="real-qzone-block-target",
                parent_job_id=None,
                account=ACCOUNT_KEY,
                namespace="qzone",
                domain=DOMAIN_KEY,
                fingerprint="fp-block",
                source_refs="[]",
                request=json.dumps(
                    {
                        "operation": "comment",
                        "target_author_id": TARGET_AUTHOR,
                        "target_post_id": TARGET_POST_ID,
                    }
                ),
                claim_token="tok-blk",
                state="unknown",
                receipt=json.dumps({"state": "unknown", "retry_allowed": False}),
                created_at=100.0,
                updated_at=100.0,
            )
        )
    event = await _prepare_occurrence(stack, "occ-mixed-batch")
    outcome = await stack.automation._cycle(event, stack.qzone_cfg)
    assert outcome.state == "completed"
    assert outcome.receipt["status"] == "partial_success"
    assert outcome.receipt["confirmed"] == 1
    assert outcome.receipt["skipped_unresolved"] == 1
    assert len(stack.qzone_calls) == 1
    assert stack.qzone_calls[0]["owner"] == OTHER_AUTHOR


@pytest.mark.asyncio
async def test_concurrent_two_workers_submit_at_most_once(tmp_path, monkeypatch):
    """Two concurrent workers hitting the 18th opportunity submit at most 1 comment."""
    gate = asyncio.Event()
    entered = 0

    async def llm(kwargs):
        nonlocal entered
        entered += 1
        gate.set()
        await asyncio.sleep(0.05)
        return _fake_llm_response(
            json.dumps(
                {
                    "action": "comment",
                    "reason": "yes",
                    "intent": "say",
                    "comment": "One comment only!",
                }
            )
        )

    stack = await _build_stack(tmp_path, monkeypatch, llm_handler=llm)
    rev_v1 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V1", tag="v1"
    )
    rev_v2 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V2", tag="v2"
    )
    hist_ids = await _seed_history_rows(
        stack.db, SCOPE_KEY, DOMAIN_KEY, ACCOUNT_KEY, rev_v1, rev_v2
    )
    before_17 = await _snapshot_jobs(stack.db, set(hist_ids.values()))

    ev_a = await _prepare_occurrence(
        stack, "occ-18-worker-a", scheduled_for=datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
    )
    ev_b = await _prepare_occurrence(
        stack, "occ-18-worker-b", scheduled_for=datetime(2026, 12, 22, 6, 1, tzinfo=UTC)
    )
    await asyncio.gather(
        stack.automation._cycle(ev_a, stack.qzone_cfg),
        stack.automation._cycle(ev_b, stack.qzone_cfg),
    )
    assert len(stack.llm_calls) == 1
    assert len(stack.qzone_calls) == 1
    assert await _snapshot_jobs(stack.db, set(hist_ids.values())) == before_17


@pytest.mark.asyncio
async def test_generation_logs_sanitized_warning_when_submitted_true(
    tmp_path, monkeypatch, caplog
):
    """Exceptions after submitted=True log sanitized WARNING with stage/phase/submitted/exc_type."""
    secret_exc = "SECRET_TOKEN_XYZ_COOKIE_999"

    async def boom_llm(kwargs):
        raise RuntimeError(secret_exc)

    stack = await _build_stack(tmp_path, monkeypatch, llm_handler=boom_llm)
    await _seed_external_post(
        stack,
        TARGET_SOURCE_ID,
        TARGET_AUTHOR,
        TARGET_POST_ID,
        "POST_SECRET_BODY",
        tag="boom",
    )
    from astrbot.core.external_qzone.patrol import PatrolFailure

    event = await _prepare_occurrence(stack, "occ-gen-boom")
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PatrolFailure):
            await stack.automation._cycle(event, stack.qzone_cfg)
    warns = [
        r for r in caplog.records if "Qzone comment generation failed" in r.getMessage()
    ]
    assert len(warns) == 1
    msg = warns[0].getMessage()
    assert "stage=decision" in msg
    assert "phase=llm_generate" in msg
    assert "submitted=True" in msg
    assert "exc_type=RuntimeError" in msg
    assert secret_exc not in msg
    assert "POST_SECRET_BODY" not in msg
    assert TARGET_AUTHOR not in msg


@pytest.mark.asyncio
async def test_two_process_restart_persistence_and_recover(tmp_path, monkeypatch):
    """Second fresh Python process sharing the same SQLite DB keeps 17 rows intact and handles recover."""
    db_file = tmp_path / "shared_p07.db"
    stack = await _build_stack(tmp_path, monkeypatch, db_path=db_file)
    rev_v1 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V1", tag="v1"
    )
    rev_v2 = await _seed_external_post(
        stack, TARGET_SOURCE_ID, TARGET_AUTHOR, TARGET_POST_ID, "V2", tag="v2"
    )
    hist_ids = await _seed_history_rows(
        stack.db, SCOPE_KEY, DOMAIN_KEY, ACCOUNT_KEY, rev_v1, rev_v2
    )
    # Also insert an in-flight requested row that must become unrecoverable unknown after restart.
    async with stack.db.get_db() as session, session.begin():
        session.add(
            ExternalActionJob(
                job_id="inflight-before-crash",
                parent_job_id=None,
                account=ACCOUNT_KEY,
                namespace="qzone_generation",
                domain=DOMAIN_KEY,
                fingerprint="fp-inflight",
                source_refs="[]",
                request=json.dumps(
                    {
                        "operation": "comment",
                        "stage": "judgment",
                        "target_author_id": TARGET_AUTHOR,
                        "target_post_id": TARGET_POST_ID,
                    }
                ),
                claim_token="tok-crash",
                state="requested",
                receipt=None,
                created_at=1797699999.0,
                updated_at=1797699999.0,
            )
        )
    before_17 = await _snapshot_jobs(stack.db, set(hist_ids.values()))
    await stack.db.engine.dispose()

    script = f"""
import asyncio, json
from pathlib import Path
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.companion.actions import HostActions
from astrbot.core.db.po import ExternalActionJob
from sqlalchemy import select

async def main():
    db = SQLiteDatabase({str(db_file)!r})
    await db.initialize()
    class _Auth:
        database = db
        sources = None
    actions = HostActions(_Auth())
    await actions.recover()
    async with db.get_db() as session:
        crashed = await session.get(ExternalActionJob, "inflight-before-crash")
        assert crashed.state == "unknown"
        assert crashed.receipt is None
        rows = (await session.scalars(
            select(ExternalActionJob).where(ExternalActionJob.job_id.in_({sorted(hist_ids.values())!r}))
        )).all()
        assert len(rows) == 17
    await db.engine.dispose()
    print("TWO_PROC_OK")

asyncio.run(main())
"""
    repo_root = str(Path(__file__).resolve().parents[2])
    env = {
        "PYTHONPATH": repo_root,
        "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", ""),
    }
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-B", "-X", "utf8", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "TWO_PROC_OK" in proc.stdout

    # Back in process 1: recovered row has state='unknown', receipt=None -> must fail closed!
    stack2 = await _build_stack(tmp_path, monkeypatch, db_path=db_file)
    assert await _snapshot_jobs(stack2.db, set(hist_ids.values())) == before_17
    event_after = await _prepare_occurrence(stack2, "occ-after-restart")
    outcome = await stack2.automation._cycle(event_after, stack2.qzone_cfg)
    assert outcome.receipt["status"] == "sticky_unresolved"
    assert outcome.receipt["skipped_unresolved"] == 1
    assert len(stack2.llm_calls) == 0
    assert len(stack2.qzone_calls) == 0
