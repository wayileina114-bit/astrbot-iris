"""Incremental public/private reply separation without keyword censorship."""

import json
import re
from dataclasses import dataclass, field

_REPLY_FIELDS = frozenset({"choice", "delivery", "reply", "private"})
_REPLY_OPENING = re.compile(
    r'\s*(?:```(?:json)?[ \t\r]*\n\s*)?\{\s*(?=")', re.IGNORECASE
)
# Some models open with a short label before the envelope, e.g. a markdown
# heading or "here is the JSON". Only text that cannot be a reply itself is
# skipped, and it must be followed by the object or its code fence.
_LEAD_IN = re.compile(
    r"\s*(?:(?:#{1,6}[ \t][^\n]{0,80}|"
    r"(?:好的|以下是|这是)[^\n]{0,40}[:：])[ \t]*\n+)+"
    r"(?=(?:```(?:json)?[ \t\r]*\n)?\s*\{)",
    re.IGNORECASE,
)
_KEY_DECODER = json.JSONDecoder()
_LAYOUT_DECODER = json.JSONDecoder(strict=False)
_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_INVALID_LITERAL_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_PUBLIC_LAYOUT = "\t\r\n"
_STANDARD_STRING_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
}
_LENIENT_PUNCT_ESCAPES = frozenset(
    "~*_'`!?()[]{}#+-.|><&%$^=:;,@～—…·•、。，！？：；（）【】「」『』《》〈〉“”‘’"
)


def _normalize_lenient_escapes(raw: str) -> str:
    """Strip non-standard backslashes before punctuation inside JSON strings."""
    if "\\" not in raw:
        return raw
    out: list[str] = []
    in_string = False
    index = 0
    length = len(raw)
    while index < length:
        char = raw[index]
        if not in_string:
            if char == '"':
                in_string = True
            out.append(char)
            index += 1
            continue
        if char == '"':
            in_string = False
            out.append(char)
            index += 1
            continue
        if char == "\\":
            if index + 1 >= length:
                out.append(char)
                index += 1
                continue
            nxt = raw[index + 1]
            if nxt in _STANDARD_STRING_ESCAPES or nxt == "u":
                out.append("\\")
                out.append(nxt)
                index += 2
                continue
            if nxt in _LENIENT_PUNCT_ESCAPES:
                out.append(nxt)
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _escape_public_layout(raw):
    """Escape literal layout whitespace in the one top-level public string."""
    if not raw.startswith("{"):
        return raw
    start = _JSON_SPACE.match(raw, 1).end()
    while start < len(raw) and raw[start] == '"':
        key, end = _KEY_DECODER.raw_decode(raw, start)
        colon = _JSON_SPACE.match(raw, end).end()
        if raw[colon : colon + 1] != ":":
            break
        value = _JSON_SPACE.match(raw, colon + 1).end()
        if key == "reply" and raw[value : value + 1] == '"':
            _, end = _LAYOUT_DECODER.raw_decode(raw, value)
            token = raw[value:end]
            if not _INVALID_LITERAL_CONTROL.search(token):
                token = (
                    token.replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")
                )
                return raw[:value] + token + raw[end:]
            break
        _, end = _KEY_DECODER.raw_decode(raw, value)
        comma = _JSON_SPACE.match(raw, end).end()
        if raw[comma : comma + 1] != ",":
            break
        start = _JSON_SPACE.match(raw, comma + 1).end()
    return raw


def has_reply_envelope_prefix(text: str) -> bool:
    """Identify a possible reply envelope before interpreting reasoning tags."""
    text = _LEAD_IN.sub("", text, count=1)
    opening = _REPLY_OPENING.match(text)
    if opening is None:
        return False
    try:
        key, end = _KEY_DECODER.raw_decode(text, opening.end())
    except json.JSONDecodeError:
        return False
    return key.casefold() in _REPLY_FIELDS and text[end:].lstrip().startswith(":")


def _could_be_lead_in(text: str) -> bool:
    """Whether a partial buffer may still become a bounded leading label.

    Args:
        text: Text accumulated so far at the start of a reply.

    Returns:
        True while the text is still a prefix of something `_LEAD_IN` accepts,
        so the parser may keep waiting for the rest of the label.
    """
    if not text or len(text) > 160:
        return False
    stripped = text.lstrip(" \t\r\n")
    if not stripped:
        return True
    # The object itself arrives in pieces: a lone "{" or an unfinished code
    # fence is still a valid opening, so keep waiting instead of letting the
    # parser reject the first chunk.
    if stripped.startswith("{"):
        return True
    if stripped.startswith("`"):
        header = stripped.rstrip(" \t\r").lower()
        return any(item.startswith(header) for item in ("```", "```json"))
    # Inside a label line, wait for that line to finish.
    head, newline, _rest = stripped.partition("\n")
    if not newline:
        return head.startswith("#") or head.startswith(("好的", "以下是", "这是"))
    # The label line is complete. Only a fenced object may still need one more
    # chunk before `_REPLY_OPENING` can match it.
    body = _rest.lstrip(" \t\r\n")
    return body.startswith("`") and "\n" not in body


