"""A retained publication schedule needs its own actual original Cron owner."""

import asyncio
import base64
import json
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import select

from astrbot.core.cron.manager import BasicJobOutcome
from astrbot.core.db.po import ExternalActionJob, ProviderStat
from astrbot.core.image_protocol import DrawingRequestInvalid, ImageProtocol
from astrbot.core.source_images import SourceImages
pytest.importorskip(
    "tests.test_host_qzone_participation",
    reason="External upstream test harness module not bundled in core snapshot",
)
from tests import test_host_qzone_participation as participation_module
from tests.host_sdk import make_sdk_provider
from tests.test_companion_plugin_adapter import (
    isolated_registration as isolated_registration,
)
from tests.test_host_drawing_route import configuration as drawing_configuration
from tests.test_host_drawing_route import selector as drawing_selector
from tests.test_host_image_protocol import picture as original_reference
from tests.test_host_qzone_automation import scheduled_host
from tests.test_host_qzone_service import picture
from tests.test_source_authority import event_factory as event_factory
from tests.test_source_authority import sources as sources


@pytest.mark.asyncio
async def test_actual_publish_configuration_creates_original_publish_occurrence(
    sources, event_factory, isolated_registration
):
    async with scheduled_host(
        sources,
        event_factory,
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
    ) as host:
        jobs = await host.context.cron_manager.list_jobs()
        publishing = [
            job
            for job in jobs
            if (job.payload or {}).get("_native_handler") == "qzone.publish"
        ]
        assert len(publishing) == 1, (
            "The retained publication cron has no native consumer"
        )
        assert publishing[0].cron_expression == "0 14 * * *"
        assert publishing[0].enabled
        assert (
            len(
                [
                    job
                    for job in jobs
                    if (job.payload or {}).get("_native_handler") == "qzone.comment"
                ]
            )
            == 1
        )
        assert host.calls == [] and host.effects == []


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
async def test_actual_publication_cron_uses_configured_post_model_and_real_http_receipt(
    sources, event_factory, isolated_registration, protocol
):
    published = []

    async def remote(request):
        if request.method == "POST" and "publish" in request.url.path:
            published.append(parse_qs(request.content.decode()))
            return httpx.Response(200, json={"code": 0, "tid": "actual-published-id"})
        return None

    async with scheduled_host(
        sources,
        event_factory,
        protocol=protocol,
        replies=["Complete original scheduled post."],
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
        remote_hook=remote,
    ) as host:
        settings = host.context.companion_configuration["qzone"]
        settings["llm"].update(
            post_provider_id="shared", post_prompt="EXACT_CONFIGURED_POST_INSTRUCTION"
        )
        settings["life_publish"] = {"enabled": False}
        await host.owner.reconcile()
        jobs = [
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.publish"
        ]
        assert len(jobs) == 1, (
            "Actual publish configuration has no native Cron consumer"
        )
        await host.context.cron_manager.run_job_now(jobs[0].job_id)
        final = await host.context.cron_manager.db.get_cron_job(jobs[0].job_id)
        assert final.status == "completed"
        assert len(host.calls) == 1 and host.calls[0][0] == "shared"
        assert "EXACT_CONFIGURED_POST_INSTRUCTION" in json.dumps(host.calls[0][1])
        assert len(published) == 1
        assert "Complete original scheduled post." in json.dumps(published)
        assert not any("getActiveFeeds" in str(request.url) for request in host.http)
        async with sources[1].get_db() as session:
            effects = (
                (
                    await session.execute(
                        select(ExternalActionJob).where(
                            ExternalActionJob.namespace == "qzone",
                        )
                    )
                )
                .scalars()
                .all()
            )
            stats = (await session.execute(select(ProviderStat))).scalars().all()
        assert len(effects) == 1 and effects[0].state == "acknowledged"
        assert json.loads(effects[0].receipt)["post_id"] == "actual-published-id"
        assert len(stats) == 1
        assert (
            stats[0].token_input_other,
            stats[0].token_input_cached,
            stats[0].token_output,
        ) == (20, 80, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
async def test_same_occurrence_stage_reuses_the_complete_paid_result(
    sources, event_factory, isolated_registration, monkeypatch, protocol
):
    async with scheduled_host(
        sources,
        event_factory,
        protocol=protocol,
        replies=["Retained actual post draft."],
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
    ) as host:
        host.context.companion_configuration["qzone"]["llm"]["post_provider_id"] = (
            "shared"
        )
        await host.owner.reconcile()
        results = []

        async def consumer(event, _settings):
            for _ in range(2):
                results.append(
                    await host.owner.publication.text(
                        event, "post_text", "Exact prompt", "Exact instruction"
                    )
                )
                await asyncio.sleep(0.01)
            return BasicJobOutcome("completed")

        monkeypatch.setattr(host.owner.publication, "run", consumer)
        job = next(
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.publish"
        )
        await host.context.cron_manager.run_job_now(job.job_id)
        assert len(results) == 2 and all(
            row["state"] == "acknowledged" for row in results
        )
        assert results[0]["job_id"] == results[1]["job_id"]
        assert len(host.calls) == 1


@pytest.mark.asyncio
async def test_final_image_protocol_permission_after_actual_reference_read_prevents_submission(
    sources, tmp_path, monkeypatch
):
    requests = []
    images = SourceImages(
        sources[0],
        root=tmp_path / "owned",
        transport=httpx.MockTransport(
            lambda request: (
                requests.append(request) or httpx.Response(200, json={"data": []})
            )
        ),
    )
    reference = original_reference(tmp_path, "actual-reference", (3, 4))
    permitted = True
    original_disk = images._disk

    async def changed_after_read(function, *args):
        nonlocal permitted
        result = await original_disk(function, *args)
        if getattr(function, "__name__", "") == "_read":
            permitted = False
        return result

    async def allowed():
        return permitted

    monkeypatch.setattr(images, "_disk", changed_after_read)
    try:
        route = drawing_selector()(drawing_configuration())
        with pytest.raises(DrawingRequestInvalid, match="changed before submission"):
            await ImageProtocol(images).generate(
                route,
                "Full actual visual request",
                references=[reference],
                authorize=allowed,
            )
        assert not permitted and requests == []
    finally:
        await images.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["text_only", "skip"])
