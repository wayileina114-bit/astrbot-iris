"""Local headless browser rendering for structured lecture and math answer cards."""

import asyncio
import mimetypes
import re
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .lecture import plot_html

ASSETS = Path(__file__).resolve().parent / "assets"

_LECTURE_OPEN_RE = re.compile(r"^ {0,3}(~{4,})lecture[ \t]*$")
_FENCE_RE = re.compile(r"^ {0,3}(~{3,}|`{3,})(.*)$")
_RENDER_TIMEOUT_SECONDS = 30.0
_MAX_RENDER_PAGES = 12
_PLOT_FENCE_RE = re.compile(r"```answer-plot[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```([A-Za-z0-9_+-]*)[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL)
_DISPLAY_MATH_RE = re.compile(r"\$\$(.+?)\$\$", re.DOTALL)
_INLINE_MATH_RE = re.compile(r"(?<!\$)\$(?!\$)([^$\n]+?)(?<!\$)\$(?!\$)")
_RICH_STRUCTURE_RE = re.compile(
    r"(?m)(?:^ {0,3}#{1,6}\s|^ {0,3}```|^ {0,3}\|.*\|$|\$\$|\\\[)"
)


def _unwrap_lecture_blocks(content: str) -> tuple[str, bool]:
    """Unwrap outer ~~~~lecture fences while preserving nested fences."""
    lines = content.splitlines()
    out: list[str] = []
    depth = 0
    outer_fence_len = 0
    inner_fence_char = ""
    inner_fence_len = 0
    saw_lecture = False
    for line in lines:
        open_match = _LECTURE_OPEN_RE.match(line)
        if open_match and inner_fence_len == 0:
            saw_lecture = True
            if depth == 0:
                depth = 1
                outer_fence_len = len(open_match.group(1))
                continue
            # Render any nested lecture fences as quoted source, not another layout.
            depth += 1
            out.append("> " + line)
            continue
        if depth > 0:
            fence_match = _FENCE_RE.match(line)
            if fence_match:
                fence_token = fence_match.group(1)
                fence_char = fence_token[0]
                fence_len = len(fence_token)
                rest = fence_match.group(2).strip()
                if inner_fence_len > 0:
                    if (
                        fence_char == inner_fence_char
                        and not rest
                        and fence_len >= inner_fence_len
                    ):
                        inner_fence_char = ""
                        inner_fence_len = 0
                    out.append("> " + line if depth > 1 else line)
                    continue
                if fence_char == "`":
                    # Backtick info strings cannot contain backticks in CommonMark.
                    if "`" not in rest:
                        inner_fence_char = "`"
                        inner_fence_len = fence_len
                    out.append("> " + line if depth > 1 else line)
                    continue
                if not rest and fence_len >= outer_fence_len and depth == 1:
                    depth = 0
                    outer_fence_len = 0
                    continue
                if not rest and depth > 1:
                    depth -= 1
                    out.append("> " + line)
                    continue
                if rest or fence_len < outer_fence_len:
                    inner_fence_char = "~"
                    inner_fence_len = fence_len
                    out.append("> " + line if depth > 1 else line)
                    continue
        out.append("> " + line if depth > 1 else line)
    return "\n".join(out), saw_lecture


def _render_inline_markdown(text: str) -> str:
    escaped = escape(text.replace("\x00", ""))
    # Stash inline code first, then inline math so neither is rewritten by emphasis or each other.
    code_spans: list[str] = []
    math_spans: list[str] = []

    def _stash_code(m):
        code_spans.append(f"<code>{m.group(1)}</code>")
        return f"\x00C{len(code_spans) - 1}\x00"

    def _stash_math(m):
        math_spans.append(f'<span class="math">{m.group(1)}</span>')
        return f"\x00M{len(math_spans) - 1}\x00"

    escaped = re.sub(r"`([^`\n]+)`", _stash_code, escaped)
    escaped = _INLINE_MATH_RE.sub(_stash_math, escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"\*([^*\n]+)\*", r"<em>\1</em>", escaped)
    escaped = re.sub(r"\x00M(\d+)\x00", lambda m: math_spans[int(m.group(1))], escaped)
    return re.sub(r"\x00C(\d+)\x00", lambda m: code_spans[int(m.group(1))], escaped)


def _markdown_to_html(markdown_text: str) -> str:
    """Convert bounded lecture markdown, display math and answer-plot blocks to HTML."""
    placeholders: dict[str, str] = {}

    def _stash(html_fragment: str) -> str:
        key = f"@@CARD_BLOCK_{len(placeholders)}@@"
        placeholders[key] = html_fragment
        return f"\n{key}\n"

    body = _PLOT_FENCE_RE.sub(
        lambda m: _stash(f'<div class="plot">{plot_html(m.group(1).strip())}</div>'),
        markdown_text,
    )
    body = _CODE_FENCE_RE.sub(
        lambda m: _stash(
            f'<pre><code class="lang-{escape(m.group(1) or "text")}">'
            f"{escape(m.group(2))}</code></pre>"
        ),
        body,
    )
    body = _DISPLAY_MATH_RE.sub(
        lambda m: _stash(f'<div class="math display">{escape(m.group(1).strip())}</div>'),
        body,
    )

    html_parts: list[str] = []
    paragraph: list[str] = []
    list_items: list[str] = []

    def _flush_paragraph() -> None:
        if paragraph:
            html_parts.append(
                "<p>" + "<br>".join(_render_inline_markdown(p) for p in paragraph) + "</p>"
            )
            paragraph.clear()

    list_kind = ["ul"]

    def _flush_list() -> None:
        if list_items:
            tag = list_kind[0]
            html_parts.append(f"<{tag}>" + "".join(list_items) + f"</{tag}>")
            list_items.clear()
            list_kind[0] = "ul"

    lines = body.splitlines()
    line_index = 0

    while line_index < len(lines):
        raw_line = lines[line_index]
        line_index += 1
        stripped = raw_line.strip()
        if (
            stripped.startswith("|")
            and line_index < len(lines)
            and _TABLE_SEPARATOR_RE.match(lines[line_index].strip())
        ):
            _flush_paragraph()
            _flush_list()
            header = _split_table_row(stripped)
            line_index += 1
            rows = []
            while line_index < len(lines) and lines[line_index].strip().startswith("|"):
                rows.append(_split_table_row(lines[line_index]))
                line_index += 1
            head_html = "".join(f"<th>{_render_inline_markdown(c)}</th>" for c in header)
            body_rows = "".join(
                "<tr>" + "".join(f"<td>{_render_inline_markdown(c)}</td>" for c in row) + "</tr>"
                for row in rows
            )
            html_parts.append(
                f"<table><thead><tr>{head_html}</tr></thead><tbody>{body_rows}</tbody></table>"
            )
            continue
        if _RULE_RE.match(stripped):
            _flush_paragraph()
            _flush_list()
            html_parts.append("<hr>")
            continue
        if not stripped:
            _flush_paragraph()
            _flush_list()
            continue
        if stripped in placeholders:
            _flush_paragraph()
            _flush_list()
            html_parts.append(placeholders[stripped])
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            _flush_paragraph()
            _flush_list()
            level = len(heading.group(1))
            html_parts.append(
                f"<h{level}>{_render_inline_markdown(heading.group(2))}</h{level}>"
            )
            continue
        if stripped.startswith(">"):
            _flush_paragraph()
            _flush_list()
            html_parts.append(
                f"<blockquote>{_render_inline_markdown(stripped[1:].strip())}</blockquote>"
            )
            continue
        bullet = re.match(r"^[-*+]\s+(.*)$", stripped)
        ordered = _ORDERED_ITEM_RE.match(stripped)
        if bullet or ordered:
            _flush_paragraph()
            kind = "ul" if bullet else "ol"
            if list_items and list_kind[0] != kind:
                _flush_list()
            list_kind[0] = kind
            text = (bullet or ordered).group(1)
            list_items.append(f"<li>{_render_inline_markdown(text)}</li>")
            continue
        _flush_list()
        paragraph.append(raw_line)

    _flush_paragraph()
    _flush_list()
    return "\n".join(html_parts)


_CARD_CSS = """
:root{--accent:#5b4bdb;--accent2:#8b5cf6;--ink:#1b2236;--muted:#5b6478;--soft:#f3f2ff;}
*{box-sizing:border-box;}
body{margin:0;padding:28px;width:844px;color:var(--ink);
 background:linear-gradient(160deg,#eef1fc 0%,#f6f3ff 55%,#eef8fb 100%);
 font-family:'Microsoft YaHei','PingFang SC','Noto Sans SC',system-ui,sans-serif;
 font-size:17px;line-height:1.8;}
.content{position:relative;background:#fff;border-radius:22px;padding:34px 38px 30px;
 box-shadow:0 10px 34px rgba(60,50,140,.12),0 1px 3px rgba(15,23,42,.06);overflow:hidden;}
.content::before{content:'';position:absolute;left:0;right:0;top:0;height:6px;
 background:linear-gradient(90deg,#5b4bdb,#8b5cf6 55%,#22b8cf);}
h1,h2,h3,h4{line-height:1.4;color:var(--ink);font-weight:700;}
h1{font-size:30px;margin:6px 0 .5em;letter-spacing:.5px;
 background:linear-gradient(90deg,#3f2fc0,#7c4dff);-webkit-background-clip:text;
 background-clip:text;color:transparent;}
h1:after{content:'';display:block;width:64px;height:4px;border-radius:2px;margin-top:10px;
 background:linear-gradient(90deg,#5b4bdb,#22b8cf);}
h2{font-size:21px;margin:1.5em 0 .6em;padding:6px 14px;border-left:5px solid var(--accent);
 border-radius:4px 12px 12px 4px;background:linear-gradient(90deg,#efedff,rgba(239,237,255,0));}
h3{font-size:18px;margin:1.2em 0 .4em;color:#3b2fb5;}
h4{font-size:17px;margin:1em 0 .3em;color:var(--muted);}
.content>:first-child{margin-top:0;}
p{margin:.55em 0;color:#2a3249;text-align:justify;}
strong{color:#3b2fb5;font-weight:700;
 background:linear-gradient(transparent 62%,rgba(139,92,246,.18) 62%);}
em{color:#4a5270;}
hr{border:none;height:1px;margin:22px 0;
 background:linear-gradient(90deg,rgba(91,75,219,0),rgba(91,75,219,.4),rgba(91,75,219,0));}
blockquote{margin:16px 0;padding:12px 18px;border-left:5px solid var(--accent);
 background:linear-gradient(90deg,#f1efff,#faf9ff);border-radius:4px 12px 12px 4px;
 color:#32396a;font-size:16.5px;}
ul,ol{margin:.5em 0 .8em;padding-left:0;list-style:none;}
li{position:relative;margin:.35em 0;padding-left:28px;}
ul>li::before{content:'';position:absolute;left:9px;top:.78em;width:8px;height:8px;
 border-radius:50%;background:linear-gradient(135deg,#5b4bdb,#22b8cf);}
ol{counter-reset:item;}
ol>li{counter-increment:item;}
ol>li::before{content:counter(item);position:absolute;left:0;top:.35em;width:22px;height:22px;
 line-height:22px;text-align:center;font-size:13px;font-weight:700;color:#fff;
 border-radius:50%;background:linear-gradient(135deg,#5b4bdb,#8b5cf6);}
table{width:100%;border-collapse:separate;border-spacing:0;margin:16px 0;font-size:15.5px;
 border:1px solid #e3e1fb;border-radius:12px;overflow:hidden;}
th{background:linear-gradient(90deg,#5b4bdb,#7c4dff);color:#fff;font-weight:600;
 padding:9px 12px;text-align:left;}
td{padding:9px 12px;border-top:1px solid #eeecfc;}
th .math,th .katex{color:#fff;}
tbody tr:nth-child(even) td{background:#faf9ff;}
pre{background:#141a2e;color:#e4e9f5;padding:16px 18px;border-radius:12px;margin:14px 0;
 overflow-x:auto;font-size:14px;line-height:1.55;border:1px solid #232b49;}
code{font-family:'Cascadia Code','Consolas',monospace;background:#efedff;color:#4330b8;
 padding:1px 6px;border-radius:5px;font-size:.9em;}
pre code{background:transparent;color:inherit;padding:0;}
.math{color:#1b1f3b;}
.katex{font-size:1.08em;}
.math.display{margin:16px 0;padding:14px 18px;text-align:center;border-radius:14px;
 background:linear-gradient(135deg,#f7f6ff,#f0f9fc);border:1px solid #e6e3fb;
 overflow-x:auto;}
.math.display .katex{font-size:1.2em;}
.plot{margin:16px 0;text-align:center;}
.plot svg{max-width:100%;height:auto;}
figure.lecture-plot{margin:0;padding:14px 14px 12px;border-radius:16px;border:1px solid #e6e3fb;
 background:#fff;box-shadow:0 2px 12px rgba(91,75,219,.08);text-align:left;}
.lecture-plot figcaption{font-weight:700;color:#3b2fb5;font-size:16.5px;margin:0 0 4px 6px;}
.lecture-plot svg{width:100%;height:auto;max-width:none;display:block;}
.lecture-plot svg text:not(.halo){font-family:'Microsoft YaHei','Segoe UI',sans-serif;
 font-size:13px;fill:#5b6478;}
.lecture-plot svg text.halo{font-family:'Microsoft YaHei','Segoe UI',sans-serif;font-size:13.5px;
 paint-order:stroke;stroke:#fff;stroke-width:4.5px;stroke-linejoin:round;}
.lecture-plot svg text.axis{font-style:italic;font-size:14.5px;fill:#3b2fb5;font-weight:600;}
.legend{display:flex;gap:18px;flex-wrap:wrap;justify-content:center;margin-top:6px;
 font-size:14.5px;color:#2a3249;}
.lg{display:inline-flex;align-items:center;gap:7px;}
.lg i{display:inline-block;width:24px;height:5px;border-radius:3px;}
.plot-unavailable{color:#8a6d00;background:#fff8e1;padding:8px 12px;border-radius:8px;
 font-size:15px;}
"""

_TABLE_SEPARATOR_RE = re.compile(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$")
_ORDERED_ITEM_RE = re.compile(r"^\d{1,3}[.\u3001)\uff09]\s+(.*)$")
_RULE_RE = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})$")


