"""Original manual reply uses the actual post, selected comment and reply model."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest

pytest.importorskip(
    "tests.test_companion_plugin_adapter",
    reason="External upstream test harness module not bundled in core snapshot",
)
from tests.test_companion_plugin_adapter import (
    isolated_registration as isolated_registration,
)
from tests.test_host_qzone_automation import scheduled_host
from tests.test_host_qzone_drafts import draft_host
from tests.test_host_qzone_review_commands import original_review_command
from tests.test_source_authority import event_factory as event_factory
from tests.test_source_authority import sources as sources


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol,uncertain", [("openai", False), ("anthropic", True)])
async def test_native_review_reply_uses_actual_comment_and_never_replays_unknown(
    sources, event_factory, isolated_registration, monkeypatch, protocol, uncertain
):
    effects = []

    async def remote(request):
        if (
            request.url.path.endswith("emotion_cgi_re_feeds")
            and request.method == "POST"
        ):
            effects.append((request.url.host, parse_qs(request.content.decode())))
            if uncertain:
                raise httpx.ReadTimeout("Reply effect outcome unknown", request=request)
            return httpx.Response(200, json={"code": 0})
        if request.method == "GET" and "actual-reviewed-post" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "uin": 999,
                        "tid": "actual-reviewed-post",
                        "content": "Original published body",
                        "created_time": 123,
                        "commentlist": [
                            {"commentid": "own", "uin": 999, "content": "Own comment"},
                            {
                                "commentid": "first",
                                "uin": 411,
                                "content": "First real comment",
                            },
                            {
                                "commentid": "second",
                                "uin": 412,
                                "content": "Second selected comment",
                            },
                        ],
                    },
                },
            )
        return None

    async with draft_host(
        sources,
        event_factory,
        protocol=protocol,
        replies=["完整的评论回复。"],
        remote_hook=remote,
    ) as host:
        host.context.companion_configuration["qzone"]["llm"]["reply_provider_id"] = (
            "shared"
        )
        await original_review_command(
            host, sources, event_factory, monkeypatch, "/过稿 1", identity="408"
        )
        event = await original_review_command(
            host, sources, event_factory, monkeypatch, "/回评 1 2", identity="409"
        )
        assert len(host.calls) == len(effects) == 1
        assert len(host.draft_posts) == 1
        assert event.bot.send_group_msg.await_count == 1
        assert "Second selected comment" in str(host.calls[0])
        assert "First real comment" not in str(host.calls[0])
        domain, request = effects[0]
        assert domain == "h5.qzone.qq.com"
        assert request["commentId"] == ["second"] and request["commentUin"] == ["412"]
        assert request["content"] == ["完整的评论回复。"]
        if uncertain:
            await original_review_command(
                host,
                sources,
                event_factory,
                monkeypatch,
                "/回复评论 1 2",
                identity="410",
            )
            assert len(host.calls) == len(effects) == 1


@pytest.mark.asyncio
async def test_optional_current_life_provider_supplies_planned_context_to_original_cron(
    sources, event_factory, isolated_registration, monkeypatch
):
    async with scheduled_host(
        sources,
        event_factory,
        replies=["来自实际计划的空间配文。"],
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
    ) as host:
        settings = host.context.companion_configuration["qzone"]
        settings["llm"]["post_provider_id"] = "shared"
        settings["life_publish"] = {
            "enabled": True,
            "mode": "draft",
            "failure_policy": "text_only",
            "use_life_context": True,
            "use_llm_image_prompt": False,
            "use_omnidraw_selfie": False,
            "auto_caption": True,
            "caption_prompt": "实际输入 {life_context}",
        }
        provider = AsyncMock(
            return_value={
                "outfit": "configured outfit",
                "schedule": "scheduled afternoon task",
                "timeline": [{"time": "13:00", "content": "planned workshop"}],
            }
        )
        star = SimpleNamespace(
            activated=True, star_cls=SimpleNamespace(get_life_context=provider)
        )
        monkeypatch.setattr(
            host.context,
            "get_registered_star",
            lambda name: star if name == "astrbot_plugin_life_scheduler" else None,
        )
        await host.owner.reconcile()
        job = next(
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.publish"
        )
        await host.context.cron_manager.run_job_now(job.job_id)
        assert (
            await host.context.cron_manager.db.get_cron_job(job.job_id)
        ).status == "completed"
        provider.assert_awaited_once_with()
        assert len(host.calls) == 1
        for value in (
            "configured outfit",
            "scheduled afternoon task",
            "planned workshop",
            "不是已发生的经历",
        ):
            assert value in str(host.calls[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_reply", "offset"),
    [
        ("confirmed", 0),
        ("unknown", 0),
        ("failed", 0),
        ("unknown", 60),
        ("detail_unavailable", 0),
        ("detail_unavailable", 60),
    ],
)
async def test_original_cron_and_explicit_scan_only_reply_to_real_directed_comments_once(
    sources, event_factory, isolated_registration, monkeypatch, first_reply, offset
):
    if offset:
        from uuid import UUID

        from astrbot.core.cron import manager as cron_module
        from astrbot.core.external_qzone.automation import HostQzoneAutomation

        # This occurrence ID schedules the delayed job 60 seconds in the future.
        monkeypatch.setattr(cron_module, "uuid4", lambda: UUID(int=1))

    effects = []

    async def remote(request):
        path = request.url.path
        if path.endswith("getActiveFeeds"):
            posts = [{"uin": 300, "fid": "active-reply", "appid": 311}]
            if first_reply == "detail_unavailable":
                posts.insert(0, {"uin": 301, "fid": "unreadable", "appid": 311})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "feedpage": {
                            "vFeeds": posts,
                            "hasmore": 0,
                        }
                    },
                },
            )
        if path.endswith("get_feeds"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "feedpage": {
                            "vFeeds": [{"uin": 999, "fid": "own-reply", "appid": 311}],
                            "hasmore": 0,
                        }
                    },
                },
            )
        if request.method == "GET" and request.url.params.get("tid") == "unreadable":
            return httpx.Response(503, json={"code": -1})
        if path.endswith("emotion_cgi_msgdetail_v6"):
            fid = request.url.params["tid"]
            author = request.url.params["uin"]
            comments = {
                "own-reply": [
                    {
                        "commentid": "own-other",
                        "uin": 401,
                        "content": "Incoming own comment",
                    },
                    {
                        "commentid": "own-answered",
                        "uin": 402,
                        "content": "Already answered",
                        "replylist": [
                            {
                                "replyid": "prior",
                                "uin": 999,
                                "content": "Existing bot reply",
                            }
                        ],
                    },
                ],
                "active-reply": [
                    {
                        "commentid": "neutral",
                        "uin": 403,
                        "content": "Unrelated comment about 999",
                    },
                    {
                        "commentid": "bot-root",
                        "uin": 999,
                        "content": "Original bot root",
                        "replylist": [
                            {
                                "replyid": "nested",
                                "uin": 404,
                                "nickname": "Actual name",
                                "content": "Reply to the bot's comment",
                            }
                        ],
                    },
                ],
            }
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "uin": author,
                        "tid": fid,
                        "created_time": 123,
                        "content": "Full original post",
                        "commentlist": comments[fid],
                    },
                },
            )
        if request.method == "POST" and path.endswith("emotion_cgi_re_feeds"):
            effects.append(parse_qs(request.content.decode()))
            if effects[-1]["commentId"] == ["own-other"]:
                if first_reply == "unknown":
                    raise httpx.ReadTimeout(
                        "One reply acknowledgement was lost", request=request
                    )
                if first_reply == "failed":
                    return httpx.Response(200, json={"code": -1})
            return httpx.Response(200, json={"code": 0})
        return None

    async with scheduled_host(
        sources,
        event_factory,
        replies=[
            '{"should_reply":true,"reply":"Reply for own post"}',
            '{"should_reply":true,"reply":"Reply for a nested comment"}',
        ],
        trigger={"reply_cron": "0 21 * * *", "reply_offset": offset},
        remote_hook=remote,
    ) as host:
        host.context.companion_configuration["qzone"]["llm"]["reply_provider_id"] = (
            "shared"
        )
        await host.owner.reconcile()
        job = next(
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.reply"
        )
        await host.context.cron_manager.run_job_now(job.job_id)
        if offset:
            cron = host.context.cron_manager
            child = next(
                row
                for row in await cron.list_jobs()
                if (row.payload or {}).get("_native_handler") == "qzone.reply.execute"
            )
            assert not effects
            await host.owner.close()
            replacement = HostQzoneAutomation(host.plugin.qzone_actions)
            host.plugin.qzone_automation = replacement
            await replacement.initialize()
            await cron._run_job(child.job_id)
            failed_child = await cron.db.get_cron_job(child.job_id)
            assert failed_child is not None
            assert failed_child.status == "failed"
            assert not failed_child.enabled and failed_child.next_run_time is None
            await cron._run_job(child.job_id)
        current = await host.context.cron_manager.db.get_cron_job(job.job_id)
        assert current.enabled
        if first_reply == "confirmed":
            assert current.status == "completed" and not current.last_error
        elif first_reply == "detail_unavailable":
            assert current.status == "failed"
            assert (
                "confirmed=2, unknown=0, failed=1, skipped_unresolved=0"
                in current.last_error
            )
            assert "detail_unavailable=1" in current.last_error
        else:
            assert current.status == "failed"
            assert (
                f"confirmed=1, unknown={int(first_reply == 'unknown')}, "
                f"failed={int(first_reply == 'failed')}, skipped_unresolved=0"
            ) in current.last_error
        assert len(host.calls) == len(effects) == 2
        assert effects[0]["commentId"] == ["own-other"]
        assert effects[0]["commentUin"] == ["401"]
        assert effects[1]["commentId"] == ["bot-root"]
        assert effects[1]["commentUin"] == ["999"]
        assert effects[1]["content"] == [
            "@{uin:404,nick:Actual name,who:1,auto:1}Reply for a nested comment"
        ]
        if first_reply in {"confirmed", "unknown"}:
            await original_review_command(
                host, sources, event_factory, monkeypatch, "/查评", identity="411"
            )
            assert len(host.calls) == len(effects) == 2

        if first_reply == "unknown" and not offset:
            await host.context.cron_manager.run_job_now(job.job_id)
            current = await host.context.cron_manager.db.get_cron_job(job.job_id)
            assert current.status == "failed" and current.enabled
            assert (
                "confirmed=0, unknown=0, failed=0, skipped_unresolved=1"
                in current.last_error
            )
            assert len(host.calls) == len(effects) == 2


@pytest.mark.asyncio
async def test_reply_patrol_skips_empty_h5_detail_without_failing_cron(
    sources, event_factory, isolated_registration, monkeypatch
):
    async def remote(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "getActiveFeeds":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "vFeeds": [{"uin": 301, "fid": "empty-card", "appid": 311}],
                        "hasmore": 0,
                    },
                },
            )
        if endpoint == "get_feeds":
            return httpx.Response(200, json={"code": 0, "data": {"msglist": [], "hasmore": 0}})
        if endpoint == "emotion_cgi_msgdetail_v6":
            return httpx.Response(500)
        if endpoint == "shuoshuo":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "cell_id": {"cellid": "empty-card"},
                        "cell_comm": {
                            "appid": 311,
                            "time": 1236,
                            "ugckey": "301_311_empty-card_",
                        },
                    },
                },
            )
        return httpx.Response(200, json={"code": 0})

    async with scheduled_host(
        sources,
        event_factory,
        replies=[],
        trigger={"reply_cron": "*/30 8-23 * * *", "reply_offset": 0},
        remote_hook=remote,
    ) as host:
        host.context.companion_configuration["qzone"]["llm"]["reply_provider_id"] = (
            "shared"
        )
        await host.owner.reconcile()
        job = next(
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.reply"
        )
        await host.context.cron_manager.run_job_now(job.job_id)
        current = await host.context.cron_manager.db.get_cron_job(job.job_id)
        assert current.enabled
        assert current.status == "completed"
        assert not current.last_error
