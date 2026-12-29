"""One opt-in public/private projection in the original AstrBot agent loop."""

import copy
import inspect
import logging
import re

from astrbot import logger
from astrbot.core.agent.message import VoiceDeliveryEvidence
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.speech import HostSpeech
from astrbot.core.message.components import At, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.provider.entities import OUTPUT_LIMIT_FINISH_REASONS
from astrbot.core.reply_envelope import EnvelopeError, ReplyEnvelope

_RETRY_CLAUSE_SPLIT_RE = re.compile(r"[，,、；;。！？!?\n…~～]+")
_RETRY_LEADING_WRAPPERS = (
    "极光猫猫杰米妮",
    "杰米妮",
    "可不可以",
    "能不能",
    "好啦",
    "好吧",
    "好的",
    "行吧",
    "好呀",
    "猫猫",
    "小猫",
    "宝宝",
    "宝贝",
    "麻烦",
    "可以",
    "帮我",
    "帮忙",
    "给我",
    "嗯",
    "请",
)
_RETRY_TRAILING_WRAPPERS = (
    "试试看",
    "好不好",
    "行不行",
    "可以吗",
    "试试",
    "好吗",
    "行吗",
    "一下",
    "吗",
    "吧",
    "呀",
    "啊",
    "哦",
    "嘛",
    "呢",
)
_RETRY_CORE_RE = re.compile(
    r"^(?:重试|重画|重新画|再画|再来|重来|再试|再生成|重新生成|重生成)"
    r"(?:一?[次遍张幅]|一下)?$"
)
_AMS_N_COMMANDS = (
    "Leftarrow",
    "Rightarrow",
    "Leftrightarrow",
    "VDash",
    "Vdash",
)
_FENCE_OPEN_RE = re.compile(
    r" {0,3}(?P<fence>`{3,}(?![`~])[^\n`]*|~{3,}(?![`~])[^\n~]*)\n"
)
_LITERAL_NL_TOKEN_RE = re.compile(
    r"(?:\\r)?\\n(?![a-z_]|(?:Leftarrow|Rightarrow|Leftrightarrow|VDash|Vdash)(?![a-zA-Z]))"
)
_LITERAL_NL_SUB_RE = re.compile(r"(?:\\r)?\\n")
_DOUBLE_LITERAL_NL_ABORT_RE = re.compile(
    r"(?:\\r)?\\n[ \t]*(?:\\r)?\\n(?![a-zA-Z])"
)


def _preceding_backslashes(text: str, pos: int) -> int:
    count = 0
    idx = pos - 1
    while idx >= 0 and text[idx] == "\\":
        count += 1
        idx -= 1
    return count


def _could_be_fence_header_prefix(line: str) -> bool:
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    if not stripped:
        return True
    marker = stripped[0]
    if marker not in ("`", "~"):
        return False
    run_len = 0
    while run_len < len(stripped) and stripped[run_len] == marker:
        run_len += 1
    if run_len == len(stripped):
        return True
    if run_len < 3:
        return False
    info = stripped[run_len:]
    if info[0] in ("`", "~"):
        return False
    return marker not in info


def _has_windows_path_prefix(text: str, pos: int) -> bool:
    if pos >= 2 and text[pos - 1] == ":" and text[pos - 2].isascii() and text[pos - 2].isalpha():
        return True
    idx = pos - 1
    while idx >= 0 and text[idx].isascii() and (text[idx].isalnum() or text[idx] in "_.-"):
        idx -= 1
    if idx < pos - 1 and idx >= 0 and text[idx] == "\\":
        seg = text[idx + 1 : pos]
        if any(ch.isalnum() or ch == "_" for ch in seg):
            return True
    return False


def _is_ambiguous_ams_prefix(after: str) -> bool:
    if not after:
        return True
    return any(
        cmd.startswith(after) or (after.startswith(cmd) and len(after) == len(cmd))
        for cmd in _AMS_N_COMMANDS
    )


def _is_ambiguous_nl_tail(rem: str) -> bool:
    if _is_ambiguous_ams_prefix(rem):
        return True
    ws_rem = rem.lstrip(" \t")
    if not ws_rem or ws_rem in ("\\", "\\r", "\\r\\", "\\n", "\\r\\n"):
        return True
    for prefix in ("\\n", "\\r\\n"):
        if ws_rem.startswith(prefix) and _is_ambiguous_ams_prefix(ws_rem[len(prefix) :]):
            return True
    return False


