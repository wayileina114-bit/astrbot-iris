"""Restores are staged under a fresh isolated root and never use the active DB."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.actions import HostActions
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_detail_contract import call_real_page, make_real_page_api
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)
from tests.test_native_input_recovery_dispatch import RecoveryRuntime

PREVIOUS = "233fb2ea1c238f5f4cfaf0b3ef898aae9542737a"


@pytest.mark.asyncio
async def test_new_desk_data_and_receipts_readable_with_previous_core(
    tmp_path, monkeypatch
):
    """Execute previous core and previous plugin, with their own Python module cache."""
    root = Path(__file__).resolve().parents[2]
    if not shutil.which("git"):
        pytest.skip("Previous source tree not available")
    cat_check = await asyncio.to_thread(
        subprocess.run,
        ["git", "cat-file", "-e", PREVIOUS],
        cwd=root,
        capture_output=True,
    )
    if cat_check.returncode:
        pytest.skip("Previous source tree not available")
    base = tmp_path / "old"
    base.mkdir()
    archive = tmp_path / "previous.tar"
    await asyncio.to_thread(
        subprocess.run,
        [
            "git",
            "archive",
            "-o",
            str(archive),
            PREVIOUS,
            "astrbot",
            "tests/iris_stage2",
            "data/plugins/astrbot_plugin_cat_companion",
        ],
        cwd=root,
        check=True,
    )
    with tarfile.open(archive) as source:
        source.extractall(base, filter="data")
    state = tmp_path / "state"
    state.mkdir()
    page, soul = make_real_page_api(state, monkeypatch)
    gen = AsyncMock(return_value="old-reader-positive")
    page.plugin.context.get_using_provider = lambda: SimpleNamespace(text_chat=gen)
    try:

        async def drop(text):
            status, result = await call_real_page(
                page.page_desk_drop, body={"kind": "note", "text": text}
            )
            assert status == 201
            return result["item"]["id"]

        keep = await drop("STILL_AUTHORIZED")
        req = {"note_id": keep, "client_request_id": "settled"}
        assert (await call_real_page(page.page_desk_cat_reply, body=req))[0] == 201
        gone = await drop("WITHDRAWN")
        assert (
            await call_real_page(
                page.page_desk_item_action, body={"id": gone, "action": "dismiss"}
            )
        )[0] == 200
    finally:
        await soul.close()

    # Also write core SQLite tables (SourceHead, CompanionHead/CompanionRevision,
    # ExternalActionJob) with the NEW core so PREVIOUS verifies full schema & safety parity.
    core_dir = state / "core_db"
    core_dir.mkdir()
    db, sources, companion, core_soul, hooks, refs = await build_real_qq_runtime(
        core_dir, monkeypatch
    )
    actions = companion.context.companion_actions = HostActions(companion)
    try:
        ev_keep = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_keep",
            sender_id=OWNER_ID,
            text="STILL_LIVE_MEMORY",
        )
        await seed_real_source(
            db,
            sources,
            ev_keep,
            "m_keep",
            sender_id=OWNER_ID,
            text="STILL_LIVE_MEMORY",
            occurred_at=time.time() - 60,
        )
        prepared_keep = await companion.prepare(ev_keep)
        await companion.remember(
            ev_keep,
            prepared_keep,
            [
                {
                    "type": "fact",
                    "key": "keep_fact",
                    "content": "STILL_LIVE_MEMORY",
                    "source_ids": ["m_keep"],
                }
            ],
            automatic=False,
        )
        ev_gone = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="m_gone",
            sender_id=OWNER_ID,
            text="REVOKED_QQ_SECRET",
        )
        await seed_real_source(
            db,
            sources,
            ev_gone,
            "m_gone",
            sender_id=OWNER_ID,
            text="REVOKED_QQ_SECRET",
            occurred_at=time.time() - 30,
        )
        prepared_gone = await companion.prepare(ev_gone)
        await companion.remember(
            ev_gone,
            prepared_gone,
            [
                {
                    "type": "fact",
                    "key": "gone_fact",
                    "content": "REVOKED_QQ_SECRET",
                    "source_ids": ["m_gone"],
                }
            ],
            automatic=False,
        )
        await sources.record(
            SourceObservation(sources._scope(ev_gone), "m_gone", "revoke")
        )

        async def _allow(_ev, _req):
            return True

        async def _perform():
            return {"state": "acknowledged", "receipt_token": "ack-once-token"}

        job_receipt = await actions.run(
            ev_keep,
            prepared_keep,
            "compat_probe",
            {"op": "send_note", "key": "once"},
            _perform,
            authorize=_allow,
        )
        assert job_receipt["state"] == "acknowledged"
        job_id = job_receipt["job_id"]
    finally:
        await actions.close()
        await hooks.close()
        await refs.close()
        await core_soul.close()
        await db.engine.dispose()

    script = """
