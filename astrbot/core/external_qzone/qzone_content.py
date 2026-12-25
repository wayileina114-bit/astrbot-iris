"""Explicit publisher, original-author, comment and image attribution for QQ-space."""

import json
import math
import re
from urllib.parse import urlsplit

from astrbot.core import logger


class QzoneEmptyDetailError(ValueError):
    """Mobile detail returned matching post identity with no readable text or attachment."""


_UNATTACHED_COMMENT_PARENT = "__unattached__"


_PHOTO_URL_KEYS = (
    "original_url",
    "originalUrl",
    "origin_url",
    "originUrl",
    "url3",
    "url2",
    "url1",
    "url",
    "bigurl",
    "pic_url",
    "picUrl",
    "custom_url",
    "customUrl",
    "smallurl",
)


def _extract_photo_uri(photo: dict) -> str | None:
    """Return the highest-priority valid photo URL string from a Qzone photo dict."""
    for key in _PHOTO_URL_KEYS:
        value = photo.get(key)
        if isinstance(value, str) and value.strip():
            return value
    photourl = photo.get("photourl")
    if isinstance(photourl, dict):
        ordered_keys = ("0", "11", "1", "2", "3", *photourl.keys())
        seen = set()
        for key in ordered_keys:
            if key in seen:
                continue
            seen.add(key)
            entry = photourl.get(key)
            candidate = (
                entry
                if isinstance(entry, str)
                else entry.get("url")
                if isinstance(entry, dict)
                else None
            )
            if isinstance(candidate, str) and candidate.strip():
                return candidate
    elif isinstance(photourl, str) and photourl.strip():
        return photourl
    return None


def _is_truthy_flag(value):
    """Parse QQ-space boolean/numeric/string flags without treating '0' as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"", "0", "false", "no", "off", "none", "null"}:
            return False
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized.isascii() and normalized.isdigit():
            return int(normalized) != 0
    return False


def _parse_has_more(value):
    """Coerce QQ-space has-more declarations, degrading unknown values to None."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value in (0, 1):
            return bool(value)
        return None
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes"}:
            return True
        if lowered in {"0", "false", "no"}:
            return False
    return None


def _extract_rt_text(rt_con):
    """Extract plain text from string, dict, or list rt_con payloads."""
    if isinstance(rt_con, str):
        return rt_con
    if isinstance(rt_con, dict):
        if isinstance(rt_con.get("content"), str):
            return rt_con["content"]
        conlist = rt_con.get("conlist")
        if isinstance(conlist, list):
            parts = []
            for item in conlist:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    piece = item.get("con")
                    if not isinstance(piece, str):
                        piece = item.get("text")
                    if isinstance(piece, str):
                        parts.append(piece)
            return "".join(parts)
        return ""
    if isinstance(rt_con, list):
        parts = []
        for item in rt_con:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                piece = item.get("con")
                if not isinstance(piece, str):
                    piece = item.get("text")
                if isinstance(piece, str):
                    parts.append(piece)
        return "".join(parts)
    return ""


def normalize_feed_page(raw, *, preferred_cursor_keys=(), expected_fid=None):
    """Resolve protocol identities before any feed item is read as a full post.

    Args:
        raw: Complete original JSON response, not scraped names or model output.

    Returns:
        Ordered exact primary identities or explicit unsupported items, plus the
        private upstream continuation and its actual has-more declaration.

    Raises:
        ValueError: A container, entry or continuation has an invalid shape.
    """
    if not isinstance(raw, dict):
        raise ValueError("QQ-space feed page must be an object")
    page, parents, field = raw, [], None
    for _depth in range(4):
        fields = [
            key
            for key in (
                "vFeeds",
                "vfeeds",
                "msglist",
                "feeds",
                "feedlist",
                "feedList",
                "data",
            )
            if key in page and (key != "data" or isinstance(page[key], list))
        ]
        if fields:
            field = fields[0]
            non_null_lists = [page[key] for key in fields if isinstance(page[key], list)]
            if any(page[key] is not None and not isinstance(page[key], list) for key in fields):
                raise ValueError("QQ-space feed entries are invalid or conflicting")
            if non_null_lists:
                first_list = non_null_lists[0]
                if any(other != first_list for other in non_null_lists[1:]):
                    raise ValueError("QQ-space feed entries are invalid or conflicting")
                page = {**page, field: first_list}
            else:
                # QZone commonly returns {"code": 0, "msglist": null} or {"vFeeds": null} for empty pages.
                page = {**page, field: []}
            break
        nested = next(
            (
                page[key]
                for key in ("feedpage", "main", "data")
                if isinstance(page.get(key), dict)
            ),
            None,
        )
        if nested is None:
            break
        parents.append(page)
        page = nested
    if field is None:
        raise ValueError("QQ-space feed page has no known entry list")
    cursor, has_more = "", None
    default_cursor_keys = (
        "attachinfo",
        "attach_info",
        "attachInfo",
        "externparam",
        "res_attach",
        "attach",
    )
    cursor_keys = tuple(dict.fromkeys((*preferred_cursor_keys, *default_cursor_keys)))
    generic_cursor_keys = {"attach", "externparam"}
    for source in (page, *reversed(parents)):
        found_cursor = False
        for key in cursor_keys:
            if key not in source:
                continue
            raw_cursor = source[key]
            if raw_cursor is None:
                cursor = ""
                found_cursor = True
                break
            if not isinstance(raw_cursor, str):
                if key in generic_cursor_keys:
                    continue
                raise ValueError("QQ-space feed continuation is invalid")
            if len(raw_cursor) > 65536 or any(ord(char) < 32 for char in raw_cursor):
                raise ValueError("QQ-space feed continuation is invalid")
            cursor = raw_cursor
            found_cursor = True
            break
        if found_cursor:
            break
    for source in (page, *reversed(parents)):
        for key in ("hasmore", "hasMore", "hasMoreFeeds", "has_more"):
            if key in source:
                has_more = _parse_has_more(source[key])
                break
        else:
            continue
        break
    items = []
    for position, entry in enumerate(page[field]):
        if not isinstance(entry, dict):
            raise ValueError("QQ-space feed item must be an object")
        structures = [entry]
        for key in ("userinfo", "cell_userinfo", "cellUserInfo", "user"):
            nested = entry.get(key)
            if isinstance(nested, dict):
                structures.append(nested)
                nested_user = nested.get("user")
                if key != "user" and isinstance(nested_user, dict):
                    structures.append(nested_user)
        actors = set()
        for actor_keys in (
            ("uin",),
            ("opuin", "owneruin", "ownerUin", "fuin"),
            ("hostuin", "hostUin"),
        ):
            actors = {
                str(int(str(source[key])))
                for source in structures
                for key in actor_keys
                if isinstance(source.get(key), (str, int))
                and not isinstance(source[key], bool)
                and str(source[key]).isascii()
                and str(source[key]).isdigit()
                and int(str(source[key])) > 0
            }
            if actors:
                break
        explicit_identifiers = {
            entry[key]
            for key in ("fid", "tid", "cellid")
            if isinstance(entry.get(key), str) and entry[key]
        }
        metadata = [entry]
        metadata.extend(
            entry[key]
            for key in (
                "id",
                "cell_id",
                "cellId",
                "common",
                "comm",
                "cell_comm",
                "cellComm",
            )
            if isinstance(entry.get(key), dict)
        )
        explicit_identifiers.update(
            source["cellid"]
            for source in metadata[1:]
            if isinstance(source.get("cellid"), str) and source["cellid"]
        )
        identifiers = set(explicit_identifiers)
        ugckey_identifiers = set()
        applications = {
            int(str(source["appid"]))
            for source in metadata
            if isinstance(source.get("appid"), (str, int))
            and not isinstance(source["appid"], bool)
            and str(source["appid"]).isascii()
            and str(source["appid"]).isdigit()
        }
        for source in metadata:
            for key in ("ugcrightkey", "ugckey", "key"):
                value = source.get(key)
                compound = (
                    re.fullmatch(
                        r"([1-9][0-9]*)_([0-9]+)_([^_]+)(?:_[0-9A-Za-z]*|__[0-9A-Za-z]*)?",
                        value,
                    )
                    if isinstance(value, str)
                    else None
                )
                if compound:
                    actors.add(compound[1])
                    applications.add(int(compound[2]))
                    identifiers.add(compound[3])
                    ugckey_identifiers.add(compound[3])
        if (
            isinstance(expected_fid, str)
            and expected_fid
            and expected_fid in identifiers
        ):
            identifiers = {expected_fid}
        elif (
            len(identifiers) > 1
            and len(ugckey_identifiers) == 1
            and next(iter(ugckey_identifiers)) in explicit_identifiers
        ):
            identifiers = set(ugckey_identifiers)
        if not applications and field == "msglist":
            applications.add(311)
        if len(actors) != 1 or len(identifiers) != 1 or len(applications) > 1:
            items.append({"position": position, "state": "invalid_identity"})
        elif applications != {311}:
            items.append(
                {
                    "position": position,
                    "state": "unsupported_application",
                    "appid": next(iter(applications), None),
                }
            )
        else:
            items.append(
                {
                    "position": position,
                    "state": "available",
                    "appid": 311,
                    "author_id": next(iter(actors)),
                    "post_id": next(iter(identifiers)),
                }
            )
    # Compute content-free upstream funnel counters using temporary local sets.
    seen_authors = set()
    unknown_author_count = 0
    invalid_identity_count = 0
    unsupported_application_count = 0
    available_count = 0
    for item in items:
        state = item["state"]
        if state == "available":
            available_count += 1
            seen_authors.add(item["author_id"])
        elif state == "invalid_identity":
            invalid_identity_count += 1
            unknown_author_count += 1
        elif state == "unsupported_application":
            unsupported_application_count += 1
            unknown_author_count += 1
    stats = {
        "feed_field": field,
        "raw_count": len(items),
        "available_count": available_count,
        "unique_author_count": len(seen_authors),
        "unknown_author_count": unknown_author_count,
        "invalid_identity_count": invalid_identity_count,
        "unsupported_application_count": unsupported_application_count,
        "has_cursor": bool(cursor),
        "has_more": has_more,
    }
    return {"items": items, "cursor": cursor, "has_more": has_more, "stats": stats}


