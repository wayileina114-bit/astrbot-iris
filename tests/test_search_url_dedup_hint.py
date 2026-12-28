"""Isolated unit tests for per-turn search URL repetition hints and tool guidance."""

from __future__ import annotations

import json

import pytest

from astrbot.core.agent.search_dedup import TurnSearchUrlTracker
from astrbot.core.external_search import SEARCH_TOOL_DEFINITIONS


def _md_result(urls: list[str]) -> str:
    blocks = [
        f"### {idx}. Result {idx}\n- **URL**: {url}\n- Snippet {idx}"
        for idx, url in enumerate(urls, start=1)
    ]
    return json.dumps({"state": "available", "result": {"content": [{"text": "\n".join(blocks)}]}})


def test_seven_batch_search_progression_emits_hint_only_on_late_overlap():
    tracker = TurnSearchUrlTracker()
    batches = [
        ("anysearch_batch_search", [f"https://example.com/a{i}" for i in range(1, 6)]),
        ("anysearch_search", [f"https://example.com/b{i}" for i in range(1, 6)]),
        (
            "anysearch_search",
            ["https://example.com/a1", "https://example.com/c1", "https://example.com/c2", "https://example.com/c3", "https://example.com/c4"],
        ),
        (
            "web_search_deepseek",
            ["https://example.com/b1", "https://example.com/b2", "https://example.com/d1", "https://example.com/d2", "https://example.com/d3"],
        ),
        (
            "tavily_search",
            ["https://example.com/a2", "https://example.com/c1", "https://example.com/e1", "https://example.com/e2", "https://example.com/e3"],
        ),
        # Batch 6: 4/5 duplicate, 1 new -> should emit hint
        (
            "anysearch_search",
            ["https://example.com/a1", "https://example.com/b1", "https://example.com/c1", "https://example.com/d1", "https://example.com/f1"],
        ),
        # Batch 7: 5/5 duplicate, 0 new -> should emit hint
        (
            "anysearch_batch_search",
            ["https://example.com/a1", "https://example.com/b1", "https://example.com/c1", "https://example.com/d1", "https://example.com/e1"],
        ),
    ]

    hints = [tracker.observe_tool_result(name, _md_result(urls)) for name, urls in batches]

    assert hints[:5] == [None, None, None, None, None]
    assert hints[5] is not None and "(4/5)" in hints[5] and "(1 new)" in hints[5]
    assert hints[6] is not None and "(5/5)" in hints[6] and "(0 new)" in hints[6]
    assert tracker.stats == {
        "search_calls": 7,
        "unique_urls": 21,
        "duplicate_urls": 14,
        "hints_emitted": 2,
    }


def test_url_normalization_and_json_escape_handling():
    tracker = TurnSearchUrlTracker()
    first = json.dumps(
        {
            "text": (
                "- **URL**: HTTPS://Example.COM/path/?utm_source=x&id=42&utm_campaign=y#section\n"
                "- **URL**: https://example.com/two/\n"
                "- **URL**: https://example.com/three?b=2&a=1"
            )
        }
    )
    second = json.dumps(
        {
            "text": (
                "- **URL**: https://example.com/path?id=42&UTM_MEDIUM=email#other\n"
                "- **URL**: https://EXAMPLE.com/two\n"
                "- **URL**: https://example.com/three?a=1&b=2"
            )
        }
    )
    third = (
        "See [one](https://example.com/path?id=42), "
        "https://example.com/two/ and https://example.com/three?b=2&a=1."
    )

    assert tracker.observe_tool_result("anysearch_search", first) is None
    # Call 2 is 100% duplicate, but calls < 3 must not trigger a hint.
    assert tracker.observe_tool_result("anysearch_search", second) is None
    hint = tracker.observe_tool_result("anysearch_search", third)
    assert hint is not None and "(3/3)" in hint and "(0 new)" in hint
    assert tracker.stats == {
        "search_calls": 3,
        "unique_urls": 3,
        "duplicate_urls": 6,
        "hints_emitted": 1,
    }


