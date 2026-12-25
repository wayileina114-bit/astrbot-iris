"""Deterministic original QQ-space selection without guessed post identities."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class PostSelection:
    """One exact identifier or a bounded one-based profile range."""

    start: int = 1
    end: int = 1
    fid: str = ""
    oldest_in_window: bool = False


def post_selection(value="latest", *, fid="", max_limit=100):
    """Parse the original latest/ordinal/range/identifier tool selectors.

    Args:
        value: Original tool selector text, never arbitrary chat instructions.
        fid: Original explicit post-ID argument, when supplied by the caller.
        max_limit: Actual configured profile-selection bound.

    Returns:
        Immutable exact ID or ordered range. Oldest refers only to the bounded
        returned window; it does not assert the oldest post in the whole account.

    Raises:
        ValueError: A selector is ambiguous, invalid or outside configured bounds.
    """
    if (
        not isinstance(value, str)
        or not isinstance(fid, str)
        or type(max_limit) is not int
        or max_limit < 1
    ):
        raise ValueError("QQ-space selection configuration is invalid")
    token = value.strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    latest = {
        "",
        "0",
        "1",
        "latest",
        "lastest",
        "最新",
        "最新一条",
        "最近",
        "第一条",
        "第1条",
        "第 1 条",
    }
    if fid:
        if token.lower() not in latest and token != fid:
            raise ValueError("Conflicting QQ-space post selectors")
        token = fid
    elif token.lower() in latest:
        return PostSelection()
    elif token in {"-1", "最后", "最后一条"}:
        return PostSelection(1, max_limit, oldest_in_window=True)
    if fid or re.fullmatch(r"[0-9]{12,}", token):
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", token):
            raise ValueError("QQ-space post identity is invalid")
        return PostSelection(0, 0, token)
    ordinal = re.fullmatch(r"第\s*([0-9]+)\s*(?:条|條)?", token)
    span = re.fullmatch(r"([0-9]+)(?:\s*[~～\-－]\s*([0-9]+))?", token)
    if ordinal or span:
        first = int((ordinal or span)[1])
        last = int(span[2]) if span and span[2] is not None else first
        if first == 0 and last == 0:
            return PostSelection()
        if (
            not ordinal
            and span
            and span[2] is not None
            and re.fullmatch(r"[0-9]{4,}-[0-9]{2,}", token)
            and max(first, last) > max_limit
        ):
            return PostSelection(0, 0, token)
        start, end = sorted((first, last))
        if not 1 <= start <= end <= max_limit:
            raise ValueError("QQ-space selection exceeds configured bounds")
        return PostSelection(start, end)
    if re.fullmatch(r"[A-Za-z0-9_.:-]{6,}", token):
        return PostSelection(0, 0, token)
    raise ValueError("QQ-space selector is unavailable")


def comment_selection(comments, value="latest", *, comment_id="", reply_id=""):
    """Resolve one actual comment or its child, without a last-item fallback.

    Args:
        comments: Authorized flattened original comments with actual parent IDs.
        value: Original root-comment selector, ordinal or unique observed text.
        comment_id: Explicit original root comment ID, overriding its selector.
        reply_id: Optional actual child ID belonging to that selected root.

    Returns:
        Exact parent/child identifiers and the actual selected author's account.
        Latest and ordinals refer only to the observed root-comment sequence.

    Raises:
        ValueError: Selector is invalid, unmatched, ambiguous or the reply
            belongs to another root. No unmatched input silently selects a target.
    """
    if (
        not isinstance(comments, list)
        or any(not isinstance(row, dict) for row in comments)
        or not all(isinstance(item, str) for item in (value, comment_id, reply_id))
    ):
        raise ValueError("QQ-space comment selection is invalid")
    roots = [row for row in comments if row.get("parent_id") is None]
    token = value.strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    latest = {
        "",
        "0",
        "latest",
        "lastest",
        "最新",
        "最新一条",
        "最近",
        "-1",
        "最后",
        "最后一条",
        "第0条",
        "第 0 条",
    }
    if comment_id.strip():
        matches = [row for row in roots if row.get("id") == comment_id.strip()]
    elif token.lower() in latest:
        matches = roots[-1:]
    else:
        explicit_ordinal = re.fullmatch(
            r"(?:第\s*([0-9]+)\s*(?:条|條)?|([0-9]+)\s*(?:条|條))", token
        )
        if explicit_ordinal:
            index = int(explicit_ordinal[1] or explicit_ordinal[2])
            if index == 0:
                matches = roots[-1:]
            else:
                matches = [roots[index - 1]] if 1 <= index <= len(roots) else []
        elif re.fullmatch(r"[1-9][0-9]*", token):
            id_matches = [row for row in roots if row.get("id") == token]
            if id_matches:
                matches = id_matches
            else:
                index = int(token)
                if 1 <= index <= len(roots):
                    matches = [roots[index - 1]]
                else:
                    needle = token.casefold()
                    matches = [
                        row
                        for row in roots
                        if needle in str(row.get("text", "")).casefold()
                    ]
        else:
            needle = token.casefold()
            matches = [
                row
                for row in roots
                if row.get("id") == token
                or (needle and needle in str(row.get("text", "")).casefold())
            ]
    if len(matches) != 1 or not isinstance(matches[0].get("id"), str) or not matches[0]["id"]:
        raise ValueError("QQ-space comment target is missing or ambiguous")
    root = matches[0]
    child = reply_id.strip()
    selected = root
    if child:
        replies = [
            row
            for row in comments
            if row.get("parent_id") == root["id"] and row.get("id") == child
        ]
        if len(replies) != 1:
            raise ValueError("QQ-space reply does not belong to the selected comment")
        selected = replies[0]
    return {
        "comment_id": root["id"],
        "reply_id": child,
        "author_id": selected.get("author_id"),
    }