def _coerce_unix_seconds(value) -> float | None:
    """Parse a finite positive Unix timestamp (seconds or ms), rejecting bools."""
    if value in (None, "") or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float, str)):
        return None
    try:
        ts = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(ts) or ts <= 0:
        return None
    return ts / 1000.0 if ts >= 100_000_000_000 else ts


def _coerce_nonneg_int(value) -> int:
    """Return a non-negative non-bool integer, defaulting to 0."""
    return value if type(value) is int and value >= 0 else 0


def classify_confirmed_own_post_job(
    request_json,
    receipt_json,
    acknowledged_at,
    *,
    author_id,
    require_author: bool = False,
    max_timestamp: float | None = None,
) -> dict | None:
    """Validate and extract a confirmed own-account publish or delete job record.

    Shared pure filter used by both local own-post archive projection and
    autonomous life recent-post digests so malformed rows, unverified authors,
    future timestamps, and unconfirmed media never leak across consumers.

    Args:
        request_json: Raw JSON string (or mapping) from ExternalActionJob.request.
        receipt_json: Raw JSON string (or mapping/None) from ExternalActionJob.receipt.
        acknowledged_at: Local acknowledgement timestamp (ExternalActionJob.updated_at).
        author_id: Expected bound bot QQ account identifier.
        require_author: When True, reject receipts that omit author_id.
        max_timestamp: Optional upper Unix-second bound to drop future timestamps.

    Returns:
        Normalized metadata dict for a valid confirmed publish/delete job, or None.
    """
    if isinstance(author_id, bool) or author_id in (None, ""):
        return None
    expected_author = str(author_id).strip()
    if not re.fullmatch(r"[1-9][0-9]*", expected_author):
        return None
    try:
        request = (
            json.loads(request_json)
            if isinstance(request_json, str)
            else request_json
        )
    except (TypeError, ValueError):
        return None
    if not isinstance(request, dict):
        return None
    operation = request.get("operation")
    if operation not in {"publish", "delete"}:
        return None
    try:
        receipt = (
            json.loads(receipt_json)
            if isinstance(receipt_json, str) and receipt_json.strip()
            else ({} if receipt_json in (None, "") else receipt_json)
        )
    except (TypeError, ValueError):
        return None
    if not isinstance(receipt, dict):
        return None
    if "state" in receipt and receipt["state"] != "acknowledged":
        return None
    if "operation" in receipt and receipt["operation"] != operation:
        return None
    post_id = receipt.get("post_id")
    if (
        not isinstance(post_id, str)
        or not post_id.strip()
        or post_id.strip() == "0"
    ):
        return None
    post_id = post_id.strip()
    if "author_id" in receipt:
        raw_author = receipt["author_id"]
        if isinstance(raw_author, bool) or not isinstance(raw_author, (str, int)):
            return None
        if str(raw_author).strip() != expected_author:
            return None
    elif require_author:
        return None
    ack_ts = _coerce_unix_seconds(acknowledged_at)
    if receipt.get("publication_time_source") == "qzone":
        platform_ts = None
        for key in (
            "published_at",
            "publish_time",
            "created_time",
            "created_at",
            "abstime",
        ):
            platform_ts = _coerce_unix_seconds(receipt.get(key))
            if platform_ts is not None:
                break
        if platform_ts is not None:
            occurred_at = platform_ts
            time_source = "qzone"
        else:
            occurred_at = _coerce_unix_seconds(receipt.get("published_at")) or ack_ts
            time_source = "local_acknowledgement"
    else:
        occurred_at = _coerce_unix_seconds(receipt.get("published_at")) or ack_ts
        time_source = "local_acknowledgement"
    if occurred_at is None:
        return None
    if max_timestamp is not None and occurred_at > max_timestamp:
        return None
    if operation == "publish":
        if "text" in receipt:
            if not isinstance(receipt["text"], str):
                return None
            post_text = receipt["text"]
        else:
            raw_text = request.get("text", "")
            if not isinstance(raw_text, str):
                return None
            post_text = raw_text
    else:
        post_text = ""
    image_count = _coerce_nonneg_int(receipt.get("image_count"))
    video_count = _coerce_nonneg_int(receipt.get("video_count"))
    return {
        "operation": operation,
        "post_id": post_id,
        "author_id": expected_author,
        "text": post_text,
        "occurred_at": int(occurred_at),
        "time_source": time_source,
        "image_count": image_count,
        "video_count": video_count,
        "has_media": (image_count + video_count) > 0,
        "acknowledged_at": ack_ts,
    }