async def test_life_publish_static_caption_and_disabled_selfie_keep_actual_policy(
    sources, event_factory, isolated_registration, policy
):
    posts = []

    async def remote(request):
        if request.method == "POST" and "publish" in request.url.path:
            posts.append(parse_qs(request.content.decode()))
            return httpx.Response(200, json={"code": 0, "tid": "static-caption-post"})
        return None

    async with scheduled_host(
        sources,
        event_factory,
        replies=[],
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
        remote_hook=remote,
    ) as host:
        host.context.companion_configuration["qzone"]["life_publish"] = {
            "enabled": True,
            "mode": "publish",
            "failure_policy": policy,
            "use_life_context": False,
            "use_llm_image_prompt": False,
            "use_omnidraw_selfie": False,
            "auto_caption": False,
            "static_caption": "Exact configured life caption.",
            "image_prompt_template": "Exact configured scene {life_context}",
        }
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
        assert host.calls == []
        assert len(posts) == (1 if policy == "text_only" else 0)
        if posts:
            assert "Exact configured life caption." in json.dumps(posts)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("image_unknown", [False, True, "disabled", "rejected"])
async def test_life_publication_uses_actual_selfie_resource_and_current_model_stages(
    sources,
    event_factory,
    isolated_registration,
    monkeypatch,
    protocol,
    image_unknown,
    mode="publish",
):
    draws, uploads, posts = [], [], []
    unknown = image_unknown is True
    disabled = image_unknown == "disabled"
    retried = image_unknown == "rejected"

    async def remote(request):
        if request.url.host == "other-drawing.invalid":
            draws.append(request)
            if unknown:
                raise httpx.ReadTimeout("Synthetic unknown drawing", request=request)
            if retried and len(draws) == 1:
                return httpx.Response(
                    400, json={"error": {"code": "provider_rejected"}}
                )
            return httpx.Response(
                200, json={"data": [{"b64_json": base64.b64encode(picture()).decode()}]}
            )
        if request.url.host == "up.qzone.qq.com":
            uploads.append(request)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"albumid": "album", "lloc": "large", "sloc": "small"},
                },
            )
        if request.method == "POST" and "publish" in request.url.path:
            posts.append(request)
            return httpx.Response(200, json={"code": 0, "tid": "selfie-life-post"})
        return None

    async with scheduled_host(
        sources,
        event_factory,
        protocol=protocol,
        replies=[
            "Exact generated caption.",
            '{"mode":"selfie","prompt":"Exact generated scene."}',
        ],
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
        remote_hook=remote,
    ) as host:
        config = drawing_configuration()
        config.update(
            persona_config={
                "active_persona_id": "cat-profile",
                "profiles": [
                    {
                        "id": "cat-profile",
                        "persona_base_prompt": "Exact configured cat appearance",
                        "persona_ref_image": [],
                    }
                ],
            },
            usage_config={"enable_daily_limit": False},
            optimizer_config={"enable_optimizer": False},
        )
        host.context.companion_configuration["drawing"] = config
        host.context.companion_drawing.initialize()
        drawing_results = []
        original_generate = host.context.companion_drawing.generate

        async def actual_generate(*args, **kwargs):
            result = await original_generate(*args, **kwargs)
            drawing_results.append(result)
            return result

        monkeypatch.setattr(host.context.companion_drawing, "generate", actual_generate)
        settings = host.context.companion_configuration["qzone"]
        settings["llm"]["post_provider_id"] = "shared"
        settings["life_publish"] = {
            "enabled": True,
            "mode": mode,
            "failure_policy": "text_only",
            "use_life_context": False,
            "use_llm_image_prompt": True,
            "use_omnidraw_selfie": True,
            "auto_caption": True,
            "image_prompt_template": "EXACT_SCENE_TEMPLATE {life_context}",
            "caption_prompt": "EXACT_CAPTION_TEMPLATE {life_context} {image_prompt}",
            "static_caption": "Exact configured fallback.",
            "image_retry_count": 2,
        }
        await host.owner.reconcile()
        job = next(
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.publish"
        )
        if disabled:
            original_definition = host.context.companion_drawing._definition
            changed = False

            async def change_during_preflight(*args, **kwargs):
                nonlocal changed
                result = await original_definition(*args, **kwargs)
                if not changed:
                    changed = True
                    await host.context.cron_manager.update_job(
                        job.job_id, enabled=False
                    )
                return result

            monkeypatch.setattr(
                host.context.companion_drawing, "_definition", change_during_preflight
            )
        await host.context.cron_manager.run_job_now(job.job_id)
        final = await host.context.cron_manager.db.get_cron_job(job.job_id)
        assert final.status == (
            "failed" if disabled else "unknown" if unknown else "completed"
        )
        assert len(draws) == (0 if disabled else 2 if retried else 1), (
            "Unknown creation must not consume configured retry attempts"
        )
        assert len(host.calls) == 2
        assert "EXACT_CAPTION_TEMPLATE" in json.dumps(host.calls[0][1])
        planner_request = json.dumps(host.calls[1][1])
        assert "EXACT_SCENE_TEMPLATE" in planner_request
        assert "Exact generated caption." in planner_request
        assert len(drawing_results) == (2 if retried else 1)
        if retried:
            assert drawing_results[0]["state"] == "rejected"
            assert drawing_results[0]["reason"] == "image_request_rejected"
            assert draws[0].content == draws[1].content
        assert drawing_results[-1]["state"] == (
            "permission_denied" if disabled else "unknown" if unknown else "prepared"
        ), drawing_results
        assert (
            len(uploads)
            == len(posts)
            == (0 if disabled or unknown or mode == "draft" else 1)
        )
        assert not any(
            call.args[0].startswith("send_")
            for call in host.event.bot.call_action.call_args_list
        )
        if not (disabled or unknown):
            assert "Exact generated scene." in draws[0].content.decode()
            if mode == "publish":
                assert parse_qs(posts[0].content.decode())["con"] == [
                    "Exact generated caption."
                ]
                assert parse_qs(uploads[0].content.decode())["picfile"] == [
                    base64.b64encode(picture()).decode()
                ]
            else:
                drafts = (await host.owner.publication.drafts.list(host.event))[
                    "drafts"
                ]
                assert len(drafts) == 1 and drafts[0]["state"] == "pending"
                assert drafts[0]["content"] == "Exact generated caption."
                assert drafts[0]["media"] == [
                    drawing_results[-1]["images"][0]["reference"]
                ]
        async with sources[1].get_db() as session:
            stats = (await session.execute(select(ProviderStat))).scalars().all()
        assert len(stats) == 2


