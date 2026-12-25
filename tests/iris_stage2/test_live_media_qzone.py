"""Real account-scoped Qzone reply patrol with only the outside calls intercepted."""

import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from astrbot.core.companion.actions import HostActions
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.external_qzone.actions import HostQzoneActions
from astrbot.core.external_qzone.publication import HostQzonePublication
from astrbot.core.external_qzone.qzone_protocol import QzoneError, QzoneProtocol
from astrbot.core.provider.entities import ProviderRequest
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
async def test_patrol_reorders_two_confirmed_one_unresolved_and_same_ids_other_account(
    tmp_path, monkeypatch, caplog
):
    """#45/46. Count only the real protocol requests and inspect persisted receipts."""
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = manager.context
    actions = ctx.companion_actions = HostActions(manager)
    ctx.companion_images = None
    ctx.companion_configured_actions = None
    sources.external_source_policies["qzone"] = lambda *_: True
    wire, models = [], []
    post = "800/same"
    readers = {}

    async def feed(event, **kwargs):
        payload = {"state": "available", "primary_source_ids": [post]}
        return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(payload))])

    async def account(event):
        return SimpleNamespace(bot_id=event.get_self_id())

    async def request(self, method, url, owner, *, data):
        wire.append((data["uin"], data["commentId"], data["commentUin"]))
        assert method == "POST" and owner == "800"
        assert data["topicId"] == "800_same__1"
        if data["commentId"] == "21" and data["uin"] == "100":
            raise QzoneError("qzone_http_timeout", uncertain=True)
        return {"data": {}}

    async def reply(event, stage, prompt, instruction, *, evidence):
        selected = json.loads(prompt)["selected_comment"]
        models.append((event.get_self_id(), selected["id"], selected["author_id"]))
        return {
            "state": "acknowledged",
            "content": '{"should_reply":true,"reply":"hi"}',
        }

    monkeypatch.setattr(QzoneProtocol, "_request", request)
    service = SimpleNamespace(
        context=ctx,
        sources=sources,
        _active=True,
        configuration={},
        client=None,
        images=None,
        account=account,
        feeds=SimpleNamespace(list=feed),
        _authorize=AsyncMock(return_value=True),
    )
    owner = HostQzoneActions(service)
    pub = HostQzonePublication(SimpleNamespace(actions=owner, service=service))
    pub._can_generate = AsyncMock(return_value=True)
    pub.authorized = AsyncMock(return_value=True)
    pub.text = reply

    async def scan(bot, mid, order, *, manual=False):
        event = _make_qq_event(
            ctx,
            OWNER_DM.replace('"100"', json.dumps(bot)),
            message_id=mid,
            sender_id=OWNER_ID,
            text="最近有谁留言？",
        )
        event.get_self_id = lambda: bot
        event.message_obj.raw_message["self_id"] = bot
        await seed_real_source(
            db,
            sources,
            event,
            mid,
            sender_id=OWNER_ID,
            text=event.message_str,
            occurred_at=time.time(),
        )
        await hooks.prepare(event, ProviderRequest())
        readers[bot] = event
        rows = [
            {
                "id": index,
                "author_id": "4" + index,
                "parent_id": None,
                "text": "@{uin:" + bot + "} hi",
                "visibility": "public",
            }
            for index in order
        ]
        await sources.observe_external_source(
            event,
            "qzone",
            post,
            {
                "sender_id": "800",
                "text": "same post",
                "origin": {"post_id": "same", "comments": rows},
            },
        )
        return await pub.run_replies(event, manual=manual)

    try:
        first, confirmed = await scan("100", "501", ["21"], manual=True)
        assert first.state == "unknown" and confirmed == 0
        assert wire == [("100", "21", "421")]
        with caplog.at_level(logging.WARNING):
            run, confirmed = await scan("100", "502", ["22", "21", "23"])
        assert confirmed == 2 and run.state == "completed"
        assert run.receipt["status"] == "partial_success"
        assert run.receipt["confirmed"] == 2
        assert run.receipt["skipped_unresolved"] == 1
        assert run.receipt["unknown"] == 0
        assert "status=partial_success" in caplog.text
        assert "confirmed=2" in caplog.text and "skipped_unresolved=1" in caplog.text
        again, count = await scan("100", "503", ["23", "22", "21"], manual=True)
        assert again.state == "unknown" and count == 0
        assert (
            wire
            == models
            == [
                ("100", "21", "421"),
                ("100", "22", "422"),
                ("100", "23", "423"),
            ]
        )
        other, count = await scan("101", "504", ["23", "21"])
        assert other.state == "completed" and count == 2
        assert len(wire) == 5
        assert wire[-2:] == [("101", "23", "423"), ("101", "21", "421")]
        assert wire == models
        # Query through a new database session after the second account ran.
        from astrbot.core.external_qzone.patrol import read_patrol_receipts

        async with db.get_db() as session:
            a = await read_patrol_receipts(session, manager.domain(readers["100"]))
            b = await read_patrol_receipts(session, manager.domain(readers["101"]))
        assert len(a) == 2 and len(b) == 1
        assert next(item for item in a if not item["manual"]) == run.receipt
        assert (
            next(item for item in a if item["manual"])["status"] == "sticky_unresolved"
        )
        assert b[0]["status"] == "confirmed" and b[0]["confirmed"] == 2
        assert all("same" not in str(r) and "author_id" not in str(r) for r in [*a, *b])
        async with db.get_db() as session:
            effects = (
                await session.scalars(
                    select(ExternalActionJob).where(
                        ExternalActionJob.namespace == "qzone"
                    )
                )
            ).all()
            actual = {
                (
                    json.loads(job.account)[2],
                    json.loads(job.request)["comment_id"],
                ): job.state
                for job in effects
            }
            assert len(effects) == 5
            assert actual == {
                (bot, comment): "unknown"
                if (bot, comment) == ("100", "21")
                else "acknowledged"
                for bot, comment, _ in wire
            }

        # Reopen through the real configured-action review grant and page handler.
        from astrbot.core.companion.configured_actions import ConfiguredActions
        from astrbot.core.conversation_mgr import ConversationManager
        from astrbot.core.external_qzone.service import HostQzoneService
        from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
        from tests.iris_stage2.test_detail_contract import call_real_page
        from tests.iris_stage2.test_qq_turn import PERSONA

        async def identity(action, **kwargs):
            assert action == "get_login_info"
            return {"user_id": int(next(iter(bot._wsr_api_clients)))}

        bot = SimpleNamespace(_wsr_api_clients={"100": object()}, call_action=identity)
        platform = SimpleNamespace(
            meta=lambda: SimpleNamespace(name="aiocqhttp", id="default"), bot=bot
        )
        ctx.platform_manager = SimpleNamespace(platform_insts=[platform])
        ctx.get_platform_inst = lambda key: platform if key == "default" else None
        ctx.persona_manager = SimpleNamespace(
            resolve_selected_persona=AsyncMock(
                return_value=(PERSONA, None, False, False)
            )
        )
        ctx.conversation_manager = ConversationManager(db)
        ctx.companion_configuration["qzone"] = {"admin_uins": [OWNER_ID]}
        ctx.companion_configured_actions = ConfiguredActions(ctx)
        ctx.companion_images = SimpleNamespace(sources=sources, _closed=False)
        ctx.companion_visual = SimpleNamespace(
            context=ctx, images=ctx.companion_images, _closed=False
        )
        sources.external_source_policies.pop("qzone")
        qzone = HostQzoneService(ctx)
        await qzone.initialize()
        automation = qzone.automation = SimpleNamespace(
            _active=True,
            _closed=False,
            is_current=lambda _: False,
            service=qzone,
            actions=HostQzoneActions(qzone),
        )
        automation.publication = HostQzonePublication(automation)
        drafts = automation.publication.drafts
        drafts.initialize()
        try:
            plugin = SimpleNamespace(context=ctx, qzone_automation=automation)
            page = plugin.page_api = CompanionPageApi(plugin)
            assert (await call_real_page(page.qzone_drafts, username=None))[0] == 401
            status, view = await call_real_page(page.qzone_drafts)
            assert status == 200 and view["patrol_receipts"] == a
            from sqlalchemy import event as db_event
            from sqlalchemy.exc import OperationalError

            # Account binding is outside the offline test boundary.
            qzone.account = AsyncMock(side_effect=QzoneError("qzone_login_unavailable"))
            automation.cron = SimpleNamespace(db=db)
            automation.parent_id = "test-disabled"
            automation.parents = {"reply": "test-disabled-reply"}
            owner_status = await qzone.status(readers["100"])
            assert owner_status["state"] == "available"
            assert owner_status["patrol_receipts"] == a
            assert owner_status["account"]["remote_login"] == "not_verified"

            def unavailable(connection, cursor, statement, *args):
                if "qzone_patrol_receipts" in statement:
                    raise OperationalError("lookup", {}, Exception("offline"))

            db_event.listen(db.engine.sync_engine, "before_cursor_execute", unavailable)
            try:
                assert (await qzone.status(readers["100"]))["patrol_receipts"] is None
                code, partial = await call_real_page(page.qzone_drafts)
                assert code == 200 and partial["patrol_receipts"] is None
                assert partial["drafts"] == view["drafts"]
            finally:
                db_event.remove(
                    db.engine.sync_engine, "before_cursor_execute", unavailable
                )

            async def revoke_admin(event):
                ctx.companion_configuration["qzone"]["admin_uins"] = []
                raise QzoneError("qzone_login_unavailable")

            qzone.account = revoke_admin
            assert (await qzone.status(readers["100"])) == {
                "state": "permission_denied"
            }
            ctx.companion_configuration["qzone"]["admin_uins"] = [OWNER_ID]
            bot._wsr_api_clients = {"101": object()}
            status, other_view = await call_real_page(page.qzone_drafts)
            assert status == 200 and other_view["patrol_receipts"] == b
            assert other_view["review_scope"] != view["review_scope"]
            status, result = await call_real_page(
                page.qzone_draft_control,
                body={
                    "operation": "edit",
                    "draft_id": "0" * 64,
                    "expected_revision": 1,
                    "content": "not submitted",
                    "review_scope": view["review_scope"],
                },
            )
            assert status == 409 and result["state"] == "account_changed"
            assert len(wire) == 5
        finally:
            drafts.close()
            await qzone.close()
            await ctx.companion_configured_actions.close()
    finally:
        await actions.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_patrol_pagination_deleted_posts_and_identical_text_across_two_accounts(
    tmp_path, monkeypatch, caplog
):
    """#45/46. Multi-scope feed pagination, deleted/unavailable posts, and identical comment text across two accounts."""
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = manager.context
    actions = ctx.companion_actions = HostActions(manager)
    ctx.companion_images = None
    ctx.companion_configured_actions = None
    sources.external_source_policies["qzone"] = lambda *_: True
    wire, models, feed_calls = [], [], []

    async def feed(event, *, scope="auto", limit=5, prepare_media=False, **kwargs):
        bot = event.get_self_id()
        feed_calls.append((bot, scope, limit))
        if scope == "self":
            payload = {
                "state": "partial",
                "primary_source_ids": [f"{bot}/p1", f"{bot}/deleted", "800/shared"],
                "unavailable_items": [
                    {"state": "detail_unavailable", "reason": "qzone_empty_detail"},
                    {"state": "detail_unavailable", "reason": "http_404"},
                ],
            }
        else:
            # "800/shared" overlaps with "self" scope and must be scanned only once.
            payload = {
                "state": "available",
                "primary_source_ids": ["800/shared", "800/p2"],
                "unavailable_items": [],
            }
        return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(payload))])

    async def account(event):
        return SimpleNamespace(bot_id=event.get_self_id())

    async def request(self, method, url, owner, *, data):
        wire.append((data["uin"], owner, data["topicId"], data["commentId"]))
        assert method == "POST"
        return {"data": {}}

    async def reply(event, stage, prompt, instruction, *, evidence):
        selected = json.loads(prompt)["selected_comment"]
        models.append(
            (event.get_self_id(), evidence["source_id"], selected["id"], selected["text"])
        )
        return {
            "state": "acknowledged",
            "content": '{"should_reply":true,"reply":"收到啦"}',
        }

    monkeypatch.setattr(QzoneProtocol, "_request", request)
    service = SimpleNamespace(
        context=ctx,
        sources=sources,
        _active=True,
        configuration={},
        client=None,
        images=None,
        account=account,
        feeds=SimpleNamespace(list=feed),
        _authorize=AsyncMock(return_value=True),
    )
    owner = HostQzoneActions(service)
    pub = HostQzonePublication(SimpleNamespace(actions=owner, service=service))
    pub._can_generate = AsyncMock(return_value=True)
    pub.authorized = AsyncMock(return_value=True)
    pub.text = reply

    identical_shared_text = "@{uin:100} @{uin:101} 晚安呀"
    identical_own_text = "画得真好看！"

    async def run_for_account(bot, mid):
        event = _make_qq_event(
            ctx,
            OWNER_DM.replace('"100"', json.dumps(bot)),
            message_id=mid,
            sender_id=OWNER_ID,
            text="巡检空间评论",
        )
        event.get_self_id = lambda: bot
        event.message_obj.raw_message["self_id"] = bot
        await seed_real_source(
            db,
            sources,
            event,
            mid,
            sender_id=OWNER_ID,
            text=event.message_str,
            occurred_at=time.time(),
        )
        await hooks.prepare(event, ProviderRequest())

        # Own post p1: identical comment text across bot 100 and bot 101.
        await sources.observe_external_source(
            event,
            "qzone",
            f"{bot}/p1",
            {
                "sender_id": bot,
                "text": "今天的画",
                "origin": {
                    "post_id": "p1",
                    "comments": [
                        {
                            "id": "c1",
                            "author_id": "501",
                            "parent_id": None,
                            "text": identical_own_text,
                            "visibility": "public",
                        }
                    ],
                },
            },
        )
        # Deleted post: never observed (or unavailable) so read_external_source fails cleanly.
        # Shared post appearing in BOTH self and active pages (must be deduped).
        await sources.observe_external_source(
            event,
            "qzone",
            "800/shared",
            {
                "sender_id": "800",
                "text": "合影",
                "origin": {
                    "post_id": "shared",
                    "comments": [
                        {
                            "id": "c2",
                            "author_id": "502",
                            "parent_id": None,
                            "text": identical_shared_text,
                            "visibility": "public",
                        }
                    ],
                },
            },
        )
        # Second-scope post p2: identical comment text to shared post, distinct post_id.
        await sources.observe_external_source(
            event,
            "qzone",
            "800/p2",
            {
                "sender_id": "800",
                "text": "夜色",
                "origin": {
                    "post_id": "p2",
                    "comments": [
                        {
                            "id": "c3",
                            "author_id": "503",
                            "parent_id": None,
                            "text": identical_shared_text,
                            "visibility": "public",
                        }
                    ],
                },
            },
        )
        return await pub.run_replies(event, manual=True)

    try:
        with caplog.at_level(logging.WARNING):
            out_100, confirmed_100 = await run_for_account("100", "601")
        assert out_100.state == "completed" and confirmed_100 == 3
        assert out_100.receipt["status"] == "partial_read"
        assert out_100.receipt["unreadable"] == 2
        assert out_100.receipt["confirmed"] == len(wire) == 3
        assert out_100.receipt["failed"] == 0
        assert "skipped unreadable post detail" in caplog.text
        assert "skipped unavailable feed source" in caplog.text
        assert ("100", "self", 5) in feed_calls and ("100", "active", 10) in feed_calls

        # Re-scanning bot 100 replays 0 wire requests (all 3 already acknowledged).
        out_100_again, confirmed_100_again = await run_for_account("100", "602")
        assert out_100_again.state == "completed" and confirmed_100_again == 0
        assert len(wire) == 3

        # Account 101 sees the exact same comment texts on p1, 800/shared, and 800/p2,
        # and executes its own 3 independent replies without colliding with account 100.
        out_101, confirmed_101 = await run_for_account("101", "603")
        assert out_101.state == "completed" and confirmed_101 == 3
        assert len(wire) == 6
        assert wire == [
            ("100", "100", "100_p1__1", "c1"),
            ("100", "800", "800_shared__1", "c2"),
            ("100", "800", "800_p2__1", "c3"),
            ("101", "101", "101_p1__1", "c1"),
            ("101", "800", "800_shared__1", "c2"),
            ("101", "800", "800_p2__1", "c3"),
        ]
        assert len(models) == 6

        async with db.get_db() as session:
            effects = (
                await session.scalars(
                    select(ExternalActionJob).where(
                        ExternalActionJob.namespace == "qzone"
                    )
                )
            ).all()
            assert len(effects) == 6
            assert all(job.state == "acknowledged" for job in effects)
            accounts_seen = {json.loads(job.account)[2] for job in effects}
            assert accounts_seen == {"100", "101"}
    finally:
        await actions.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