def test_duplicate_urls_within_single_result_count_once():
    tracker = TurnSearchUrlTracker()
    repeated = (
        "https://example.com/a https://example.com/a/ https://example.com/a#top "
        "https://example.com/b https://example.com/c"
    )
    assert tracker.observe_tool_result("web_search", repeated) is None
    assert tracker.stats == {
        "search_calls": 1,
        "unique_urls": 3,
        "duplicate_urls": 0,
        "hints_emitted": 0,
    }


def test_threshold_boundaries():
    tracker = TurnSearchUrlTracker()
    assert tracker.observe_tool_result("web_search", " ".join(f"https://e.com/{i}" for i in range(6))) is None
    assert tracker.observe_tool_result("web_search", "https://e.com/10 https://e.com/11 https://e.com/12") is None

    # total < 3 even if 100% duplicate -> None
    assert tracker.observe_tool_result("web_search", "https://e.com/0 https://e.com/1") is None
    # dup/total = 5/8 = 0.625 >= 0.6, but new_count = 3 > 2 -> None
    mixed_high_new = " ".join(f"https://e.com/{i}" for i in (0, 1, 2, 3, 4, 20, 21, 22))
    assert tracker.observe_tool_result("web_search", mixed_high_new) is None
    # dup/total = 3/5 = 0.6 and new_count = 2 <= 2 -> hint
    exact_boundary = " ".join(f"https://e.com/{i}" for i in (0, 1, 2, 30, 31))
    hint = tracker.observe_tool_result("web_search", exact_boundary)
    assert hint is not None and "(3/5)" in hint and "(2 new)" in hint


@pytest.mark.parametrize(
    "tool_name",
    [
        "anysearch_extract",
        "memory_search",
        "search_memory",
        "file_search",
        "search_files",
        "code_search",
        "knowledge_search",
        "grep_search",
        "send_message",
        "",
    ],
)
def test_non_web_search_tools_are_ignored(tool_name):
    tracker = TurnSearchUrlTracker()
    payload = "https://example.com/1 https://example.com/2 https://example.com/3"
    assert tracker.observe_tool_result(tool_name, payload) is None
    assert tracker.observe_tool_result(tool_name, payload) is None
    assert tracker.observe_tool_result(tool_name, payload) is None
    assert tracker.stats == {
        "search_calls": 0,
        "unique_urls": 0,
        "duplicate_urls": 0,
        "hints_emitted": 0,
    }


def test_tracker_instances_are_isolated():
    t1 = TurnSearchUrlTracker()
    t2 = TurnSearchUrlTracker()
    urls = "https://example.com/1 https://example.com/2 https://example.com/3"
    for _ in range(3):
        t1.observe_tool_result("anysearch_search", urls)
    assert t1.stats["hints_emitted"] == 1
    assert t2.observe_tool_result("anysearch_search", urls) is None
    assert t2.stats == {
        "search_calls": 1,
        "unique_urls": 3,
        "duplicate_urls": 0,
        "hints_emitted": 0,
    }


@pytest.mark.parametrize(
    "content",
    ["", "   ", "no links here", "https://[invalid", None],
)
def test_empty_no_url_and_malformed_content_return_none(content):
    tracker = TurnSearchUrlTracker()
    for _ in range(4):
        assert tracker.observe_tool_result("anysearch_search", content) is None
    assert tracker.stats["search_calls"] == 4
    assert tracker.stats["hints_emitted"] == 0


def test_search_tool_definitions_guide_batch_search_without_schema_change():
    by_name = {item["name"]: item for item in SEARCH_TOOL_DEFINITIONS}
    assert "anysearch_batch_search" in by_name["anysearch_search"]["description"]
    assert "round-trips" in by_name["anysearch_search"]["description"]
    assert "up to 5" in by_name["anysearch_batch_search"]["description"]
    assert "first search turn" in by_name["anysearch_batch_search"]["description"]

    assert by_name["anysearch_search"]["parameters"] == {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "max_results": {"type": "integer"},
            "freshness": {"type": "string"},
            "content_types": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["query"],
        "additionalProperties": False,
    }
    assert by_name["anysearch_batch_search"]["parameters"] == {
        "type": "object",
        "properties": {
            "queries": {"type": "string"},
            "max_results": {"type": "integer"},
            "freshness": {"type": "string"},
            "content_types": {"type": "string"},
        },
        "required": ["queries"],
        "additionalProperties": False,
    }
