from __future__ import annotations

import ast
import asyncio
import copy
import platform
import re
import threading
import time
import traceback
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta, timezone
from functools import cmp_to_key
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import aiohttp
import psutil
from packaging.version import InvalidVersion, Version
from sqlalchemy import case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, func, select

from astrbot.core import DEMO_MODE, logger
from astrbot.core.computer.process_sandbox import get_process_sandbox_status
from astrbot.core.config import VERSION
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
from astrbot.core.dashboard_assets import (
    get_dashboard_version,
)
from astrbot.core.db import BaseDatabase
from astrbot.core.db.po import PlatformStat, ProviderStat
from astrbot.core.desktop_runtime import (
    DESKTOP_MANAGED_RESTART_MESSAGE,
    is_desktop_managed_backend,
    is_desktop_session_auth_enabled,
)
from astrbot.core.umo_alias import build_umo_alias_map, serialize_umo_alias
from astrbot.core.utils.astrbot_path import get_astrbot_path
from astrbot.core.utils.auth_password import (
    is_default_dashboard_password,
    is_md5_dashboard_password,
)
from astrbot.core.utils.public_http import public_http_session
from astrbot.core.utils.storage_cleaner import StorageCleaner
from astrbot.core.utils.version_comparator import VersionComparator
from astrbot.dashboard.password_state import (
    get_dashboard_password_hash,
    is_password_change_required,
    is_password_storage_upgraded,
)


class StatServiceError(Exception):
    pass


# Speed tests download real payloads, so these budgets stop a single click
# from pulling tens of megabytes.
_SPEED_SAMPLE_SECONDS = 6.0
_SPEED_SAMPLE_MAX_BYTES = 4 * 1024 * 1024
# The simple index page of one package lists every release ever published, so
# it can grow without bound on a misbehaving or hostile mirror.
_PACKAGE_PAGE_MAX_BYTES = 8 * 1024 * 1024
_PIP_USER_AGENT = "pip/24.3.1"
# A real repository asset the dashboard downloads (the t2i runtime bundle),
# large enough to produce a meaningful throughput number.
_GITHUB_SPEED_TARGET_URL = (
    "https://github.com/AstrBotDevs/AstrBot/raw/refs/heads/master/"
    "astrbot/core/utils/t2i/template/shiki_runtime.iife.js"
)


_PROVIDER_TOKEN_STATS_CACHE_MAX = 32


