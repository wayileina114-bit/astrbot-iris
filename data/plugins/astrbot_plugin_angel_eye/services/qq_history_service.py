"""
Angel Eye 插件 - QQ 群聊历史服务
实现本地缓存优先 + 头部/尾部增量同步
"""

from __future__ import annotations

import asyncio
import time
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional, TYPE_CHECKING

from ..core.exceptions import ClientError
from ..core.formatter import format_message_blocks
from .history_repository import HistoryRepository, SyncState
from .rich_content_service import RichContentResolver

# 导入 logger
try:
    from astrbot.api import logger
except ImportError:
    from astrbot.api import logger

if TYPE_CHECKING:
    from astrbot.api import Bot


@dataclass
class FetchConfig:
    max_failures: int = 3
    server_call_delay: float = 0.1
    api_timeout_seconds: float = 15.0
    history_exhausted_no_progress_pages: int = 3
    default_hours: int = 24
    default_limit: int = 50
    max_limit: int = 500


@dataclass
class SyncResult:
    direction: str
    pages_fetched: int
    inserted_count: int
    stop_reason: str


@dataclass
class HistoryQueryResult:
    formatted_messages: List[str]
    total_in_range: int
    returned_count: int
    remaining_in_range: int
    query_start: int
    query_end: int
    covered_from: Optional[int]
    covered_to: Optional[int]
    coverage_status: str
    history_exhausted: bool
    stop_reasons: List[str]


