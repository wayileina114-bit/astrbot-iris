"""Per-turn deterministic URL repetition tracker for web search tool results."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_KNOWN_SEARCH_TOOLS = frozenset(
    {
        "anysearch_search",
        "anysearch_batch_search",
        "web_search_deepseek",
        "web_search",
        "tavily_search",
    }
)

_EXCLUDED_NAME_PARTS = (
    "memory",
    "file",
    "code",
    "extract",
    "knowledge",
    "kb",
    "doc",
    "history",
    "grep",
)

# Stop before JSON escapes (\n, \") and common ASCII/CJK closing punctuation.
_URL_RE = re.compile(
    r"https?://[^\s<>\"'`\\)\]\},;，。；：、）】」』]+",
    re.IGNORECASE,
)

_MIN_CALLS_FOR_HINT = 3
_MIN_URLS_PER_RESULT = 3
_DUP_RATIO_THRESHOLD = 0.6
_MAX_NEW_FOR_RATIO_HINT = 2


def _is_search_tool(tool_name: str) -> bool:
    if not isinstance(tool_name, str):
        return False
    normalized = tool_name.strip().lower()
    if not normalized:
        return False
    if normalized in _KNOWN_SEARCH_TOOLS:
        return True
    if "search" not in normalized:
        return False
    return not any(part in normalized for part in _EXCLUDED_NAME_PARTS)


def _normalize_url(raw_url: str) -> str | None:
    cleaned = raw_url.strip().rstrip(".,;:!?*_~")
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.netloc:
        return None
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    query = ""
    if parsed.query:
        filtered = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith("utm_")
        ]
        if filtered:
            filtered.sort()
            query = urlencode(filtered, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def _extract_unique_urls(content: str) -> list[str]:
    seen: set[str] = set()
    urls: list[str] = []
    for match in _URL_RE.findall(content):
        normalized = _normalize_url(match)
        if normalized and normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)
    return urls


class TurnSearchUrlTracker:
    """Track URL overlap across web search calls within a single agent turn.

    Instantiate once per turn and discard after the turn finishes. No global
    or cross-user state is stored.
    """

    def __init__(self) -> None:
        self.calls: int = 0
        self.seen_urls: set[str] = set()
        self._duplicate_urls: int = 0
        self._hints_emitted: int = 0

    @property
    def stats(self) -> dict[str, int]:
        return {
            "search_calls": self.calls,
            "unique_urls": len(self.seen_urls),
            "duplicate_urls": self._duplicate_urls,
            "hints_emitted": self._hints_emitted,
        }

    def observe_tool_result(self, tool_name: str, content: str) -> str | None:
        """Record URLs from one search tool result and return a neutral hint if stagnant."""
        if not _is_search_tool(tool_name):
            return None
        self.calls += 1
        if not isinstance(content, str) or not content.strip():
            return None
        call_urls = _extract_unique_urls(content)
        total = len(call_urls)
        if total == 0:
            return None
        dup_count = sum(1 for url in call_urls if url in self.seen_urls)
        new_count = total - dup_count
        self.seen_urls.update(call_urls)
        self._duplicate_urls += dup_count
        if self.calls >= _MIN_CALLS_FOR_HINT and total >= _MIN_URLS_PER_RESULT:
            if new_count == 0 or (
                dup_count / total >= _DUP_RATIO_THRESHOLD
                and new_count <= _MAX_NEW_FOR_RATIO_HINT
            ):
                self._hints_emitted += 1
                return (
                    f"[Search progress note] Most URLs in this search result "
                    f"({dup_count}/{total}) already appeared earlier in this turn "
                    f"({new_count} new). If candidates exist but key distinguishing "
                    "clues are still missing, consider summarizing current findings "
                    "or asking the user one brief clarifying question rather than "
                    "repeating similar queries."
                )
        return None
