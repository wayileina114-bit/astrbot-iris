"""Original feed tools retain unconsumed entries and scope their continuations."""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import update

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.db.po import ExternalSourceHead
from astrbot.core.message.components import At
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceObservation
from astrbot.core.star.context import Context
pytest.importorskip(
    "tests.host_sdk",
    reason="External upstream test harness module not bundled in core snapshot",
)
from tests.host_sdk import make_sdk_provider, sdk_httpx
from tests.test_companion_memory_sdk import response_body
from tests.test_companion_plugin_adapter import adapter_type
from tests.test_companion_plugin_adapter import (
    isolated_registration as isolated_registration,
)
from tests.test_host_qzone_action_selection import native_host
from tests.test_host_qzone_service import picture
from tests.test_source_authority import event_factory as event_factory
from tests.test_source_authority import sources as sources


async def feed_host(
    sources, event_factory, *, pause=None, pictures=False, image_pause=None
):
    calls = {"feed": [], "detail": []}

    async def remote(request):
        if request.url.host == "images.invalid" and image_pause is not None:
            entered, release = image_pause
            entered.set()
            await release.wait()
        if request.url.path.endswith("getActiveFeeds"):
            calls["feed"].append(request)
            if pause is not None:
                entered, release = pause
                entered.set()
                await release.wait()
            cursor = request.url.params["attach_info"]
            assert cursor in {"", "private-upstream-continuation"}
            rows = (
                [
                    {"uin": 300 + number, "fid": f"actual-{number}", "appid": 311}
                    for number in range(5)
                ]
                if not cursor
                else []
            )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "feedpage": {
                            "vFeeds": rows,
                            "attachinfo": "private-upstream-continuation"
                            if not cursor
                            else "",
                            "hasmore": 1 if not cursor else 0,
                        }
                    },
                },
            )
        if request.url.path.endswith("emotion_cgi_msgdetail_v6"):
            calls["detail"].append(request)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "uin": int(request.url.params["uin"]),
                        "tid": request.url.params["tid"],
                        "name": "Same name",
                        "content": "Complete original for " + request.url.params["tid"],
                        "pic": [
                            {
                                "url3": "https://images.invalid/"
                                + request.url.params["tid"]
                                + ".png"
                            }
                        ]
                        if pictures
                        else [],
                        "commentlist": [
                            {
                                "uin": 600,
                                "id": "actual-comment",
                                "content": "Complete visible original comment.",
                            }
                        ],
                    },
                },
            )

    plugin, context, event, _requests = await native_host(
        sources, event_factory, remote
    )
    await plugin.services.images.client.aclose()
    plugin.services.images.client = httpx.AsyncClient(
        transport=plugin.qzone.client._transport
    )
    await plugin.services.hooks.prepare_action(event)
    return plugin, context, event, calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    ["recovered", "retry_recovered", "wrong_post", "still_failed", "login", "revoked"],
)
async def test_detail_500_uses_h5_once_with_the_same_current_source(
    sources, event_factory, outcome, caplog
):
    reads = []

    async def remote(request):
        assert request.method == "GET"
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "getActiveFeeds":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "vFeeds": [{"uin": 300, "fid": "target", "appid": 311}],
                        "hasmore": 0,
                    },
                },
            )
        reads.append(request)
        if endpoint == "emotion_cgi_msgdetail_v6":
            if outcome == "login":
                return httpx.Response(
                    302, headers={"location": "https://login.invalid"}
                )
            if outcome == "revoked":
                await sources[0].record(
                    SourceObservation(
                        sources[0]._scope(event),
                        str(event.message_obj.message_id),
                        "revoke",
                    )
                )
            return httpx.Response(500, headers={"content-type": "text/html"})
        assert endpoint == "shuoshuo"
        assert request.url.host == "h5.qzone.qq.com"
        assert request.url.params["cellid"] == "target"
        assert request.url.params["uin"] == "300"
        assert request.url.params["appid"] == "311"
        if outcome == "still_failed" or (
            outcome == "retry_recovered" and len(reads) == 2
        ):
            return httpx.Response(500)
        actual_id = "different" if outcome == "wrong_post" else "target"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "cell_id": {"cellid": actual_id},
                    "cell_comm": {
                        "appid": 311,
                        "time": 1234,
                        "ugckey": f"300_311_{actual_id}_",
                    },
                    "cell_summary": {"summary": "Original details.\nSecond line."},
                    "cell_pic": {
                        "photoList": [{"originUrl": "https://images.invalid/full.png"}]
                    },
                    "comment": {
                        "comments": [
                            {
                                "uin": 400,
                                "commentId": "existing",
                                "commentContent": "Visible reply",
                            }
                        ]
                    },
                },
            },
        )

    plugin, context, event, _calls = await native_host(sources, event_factory, remote)
    try:
        await plugin.services.hooks.prepare_action(event)
        result = await plugin.qzone.feeds.list(
            event, scope="active", limit=1, prepare_media=False
        )
        body = json.loads(result.content[0].text)
        source = await context.sources.read_external_source(
            event, "qzone", "300/target"
        )
        if outcome in {"recovered", "retry_recovered"}:
            assert body["state"] == "available"
            assert body["primary_source_ids"] == ["300/target"]
            post = source["payload"]
            assert post["content_completeness"] == "detail"
            assert post["text"] == "Original details.\nSecond line."
            assert post["occurred_at"] == 1234
            assert post["assets"][0]["uri"] == "https://images.invalid/full.png"
            comments = post["origin"]["comments"]
            assert [(item["id"], item["text"]) for item in comments] == [
                ("existing", "Visible reply")
            ]
        else:
            assert not body.get("primary_source_ids")
            assert source["state"] != "available"
        expected_reads = 1 if outcome in {"login", "revoked"} else 2
        if outcome in {"still_failed", "retry_recovered"}:
            expected_reads += 1
        assert len(reads) == expected_reads
        warnings = [
            record
            for record in caplog.records
            if record.levelname == "WARNING" and record.module == "qzone_protocol"
        ]
        assert len(warnings) == int(outcome in {"still_failed", "wrong_post", "login"})
        if outcome == "still_failed":
            assert "500" in warnings[0].getMessage()
        assert all(
            request.headers["referer"] == "https://user.qzone.qq.com/300/mood/target"
            for request in reads
        )
        context.llm_generate.assert_not_awaited()
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_detail_h5_malformed_photo_list_keeps_text_evidence(
    sources, event_factory
):
    async def remote(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "getActiveFeeds":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "vFeeds": [{"uin": 300, "fid": "target", "appid": 311}],
                        "hasmore": 0,
                    },
                },
            )
        if endpoint == "emotion_cgi_msgdetail_v6":
            return httpx.Response(500)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "cell_id": {"cellid": "target"},
                    "cell_comm": {
                        "appid": 311,
                        "time": 1234,
                        "ugckey": "300_311_target_",
                    },
                    "cell_summary": {"summary": "Text survives bad photo data."},
                    "cell_pic": {"photoList": [{"broken": True}, None]},
                },
            },
        )

    plugin, context, event, _ = await native_host(sources, event_factory, remote)
    try:
        await plugin.services.hooks.prepare_action(event)
        result = await plugin.qzone.feeds.list(
            event, scope="active", limit=1, prepare_media=False
        )
        body = json.loads(result.content[0].text)
        assert body["state"] == "available"
        assert body["posts"][0]["text"] == "Text survives bad photo data."
        assert body["posts"][0]["image_count"] == 0
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_original_tool_continuation_reads_all_five_entries_in_two_two_one_without_skipping(
    sources, event_factory
):
    plugin, context, event, calls = await feed_host(sources, event_factory)
    try:
        tool = context.get_llm_tool_manager().get_func("qzone_list_feed")
        cursor, ordered = "", []
        for size in (2, 2, 1):
            result = await tool.handler(
                event, limit=size, cursor=cursor, scope="active"
            )
            body = json.loads(result.content[0].text)
            assert body["state"] == "available"
            assert len(body["primary_source_ids"]) == size
            assert "private-upstream-continuation" not in json.dumps(body)
            assert all(
                "Complete original for" in post["text"] for post in body["posts"]
            )
            ordered.extend(body["primary_source_ids"])
            cursor = body["pagination"]["cursor"]
            assert cursor and len(calls["feed"]) == 1
        assert ordered == [f"{300 + number}/actual-{number}" for number in range(5)]
        assert len(calls["detail"]) == 5
        result = await tool.handler(event, limit=2, cursor=cursor)
        body = json.loads(result.content[0].text)
        assert body["state"] == "empty" and body["pagination"]["has_more"] is False
        assert body["pagination"]["cursor"] is None and len(calls["feed"]) == 2
        context.llm_generate.assert_not_awaited()
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_missing_continuation_declaration_stays_unknown_instead_of_complete(
    sources, event_factory
):
    async def remote(request):
        if request.url.path.endswith("getActiveFeeds"):
            return httpx.Response(200, json={"code": 0, "data": {"vFeeds": []}})

    plugin, _context, event, _calls = await native_host(sources, event_factory, remote)
    try:
        await plugin.services.hooks.prepare_action(event)
        result = await plugin.list_qzone_posts(event, scope="active", limit=2)
        pagination = json.loads(result.content[0].text)["pagination"]
        assert pagination["has_more"] is None and pagination["state"] == "unknown"
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_cursor_revoked_during_picture_preparation_prevents_late_feed_output(
    sources, event_factory
):
    entered, release = asyncio.Event(), asyncio.Event()
    release.set()
    plugin, context, event, _calls = await feed_host(
        sources, event_factory, pictures=True, image_pause=(entered, release)
    )
    task = None
    try:
        first = await plugin.list_qzone_posts(event, scope="active", limit=1)
        cursor = json.loads(first.content[0].text)["pagination"]["cursor"]
        entered.clear()
        release.clear()
        task = asyncio.create_task(
            plugin.list_qzone_posts(event, cursor=cursor, limit=1)
        )
        await asyncio.wait_for(entered.wait(), 3)
        async with sources[1].get_db() as session, session.begin():
            await session.execute(
                update(ExternalSourceHead)
                .where(
                    ExternalSourceHead.scope == context.sources._scope(event),
                    ExternalSourceHead.namespace == "qzone_feed",
                    ExternalSourceHead.source_id == cursor,
                )
                .values(allowed=False)
            )
        release.set()
        result = await task
        assert json.loads(result.content[0].text)["state"] == "permission_denied"
        assert not any(part.type == "image" for part in result.content)
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await plugin.terminate()