import asyncio, json, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import select
import astrbot
from astrbot.core.companion.actions import HostActions
from astrbot.core.db.po import CompanionHead, CompanionRevision, ExternalActionJob, SourceHead
from astrbot.core.provider.entities import ProviderRequest
from tests.iris_stage2.test_detail_contract import call_real_page, make_real_page_api
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
)
assert Path(astrbot.__file__).resolve().is_relative_to(Path.cwd())
async def check():
    path, core_path, keep, gone, job_id = sys.argv[1:]
    with pytest.MonkeyPatch.context() as mp:
        page, soul = make_real_page_api(Path(path), mp)
        fn = AsyncMock(side_effect=AssertionError("double execution"))
        page.plugin.context.get_using_provider = lambda: SimpleNamespace(text_chat=fn)
        try:
            status, state = await call_real_page(page.page_desk_state)
            assert status == 200 and "STILL_AUTHORIZED" in str(state) and "WITHDRAWN" not in str(state)
            code, receipt = await call_real_page(page.page_desk_cat_reply, body={"note_id": keep, "client_request_id": "settled"})
            assert code == 200 and "old-reader-positive" in str(receipt) and not fn.await_count
            assert "STILL_AUTHORIZED" not in str((await call_real_page(page.page_desk_state, username="foreign"))[1])
            gone_detail = await call_real_page(page.page_experience_detail, query={"item_id": gone})
            assert gone_detail[0] == 403 and "WITHDRAWN" not in str(gone_detail)
        finally:
            await soul.close()

    # Open the core SQLite tables written by NEW code using PREVIOUS core.
    with pytest.MonkeyPatch.context() as mp:
        db, sources, companion, core_soul, hooks, refs = await build_real_qq_runtime(Path(core_path), mp)
        actions = companion.context.companion_actions = HostActions(companion)
        try:
            async with db.get_db() as session:
                heads = (await session.scalars(select(CompanionHead))).all()
                revs = (await session.scalars(select(CompanionRevision))).all()
                src_heads = (await session.scalars(select(SourceHead))).all()
                jobs = (await session.scalars(select(ExternalActionJob))).all()
                assert len(heads) >= 2 and len(revs) >= 2
                assert {s.source_id: s.allowed for s in src_heads} == {"m_keep": True, "m_gone": False}
                assert len(jobs) == 1 and jobs[0].job_id == job_id and jobs[0].state == "acknowledged"

            ev_keep = _make_qq_event(
                companion.context,
                OWNER_DM,
                message_id="m_keep",
                sender_id=OWNER_ID,
                text="STILL_LIVE_MEMORY",
            )
            assert (await sources.read(ev_keep, "m_keep"))["state"] == "available"
            assert (await sources.read(ev_keep, "m_gone"))["state"] != "available"

            req = ProviderRequest(prompt="STILL_LIVE_MEMORY")
            await hooks.prepare(ev_keep, req)
            evidence = _request_evidence_text(req)
            assert "STILL_LIVE_MEMORY" in evidence
            assert "REVOKED_QQ_SECRET" not in evidence

            prepared = ev_keep.get_extra("_companion_prepared")
            no_double = AsyncMock(side_effect=AssertionError("ExternalActionJob double execution"))
            async def _allow(_ev, _req):
                return True
            replay = await actions.run(
                ev_keep,
                prepared,
                "compat_probe",
                {"op": "send_note", "key": "once"},
                no_double,
                authorize=_allow,
            )
            assert replay["state"] == "acknowledged"
            assert replay["job_id"] == job_id
            assert replay["receipt_token"] == "ack-once-token"
            assert not no_double.await_count
        finally:
            await actions.close()
            await hooks.close()
            await refs.close()
            await core_soul.close()
            await db.engine.dispose()