def _scan_public_prose_from(
    text: str,
    *,
    start: int,
    final: bool,
    out_ends_nl: bool,
    open_fence_close_re: re.Pattern[str] | None,
) -> tuple[str, int, bool, re.Pattern[str] | None]:
    """Incrementally scan public prose from a cursor without rescanning committed prefixes.

    Args:
        text: Accumulated raw public prose buffer.
        start: Character offset where uncommitted scanning resumes.
        final: Whether no further deltas will arrive.
        out_ends_nl: Whether the previously committed output ended with a newline.
        open_fence_close_re: Closing fence pattern when resuming inside an open code fence.

    Returns:
        Tuple of ``(emitted_piece, next_cursor, next_out_ends_nl, next_open_fence_close_re)``.
    """
    length = len(text)
    if start >= length:
        return "", start, out_ends_nl, open_fence_close_re
    out: list[str] = []
    index = start
    active_fence = open_fence_close_re

    if active_fence is not None:
        pos = index
        closed_fence = False
        while pos < length:
            line_nl = text.find("\n", pos)
            if line_nl == -1:
                if final:
                    out.append(text[pos:])
                    pos = length
                    closed_fence = True
                break
            is_close = active_fence.match(text, pos) is not None
            out.append(text[pos : line_nl + 1])
            pos = line_nl + 1
            if is_close:
                closed_fence = True
                break
        index = pos
        if closed_fence:
            active_fence = None
        elif not final:
            next_ends_nl = out[-1].endswith("\n") if out else out_ends_nl
            return "".join(out), index, next_ends_nl, active_fence

    while index < length:
        at_line_start = (
            index == 0
            or text[index - 1] == "\n"
            or (out[-1].endswith("\n") if out else out_ends_nl)
        )
        if at_line_start and text[index] in (" ", "`", "~"):
            nl_pos = text.find("\n", index)
            if nl_pos == -1:
                if not final and _could_be_fence_header_prefix(text[index:]):
                    break
            else:
                fence_match = _FENCE_OPEN_RE.match(text, index)
                if fence_match is not None:
                    raw_header = fence_match.group("fence")
                    fence_char = raw_header[0]
                    fence_len = 0
                    while fence_len < len(raw_header) and raw_header[fence_len] == fence_char:
                        fence_len += 1
                    close_re = re.compile(
                        rf" {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*\r?(?:\n|$)"
                    )
                    out.append(text[index : fence_match.end()])
                    pos = fence_match.end()
                    closed_fence = False
                    while pos < length:
                        line_nl = text.find("\n", pos)
                        if line_nl == -1:
                            if final:
                                out.append(text[pos:])
                                pos = length
                            break
                        is_close = close_re.match(text, pos) is not None
                        out.append(text[pos : line_nl + 1])
                        pos = line_nl + 1
                        if is_close:
                            closed_fence = True
                            break
                    index = pos
                    if not closed_fence and not final:
                        active_fence = close_re
                        break
                    continue

        char = text[index]
        if (
            char == "`"
            and _preceding_backslashes(text, index) % 2 == 0
            and (index == 0 or text[index - 1] != "`")
        ):
            run_end = index
            while run_end < length and text[run_end] == "`":
                run_end += 1
            if not final and run_end == length:
                break
            ticks = run_end - index
            line_end = text.find("\n", run_end)
            limit = length if line_end == -1 else line_end
            pos = run_end
            close_end = -1
            need_wait = False
            while pos < limit:
                cand = text.find("`", pos, limit)
                if cand == -1:
                    break
                cand_end = cand
                while cand_end < limit and text[cand_end] == "`":
                    cand_end += 1
                if cand_end - cand == ticks:
                    if not final and cand_end == length:
                        need_wait = True
                    else:
                        close_end = cand_end
                    break
                pos = cand_end
            if need_wait:
                break
            if close_end != -1:
                out.append(text[index:close_end])
                index = close_end
                continue
            if line_end == -1 and not final:
                break
            out.append(text[index:run_end])
            index = run_end
            continue

        if char == "$" and _preceding_backslashes(text, index) % 2 == 0:
            if not final and index + 1 >= length:
                break
            if text[index + 1 : index + 2] == "$":
                pos = index + 2
                close_pos = -1
                while True:
                    cand = text.find("$$", pos)
                    if cand == -1:
                        break
                    if _preceding_backslashes(text, cand) % 2 == 0:
                        close_pos = cand
                        break
                    pos = cand + 1
                if close_pos != -1:
                    out.append(text[index : close_pos + 2])
                    index = close_pos + 2
                    continue
                if not final:
                    break
                out.append("$$")
                index += 2
                continue
            if index + 1 < length and not text[index + 1].isspace():
                pos = index + 1
                max_end = min(length, index + 202)
                close_pos = -1
                aborted = False
                need_wait = False
                while pos < max_end:
                    if pos - index > 200 or text[pos] == "\n":
                        aborted = True
                        break
                    dbl = _DOUBLE_LITERAL_NL_ABORT_RE.match(text, pos)
                    if dbl is not None:
                        if not final and dbl.end() == length:
                            need_wait = True
                        else:
                            aborted = True
                        break
                    if (
                        text[pos] == "$"
                        and _preceding_backslashes(text, pos) % 2 == 0
                        and not text[pos - 1].isspace()
                    ):
                        if not final and pos + 1 == length:
                            need_wait = True
                            break
                        nxt_ch = text[pos + 1 : pos + 2]
                        if nxt_ch != "$" and not (nxt_ch.isascii() and nxt_ch.isdigit()):
                            close_pos = pos
                            break
                    pos += 1
                if need_wait:
                    break
                if close_pos != -1:
                    out.append(text[index : close_pos + 1])
                    index = close_pos + 1
                    continue
                if not aborted and not final:
                    break
            out.append("$")
            index += 1
            continue

        if char == "\\":
            bs_end = index
            while bs_end < length and text[bs_end] == "\\":
                bs_end += 1
            if not final and bs_end == length:
                break
            bs_count = bs_end - index
            if bs_count >= 2:
                if not final and text[bs_end:] in ("r", "r\\"):
                    break
                if text[bs_end : bs_end + 1] == "n":
                    out.append(text[index : bs_end + 1])
                    index = bs_end + 1
                elif text[bs_end : bs_end + 3] == "r\\n":
                    out.append(text[index : bs_end + 3])
                    index = bs_end + 3
                else:
                    out.append(text[index:bs_end])
                    index = bs_end
                continue
            if index + 1 >= length:
                out.append("\\")
                index += 1
                continue
            tail = text[index:]
            if not final and tail in ("\\r", "\\r\\"):
                break
            if not final:
                for prefix in ("\\n", "\\r\\n"):
                    if tail.startswith(prefix):
                        after_p = tail[len(prefix) :]
                        if any(
                            after_p == cmd
                            for cmd in _AMS_N_COMMANDS
                        ):
                            need_ams_wait = True
                            break
                else:
                    need_ams_wait = False
                if need_ams_wait:
                    break
            nl_match = _LITERAL_NL_TOKEN_RE.match(text, index)
            if nl_match is None:
                out.append("\\")
                index += 1
                continue
            end = nl_match.end()
            count = 1
            while True:
                ws_end = end
                while ws_end < length and text[ws_end] in (" ", "\t"):
                    ws_end += 1
                nxt_nl = _LITERAL_NL_TOKEN_RE.match(text, ws_end)
                if nxt_nl is None:
                    break
                end = nxt_nl.end()
                count += 1
            rem = text[end:]
            if not final and _is_ambiguous_nl_tail(rem):
                break
            if count == 1 and _has_windows_path_prefix(text, index):
                out.append(text[index : nl_match.end()])
                index = nl_match.end()
                continue
            if (
                count == 1
                and index > 0
                and text[index - 1].isascii()
                and (text[index - 1].isalnum() or text[index - 1] in "_.:/-")
                and rem[:1] != ""
                and (
                    rem[0] == "\\"
                    or (rem[0].isascii() and (rem[0].isalnum() or rem[0] == "_"))
                )
            ):
                out.append(text[index:end])
                index = end
                continue
            out.append(_LITERAL_NL_SUB_RE.sub("\n", text[index:end]))
            index = end
            continue

        out.append(char)
        index += 1
    next_ends_nl = out[-1].endswith("\n") if out else out_ends_nl
    return "".join(out), index, next_ends_nl, active_fence