def parse_qzone_account_key(account_key: object) -> tuple[str, str, str] | None:
    """Parse canonical 3-element JSON account key [family, platform_id, bot_id]."""
    if not isinstance(account_key, str) or not account_key:
        return None
    try:
        parts = json.loads(account_key)
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(parts, list)
        or len(parts) != 3
        or not all(isinstance(p, str) and p for p in parts)
        or parts[2] == "0"
    ):
        return None
    return parts[0], parts[1], parts[2]


def parse_qzone_scope_key(scope: object) -> tuple[str, str, str, str, str] | None:
    """Parse canonical 5-element JSON scope key [family, platform_id, bot_id, kind, target]."""
    if not isinstance(scope, str) or not scope:
        return None
    try:
        parts = json.loads(scope)
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(parts, list)
        or len(parts) != 5
        or not all(isinstance(p, str) and p for p in parts)
        or parts[2] == "0"
    ):
        return None
    return parts[0], parts[1], parts[2], parts[3], parts[4]


def _classify_head_bucket(rows: list[tuple[str, str | None, object, int]]) -> dict:
    """Classify one non-empty bucket of (scope, revision, allowed, fetch_generation)."""
    for _scope, _rev, allowed, _gen in rows:
        if allowed is not True:
            return {"status": "revoked", "fetch_keys": []}
    for _scope, rev, _allowed, _gen in rows:
        if not isinstance(rev, str) or not rev:
            return {"status": "missing_revision", "fetch_keys": []}
    ordered = sorted(
        rows,
        key=lambda item: (int(item[3] or 0) if not isinstance(item[3], bool) else 0, item[0], item[1] or ""),
    )
    return {
        "status": "needs_payload",
        "fetch_keys": [(scope, rev) for scope, rev, _allowed, _gen in ordered],
    }


def classify_qzone_source_heads(
    heads_by_id: dict[str, list[tuple[str, str | None, object, int]]],
    *,
    account_tuple: tuple[str, str, str],
    applicable_scopes_by_id: dict[str, set[str]] | None = None,
    current_scope: str | None = None,
    self_scope: str | None = None,
    allow_other_scopes: bool = True,
) -> dict[str, dict]:
    """Classify external_source_heads metadata WITHOUT reading revision payloads.

    Prevents F4: denied/revoked or missing-revision heads are explicitly distinguished
    from "no_source_head" (never observed), and callers must NEVER read
    ExternalSourceRevision.payload for any head where allowed is not True.

    Precedence per object ID (strictly filtered to matching physical account):
    1. If ``current_scope`` is set and has head row(s), those rows alone govern.
    2. Else if applicable scopes (``applicable_scopes_by_id[id] | {self_scope}``)
       have head row(s), those rows govern (an unrelated window's denial cannot
       erase an independent valid applicable grant, and an unrelated grant cannot
       override an applicable denial).
    3. Else examine same-account ``other_rows``:
       - Any denied or missing-revision row blocks (fail closed, no fallback).
       - If ``allow_other_scopes`` is False, return ``other_scope_not_applicable``
         (do not cross-grant content from an unrelated window).
       - Otherwise request payloads for the allowed other-scope rows.
    4. If zero matching-account head rows exist, return ``no_source_head``.
    """
    results: dict[str, dict] = {}
    for oid, raw_rows in heads_by_id.items():
        valid_rows: list[tuple[str, str | None, object, int]] = []
        for scope, rev, allowed, gen in raw_rows:
            parsed = parse_qzone_scope_key(scope)
            if parsed is None or parsed[:3] != account_tuple:
                continue
            valid_rows.append((scope, rev, allowed, gen))
        if not valid_rows:
            results[oid] = {"status": "no_source_head", "fetch_keys": []}
            continue
        cur_rows = (
            [r for r in valid_rows if r[0] == current_scope]
            if current_scope is not None
            else []
        )
        if cur_rows:
            results[oid] = _classify_head_bucket(cur_rows)
            continue
        app_set = set(applicable_scopes_by_id.get(oid, ())) if applicable_scopes_by_id else set()
        if self_scope:
            app_set.add(self_scope)
        app_rows = [r for r in valid_rows if r[0] in app_set]
        if app_rows:
            results[oid] = _classify_head_bucket(app_rows)
            continue
        other_verdict = _classify_head_bucket(valid_rows)
        if other_verdict["status"] != "needs_payload":
            results[oid] = other_verdict
        elif not allow_other_scopes:
            results[oid] = {"status": "other_scope_not_applicable", "fetch_keys": []}
        else:
            results[oid] = other_verdict
    return results


def evaluate_qzone_source_payload(
    encoded: str | None,
    *,
    source_id: str,
    post_id: str,
    author_id: str,
    allow_private: bool = False,
) -> tuple[str, dict | None]:
    """Validate one already-authorized ExternalSourceRevision JSON payload.

    Caller must ensure the corresponding ExternalSourceHead has allowed is True.
    Returns ``(status, post_dict_or_None)`` where status is one of:
    ``missing_revision``, ``invalid_payload``, ``forwarded_context``, ``private``,
    or ``ok``.
    """
    if encoded is None:
        return "missing_revision", None
    try:
        post = json.loads(encoded)
    except (TypeError, ValueError):
        return "invalid_payload", None
    if not isinstance(post, dict):
        return "invalid_payload", None
    origin = post.get("origin")
    if not isinstance(origin, dict):
        return "invalid_payload", None
    if (
        origin.get("post_id") != post_id
        or source_id != f"{author_id}/{post_id}"
        or str(post.get("sender_id") or "") != author_id
        or origin.get("namespace") != "qzone"
    ):
        return "invalid_payload", None
    if post.get("source_kind") == "qzone_forwarded_context":
        return "forwarded_context", None
    if origin.get("visibility") == "private" and not allow_private:
        return "private", None
    return "ok", post


def _valid_qzone_id(value: object) -> str:
    if isinstance(value, bool) or value in (None, ""):
        return ""
    if not isinstance(value, (str, int)):
        return ""
    text = str(value).strip()
    if not text or text == "0":
        return ""
    return text


