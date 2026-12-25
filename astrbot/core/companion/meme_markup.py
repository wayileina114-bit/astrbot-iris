"""Incremental, source-preserving parsing of local meme markers."""

import copy
import re
from urllib.parse import unquote, urlsplit

_MARKERS = re.compile(
    r"&&(?P<strict>[^&\r\n]{1,256})&&"
    r"|&&(?P<short>[^&\r\n]{1,256})&(?=[ \t]*(?:\r?\n|$))"
    r"|\[(?P<bracket>[^\[\]\r\n]{1,256})\]"
    r"|\((?P<paren>[^()\r\n]{1,256})\)"
    r"|(?<![\w:]):(?P<colon>[^:\s]{1,256}):(?![\w:])"
    r"|(?<![\w&])(?P<bare>(?i:meme:[0-9a-f]{12,64}))(?![\w&])"
)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_REASON = re.compile(r"</?(think|thinking|analysis|reasoning)\b[^>]*>", re.I)
_REFERENCE = re.compile(r"[^\s,;!?，。！？；：、]+")
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", re.I)
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp")


_URI = re.compile(r"(?:file|https?|data|base64):[^\s,，。！？；：、]+", re.I)
_LINK = re.compile(r"!?\[[^\]\r\n]*\]\([^)\r\n]*\)")


def _is_escaped(text: str, position: int) -> bool:
    """Check Markdown escape parity at a source position.

    Args:
        text: Original source text.
        position: Position of the possible delimiter.

    Returns:
        Whether an odd number of backslashes precedes the delimiter.
    """
    cursor = position
    while cursor and text[cursor - 1] == "\\":
        cursor -= 1
    return (position - cursor) % 2 == 1