@pytest.mark.asyncio
async def test_feed_cursor_cannot_cross_a_persona_or_physical_account_window(
    sources, event_factory
):
    plugin, context, event, calls = await feed_host(sources, event_factory)
    try:
        first = await plugin.list_qzone_posts(event, scope="active", limit=2)
        cursor = json.loads(first.content[0].text)["pagination"]["cursor"]
        before = {key: len(value) for key, value in calls.items()}
        for persona, changes in [
            ("other", {}),
            ("cat", {"bot": "888"}),
            ("cat", {"group": "301"}),
        ]:
            other = event_factory(identity="102", **changes)
            other.set_extra("_trace_persona_id", persona)
            await context.sources.record(context.sources.freeze(other))
            await plugin.services.hooks.prepare_action(other)
            result = await plugin.list_qzone_posts(other, cursor=cursor, limit=2)
            assert json.loads(result.content[0].text)["state"] in {
                "unavailable",
                "permission_denied",
            }
        assert {key: len(value) for key, value in calls.items()} == before
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_twenty_feed_readers_share_one_feed_and_detail_request_and_cancel_independently(
    sources, event_factory
):
    entered, release = asyncio.Event(), asyncio.Event()
    plugin, context, event, calls = await feed_host(
        sources, event_factory, pause=(entered, release)
    )
    tasks = []
    try:
        tasks = [
            asyncio.create_task(plugin.list_qzone_posts(event, limit=1, scope="active"))
            for _ in range(20)
        ]
        await asyncio.wait_for(entered.wait(), 3)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        release.set()
        results = await asyncio.gather(*tasks[1:])
        assert all(
            json.loads(result.content[0].text)["state"] == "available"
            for result in results
        )
        assert len(calls["feed"]) == len(calls["detail"]) == 1
        context.llm_generate.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("direct", [True, False])