def _scan_public_prose(text: str, *, final: bool) -> str:
    """Unescape double-escaped prose newlines while preserving code, math and paths."""
    if not text:
        return ""
    emitted, _, _, _ = _scan_public_prose_from(
        text,
        start=0,
        final=final,
        out_ends_nl=False,
        open_fence_close_re=None,
    )
    return emitted


def unescape_public_prose(text: str) -> str:
    """Deterministically restore double-escaped newlines in public prose."""
    return _scan_public_prose(text, final=True)


class PublicProseUnescaper:
    """Incremental unescaper guaranteeing chunk-split invariance with final prose."""

    def __init__(self) -> None:
        self._raw = ""
        self._cursor = 0
        self._out_ends_nl = False
        self._open_fence_close_re: re.Pattern[str] | None = None

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        self._raw += delta
        piece, self._cursor, self._out_ends_nl, self._open_fence_close_re = (
            _scan_public_prose_from(
                self._raw,
                start=self._cursor,
                final=False,
                out_ends_nl=self._out_ends_nl,
                open_fence_close_re=self._open_fence_close_re,
            )
        )
        return piece

    def finish(self) -> str:
        piece, self._cursor, self._out_ends_nl, self._open_fence_close_re = (
            _scan_public_prose_from(
                self._raw,
                start=self._cursor,
                final=True,
                out_ends_nl=self._out_ends_nl,
                open_fence_close_re=self._open_fence_close_re,
            )
        )
        return piece