class _ContextScanner:
    """Track literal regions across protocol lines without rendering Markdown."""

    _fence = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
    _reason = re.compile(r"</?(think|thinking|analysis|reasoning)\b[^>]*>", re.I)
    _ticks = re.compile(r"`+")
    MAX_DEPTH = 64

    def __init__(self):
        self.fence: tuple[str, int] | None = None
        self.reasoning: list[str] = []
        self.ticks = 0
        self.comment = False
        self.link: tuple[str, int] | None = None
        self.overflow = False
        self.pending_from = None

    @property
    def active(self) -> bool:
        """Return whether a protected region continues from the previous line."""
        return bool(
            self.fence or self.reasoning or self.ticks or self.comment or self.link
        )

    def scan(
        self, line: str, *, literal_ticks: set[int] | None = None
    ) -> list[tuple[int, int]]:
        """Locate protected spans and retain unfinished context for the next line.

        Args:
            line: One original source line, including its line ending.
            literal_ticks: Backtick runs that cannot open a matched code span,
                expressed as character offsets in this line.

        Returns:
            Ordered non-overlapping protected character intervals.
        """
        spans = [
            match.span()
            for pattern in (_LINK, _URI)
            for match in pattern.finditer(line)
        ]
        for match in _REFERENCE.finditer(line):
            token = match[0]
            filename = token.strip("\"'`<>()[]{}，。！？；：、,.!?;:")
            if (
                "/" in token
                or "\\" in token
                or re.search(r"(?:file|https?|data|base64):", token, re.I)
                or _DOMAIN.search(token)
                or unquote(filename).lower().endswith(_IMAGE_SUFFIXES)
            ):
                spans.append(match.span())
        fence = self._fence.match(line.rstrip("\r\n"))
        if self.fence:
            if (
                fence
                and fence[1][0] == self.fence[0]
                and len(fence[1]) >= self.fence[1]
                and not fence[2].strip()
            ):
                self.fence = None
            return [(0, len(line))]
        if not self.active and fence and not (fence[1][0] == "`" and "`" in fence[2]):
            self.fence = (fence[1][0], len(fence[1]))
            return [(0, len(line))]
        if not self.active and (
            line.startswith("    ") or line.lstrip(" ").startswith("\t")
        ):
            return [(0, len(line))]

        ignored_ticks = literal_ticks or set()
        start = 0 if self.active else None
        cursor = 0
        plain_label_end = 0
        while cursor < len(line):
            if self.comment:
                end = line.find("-->", cursor)
                if end < 0:
                    break
                cursor = end + 3
                self.comment = False
                spans.append((start or 0, cursor))
                start = None
                continue
            if self.ticks:
                match = self._ticks.search(line, cursor)
                if not match:
                    break
                cursor = match.end()
                if len(match[0]) == self.ticks:
                    self.ticks = 0
                    self.pending_from = None
                    spans.append((start or 0, cursor))
                    start = None
                continue
            if self.reasoning:
                match = self._reason.search(line, cursor)
                if not match:
                    break
                cursor = match.end()
                tag_name = match[1].lower()
                if match[0].startswith("</"):
                    if tag_name in self.reasoning:
                        while self.reasoning and self.reasoning.pop() != tag_name:
                            pass
                        if not self.reasoning:
                            spans.append((start or 0, cursor))
                            start = None
                else:
                    if len(self.reasoning) >= self.MAX_DEPTH:
                        self.overflow = True
                        break
                    self.reasoning.append(tag_name)
                continue
            if self.link:
                phase, depth = self.link
                opening, closing = ("[", "]") if phase == "label" else ("(", ")")
                if not _is_escaped(line, cursor):
                    if line[cursor] == opening:
                        depth += 1
                        if depth > self.MAX_DEPTH:
                            self.overflow = True
                            break
                        self.link = (phase, depth)
                    elif line[cursor] == closing:
                        depth -= 1
                        if depth > 0:
                            self.link = (phase, depth)
                        elif phase == "label":
                            if cursor + 1 < len(line) and line[cursor + 1] == "(":
                                self.link = ("dest", 1)
                                cursor += 2
                                continue
                            self.link = None
                            plain_label_end = cursor + 1
                            start = None
                        else:
                            self.link = None
                            cursor += 1
                            spans.append((start or 0, cursor))
                            start = None
                            continue
                cursor += 1
                continue

            char = line[cursor]
            if char == "\\" and cursor + 1 < len(line):
                cursor += 2
                continue
            if line.startswith("<!--", cursor) and not _is_escaped(line, cursor):
                start = cursor
                self.comment = True
                cursor += 4
                continue
            if char == "`" and not _is_escaped(line, cursor):
                match = self._ticks.match(line, cursor)
                if match:
                    if cursor not in ignored_ticks:
                        start = cursor
                        self.ticks = len(match[0])
                        self.pending_from = cursor
                    cursor = match.end()
                    continue
            if char == "<" and not _is_escaped(line, cursor):
                match = self._reason.match(line, cursor)
                if match and not match[0].startswith("</"):
                    start = cursor
                    self.reasoning.append(match[1].lower())
                    cursor = match.end()
                    continue
            if (
                cursor >= plain_label_end
                and not _is_escaped(line, cursor)
                and (
                    char == "["
                    or (char == "!" and cursor + 1 < len(line) and line[cursor + 1] == "[")
                )
            ):
                bracket_pos = cursor + 1 if char == "!" else cursor
                depth = 1
                probe_pos = bracket_pos + 1
                close_pos = -1
                while probe_pos < len(line):
                    if not _is_escaped(line, probe_pos):
                        if line[probe_pos] == "[":
                            depth += 1
                            if depth > self.MAX_DEPTH:
                                self.overflow = True
                                break
                        elif line[probe_pos] == "]":
                            depth -= 1
                            if depth == 0:
                                close_pos = probe_pos
                                break
                    probe_pos += 1
                if self.overflow:
                    break
                if close_pos >= 0 and close_pos + 1 < len(line) and line[close_pos + 1] == "(":
                    start = cursor
                    self.link = ("label", 1)
                    cursor = bracket_pos + 1
                    continue
            cursor += 1
        if start is not None:
            spans.append((start, len(line)))
        merged = []
        for begin, end in sorted(spans):
            if merged and begin <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((begin, end))
        return merged