async def test_friend_feed_full_sources_and_images_reach_the_actual_native_tool_loop(
    sources, event_factory, protocol, direct
):
    plugin, context, event, external = await feed_host(
        sources, event_factory, pictures=True
    )
    calls = {"main": [], "vision": []}

    def respond(request):
        payload = json.loads(request.content)
        vision = payload["model"] == "vision-model"
        target = "vision" if vision else "main"
        calls[target].append(payload)
        index = len(calls[target])
        assert vision or index <= 2
        body = response_body(
            protocol,
            index,
            "qzone_list_feed" if not vision and index == 1 else None,
            {"scope": "active", "limit": 1},
            public="Verified original photo interpretation." if vision else None,
        )
        return sdk_httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=body
        )

    primary = await make_sdk_provider(
        protocol,
        respond,
        identity="main",
        modalities=["text", "image", "tool_use"] if direct else ["text", "tool_use"],
    )
    primary.set_model("main-model")
    vision = await make_sdk_provider(
        protocol, respond, identity="configured-vision", modalities=["text", "image"]
    )
    vision.set_model("vision-model")
    providers = {"main": primary, "configured-vision": vision}
    context.get_using_provider_async = AsyncMock(return_value=primary)
    context.get_provider_by_id = providers.get
    context.provider_manager.get_provider_by_id = AsyncMock(side_effect=providers.get)
    context.llm_generate = Context.llm_generate.__get__(context, Context)
    context._db = sources[1]
    try:
        request = ProviderRequest(
            prompt="Understand the actual friend feed and its pictures.",
            system_prompt="Exact configured persona.",
            func_tool=ToolSet(tools=list(context.get_llm_tool_manager().func_list)),
        )
        await plugin.prepare_reply(event, request)
        runner = ToolLoopAgentRunner()
        await runner.reset(
            provider=primary,
            request=request,
            run_context=ContextWrapper(
                context=SimpleNamespace(event=event, context=context)
            ),
            tool_executor=FunctionToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=True,
        )
        for _step in range(2):
            _frames = [frame async for frame in runner.step()]
        assert runner.done() and len(calls["main"]) == 2
        assert len(calls["vision"]) == (0 if direct else 1)
        wire = json.dumps(calls["main"][1])
        assert "Complete original for actual-0" in wire
        assert "Complete visible original comment." in wire
        assert "300/actual-0" in wire and "private-upstream-continuation" not in wire
        if direct:
            assert base64.b64encode(picture()).decode() in wire
        else:
            assert "Verified original photo interpretation." in wire
        assert len(external["feed"]) == len(external["detail"]) == 1
        assert runner.stats.token_usage.input_other == 40
        assert runner.stats.token_usage.input_cached == 160
        assert runner.stats.token_usage.output == 6
    finally:
        await primary.terminate()
        await vision.terminate()
        await plugin.terminate()


