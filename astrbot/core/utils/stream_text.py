"""Split model-authored paragraphs for message platforms."""

import re


class StreamTextBuffer:
    """Recognize model paragraphs incrementally without splitting fenced blocks."""

    def __init__(self):
        self._lines: list[str] = []
        self._line_parts: list[str] = []
        self._fence = ""
        self._math = False
        self._inline_ticks = 0

    @property
    def pending(self) -> str:
        """Return unfinished text for compatibility with non-streaming callers."""
        return "".join(self._lines) + "".join(self._line_parts)

    def feed(self, text: str, *, final: bool = False) -> list[str]:
        """Consume new characters once and return complete authored paragraphs.

        Args:
            text: Newly received text, excluding previously buffered characters.
            final: Flush unfinished text and reset state at a stream/media boundary.

        Returns:
            Complete paragraphs, including their original whitespace.
        """
        parts = []
        fragments = text.split("\n")
        for index, fragment in enumerate(fragments):
            if fragment:
                self._line_parts.append(fragment)
            if index == len(fragments) - 1:
                break
            line = "".join(self._line_parts)
            self._line_parts.clear()
            self._lines.append(line + "\n")
            content = line.removesuffix("\r")
            if self._fence:
                closing = re.fullmatch(r" {0,3}(`{3,}|~{3,})[ \t]*", content)
                if (
                    closing
                    and closing[1][0] == self._fence[0]
                    and len(closing[1]) >= len(self._fence)
                ):
                    self._fence = ""
                continue
            opening = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", content)
            if (
                opening
                and not self._math
                and not self._inline_ticks
                and (opening[1][0] != "`" or "`" not in opening[2])
            ):
                self._fence = opening[1]
                continue
            for token in re.finditer(r"`+|\$\$", content):
                if token[0][0] == "`":
                    if not self._math:
                        if self._inline_ticks == len(token[0]):
                            self._inline_ticks = 0
                        elif not self._inline_ticks:
                            self._inline_ticks = len(token[0])
                elif not self._inline_ticks:
                    cursor = token.start()
                    while cursor and content[cursor - 1] == "\\":
                        cursor -= 1
                    if (token.start() - cursor) % 2 == 0:
                        self._math = not self._math
            if not content.strip(" \t") and not self._math:
                paragraph = "".join(self._lines)
                if paragraph.strip():
                    parts.append(paragraph)
                    self._lines.clear()
                    self._inline_ticks = 0
                elif parts:
                    parts[-1] += paragraph
                    self._lines.clear()
        if final:
            remainder = self.pending
            if remainder:
                if remainder.strip() or not parts:
                    parts.append(remainder)
                else:
                    parts[-1] += remainder
            self._lines.clear()
            self._line_parts.clear()
            self._fence = ""
            self._math = False
            self._inline_ticks = 0
        return parts


def split_stream_text(text: str, *, final: bool = False) -> tuple[list[str], str]:
    """Use model-authored blank lines as message boundaries.

    Args:
        text: Pending model text.
        final: Whether to return the unfinished final paragraph.

    Returns:
        Complete paragraphs and the remaining unfinished text.
    """
    buffer = StreamTextBuffer()
    parts = buffer.feed(text, final=final)
    return parts, buffer.pending