def _strip_retry_wrappers(clause: str) -> str:
    text = clause.strip()
    changed = True
    while changed and text:
        changed = False
        for prefix in _RETRY_LEADING_WRAPPERS:
            if text.startswith(prefix):
                text = text[len(prefix) :].strip()
                changed = True
                break
    changed = True
    while changed and text:
        changed = False
        for suffix in _RETRY_TRAILING_WRAPPERS:
            if text.endswith(suffix):
                text = text[: -len(suffix)].strip()
                changed = True
                break
    return text


def _is_plain_drawing_retry(text: str) -> bool:
    """Return whether user text is an unmodified request to retry the last drawing."""
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    clauses = [
        part.strip() for part in _RETRY_CLAUSE_SPLIT_RE.split(stripped) if part.strip()
    ]
    if not clauses:
        return False
    core_count = 0
    for clause in clauses:
        core = _strip_retry_wrappers(clause)
        if not core:
            continue
        if _RETRY_CORE_RE.fullmatch(core):
            core_count += 1
            continue
        return False
    return core_count == 1


def reflection_state(private):
    """Classify the final envelope without retaining or logging its contents."""
    if not isinstance(private, dict):
        return "no_feedback"
    if "reflection" not in private:
        return "missing"
    value = private["reflection"]
    if not isinstance(value, str):
        return "invalid"
    return "present" if value.strip() else "empty"