@pytest.mark.asyncio
async def test_unconsumed_feed_entries_survive_original_plugin_reconstruction(
    sources, event_factory
):
    plugin, context, event, calls = await feed_host(sources, event_factory)
    first = await plugin.list_qzone_posts(event, limit=2, scope="active")
    cursor = json.loads(first.content[0].text)["pagination"]["cursor"]
    configuration, transport, root = (
        context.companion_configuration,
        plugin.qzone.client._transport,
        plugin.services.images.root,
    )
    await plugin.terminate()
    replacement = adapter_type()(context, config=configuration)
    await replacement.initialize()
    await replacement.qzone.client.aclose()
    replacement.qzone.client = httpx.AsyncClient(transport=transport)
    replacement.services.images.root = root
    later = event_factory(identity="102")
    later.bot = event.bot
    later.set_extra("_trace_persona_id", "cat")
    await context.sources.record(context.sources.freeze(later))
    try:
        await replacement.services.hooks.prepare_action(later)
        result = await replacement.list_qzone_posts(later, limit=2, cursor=cursor)
        body = json.loads(result.content[0].text)
        assert body["primary_source_ids"] == ["302/actual-2", "303/actual-3"]
        assert len(calls["feed"]) == 1 and len(calls["detail"]) == 4
        assert "private-upstream-continuation" not in json.dumps(body)
    finally:
        await replacement.terminate()