@pytest.mark.asyncio
async def test_replaced_publication_provider_during_final_action_preparation_stops_post(
    sources, event_factory, isolated_registration, monkeypatch
):
    posts = []

    async def remote(request):
        if request.method == "POST" and "publish" in request.url.path:
            posts.append(request)
            return httpx.Response(200, json={"code": 0, "tid": "must-not-publish"})
        return None

    async with scheduled_host(
        sources,
        event_factory,
        replies=["Complete original draft."],
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
        remote_hook=remote,
    ) as host:
        settings = host.context.companion_configuration["qzone"]
        settings["llm"]["post_provider_id"] = "shared"
        settings["life_publish"] = {"enabled": False}
        await host.owner.reconcile()
        replacement = await make_sdk_provider(
            "openai",
            lambda _request: None,
            identity="shared",
            modalities=["text", "image"],
        )
        host.owned.append(replacement)
        original = host.plugin.qzone_actions._allowed
        changed = False

        async def change_after_permission(event, request):
            nonlocal changed
            result = await original(event, request)
            if request.get("operation") == "publish" and not changed:
                changed = True
                host.providers["shared"] = replacement
            return result

        monkeypatch.setattr(
            host.plugin.qzone_actions, "_allowed", change_after_permission
        )
        job = next(
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.publish"
        )
        await host.context.cron_manager.run_job_now(job.job_id)
        assert changed and len(host.calls) == 1
        assert posts == [], "A superseded generation owner still published its draft"
        assert (
            await host.context.cron_manager.db.get_cron_job(job.job_id)
        ).status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
