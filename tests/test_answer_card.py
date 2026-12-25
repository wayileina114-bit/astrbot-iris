"""Unit tests for companion answer_card lecture plotting and markdown rendering."""

from __future__ import annotations

import json
import time

from astrbot.core.companion.answer_card.lecture import _compile_expression, plot_html
from astrbot.core.companion.answer_card.renderer import _markdown_to_html, _render_inline_markdown


def test_compile_expression_rejects_bigint_power_dos():
    """Nested integer powers must stay bounded in float space and finish instantly."""
    fn = _compile_expression("(((10^64)^64)^64) + x")
    assert fn is not None
    started = time.monotonic()
    assert fn(1.0) is None
    elapsed = time.monotonic() - started
    assert elapsed < 0.2


def test_plot_html_honors_per_series_x_range_without_top_level_range():
    spec = {
        "title": "Per-series range",
        "series": [{"label": "linear", "expr": "x", "x_range": [10, 20]}],
    }
    html = plot_html(json.dumps(spec))
    assert "<svg " in html
    assert "plot-unavailable" not in html
    assert ">10<" in html or ">20<" in html


def test_plot_html_handles_valid_expression_and_marks():
    spec = {
        "title": "Cubic",
        "x_range": [-3, 3],
        "series": [{"label": "f(x)", "expr": "x^3 - 3*x"}],
        "marks": [{"x": -1, "label": "max (-1, 2)"}],
        "vlines": [{"x": 0, "label": "x=0"}],
        "hlines": [{"y": 0, "label": "y=0"}],
    }
    html = plot_html(json.dumps(spec))
    assert "<polyline " in html
    assert "max (-1, 2)" in html


def test_render_inline_markdown_preserves_code_and_math_and_strips_nul():
    rendered = _render_inline_markdown("Use `$a + b$` and $x * y$ with \x00M999\x00 and **bold**")
    assert "<code>$a + b$</code>" in rendered
    assert '<span class="math">x * y</span>' in rendered
    assert "<strong>bold</strong>" in rendered
    assert "\x00" not in rendered


def test_markdown_to_html_renders_tables_and_ordered_lists():
    md = (
        "# Title\n\n"
        "| A | B |\n"
        "| --- | --- |\n"
        "| $x_1$ | `val` |\n\n"
        "1. First\n"
        "2. Second\n"
    )
    html = _markdown_to_html(md)
    assert "<table><thead><tr><th>A</th><th>B</th></tr></thead>" in html
    assert '<span class="math">x_1</span>' in html
    assert "<code>val</code>" in html
    assert "<ol><li>First</li><li>Second</li></ol>" in html