@pytest.mark.asyncio
async def test_original_plugin_close_drains_a_pending_feed_and_releases_both_namespaces(
    sources, event_factory
):
    entered, release = asyncio.Event(), asyncio.Event()
    plugin, context, event, _calls = await feed_host(
        sources, event_factory, pause=(entered, release)
    )
    task = asyncio.create_task(plugin.list_qzone_posts(event, limit=1, scope="active"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await plugin.terminate()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "qzone" not in context.sources.external_source_policies
        assert "qzone_feed" not in context.sources.external_source_policies
        assert plugin.qzone.client.is_closed
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await plugin.terminate()


@pytest.mark.asyncio
async def test_independent_feed_details_overlap_but_keep_the_original_feed_order(
    sources, event_factory
):
    both, release, second_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    details, completed = [], []

    async def remote(request):
        if request.url.path.endswith("getActiveFeeds"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "vFeeds": [
                            {"uin": 300, "fid": "actual-first", "appid": 311},
                            {"uin": 301, "fid": "actual-second", "appid": 311},
                        ],
                        "hasmore": 0,
                    },
                },
            )
        if request.url.path.endswith("emotion_cgi_msgdetail_v6"):
            fid = request.url.params["tid"]
            details.append(fid)
            if len(details) == 2:
                both.set()
            await release.wait()
            if fid == "actual-first" and both.is_set():
                await second_done.wait()
            completed.append(fid)
            if fid == "actual-second":
                second_done.set()
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "uin": int(request.url.params["uin"]),
                        "tid": fid,
                        "content": "Complete source " + fid,
                    },
                },
            )

    plugin, context, event, _calls = await native_host(sources, event_factory, remote)
    task = None
    try:
        await plugin.services.hooks.prepare_action(event)
        task = asyncio.create_task(
            plugin.list_qzone_posts(event, scope="active", limit=2)
        )
        await asyncio.wait_for(both.wait(), 3)
        release.set()
        result = json.loads((await task).content[0].text)
        assert completed == ["actual-second", "actual-first"]
        assert result["primary_source_ids"] == ["300/actual-first", "301/actual-second"]
        assert [post["source_id"] for post in result["posts"]] == result[
            "primary_source_ids"
        ]
        context.llm_generate.assert_not_awaited()
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("mentions", [[], ["400"], ["400", "500"]])
async def test_implicit_feed_target_uses_only_unambiguous_frozen_mentions(
    sources, event_factory, mentions
):
    calls = []

    async def remote(request):
        calls.append(request)
        return httpx.Response(
            200, json={"code": 0, "data": {"vFeeds": [], "hasmore": 0}}
        )

    plugin, context, original, _requests = await native_host(
        sources, event_factory, remote
    )
    event = event_factory(
        identity="102", body="The text mentions account 600 but does not address it."
    )
    event.bot = original.bot
    event.message_obj.message.extend(At(qq=identity) for identity in mentions)
    event.set_extra("_trace_persona_id", "cat")
    await context.sources.record(context.sources.freeze(event))
    event.message_obj.message = [At(qq="700")]
    try:
        await plugin.services.hooks.prepare_action(event)
        result = json.loads(
            (await plugin.list_qzone_posts(event, limit=1)).content[0].text
        )
        if len(mentions) > 1:
            assert result["state"] == "ambiguous_target" and not calls
        else:
            assert len(calls) == 1
            if mentions:
                assert calls[0].url.path == "/get_feeds"
                assert calls[0].url.params["hostuin"] == "400"
            else:
                assert calls[0].url.path.endswith("getActiveFeeds")
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_detail_h5_fallback_supports_video_repost_and_marks_empty_shell(
    sources, event_factory
):
    async def remote(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "getActiveFeeds":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "vFeeds": [
                            {"uin": 300, "fid": "vid-post", "appid": 311},
                            {"uin": 300, "fid": "repost-only", "appid": 311},
                            {"uin": 300, "fid": "empty-shell", "appid": 311},
                        ],
                        "hasmore": 0,
                    },
                },
            )
        if endpoint == "emotion_cgi_msgdetail_v6":
            return httpx.Response(500)
        cid = request.url.params["cellid"]
        if cid == "vid-post":
            data = {
                "cell_id": {"cellid": "vid-post"},
                "cell_comm": {"appid": 311, "time": 1234, "ugckey": "300_311_vid-post_"},
                "cell_video": {"videourl": "https://video.invalid/clip.mp4"},
            }
        elif cid == "repost-only":
            data = {
                "cell_id": {"cellid": "repost-only"},
                "cell_comm": {"appid": 311, "time": 1235, "ugckey": "300_311_repost-only_"},
                "cell_original": {
                    "cell_id": {"cellid": "orig-1"},
                    "cell_comm": {"appid": 311, "time": 1000, "ugckey": "400_311_orig-1_"},
                    "cell_summary": {"summary": "Forwarded original text."},
                },
            }
        else:
            data = {
                "cell_id": {"cellid": "empty-shell"},
                "cell_comm": {"appid": 311, "time": 1236, "ugckey": "300_311_empty-shell_"},
            }
        return httpx.Response(200, json={"code": 0, "data": data})

    plugin, context, event, _ = await native_host(sources, event_factory, remote)
    try:
        await plugin.services.hooks.prepare_action(event)
        result = await plugin.qzone.feeds.list(
            event, scope="active", limit=3, prepare_media=False
        )
        body = json.loads(result.content[0].text)
        assert body["primary_source_ids"] == ["300/vid-post", "300/repost-only"]
        assert body["unavailable_items"] == [
            {"position": 2, "state": "detail_unavailable", "reason": "qzone_empty_detail"}
        ]
        vid_src = await context.sources.read_external_source(event, "qzone", "300/vid-post")
        assert vid_src["payload"]["assets"][0]["kind"] == "video"
        rep_src = await context.sources.read_external_source(event, "qzone", "300/repost-only")
        assert rep_src["payload"]["reposts"][0]["text"] == "Forwarded original text."
    finally:
        await plugin.terminate()