def build_comment_author_index(
    comments,
    *,
    allow_private: bool = False,
) -> dict[str, object]:
    """Build an unambiguous, permission-first author/visibility index from comment rows.

    Matches the normalized schema produced by ``normalize_feed_page`` /
    ``h5_detail_post`` (``id``, ``parent_id``, ``author_id``, ``target_id``,
    ``visibility``). Legacy ``comment_id`` is accepted ONLY when ``id`` is
    absent and does not conflict.

    Invariants (merge-order independent):
    1. Permission restriction (private when ``allow_private=False``, or deleted/revoked/denied)
       is evaluated FIRST for every resolvable candidate key, including rows with
       conflicting ``id`` vs ``comment_id``. Restrictions are monotonic and cannot
       be cleared by later public rows or identity ambiguity.
    2. Root-level restrictions are tracked in ``private_roots`` separately from
       ``private_pairs`` so child replies dependent on a restricted root inherit
       the restriction without contaminating independent roots or other posts.
    3. Identity ambiguity (``ambiguous_pairs``) is orthogonal to permission sets
       and never heals or guesses authors.
    """
    by_pair: dict[tuple[str, str], str] = {}
    ambiguous_pairs: set[tuple[str, str]] = set()
    private_pairs: set[tuple[str, str]] = set()
    private_roots: set[str] = set()
    seen_roots: set[str] = set()
    # Declared parent links inside this source only (for bounded nested propagation)
    declared_parents: dict[str, set[str]] = {}
    if not isinstance(comments, list):
        return {
            "by_pair": by_pair,
            "ambiguous_pairs": ambiguous_pairs,
            "private_pairs": private_pairs,
            "private_roots": private_roots,
            "seen_roots": seen_roots,
            "has_detail": False,
        }
    for row in comments:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("id")
        raw_legacy_id = row.get("comment_id")
        has_id = isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) and str(raw_id).strip() != ""
        has_legacy = (
            isinstance(raw_legacy_id, (str, int))
            and not isinstance(raw_legacy_id, bool)
            and str(raw_legacy_id).strip() != ""
        )
        raw_parent = row.get("parent_id")
        parent = _valid_qzone_id(raw_parent) if raw_parent not in (None, "") else ""
        vis = str(row.get("visibility") or "").strip().lower()
        is_private = (
            vis == "private"
            or _is_truthy_flag(row.get("private"))
            or _is_truthy_flag(row.get("is_private"))
        )
        is_revoked_or_deleted = (
            vis in {"revoked", "deleted", "denied"}
            or _is_truthy_flag(row.get("revoked"))
            or _is_truthy_flag(row.get("deleted"))
        )
        is_restricted = (is_private and not allow_private) or is_revoked_or_deleted

        is_key_conflict = bool(has_id and has_legacy and str(raw_id).strip() != str(raw_legacy_id).strip())
        if is_key_conflict:
            cand_ids = [
                c for c in (_valid_qzone_id(raw_id), _valid_qzone_id(raw_legacy_id)) if c
            ]
        else:
            single_cid = _valid_qzone_id(raw_id if has_id else raw_legacy_id)
            cand_ids = [single_cid] if single_cid else []
        if not cand_ids:
            continue

        for cid in cand_ids:
            if parent == "":
                seen_roots.add(cid)
            else:
                declared_parents.setdefault(cid, set()).add(parent)

        # 1. Permission-first: record ALL candidate keys before handling key conflict / ambiguity.
        if is_restricted:
            for cid in cand_ids:
                ckey = (parent, cid)
                private_pairs.add(ckey)
                by_pair.pop(ckey, None)
                if parent == "":
                    private_roots.add(cid)

        # 2. Orthogonal identity conflict handling.
        if is_key_conflict:
            for cid in cand_ids:
                ckey = (parent, cid)
                by_pair.pop(ckey, None)
                ambiguous_pairs.add(ckey)
            continue

        key = (parent, cand_ids[0])
        if is_restricted or key in private_pairs:
            by_pair.pop(key, None)
            continue
        author = _valid_qzone_id(row.get("author_id"))
        if key in ambiguous_pairs:
            continue
        if key in by_pair:
            if by_pair[key] != author:
                by_pair.pop(key, None)
                ambiguous_pairs.add(key)
            continue
        if author:
            by_pair[key] = author

    # 3. Bounded dependency propagation within this source:
    # Any child pair whose root (or unique non-root ancestor chain) is restricted
    # is removed from by_pair and recorded in private_pairs. Never cross-contaminates
    # independent top-level roots.
    if private_roots or private_pairs:
        def _ancestor_restricted(start_parent: str) -> bool:
            cur = start_parent
            visited: set[str] = set()
            for _ in range(16):
                if not cur or cur in visited:
                    return False
                visited.add(cur)
                if cur in private_roots or ("", cur) in private_pairs:
                    return True
                # Only follow upward if cur is NOT itself an independent top-level root
                if cur in seen_roots:
                    return False
                ups = declared_parents.get(cur)
                if not ups or len(ups) != 1:
                    return False
                up = next(iter(ups))
                if (up, cur) in private_pairs:
                    return True
                cur = up
            return False

        for k in list(by_pair.keys()):
            k_parent, _k_cid = k
            if k_parent and _ancestor_restricted(k_parent):
                by_pair.pop(k, None)
                private_pairs.add(k)

    return {
        "by_pair": by_pair,
        "ambiguous_pairs": ambiguous_pairs,
        "private_pairs": private_pairs,
        "private_roots": private_roots,
        "seen_roots": seen_roots,
        "has_detail": True,
    }