class CompanionReplyFilter:
    """Keep original provider metadata while exposing only explicitly public text."""

    def __init__(self, event, context=None, *, post_filter=None):
        self.event = event
        self.context = context
        self.post_filter = post_filter if callable(post_filter) else None
        self.stream_public_prefix = getattr(
            self.post_filter, "stream_public_prefix", None
        )
        self.sent_prefix = ""
        self.generated_chars = 0
        self.protocol_accepted_parts = 0
        self.flushed_parts = 0
        self.decoder = ReplyEnvelope()
        self.unescaper = PublicProseUnescaper()
        self.raw = ""
        self.public = ""
        self.failed = False
        self.chunked = False
        self.memes = None
        self.meme_parser = None
        self.meme_binding = None
        if context is not None:
            from astrbot.core.companion.memes import HostMemes

            memes = getattr(context, "companion_memes", None)
            if isinstance(memes, HostMemes) and memes.context is context:
                grammar = memes.reply_parser(event)
                if grammar is not None:
                    self.memes = memes
                    self.meme_parser, self.meme_binding = grammar
        self.event.set_extra("companion_feedback", None)
        self.event.set_extra("_reflection_decoded", "not_decoded")
        self.event.set_extra("companion_terminal", None)
        self.event.set_extra("llm_silent_turn", False)
        progress = self.event.get_extra("llm_reply_progress")
        self.generated_before = (
            progress.get("generated_chars", 0) if isinstance(progress, dict) else 0
        )

    def has_flushed_public_output(self) -> bool:
        """Return whether any public text or protocol part reached the transport."""
        progress = self.event.get_extra("llm_reply_progress")
        if isinstance(progress, dict) and any(
            progress.get(key, 0)
            for key in (
                "protocol_accepted_parts",
                "accepted_parts",
                "flushed_parts",
                "generated_chars",
            )
        ):
            return True
        return bool(
            self.generated_chars > 0
            or self.protocol_accepted_parts > 0
            or self.flushed_parts > 0
            or self.event.get_extra("_companion_text_output_started") is True
        )

    def can_retry_envelope(self) -> bool:
        """Only a rejected attempt with no public emission is safe to retry."""
        return self.failed and not self.has_flushed_public_output()

    def _voice_owns_output(self) -> bool:
        if self.event.get_extra("_companion_voice_owns_output") is not True:
            return False
        receipt = self.event.get_extra("companion_voice_receipt")
        if not isinstance(receipt, dict):
            return True
        return receipt.get("state") in {None, "acknowledged", "unknown"}

    def _retain_requested_drawing(self, private):
        """Honor a source-authenticated retry when Gemini proposes a new prompt.

        Args:
            private: Decoded private fields from the completed reply.
        """
        if self.event.get_extra("_companion_reply_drawing_binding") is None:
            return
        drawing = private.get("drawing_request")
        if not isinstance(drawing, dict) or drawing.get("mode") not in (
            "draw",
            "selfie",
            "retry",
        ):
            return
        prepared = self.event.get_extra("_companion_prepared")
        if (
            not isinstance(prepared, PreparedCompanionInput)
            or prepared.execution is not None
        ):
            return
        from astrbot.core.message.components import Reply

        parts = self.event.get_messages()
        if any(not isinstance(part, (Plain, At, Reply)) for part in parts):
            return
        quotes = [part for part in parts if isinstance(part, Reply)]
        if len(quotes) > 1 or (
            quotes
            and any(not isinstance(part, (Plain, At)) for part in quotes[0].chain or ())
        ):
            return
        current = next(
            (
                source
                for source in prepared.sources
                if source.message_id == prepared.current_id
            ),
            None,
        )
        if (
            current is not None
            and current.source_kind == "platform_message"
            and current.sender_id == self.event.get_sender_id()
            and len(current.text) <= 64
            and _is_plain_drawing_retry(current.text)
        ):
            if quotes:
                # Submission verifies the quote against the last bound drawing.
                self.event.set_extra(
                    "_companion_quoted_drawing_retry", (prepared, str(quotes[0].id))
                )
            else:
                private["drawing_request"] = {"mode": "retry"}

    def __call__(self, response):
        """Project a chunk or final response without another generation or wait.

        Args:
            response: Original provider response, including tools, usage and reasoning.

        Returns:
            A shallow metadata-preserving response with independent public text,
            or the original technical error or text-free native tool plan.
        """
        if response.role == "err":
            self.event.set_extra("companion_feedback", None)
            self.event.set_extra("companion_terminal", "failed")
            return response
        if (
            not response.is_chunk
            and (response.finish_reason or "").lower() in OUTPUT_LIMIT_FINISH_REASONS
        ):
            self.event.set_extra("companion_feedback", None)
            self.event.set_extra("companion_terminal", "failed")
            result = copy.copy(response)
            result.role = "err"
            result.finish_reason = "output_limit"
            result.result_chain = None
            result.completion_text = "模型达到输出上限，回复未能完整生成。"
            result.tools_call_name = []
            result.tools_call_args = []
            result.tools_call_ids = []
            return result
        original = response.completion_text or ""
        if not original and not self.raw and response.tools_call_name:
            return response
        result = copy.copy(response)
        if response.result_chain is not None:
            result.result_chain = copy.copy(response.result_chain)
            result.result_chain.chain = list(response.result_chain.chain)
        emitted = ""
        try:
            if self.failed:
                raise EnvelopeError("An earlier public frame is invalid")
            if response.is_chunk:
                self.chunked = True
                self.raw += original
                events = self.decoder.feed(original)
            else:
                if not original.startswith(self.raw):
                    stripped_raw = re.sub(
                        r"</(?:think|thinking)>\s*$",
                        "",
                        re.sub(
                            r"<(think|thinking)>(.*?)</\1>",
                            "",
                            self.raw,
                            flags=re.DOTALL,
                        ),
                    )
                    if not original.startswith(stripped_raw):
                        raise EnvelopeError("Final text conflicts with observed stream")
                    tail = original[len(stripped_raw) :]
                    events = self.decoder.feed(tail)
                    self.raw += tail
                else:
                    events = self.decoder.feed(original[len(self.raw) :])
                    self.raw = original
            private = None
            if not response.is_chunk:
                completed = self.decoder.finish()
                private = completed[-1].data
                self.event.set_extra("_reflection_decoded", reflection_state(private))
                self._retain_requested_drawing(private)
                events.extend(completed[:-1])
            raw_public_delta = ""
            for item in events:
                if item.kind == "decision":
                    self.event.set_extra("companion_choice", item.choice)
                    self.event.set_extra("companion_delivery", item.data["delivery"])
                elif item.kind == "text":
                    raw_public_delta += item.text
            unescaped = (
                self.unescaper.feed(raw_public_delta) if raw_public_delta else ""
            )
            if not response.is_chunk or self.decoder.reply_complete:
                unescaped += self.unescaper.finish()
            if unescaped:
                emitted += (
                    self.meme_parser.feed(unescaped)
                    if self.meme_parser is not None
                    else unescaped
                )
            if not response.is_chunk and self.meme_parser is not None:
                emitted += self.meme_parser.finish()
            self.public += emitted
            if self.post_filter is not None:
                voice_owned = self._voice_owns_output()
                delivery = self.event.get_extra("companion_delivery")
                if response.is_chunk:
                    result.result_chain = None
                    result.completion_text = ""
                    if (
                        emitted
                        and not voice_owned
                        and delivery == "text"
                        and callable(self.stream_public_prefix)
                    ):
                        prefix = self.stream_public_prefix(self.public)
                        if prefix.startswith(self.sent_prefix):
                            result.completion_text = prefix[len(self.sent_prefix) :]
                            self.sent_prefix = prefix
                            if result.completion_text:
                                self.event.set_extra(
                                    "_companion_text_output_started", True
                                )
                                progress = self.event.get_extra("llm_reply_progress")
                                if isinstance(progress, dict):
                                    progress["generated_chars"] = max(
                                        progress.get("generated_chars", 0),
                                        self.generated_before + len(prefix),
                                    )
                    result.allow_empty = True
                    result.stream_confirmed = (
                        not voice_owned
                        and delivery != "voice"
                        and self.event.get_extra("companion_choice")
                        in {"continue", "end"}
                    )
                    return result

                async def _finalize():
                    had_public = bool(self.public)
                    if self.public:
                        probe = copy.copy(result)
                        probe.result_chain = None
                        probe.completion_text = self.public
                        cleaned = self.post_filter(probe)
                        if inspect.isawaitable(cleaned):
                            cleaned = await cleaned
                        if cleaned is not None:
                            probe = cleaned
                        self.public = probe.completion_text or ""
                    if self.public and not voice_owned and delivery == "text":
                        self.event.set_extra("_companion_text_output_started", True)
                    progress = self.event.get_extra("llm_reply_progress")
                    if isinstance(progress, dict) and not voice_owned:
                        progress["generated_chars"] = max(
                            progress.get("generated_chars", 0),
                            self.generated_before + len(self.public),
                        )
                    retained_memes = False
                    if not response.tools_call_name:
                        self.event.set_extra("companion_terminal", "completed")
                        self.event.set_extra("companion_feedback", private)
                        if (
                            self.memes is not None
                            and response.role == "assistant"
                            and (response.finish_reason or "").lower()
                            in {"", "stop", "end_turn", "stop_sequence", "completed"}
                            and self.event.get_extra("companion_choice")
                            in {"continue", "end"}
                        ):
                            retained = self.memes.record_reply_selection(
                                self.event,
                                self.meme_binding,
                                self.meme_parser.selections,
                            )
                            retained_memes = bool(
                                retained and self.meme_parser.selections
                            )
                        self.event.set_extra(
                            "llm_silent_turn",
                            not self.public
                            and not retained_memes
                            and (
                                had_public
                                or self.event.get_extra("companion_choice")
                                in {"silent", "wait", "end"}
                            ),
                        )
                    if voice_owned:
                        result.result_chain = None
                        result.completion_text = ""
                        result.replay_filtered_text = False
                        result.filtered_stream_suffix = ""
                        result.allow_empty = True
                        result.stream_confirmed = self.event.get_extra(
                            "companion_choice"
                        ) in {"continue", "end"}
                        if not response.tools_call_name:
                            self.event.set_extra("llm_silent_turn", True)
                            receipt = (
                                self.event.get_extra("companion_voice_receipt") or {}
                            )
                            if receipt.get("state") != "acknowledged":
                                self.event.set_extra("companion_terminal", "failed")
                                self.event.set_extra("companion_feedback", None)
                            elif isinstance(
                                receipt.get("spoken_text"), str
                            ) and receipt.get("job_id"):
                                result.completion_text = receipt["spoken_text"]
                                result.allow_empty = False
                                result.reply_delivery = VoiceDeliveryEvidence(
                                    job_id=receipt["job_id"],
                                    message_ids=tuple(receipt.get("message_ids", [])),
                                )
                                self.event.set_extra("llm_silent_turn", False)
                        return result
                    if delivery == "voice":
                        result.result_chain = None
                        result.completion_text = ""
                        result.replay_filtered_text = False
                        result.filtered_stream_suffix = ""
                        result.stream_confirmed = False
                        result.allow_empty = True
                        if not response.tools_call_name and self.public:
                            return await self._voice_final(result)
                        return result
                    result.result_chain = None
                    result.completion_text = self.public
                    if retained_memes and not self.public:
                        result.result_chain = MessageChain()
                    result.replay_filtered_text = (
                        bool(self.public) and not self.sent_prefix
                    )
                    result.filtered_stream_suffix = (
                        self.public[len(self.sent_prefix) :]
                        if self.sent_prefix and self.public.startswith(self.sent_prefix)
                        else ""
                        if self.sent_prefix
                        else None
                    )
                    result.allow_empty = not self.public
                    result.stream_confirmed = self.event.get_extra(
                        "companion_choice"
                    ) in {"continue", "end"}
                    return result

                return _finalize()
            progress = self.event.get_extra("llm_reply_progress")
            voice_owned = self._voice_owns_output()
            if (
                emitted
                and not voice_owned
                and self.event.get_extra("companion_delivery") == "text"
            ):
                self.event.set_extra("_companion_text_output_started", True)
            if isinstance(progress, dict) and not voice_owned:
                progress["generated_chars"] = max(
                    progress.get("generated_chars", 0),
                    self.generated_before + len(self.public),
                )
            if not response.is_chunk:
                if not response.tools_call_name:
                    self.event.set_extra("companion_terminal", "completed")
                    self.event.set_extra("companion_feedback", private)
                    self.event.set_extra(
                        "llm_silent_turn",
                        not self.public
                        and self.event.get_extra("companion_choice")
                        in {"silent", "wait", "end"},
                    )
                    if (
                        self.memes is not None
                        and response.role == "assistant"
                        and (response.finish_reason or "").lower()
                        in {"", "stop", "end_turn", "stop_sequence", "completed"}
                        and self.event.get_extra("companion_choice")
                        in {"continue", "end"}
                    ):
                        retained = self.memes.record_reply_selection(
                            self.event, self.meme_binding, self.meme_parser.selections
                        )
                        if retained and self.meme_parser.selections and not self.public:
                            result.result_chain = MessageChain()
                result.replay_filtered_text = not self.chunked
                if self.chunked:
                    result.filtered_stream_suffix = emitted
                result.allow_empty = not self.public
            result.completion_text = emitted if response.is_chunk else self.public
            result.stream_confirmed = self.event.get_extra("companion_choice") in {
                "continue",
                "end",
            }
            if voice_owned:
                result.completion_text = ""
                result.result_chain = None
                result.replay_filtered_text = False
                result.filtered_stream_suffix = ""
                result.allow_empty = True
                if not response.is_chunk and not response.tools_call_name:
                    self.event.set_extra("llm_silent_turn", True)
                    receipt = self.event.get_extra("companion_voice_receipt") or {}
                    if receipt.get("state") != "acknowledged":
                        self.event.set_extra("companion_terminal", "failed")
                        self.event.set_extra("companion_feedback", None)
                    elif isinstance(receipt.get("spoken_text"), str) and receipt.get(
                        "job_id"
                    ):
                        result.completion_text = receipt["spoken_text"]
                        result.allow_empty = False
                        result.reply_delivery = VoiceDeliveryEvidence(
                            job_id=receipt["job_id"],
                            message_ids=tuple(receipt.get("message_ids", [])),
                        )
                        self.event.set_extra("llm_silent_turn", False)
            elif self.event.get_extra("companion_delivery") == "voice":
                result.replay_filtered_text = False
                result.filtered_stream_suffix = ""
                result.stream_confirmed = False
                if response.is_chunk or response.tools_call_name:
                    result.completion_text = ""
                    result.result_chain = None
                    result.allow_empty = True
                elif self.public:
                    return self._voice_final(result)
            return result
        except EnvelopeError as exc:
            retryable = not self.has_flushed_public_output()
            if not self.failed:
                logger.log(
                    logging.WARNING if retryable else logging.ERROR,
                    "Reply envelope rejected during %s (retryable=%s): %s",
                    "stream" if response.is_chunk else "finalization",
                    retryable,
                    exc,
                )
                try:
                    # Structure only: never log reply content. Report how the
                    # raw text starts and which phase the parser reached.
                    raw = getattr(self.decoder, "_raw", None)
                    joined = "".join(str(part) for part in raw) if raw else ""
                    lead = joined.lstrip(" \t\r\n")
                    logger.warning(
                        "Reply envelope shape: len=%d phase=%r lead_kind=%s "
                        "lead_repr=%r fenced=%s lead_in_skipped=%d",
                        len(joined),
                        getattr(self.decoder, "_phase", None),
                        "empty"
                        if not lead
                        else "brace"
                        if lead.startswith("{")
                        else "backtick"
                        if lead.startswith("`")
                        else "other",
                        repr(lead[:1]),
                        getattr(self.decoder, "_fenced", None),
                        getattr(self.decoder, "_lead_in_skipped", 0),
                    )
                except Exception:
                    logger.log(
                        logging.WARNING if retryable else logging.ERROR,
                        "Reply envelope shape capture failed",
                    )
            self.failed = True
            self.event.set_extra("companion_terminal", "failed")
            self.event.set_extra("companion_feedback", None)
            result.tools_call_name = []
            result.tools_call_args = []
            result.tools_call_ids = []
            result.result_chain = None
            result.completion_text = (
                "" if response.is_chunk else "回复通道不完整，已保留实际发送记录。"
            )
            result.role = "assistant" if response.is_chunk else "err"
            result.finish_reason = "invalid_reply_envelope"
            return result

    async def _voice_final(self, result):
        """Deliver a complete reply through the selected or available channel."""
        speech = await HostSpeech.configured_for(self.context, self.event)
        if (
            speech is None
            and self.event.get_extra("_companion_voice_owns_output") is not True
        ):
            # Voice chunks were held back. Release the full reply at finalization.
            self.event.set_extra("companion_delivery", "text")
            self.event.set_extra("_companion_text_output_started", True)
            result.result_chain = None
            result.completion_text = self.public
            result.replay_filtered_text = True
            result.filtered_stream_suffix = None
            result.stream_confirmed = self.event.get_extra("companion_choice") in {
                "continue",
                "end",
            }
            result.allow_empty = False
            return result

        receipt = {"state": "unavailable"}
        if speech is not None:
            feedback = self.event.get_extra("companion_feedback") or {}
            style = feedback.get("delivery_style", "")
            if isinstance(style, str):
                receipt = await speech.send(
                    self.event, self.public, delivery_style=style
                )
        if receipt.get("state") == "acknowledged":
            result.result_chain = None
            result.completion_text = self.public
            result.reply_delivery = VoiceDeliveryEvidence(
                job_id=receipt["job_id"],
                message_ids=tuple(receipt.get("message_ids", [])),
            )
            return result
        self.event.set_extra("companion_terminal", "failed")
        self.event.set_extra("companion_feedback", None)
        result.completion_text = "语音回复未确认完整送达，已保留实际状态。"
        result.result_chain = MessageChain(type="generation_error").message(
            result.completion_text
        )
        result.role = "err"
        result.finish_reason = "voice_delivery_incomplete"
        return result
