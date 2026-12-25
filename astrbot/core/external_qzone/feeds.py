"""Private continuation state under the original QQ-space source and HTTP owner."""

import asyncio
import hashlib
import json
import re

import httpx

from astrbot.core import logger

from .qzone_content import normalize_feed_page
from .qzone_protocol import QzoneError, QzoneProtocol

FEED_NAMESPACE = "qzone_feed"
_MAX_CONSECUTIVE_EMPTY_PAGES = 2


class _FeedAuthorizationChanged(Exception):
    """Internal signal when live source/settings authorization changes mid-read."""


class HostQzoneFeeds:
    """Consume exact feed entries without exposing or skipping upstream cursors."""

    def __init__(self, service):
        self.service = service

    async def list(
        self,
        event,
        *,
        target_uin=0,
        hostuin=0,
        limit=5,
        cursor="",
        scope="auto",
        prepare_media=True,
        _owner_context: dict | None = None,
    ):
        """Read the next bounded feed slice through the current shared host owners.

        Args:
            event: Actual admitted original tool or trusted configured event.
            target_uin: Explicit original target account, zero for automatic selection.
            hostuin: Original target compatibility alias.
            limit: Maximum primary entries to consume from this page.
            cursor: Opaque local handle returned by an authorized earlier feed read.
            scope: Original auto/self/profile choice, or explicit active feed.
            prepare_media: Core consumers can defer visuals to their actual model.

        Returns:
            A native source/image tool result with an opaque next-page handle.

        Raises:
            ValueError: Explicit arguments conflict or exceed current configuration.
        """
        service = self.service
        if (
            type(prepare_media) is not bool
            or not isinstance(scope, str)
            or scope
            not in {
                "auto",
                "active",
                "self",
                "profile",
            }
        ):
            raise ValueError("Invalid QQ-space feed scope")
        if (
            not isinstance(cursor, str)
            or cursor
            and not re.fullmatch(r"qzone-feed:[0-9a-f]{64}", cursor)
        ):
            raise ValueError(
                "QQ-space continuation requires an actual local feed handle"
            )
        maximum = service.configuration.get("max_feed_limit", 100)
        if (
            type(maximum) is not int
            or type(limit) is not int
            or not 1 <= limit <= maximum
        ):
            raise ValueError("QQ-space feed count exceeds current configuration")
        targets = set()
        for value in (target_uin, hostuin):
            if value in (None, 0, "", "0") and not isinstance(value, bool):
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (str, int))
                or not str(value).isascii()
                or not str(value).isdigit()
                or int(value) <= 0
            ):
                raise ValueError("Invalid QQ-space feed author")
            targets.add(str(int(value)))
        if len(targets) > 1:
            raise ValueError("Conflicting QQ-space feed authors")
        if not await service._authorize(event):
            return service._result({"state": "permission_denied"})
        if (
            service.sources.external_source_policies.get(FEED_NAMESPACE)
            is not service._policy
        ):
            return service._result({"state": "unavailable"})
        domain = service.context.companion.domain(event)
        configuration = json.dumps(
            dict(service.configuration), sort_keys=True, separators=(",", ":")
        )
        self_first_page = (
            scope == "self" and not cursor and not targets - {str(event.get_self_id())}
        )

        async def own_profile():
            if not self_first_page:
                return None
            result = await service._read(
                event,
                str(event.get_self_id()),
                count=limit,
                selected_detail=True,
                prepare_media=prepare_media,
                allow_archive=True,
            )
            body = json.loads(result.content[0].text)
            if body.get("state") == "permission_denied":
                return result
            if not body.get("posts"):
                return None
            if "pagination" not in body or "unavailable_items" not in body:
                posts_count = len(body.get("primary_source_ids", body.get("posts", [])))
                body.setdefault("unavailable_items", [])
                body.setdefault(
                    "pagination",
                    {
                        "scope": "self",
                        "author_id": str(event.get_self_id()),
                        "cursor": None,
                        "has_more": None,
                        "state": "complete",
                        "requested_count": limit,
                        "available_count": posts_count,
                        "range_complete": posts_count == limit,
                    },
                )
                result.content[0].text = json.dumps(
                    body, ensure_ascii=False, separators=(",", ":")
                )
            return result

        parent = None
        state = None
        if cursor:
            parent = await service.sources.read_external_source(
                event, FEED_NAMESPACE, cursor
            )
            if (
                parent.get("state") != "available"
                or parent["payload"].get("source_kind") != "qzone_feed_page"
            ):
                return service._result({"state": "permission_denied"})
            state = parent["payload"]
            mode, author = state["feed_scope"], state["author_id"]
            if scope not in {"auto", mode} or targets and targets != {author}:
                raise ValueError("QQ-space continuation belongs to another feed")
        else:
            if not targets and scope in {"auto", "profile"}:
                source = await service.sources.read(
                    event, str(event.message_obj.message_id)
                )
                if source.get("state") != "available":
                    return service._result({"state": "permission_denied"})
                targets = set(source.get("mentions", [])) - {str(event.get_self_id())}
                if len(targets) > 1:
                    return service._result({"state": "ambiguous_target"})
            mode = ("profile" if targets else "active") if scope == "auto" else scope
            if mode in {"active", "self"} and targets - {str(event.get_self_id())}:
                raise ValueError("QQ-space account feed cannot select another author")
            author = next(iter(targets), str(event.get_self_id()))

        async def permitted():
            """Recheck source, exact feed owner and current settings at each boundary."""
            if (
                not await service._authorize(event)
                or service.sources.external_source_policies.get(FEED_NAMESPACE)
                is not service._policy
                or configuration
                != json.dumps(
                    dict(service.configuration),
                    sort_keys=True,
                    separators=(",", ":"),
                )
            ):
                return False
            if parent is not None:
                current = await service.sources.read_external_source(
                    event, FEED_NAMESPACE, cursor
                )
                return (
                    current.get("state") == "available"
                    and current["revision"] == parent["revision"]
                )
            return True

        try:
            request = {
                "mode": mode,
                "author": author,
                "state": state,
                "parent": parent,
                "cursor": cursor,
                "limit": limit,
                "domain": domain,
            }

            key = (
                "feed_slice",
                hashlib.sha256(configuration.encode()).hexdigest(),
                str(event.message_obj.message_id),
                mode,
                author,
                cursor,
                limit,
            )
            # Only trusted non-group internal callers may receive minimal owner
            # attribution in memory; never attach owner flags to tool JSON output.
            internal_owner = (
                _owner_context
                if isinstance(_owner_context, dict) and not event.get_group_id()
                else None
            )
            consume_invoked = False

            async def _run_consume():
                nonlocal consume_invoked
                consume_invoked = True
                return await self._consume(
                    event, request, permitted, owner_context=internal_owner
                )

            async with service.reads.scope(domain):
                actual = json.loads(
                    await service.reads.read(domain, key, _run_consume)
                )
            if internal_owner is not None and not consume_invoked:
                internal_owner["attribution_available"] = False
                internal_owner["attribution_reason"] = "cache_hit_no_owner_slice"
            if not await permitted():
                return service._result({"state": "permission_denied"})
            if not actual["identifiers"]:
                if (fallback := await own_profile()) is not None:
                    return fallback
                if not await permitted():
                    return service._result({"state": "permission_denied"})
                return service._result(
                    {
                        "state": "partial" if actual["unavailable_items"] else "empty",
                        "posts": [],
                        "primary_source_ids": [],
                        "pagination": actual["pagination"],
                        "unavailable_items": actual["unavailable_items"],
                        **({"trace": actual["trace"]} if "trace" in actual else {}),
                    }
                )
            result = await service._view(
                event,
                tuple(actual["identifiers"]),
                primary_ids=tuple(actual["primary"]),
                prepare_media=prepare_media,
            )
            if not await permitted():
                return service._result({"state": "permission_denied"})
            body = json.loads(result.content[0].text)
            if body.get("state") == "available":
                body.update(
                    pagination=actual["pagination"],
                    unavailable_items=actual["unavailable_items"],
                    **({"trace": actual["trace"]} if "trace" in actual else {}),
                )
                if (
                    actual["unavailable_items"]
                    or not actual["pagination"]["range_complete"]
                ):
                    body["state"] = "partial"
                result.content[0].text = json.dumps(
                    body, ensure_ascii=False, separators=(",", ":")
                )
            return result
        except _FeedAuthorizationChanged:
            return service._result({"state": "permission_denied"})
        except QzoneError as error:
            raw_reason = str(error).strip()
            reason = (
                raw_reason
                if re.fullmatch(r"[a-z0-9_]{1,80}", raw_reason)
                else "qzone_feed_unavailable"
            )
            diagnostic = error.diagnostic if isinstance(error.diagnostic, dict) else {}
            detail_parts = []
            if error.code is not None:
                detail_parts.append(f"code={error.code}")
            if diagnostic.get("subcode") is not None:
                detail_parts.append(f"subcode={diagnostic['subcode']}")
            if diagnostic.get("http_status") is not None:
                detail_parts.append(f"http_status={diagnostic['http_status']}")
            detail = ", ".join(detail_parts)
            logger.warning(
                "QQ-space feed read failed (scope=%s, reason=%s%s)",
                mode,
                reason,
                f", {detail}" if detail else "",
            )
            if (fallback := await own_profile()) is not None:
                return fallback
            return service._result(
                {
                    "state": "unavailable",
                    "reason": reason,
                    "retry_allowed": False,
                    **({"detail": detail} if detail else {}),
                }
            )
        except httpx.HTTPError as error:
            logger.warning(
                "QQ-space feed transport error (scope=%s, error=%s)",
                mode,
                type(error).__name__,
            )
            if (fallback := await own_profile()) is not None:
                return fallback
            return service._result(
                {
                    "state": "unavailable",
                    "reason": "qzone_transport_error",
                    "retry_allowed": False,
                }
            )
        except (ValueError, TypeError, KeyError) as error:
            if not await permitted():
                return service._result({"state": "permission_denied"})
            logger.warning(
                "QQ-space feed processing error (scope=%s, error=%s)",
                mode,
                type(error).__name__,
            )
            if (fallback := await own_profile()) is not None:
                return fallback
            return service._result(
                {
                    "state": "unavailable",
                    "reason": "qzone_feed_unavailable",
                    "retry_allowed": False,
                }
            )

    async def _consume(
        self, event, request, permitted, *, owner_context: dict | None = None
    ):
        """Materialize one shared feed slice and its private continuation state.

        Args:
            event: Original source-bound event of the shared producer.
            request: Program-owned frozen route and previously authorized page state.
            permitted: Live source/settings/owner check shared with the output phase.

        Returns:
            Encoded exact post references, unavailable entries and public pagination.

        Raises:
            ValueError: The actual route or source access changes during preparation.
            QzoneError: The authenticated original page cannot be obtained.
        """
        service = self.service
        mode, author, state = request["mode"], request["author"], request["state"]
        parent, cursor = request["parent"], request["cursor"]
        limit, domain = request["limit"], request["domain"]
        pending = list(state["pending"]) if state is not None else []
        upstream = state["upstream_cursor"] if state is not None else ""
        has_more = state["has_more"] if state is not None else None
        visited = list(state["visited"]) if state is not None else []
        empty_streak = (
            state.get("empty_streak", 0)
            if isinstance(state, dict) and type(state.get("empty_streak")) is int
            else 0
        )
        upstream_stats = None
        fetched_upstream = False
        if not pending and (state is None or has_more is not False and upstream):
            if not await permitted():
                raise _FeedAuthorizationChanged("QQ-space feed authorization changed")
            account = await service.account(event)
            try:
                raw_page = await QzoneProtocol(service.client, account).feed_page(
                    mode, author_id=author, cursor=upstream
                )
            except QzoneError as error:
                if str(error) == "qzone_authentication_required":
                    service.reads.invalidate(domain, expected=account)
                raise
            page = normalize_feed_page(
                raw_page,
                preferred_cursor_keys=(
                    ("attach_info", "attachinfo", "attachInfo")
                    if mode == "active"
                    else ("res_attach",)
                ),
            )
            fetched_upstream = True
            upstream_stats = page.get("stats")
            visited.append(hashlib.sha256(upstream.encode()).hexdigest())
            pending, upstream, has_more = (
                page["items"],
                page["cursor"],
                page["has_more"],
            )
            empty_streak = 0 if pending else empty_streak + 1
        elif pending:
            empty_streak = 0
        pending_before = len(pending)
        selected, remaining = pending[:limit], pending[limit:]
        owner_status = (
            owner_context.get("owner_status", "unbound")
            if isinstance(owner_context, dict)
            else "unbound"
        )
        owner_id = (
            owner_context.get("owner_id")
            if isinstance(owner_context, dict) and owner_status == "resolved"
            else None
        )
        self_id = str(event.get_self_id())

        def _classify_author_match(entry: dict) -> str:
            """Minimal internal original-author check before detail reads."""
            if entry.get("state") != "available":
                return "unknown"
            author_val = entry.get("author_id")
            if not isinstance(author_val, str) or not author_val:
                return "unknown"
            if author_val == self_id:
                return "self"
            if owner_status != "resolved" or not isinstance(owner_id, str) or not owner_id:
                return "unknown"
            return "owner" if author_val == owner_id else "other"

        selected_owner_records: dict[int, dict] = {}
        unknown_author_seen = 0
        if isinstance(owner_context, dict):
            for entry in selected:
                match = _classify_author_match(entry)
                if match == "unknown":
                    unknown_author_seen += 1
                elif match == "owner":
                    selected_owner_records[entry["position"]] = {
                        "position": entry["position"],
                        "detail_state": "pending",
                        "reason": None,
                        "source_id": f"{entry['author_id']}/{entry['post_id']}",
                    }
        remaining_owner_count = 0
        if isinstance(owner_context, dict):
            for entry in remaining:
                match = _classify_author_match(entry)
                if match == "unknown":
                    unknown_author_seen += 1
                elif match == "owner":
                    remaining_owner_count += 1
        identifiers, primary, unavailable = [], [], []
        detail_counts = {
            "pending_before": pending_before,
            "selected": len(selected),
            "remaining": len(remaining),
            "fetched_upstream": fetched_upstream,
            "unexpected_author": 0,
            "permission_denied": 0,
            "empty_detail": 0,
            "business_rejected": 0,
            "auth_failed": 0,
            "detail_unavailable": 0,
            "repost_context_count": 0,
        }
        for start in range(0, len(selected), 4):
            batch, tasks = [], []
            try:
                for item in selected[start : start + 4]:
                    if not await permitted():
                        raise _FeedAuthorizationChanged(
                            "QQ-space feed source access changed"
                        )
                    if item["state"] != "available" or (
                        mode in {"self", "profile"} and item["author_id"] != author
                    ):
                        item_state = (
                            "unexpected_author"
                            if item["state"] == "available"
                            else item["state"]
                        )
                        if item_state == "unexpected_author":
                            detail_counts["unexpected_author"] += 1
                        owner_rec = selected_owner_records.get(item["position"])
                        if owner_rec is not None:
                            owner_rec["detail_state"] = item_state
                            owner_rec["reason"] = item_state
                        unavailable.append(
                            {
                                "position": item["position"],
                                "state": item_state,
                                **({"appid": item["appid"]} if "appid" in item else {}),
                            }
                        )
                        continue
                    batch.append(item)
                    tasks.append(
                        asyncio.create_task(
                            service._read(
                                event,
                                item["author_id"],
                                post_id=item["post_id"],
                                prepare_media=False,
                            )
                        )
                    )
                results = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            for item, result in zip(batch, results, strict=True):
                body = json.loads(result.content[0].text)
                identity = item["author_id"] + "/" + item["post_id"]
                if body.get("state") == "permission_denied":
                    detail_counts["permission_denied"] += 1
                    owner_rec = selected_owner_records.get(item["position"])
                    if owner_rec is not None:
                        owner_rec["detail_state"] = "permission_denied"
                        owner_rec["reason"] = "permission_denied"
                    unavailable.append(
                        {
                            "position": item["position"],
                            "state": "permission_denied",
                        }
                    )
                    continue
                if body.get("state") != "available" or body.get(
                    "primary_source_ids"
                ) != [identity]:
                    reason = body.get("reason")
                    if reason == "qzone_empty_detail":
                        detail_counts["empty_detail"] += 1
                    elif reason == "qzone_request_rejected":
                        detail_counts["business_rejected"] += 1
                    elif reason == "qzone_authentication_required":
                        detail_counts["auth_failed"] += 1
                    else:
                        detail_counts["detail_unavailable"] += 1
                    owner_rec = selected_owner_records.get(item["position"])
                    if owner_rec is not None:
                        owner_rec["detail_state"] = "detail_unavailable"
                        owner_rec["reason"] = reason or "detail_unavailable"
                    unavailable.append({
                        "position": item["position"],
                        "state": "detail_unavailable",
                        **(
                            {"reason": reason}
                            if reason
                            else {}
                        ),
                    })
                    continue
                owner_rec = selected_owner_records.get(item["position"])
                if owner_rec is not None:
                    owner_rec["detail_state"] = "available"
                    owner_rec["reason"] = None
                primary.append(identity)
                posts = body.get("posts", [])
                for post in posts:
                    if isinstance(post, dict):
                        if post.get("source_id") != identity:
                            detail_counts["repost_context_count"] += 1
                        identifiers.append(post["source_id"])
        unavailable.sort(key=lambda item: item["position"])
        raw_primary_count = len(primary)
        primary = list(dict.fromkeys(primary))
        detail_counts["duplicate_in_slice"] = max(0, raw_primary_count - len(primary))
        detail_counts["available_primary"] = len(primary)
        next_handle, pagination_state = (
            None,
            "unknown" if has_more is None and not upstream else "complete",
        )
        continuable = bool(remaining) or bool(upstream) and has_more is not False
        if (
            continuable
            and not remaining
            and hashlib.sha256(upstream.encode()).hexdigest() in visited
        ):
            continuable, pagination_state = False, "cyclic_cursor"
        elif (
            continuable
            and not remaining
            and fetched_upstream
            and pending_before == 0
            and empty_streak > _MAX_CONSECUTIVE_EMPTY_PAGES
        ):
            continuable, pagination_state = False, "empty_page_limit"
        if not remaining and has_more is True and not upstream:
            pagination_state = "missing_cursor"
        if continuable:
            step = (state.get("step", 0) if isinstance(state, dict) else 0) + 1
            initial_limit = (
                state.get("initial_limit", limit) if isinstance(state, dict) else limit
            )
            payload = {
                "source_kind": "qzone_feed_page",
                "sender_id": str(event.get_self_id()),
                "feed_scope": mode,
                "author_id": author,
                "step": step,
                "initial_limit": initial_limit,
                "pending": remaining,
                "upstream_cursor": upstream,
                "has_more": has_more,
                "visited": visited,
                "empty_streak": empty_streak,
                "origin": {"namespace": FEED_NAMESPACE},
                "dependencies": [
                    {
                        "namespace": FEED_NAMESPACE,
                        "source_id": cursor,
                        "revision": parent["revision"],
                    }
                ]
                if parent is not None
                else [],
            }
            slot_key = json.dumps(
                [domain, mode, author, initial_limit, step],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            next_handle = "qzone-feed:" + hashlib.sha256(slot_key.encode()).hexdigest()
            await service.sources.observe_external_source(
                event, FEED_NAMESPACE, next_handle, payload, immutable=False
            )
            pagination_state = "continuable"
        if isinstance(owner_context, dict):
            selected_list = [
                selected_owner_records[pos]
                for pos in sorted(selected_owner_records)
            ]
            owner_context["attribution_available"] = True
            owner_context["selected_owner_positions"] = selected_list
            owner_context["selected_owner_count"] = len(selected_list)
            owner_context["remaining_owner_count"] = remaining_owner_count
            owner_context["unknown_author_count"] = unknown_author_seen
            owner_context["owner_detail_unreadable_count"] = sum(
                1
                for rec in selected_list
                if rec["detail_state"] in {"detail_unavailable", "permission_denied"}
            )
            owner_context["page_owner_seen"] = (
                bool(selected_list) or remaining_owner_count > 0
            )
        return json.dumps(
            {
                "identifiers": list(dict.fromkeys(identifiers)),
                "primary": primary,
                "unavailable_items": unavailable,
                "pagination": {
                    "scope": mode,
                    "author_id": author,
                    "cursor": next_handle,
                    "has_more": True if remaining else has_more,
                    "state": pagination_state,
                    "requested_count": limit,
                    "available_count": len(primary),
                    "consumed_count": len(selected),
                    "empty_streak": empty_streak,
                    "range_complete": len(primary) == limit,
                },
                "trace": {
                    "upstream": upstream_stats,
                    "detail": detail_counts,
                },
            },
            separators=(",", ":"),
        )