async def test_incomplete_actual_post_model_reply_cannot_publish_or_start_a_repair_call(
    sources, event_factory, isolated_registration, monkeypatch, protocol
):
    original_body = participation_module.response_body

    def incomplete_body(*args, **kwargs):
        body = original_body(*args, **kwargs).decode()
        lines = []
        for line in body.splitlines():
            if line.startswith("data: {"):
                packet = json.loads(line[6:])
                if protocol == "anthropic" and packet.get("type") == "message_delta":
                    packet["delta"]["stop_reason"] = "max_tokens"
                elif protocol == "openai":
                    for choice in packet.get("choices", []):
                        if choice.get("finish_reason") is not None:
                            choice["finish_reason"] = "length"
                line = "data: " + json.dumps(packet)
            lines.append(line)
        return ("\n".join(lines) + "\n\n").encode()

    monkeypatch.setattr(participation_module, "response_body", incomplete_body)
    async with scheduled_host(
        sources,
        event_factory,
        protocol=protocol,
        replies=["An incomplete partial draft"],
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
    ) as host:
        settings = host.context.companion_configuration["qzone"]
        settings["llm"]["post_provider_id"] = "shared"
        settings["life_publish"] = {"enabled": False}
        await host.owner.reconcile()
        job = next(
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.publish"
        )
        await host.context.cron_manager.run_job_now(job.job_id)
        assert len(host.calls) == 1
        assert not any(request.method == "POST" for request in host.http)
        assert (
            await host.context.cron_manager.db.get_cron_job(job.job_id)
        ).status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
async def test_unknown_actual_publication_stage_is_not_replayed_in_the_same_occurrence(
    sources, event_factory, isolated_registration, monkeypatch, protocol
):
    async with scheduled_host(
        sources,
        event_factory,
        protocol=protocol,
        replies=[httpx.ReadTimeout("Synthetic uncertain model reply")],
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
    ) as host:
        host.context.companion_configuration["qzone"]["llm"]["post_provider_id"] = (
            "shared"
        )
        await host.owner.reconcile()
        results = []

        async def consumer(event, _settings):
            for _ in range(2):
                results.append(
                    await host.owner.publication.text(
                        event, "post_text", "Actual prompt", "Actual instruction"
                    )
                )
            return BasicJobOutcome("unknown")

        monkeypatch.setattr(host.owner.publication, "run", consumer)
        job = next(
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.publish"
        )
        await host.context.cron_manager.run_job_now(job.job_id)
        assert len(results) == 2 and all(row["state"] == "unknown" for row in results)
        assert results[0]["job_id"] == results[1]["job_id"]
        assert len(host.calls) == 1


@pytest.mark.asyncio
async def test_rate_limited_publication_stage_records_not_submitted_with_429(
    sources, event_factory, isolated_registration, monkeypatch
):
    class RateLimitError(RuntimeError):
        status_code = 429

    async with scheduled_host(
        sources,
        event_factory,
        protocol="openai",
        replies=[RateLimitError("429 quota exceeded")],
        trigger={"publish_cron": "0 14 * * *", "publish_offset": 0},
    ) as host:
        host.context.companion_configuration["qzone"]["llm"]["post_provider_id"] = (
            "shared"
        )
        await host.owner.reconcile()
        results = []

        async def consumer(event, _settings):
            results.append(
                await host.owner.publication.text(
                    event, "post_text", "Actual prompt", "Actual instruction"
                )
            )
            return BasicJobOutcome("failed")

        monkeypatch.setattr(host.owner.publication, "run", consumer)
        job = next(
            row
            for row in await host.context.cron_manager.list_jobs()
            if (row.payload or {}).get("_native_handler") == "qzone.publish"
        )
        await host.context.cron_manager.run_job_now(job.job_id)
        assert len(results) == 1
        assert results[0]["state"] == "not_submitted"
        assert results[0]["reason"] == "publication_rate_limited"
        assert results[0]["http_status"] == 429