asyncio.run(check())
"""
    env = {**os.environ, "PYTHONPATH": str(base)}
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-B", "-c", script, str(state), str(core_dir), keep, gone, job_id],
        cwd=base,
        env=env,
        capture_output=True,
        timeout=75,
    )
    assert result.returncode == 0, result.stderr.decode("utf8", "replace")[-1200:]


@pytest.mark.asyncio
async def test_restore_replays_later_dismissal_before_serving_any_snapshot(tmp_path,monkeypatch):
    active=tmp_path/"a"
    active.mkdir()
    page,soul=make_real_page_api(active,monkeypatch)
    async def drop(body):
        state,res=await call_real_page(page.page_desk_drop,body={"kind":"note","text":body})
        assert state==201
        return res["item"]["id"]
    keep=await drop("RESTORE_SIBLING")
    gone=await drop("RESTORE_PARENT")
    generate=AsyncMock(return_value="RESTORE_CHILD")
    page.plugin.context.get_using_provider=lambda:SimpleNamespace(text_chat=generate)
    req={"note_id":gone,"client_request_id":"one"}
    status,child=await call_real_page(page.page_desk_cat_reply,body=req)
    assert status==201
    await soul.close()
    recovered=tmp_path/"restored"
    shutil.copytree(active,recovered)
    prior=json.loads((recovered/"desk/desk_hub.json").read_text(encoding="utf8"))
    assert "RESTORE_PARENT" in str(prior) and "RESTORE_CHILD" in str(prior)
    page,soul=make_real_page_api(active,monkeypatch)
    try:
        assert (await call_real_page(page.page_desk_item_action,body={"id":gone,"action":"dismiss"}))[0]==200
        journal=page._hub_paths()[2].load_readonly()["revoked_ids"]
        assert {x["id"] for x in journal}=={gone}
    finally:
        await soul.close()
    restored,store=make_real_page_api(recovered,monkeypatch)
    restored.plugin.context.get_using_provider=lambda:SimpleNamespace(text_chat=generate)
    try:
        for withdrawal in journal:
            assert (await call_real_page(restored.page_desk_item_action,body={"id":withdrawal["id"],"action":"dismiss"}))[0]==200
        for key in [gone,child["item"]["id"]]:
            code,body=await call_real_page(restored.page_experience_detail,query={"item_id":key})
            assert code==403
            assert "RESTORE_PARENT" not in str(body) and "RESTORE_CHILD" not in str(body)
        code,reply=await call_real_page(restored.page_desk_cat_reply,body=req)
        assert code==409 and "RESTORE_CHILD" not in str(reply) and generate.await_count==1
        _,listing=await call_real_page(restored.page_desk_state)
        assert keep in str(listing) and "RESTORE_SIBLING" in str(listing)
        assert "RESTORE_PARENT" not in str(listing) and "RESTORE_CHILD" not in str(listing)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_close_with_pending_burst_and_reopen_keeps_independent_same_text(tmp_path):
    dbpath=str(tmp_path/"journal.db")
    async def start():
        db=SQLiteDatabase(dbpath)
        await db.initialize()
        from astrbot.core.companion_hooks import CompanionHooks
        r=RecoveryRuntime(db,maxsize=12)
        r.context.get_config=lambda *_args,**_opts:{}
        r.context.companion_configuration={}
        r.context.companion_hooks=r.hooks=CompanionHooks(r.context)
        r.journal=r.hooks.input_journal
        r.dispatch=r.hooks.input_dispatch
        await r.dispatch.start()
        return db,r
    async def close(db,r):
        await r.hooks.close()
        await db.engine.dispose()
    db,r=await start()
    try:
        for mid,body in [("301","累死了"),("302","结果特别好笑"),("303","等下给你看")]:
            await r.accept(mid,text=body)
    finally:
        await close(db,r)
    db,r=await start()
    try:
        await r.accept("304",text="等下给你看")
        await r.dispatch._dispatch(r.platform,"999")
        actual=[]
        while not r.queue.empty():
            item=r.queue.get_nowait()
            actual.append((item.message_obj.message_id,item.message_str))
            assert await r.hooks.admit_group(item)
            assert await r.journal.accept(item)
            assert await r.journal.settle_passive_group(item)
            item.get_extra("_host_execution_completion").set_result({"state":"completed"})
        assert actual==[("301","累死了"),("302","结果特别好笑"),("303","等下给你看"),("304","等下给你看")]
    finally:
        await close(db,r)
    db,r=await start()
    try:
        await r.dispatch._dispatch(r.platform,"999")
        assert r.queue.empty()
    finally:
        await close(db,r)