def classify_confirmed_qzone_social_job(
    request_json,
    receipt_json,
    created_at,
    acknowledged_at,
    *,
    bot_id: str,
    job_id: str = "",
    max_timestamp: float | None = None,
) -> dict | None:
    """Validate one confirmed qzone social action (comment/reply_comment/like/delete_comment).

    Strictly rejects unconfirmed, malformed, mismatched-operation, or missing-ID rows.
    Preserves true post author (``post_author_id``) separately from bot actor (``actor_id``),
    keeps distinct action identities for multi-target replies under one root comment, and
    never clamps a future ``acknowledged_at`` backward into an earlier ``max_timestamp``.
    """
    expected_bot = _valid_qzone_id(bot_id)
    if not expected_bot or not re.fullmatch(r"[1-9][0-9]*", expected_bot):
        return None
    try:
        request = json.loads(request_json) if isinstance(request_json, str) else request_json
    except (TypeError, ValueError):
        return None
    if not isinstance(request, dict):
        return None
    operation = request.get("operation")
    if operation not in {"comment", "reply_comment", "like", "delete_comment"}:
        return None
    try:
        receipt = (
            json.loads(receipt_json)
            if isinstance(receipt_json, str) and receipt_json.strip()
            else ({} if receipt_json in (None, "") else receipt_json)
        )
    except (TypeError, ValueError):
        return None
    if not isinstance(receipt, dict):
        return None
    if receipt.get("state") != "acknowledged":
        return None
    if "operation" in receipt and receipt["operation"] != operation:
        return None
    source_id = receipt.get("source_id") or request.get("source_id")
    if not isinstance(source_id, str) or "/" not in source_id:
        return None
    parts = source_id.split("/", 1)
    post_author_id = _valid_qzone_id(parts[0])
    post_id = _valid_qzone_id(parts[1])
    if not post_author_id or not post_id:
        return None
    receipt_author = receipt.get("author_id")
    if receipt_author is not None and _valid_qzone_id(receipt_author) != post_author_id:
        return None
    receipt_post = receipt.get("post_id")
    if receipt_post is not None and _valid_qzone_id(receipt_post) != post_id:
        return None
    created_ts = _coerce_unix_seconds(created_at)
    ack_ts = _coerce_unix_seconds(acknowledged_at)
    occurred_at = created_ts if created_ts is not None else ack_ts
    if occurred_at is None:
        return None
    effective_ack = ack_ts if ack_ts is not None else occurred_at
    # Never fabricate/clamp an acknowledgment time backward into an earlier cutoff!
    if max_timestamp is not None:
        if occurred_at > max_timestamp:
            return None
        if ack_ts is not None and ack_ts > max_timestamp:
            return None

    clean_job_id = str(job_id).strip() if isinstance(job_id, str) and job_id.strip() else ""
    base = {
        "operation": operation,
        "job_id": clean_job_id,
        "action_key": f"job:{clean_job_id}" if clean_job_id else "",
        "source_id": f"{post_author_id}/{post_id}",
        "post_author_id": post_author_id,
        "post_id": post_id,
        "actor_id": expected_bot,
        "occurred_at": float(occurred_at),
        "acknowledged_at": float(effective_ack),
        "time_basis": "local_created_updated" if created_ts is not None else "local_acknowledgement",
    }
    if operation in {"comment", "reply_comment"}:
        text_val = request.get("text")
        if not isinstance(text_val, str) or not text_val.strip():
            return None
        if operation == "comment":
            comment_id = _valid_qzone_id(receipt.get("comment_id"))
            if not comment_id:
                return None
            base.update(
                comment_id=comment_id,
                own_platform_comment_id=comment_id,
                action_key=f"comment:{comment_id}",
                text=text_val.strip(),
                private=bool(request.get("private") is True),
                root_comment_id="",
                selected_reply_id="",
                target_comment_id="",
                target_reply_id="",
                comment_author_id="",
                wire_author_id="",
            )
            return base
        # reply_comment: root_comment_id & selected_reply_id describe the target tree,
        # NEVER the bot's own newly created comment ID unless explicitly distinct.
        root_cid = _valid_qzone_id(request.get("comment_id"))
        if not root_cid:
            return None
        sel_reply_id = _valid_qzone_id(request.get("reply_id"))
        receipt_own = _valid_qzone_id(receipt.get("own_comment_id"))
        receipt_cid = _valid_qzone_id(receipt.get("comment_id"))
        if receipt_own and receipt_own not in {root_cid, sel_reply_id}:
            own_cid = receipt_own
        elif receipt_cid and receipt_cid not in {root_cid, sel_reply_id}:
            own_cid = receipt_cid
        else:
            own_cid = ""
        req_target_author = _valid_qzone_id(request.get("comment_author_id"))
        rec_target_author = _valid_qzone_id(receipt.get("comment_author_id"))
        target_author_conflict = bool(
            req_target_author and rec_target_author and req_target_author != rec_target_author
        )
        req_wire_author = _valid_qzone_id(request.get("wire_author_id"))
        action_key = (
            f"reply_own:{own_cid}"
            if own_cid
            else (
                f"job:{clean_job_id}"
                if clean_job_id
                else f"reply_target:{root_cid}:{sel_reply_id}:{int(occurred_at)}:{text_val.strip()[:24]}"
            )
        )
        base.update(
            comment_id=own_cid or root_cid,
            own_platform_comment_id=own_cid,
            action_key=action_key,
            text=text_val.strip(),
            private=bool(request.get("private") is True),
            root_comment_id=root_cid,
            selected_reply_id=sel_reply_id,
            target_comment_id=root_cid,
            target_reply_id=sel_reply_id,
            comment_author_id="" if target_author_conflict else (req_target_author or rec_target_author),
            wire_author_id=req_wire_author or _valid_qzone_id(receipt.get("wire_author_id")),
            target_author_conflict=target_author_conflict,
        )
        return base
    if operation == "like":
        liked = receipt.get("liked")
        if type(liked) is not bool:
            liked = request.get("liked")
        if type(liked) is not bool:
            return None
        base["liked"] = liked
        return base
    # delete_comment
    del_cid = _valid_qzone_id(request.get("comment_id") or receipt.get("comment_id"))
    if not del_cid:
        return None
    base.update(
        comment_id=del_cid,
        reply_id=_valid_qzone_id(request.get("reply_id") or receipt.get("reply_id")),
    )
    return base