def _split_table_row(line: str) -> list[str]:
    cells = line.strip().strip("|").split("|")
    return [cell.strip() for cell in cells]


class CardRenderer:
    """Render complete text locally using a reusable headless browser."""

    def __init__(self, config: dict):
        self.config = config if isinstance(config, dict) else {}
        self._lock = asyncio.Lock()
        self._playwright = None
        self._browser = None
        self._closed = False

    def should_render(self, text: str) -> bool:
        """Decide whether a text segment warrants card rendering."""
        if not isinstance(text, str) or not text.strip():
            return False
        if _LECTURE_OPEN_RE.search(text) or _PLOT_FENCE_RE.search(text):
            return True
        if _DISPLAY_MATH_RE.search(text):
            return True
        try:
            threshold = max(120, int((self.config or {}).get("long_text_threshold", 600)))
        except (TypeError, ValueError):
            threshold = 600
        return len(text) >= threshold and bool(_RICH_STRUCTURE_RE.search(text))

    def as_plain_text(self, text: str) -> str:
        """Convert lecture/plot markdown into readable plain text fallback."""
        if not isinstance(text, str):
            return ""
        unwrapped, _ = _unwrap_lecture_blocks(text)
        plain = _PLOT_FENCE_RE.sub("[图表略]", unwrapped)
        return plain.strip()

    async def _ensure_browser(self):
        if self._closed:
            return None
        if self._browser is not None and self._browser.is_connected():
            return self._browser
        from playwright.async_api import async_playwright

        if self._playwright is None:
            self._playwright = await async_playwright().start()
        channel = (self.config or {}).get("browser_channel") or None
        launch_kwargs = {"headless": True}
        if isinstance(channel, str) and channel.strip():
            launch_kwargs["channel"] = channel.strip()
        try:
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
        except Exception:
            if "channel" not in launch_kwargs:
                raise
            self._browser = await self._playwright.chromium.launch(headless=True)
        return self._browser

    async def render(self, content: str) -> list[bytes]:
        """Render ordered PNG pages in memory without fetching remote resources.

        Args:
            content: Complete markdown or lecture-fenced text to render.

        Returns:
            Ordered list of PNG page byte payloads.
        """
        if not isinstance(content, str) or not content.strip():
            return []
        unwrapped, _ = _unwrap_lecture_blocks(content)
        body_html = _markdown_to_html(unwrapped)
        document_html = (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<style>{_CARD_CSS}</style>"
            "<link rel='stylesheet' href='http://answer-card.local/katex/katex.min.css'>"
            "<script src='http://answer-card.local/katex/katex.min.js'></script>"
            "</head><body><div class='content'>"
            f"{body_html}"
            "</div></body></html>"
        )
        async with self._lock:
            if self._closed:
                return []
            browser = await self._ensure_browser()
            if browser is None:
                return []
            context = await browser.new_context(
                viewport={"width": 844, "height": 1200},
                device_scale_factor=2,
                locale="zh-CN",
            )
            assets_root = ASSETS.resolve()

            async def local_resource(route):
                request_url = urlsplit(route.request.url)
                if request_url.scheme not in {"http", "https"}:
                    await route.continue_()
                    return
                if request_url.hostname not in {"answer-card.local"}:
                    await route.abort()
                    return
                target = (assets_root / unquote(request_url.path).lstrip("/")).resolve()
                if not target.is_relative_to(assets_root) or not target.is_file():
                    await route.abort()
                    return
                mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                await route.fulfill(
                    status=200,
                    content_type=mime,
                    body=target.read_bytes(),
                )

            try:
                async with asyncio.timeout(_RENDER_TIMEOUT_SECONDS):
                    await context.route("**/*", local_resource)
                    page = await context.new_page()
                    await page.set_content(document_html, wait_until="load")
                    await page.evaluate(
                        """() => {
                        for (const image of document.querySelectorAll('.content img')) {
                            const span = document.createElement('span');
                            span.textContent = '[图片' + (image.alt ? '：' + image.alt : '') + ']';
                            image.replaceWith(span);
                        }
                        for (const element of document.querySelectorAll('.content pre, .content svg')) {
                            const available = element.parentElement.clientWidth;
                            if (available > 0 && element.scrollWidth > available) {
                                element.style.maxWidth = available + 'px';
                            }
                        }
                        }"""
                    )
                    await page.evaluate(
                        """async () => {
                        if (window.katex) {
                            for (const el of document.querySelectorAll('.content .math')) {
                                try {
                                    window.katex.render(el.textContent, el, {
                                        displayMode: el.classList.contains('display'),
                                        throwOnError: false,
                                        strict: 'ignore',
                                    });
                                } catch (e) {}
                            }
                        }
                        if (document.fonts && document.fonts.ready) {
                            await document.fonts.ready;
                        }
                        }"""
                    )
                    dims = await page.evaluate(
                        """() => {
                        const el = document.querySelector('.content');
                        const rectBottom = el ? Math.ceil(el.getBoundingClientRect().bottom + window.scrollY + 28) : 0;
                        const scrollH = Math.ceil(Math.max(
                            document.documentElement ? document.documentElement.scrollHeight : 0,
                            document.body ? document.body.scrollHeight : 0
                        ));
                        const scrollW = Math.ceil(Math.max(
                            document.documentElement ? document.documentElement.scrollWidth : 0,
                            document.body ? document.body.scrollWidth : 0
                        ));
                        return {
                            width: Math.max(1, Math.min(844, scrollW || 844)),
                            height: Math.max(1, Math.min(rectBottom || scrollH || 1, scrollH || rectBottom || 1)),
                        };
                        }"""
                    )
                    clip_width = int(dims["width"])
                    total_height = int(dims["height"])
                    max_page_height = 6000
                    pages: list[bytes] = []
                    if total_height > max_page_height:
                        # Split evenly so the last page is never a tiny sliver.
                        page_count = -(-total_height // max_page_height)
                        if page_count > _MAX_RENDER_PAGES:
                            raise ValueError(
                                f"Answer card exceeds maximum page limit ({page_count} > {_MAX_RENDER_PAGES})"
                            )
                        max_page_height = -(-total_height // page_count)
                    if total_height <= max_page_height:
                        pages.append(
                            await page.screenshot(
                                type="png",
                                full_page=True,
                                clip={
                                    "x": 0,
                                    "y": 0,
                                    "width": clip_width,
                                    "height": total_height,
                                },
                            )
                        )
                    else:
                        offset = 0
                        while offset < total_height:
                            clip_height = min(max_page_height, total_height - offset)
                            pages.append(
                                await page.screenshot(
                                    type="png",
                                    full_page=True,
                                    clip={
                                        "x": 0,
                                        "y": offset,
                                        "width": clip_width,
                                        "height": clip_height,
                                    },
                                )
                            )
                            offset += clip_height
                    return pages
            finally:
                await context.close()

    async def close(self):
        """Close the reusable headless browser and Playwright instance."""
        async with self._lock:
            self._closed = True
            browser, self._browser = self._browser, None
            pw, self._playwright = self._playwright, None
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass
            if pw is not None:
                try:
                    await pw.stop()
                except Exception:
                    pass