@dataclass(frozen=True)
class ReplyEvent:
    """One decoded public decision, text delta or completed private payload."""

    kind: str
    text: str = ""
    choice: str | None = None
    data: dict = field(default_factory=dict)


class EnvelopeError(ValueError):
    """A model result has no unambiguous public projection."""


class ReplyEnvelope:
    """Decode the public JSON string before the full private trailer is available."""

    def __init__(self):
        self._raw = []
        self._buffer = ""
        self._lead_in_checked = False
        self._lead_in_skipped = 0
        self._phase = "start"
        self._fenced = False
        self._key = None
        self._seen = set()
        self._choice = None
        self._delivery = None
        self._reply = []
        self._reply_opened = False
        self._finished = False
        self._decoder = json.JSONDecoder()

    @property
    def reply_complete(self) -> bool:
        """Whether the public reply string has opened and reached its closing quote."""
        return self._reply_opened and self._phase != "body"

    def feed(self, text):
        """Decode one model text delta, exposing only a confirmed public reply.

        Args:
            text: An arbitrary Unicode delta, possibly splitting escapes or fields.

        Returns:
            A participation decision and/or public text increments.

        Raises:
            EnvelopeError: The model output violates the explicit channel schema.
        """
        if self._finished:
            if text.strip():
                raise EnvelopeError("Text after completed reply")
            return []
        self._raw.append(text)
        if self._phase in {"tail", "deferred"}:
            return []
        self._buffer += text
        if not self._lead_in_checked:
            # A leading label arrives in pieces. Wait until the object or its
            # fence is visible, then drop only text that cannot be a reply.
            if not _REPLY_OPENING.match(self._buffer) and not _LEAD_IN.search(
                self._buffer
            ):
                # Only hold back while the text could still become a bounded
                # label. Prose or a truncated object must fail immediately.
                if _could_be_lead_in(self._buffer):
                    return []
            self._lead_in_checked = True
            stripped = _LEAD_IN.sub("", self._buffer, count=1)
            self._lead_in_skipped = len(self._buffer) - len(stripped)
            self._buffer = stripped
        position = 0
        events = []
        public = []
        while position < len(self._buffer):
            char = self._buffer[position]
            if self._phase != "body" and char.isspace():
                position += 1
                continue
            if self._phase == "start":
                if char == "`" and not self._fenced:
                    line, newline, _ = self._buffer[position:].partition("\n")
                    header = line.rstrip(" \t\r").lower()
                    allowed = ("```", "```json")
                    if not newline and any(item.startswith(header) for item in allowed):
                        break
                    if not newline or header not in allowed:
                        raise EnvelopeError("Invalid reply code fence")
                    self._fenced = True
                    position += len(line) + 1
                    continue
                if char != "{":
                    raise EnvelopeError("Reply must start with an object")
                self._phase = "key"
                position += 1
            elif self._phase == "key":
                if char != '"':
                    raise EnvelopeError("Reply field must have a string name")
                try:
                    key, end = self._decoder.raw_decode(self._buffer, position)
                except json.JSONDecodeError:
                    break
                if key not in _REPLY_FIELDS or key in self._seen:
                    raise EnvelopeError("Unknown or duplicate reply field")
                self._key = key
                self._seen.add(key)
                self._phase = "colon"
                position = end
            elif self._phase == "colon":
                if char != ":":
                    raise EnvelopeError("Missing reply field separator")
                self._phase = "value"
                position += 1
            elif self._phase == "value":
                if self._key == "private":
                    self._phase = "tail" if self._reply_opened else "deferred"
                    break
                if self._key == "reply":
                    if char != '"':
                        raise EnvelopeError("Public reply must be a string")
                    if self._choice is None or self._delivery is None:
                        self._phase = "deferred"
                        break
                    self._reply_opened = True
                    self._phase = "body"
                    position += 1
                    events.append(
                        ReplyEvent(
                            "decision",
                            choice=self._choice,
                            data={"delivery": self._delivery},
                        )
                    )
                    continue
                try:
                    value, end = self._decoder.raw_decode(self._buffer, position)
                except json.JSONDecodeError:
                    break
                if self._key == "choice":
                    if value not in ("continue", "silent", "end", "wait"):
                        raise EnvelopeError("Invalid participation choice")
                    self._choice = value
                elif self._key == "delivery":
                    if value not in ("text", "voice"):
                        raise EnvelopeError("Invalid delivery mode")
                    self._delivery = value
                position = end
                self._phase = "after"
            elif self._phase == "body":
                if char == '"':
                    self._phase = "after"
                    position += 1
                    continue
                if char == "\\":
                    if position + 1 >= len(self._buffer):
                        break
                    escape = self._buffer[position + 1]
                    if escape == "u":
                        if position + 6 > len(self._buffer):
                            break
                        digits = self._buffer[position + 2 : position + 6]
                        if not re.fullmatch(r"[0-9a-fA-F]{4}", digits):
                            raise EnvelopeError("Invalid Unicode escape")
                        code = int(digits, 16)
                        consumed = 6
                        if 0xD800 <= code <= 0xDBFF:
                            if position + 12 > len(self._buffer):
                                break
                            if self._buffer[position + 6 : position + 8] != "\\u":
                                raise EnvelopeError("Invalid Unicode surrogate pair")
                            digits = self._buffer[position + 8 : position + 12]
                            if not re.fullmatch(r"[0-9a-fA-F]{4}", digits):
                                raise EnvelopeError("Invalid Unicode surrogate pair")
                            low = int(digits, 16)
                            if not 0xDC00 <= low <= 0xDFFF:
                                raise EnvelopeError("Invalid Unicode surrogate pair")
                            code = 0x10000 + ((code - 0xD800) << 10) + low - 0xDC00
                            consumed = 12
                        elif 0xDC00 <= code <= 0xDFFF:
                            raise EnvelopeError("Unpaired Unicode surrogate")
                        decoded = chr(code)
                    else:
                        if escape in _STANDARD_STRING_ESCAPES:
                            decoded = _STANDARD_STRING_ESCAPES[escape]
                        elif escape in _LENIENT_PUNCT_ESCAPES:
                            decoded = escape
                        else:
                            raise EnvelopeError("Invalid string escape")
                        consumed = 2
                else:
                    code = ord(char)
                    if 0xD800 <= code <= 0xDFFF:
                        raise EnvelopeError("Unpaired literal public Unicode surrogate")
                    if code < 32 and char not in _PUBLIC_LAYOUT:
                        raise EnvelopeError("Invalid public string control character")
                    decoded, consumed = char, 1
                if self._choice in {"silent", "wait"}:
                    raise EnvelopeError(
                        "A non-speaking choice cannot contain public text"
                    )
                public.append(decoded)
                position += consumed
            elif self._phase == "after":
                if char == ",":
                    self._phase = "key"
                elif char == "}":
                    self._phase = "tail"
                    break
                else:
                    raise EnvelopeError("Invalid reply field boundary")
                position += 1
        self._buffer = (
            "" if self._phase in {"tail", "deferred"} else self._buffer[position:]
        )
        if public:
            chunk = "".join(public)
            self._reply.append(chunk)
            events.append(ReplyEvent("text", text=chunk))
        return events

    def finish(self):
        """Validate the complete result and release any deferred public reply.

        Returns:
            Any deferred decision and public text, followed by private state.

        Raises:
            EnvelopeError: The reply is truncated or its final schema is inconsistent.
        """
        if self._finished:
            return []

        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise EnvelopeError("Duplicate JSON field")
                result[key] = value
            return result

        raw = "".join(self._raw)
        if self._lead_in_skipped:
            raw = raw[self._lead_in_skipped :]
        if self._fenced:
            # Validate the closing line before committing the private trailer.
            _, _, fenced_body = raw.strip().partition("\n")
            raw, newline, footer = fenced_body.rpartition("\n")
            if not newline or footer.strip() != "```":
                raise EnvelopeError("Invalid closing reply code fence")
        try:
            raw = raw.lstrip(" \t\r\n")
            decoder = json.JSONDecoder(object_pairs_hook=unique)
            try:
                result, end = decoder.raw_decode(raw)
            except json.JSONDecodeError:
                raw = _normalize_lenient_escapes(raw)
                try:
                    result, end = decoder.raw_decode(raw)
                except json.JSONDecodeError:
                    raw = _escape_public_layout(raw)
                    result, end = decoder.raw_decode(raw)
        except (ValueError, TypeError) as error:
            raise EnvelopeError("Incomplete or malformed reply") from error
        # A complete object can be followed by stray closing punctuation.
        # Keep rejecting trailing text or another object.
        if raw[end:].strip(' \t\r\n"}'):
            raise EnvelopeError("Text after reply object")
        if (
            not isinstance(result, dict)
            or set(result) - _REPLY_FIELDS
            or not isinstance(result.get("private", {}), dict)
        ):
            raise EnvelopeError("Reply projection does not match its final schema")
        choice, delivery, reply = (
            result.get("choice"),
            result.get("delivery"),
            result.get("reply"),
        )
        events = []
        if self._phase == "deferred":
            # Wait for the complete object when the public field arrived before
            # its metadata or behind private content.
            if (
                choice not in ("continue", "silent", "end", "wait")
                or delivery not in ("text", "voice")
                or not isinstance(reply, str)
                or (choice in ("silent", "wait") and reply)
                or any(0xD800 <= ord(char) <= 0xDFFF for char in reply)
            ):
                raise EnvelopeError("Invalid deferred reply fields")
            events.append(
                ReplyEvent("decision", choice=choice, data={"delivery": delivery})
            )
            if reply:
                events.append(ReplyEvent("text", text=reply))
        elif (
            not self._reply_opened
            or choice != self._choice
            or delivery != self._delivery
            or reply != "".join(self._reply)
        ):
            raise EnvelopeError("Reply projection does not match its final schema")
        self._finished = True
        events.append(ReplyEvent("state", data=result.get("private", {})))
        return events
