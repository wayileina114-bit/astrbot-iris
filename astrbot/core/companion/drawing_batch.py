"""Distinct configured drawing variations with durable per-request evidence."""

import asyncio
import json
import time
from dataclasses import replace

from sqlalchemy import select, text

from astrbot.core.db.po import ExternalActionJob
from astrbot.core.drawing_nai import has_unpreserved_cjk, nai_dimensions, nai_prompt
from astrbot.core.image_protocol import DrawingError, DrawingRequestInvalid


class DrawingBatches:
    """Compose existing action intents; own no client, queue or background task."""

    def __init__(self, drawing):
        self.drawing = drawing

    async def _snapshot(self, session, parent_id):
        """Derive known creation and uncertainty only from durable child receipts."""
        jobs = (
            (
                await session.execute(
                    select(ExternalActionJob).where(
                        ExternalActionJob.namespace == "image_generation_item",
                        ExternalActionJob.parent_job_id == parent_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        jobs.sort(key=lambda row: (json.loads(row.request)["position"], row.job_id))
        resources, requests, pending = [], [], 0
        items = []
        rejections = set()
        for job in jobs:
            receipt = json.loads(job.receipt) if job.receipt else {"state": job.state}
            # Keep public outcomes separate from raw usage and provider details.
            item = {"position": json.loads(job.request)["position"], "state": job.state}
            if job.state == "rejected" and type(receipt.get("http_status")) is int:
                item["http_status"] = receipt["http_status"]
            items.append(item)
            requests.append(
                {
                    "job_id": job.job_id,
                    "state": job.state,
                    "usage": receipt.get("creation", {}).get(
                        "usage", receipt.get("usage")
                    ),
                }
            )
            if job.state == "acknowledged":
                resources.extend(
                    {"item_job_id": job.job_id, "position": index}
                    for index, _ in enumerate(receipt["creation"]["resources"])
                )
            elif job.state in {"unknown", "requested"}:
                pending += 1
            elif job.state == "rejected":
                rejections.add((receipt.get("reason"), receipt.get("http_status")))
        if pending:
            return {
                "state": "unknown",
                "reason": "image_batch_result_unknown",
                "retry_allowed": False,
                "pending_count": pending,
                "creation_items": items,
                "creation": {"resources": resources, "usage": {"requests": requests}},
            }
        if resources:
            return {
                "state": "acknowledged",
                "pending_count": 0,
                "creation_items": items,
                "creation": {"resources": resources, "usage": {"requests": requests}},
            }
        if rejections:
            reason, status = (
                next(iter(rejections)) if len(rejections) == 1 else (None, None)
            )
            return {
                "state": "rejected",
                "reason": reason or "image_request_rejected",
                "http_status": status,
                "creation_items": items,
                "pending_count": 0,
                "retry_allowed": False,
            }
        return {
            "state": "not_submitted",
            "reason": "image_batch_not_completed",
            "creation_items": items,
            "pending_count": 0,
        }

    async def resolve_resources(self, parent_id, resources):
        """Read exact acknowledged child resources or legacy inline descriptors.

        Args:
            parent_id: Authorized parent generation job.
            resources: Ordered resource descriptors in its confirmed receipt.

        Returns:
            Ordered actual resource descriptors, or None if a reference is invalid.
        """
        ids = {
            resource["item_job_id"]
            for resource in resources
            if "item_job_id" in resource
        }
        if not ids:
            return resources
        async with self.drawing.actions.database.get_db() as session:
            rows = await session.execute(
                select(ExternalActionJob.job_id, ExternalActionJob.receipt).where(
                    ExternalActionJob.job_id.in_(ids),
                    ExternalActionJob.parent_job_id == parent_id,
                    ExternalActionJob.namespace == "image_generation_item",
                    ExternalActionJob.state == "acknowledged",
                )
            )
            items = {
                identity: json.loads(receipt or "{}")
                .get("creation", {})
                .get("resources", [])
                for identity, receipt in rows
            }
        resolved = []
        for resource in resources:
            if "item_job_id" not in resource:
                resolved.append(resource)
                continue
            candidates = items.get(resource["item_job_id"], ())
            position = resource.get("position")
            if type(position) is not int or not 0 <= position < len(candidates):
                return None
            resolved.append(candidates[position])
        return resolved

    async def create(self, event, request, route, inputs, *, authorize=None):
        """Optimize once and submit each requested variation through its own intent.

        Args:
            event: Actual original source-bound event and selected persona.
            request: Exact admitted original generation request with optimizer snapshot.
            route: Original selected image model, credentials and dimensions.
            inputs: Complete original independent reference images.
            authorize: Optional current enclosing task's original permission check.

        Returns:
            Known complete/partial creation, or unresolved outcome. Every actual
            provider request is durable before submission and is never replayed here.
        """
        drawing = self.drawing
        parent_id = drawing.actions.current_job_id
        if not parent_id:
            raise ValueError("A durable parent drawing claim is required")
        optimization = request.get("optimization")
        single_image_requests = request.get("single_image_requests") is True
        selection = request["selection"]
        optimized = {"state": "not_submitted"}
        if optimization is not None:
            optimized = await drawing.optimizer.optimize(
                event,
                optimization["prompt"],
                count=selection["count"],
                target_model=optimization.get("target_model"),
                constraints=optimization.get("constraints"),
                force=bool(optimization.get("force")),
                generation_context=optimization.get("context"),
                authorize=authorize,
            )
        succeeded = optimized["state"] == "acknowledged"
        nai = request.get("nai", {})
        fallback = request.get("optimizer_fallback") and optimized["state"] in {
            "rejected",
            "unknown",
            "not_submitted",
        }
        if (
            fallback
            and nai
            and not selection.get("raw")
            and has_unpreserved_cjk(request["prompt"], nai["original_prompt"])
        ):
            return {
                "state": "not_submitted",
                "reason": "nai_fallback_untranslated_cjk",
                "optimization_job_id": optimized.get("job_id"),
            }
        if succeeded:
            prompts = optimized["prompts"]
        elif single_image_requests or fallback:
            prompts = [request["prompt"]] * selection["count"]
        else:
            return {
                "state": "not_submitted",
                "reason": "optimizer_" + optimized["state"],
                "optimization_job_id": optimized.get("job_id"),
            }

        expected_characters = (
            (optimization or {}).get("context", {}).get("expected_characters", [])
        )
        suggestions = optimized.get("options")

        async def submit(position, prompt):
            parameters = dict(selection["parameters"])
            selected_route = route
            if succeeded and nai:
                prompt = nai_prompt(
                    prompt,
                    artist=nai["artist"],
                    quality_tags=nai["quality_tags"],
                    anti_watermark=nai.get("anti_watermark", False),
                    original=nai.get("original_prompt"),
                    align_characters=True,
                    expected_characters=expected_characters,
                    add_framing=not selection.get("literal_prompt"),
                )
            if suggestions is not None:
                suggestion = suggestions[position]
                if size := nai_dimensions(suggestion.get("aspect_ratio")):
                    selected_route = replace(route, size=size)
                for key, value in suggestion.items():
                    if key != "negative_prompt":
                        parameters.setdefault(key, value)
            if "negative_prompt" not in (parameters.keys() | route.extra_body.keys()):
                default_negative = nai.get("negative_prompt", "")
                suggested_negative = (
                    suggestions[position].get("negative_prompt", "")
                    if suggestions is not None
                    else ""
                )
                if default_negative and suggested_negative:
                    tags = {}
                    for item in (default_negative + "," + suggested_negative).split(
                        ","
                    ):
                        if tag := item.strip():
                            key = " ".join(tag.replace("_", " ").casefold().split())
                            tags.setdefault(key, tag)
                    parameters["negative_prompt"] = ", ".join(tags.values())
                elif negative := default_negative or suggested_negative:
                    parameters["negative_prompt"] = negative
            child = {
                "parent_job_id": parent_id,
                "position": position,
                "prompt": prompt,
                "node_id": request["node_id"],
                "model": request["model"],
                "configuration_signature": request["configuration_signature"],
            }
            if (
                selected_route.size != route.size
                or parameters != selection["parameters"]
            ):
                child.update(size=selected_route.size, parameters=parameters)

            seed = selection.get("seed")
            if seed is not None:
                seed += position
                if selection["count"] > 1:
                    child["seed"] = seed

            async def authorized(actual_event, actual_request):
                return (
                    actual_request == child
                    and await drawing._allowed(actual_event, request)
                    and (authorize is None or await authorize())
                )

            async def perform():
                try:
                    creation = await drawing.protocol.generate(
                        selected_route,
                        prompt,
                        count=1,
                        seed=seed,
                        parameters=parameters,
                        references=tuple(inputs),
                        authorize=lambda: authorized(event, child),
                    )
                except DrawingRequestInvalid:
                    return {"state": "not_submitted", "reason": "invalid_request"}
                except DrawingError as error:
                    return {
                        "state": "rejected"
                        if error.reason in {"content_blocked", "image_request_rejected"}
                        else "unknown",
                        "reason": error.reason,
                        "usage": error.usage,
                        "http_status": error.http_status,
                        "retry_allowed": False,
                    }
                return {"state": "acknowledged", "creation": creation}

            return await drawing.actions.run(
                event,
                event.get_extra("_companion_prepared"),
                "image_generation_item",
                child,
                perform,
                authorize=authorized,
            )

        if single_image_requests:
            # These requests share a prompt and route. Stop the unsubmitted
            # remainder after a rejection or an uncertain upstream outcome.
            for index, prompt in enumerate(prompts):
                if (await submit(index, prompt))["state"] != "acknowledged":
                    break
        else:
            await asyncio.gather(
                *(submit(index, prompt) for index, prompt in enumerate(prompts)),
                return_exceptions=True,
            )
        async with drawing.actions.database.get_db() as session:
            return await self._snapshot(session, parent_id)

    async def recover(self):
        """Reconcile interrupted parents from saved child facts, never from a new call.

        This runs after original HostActions recovery. Missing child intents prove
        those images were never submitted by this implementation. Already known
        image counts apply only their new delta to the original quota transaction.
        """
        drawing = self.drawing
        async with drawing.actions.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            parents = (
                (
                    await session.execute(
                        select(ExternalActionJob).where(
                            ExternalActionJob.namespace == "image_generation",
                            ExternalActionJob.state == "unknown",
                        )
                    )
                )
                .scalars()
                .all()
            )
            for job in parents:
                request = json.loads(job.request)
                if "optimization" not in request and not request.get(
                    "single_image_requests"
                ):
                    continue
                receipt = await self._snapshot(session, job.job_id)
                if job.receipt and json.loads(job.receipt) == receipt:
                    continue
                await drawing.usage.settle(session, job, receipt)
                job.state = receipt["state"]
                job.receipt = json.dumps(
                    receipt, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                )
                job.updated_at = time.time()
            await session.commit()
