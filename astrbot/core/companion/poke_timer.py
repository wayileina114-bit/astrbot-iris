"""Retained configured pokes use original cron, accounts and action receipts."""

import asyncio
import copy
import hashlib
import json
from collections.abc import Mapping

from astrbot.core.cron.manager import BasicJobOutcome, native_execution

from .settings import capability_enabled, configured_flag


class HostPokeTimer:
    """Own recurring configured poke schedules through CronJobManager."""

    def __init__(self, context, poke):
        self.context = context
        self.poke = poke
        self.cron = context.cron_manager
        self.grants = context.companion_configured_actions
        self._policy = self._configuration
        self._handler = self.dispatch
        self._lock = asyncio.Lock()
        self._jobs = set()
        self._closed = False
        self._close_task = None

    def _configuration(self):
        configuration = getattr(self.context, "companion_configuration", {})
        poke = configuration.get("poke") if isinstance(configuration, Mapping) else {}
        if not isinstance(poke, Mapping):
            poke = {}
        scheduler = poke.get("scheduler")
        if not isinstance(scheduler, Mapping):
            scheduler = {}
        return {
            "enabled": not self._closed
            and capability_enabled(configuration, "poke")
            and configured_flag(poke, "scheduler", "enabled"),
            "scheduler": copy.deepcopy(dict(scheduler)),
            "poke_interval": poke.get("poke_interval", 0.5),
        }

    async def initialize(self):
        """Reconcile configured recurring poke jobs under this owner.

        No account is queried and no model is called at startup.
        """
        async with self._lock:
            if self._closed:
                raise ValueError("Poke timer owner is closed")
            self.grants.register("poke.timer", self._policy)
            self.cron.register_native_handler("poke.timer", self._handler)
            existing = {
                job.job_id: job
                for job in await self.cron.db.list_cron_jobs()
                if (job.payload or {}).get("_native_handler") == "poke.timer"
            }
            cfg = self._configuration()
            scheduler = cfg["scheduler"]
            cron_expr = str(scheduler.get("cron") or "").strip()
            targets_raw = scheduler.get("targets") or []
            digest = hashlib.sha256(
                json.dumps(scheduler, ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()
            desired = {}
            if cfg["enabled"] and cron_expr and isinstance(targets_raw, list):
                for item in targets_raw:
                    if not isinstance(item, str) or ":" not in item:
                        continue
                    parts = item.split(":")
                    if len(parts) != 2:
                        continue
                    group, target = (part.strip() for part in parts)
                    if (
                        not target
                        or not target.isascii()
                        or not target.isdigit()
                        or int(target) <= 0
                        or (group and (not group.isascii() or not group.isdigit()))
                    ):
                        continue
                    group, target = (
                        str(int(group)) if group and int(group) else "",
                        str(int(target)),
                    )
                    identity = (
                        "poke-timer:"
                        + hashlib.sha256(json.dumps([group, target]).encode()).hexdigest()[
                            :32
                        ]
                    )
                    desired[identity] = {
                        "group_id": group,
                        "target_id": target,
                        "configuration_hash": digest,
                    }
            for job_id, job in existing.items():
                status = job.status
                if status == "running":
                    await self.cron.update_job(job_id, enabled=False, status="unknown")
                    status = "unknown"
                if job_id not in desired and status != "unknown":
                    await self.cron.delete_job(job_id, cancel_running=False)
                job.status = status
            for identity, payload in desired.items():
                job = existing.get(identity)
                if job is not None and job.status == "unknown":
                    continue
                if job is None:
                    await self.cron.add_recurring_native_job(
                        job_id=identity,
                        name="Scheduled poke",
                        handler_name="poke.timer",
                        cron_expression=cron_expr,
                        payload=payload,
                    )
                else:
                    await self.cron.update_job(
                        identity,
                        enabled=True,
                        status="scheduled",
                        cron_expression=cron_expr,
                        payload={**payload, "_native_handler": "poke.timer"},
                    )
                self._jobs.add(identity)

    async def dispatch(self, *, group_id, target_id, configuration_hash):
        """Dispatch one configured poke occurrence through HostPoke."""
        execution = native_execution.get()
        identity = (
            "poke-timer:"
            + hashlib.sha256(json.dumps([group_id, target_id]).encode()).hexdigest()[:32]
        )
        if (
            self._closed
            or execution is None
            or execution.job_id != identity
            or self.cron._native_handlers.get("poke.timer") is not self._handler
        ):
            return BasicJobOutcome("failed")
        cfg = self._configuration()
        if not cfg["enabled"]:
            return BasicJobOutcome("failed")
        digest = hashlib.sha256(
            json.dumps(cfg["scheduler"], ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        if digest != configuration_hash:
            return BasicJobOutcome("failed")
        try:
            platform, account = await self.grants.resolve_account()
            event = await self.grants.prepare(
                "poke.timer",
                occurrence_id=execution.occurrence_id,
                scheduled_for=execution.started_at,
                platform_id=platform.meta().id,
                bot_id=account,
                group_id=group_id,
                target_id=target_id,
            )
        except ValueError:
            return BasicJobOutcome("failed")
        times = max(1, int(cfg["scheduler"].get("times", 1)))
        receipt = await self.poke.send(event, target_id, times=times)
        if receipt["state"] == "acknowledged":
            return BasicJobOutcome("completed")
        if receipt["state"] == "unknown" or any(
            operation.get("state") in {"unknown", "requested"}
            for operation in receipt.get("operations", [])
        ):
            return BasicJobOutcome("unknown")
        return BasicJobOutcome("failed")

    async def close(self):
        """Pause definitions and drain this owner's runs, preserving unknown work."""
        self._closed = True
        self.grants.unregister("poke.timer", self._policy)
        self.cron.unregister_native_handler("poke.timer", self._handler)
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(self._close_task)

    async def _close(self):
        async with self._lock:
            for job_id in list(self._jobs):
                current = await self.cron.db.get_cron_job(job_id)
                if current and current.enabled and current.status != "unknown":
                    await self.cron.update_job(job_id, enabled=False, status="paused")