class MemeMarkupParser:
    """Parse category requests while incrementally preserving literal source.

    Args:
        categories: Current category keys supplied by the host.
        alternative: Recognize bracket, parenthesis and colon markers.
        loose: Recognize a category on its own line.
        repeated: Recognize repeated category keys on their own line.
        remove_invalid: Remove unrecognized bracket and parenthesis markers.
        strip_references: Remove generated standalone image reference lines.
        filter_all: Apply the configured final marker cleanup after selections.

    Notes:
        Only LF ends a protocol line. Unmatched inline code needs bounded replay
        because a later closer can make earlier markers literal. Oversized lines,
        ambiguous spans, and excessive nesting pass through as original text for
        the remainder of this response; diagnostics describe the resource limit.
        No network, filesystem, provider or delivery work occurs here.
    """

    MAX_LINE = 16384

    def __init__(
        self,
        categories=(),
        *,
        alternative=False,
        loose=False,
        repeated=False,
        remove_invalid=False,
        strip_references=False,
        filter_all=False,
    ):
        self.categories = frozenset(categories)
        self.alternative = alternative
        self.loose = loose
        self.repeated = repeated
        self.remove_invalid = remove_invalid
        self.strip_references = strip_references
        self.filter_all = filter_all
        self._selected = []
        self._line = ""
        self._emitted = 0
        self._context = _ContextScanner()
        self._pending_lines = []
        self._pending_size = 0
        self._pending_context = None
        self._pending_emitted = 0
        self._passthrough = False
        self._finished = False
        self.diagnostics = []

    @property
    def selections(self):
        """Return distinct validated category requests in source order."""
        return tuple(self._selected)

    def feed(self, text):
        """Consume a delta and emit the prefix whose meaning is fixed.

        Args:
            text: Newly received source, not the accumulated response.

        Returns:
            Visible text that can be delivered before the producer finishes.

        Raises:
            RuntimeError: The parser has already been finished.
        """
        if self._finished:
            raise RuntimeError("Cannot feed a finished meme parser")
        output = []
        # Other Unicode line separators remain ordinary protocol content.
        parts = text.split("\n")
        for index, body in enumerate(parts):
            part = body + ("\n" if index < len(parts) - 1 else "")
            if not part:
                continue
            if self._passthrough:
                output.append(part)
                continue
            self._line += part
            if self._pending_size + len(self._line) > self.MAX_LINE:
                output.append(
                    "".join(self._pending_lines)[self._pending_emitted :]
                    + self._line[self._emitted :]
                )
                self._pending_lines.clear()
                self._pending_size = 0
                self._pending_context = None
                self._pending_emitted = 0
                self._line = ""
                self._emitted = 0
                self._passthrough = True
                self.diagnostics.append("line_limit_exceeded")
                continue
            if self._line.endswith("\n"):
                output.append(self._consume_line())
                continue
            if self._pending_lines:
                continue
            probe = copy.deepcopy(self._context)
            protected = probe.scan(self._line)
            if probe.overflow:
                output.append(self._line[self._emitted :])
                self._line = ""
                self._emitted = 0
                self._passthrough = True
                self.diagnostics.append("context_limit_exceeded")
                continue
            boundary = self._stable_boundary(protected, probe)
            if boundary > self._emitted:
                output.append(self._render(protected, boundary, complete=False))
                self._emitted = boundary
        return "".join(output)

    def finish(self):
        """Finalize buffered source at end of stream and emit remaining text."""
        if self._finished:
            return ""
        self._finished = True
        if self._passthrough:
            remaining = (
                "".join(self._pending_lines)[self._pending_emitted :]
                + self._line[self._emitted :]
            )
            self._pending_lines.clear()
            self._pending_size = 0
            self._pending_context = None
            self._pending_emitted = 0
            self._line = ""
            self._emitted = 0
            return remaining
        output = []
        if self._line:
            output.append(self._consume_line())
        if self._pending_lines:
            output.append(self._flush_pending(final=True))
        return "".join(output)

    def _stable_boundary(self, protected, context):
        """Compute the furthest offset in self._line safe to emit while streaming."""
        line = self._line
        if not line or context.ticks:
            return self._emitted
        if self._emitted == 0 and not self._context.active:
            stripped = line.strip()
            if not stripped:
                return 0
            if re.match(r"^ {0,3}(?:`{1,2}|~{1,2})\Z", line):
                return 0
            if self.strip_references and (
                not any(ch.isspace() for ch in stripped)
                or stripped.startswith("![")
            ):
                return 0
            if self.loose or self.repeated:
                return 0
        boundary = len(line)
        if context.comment:
            pos = line.rfind("<!--")
            if pos >= self._emitted:
                boundary = min(boundary, pos)
        if context.link:
            for opener in ("![", "["):
                pos = line.rfind(opener)
                if pos >= self._emitted:
                    boundary = min(boundary, pos)
        if context.reasoning:
            match = None
            for candidate in _REASON.finditer(line):
                if not candidate[0].startswith("</"):
                    match = candidate
            if match and match.start() >= self._emitted:
                boundary = min(boundary, match.start())
        # Hold back incomplete trailing HTML comment or reasoning tag prefixes.
        lt_pos = line.rfind("<", self._emitted, boundary)
        if lt_pos >= self._emitted and ">" not in line[lt_pos:boundary]:
            tail = line[lt_pos:boundary]
            if tail in {"<", "<!", "<!-"}:
                boundary = min(boundary, lt_pos)
            else:
                tag = re.match(r"^</?([a-zA-Z_]*)\Z", tail)
                if tag:
                    fragment = tag[1].lower()
                    if not fragment or any(
                        name.startswith(fragment)
                        or (
                            fragment.startswith(name)
                            and (
                                len(fragment) == len(name)
                                or not fragment[len(name)].isalnum()
                                and fragment[len(name)] != "_"
                            )
                        )
                        for name in ("think", "thinking", "analysis", "reasoning")
                    ):
                        boundary = min(boundary, lt_pos)
        # Hold back trailing escape or possible marker opener at the end of delta.
        if boundary > self._emitted and line[boundary - 1] == "\\":
            boundary -= 1
        # Hold back unclosed `[` or trailing `[...]` that could become a Markdown link.
        scan_idx = self._emitted
        while scan_idx < boundary:
            if any(a <= scan_idx < b for a, b in protected) or _is_escaped(line, scan_idx):
                scan_idx += 1
                continue
            if line[scan_idx] == "[":
                depth = 1
                probe_idx = scan_idx + 1
                close_idx = -1
                while probe_idx < len(line):
                    if not _is_escaped(line, probe_idx):
                        if line[probe_idx] == "[":
                            depth += 1
                        elif line[probe_idx] == "]":
                            depth -= 1
                            if depth == 0:
                                close_idx = probe_idx
                                break
                    probe_idx += 1
                if close_idx < 0 or close_idx == len(line) - 1:
                    opener_start = (
                        scan_idx - 1
                        if scan_idx > self._emitted
                        and line[scan_idx - 1] == "!"
                        and not _is_escaped(line, scan_idx - 1)
                        else scan_idx
                    )
                    boundary = min(boundary, opener_start)
                    break
            scan_idx += 1
        # Inspect matched markers so streaming never cuts inside a marker or
        # emits one whose trailing token/lookahead context is still open.
        resolved_spans = []
        for match in _MARKERS.finditer(line):
            if match.start() < self._emitted:
                continue
            if match.start() >= boundary:
                break
            if (
                any(a < match.end() and b > match.start() for a, b in protected)
                or _is_escaped(line, match.start())
            ):
                continue
            if match.end() > boundary:
                boundary = min(boundary, match.start())
                break
            kind = match.lastgroup
            if kind == "bare" and not self.filter_all:
                continue
            trailing = line[match.end() :]
            if kind == "short":
                boundary = min(boundary, match.start())
                break
            if not re.search(r"[\s,;!?，。！？；：、]", trailing):
                boundary = min(boundary, match.start())
                break
            if (
                kind == "paren"
                and re.search(r"[a-zA-Z]\s*$", line[: match.start()])
                and not trailing.strip()
            ):
                boundary = min(boundary, match.start())
                break
            resolved_spans.append(match.span())
        # Hold back incomplete marker openers near the right edge without
        # re-scanning delimiters that belong to an already-resolved marker.
        scan_start = max(self._emitted, boundary - 262)
        for idx in range(scan_start, boundary):
            if (
                any(a <= idx < b for a, b in protected)
                or any(a <= idx < b for a, b in resolved_spans)
                or _is_escaped(line, idx)
            ):
                continue
            ch = line[idx]
            if ch == "`":
                boundary = min(boundary, idx)
                break
            if ch == "&":
                if idx + 1 == boundary:
                    boundary = min(boundary, idx)
                    break
                if line[idx + 1] == "&" and "&" not in line[idx + 2 : boundary]:
                    boundary = min(boundary, idx)
                    break
                continue
            if self.alternative or self.filter_all:
                if ch == "[" and "]" not in line[idx + 1 : boundary]:
                    boundary = min(boundary, idx)
                    break
                if ch == "(" and ")" not in line[idx + 1 : boundary]:
                    boundary = min(boundary, idx)
                    break
                if ch == ":" and re.fullmatch(r":[^:\s]{0,256}", line[idx:boundary]):
                    boundary = min(boundary, idx)
                    break
        # Also hold back trailing `meme:` bare prefix when filter_all is active.
        if self.filter_all:
            bare_match = re.search(
                r"(?<![\w&])(?i:m(?:e(?:m(?:e(?::[0-9a-f]{0,64})?)?)?)?)\Z",
                line[self._emitted : boundary],
            )
            if bare_match and bare_match.group(0):
                boundary = min(boundary, self._emitted + bare_match.start())
        # Never split a protected span across streaming emissions.
        for a, b in protected:
            if a < boundary < b:
                boundary = min(boundary, a)
        return max(self._emitted, boundary)

    def _flush_pending(self, *, final=False):
        """Resolve buffered lines after an unclosed inline-code backtick run."""
        if not self._pending_lines:
            return ""
        pending_lines = list(self._pending_lines)
        pending_context = self._pending_context
        pending_emitted = self._pending_emitted
        self._pending_lines.clear()
        self._pending_size = 0
        self._pending_context = None
        self._pending_emitted = 0
        if not final:
            # The inline code span closed on the final buffered line: earlier lines
            # are literal code, and the closing line renders normally from its end.
            prefix = "".join(pending_lines[:-1])[pending_emitted:]
            last_line = pending_lines[-1]
            # Recompute protected spans on the last line from the state before it.
            replay = copy.deepcopy(pending_context)
            for earlier in pending_lines[:-1]:
                replay.scan(earlier)
            protected = replay.scan(last_line)
            self._context = replay
            saved_line, saved_emitted = self._line, self._emitted
            self._line, self._emitted = last_line, 0
            try:
                tail = self._render(protected, len(last_line), complete=True)
            finally:
                self._line, self._emitted = saved_line, saved_emitted
            return prefix + tail
        # Reached EOF or paragraph break without closing the backtick run:
        # replay buffered lines treating the unmatched opening backtick as literal.
        self._context = copy.deepcopy(pending_context)
        first_probe = copy.deepcopy(pending_context)
        first_probe.scan(pending_lines[0])
        literal_positions = (
            {first_probe.pending_from}
            if first_probe.pending_from is not None
            else set()
        )
        output = []
        for index, buffered in enumerate(pending_lines):
            saved_line, saved_emitted = self._line, self._emitted
            self._line = buffered
            self._emitted = pending_emitted if index == 0 else 0
            try:
                output.append(
                    self._consume_line(
                        literal_ticks=literal_positions if index == 0 else None
                    )
                )
            finally:
                self._line, self._emitted = saved_line, saved_emitted
        if self._pending_lines:
            output.append(self._flush_pending(final=True))
        return "".join(output)

    def _consume_line(self, *, literal_ticks=None):
        """Finalize the current line buffer into visible text and selections."""
        line = self._line
        emitted = self._emitted
        self._line = ""
        self._emitted = 0
        if self._pending_lines:
            self._pending_lines.append(line)
            self._pending_size += len(line)
            self._context.scan(line, literal_ticks=literal_ticks)
            if self._context.overflow:
                raw = "".join(self._pending_lines)[self._pending_emitted :]
                self._pending_lines.clear()
                self._pending_size = 0
                self._pending_context = None
                self._pending_emitted = 0
                self._passthrough = True
                self.diagnostics.append("context_limit_exceeded")
                return raw
            if not self._context.ticks:
                return self._flush_pending(final=False)
            if not line.strip():
                return self._flush_pending(final=True)
            return ""
        before_context = copy.deepcopy(self._context)
        protected = self._context.scan(line, literal_ticks=literal_ticks)
        if self._context.overflow:
            self._passthrough = True
            self.diagnostics.append("context_limit_exceeded")
            return line[emitted:]
        if self._context.ticks and not self._finished:
            self._pending_context = before_context
            self._pending_lines = [line]
            self._pending_size = len(line)
            self._pending_emitted = emitted
            return ""
        if self._context.ticks and self._finished:
            ignored = set(literal_ticks or ())
            if self._context.pending_from is not None:
                ignored.add(self._context.pending_from)
            self._context = before_context
            protected = self._context.scan(line, literal_ticks=ignored)
            if self._context.overflow:
                self._passthrough = True
                self.diagnostics.append("context_limit_exceeded")
                return line[emitted:]
        if (
            self.strip_references
            and not emitted
            and not before_context.active
            and not self._context.active
            and self._is_image_reference(line)
        ):
            return ""
        self._line = line
        self._emitted = emitted
        try:
            return self._render(protected, len(line), complete=True)
        finally:
            self._line = ""
            self._emitted = 0

    def _render(self, protected, boundary, *, complete):
        """Apply configured marker edits inside a stable source interval.

        Args:
            protected: Literal spans in the original current line.
            boundary: Source offset ending the stable interval.
            complete: Whether standalone category matching is now decidable.

        Returns:
            Visible text after the previous emitted offset and before boundary.
        """
        line = self._line
        edits = []
        for match in _MARKERS.finditer(line):
            if match.start() < self._emitted or match.end() > boundary:
                continue
            kind = match.lastgroup
            if (
                kind == "bare"
                or any(a < match.end() and b > match.start() for a, b in protected)
                or _is_escaped(line, match.start())
            ):
                continue
            if kind == "paren":
                before, after = line[: match.start()], line[match.end() :]
                if (
                    re.search(r"[a-zA-Z0-9_]$", before)
                    or re.match(r"[a-zA-Z0-9_]", after)
                    or re.search(r"[a-zA-Z]\s*$", before)
                    and re.match(r"\s*[a-zA-Z]", after)
                ):
                    continue
            value = match[kind].strip()
            valid = value in self.categories
            consume = (
                kind == "strict"
                or kind == "short"
                and valid
                or self.alternative
                and kind in {"bracket", "paren", "colon"}
                and (valid or self.remove_invalid and kind in {"bracket", "paren"})
            )
            if consume:
                edits.append(match.span())
                if valid and value not in self._selected:
                    self._selected.append(value)
        if (
            complete
            and not self._emitted
            and not edits
            and not protected
            and (self.loose or self.repeated)
        ):
            word = line.strip().rstrip("。！？，、.!?,")
            value = word if self.loose and word in self.categories else ""
            if not value and self.repeated:
                value = next(
                    (
                        key
                        for key in sorted(
                            self.categories, key=lambda item: (-len(item), item)
                        )
                        if len(key) >= 2
                        and len(word) >= 2 * len(key)
                        and word == key * (len(word) // len(key))
                    ),
                    "",
                )
            if value and not line.startswith(("    ", "\t")):
                start = len(line) - len(line.lstrip())
                edits.append((start, start + len(word)))
                if value not in self._selected:
                    self._selected.append(value)
        parts, previous = [], self._emitted
        for start, end in edits:
            parts.append(line[previous:start])
            previous = end
        parts.append(line[previous:boundary])
        visible = "".join(parts)
        if self.filter_all:
            # The emitted plain prefix still supplies regex boundary context;
            # dropping it could turn a URI colon into a removable marker opener.
            prefix = line[self._emitted - 1 : self._emitted] if self._emitted else ""
            visible = _MARKERS.sub("", prefix + visible)[len(prefix) :]
        return visible

    @staticmethod
    def _is_image_reference(line):
        """Detect a standalone generated image path, URL, data URI or Markdown image."""
        stripped = line.strip()
        if not stripped:
            return False
        if re.fullmatch(
            r"(?:data:image/(?:jpe?g|png|gif|webp);base64,|base64://)[a-z0-9+/=_-]+",
            stripped,
            re.I,
        ):
            return True
        candidate = stripped
        markdown_img = re.fullmatch(r"!\[[^\]\r\n]*\]\(([^)\r\n]+)\)", stripped)
        if markdown_img:
            candidate = markdown_img[1].strip().strip("<>\"'")
        else:
            if any(ch.isspace() for ch in stripped):
                return False
            candidate = stripped.strip("\"'`<>()[]")
        if not candidate:
            return False
        if re.fullmatch(
            r"(?:data:image/(?:jpe?g|png|gif|webp);base64,|base64://)[a-z0-9+/=_-]+",
            candidate,
            re.I,
        ):
            return True
        parsed = urlsplit(candidate)
        target_path = unquote(parsed.path if parsed.scheme else candidate)
        lowered = target_path.lower()
        if lowered.endswith(_IMAGE_SUFFIXES):
            if markdown_img or parsed.scheme.lower() in {"file", "http", "https"}:
                return True
            if "/" in target_path or "\\" in target_path:
                return True
        parts = [
            segment.lower()
            for segment in target_path.replace("\\", "/").split("/")
            if segment
        ]
        return any(
            parts[i : i + 2] == ["plugin_data", "meme_manager"]
            for i in range(len(parts) - 1)
        )
