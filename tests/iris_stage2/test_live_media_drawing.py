"""Check generation and delivery independently at the real batch ledger."""

import hashlib
import json
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.drawing import HostDrawing
from astrbot.core.db.po import DrawingReservation, DrawingUsageDay, ExternalActionJob
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_images import SourceImages
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
async def test_partial_batch_generation_is_visible_even_when_delivery_times_out(
    tmp_path, monkeypatch
):
    """#48. One generation succeeded, a later seed was rejected; delivery is unknown."""
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    posts, transport = [], []

    async def endpoint(request):
        posted = json.loads(request.content)
        assert posted["n"] == 1
        posts.append(posted["seed"])
        if posted["seed"] == 72:
            return httpx.Response(400, json={"error": {"message": "bad image"}})
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": (
                            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                            "+A8AAQUBAScY42YAAAAASUVORK5CYII="
                        )
                    }
                ],
                "usage": {"output_tokens": 23},
            },
        )

    async def send(chain):
        transport.append(len(chain.chain))
        raise TimeoutError

    ctx = manager.context
    ctx.companion_configuration["drawing"] = {
        "providers": [
            {
                "id": "illustration",
                "api_type": "openai_image",
                "base_url": "https://drawing.invalid/v1",
                "model": "model-a",
                "default_size": "1024x1024",
                "timeout": 5,
                "api_key": "offline",
            }
        ],
        "router_config": {"chain_text2img": "illustration"},
        "usage_config": {"enable_daily_limit": True, "daily_image_limit": 5},
    }
    actions = ctx.companion_actions = HostActions(manager)
    images = ctx.companion_images = SourceImages(
        sources, root=tmp_path / "images", transport=httpx.MockTransport(endpoint)
    )
    drawing = ctx.companion_drawing = HostDrawing(ctx)
    drawing.initialize()
    event = _make_qq_event(
        ctx, OWNER_DM, message_id="311", sender_id=OWNER_ID, text="两张图"
    )
    event.send = send
    try:
        await seed_real_source(
            db,
            sources,
            event,
            "311",
            sender_id=OWNER_ID,
            text="两张图",
            occurred_at=time.time(),
        )
        await hooks.prepare(event, ProviderRequest())
        result = await drawing.generate(event, "night train", count=2, seed=71)
        assert posts == [71, 72], result
        assert transport == [1], result
        assert result["state"] == "unknown" and result["phase"] == "delivery"
        replay = await drawing.generate(event, "night train", count=2, seed=71)
        assert replay["job_id"] == result["job_id"]
        assert posts == [71, 72] and transport == [1]
        async with db.get_db() as session:
            jobs = (await session.scalars(select(ExternalActionJob))).all()
            assert sorted(job.namespace for job in jobs) == [
                "image_delivery",
                "image_generation",
                "image_generation_item",
                "image_generation_item",
            ]
            parent = next(job for job in jobs if job.namespace == "image_generation")
            assert parent.state == "acknowledged"
            assert (await session.scalars(select(DrawingUsageDay))).one().generated == 1
            held = (await session.scalars(select(DrawingReservation))).one()
            assert held.actual_count == 1 and held.state == "complete"
            usage = json.loads(parent.receipt)["creation"]["usage"]["requests"]
            assert [entry["usage"] for entry in usage] == [{"output_tokens": 23}, None]

        created = await drawing.status(event, parent.job_id)
        delivery = await drawing.status(event, result["job_id"])
        for status in (result, replay, created, delivery):
            assert status.get("completion") == "partial", status
            assert status["image_count"] == 1
            assert status["requested_count"] == 2
            assert [
                (item["position"], item["state"]) for item in status["creation_items"]
            ] == [(0, "acknowledged"), (1, "rejected")]
            assert status["creation_items"][1]["http_status"] == 400
            assert "bad image" not in str(status)
        assert created["state"] == "acknowledged"
        assert delivery["state"] == "unknown"
        assert delivery["recipient_delivery_confirmed"] is False
        assert posts == [71, 72] and transport == [1]

        # On a later user turn after a send timeout (state="unknown"), HostActions
        # refuses blind duplicate delivery AND never regenerates seed 71/72 or
        # double-charges DrawingUsageDay.generated, while the 1 already-generated
        # image artifact remains directly inspectable and readable from owned storage.
        retry_event = _make_qq_event(
            ctx, OWNER_DM, message_id="312", sender_id=OWNER_ID, text="刚才那张图再发一次"
        )

        async def retry_send(chain):
            transport.append(len(chain.chain))
            deliveries = list(retry_event.get_extra("source_deliveries") or [])
            deliveries.append(
                {
                    "state": "protocol_accepted",
                    "delivery_kind": "image",
                    "message_id": "901",
                }
            )
            retry_event.set_extra("source_deliveries", deliveries)

        retry_event.send = retry_send
        await seed_real_source(
            db,
            sources,
            retry_event,
            "312",
            sender_id=OWNER_ID,
            text="刚才那张图再发一次",
            occurred_at=time.time(),
        )
        await hooks.prepare(retry_event, ProviderRequest())
        creation_receipt = await actions.status(
            retry_event, parent.job_id, namespace="image_generation"
        )
        retried = await drawing.generate(
            retry_event,
            "night train",
            count=2,
            seed=71,
            _creation_receipt=creation_receipt,
        )
        assert posts == [71, 72]
        assert transport == [1]
        assert retried["job_id"] == result["job_id"]
        assert retried["state"] == "unknown" and retried["phase"] == "delivery"
        assert retried["retry_allowed"] is False
        assert retried["completion"] == "partial"
        assert retried["image_count"] == 1 and retried["requested_count"] == 2
        assert retried["images"][0]["sha256"] == created["images"][0]["sha256"]

        # Verify the already-generated image bytes remain readable via its drawing reference.
        ref = retried["images"][0]["reference"]
        artifact = await images.image(
            retry_event,
            ref["source_id"],
            ref["revision"],
            ref["position"],
            namespace=ref["namespace"],
        )
        assert artifact.sha256 == created["images"][0]["sha256"]
        assert hashlib.sha256(artifact.path.read_bytes()).hexdigest() == artifact.sha256

        async with db.get_db() as session:
            jobs = (await session.scalars(select(ExternalActionJob))).all()
            assert sorted(job.namespace for job in jobs) == [
                "image_delivery",
                "image_generation",
                "image_generation_item",
                "image_generation_item",
            ]
            assert (await session.scalars(select(DrawingUsageDay))).one().generated == 1
            held = (await session.scalars(select(DrawingReservation))).one()
            assert held.actual_count == 1 and held.state == "complete"

        # The partial batch record remains accurately inspectable across status & list_recent.
        for job_id, expected_state in (
            (parent.job_id, "acknowledged"),
            (result["job_id"], "unknown"),
        ):
            inspected = await drawing.status(retry_event, job_id)
            assert inspected["state"] == expected_state, inspected
            assert inspected["completion"] == "partial"
            assert inspected["image_count"] == 1
            assert inspected["requested_count"] == 2
            assert [
                (item["position"], item["state"]) for item in inspected["creation_items"]
            ] == [(0, "acknowledged"), (1, "rejected")]
            assert inspected["creation_items"][1]["http_status"] == 400
            assert "bad image" not in str(inspected)
        recent = await drawing.list_recent(retry_event)
        assert recent["state"] == "available"
        assert len(recent["drawings"]) == 1
        assert recent["drawings"][0]["creation_job_id"] == parent.job_id
        assert len(recent["drawings"][0]["images"]) == 1
        assert posts == [71, 72] and transport == [1]
    finally:
        await drawing.close()
        await actions.close()
        await images.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_partial_batch_submit_reply_retry_reuses_creation_without_double_charge(
    tmp_path, monkeypatch
):
    """#48. submit_reply retry reuses confirmed partial creation when delivery was not_submitted."""
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    posts, transport, sent_bytes = [], [], []
    block_send = [True]

    async def endpoint(request):
        posted = json.loads(request.content)
        posts.append(posted["seed"])
        if posted["seed"] == 72:
            return httpx.Response(400, json={"error": {"message": "bad image"}})
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": (
                            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                            "+A8AAQUBAScY42YAAAAASUVORK5CYII="
                        )
                    }
                ],
                "usage": {"output_tokens": 17},
            },
        )

    ctx = manager.context
    ctx.companion_configuration["drawing"] = {
        "providers": [
            {
                "id": "illustration",
                "api_type": "openai_image",
                "base_url": "https://drawing.invalid/v1",
                "model": "model-a",
                "default_size": "1024x1024",
                "timeout": 5,
                "api_key": "offline",
            }
        ],
        "router_config": {"chain_text2img": "illustration"},
        "usage_config": {"enable_daily_limit": True, "daily_image_limit": 5},
    }
    actions = ctx.companion_actions = HostActions(manager)
    images = ctx.companion_images = SourceImages(
        sources, root=tmp_path / "images", transport=httpx.MockTransport(endpoint)
    )
    drawing = ctx.companion_drawing = HostDrawing(ctx)
    drawing.initialize()

    async def _allow_tool(_name):
        return True

    def _wire_send(ev):
        async def send(chain):
            transport.append(len(chain.chain))
            if block_send[0]:
                raise PlatformSendBlocked("temporary platform block")
            sent_bytes.append(Path(chain.chain[0].file).read_bytes())
            deliveries = list(ev.get_extra("source_deliveries") or [])
            deliveries.append(
                {
                    "state": "protocol_accepted",
                    "delivery_kind": "image",
                    "message_id": "902",
                }
            )
            ev.set_extra("source_deliveries", deliveries)

        ev.send = send

    try:
        ev1 = _make_qq_event(
            ctx, OWNER_DM, message_id="401", sender_id=OWNER_ID, text="画两张夜车"
        )
        _wire_send(ev1)
        await seed_real_source(
            db,
            sources,
            ev1,
            "401",
            sender_id=OWNER_ID,
            text="画两张夜车",
            occurred_at=time.time(),
        )
        await hooks.prepare(ev1, ProviderRequest())
        first = await drawing.submit_reply(
            ev1,
            {"mode": "draw", "prompt": "night train", "count": 2, "seed": 71},
            conversation_id="conv-1",
            modes={"draw"},
            authorize_tool=_allow_tool,
        )
        assert posts == [71, 72] and transport == [1]
        assert first["state"] == "not_submitted" and first["phase"] == "delivery"
        assert first["completion"] == "partial" and first["image_count"] == 1

        # Next turn: platform unblocks, user triggers retry via submit_reply.
        block_send[0] = False
        ev2 = _make_qq_event(
            ctx, OWNER_DM, message_id="402", sender_id=OWNER_ID, text="重试发送"
        )
        _wire_send(ev2)
        await seed_real_source(
            db,
            sources,
            ev2,
            "402",
            sender_id=OWNER_ID,
            text="重试发送",
            occurred_at=time.time(),
        )
        await hooks.prepare(ev2, ProviderRequest())
        retried = await drawing.submit_reply(
            ev2,
            {"mode": "retry"},
            conversation_id="conv-1",
            modes={"draw"},
            authorize_tool=_allow_tool,
        )
        assert posts == [71, 72]
        assert transport == [1, 1]
        assert retried["state"] == "acknowledged" and retried["phase"] == "delivery"
        assert retried["message_ids"] == ["902"]
        assert retried["completion"] == "partial"
        assert retried["image_count"] == 1 and retried["requested_count"] == 2
        assert (
            hashlib.sha256(sent_bytes[0]).hexdigest() == retried["images"][0]["sha256"]
        )
        assert retried["images"][0]["sha256"] == first["images"][0]["sha256"]
        async with db.get_db() as session:
            assert (await session.scalars(select(DrawingUsageDay))).one().generated == 1
            held = (await session.scalars(select(DrawingReservation))).one()
            assert held.actual_count == 1 and held.state == "complete"
        for job_id, expected_state in (
            (retried["creation_job_id"], "acknowledged"),
            (retried["job_id"], "acknowledged"),
        ):
            inspected = await drawing.status(ev2, job_id)
            assert inspected["state"] == expected_state
            assert inspected["completion"] == "partial"
            assert inspected["image_count"] == 1
            assert inspected["requested_count"] == 2
            assert [
                (item["position"], item["state"]) for item in inspected["creation_items"]
            ] == [(0, "acknowledged"), (1, "rejected")]
            assert inspected["creation_items"][1]["http_status"] == 400
            assert "bad image" not in str(inspected)
        recent = await drawing.list_recent(ev2)
        assert recent["state"] == "available" and len(recent["drawings"]) == 1
        assert recent["drawings"][0]["creation_job_id"] == retried["creation_job_id"]
    finally:
        await drawing.close()
        await actions.close()
        await images.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