def aggregate_qzone_social_interactions(
    events: list[dict],
    *,
    bot_id: str,
    deleted_own_post_ids: set[str] | frozenset[str] = frozenset(),
    blocked_source_ids: set[str] | frozenset[str] = frozenset(),
    comment_authors_by_source: dict[str, dict[str, str]] | None = None,
    comment_index_by_source: dict[str, dict[str, object]] | None = None,
) -> list[dict]:
    """Group confirmed QZone social events per exact post source_id.

    - Preserves separate action identities for distinct replies under one root comment.
    - Deduplicates repeated reads / late acknowledgements of the same action_key or
      same verified own platform comment ID.
    - Does NOT delete a bot's reply when only a root/target ID matches and the bot's
      own platform comment ID is unknown.
    - Resolves root and child target authors using unambiguous ``(parent_id, id)`` keys.
    - Unliking updates ``liked`` to False WITHOUT removing valid comments.
    """
    deleted_own_comments: set[tuple[str, str]] = set()
    deleted_targets: set[tuple[str, str, str]] = set()
    for ev in events:
        if ev.get("operation") == "delete_comment":
            sid = ev["source_id"]
            if ev.get("reply_id"):
                deleted_own_comments.add((sid, ev["reply_id"]))
                deleted_targets.add((sid, ev["comment_id"], ev["reply_id"]))
            else:
                deleted_own_comments.add((sid, ev["comment_id"]))
                deleted_targets.add((sid, ev["comment_id"], ""))

    grouped: dict[str, dict] = {}
    seen_comments: dict[tuple[str, str, str], dict] = {}
    for ev in sorted(
        events,
        key=lambda item: (
            float(item.get("occurred_at") or 0),
            float(item.get("acknowledged_at") or 0),
            str(item.get("job_id") or ""),
        ),
    ):
        sid = ev["source_id"]
        if sid in blocked_source_ids:
            continue
        if ev["post_author_id"] == bot_id and ev["post_id"] in deleted_own_post_ids:
            continue
        op = ev["operation"]
        if op == "delete_comment":
            continue
        record = grouped.get(sid)
        if record is None:
            record = {
                "source_id": sid,
                "post_author_id": ev["post_author_id"],
                "post_id": ev["post_id"],
                "is_own_post": ev["post_author_id"] == bot_id,
                "actor_id": bot_id,
                "comments": [],
                "liked": None,
                "liked_at": None,
                "liked_ack_at": None,
                "latest_at": 0.0,
            }
            grouped[sid] = record
        ev_ts = float(ev.get("occurred_at") or 0)
        ev_ack = float(ev.get("acknowledged_at") or ev_ts)
        if op in {"comment", "reply_comment"}:
            own_cid = str(ev.get("own_platform_comment_id") or "")
            if op == "comment" and not own_cid:
                own_cid = str(ev.get("comment_id") or "")
            # Only delete the bot's own entry when the deleted ID matches the bot's verified own comment ID.
            if own_cid and (sid, own_cid) in deleted_own_comments:
                continue
            root_cid = str(ev.get("root_comment_id") or ev.get("target_comment_id") or "")
            sel_reply_id = str(ev.get("selected_reply_id") or ev.get("target_reply_id") or "")
            action_key = str(ev.get("action_key") or "")
            if own_cid:
                dedup_key = (sid, op, f"own:{own_cid}")
            elif action_key:
                dedup_key = (sid, op, action_key)
            else:
                dedup_key = (
                    sid,
                    op,
                    f"fallback:{root_cid}:{sel_reply_id}:{ev_ts}:{ev['text'][:24]}",
                )
            if dedup_key in seen_comments:
                existing = seen_comments[dedup_key]
                if (
                    existing["operation"] == op
                    and existing.get("root_comment_id", "") == root_cid
                    and existing.get("selected_reply_id", "") == sel_reply_id
                ):
                    existing["acknowledged_at"] = max(existing["acknowledged_at"], ev_ack)
                else:
                    existing["conflict"] = True
                continue

            target_author = ""
            target_private = False
            target_ambiguous = False
            evidence_insufficient = False
            target_author_conflict = bool(ev.get("target_author_conflict"))
            target_deleted = bool(
                op == "reply_comment"
                and root_cid
                and ((sid, root_cid, sel_reply_id) in deleted_targets or (sid, root_cid, "") in deleted_targets)
            )
            if op == "reply_comment" and root_cid:
                recorded_author = "" if target_author_conflict else str(ev.get("comment_author_id") or "")
                detail_author = ""
                idx = (comment_index_by_source or {}).get(sid)
                pair = (root_cid, sel_reply_id) if sel_reply_id else ("", root_cid)
                if isinstance(idx, dict):
                    priv_pairs = idx.get("private_pairs", ())
                    priv_roots = idx.get("private_roots", ())
                    if (
                        pair in priv_pairs
                        or ("", root_cid) in priv_pairs
                        or root_cid in priv_roots
                    ):
                        target_private = True
                    elif pair in idx.get("ambiguous_pairs", ()):
                        target_ambiguous = True
                    else:
                        detail_author = (idx.get("by_pair") or {}).get(pair, "")
                    if idx.get("has_detail") is True:
                        evidence_insufficient = root_cid not in idx.get("seen_roots", ()) or (
                            bool(sel_reply_id) and not detail_author
                        )
                elif comment_authors_by_source:
                    # Legacy flat fallback only for root replies
                    if not sel_reply_id:
                        detail_author = (comment_authors_by_source.get(sid) or {}).get(root_cid, "")
                if target_private:
                    continue
                if target_author_conflict or target_ambiguous:
                    # Never vote using current detail or fall back to receipt when conflict/ambiguity exists.
                    target_author = ""
                elif recorded_author and detail_author and recorded_author != detail_author:
                    # Historical action recorded a different target author than current detail (e.g. 444 vs 666).
                    # Refuse to rewrite history or guess current identity.
                    target_author_conflict = True
                    target_author = ""
                else:
                    target_author = detail_author or recorded_author

            comment_row = {
                "job_id": str(ev.get("job_id") or ""),
                "action_key": action_key,
                "comment_id": own_cid or root_cid,
                "own_platform_comment_id": own_cid,
                "operation": op,
                "actor_id": bot_id,
                "text": ev["text"],
                "private": bool(ev.get("private")),
                "root_comment_id": root_cid,
                "selected_reply_id": sel_reply_id,
                "target_comment_id": "" if evidence_insufficient else root_cid,
                "target_reply_id": "" if evidence_insufficient else sel_reply_id,
                "target_author_id": "" if evidence_insufficient else target_author,
                "wire_author_id": str(ev.get("wire_author_id") or ""),
                "target_ambiguous": target_ambiguous,
                "target_author_conflict": target_author_conflict,
                "target_deleted": target_deleted,
                "evidence_insufficient": evidence_insufficient,
                "event_role": str(ev.get("event_role") or "occurred_in_window"),
                "occurred_at": ev_ts,
                "acknowledged_at": ev_ack,
                "time_basis": str(ev.get("time_basis") or "local_created_updated"),
            }
            seen_comments[dedup_key] = comment_row
            record["comments"].append(comment_row)
            record["latest_at"] = max(record["latest_at"], ev_ts)
        elif op == "like":
            prev_key = (record["liked_at"] or -1.0, record["liked_ack_at"] or -1.0)
            cur_key = (ev_ts, ev_ack)
            if cur_key >= prev_key:
                record["liked"] = bool(ev["liked"])
                record["liked_at"] = ev_ts
                record["liked_ack_at"] = ev_ack
            record["latest_at"] = max(record["latest_at"], ev_ts)

    return sorted(
        (rec for rec in grouped.values() if rec["comments"] or rec["liked"] is not None),
        key=lambda rec: (rec["latest_at"], rec["source_id"]),
        reverse=True,
    )