class StatService:
    def __init__(
        self,
        db_helper: BaseDatabase,
        core_lifecycle: AstrBotCoreLifecycle,
        config: AstrBotConfig,
        *,
        dashboard_static_folder: str | None = None,
    ) -> None:
        self.db_helper = db_helper
        self.core_lifecycle = core_lifecycle
        self.config = config
        self.dashboard_static_folder = dashboard_static_folder
        self.storage_cleaner = StorageCleaner(config)

        self.runtime = {
            "os": platform.system().lower(),
            "arch": platform.machine(),
            "sandbox": get_process_sandbox_status().copy(),
        }
        self._process = psutil.Process()
        self._cpu_cache_ts = 0.0
        self._cpu_cache_percent = 0.0
        self._provider_token_stats_cache: OrderedDict[
            tuple[int, int, int], tuple[float, tuple[int, int | None], dict]
        ] = OrderedDict()
        try:
            self._process.cpu_percent(interval=None)
        except Exception:
            pass

    def _sample_cpu_percent(self) -> float:
        now = time.monotonic()
        if self._cpu_cache_ts and (now - self._cpu_cache_ts) < 1.5:
            return self._cpu_cache_percent
        try:
            raw = self._process.cpu_percent(interval=None)
            self._cpu_cache_percent = round(raw / (psutil.cpu_count() or 1), 1)
            self._cpu_cache_ts = now
        except Exception:
            pass
        return self._cpu_cache_percent

    async def restart_core(self) -> None:
        if DEMO_MODE:
            raise StatServiceError(
                "You are not permitted to do this operation in demo mode"
            )
        if is_desktop_managed_backend():
            raise StatServiceError(DESKTOP_MANAGED_RESTART_MESSAGE)

        await self.core_lifecycle.restart()

    @staticmethod
    def get_running_time_components(total_seconds: int):
        minutes, seconds = divmod(total_seconds, 60)
        hours, minutes = divmod(minutes, 60)
        return {"hours": hours, "minutes": minutes, "seconds": seconds}

    async def is_default_cred(self):
        if is_desktop_session_auth_enabled():
            return False
        password_change_required = await is_password_change_required(
            self.db_helper,
            self.config,
        )
        if password_change_required:
            return not DEMO_MODE

        storage_upgraded = await is_password_storage_upgraded(
            self.db_helper,
            self.config,
        )
        if not storage_upgraded:
            return False

        username = self.config["dashboard"]["username"]
        password = get_dashboard_password_hash(self.config, upgraded=True)
        return (
            username == "astrbot" and is_default_dashboard_password(password)
        ) and not DEMO_MODE

    async def get_version(self) -> dict:
        if is_desktop_session_auth_enabled():
            return {
                "version": VERSION,
                "dashboard_version": await get_dashboard_version(
                    self.dashboard_static_folder
                ),
                "change_pwd_hint": False,
                "md5_pwd_hint": False,
                "password_upgrade_required": False,
                "runtime": self.runtime,
            }
        storage_upgraded = await is_password_storage_upgraded(
            self.db_helper,
            self.config,
        )
        password = get_dashboard_password_hash(
            self.config,
            upgraded=storage_upgraded,
        )

        md5_pwd_hint = is_md5_dashboard_password(password)
        return {
            "version": VERSION,
            "dashboard_version": await get_dashboard_version(
                self.dashboard_static_folder
            ),
            "change_pwd_hint": await self.is_default_cred(),
            "md5_pwd_hint": md5_pwd_hint,
            "password_upgrade_required": not storage_upgraded,
            "runtime": self.runtime,
        }

    async def get_public_versions(
        self,
        dashboard_static_folder: str | None = None,
    ) -> dict:
        """Return version details that are safe to expose before login.

        Args:
            dashboard_static_folder: Static WebUI dist directory currently served by
                the dashboard. Defaults to the directory configured on the service.

        Returns:
            Public WebUI and AstrBot version information.
        """

        def read_code_version() -> str | None:
            """Read the AstrBot code version from the package file.

            Returns:
                The version string from disk, or None when it is unavailable.
            """

            version_file = Path(get_astrbot_path()) / "astrbot" / "__init__.py"
            module = ast.parse(version_file.read_text(encoding="utf-8"))
            for statement in module.body:
                if not isinstance(statement, ast.Assign):
                    continue
                if not any(
                    isinstance(target, ast.Name) and target.id == "__version__"
                    for target in statement.targets
                ):
                    continue
                if isinstance(statement.value, ast.Constant) and isinstance(
                    statement.value.value,
                    str,
                ):
                    return statement.value.value.strip()
                return None
            return None

        dashboard_version = None
        try:
            dashboard_version = await get_dashboard_version(
                dashboard_static_folder
                if dashboard_static_folder is not None
                else self.dashboard_static_folder
            )
        except Exception as exc:
            logger.warning("Failed to read public WebUI version: %s", exc)

        code_version = None
        try:
            code_version = await asyncio.to_thread(read_code_version)
        except Exception as exc:
            logger.warning("Failed to read AstrBot code version from disk: %s", exc)

        return {
            "webui_version": dashboard_version,
            "astrbot_version": VERSION,
            "astrbot_code_version": code_version,
        }

    def get_start_time(self) -> dict:
        return {"start_time": self.core_lifecycle.start_time}

    async def get_storage_status(self) -> dict:
        try:
            return await asyncio.to_thread(self.storage_cleaner.get_status)
        except Exception as exc:
            logger.error("获取存储占用失败", exc_info=True)
            raise StatServiceError(
                "获取存储占用失败，请查看后端日志了解详情。"
            ) from exc

    async def cleanup_storage(self, target: str) -> dict:
        try:
            return await asyncio.to_thread(self.storage_cleaner.cleanup, target)
        except ValueError as exc:
            raise StatServiceError(str(exc)) from exc
        except Exception as exc:
            logger.error("清理存储失败", exc_info=True)
            raise StatServiceError("清理存储失败，请查看后端日志了解详情。") from exc

    async def get_stat(self, offset_sec: int) -> dict:
        try:
            now = int(time.time())
            start_time = now - offset_sec

            async with self.db_helper.get_db() as session:
                window_start = datetime.now() - timedelta(seconds=offset_sec)
                result = await session.execute(
                    select(PlatformStat)
                    .where(PlatformStat.timestamp >= window_start)
                    .order_by(col(PlatformStat.timestamp)),
                )
                # Convert to (epoch_seconds, count, platform_id) tuples once.
                rows = [
                    (int(r.timestamp.timestamp()), r.count, r.platform_id)
                    for r in result.scalars().all()
                ]
                total_messages = (
                    await session.execute(
                        select(func.coalesce(func.sum(PlatformStat.count), 0)),
                    )
                ).scalar_one()

            # Bucket message counts into hourly slots for the time series chart.
            message_time_based_stats = []
            idx = 0
            for bucket_end in range(start_time, now, 3600):
                cnt = 0
                while idx < len(rows) and rows[idx][0] < bucket_end:
                    cnt += rows[idx][1]
                    idx += 1
                message_time_based_stats.append([bucket_end, cnt])

            # Aggregate per-platform message counts within the window.
            per_platform: dict[str, int] = defaultdict(int)
            for _, count, platform_id in rows:
                per_platform[platform_id] += count
            platform_stats = [
                {
                    "name": platform_id,
                    "count": count,
                    "timestamp": int(window_start.timestamp()),
                }
                for platform_id, count in per_platform.items()
            ]

            cpu_percent = self._sample_cpu_percent()
            thread_count = threading.active_count()

            plugins = self.core_lifecycle.star_context.get_all_stars()
            plugin_info = []
            for plugin in plugins:
                info = {
                    "name": getattr(plugin, "name", plugin.__class__.__name__),
                    "version": getattr(plugin, "version", "1.0.0"),
                    "is_enabled": True,
                }
                plugin_info.append(info)

            running_time = self.get_running_time_components(
                int(time.time()) - self.core_lifecycle.start_time,
            )

            return {
                "platform": platform_stats,
                "message_count": total_messages,
                "platform_count": len(
                    self.core_lifecycle.platform_manager.get_insts(),
                ),
                "plugin_count": len(plugins),
                "plugins": plugin_info,
                "message_time_series": message_time_based_stats,
                "running": running_time,
                "memory": {
                    "process": self._process.memory_info().rss >> 20,
                    "system": psutil.virtual_memory().total >> 20,
                },
                "cpu_percent": cpu_percent,
                "thread_count": thread_count,
                "start_time": self.core_lifecycle.start_time,
            }
        except Exception as exc:
            logger.error(traceback.format_exc())
            raise StatServiceError(str(exc)) from exc

    @staticmethod
    def _ensure_aware_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def get_quota_cycle_bounds(
        now: datetime | None = None,
        *,
        reset_hour: int = 16,
        tz=None,
    ) -> tuple[datetime, datetime]:
        """Return the active ``[cycle_start, cycle_end)`` quota cycle window.

        Args:
            now: Reference timestamp. Naive values are interpreted in ``tz``
                (or local timezone when ``tz`` is omitted).
            reset_hour: Daily reset hour (0-23) in the cycle timezone.
            tz: Optional timezone override for computing cycle boundaries.

        Returns:
            Tuple of aware ``(cycle_start, cycle_end)`` datetimes.
        """
        if not 0 <= reset_hour <= 23:
            raise ValueError("reset_hour must be between 0 and 23")
        if tz is None:
            if now is not None and now.tzinfo is not None:
                cycle_tz = now.tzinfo
            else:
                cycle_tz = datetime.now().astimezone().tzinfo or timezone.utc
        else:
            cycle_tz = tz
        if now is None:
            ref = datetime.now(cycle_tz)
        elif now.tzinfo is None:
            ref = now.replace(tzinfo=cycle_tz)
        else:
            ref = now.astimezone(cycle_tz)
        cycle_start = ref.replace(
            hour=reset_hour, minute=0, second=0, microsecond=0
        )
        if ref < cycle_start:
            cycle_start -= timedelta(days=1)
        cycle_end = cycle_start + timedelta(days=1)
        return cycle_start, cycle_end

    @classmethod
    def summarize_quota_cycle(
        cls,
        records,
        *,
        now: datetime | None = None,
        reset_hour: int = 16,
        tz=None,
    ) -> dict:
        """Aggregate provider stat records within the active quota cycle.

        Each ``provider_stats`` row represents one internal agent run rather
        than raw upstream HTTP attempts. When records omit an explicit
        ``upstream_attempts`` field, the aggregated value stays ``None`` so
        agent runs are never misreported as upstream request counts.
        """
        cycle_start, cycle_end = cls.get_quota_cycle_bounds(
            now, reset_hour=reset_hour, tz=tz
        )
        cycle_tz = cycle_start.tzinfo or timezone.utc
        agent_runs = 0
        completed_runs = 0
        total_tokens = 0
        upstream_attempts_sum = 0
        upstream_attempts_known_runs = 0
        by_provider: dict[str, dict[str, int | None]] = {}

        def _get(record, key: str, default=None):
            if isinstance(record, dict):
                return record.get(key, default)
            return getattr(record, key, default)

        for record in records:
            created_at = _get(record, "created_at")
            if not isinstance(created_at, datetime):
                continue
            created_local = cls._ensure_aware_utc(created_at).astimezone(cycle_tz)
            if not (cycle_start <= created_local < cycle_end):
                continue
            provider_id = str(_get(record, "provider_id") or "unknown")
            token_total = (
                int(_get(record, "token_input_other", 0) or 0)
                + int(_get(record, "token_input_cached", 0) or 0)
                + int(_get(record, "token_output", 0) or 0)
            )
            agent_runs += 1
            if _get(record, "status") == "completed":
                completed_runs += 1
            total_tokens += token_total

            bucket = by_provider.setdefault(
                provider_id,
                {
                    "agent_runs": 0,
                    "total_tokens": 0,
                    "upstream_attempts": None,
                    "upstream_attempts_known_runs": 0,
                },
            )
            bucket["agent_runs"] = int(bucket["agent_runs"] or 0) + 1
            bucket["total_tokens"] = int(bucket["total_tokens"] or 0) + token_total

            raw_attempts = _get(record, "upstream_attempts")
            if isinstance(raw_attempts, int) and not isinstance(raw_attempts, bool):
                upstream_attempts_sum += raw_attempts
                upstream_attempts_known_runs += 1
                bucket["upstream_attempts"] = (
                    int(bucket["upstream_attempts"] or 0) + raw_attempts
                )
                bucket["upstream_attempts_known_runs"] = (
                    int(bucket["upstream_attempts_known_runs"] or 0) + 1
                )

        return {
            "cycle_start": cycle_start.isoformat(),
            "cycle_end": cycle_end.isoformat(),
            "reset_hour": reset_hour,
            "call_count_basis": "agent_runs",
            "agent_runs": agent_runs,
            "completed_runs": completed_runs,
            "total_tokens": total_tokens,
            "upstream_attempts": (
                upstream_attempts_sum if upstream_attempts_known_runs else None
            ),
            "upstream_attempts_known_runs": upstream_attempts_known_runs,
            "by_provider": by_provider,
        }

    _PROVIDER_TOKEN_STATS_TTL_SECONDS = 5.0

    async def get_provider_token_stats(self, days: int) -> dict:
        try:
            if days not in (1, 3, 7):
                days = 1

            local_tz = datetime.now().astimezone().tzinfo or timezone.utc
            now_local = datetime.now(local_tz)
            range_start_local = (now_local - timedelta(days=days)).replace(
                minute=0, second=0, microsecond=0
            )
            today_start_local = now_local.replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            query_start_local = min(range_start_local, today_start_local)
            query_start_utc = query_start_local.astimezone(timezone.utc)
            range_start_utc = range_start_local.astimezone(timezone.utc)
            today_start_utc = today_start_local.astimezone(timezone.utc)

            offset_sec = int((now_local.utcoffset() or timedelta(0)).total_seconds())
            start_offset_sec = int(
                (range_start_local.utcoffset() or timedelta(0)).total_seconds()
            )
            can_sql_group = offset_sec % 3600 == 0 and start_offset_sec % 3600 == 0
            cache_key = (
                days,
                int(range_start_local.timestamp()),
                int(today_start_local.timestamp()),
            )
            stats_cache = getattr(self, "_provider_token_stats_cache", None)
            if stats_cache is None:
                stats_cache = OrderedDict()
                self._provider_token_stats_cache = stats_cache

            grouped_rows = None
            records = None
            probe_sig: tuple[int, int | None] | None = None

            async with self.db_helper.get_db() as session:
                is_sqlite_session = False
                if isinstance(session, AsyncSession):
                    try:
                        bind = session.get_bind()
                        is_sqlite_session = (
                            getattr(getattr(bind, "dialect", None), "name", None)
                            == "sqlite"
                        )
                    except Exception:
                        is_sqlite_session = False
                if is_sqlite_session and can_sql_group:
                    probe = (
                        await session.execute(
                            select(
                                func.count(ProviderStat.id),
                                func.max(ProviderStat.id),
                            ).where(
                                ProviderStat.agent_type == "internal",
                                ProviderStat.created_at >= query_start_utc,
                            )
                        )
                    ).one()
                    probe_sig = (int(probe[0] or 0), probe[1])
                    cached = stats_cache.get(cache_key)
                    if (
                        cached is not None
                        and cached[1] == probe_sig
                        and (time.monotonic() - cached[0])
                        < self._PROVIDER_TOKEN_STATS_TTL_SECONDS
                    ):
                        if isinstance(stats_cache, OrderedDict):
                            stats_cache.move_to_end(cache_key)
                        return copy.deepcopy(cached[2])

                    token_expr = (
                        func.coalesce(ProviderStat.token_input_other, 0)
                        + func.coalesce(ProviderStat.token_input_cached, 0)
                        + func.coalesce(ProviderStat.token_output, 0)
                    )
                    utc_hour_expr = func.strftime(
                        "%Y-%m-%d %H:00:00", ProviderStat.created_at
                    )
                    in_range_expr = case(
                        (ProviderStat.created_at >= range_start_utc, 1), else_=0
                    )
                    in_today_expr = case(
                        (ProviderStat.created_at >= today_start_utc, 1), else_=0
                    )
                    completed_expr = case(
                        (ProviderStat.status == "completed", 1), else_=0
                    )
                    has_ttft_expr = case(
                        (ProviderStat.time_to_first_token > 0, 1), else_=0
                    )
                    ttft_val_expr = case(
                        (
                            ProviderStat.time_to_first_token > 0,
                            ProviderStat.time_to_first_token,
                        ),
                        else_=0.0,
                    )
                    has_dur_expr = case(
                        (ProviderStat.end_time > ProviderStat.start_time, 1), else_=0
                    )
                    dur_val_expr = case(
                        (
                            ProviderStat.end_time > ProviderStat.start_time,
                            ProviderStat.end_time - ProviderStat.start_time,
                        ),
                        else_=0.0,
                    )
                    dur_out_expr = case(
                        (
                            ProviderStat.end_time > ProviderStat.start_time,
                            ProviderStat.token_output,
                        ),
                        else_=0,
                    )
                    grouped_result = await session.execute(
                        select(
                            utc_hour_expr.label("utc_hour"),
                            in_range_expr.label("in_range"),
                            in_today_expr.label("in_today"),
                            ProviderStat.provider_id,
                            ProviderStat.provider_model,
                            ProviderStat.umo,
                            func.count(ProviderStat.id).label("call_cnt"),
                            func.sum(token_expr).label("token_sum"),
                            func.sum(completed_expr).label("completed_cnt"),
                            func.sum(ttft_val_expr).label("ttft_sum"),
                            func.sum(has_ttft_expr).label("ttft_cnt"),
                            func.sum(dur_val_expr).label("dur_sum"),
                            func.sum(has_dur_expr).label("dur_cnt"),
                            func.sum(dur_out_expr).label("dur_output_sum"),
                        )
                        .where(
                            ProviderStat.agent_type == "internal",
                            ProviderStat.created_at >= query_start_utc,
                        )
                        .group_by(
                            utc_hour_expr,
                            in_range_expr,
                            in_today_expr,
                            ProviderStat.provider_id,
                            ProviderStat.provider_model,
                            ProviderStat.umo,
                        )
                    )
                    grouped_rows = grouped_result.all()
                else:
                    result = await session.execute(
                        select(
                            ProviderStat.created_at,
                            ProviderStat.status,
                            ProviderStat.umo,
                            ProviderStat.provider_id,
                            ProviderStat.provider_model,
                            ProviderStat.token_input_other,
                            ProviderStat.token_input_cached,
                            ProviderStat.token_output,
                            ProviderStat.start_time,
                            ProviderStat.end_time,
                            ProviderStat.time_to_first_token,
                        )
                        .where(
                            ProviderStat.agent_type == "internal",
                            ProviderStat.created_at >= query_start_utc,
                        )
                        .order_by(col(ProviderStat.created_at).asc())
                    )
                    records = result.all()

            bucket_timestamps: list[int] = []
            bucket_cursor = range_start_local
            while bucket_cursor <= now_local:
                bucket_timestamps.append(int(bucket_cursor.timestamp() * 1000))
                bucket_cursor += timedelta(hours=1)

            trend_by_provider: dict[str, dict[int, int]] = defaultdict(
                lambda: defaultdict(int)
            )
            total_by_provider: dict[str, int] = defaultdict(int)
            total_by_umo: dict[str, int] = defaultdict(int)
            total_by_bucket: dict[int, int] = defaultdict(int)
            range_total_tokens = 0
            range_total_output_tokens = 0
            range_total_calls = 0
            range_success_calls = 0
            range_ttft_total_ms = 0.0
            range_ttft_samples = 0
            range_duration_total_ms = 0.0
            range_duration_samples = 0
            today_by_model: dict[str, int] = defaultdict(int)
            today_by_provider: dict[str, int] = defaultdict(int)
            today_total_tokens = 0
            today_total_calls = 0

            if grouped_rows is not None:
                hour_ts_cache: dict[str, int] = {}
                for row in grouped_rows:
                    utc_hour = row.utc_hour
                    if not utc_hour:
                        continue
                    bucket_ts = hour_ts_cache.get(utc_hour)
                    if bucket_ts is None:
                        dt_utc = datetime.strptime(
                            utc_hour, "%Y-%m-%d %H:%M:%S"
                        ).replace(tzinfo=timezone.utc)
                        bucket_local = dt_utc.astimezone(local_tz).replace(
                            minute=0, second=0, microsecond=0
                        )
                        bucket_ts = int(bucket_local.timestamp() * 1000)
                        hour_ts_cache[utc_hour] = bucket_ts
                    token_total = int(row.token_sum or 0)
                    calls = int(row.call_cnt or 0)
                    provider_id = row.provider_id or "unknown"
                    provider_model = row.provider_model or "Unknown"

                    if row.in_range:
                        trend_by_provider[provider_id][bucket_ts] += token_total
                        total_by_provider[provider_id] += token_total
                        total_by_umo[row.umo or "unknown"] += token_total
                        total_by_bucket[bucket_ts] += token_total
                        range_total_tokens += token_total
                        range_total_calls += calls
                        range_success_calls += int(row.completed_cnt or 0)
                        ttft_cnt = int(row.ttft_cnt or 0)
                        if ttft_cnt > 0:
                            range_ttft_total_ms += float(row.ttft_sum or 0.0) * 1000
                            range_ttft_samples += ttft_cnt
                        dur_cnt = int(row.dur_cnt or 0)
                        if dur_cnt > 0:
                            range_duration_total_ms += float(row.dur_sum or 0.0) * 1000
                            range_duration_samples += dur_cnt
                            range_total_output_tokens += int(row.dur_output_sum or 0)

                    if row.in_today:
                        today_total_calls += calls
                        today_total_tokens += token_total
                        today_by_model[provider_model] += token_total
                        today_by_provider[provider_id] += token_total
            else:
                for record in records or ():
                    created_at_utc = self._ensure_aware_utc(record.created_at)
                    created_at_local = created_at_utc.astimezone(local_tz)
                    token_total = (
                        record.token_input_other
                        + record.token_input_cached
                        + record.token_output
                    )
                    provider_id = record.provider_id or "unknown"
                    provider_model = record.provider_model or "Unknown"

                    if created_at_local >= range_start_local:
                        bucket_local = created_at_local.replace(
                            minute=0, second=0, microsecond=0
                        )
                        bucket_ts = int(bucket_local.timestamp() * 1000)
                        trend_by_provider[provider_id][bucket_ts] += token_total
                        total_by_provider[provider_id] += token_total
                        total_by_umo[record.umo or "unknown"] += token_total
                        total_by_bucket[bucket_ts] += token_total
                        range_total_tokens += token_total
                        range_total_calls += 1
                        if record.status == "completed":
                            range_success_calls += 1
                        if record.time_to_first_token > 0:
                            range_ttft_total_ms += record.time_to_first_token * 1000
                            range_ttft_samples += 1
                        if record.end_time > record.start_time:
                            range_duration_total_ms += (
                                record.end_time - record.start_time
                            ) * 1000
                            range_duration_samples += 1
                            range_total_output_tokens += record.token_output

                    if created_at_local >= today_start_local:
                        today_total_calls += 1
                        today_total_tokens += token_total
                        today_by_model[provider_model] += token_total
                        today_by_provider[provider_id] += token_total

            sorted_provider_ids = sorted(
                total_by_provider.keys(),
                key=lambda item: total_by_provider[item],
                reverse=True,
            )

            series = [
                {
                    "name": provider_id,
                    "data": [
                        [bucket_ts, trend_by_provider[provider_id].get(bucket_ts, 0)]
                        for bucket_ts in bucket_timestamps
                    ],
                    "total_tokens": total_by_provider[provider_id],
                }
                for provider_id in sorted_provider_ids
            ]

            total_series = [
                [bucket_ts, total_by_bucket.get(bucket_ts, 0)]
                for bucket_ts in bucket_timestamps
            ]

            today_by_model_data = [
                {"provider_model": model_name, "tokens": tokens}
                for model_name, tokens in sorted(
                    today_by_model.items(),
                    key=lambda item: item[1],
                    reverse=True,
                )
            ]
            today_by_provider_data = [
                {"provider_id": provider_id, "tokens": tokens}
                for provider_id, tokens in sorted(
                    today_by_provider.items(),
                    key=lambda item: item[1],
                    reverse=True,
                )
            ]
            range_by_provider_data = [
                {"provider_id": provider_id, "tokens": tokens}
                for provider_id, tokens in sorted(
                    total_by_provider.items(),
                    key=lambda item: item[1],
                    reverse=True,
                )
            ]
            platform_type_by_id = {"webchat": "webchat"}
            for platform_config in self.config.get("platform", []):
                platform_id = platform_config.get("id")
                platform_type = platform_config.get("type")
                if platform_id and platform_type:
                    platform_type_by_id[str(platform_id)] = str(platform_type)
            alias_map = build_umo_alias_map(
                await self.db_helper.get_umo_aliases(list(total_by_umo))
            )
            range_by_umo_data = []
            for umo, tokens in sorted(
                total_by_umo.items(),
                key=lambda item: item[1],
                reverse=True,
            ):
                alias_info = serialize_umo_alias(alias_map.get(umo), umo)
                range_by_umo_data.append(
                    {
                        "umo": umo,
                        "display_name": alias_info["display_name"],
                        "platform_type": platform_type_by_id.get(
                            umo.split(":", 1)[0],
                            umo.split(":", 1)[0],
                        ),
                        "tokens": tokens,
                    }
                )

            payload = {
                "days": days,
                "trend": {
                    "series": series,
                    "total_series": total_series,
                },
                "range_total_tokens": range_total_tokens,
                "range_total_calls": range_total_calls,
                "range_total_agent_runs": range_total_calls,
                "call_count_basis": "agent_runs",
                "range_avg_ttft_ms": (
                    range_ttft_total_ms / range_ttft_samples
                    if range_ttft_samples
                    else 0
                ),
                "range_avg_duration_ms": (
                    range_duration_total_ms / range_duration_samples
                    if range_duration_samples
                    else 0
                ),
                "range_avg_tpm": (
                    range_total_output_tokens / (range_duration_total_ms / 1000 / 60)
                    if range_duration_total_ms > 0
                    else 0
                ),
                "range_success_rate": (
                    range_success_calls / range_total_calls if range_total_calls else 0
                ),
                "range_by_provider": range_by_provider_data,
                "range_by_umo": range_by_umo_data,
                "today_total_tokens": today_total_tokens,
                "today_total_calls": today_total_calls,
                "today_total_agent_runs": today_total_calls,
                "today_by_model": today_by_model_data,
                "today_by_provider": today_by_provider_data,
            }
            if probe_sig is not None:
                stats_cache[cache_key] = (
                    time.monotonic(),
                    probe_sig,
                    copy.deepcopy(payload),
                )
                if isinstance(stats_cache, OrderedDict):
                    stats_cache.move_to_end(cache_key)
                    while len(stats_cache) > _PROVIDER_TOKEN_STATS_CACHE_MAX:
                        stats_cache.popitem(last=False)
                else:
                    while len(stats_cache) > _PROVIDER_TOKEN_STATS_CACHE_MAX:
                        stats_cache.pop(next(iter(stats_cache)))
            return payload
        except Exception as exc:
            logger.error(traceback.format_exc())
            raise StatServiceError(f"Error: {exc!s}") from exc

    async def test_ghproxy_connection(self, proxy_url: str | None) -> dict:
        try:
            target_url = "https://github.com/AstrBotDevs/AstrBot/raw/refs/heads/master/.python-version"
            # An empty proxy_url means "no acceleration", so GitHub is tested directly.
            normalized_proxy = (proxy_url or "").strip().rstrip("/")
            test_url = (
                f"{normalized_proxy}/{target_url}" if normalized_proxy else target_url
            )
            start_time = time.time()

            async with (
                public_http_session(use_env_proxy=True) as session,
                session.get(
                    test_url,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response,
            ):
                if response.status == 200:
                    end_time = time.time()
                    _ = await response.text()
                    return {
                        "latency": round((end_time - start_time) * 1000, 2),
                    }
                raise StatServiceError(f"Failed. Status code: {response.status}")
        except StatServiceError:
            raise
        except Exception as exc:
            logger.warning("Network check failed (%s)", type(exc).__name__)
            raise StatServiceError(
                f"Network check failed ({type(exc).__name__})"
            ) from exc

    async def test_pypi_index_connection(self, index_url: str | None) -> dict:
        """Check whether a PyPI index (mirror) answers requests.

        Only the response headers are awaited: a simple index page can be very
        large, so the body is never downloaded.

        Args:
            index_url: Base URL of the PyPI index, e.g.
                ``https://mirrors.aliyun.com/pypi/simple/``.

        Returns:
            A dict with the round trip latency in milliseconds.

        Raises:
            StatServiceError: If the URL is missing, malformed, or unreachable.
        """
        try:
            normalized_url = (index_url or "").strip().rstrip("/")
            if not normalized_url:
                raise StatServiceError("index_url is required")

            parsed = urlparse(normalized_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise StatServiceError("index_url must be a valid http(s) URL")

            start_time = time.time()
            async with (
                public_http_session(
                    use_env_proxy=True, trusted_mirror=self.config.get("pypi_index_url")
                ) as session,
                session.get(
                    f"{normalized_url}/",
                    # Some mirrors reject non-pip user agents, so mimic pip itself.
                    headers={"User-Agent": _PIP_USER_AGENT},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response,
            ):
                if response.status == 200:
                    end_time = time.time()
                    return {
                        "latency": round((end_time - start_time) * 1000, 2),
                    }
                raise StatServiceError(f"Failed. Status code: {response.status}")
        except StatServiceError:
            raise
        except Exception as exc:
            logger.warning("Network check failed (%s)", type(exc).__name__)
            raise StatServiceError(
                f"Network check failed ({type(exc).__name__})"
            ) from exc

    async def measure_pypi_index_speed(self, index_url: str | None) -> dict:
        """Download a real wheel from a PyPI index and report the throughput.

        The speed test pulls an actual package file, so the result reflects what
        ``pip install`` would experience instead of a bare round trip. Only the
        first few megabytes and seconds are sampled so slow mirrors answer fast.

        The package listing page is streamed with a hard byte budget, so a
        misbehaving mirror cannot push an unbounded page into memory.

        Args:
            index_url: Base URL of the PyPI index, e.g.
                ``https://mirrors.aliyun.com/pypi/simple/``.

        Returns:
            A dict with the throughput in MB/s, the sampled byte count, and the
            elapsed seconds.

        Raises:
            StatServiceError: If the URL is missing, malformed, or unreachable.
        """
        try:
            normalized_url = (index_url or "").strip().rstrip("/")
            if not normalized_url:
                raise StatServiceError("index_url is required")

            parsed = urlparse(normalized_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise StatServiceError("index_url must be a valid http(s) URL")

            async with public_http_session(
                use_env_proxy=True, trusted_mirror=self.config.get("pypi_index_url")
            ) as session:
                # pip ships a single platform independent wheel and every mirror
                # serves the same file, which keeps the numbers comparable.
                package_page_url = f"{normalized_url}/pip/"
                async with session.get(
                    package_page_url,
                    headers={"User-Agent": _PIP_USER_AGENT},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    if response.status != 200:
                        raise StatServiceError(
                            f"Failed. Status code: {response.status}"
                        )
                    # Stream the page and reject it as soon as it exceeds the
                    # budget, so an oversized or endless response cannot be
                    # buffered into memory first.
                    page_bytes = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        page_bytes += chunk
                        if len(page_bytes) > _PACKAGE_PAGE_MAX_BYTES:
                            raise StatServiceError(
                                "Package page from this index is too large "
                                f"(over {_PACKAGE_PAGE_MAX_BYTES // 1048576} MB)"
                            )
                    page = page_bytes.decode(
                        response.charset or "utf-8", errors="replace"
                    )

                class _AnchorHrefParser(HTMLParser):
                    """Collect ``href`` values of anchor tags from a simple index.

                    A real parser is used instead of a regex so that valid markup
                    with single quotes, unquoted values, or uppercase ``HREF``
                    is handled; tag and attribute names arrive lowercased.
                    """

                    def __init__(self) -> None:
                        super().__init__(convert_charrefs=True)
                        self.hrefs: list[str] = []

                    def handle_starttag(
                        self, tag: str, attrs: list[tuple[str, str | None]]
                    ) -> None:
                        if tag != "a":
                            return
                        for name, value in attrs:
                            if name == "href" and value:
                                self.hrefs.append(value)

                anchor_parser = _AnchorHrefParser()
                anchor_parser.feed(page)
                anchor_parser.close()

                wheels: list[tuple[Version, str]] = []
                for href in anchor_parser.hrefs:
                    # Simple indexes append a "#sha256=..." fragment.
                    href = href.split("#", 1)[0]
                    file_name = href.rsplit("/", 1)[-1]
                    suffix = "-py3-none-any.whl"
                    if not (
                        file_name.startswith("pip-") and file_name.endswith(suffix)
                    ):
                        continue
                    try:
                        version = Version(file_name[len("pip-") : -len(suffix)])
                    except InvalidVersion:
                        continue
                    wheels.append((version, urljoin(package_page_url, href)))

                if not wheels:
                    raise StatServiceError("No pip wheel found on this index")
                wheels.sort(key=lambda wheel: wheel[0])
                wheel_url = wheels[-1][1]

                start_time = time.time()
                received = 0
                async with session.get(
                    wheel_url,
                    headers={"User-Agent": _PIP_USER_AGENT},
                    timeout=aiohttp.ClientTimeout(total=_SPEED_SAMPLE_SECONDS + 5),
                ) as response:
                    if response.status != 200:
                        raise StatServiceError(
                            f"Failed. Status code: {response.status}"
                        )
                    async for chunk in response.content.iter_chunked(65536):
                        received += len(chunk)
                        if (
                            received >= _SPEED_SAMPLE_MAX_BYTES
                            or time.time() - start_time > _SPEED_SAMPLE_SECONDS
                        ):
                            break

            duration = time.time() - start_time
            if not received or duration <= 0:
                raise StatServiceError("No data received")
            return {
                "speed": round(received / 1048576 / duration, 2),
                "bytes": received,
                "duration": round(duration, 2),
            }
        except StatServiceError:
            raise
        except Exception as exc:
            logger.warning("Network check failed (%s)", type(exc).__name__)
            raise StatServiceError(
                f"Network check failed ({type(exc).__name__})"
            ) from exc

    async def measure_ghproxy_speed(self, proxy_url: str | None) -> dict:
        """Download a repository file through a GitHub proxy and report throughput.

        Args:
            proxy_url: Proxy prefix such as ``https://gh-proxy.com``; an empty
                value measures the direct route.

        Returns:
            A dict with the throughput in MB/s, the sampled byte count, and the
            elapsed seconds.

        Raises:
            StatServiceError: If the download fails.
        """
        try:
            normalized_proxy = (proxy_url or "").strip().rstrip("/")
            test_url = (
                f"{normalized_proxy}/{_GITHUB_SPEED_TARGET_URL}"
                if normalized_proxy
                else _GITHUB_SPEED_TARGET_URL
            )

            start_time = time.time()
            received = 0
            async with (
                public_http_session(use_env_proxy=True) as session,
                session.get(
                    test_url,
                    timeout=aiohttp.ClientTimeout(total=_SPEED_SAMPLE_SECONDS + 5),
                ) as response,
            ):
                if response.status != 200:
                    raise StatServiceError(f"Failed. Status code: {response.status}")
                async for chunk in response.content.iter_chunked(65536):
                    received += len(chunk)
                    if (
                        received >= _SPEED_SAMPLE_MAX_BYTES
                        or time.time() - start_time > _SPEED_SAMPLE_SECONDS
                    ):
                        break

            duration = time.time() - start_time
            if not received or duration <= 0:
                raise StatServiceError("No data received")
            return {
                "speed": round(received / 1048576 / duration, 2),
                "bytes": received,
                "duration": round(duration, 2),
            }
        except StatServiceError:
            raise
        except Exception as exc:
            logger.warning("Network check failed (%s)", type(exc).__name__)
            raise StatServiceError(
                f"Network check failed ({type(exc).__name__})"
            ) from exc

    def get_changelog(self, version: str | None) -> dict:
        try:
            if not version:
                raise StatServiceError("version parameter is required")

            version = version.lstrip("v")
            if not re.match(r"^[a-zA-Z0-9._-]+$", version):
                raise StatServiceError("Invalid version format")
            if ".." in version or "/" in version or "\\" in version:
                raise StatServiceError("Invalid version format")

            changelogs_dir = (Path(get_astrbot_path()) / "changelogs").resolve()
            changelog_path = (changelogs_dir / f"v{version}.md").resolve(strict=False)
            if not changelog_path.is_relative_to(changelogs_dir):
                logger.warning(
                    "Path traversal attempt detected: %s -> %s",
                    version,
                    changelog_path,
                )
                raise StatServiceError("Invalid version format")

            if not changelog_path.is_file():
                raise StatServiceError(f"Changelog for version {version} not found")

            content = changelog_path.read_text(encoding="utf-8")
            return {"content": content, "version": version}
        except StatServiceError:
            raise
        except Exception as exc:
            logger.error(traceback.format_exc())
            raise StatServiceError(f"Error: {exc!s}") from exc

    def list_changelog_versions(self) -> dict:
        try:
            changelogs_dir = Path(get_astrbot_path()) / "changelogs"
            if not changelogs_dir.exists():
                return {"versions": []}

            versions = []
            for path in changelogs_dir.iterdir():
                filename = path.name
                if filename.endswith(".md") and filename.startswith("v"):
                    version = filename[1:-3]
                    if re.match(r"^[a-zA-Z0-9._-]+$", version):
                        versions.append(version)

            versions.sort(
                key=cmp_to_key(
                    lambda v1, v2: VersionComparator.compare_version(v2, v1),
                ),
            )

            return {"versions": versions}
        except Exception as exc:
            logger.error(traceback.format_exc())
            raise StatServiceError(f"Error: {exc!s}") from exc

    def get_first_notice(self, locale: str | None) -> dict:
        try:
            locale = (locale or "").strip()
            if not re.match(r"^[A-Za-z0-9_-]*$", locale):
                locale = ""

            base_path = Path(get_astrbot_path())
            candidates: list[Path] = []

            if locale:
                candidates.append(base_path / f"FIRST_NOTICE.{locale}.md")
                if locale.lower().startswith("zh"):
                    candidates.append(base_path / "FIRST_NOTICE.md")
                    candidates.append(base_path / "FIRST_NOTICE.zh-CN.md")
                elif locale.lower().startswith("en"):
                    candidates.append(base_path / "FIRST_NOTICE.en-US.md")

            candidates.extend(
                [
                    base_path / "FIRST_NOTICE.md",
                    base_path / "FIRST_NOTICE.en-US.md",
                ],
            )

            for notice_path in candidates:
                if not notice_path.is_file():
                    continue
                content = notice_path.read_text(encoding="utf-8")
                if content.strip():
                    return {"content": content}

            return {"content": None}
        except Exception as exc:
            logger.error(traceback.format_exc())
            raise StatServiceError(f"Error: {exc!s}") from exc