class QQChatHistoryService:
    """QQ 群聊历史服务，实现本地缓存与增量同步。"""

    def __init__(self):
        self.self_id: Optional[str] = None
        self.config = FetchConfig()
        self.repo = HistoryRepository()
        self.rich_content_resolver = RichContentResolver()
        self._group_locks = weakref.WeakValueDictionary()
        self._head_windows = weakref.WeakKeyDictionary()
        self._unbridged_gaps: Dict[str, List[tuple[int, int]]] = {}
        # 仅接受当前协议端回包确认过的游标，不复用 NapCat 持久化序号。
        self._snowluma_history_cursors: Dict[tuple[int, str], int] = {}
        self._napcat_history_cursors: Dict[tuple[int, str], int] = {}
        # Stable message IDs keep failed resources from monopolizing each query.
        # Retain at most 64 IDs per scope and 128 recently used connection/groups.
        self._forward_index_rotation: Dict[tuple[int, str], List[str]] = {}
        # 协议端类型是连接的属性，一个 bot 只会是其中一种。识别结果留在内存里，
        # 不必每翻一页都去问一次 get_version_info。键用 bot 对象本身，随连接回收，
        # 不会因为 id 复用串到另一条连接上。
        self._snowluma_backends: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()

    async def _detect_snowluma_backend(self, bot: "Bot") -> bool:
        """识别协议端类型，按连接缓存。识别不出时不缓存，下次再问。"""
        cached = self._snowluma_backends.get(bot)
        if cached is not None:
            return cached
        try:
            timeout = float(getattr(getattr(self, "config", None), "api_timeout_seconds", 15.0))
            version = await asyncio.wait_for(
                bot.api.call_action("get_version_info"),
                timeout=timeout,
            )
        except Exception:
            # 探测暂时失败：这次判定不了，不写缓存。
            return False
        if isinstance(version, dict):
            version = version.get("data", version)
            if isinstance(version, dict) and version.get("app_name"):
                is_snowluma = "snowluma" in str(version["app_name"]).lower()
                self._snowluma_backends[bot] = is_snowluma
                return is_snowluma
        return False

    async def _call_repo(self, func, *args, **kwargs):
        if getattr(self.repo, "_lock", None) is not None:
            return await asyncio.to_thread(func, *args, **kwargs)
        return func(*args, **kwargs)

    async def get_messages(
        self,
        bot: "Bot",
        group_id: str,
        hours: Optional[int] = None,
        count: Optional[int] = None,
        filter_user_ids: Optional[List[int]] = None,
        keywords: Optional[List[str]] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: Optional[int] = None,
        slice_expr: Optional[str] = None,
    ) -> HistoryQueryResult:
        current_self_id = str(getattr(bot, "self_id", "") or "").strip() or None
        if current_self_id is None:
            if self.self_id is None:
                self.self_id = await self._initialize_self_id(bot)
            current_self_id = self.self_id
        elif self.self_id is None:
            self.self_id = current_self_id

        query_start, query_end, query_limit, query_offset, query_from_latest = self._normalize_query_params(
            hours=hours,
            count=count,
            start_time=start_time,
            end_time=end_time,
            limit=limit,
            slice_expr=slice_expr,
        )

        group_lock = self._group_locks.get(group_id)
        if group_lock is None:
            group_lock = asyncio.Lock()
            self._group_locks[group_id] = group_lock

        # 锁是用来排队的，不是用来拒绝的：并发进来的查询等前一个做完再继续，
        # 绝不因为锁被占用就失败。
        await group_lock.acquire()
        stop_reasons: List[str] = []
        rich_budget = [3]
        try:
            initial_state = await self._call_repo(self.repo.get_sync_state, group_id)
            logger.info(
                "AngelEye[query]: group=%s request=(%s,%s) coverage=(%s,%s) history_exhausted=%s",
                group_id,
                query_start,
                query_end,
                initial_state.covered_from,
                initial_state.covered_to,
                initial_state.history_exhausted,
            )
            head_result = await self._head_fill(bot, group_id, initial_state, query_start)
            # 网络拉不动就整体失败：一次查询要么给出完整答案，要么不给答案，
            # 不允许把拉了一半的结果交出去。
            if head_result.stop_reason == "failures":
                raise ClientError("网络通讯不佳")
            stop_reasons.append(f"head:{head_result.stop_reason}")
            logger.info("AngelEye[query]: group=%s head_stop=%s", group_id, head_result.stop_reason)

            was_exhausted = initial_state.history_exhausted
            state_after_head = await self._call_repo(
                self.repo.update_coverage_from_messages, group_id
            )
            if was_exhausted and not state_after_head.history_exhausted:
                await self._call_repo(
                    self.repo.upsert_sync_state,
                    group_id=group_id,
                    history_exhausted=True,
                )
                state_after_head = await self._call_repo(
                    self.repo.get_sync_state, group_id
                )
            needs_tail = state_after_head.covered_from is None or query_start < state_after_head.covered_from
            logger.info(
                "AngelEye[query]: group=%s needs_tail=%s reason=%s",
                group_id,
                needs_tail,
                "coverage_from_missing"
                if state_after_head.covered_from is None
                else f"request_start({query_start})vs_covered_from({state_after_head.covered_from})",
            )

            if needs_tail:
                tail_result = await self._tail_fill(bot, group_id, query_start, state_after_head)
                if tail_result.stop_reason == "failures":
                    raise ClientError("网络通讯不佳")
                stop_reasons.append(f"tail:{tail_result.stop_reason}")
                logger.info("AngelEye[query]: group=%s tail_stop=%s", group_id, tail_result.stop_reason)

            state_before_final = await self._call_repo(
                self.repo.get_sync_state, group_id
            )
            tail_exhausted = state_before_final.history_exhausted
            final_state = await self._call_repo(
                self.repo.update_coverage_from_messages, group_id
            )
            if (was_exhausted or tail_exhausted) and not final_state.history_exhausted:
                await self._call_repo(
                    self.repo.upsert_sync_state,
                    group_id=group_id,
                    history_exhausted=True,
                )
                final_state = await self._call_repo(
                    self.repo.get_sync_state, group_id
                )

            # 转发展开对所有查询生效：渲染层只看得到已入库的内容，不在这里
            # 补上，普通查询就只能看到一行「尚未展开」。
            pending = await self._call_repo(
                self.repo.pending_forward_messages,
                group_id, query_start, query_end, filter_user_ids, limit=64,
            )
            if pending:
                enriched = await self._index_pending_forwards(
                    bot, group_id, pending, rich_budget,
                )
                await self._call_repo(self.repo.update_enriched_messages, group_id, enriched)
                stop_reasons.append("forward:index_bounded")

            local_messages = await self._call_repo(
                self.repo.query_messages,
                group_id=group_id,
                start_time=query_start,
                end_time=query_end,
                keywords=keywords,
                user_ids=filter_user_ids,
                limit=query_limit,
                offset=query_offset,
                from_latest=query_from_latest,
            )
            total_in_range = await self._call_repo(
                self.repo.count_messages_in_range,
                group_id=group_id,
                start_time=query_start,
                end_time=query_end,
                keywords=keywords,
                user_ids=filter_user_ids,
            )
        finally:
            group_lock.release()

        local_messages = await self.rich_content_resolver.enrich_messages(
            bot, local_messages, scope=group_id, budget=rich_budget,
        )
        formatted_messages, returned_count = self._format_messages(
            local_messages, self_id=current_self_id
        )
        remaining_in_range = max(total_in_range - returned_count, 0)
        coverage_status = self._determine_coverage_status(
            query_start, query_end, final_state, group_id=group_id
        )
        if any(
            reason.split(":")[-1]
            in {"cursor_cycle", "cursor_missing", "cursor_stuck", "retention_cap"}
            for reason in stop_reasons
        ):
            coverage_status = "PARTIAL"

        logger.info(
            "AngelEye[query]: group_id=%s query_range=(%s,%s) covered_range=(%s,%s) coverage=%s "
            "hit=%s returned=%s remaining=%s stop_reasons=%s",
            group_id,
            query_start,
            query_end,
            final_state.covered_from,
            final_state.covered_to,
            coverage_status,
            total_in_range,
            returned_count,
            remaining_in_range,
            ",".join(stop_reasons) or "none",
        )

        return HistoryQueryResult(
            formatted_messages=formatted_messages,
            total_in_range=total_in_range,
            returned_count=returned_count,
            remaining_in_range=remaining_in_range,
            query_start=query_start,
            query_end=query_end,
            covered_from=final_state.covered_from,
            covered_to=final_state.covered_to,
            coverage_status=coverage_status,
            history_exhausted=final_state.history_exhausted,
            stop_reasons=stop_reasons,
        )

    def _connection_group(self, bot, group_id):
        """Invalidate cursors and rotation whenever the owning bot disappears."""
        owners = self.__dict__.setdefault("_connection_owners", {})
        identity = id(bot)

        def forget(bot_id):
            for name in (
                "_snowluma_history_cursors", "_napcat_history_cursors",
                "_forward_index_rotation",
            ):
                records = getattr(self, name, {})
                for key in tuple(records):
                    if key[0] == bot_id:
                        records.pop(key, None)

        owner = owners.get(identity)
        if owner is not None and owner() is not bot:
            forget(identity)
        if owner is None or owner() is not bot:
            try:
                owners[identity] = weakref.ref(bot)
            except TypeError:
                owners[identity] = lambda: bot
        if len(owners) > 64:
            expired = next(iter(owners))
            owners.pop(expired)
            forget(expired)
        return identity, str(group_id)

    async def _index_pending_forwards(self, bot, group_id, pending, budget):
        key = self._connection_group(bot, group_id) if hasattr(self, "_connection_group") else (id(bot), str(group_id))
        candidates = {str(message["message_id"]): message for message in pending}
        previous = self._forward_index_rotation.pop(key, [])
        queue = [message_id for message_id in previous if message_id in candidates]
        queue.extend(message_id for message_id in candidates if message_id not in queue)

        enriched = []
        attempted = 0
        for message_id in queue[:3]:
            if budget[0] <= 0:
                break
            enriched.extend(await self.rich_content_resolver.enrich_messages(
                bot, [candidates[message_id]], scope=group_id, budget=budget,
            ))
            attempted += 1

        self._forward_index_rotation[key] = queue[attempted:] + queue[:attempted]
        while len(self._forward_index_rotation) > 128:
            self._forward_index_rotation.pop(next(iter(self._forward_index_rotation)))
        return enriched

    async def _initialize_self_id(self, bot: "Bot") -> str:
        try:
            timeout = float(getattr(getattr(self, "config", None), "api_timeout_seconds", 15.0))
            login_info = await asyncio.wait_for(
                bot.api.call_action("get_login_info"),
                timeout=timeout,
            )
            return str(login_info.get("user_id"))
        except Exception as exc:
            logger.error("AngelEye[QQChatHistoryService]: 获取机器人ID失败: %s", exc)
            return "-1"

    def _normalize_query_params(
        self,
        hours: Optional[int],
        count: Optional[int],
        start_time: Optional[int],
        end_time: Optional[int],
        limit: Optional[int],
        slice_expr: Optional[str],
    ) -> tuple[int, int, int, int, bool]:
        now_ts = int(time.time())

        if end_time is None:
            end_time = now_ts
        else:
            end_time = min(int(end_time), now_ts)

        if start_time is None:
            if hours is not None:
                start_time = int((datetime.now() - timedelta(hours=float(hours))).timestamp())
            else:
                start_time = int((datetime.now() - timedelta(hours=self.config.default_hours)).timestamp())
        else:
            start_time = int(start_time)

        if start_time > end_time:
            raise ValueError("start_time 不能晚于 end_time")

        requested_limit = limit if limit is not None else count
        if requested_limit is None:
            requested_limit = self.config.default_limit
        query_limit = max(1, min(int(requested_limit), self.config.max_limit))

        slice_limit, slice_offset, from_latest = self._parse_slice_expr(slice_expr, query_limit)
        return start_time, end_time, slice_limit, slice_offset, from_latest

    def _parse_slice_expr(self, slice_expr: Optional[str], default_limit: int) -> tuple[int, int, bool]:
        if slice_expr is None:
            return default_limit, 0, False

        text = slice_expr.strip()
        if not text:
            raise ValueError("slice 不能为空")

        if text.isdigit():
            n = int(text)
            if n <= 0:
                raise ValueError("slice 数字必须 > 0")
            return min(n, self.config.max_limit), 0, True

        if ":" not in text:
            raise ValueError("slice 格式错误，支持 :N / N: / A:B / N")

        left, right = text.split(":", 1)
        left = left.strip()
        right = right.strip()

        if not left and not right:
            raise ValueError("slice 不能是 ':'")

        if not left:
            if not right.isdigit() or int(right) <= 0:
                raise ValueError("slice ':N' 中 N 必须为正整数")
            return min(int(right), self.config.max_limit), 0, True

        if not right:
            if not left.isdigit() or int(left) <= 0:
                raise ValueError("slice 'N:' 中 N 必须为正整数")
            return min(int(left), self.config.max_limit), 0, False

        if not left.isdigit() or not right.isdigit():
            raise ValueError("slice 'A:B' 中 A/B 必须为正整数")

        start_idx = int(left)
        end_idx = int(right)
        if start_idx <= 0 or end_idx <= 0:
            raise ValueError("slice 'A:B' 中 A/B 必须 > 0")
        if start_idx > end_idx:
            raise ValueError("slice 'A:B' 中 A 不能大于 B")

        length = end_idx - start_idx + 1
        return min(length, self.config.max_limit), start_idx - 1, False

    async def _head_fill(
        self,
        bot: "Bot",
        group_id: str,
        state: SyncState,
        target_start: int,
    ) -> SyncResult:
        cursor_id = 0
        pages_fetched = 0
        inserted_count = 0
        consecutive_failures = 0
        stop_reason = "caught_up"

        # A min/max range alone does not prove a continuous prefix. A cancelled
        # fill, previous retention pruning, or a disjoint warm cache can have holes.
        windows = self._head_windows.setdefault(bot, {})
        previous = windows.get(group_id)
        first_ids = frozenset()
        retained = self.repo.max_messages_per_group
        is_empty_cache = state.covered_to is None
        seen_cursors: set[int] = set()
        earliest_head_time: Optional[int] = None
        latest_head_time: Optional[int] = None
        gaps_map = getattr(self, "_unbridged_gaps", None)
        if gaps_map is None:
            gaps_map = {}
            self._unbridged_gaps = gaps_map

        while True:
            if cursor_id in seen_cursors:
                stop_reason = "cursor_cycle"
                break
            try:
                server_messages = await self._fetch_page(bot, group_id, cursor_id)
                consecutive_failures = 0
            except Exception as exc:
                consecutive_failures += 1
                logger.error("AngelEye[head]: 群 %s 拉取失败: %s", group_id, exc)
                if consecutive_failures >= self.config.max_failures:
                    stop_reason = "failures"
                    break
                await asyncio.sleep(1)
                continue

            seen_cursors.add(cursor_id)
            pages_fetched += 1
            if not server_messages:
                stop_reason = "empty"
                break

            page_min_time, page_max_time = self._get_page_time_range(server_messages)
            earliest_head_time = (
                page_min_time
                if earliest_head_time is None
                else min(earliest_head_time, page_min_time)
            )
            latest_head_time = (
                page_max_time
                if latest_head_time is None
                else max(latest_head_time, page_max_time)
            )

            insert_result = await self._call_repo(self.repo.insert_messages, group_id, server_messages)
            inserted_count += insert_result.inserted_count

            await self._call_repo(
                self.repo.upsert_sync_state,
                group_id=group_id,
                covered_from=page_min_time,
                covered_to=page_max_time,
            )

            page_ids = frozenset(
                str(item["message_id"])
                for item in server_messages
                if item.get("message_id") is not None
            )
            if pages_fetched == 1:
                first_ids = page_ids
            # An inclusive query can span multiple pages at the same second.
            # Stop only after crossing it, even with a nonempty cache.
            # Positive seconds only. Equal timestamps can straddle a page.
            if page_min_time < target_start or page_min_time == target_start == 1:
                windows.pop(group_id, None)
                if (
                    first_ids
                    and await self._call_repo(self.repo.count_messages, group_id)
                    < retained
                ):
                    windows[group_id] = (first_ids, page_min_time)
                    if len(windows) > 128:
                        windows.pop(next(iter(windows)))
                stop_reason = "target_reached"
                logger.info(
                    "AngelEye[head]: group=%s page=%s cursor=%s page_range=(%s,%s) inserted=%s "
                    "target_start=%s decision=stop:target_reached",
                    group_id,
                    pages_fetched,
                    cursor_id,
                    page_min_time,
                    page_max_time,
                    insert_result.inserted_count,
                    target_start,
                )
                break

            has_relevant_gap = any(
                gap_end > target_start and gap_start < page_min_time
                for gap_start, gap_end in gaps_map.get(group_id, ())
            )

            # A confirmed overlap may end an incremental read. When the caller
            # needs older pages, preserve the existing backend-specific tail path.
            if previous and page_ids.intersection(previous[0]) and not has_relevant_gap:
                if await self._call_repo(self.repo.count_messages, group_id) < retained:
                    if previous[1] < target_start:
                        windows[group_id] = (first_ids, previous[1])
                        stop_reason = "caught_up"
                        break
                else:
                    windows.pop(group_id, None)
                    previous = None

            # Once the retained window is full, older pages cannot survive pruning.
            if pages_fetched > 1 and inserted_count >= retained:
                windows.pop(group_id, None)
                stop_reason = "retention_cap"
                break

            if (
                insert_result.inserted_count == 0
                and state.covered_from is not None
                and target_start < state.covered_from
                and pages_fetched == 1
                and not has_relevant_gap
            ):
                stop_reason = "caught_up"
                logger.info(
                    "AngelEye[head]: group=%s page=%s cursor=%s page_range=(%s,%s) inserted=0 "
                    "target_start=%s empty_cache=%s decision=stop:caught_up",
                    group_id,
                    pages_fetched,
                    cursor_id,
                    page_min_time,
                    page_max_time,
                    target_start,
                    is_empty_cache,
                )
                break

            next_cursor = self.repo.extract_anchor(server_messages[0])
            if next_cursor is None:
                stop_reason = "cursor_missing"
                break
            if pages_fetched > 1 and next_cursor == cursor_id:
                stop_reason = "cursor_stuck"
                break
            logger.info(
                "AngelEye[head]: group=%s page=%s cursor=%s page_range=(%s,%s) inserted=%s "
                "target_start=%s decision=continue:next_cursor=%s",
                group_id,
                pages_fetched,
                cursor_id,
                page_min_time,
                page_max_time,
                insert_result.inserted_count,
                target_start,
                next_cursor,
            )
            cursor_id = next_cursor
            await asyncio.sleep(self.config.server_call_delay)

        if (
            stop_reason != "failures"
            and earliest_head_time is not None
            and latest_head_time is not None
        ):
            self._bridge_unbridged_gaps(group_id, earliest_head_time, latest_head_time)
            if (
                state.covered_to is not None
                and inserted_count > 0
                and earliest_head_time > state.covered_to
            ):
                gap = (state.covered_to, earliest_head_time)
                group_gaps = gaps_map.setdefault(group_id, [])
                if gap not in group_gaps:
                    group_gaps.append(gap)

        logger.info(
            "AngelEye[sync]: group_id=%s direction=head pages=%s inserted=%s stop=%s target_start=%s",
            group_id,
            pages_fetched,
            inserted_count,
            stop_reason,
            target_start,
        )
        return SyncResult(
            direction="head",
            pages_fetched=pages_fetched,
            inserted_count=inserted_count,
            stop_reason=stop_reason,
        )

    async def _tail_fill(
        self,
        bot: "Bot",
        group_id: str,
        target_start: int,
        state: SyncState,
    ) -> SyncResult:
        if state.history_exhausted:
            return SyncResult(direction="tail", pages_fetched=0, inserted_count=0, stop_reason="history_exhausted")

        call_repo = getattr(self, "_call_repo", None)

        async def _repo(func, *args, **kwargs):
            if call_repo is not None:
                return await call_repo(func, *args, **kwargs)
            if getattr(self.repo, "_lock", None) is not None:
                return await asyncio.to_thread(func, *args, **kwargs)
            return func(*args, **kwargs)

        cursor_id = state.oldest_seq
        if cursor_id is None:
            cursor_id = await _repo(self.repo.rebuild_oldest_seq_from_messages, group_id)
            if cursor_id is not None:
                await _repo(self.repo.upsert_sync_state, group_id=group_id, oldest_seq=cursor_id)

        if cursor_id is None:
            return SyncResult(direction="tail", pages_fetched=0, inserted_count=0, stop_reason="no_cursor")

        retention_cap = getattr(self.repo, "max_messages_per_group", None)
        if isinstance(retention_cap, int) and retention_cap > 0:
            cached_count = await _repo(self.repo.count_messages, group_id)
            if cached_count >= retention_cap:
                return SyncResult(direction="tail", pages_fetched=0, inserted_count=0, stop_reason="retention_cap")

        pages_fetched = 0
        inserted_count = 0
        consecutive_failures = 0
        stop_reason = "target_reached"

        seen_cursors: set[int] = set()
        earliest_tail_time: Optional[int] = None
        latest_tail_time: Optional[int] = None
        cursor_key = (
            self._connection_group(bot, group_id)
            if hasattr(self, "_connection_group")
            else (id(bot), str(group_id))
        )

        while True:
            was_anchored = bool(cursor_id) and (
                pages_fetched > 0
                or cursor_id == self._snowluma_history_cursors.get(cursor_key)
                or cursor_id == self._napcat_history_cursors.get(cursor_key)
            )
            try:
                server_messages = await self._fetch_page(bot, group_id, cursor_id)
                consecutive_failures = 0
            except Exception as exc:
                consecutive_failures += 1
                logger.error("AngelEye[tail]: 群 %s 拉取失败: %s", group_id, exc)
                if consecutive_failures >= self.config.max_failures:
                    stop_reason = "failures"
                    break
                await asyncio.sleep(1)
                continue

            pages_fetched += 1
            if not server_messages:
                stop_reason = "empty"
                if pages_fetched > 1 or was_anchored:
                    await _repo(
                        self.repo.upsert_sync_state,
                        group_id=group_id,
                        history_exhausted=True,
                    )
                break

            page_min_time, page_max_time = self._get_page_time_range(server_messages)
            earliest_tail_time = (
                page_min_time
                if earliest_tail_time is None
                else min(earliest_tail_time, page_min_time)
            )
            latest_tail_time = (
                page_max_time
                if latest_tail_time is None
                else max(latest_tail_time, page_max_time)
            )

            insert_result = await _repo(self.repo.insert_messages, group_id, server_messages)
            inserted_count += insert_result.inserted_count

            await _repo(
                self.repo.upsert_sync_state,
                group_id=group_id,
                oldest_seq=insert_result.page_oldest_anchor,
                covered_from=page_min_time,
                covered_to=page_max_time,
            )

            refreshed_state = await _repo(self.repo.get_sync_state, group_id)
            # Positive seconds only. Equal timestamps can straddle a page.
            if page_min_time < target_start or page_min_time == target_start == 1:
                stop_reason = "target_reached"
                logger.info(
                    "AngelEye[tail]: group=%s page=%s cursor=%s page_range=(%s,%s) inserted=%s "
                    "target_start=%s covered_from=%s decision=stop:target_reached",
                    group_id,
                    pages_fetched,
                    cursor_id,
                    page_min_time,
                    page_max_time,
                    insert_result.inserted_count,
                    target_start,
                    refreshed_state.covered_from,
                )
                break
            if isinstance(retention_cap, int) and retention_cap > 0:
                cached_count = await _repo(self.repo.count_messages, group_id)
                if cached_count >= retention_cap:
                    stop_reason = "retention_cap"
                    break

            # The requested cursor may have been replaced with 0 while the
            # connection reestablishes its anchor. Track only returned anchors.
            next_cursor = self.repo.extract_anchor(server_messages[0])
            if next_cursor is None:
                stop_reason = "cursor_stuck"
                break
            if next_cursor in seen_cursors:
                stop_reason = "cursor_cycle"
                break
            seen_cursors.add(next_cursor)
            logger.info(
                "AngelEye[tail]: group=%s page=%s cursor=%s page_range=(%s,%s) inserted=%s "
                "target_start=%s decision=continue:next_cursor=%s",
                group_id,
                pages_fetched,
                cursor_id,
                page_min_time,
                page_max_time,
                insert_result.inserted_count,
                target_start,
                next_cursor,
            )
            cursor_id = next_cursor
            await asyncio.sleep(self.config.server_call_delay)

        bridge_gaps = getattr(self, "_bridge_unbridged_gaps", None)
        if (
            bridge_gaps is not None
            and stop_reason != "failures"
            and earliest_tail_time is not None
            and latest_tail_time is not None
        ):
            bridge_gaps(group_id, earliest_tail_time, latest_tail_time)

        logger.info(
            "AngelEye[sync]: group_id=%s direction=tail pages=%s inserted=%s stop=%s target_start=%s",
            group_id,
            pages_fetched,
            inserted_count,
            stop_reason,
            target_start,
        )
        return SyncResult(
            direction="tail",
            pages_fetched=pages_fetched,
            inserted_count=inserted_count,
            stop_reason=stop_reason,
        )

    async def _fetch_page(self, bot: "Bot", group_id: str, cursor_id: int) -> List[Dict]:
        cursor_key = (
            self._connection_group(bot, group_id)
            if hasattr(self, "_connection_group")
            else (id(bot), str(group_id))
        )
        is_snowluma = await self._detect_snowluma_backend(bot)

        payload = {
            "group_id": int(group_id),
        }
        if is_snowluma:
            # 存量 oldest_seq 可能属于 NapCat，必须从最新页重新取得 SnowLuma 锚点。
            known_cursor = self._snowluma_history_cursors.get(cursor_key)
            payload.update(
                message_id=int(cursor_id) if cursor_id == known_cursor else 0,
                reverse_order=True,
            )
        else:
            self._snowluma_history_cursors.pop(cursor_key, None)
            known_cursor = self._napcat_history_cursors.get(cursor_key)
            payload.update(
                message_seq=int(cursor_id) if cursor_id == known_cursor else 0,
                reverseOrder=True,
            )
        timeout = float(getattr(getattr(self, "config", None), "api_timeout_seconds", 15.0))
        result = await asyncio.wait_for(
            bot.api.call_action("get_group_msg_history", **payload),
            timeout=timeout,
        )
        if not result or "messages" not in result:
            raise ValueError(f"API返回无效结果: {result}")
        messages = result.get("messages", [])
        if not isinstance(messages, list):
            raise ValueError(f"API返回 messages 非列表: {type(messages)}")
        if not is_snowluma and messages:
            next_cursor = self.repo.extract_anchor(messages[0])
            if next_cursor is not None:
                self._napcat_history_cursors[cursor_key] = next_cursor
        if is_snowluma:
            self._napcat_history_cursors.pop(cursor_key, None)
        if is_snowluma and messages:
            messages = [dict(message, _history_backend="snowluma") for message in messages]
            next_cursor = self.repo.extract_anchor(messages[0])
            if next_cursor is None:
                raise ValueError("SnowLuma 历史回包缺少有效 message_id 游标")
            self._snowluma_history_cursors[cursor_key] = next_cursor
        return messages

    def _bridge_unbridged_gaps(
        self, group_id: str, span_min: int, span_max: int
    ) -> None:
        """Trim or clear unbridged middle-gap intervals covered by a fetch span."""
        gaps_map = getattr(self, "_unbridged_gaps", None)
        if not gaps_map:
            return
        existing = gaps_map.get(group_id)
        if not existing:
            return
        remaining: List[tuple[int, int]] = []
        for gap_start, gap_end in existing:
            if span_min <= gap_start and span_max >= gap_end:
                continue
            if span_min <= gap_start < span_max < gap_end:
                remaining.append((span_max, gap_end))
            elif gap_start < span_min < gap_end <= span_max:
                remaining.append((gap_start, span_min))
            elif gap_start < span_min <= span_max < gap_end:
                remaining.append((gap_start, span_min))
                remaining.append((span_max, gap_end))
            else:
                remaining.append((gap_start, gap_end))
        if remaining:
            gaps_map[group_id] = remaining
        else:
            gaps_map.pop(group_id, None)

    def _determine_coverage_status(
        self,
        query_start: int,
        query_end: int,
        state: SyncState,
        *,
        group_id: Optional[str] = None,
    ) -> str:
        if group_id is not None:
            for gap_start, gap_end in getattr(self, "_unbridged_gaps", {}).get(
                group_id, ()
            ):
                if query_start < gap_end and query_end > gap_start:
                    return "PARTIAL"
        if state.covered_from is None or state.covered_to is None:
            return "PARTIAL"
        if query_end <= state.covered_to and (
            query_start >= state.covered_from or state.history_exhausted
        ):
            return "FULL"
        return "PARTIAL"

    def _format_messages(
        self, messages: List[Dict], *, self_id: Optional[str] = None
    ) -> tuple[List[str], int]:
        try:
            effective_self_id = self_id if self_id is not None else self.self_id
            return format_message_blocks(messages, effective_self_id)
        except Exception as exc:
            logger.warning("AngelEye: 格式化消息失败: %s", exc)
            return [], 0

    def close(self) -> None:
        self.repo.close()

    @staticmethod
    def _get_page_time_range(messages: List[Dict]) -> tuple[int, int]:
        times = [int(m.get("time", 0) or 0) for m in messages]
        times = [t for t in times if t > 0]
        if not times:
            now_ts = int(time.time())
            return now_ts, now_ts
        return min(times), max(times)