def h5_detail_post(raw, *, author_id, fid, _allow_original=True):
    """Adapt the exact mobile detail response to the original post fields.

    Args:
        raw: JSON body of the account-bound H5 detail response.
        author_id: Author requested from QQ-space.
        fid: Post requested from QQ-space.

    Returns:
        Original detail fields understood by the shared source normalizer.

    Raises:
        ValueError: The response cannot establish the requested detail.
    """
    body = raw.get("data", raw)
    (identity,) = normalize_feed_page({"msglist": [body]}, expected_fid=fid)["items"]
    if (
        identity.get("state") != "available"
        or identity["author_id"] != str(author_id)
        or identity["post_id"] != fid
    ):
        raise ValueError("QQ-space mobile detail has a different source identity")
    post = {**body, "uin": identity["author_id"], "tid": identity["post_id"]}
    for text_key in ("content", "text"):
        if post.get(text_key) is None:
            post.pop(text_key, None)

    def _has_text(record):
        return (
            isinstance(record.get("content"), str) and bool(record["content"].strip())
        ) or (isinstance(record.get("text"), str) and bool(record["text"].strip()))

    if not _has_text(post):
        summary = body.get("cell_summary")
        if isinstance(summary, dict):
            if isinstance(summary.get("summary"), str) and summary["summary"].strip():
                post["content"] = summary["summary"]
            elif isinstance(summary.get("title"), str) and summary["title"].strip():
                post["content"] = summary["title"]
    if not _has_text(post):
        for cell_key, text_keys in (
            ("cell_text", ("data", "text", "content")),
            ("cell_title", ("title", "summary", "text")),
            ("cell_link", ("data", "title", "summary")),
            ("cell_share", ("title", "summary", "text")),
            ("cell_music", ("title", "summary", "name")),
        ):
            cell = body.get(cell_key)
            if isinstance(cell, str):
                try:
                    cell = json.loads(cell)
                except (TypeError, ValueError, json.JSONDecodeError):
                    cell = None
            if isinstance(cell, dict):
                extracted = next(
                    (
                        cell[k]
                        for k in text_keys
                        if isinstance(cell.get(k), str) and cell[k].strip()
                    ),
                    None,
                )
                if extracted is not None:
                    post["content"] = extracted
                    break
    common = body.get("cell_comm")
    if isinstance(common, dict) and "time" in common:
        post.setdefault("created_time", common["time"])
    if isinstance(body.get("cell_userinfo"), dict):
        post.setdefault("userinfo", body["cell_userinfo"])
    pictures = body.get("cell_pic")
    if pictures is not None and post.get("pic") is None and post.get("images") is None:
        try:
            if isinstance(pictures, str):
                pictures = json.loads(pictures)
        except (TypeError, ValueError, json.JSONDecodeError):
            pictures = {}
        photos = (
            pictures
            if isinstance(pictures, list)
            else (
                pictures.get("photoList")
                or pictures.get("picdata")
                or pictures.get("piclist")
                or pictures.get("photolist")
            )
            if isinstance(pictures, dict)
            else []
        )
        if not isinstance(photos, list):
            photos = []
        post["pic"] = [
            photo
            for photo in photos
            if isinstance(photo, str)
            or isinstance(photo, dict)
            and (
                _extract_photo_uri(photo) is not None
                or any(
                    isinstance(photo.get(key), str) and photo.get(key)
                    for key in (
                        "video_info",
                        "videoInfo",
                        "play_url",
                        "playUrl",
                        "video_url",
                        "videoUrl",
                        "videourl",
                    )
                )
                or any(
                    isinstance(photo.get(key), dict) and bool(photo.get(key))
                    for key in ("video_info", "videoInfo")
                )
                or _is_truthy_flag(photo.get("is_video"))
                or _is_truthy_flag(photo.get("isVideo"))
            )
        ]
    video_cell = body.get("cell_video")
    if (
        video_cell is not None
        and post.get("video") is None
        and post.get("videos") is None
    ):
        try:
            if isinstance(video_cell, str):
                video_cell = json.loads(video_cell)
        except (TypeError, ValueError, json.JSONDecodeError):
            video_cell = None
        if isinstance(video_cell, dict):
            post["videos"] = [video_cell]
        elif isinstance(video_cell, list):
            post["videos"] = [item for item in video_cell if isinstance(item, dict)]
    original_cell = (
        (body.get("cell_original") or body.get("cell_forward"))
        if _allow_original
        else None
    )
    if (
        isinstance(original_cell, dict)
        and post.get("original") is None
        and post.get("rt_data") is None
    ):
        inner = original_cell.get("original_data")
        if not isinstance(inner, dict):
            inner = original_cell
        try:
            (orig_id,) = normalize_feed_page({"msglist": [inner]})["items"]
            if orig_id.get("state") == "available":
                nested = h5_detail_post(
                    {"data": inner},
                    author_id=orig_id["author_id"],
                    fid=orig_id["post_id"],
                    _allow_original=False,
                )
                for forbidden in ("original", "rt_data", "rt_uin"):
                    nested.pop(forbidden, None)
                post["original"] = nested
            else:
                logger.debug(
                    "QQ-space H5 detail skipped unresolvable original repost (state=%s)",
                    orig_id.get("state"),
                )
                post["_h5_original_unresolved"] = True
        except ValueError as error:
            logger.debug(
                "QQ-space H5 detail failed to normalize original repost (%s)",
                type(error).__name__,
            )
            post["_h5_original_unresolved"] = True
    comments = (
        body.get("comment")
        if isinstance(body.get("comment"), dict)
        else body.get("cell_comment")
    )
    if (
        isinstance(comments, dict)
        and post.get("commentlist") is None
        and post.get("comments") is None
    ):
        for key in ("comments", "commentlist", "list"):
            if key in comments and comments[key] is not None:
                post["commentlist"] = comments[key]
                break
    if not _has_text(post):
        # Some mobile detail records carry an attachment or original repost without a caption.
        normalized = normalize_post(post, author_id=author_id, fid=fid)
        if (
            not normalized["assets"]
            and not normalized["reposts"]
            and not normalized["origin"].get("unavailable_video_count")
            and not post.get("_h5_original_unresolved")
        ):
            raise QzoneEmptyDetailError(
                "QQ-space mobile detail has no original text or valid attachment"
            )
        post["_h5_text_missing"] = True
    return post


def normalize_post(raw, *, author_id=None, fid=None):
    """Normalize one complete legacy post without truncation or inferred identities.

    Args:
        raw: Actual post object returned by the account-bound read protocol.
        author_id: Requested author, checked against explicit response identity.
        fid: Requested post, checked against explicit response identity.

    Returns:
        One external source plus separately attributed original repost sources.

    Raises:
        ValueError: Identity, ordered media or source structure is inconsistent.
    """
    if not isinstance(raw, dict):
        raise ValueError("QQ-space post structure is invalid")
    user = raw.get("userinfo") or raw.get("user") or {}
    if not isinstance(user, dict):
        raise ValueError("QQ-space author identity is invalid")
    owner = raw.get("uin") or raw.get("hostuin") or user.get("uin") or author_id
    identifier = raw.get("tid") or raw.get("fid") or fid
    if (
        not re.fullmatch(r"[1-9][0-9]*", str(owner or ""))
        or not isinstance(identifier, str)
        or not identifier
        or author_id is not None
        and str(owner) != str(author_id)
        or fid is not None
        and identifier != fid
    ):
        raise ValueError("QQ-space post identity does not match its source")
    owner = str(owner)
    if raw.get("content") is not None:
        text = raw["content"]
    elif raw.get("text") is not None:
        text = raw["text"]
    else:
        text = ""
    if not isinstance(text, str):
        raise ValueError("QQ-space original text is unavailable")
    timestamp = 0
    for time_key in ("created_time", "created_at", "abstime"):
        created = raw.get(time_key)
        if created in (None, "") or isinstance(created, bool):
            continue
        try:
            candidate = float(created)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(candidate) and candidate > 0:
            timestamp = (
                candidate / 1000.0 if candidate >= 100_000_000_000 else candidate
            )
            break
    photos = raw.get("pic") if raw.get("pic") is not None else raw.get("images", [])
    if photos is None:
        photos = []
    if not isinstance(photos, list):
        raise ValueError("QQ-space image list is invalid")
    assets = []
    unavailable_images = 0
    unavailable_videos = 0
    videos = []
    for photo in photos:
        if photo is None:
            unavailable_images += 1
            continue
        if isinstance(photo, str):
            uri = photo
        elif isinstance(photo, dict):
            video = photo.get("video_info") or photo.get("videoInfo")
            if (
                video
                or _is_truthy_flag(photo.get("is_video"))
                or _is_truthy_flag(photo.get("isVideo"))
            ):
                videos.append(
                    video
                    if isinstance(video, (dict, str))
                    else {
                        key: photo[key]
                        for key in (
                            "play_url",
                            "playUrl",
                            "video_url",
                            "videoUrl",
                            "videourl",
                        )
                        if key in photo
                    }
                )
                continue
            uri = _extract_photo_uri(photo)
            if uri is None:
                unavailable_images += 1
                continue
        else:
            unavailable_images += 1
            continue
        if not isinstance(uri, str) or not uri.strip():
            unavailable_images += 1
            continue
        if uri.startswith("//"):
            uri = "https:" + uri
        try:
            parsed = urlsplit(uri)
        except ValueError as error:
            raise ValueError("QQ-space image reference requires HTTP(S)") from error
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username
            or parsed.password
        ):
            raise ValueError("QQ-space image reference requires HTTP(S)")
        assets.append({"kind": "image", "uri": uri, "position": len(assets)})
    for field in ("video", "videos"):
        attached = raw.get(field)
        if isinstance(attached, list):
            videos.extend(attached)
        elif isinstance(attached, (str, dict)):
            videos.append(attached)
    seen_video_urls = set()
    for video in videos:
        candidates = (
            (video,)
            if isinstance(video, str)
            else (
                video.get(key)
                for key in (
                    "download_url",
                    "downloadUrl",
                    "play_url",
                    "playUrl",
                    "video_url",
                    "videoUrl",
                    "videourl",
                    "original_url",
                    "originalUrl",
                    "url",
                )
            )
            if isinstance(video, dict)
            else ()
        )
        for link in candidates:
            if not isinstance(link, str) or not link:
                continue
            uri = "https:" + link if link.startswith("//") else link
            try:
                parsed = urlsplit(uri)
            except ValueError:
                continue
            if (
                parsed.scheme in {"http", "https"}
                and parsed.netloc
                and not (parsed.username or parsed.password)
            ):
                if uri not in seen_video_urls:
                    assets.append(
                        {"kind": "video", "uri": uri, "position": len(assets)}
                    )
                    seen_video_urls.add(uri)
                break
        else:
            unavailable_videos += 1
    comments = (
        raw.get("commentlist")
        if raw.get("commentlist") is not None
        else raw.get("comments", [])
    ) or []
    if not isinstance(comments, list):
        raise ValueError("QQ-space comment structure is invalid")
    pending = [(comment, None) for comment in reversed(comments)]
    normalized_comments = []
    while pending:
        comment, parent = pending.pop()
        if not isinstance(comment, dict):
            raise ValueError("QQ-space comment structure is invalid")
        commenter = (
            comment.get("user")
            or comment.get("userinfo")
            or comment.get("owner")
            or comment.get("poster")
            or {}
        )
        if not isinstance(commenter, dict):
            raise ValueError("QQ-space commenter identity is invalid")
        actor = (
            comment.get("uin")
            or comment.get("commentUin")
            or commenter.get("uin")
            or commenter.get("id")
        )
        target = (
            comment.get("reply_uin")
            or comment.get("replyUin")
            or comment.get("target_uin")
        )
        comment_id = (
            (
                (comment.get("replyid") or comment.get("replyId"))
                if parent is not None
                else None
            )
            or comment.get("commentid")
            or comment.get("commentId")
            or comment.get("tid")
            or comment.get("id")
        )
        words = comment.get(
            "content", comment.get("commentContent", comment.get("text", ""))
        )
        if not isinstance(words, str):
            raise ValueError("QQ-space original comment is unavailable")
        normalized_comments.append(
            {
                "id": str(comment_id) if comment_id is not None else None,
                "author_id": str(actor)
                if re.fullmatch(r"[1-9][0-9]*", str(actor or ""))
                else None,
                "display_name": str(
                    comment.get("name")
                    or comment.get("nickname")
                    or commenter.get("nickname")
                    or commenter.get("name")
                    or ""
                ),
                "target_id": str(target)
                if re.fullmatch(r"[1-9][0-9]*", str(target or ""))
                else None,
                "parent_id": parent,
                "text": words,
                "visibility": "private"
                if _is_truthy_flag(comment.get("private"))
                or _is_truthy_flag(comment.get("is_private"))
                else "unspecified",
            }
        )
        replies = (
            comment.get(
                "replylist",
                comment.get(
                    "replyList",
                    comment.get("replies", comment.get("list_3", [])),
                ),
            )
            or []
        )
        if not isinstance(replies, list):
            raise ValueError("QQ-space reply structure is invalid")
        child_parent = (
            parent
            if parent is not None
            else (
                str(comment_id)
                if comment_id is not None
                else _UNATTACHED_COMMENT_PARENT
            )
        )
        pending.extend((reply, child_parent) for reply in reversed(replies))
    reposts = []
    repost_unavailable = False
    original = raw.get("original") or raw.get("rt_data")
    if original is None and any(key in raw for key in ("rt_uin", "rt_con", "rt_pic")):
        rt_con = _extract_rt_text(raw.get("rt_con", ""))
        rt_uin = raw.get("rt_uin")
        rt_tid = raw.get("rt_tid")
        has_rt_data = (
            rt_uin not in (None, 0, "", "0")
            or bool(rt_tid)
            or bool(rt_con)
            or bool(raw.get("rt_pic"))
        )
        if has_rt_data:
            if (
                not isinstance(rt_uin, bool)
                and re.fullmatch(r"[1-9][0-9]*", str(rt_uin or ""))
                and isinstance(rt_tid, str)
                and bool(rt_tid)
            ):
                original = {
                    "uin": str(rt_uin),
                    "tid": rt_tid,
                    "content": rt_con,
                    "pic": raw.get("rt_pic", []),
                    "name": raw.get("rt_name") or raw.get("rt_uinname") or "",
                    "created_time": raw.get(
                        "rt_create_time", raw.get("rt_createTime", 0)
                    ),
                }
            else:
                repost_unavailable = True
    if original is not None:
        has_nested_repost = isinstance(original, dict) and (
            bool(original.get("original"))
            or bool(original.get("rt_data"))
            or original.get("rt_uin") not in (None, 0, "", "0")
        )
        if not isinstance(original, dict) or has_nested_repost:
            logger.debug("QQ-space skipped malformed or nested repost block")
            repost_unavailable = True
        else:
            cleaned_original = {
                key: value
                for key, value in original.items()
                if key not in ("original", "rt_data", "rt_uin")
            }
            try:
                reposts.append(normalize_post(cleaned_original))
            except ValueError as error:
                logger.debug(
                    "QQ-space skipped unresolvable repost block (%s)",
                    type(error).__name__,
                )
                repost_unavailable = True
    return {
        "sender_id": owner,
        "sender_name": str(
            raw.get("name") or raw.get("nickname") or user.get("nickname") or ""
        ),
        "text": text,
        "occurred_at": timestamp,
        "assets": assets,
        "origin": {
            "namespace": "qzone",
            "author_id": owner,
            "post_id": identifier,
            "comments": normalized_comments,
            "visibility": "private"
            if _is_truthy_flag(raw.get("private"))
            or _is_truthy_flag(raw.get("is_private"))
            else "unspecified",
            "time_known": bool(timestamp),
            **(
                {"text_available": False} if raw.get("_h5_text_missing") is True else {}
            ),
            **(
                {"unavailable_image_count": unavailable_images}
                if unavailable_images
                else {}
            ),
            **(
                {"unavailable_video_count": unavailable_videos}
                if unavailable_videos
                else {}
            ),
            **(
                {"repost_unavailable": True}
                if repost_unavailable or raw.get("_h5_original_unresolved") is True
                else {}
            ),
        },
        "reposts": reposts,
    }
