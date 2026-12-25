"""Stateless, deterministic per-turn reference and attribution resolver.

Zero LLM calls, zero persistence, zero agent orchestration. Builds short-lived
per-turn reference candidates from explicit reply links, compatible media/object
kinds, quotation/reported-speech boundaries, polarity/mood markers, and scoped
short-response bindings.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_QUOTE_PAIRS: tuple[tuple[str, str], ...] = (
    ("“", "”"),
    ("「", "」"),
    ("『", "』"),
    ("‘", "’"),
    ('"', '"'),
    ("'", "'"),
)

_REPORTED_SPEECH_RE = re.compile(
    r"(?:他|她|TA|ta|对方|别人|有人|朋友|同学|同事|群友|那位|那人)?"
    r"(?:转述|原话(?:是|说)?|回复(?:说|称)?|留言(?:说|称)?|提到(?:说)?|说道|说的是|写着|写道|说)"
    r"[:：,\s]*"
)

_SELF_SPEECH_PREFIX_RE = re.compile(r"(?:^|[，,。；;！？!?\s])(?:我|我自己|本人)(?:刚|刚才|之前|昨天|今天)?说[:：,\s]*$")

_SENTENCE_BREAK_RE = re.compile(r"[。！？!?\r\n；;]")

_UNCONFIRMED_STATUSES = frozenset(
    {"planned", "draft", "pending", "failed", "unsent", "rejected", "unknown", "unconfirmed", "cancelled", "canceled", "timeout"}
)

_ORDINAL_HAN = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}

_ORDINAL_PART_RE = re.compile(
    r"(?:第([一二两三四五六七八九十\d]+)|(最后一|末尾那|倒数第一))(张|幅|图|首|曲|个|段|条|份)"
)

_AUDIO_KIND_RE = re.compile(r"(?:那首|这首|上一首|原来那首|那首歌|这首歌|那曲|这曲|歌|歌曲|曲子|音乐|语音)")
_IMAGE_KIND_RE = re.compile(r"(?:那张|这张|第[一二两三四五六七八九十\d]+张|最后一张|那幅|这幅|那张画|那张图|照片|图片|画)")
_VIDEO_KIND_RE = re.compile(r"(?:那个视频|这个视频|那段视频|视频)")

_ASSISTANT_SPOKEN_QUERY_RE = re.compile(
    r"(?:你(?:上次|刚才|刚刚|之前|前面|先前)(?:说|发|讲|回)|刚才那段|上次那句|上次那段|"
    r"你发的那段|你发的那句|你说了什么|你发了什么|你刚说什么|你刚发什么)"
)

_DOUBLE_NEGATION_RE = re.compile(
    r"(?:并?不是不喜欢|并非(?:是)?不喜欢|并?不是不想|并非(?:是)?不想|"
    r"并?不是不|并非(?:是)?不|并?不是没|并非(?:是)?没)"
)
_TEMPORARY_MOOD_RE = re.compile(
    r"(?:今天没心情|今晚没心情|现在没心情|暂时不想|今天不太想|今晚不太想|现在不太想|"
    r"今天累了|有点累|没兴致|今天不想|这两天没心情|最近没心情|就是今天|只是今天|一时|暂时)"
)
_RHETORICAL_QUESTION_RE = re.compile(
    r"(?:难道.{0,24}[吗嘛么?？]|(?:我)?什么时候说过.{0,24}[?？吗嘛么]?|"
    r"哪有.{0,16}[?？吗嘛么]|不是说.{0,24}[吗嘛么?？]|怎么可能.{0,24}[?？吗嘛么]?)"
)
_DENIES_SELF_RE = re.compile(
    r"(?:我没说|我没答应|我没讲|我没提|不是我说|并非我说|不是我讨厌|不是我)"
)
_REATTRIBUTED_OTHER_RE = re.compile(
    r"(?:是[他她]|是别人|是对方|[他她]不喜欢|[他她]讨厌|[他她]说的|[他她]答应|"
    r"是(?!我|自己|本人)[\u4e00-\u9fffA-Za-z0-9_]{1,8}(?:自己)?(?:说的|提的|答应的?|不喜欢|讨厌)|"
    r"(?<!我)(?:喜欢|偏爱|偏好|喜爱|热爱|爱|讨厌|反感)[^，,。！？!?\s]{1,12}"
    r"的是(?:小(?!的?时候|的)[\u4e00-\u9fff]{1,2}|阿[\u4e00-\u9fff]|[A-Za-z]{2,20})(?:$|[,，。！？!?\s]))"
)
_INTERROGATIVE_PREF_RE = re.compile(
    r"(?:喜欢|偏爱|偏好|喜爱|热爱|爱|讨厌|反感)[^，,。！？!?\n]{0,16}[吗嘛么](?=[，,。！？!?\s]|$)"
)
_SINGLE_NEGATION_RE = re.compile(
    r"(?:不喜欢|讨厌|不是|并非|没去|没说|不去了|取消|不算了?|别提了)"
)

_NEGATIVE_AFFECT_RE = re.compile(
    r"(?:累|疲惫|白跑|烦|难过|崩溃|郁闷|头疼|辛苦|忙到现在|委屈|倒霉|无语)"
)
_POSITIVE_AFFECT_RE = re.compile(
    r"(?:笑死|好笑|开心|高兴|哈哈|有趣|可爱|搞笑|乐死|逗死|愉快)"
)

_SHORT_DISMISSAL_RE = re.compile(
    r"^(?:那)?(?:算了|算了吧|算啦|别提了|罢了|不用了|不用啦|先算了)[。！!~～…\s]*$"
)
_SHORT_ACK_RE = re.compile(
    r"^(?:嗯+|嗯嗯+|好|好的|好吧|行|行吧|可以|对|是|是的|ok|OK|Okay|okay)[。！!~～…\s]*$"
)

_OPEN_QUESTION_RE = re.compile(
    r"(?:[?？]\s*$|要不要|需要我|要我|帮你|提醒你|发给你|吗[？?]?$|呢[？?]?$|可以吗|好吗|行吗)"
)

_THIRD_PERSON_PRONOUN_RE = re.compile(r"(?:他|她|那个人|那位|对方)")


@dataclass(frozen=True)
class ReferenceCandidate:
    """Short-lived per-turn candidate carrying attribution and media metadata."""

    source_id: str
    revision: str
    role: str
    sender_id: str
    sender_name: str
    object_kind: str
    turn_index: int
    label: str
    in_quotation: bool
    revisions: tuple[str, ...]
    confirmed_delivery: bool = True
    authorized: bool = True
    text: str = ""
    reply_to: tuple[str, ...] = ()
    parts: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "revision": self.revision,
            "role": self.role,
            "sender_id": self.sender_id,
            "sender_name": self.sender_name,
            "object_kind": self.object_kind,
            "turn_index": self.turn_index,
            "label": self.label,
            "in_quotation": self.in_quotation,
            "revisions": list(self.revisions),
            "confirmed_delivery": self.confirmed_delivery,
            "authorized": self.authorized,
            "text": self.text,
            "reply_to": list(self.reply_to),
            "parts": [dict(part) for part in self.parts],
        }


def _find_quote_ranges(text: str) -> list[tuple[int, int]]:
    """Return character ranges strictly enclosed by paired quotation marks."""
    ranges: list[tuple[int, int]] = []
    for left, right in _QUOTE_PAIRS:
        if left == right:
            pos = 0
            while True:
                start = text.find(left, pos)
                if start < 0:
                    break
                end = text.find(right, start + len(left))
                if end < 0:
                    break
                ranges.append((start + len(left), end))
                pos = end + len(right)
        else:
            stack: list[int] = []
            for idx, ch in enumerate(text):
                if ch == left:
                    stack.append(idx)
                elif ch == right and stack:
                    open_idx = stack.pop()
                    ranges.append((open_idx + len(left), idx))
    return ranges


def extract_quoted_spans(full_text: str) -> list[str]:
    """Extract spans enclosed in quotation marks or direct reported speech."""
    text = str(full_text or "")
    if not text:
        return []
    spans: list[str] = []
    seen: set[str] = set()
    for start, end in sorted(_find_quote_ranges(text)):
        chunk = text[start:end].strip()
        if chunk and chunk not in seen:
            seen.add(chunk)
            spans.append(chunk)
    return spans


def _has_non_self_reported_speech(text: str) -> bool:
    """Return True if text contains a reported-speech cue not introduced by first-person self."""
    for match in _REPORTED_SPEECH_RE.finditer(text):
        verb = match.group(0)
        before = text[: match.start()]
        if verb.startswith("说") and re.search(
            r"(?:^|[，,。；;！？!?\s])(?:我|我自己|本人)(?:刚|刚才|之前|昨天|今天)?$",
            before,
        ):
            continue
        return True
    return False


def _has_reported_speech_prefix(text: str, span_start: int) -> bool:
    """Check whether text immediately preceding span_start introduces reported speech."""
    if span_start <= 0:
        return False
    # Stay inside the current sentence/clause.
    clause_start = 0
    for match in _SENTENCE_BREAK_RE.finditer(text, 0, span_start):
        clause_start = match.end()
    prefix = text[clause_start:span_start]
    if not prefix.strip():
        return False
    if _SELF_SPEECH_PREFIX_RE.search(prefix):
        return False
    # Check whether a reported-speech cue occurs near the end of the prefix.
    for match in _REPORTED_SPEECH_RE.finditer(prefix):
        tail = prefix[match.end() :].strip()
        # Allow a short connector or quote opener between verb and span.
        if len(tail) <= 4 and all(ch in '“"「『\'‘:：,， ' for ch in tail):
            # Ensure the matched verb wasn't first-person "我说".
            before_match = prefix[: match.start()]
            verb = match.group(0)
            if verb.startswith("说") and re.search(r"(?:^|[，,。\s])我(?:自己)?$", before_match):
                continue
            return True
    return False


def is_inside_quotation(full_text: str, span_text: str) -> bool:
    """Return True when every occurrence of ``span_text`` sits inside quotes or reported speech.

    Detects paired quotation marks (``"..."``, ``“...”``, ``「...」``, ``『...』``,
    ``'...'``, ``‘...’``) and direct reported speech (``他说/她说/对方说/转述...``)
    so quoted commitments or feelings are never misattributed to the reporter.
    """
    text = str(full_text or "")
    span = str(span_text or "")
    if not text or not span:
        return False
    positions: list[int] = []
    pos = text.find(span)
    while pos >= 0:
        positions.append(pos)
        pos = text.find(span, pos + 1)
    if not positions:
        return False
    quote_ranges = _find_quote_ranges(text)
    for start in positions:
        end = start + len(span)
        in_pair = any(q_start <= start and end <= q_end for q_start, q_end in quote_ranges)
        if not in_pair and not _has_reported_speech_prefix(text, start):
            return False
    return True


def _normalize_object_kind(raw_kind: str) -> str:
    kind = str(raw_kind or "").strip().casefold()
    if kind in {"image", "img", "photo", "picture", "image_url", "painting", "art", "drawing"}:
        return "image"
    if kind in {"audio", "music", "song", "track", "voice", "input_audio", "record"}:
        return "audio"
    if kind in {"video", "video_url", "clip"}:
        return "video"
    if kind in {"file", "document"}:
        return "file"
    return kind or "text"


def _kinds_compatible(requested: str, candidate_kind: str) -> bool:
    req = _normalize_object_kind(requested)
    cand = _normalize_object_kind(candidate_kind)
    return req == cand


def _get_attr(item: Any, *names: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        for name in names:
            if name in item and item[name] is not None:
                return item[name]
        return default
    for name in names:
        val = getattr(item, name, None)
        if val is not None:
            return val
    return default


def _normalize_reply_to(value: Any) -> tuple[str, ...]:
    if isinstance(value, str) and value.strip():
        return (value.strip(),)
    if isinstance(value, (list, tuple)):
        return tuple(
            str(v).strip() for v in value if isinstance(v, (str, int)) and str(v).strip()
        )
    return ()


def _extract_parts_and_text(item: Any, default_revision: str) -> tuple[str, tuple[dict[str, Any], ...]]:
    content = _get_attr(item, "content", "text", default="")
    text_chunks: list[str] = []
    parts: list[dict[str, Any]] = []

    if isinstance(content, str):
        if content.strip():
            text_chunks.append(content.strip())
    elif isinstance(content, (list, tuple)):
        for block in content:
            btype = str(_get_attr(block, "type", "kind", default="") or "").strip().casefold()
            if btype == "think":
                continue
            if btype == "text":
                btext = _get_attr(block, "text", default="")
                if isinstance(btext, str) and btext.strip():
                    text_chunks.append(btext.strip())
            elif btype:
                norm_kind = _normalize_object_kind(btype)
                parts.append(
                    {
                        "part_index": len(parts),
                        "kind": norm_kind,
                        "label": str(_get_attr(block, "label", "title", "name", default="") or ""),
                        "authorized": bool(
                            _get_attr(block, "authorized", "allowed", default=True)
                            and not _get_attr(block, "revoked", default=False)
                        ),
                        "revision": str(_get_attr(block, "revision", default=default_revision)),
                    }
                )

    raw_parts = _get_attr(item, "parts", "assets", "media", default=None)
    if isinstance(raw_parts, (list, tuple)):
        explicit_parts: list[dict[str, Any]] = []
        for idx, part in enumerate(raw_parts):
            if isinstance(part, str):
                explicit_parts.append(
                    {
                        "part_index": idx,
                        "kind": _normalize_object_kind(part),
                        "label": "",
                        "authorized": True,
                        "revision": default_revision,
                    }
                )
            else:
                raw_idx = _get_attr(part, "part_index", "position", "index", default=idx)
                explicit_parts.append(
                    {
                        "part_index": int(raw_idx) if isinstance(raw_idx, int) else idx,
                        "kind": _normalize_object_kind(
                            str(_get_attr(part, "kind", "type", "object_kind", default="media"))
                        ),
                        "label": str(_get_attr(part, "label", "title", "name", default="") or ""),
                        "authorized": bool(
                            _get_attr(part, "authorized", "allowed", default=True)
                            and not _get_attr(part, "revoked", default=False)
                        ),
                        "revision": str(_get_attr(part, "revision", default=default_revision)),
                    }
                )
        if explicit_parts:
            parts = explicit_parts

    # Also capture explicit text field if content was a list without text.
    extra_text = _get_attr(item, "text", default="")
    if isinstance(extra_text, str) and extra_text.strip() and not text_chunks:
        text_chunks.append(extra_text.strip())

    return " ".join(text_chunks).strip(), tuple(parts)


def _normalize_candidate(
    item: Any, turn_index: int, *, current_audience: str | None = None
) -> ReferenceCandidate:
    source_id = str(_get_attr(item, "source_id", "message_id", "id", default=f"turn-{turn_index}")).strip()
    revision = str(_get_attr(item, "revision", default="1")).strip() or "1"
    role = str(_get_attr(item, "role", default="user")).strip().lower() or "user"
    sender_id = str(_get_attr(item, "sender_id", default="")).strip()
    sender_name = str(_get_attr(item, "sender_name", "name", default="")).strip()
    text, parts = _extract_parts_and_text(item, revision)

    raw_kind = _get_attr(item, "object_kind", default="")
    if raw_kind:
        object_kind = _normalize_object_kind(str(raw_kind))
    elif parts:
        object_kind = parts[0]["kind"]
    elif "[image]" in text:
        object_kind = "image"
    elif "[audio]" in text:
        object_kind = "audio"
    elif "[video]" in text:
        object_kind = "video"
    else:
        object_kind = "text"

    explicit_revs = _get_attr(item, "revisions", default=None)
    if isinstance(explicit_revs, (list, tuple)) and explicit_revs:
        revisions = tuple(str(r) for r in explicit_revs if str(r))
    else:
        revisions = (revision,)

    authorized = bool(
        _get_attr(item, "authorized", "allowed", default=True)
        and not _get_attr(item, "revoked", default=False)
    )
    confirmed_delivery = True
    if role == "assistant":
        if _get_attr(item, "confirmed", "confirmed_delivery", default=True) is False:
            confirmed_delivery = False
        status = str(_get_attr(item, "delivery_status", default="") or "").strip().casefold()
        source_kind = str(_get_attr(item, "source_kind", default="") or "").strip().casefold()
        if status in _UNCONFIRMED_STATUSES or source_kind in {
            "planned",
            "draft",
            "configured_intention",
        }:
            confirmed_delivery = False
        audience = _get_attr(item, "audience", "target_audience", default=None)
        if (
            current_audience is not None
            and audience is not None
            and str(audience).strip()
            and str(audience).strip() != str(current_audience).strip()
        ):
            confirmed_delivery = False

    explicit_in_quote = _get_attr(item, "in_quotation", default=None)
    if isinstance(explicit_in_quote, bool):
        in_quotation = explicit_in_quote
    else:
        quoted_spans = extract_quoted_spans(text)
        in_quotation = bool(quoted_spans) or _has_non_self_reported_speech(text)

    label = str(
        _get_attr(item, "label", "title", default="") or sender_name or text[:48]
    ).strip()
    t_idx = _get_attr(item, "turn_index", default=turn_index)
    return ReferenceCandidate(
        source_id=source_id,
        revision=revision,
        role=role,
        sender_id=sender_id,
        sender_name=sender_name,
        object_kind=object_kind,
        turn_index=int(t_idx) if isinstance(t_idx, int) else turn_index,
        label=label,
        in_quotation=in_quotation,
        revisions=revisions,
        confirmed_delivery=confirmed_delivery,
        authorized=authorized,
        text=text,
        reply_to=_normalize_reply_to(_get_attr(item, "reply_to", "reply_to_id", default=())),
        parts=parts,
    )


def _parse_ordinal_request(text: str) -> tuple[int | None, bool, str | None]:
    """Return ``(zero_based_index, is_last, requested_kind)`` if an ordinal part is referenced."""
    match = _ORDINAL_PART_RE.search(text)
    if match is None:
        return None, False, None
    num_token, last_token, unit = match.group(1), match.group(2), match.group(3)
    unit_kind = (
        "image"
        if unit in {"张", "幅", "图"}
        else "audio"
        if unit in {"首", "曲"}
        else None
    )
    if last_token:
        return -1, True, unit_kind
    if num_token.isdecimal():
        ordinal = int(num_token)
    else:
        ordinal = _ORDINAL_HAN.get(num_token, 0)
    if ordinal <= 0:
        return None, False, unit_kind
    return ordinal - 1, False, unit_kind


def _detect_requested_kind(text: str, unit_kind: str | None) -> str | None:
    if unit_kind is not None:
        return unit_kind
    if _AUDIO_KIND_RE.search(text):
        return "audio"
    if _IMAGE_KIND_RE.search(text):
        return "image"
    if _VIDEO_KIND_RE.search(text):
        return "video"
    return None


def _resolve_part_on_candidate(
    candidate: ReferenceCandidate,
    part_index: int | None,
    is_last: bool,
    requested_kind: str | None,
) -> tuple[tuple[str, str, int] | None, int | None]:
    if part_index is None and not is_last:
        return None, None
    if not candidate.authorized or not candidate.parts:
        return None, None
    matching = [
        part
        for part in candidate.parts
        if requested_kind is None or _kinds_compatible(requested_kind, part["kind"])
    ]
    if not matching:
        return None, None
    idx = len(matching) - 1 if is_last else part_index
    if idx is None or idx < 0 or idx >= len(matching):
        return None, None
    chosen = matching[idx]
    if not chosen.get("authorized", True):
        return None, None
    p_idx = int(chosen["part_index"])
    return (candidate.source_id, str(chosen.get("revision") or candidate.revision), p_idx), p_idx


def _analyze_polarity(
    current_text: str,
    candidates: Sequence[ReferenceCandidate],
    current_sender_id: str,
) -> dict[str, bool]:
    text = str(current_text or "").strip()
    quoted_spans = extract_quoted_spans(text)
    in_quotation = bool(quoted_spans) or _has_non_self_reported_speech(text)
    bare_interjection = bool(
        re.fullmatch(
            r"[\s….~～!！,，。]*(?:唉|哎|诶|呜|唔|嗯|哦|啊|呵|啧|sigh)[\s….~～!！,，。]*",
            text,
            re.IGNORECASE,
        )
    )
    double_negation = bool(_DOUBLE_NEGATION_RE.search(text))
    temporary_mood = bool(_TEMPORARY_MOOD_RE.search(text)) or bare_interjection
    rhetorical_question = bool(_RHETORICAL_QUESTION_RE.search(text))
    denies_self = bool(_DENIES_SELF_RE.search(text))
    reattributed_other = bool(_REATTRIBUTED_OTHER_RE.search(text))
    negated = bool(
        denies_self or (not double_negation and _SINGLE_NEGATION_RE.search(text))
    )
    ends_with_question = (
        text.rstrip("。！!… ~～").endswith(("?", "？", "吗", "么", "嘛"))
        or "?" in text
        or "？" in text
        or bool(_INTERROGATIVE_PREF_RE.search(text))
    )
    asserts_fact = not (
        rhetorical_question or ends_with_question or in_quotation or bare_interjection
    )

    # Check consecutive same-sender burst (trailing user turns + current_text) for mixed affect.
    burst_texts: list[str] = []
    for cand in reversed(candidates):
        if cand.role != "user":
            break
        if current_sender_id and cand.sender_id and cand.sender_id != current_sender_id:
            break
        burst_texts.append(cand.text)
        if len(burst_texts) >= 4:
            break
    burst_texts.append(text)
    combined_burst = " ".join(burst_texts)
    mixed_emotion = bool(
        _NEGATIVE_AFFECT_RE.search(combined_burst)
        and _POSITIVE_AFFECT_RE.search(combined_burst)
    )

    permanent_preference = not (
        temporary_mood
        or double_negation
        or rhetorical_question
        or denies_self
        or reattributed_other
        or in_quotation
        or mixed_emotion
        or ends_with_question
    )
    return {
        "negated": negated,
        "double_negation": double_negation,
        "rhetorical_question": rhetorical_question,
        "temporary_mood": temporary_mood,
        "permanent_preference": permanent_preference,
        "asserts_fact": asserts_fact,
        "denies_self_attribution": denies_self,
        "reattributed_to_other": reattributed_other,
        "mixed_emotion": mixed_emotion,
        "single_mood_profile_blocked": mixed_emotion or temporary_mood,
    }


_PREFERENCE_VERB = re.compile(
    r"(?P<negation>不太|不怎么|不再|没那么|不)?(?P<verb>喜欢|偏爱|偏好|喜爱|热爱|爱|讨厌|反感)"
)
_CLAUSE_CONNECTOR = (
    r"(?:但(?:是)?|而|至于|不过|只是|其实|反而(?:是)?|反倒是|倒是|主要是|"
    r"只有|仅仅|就只有|相比之下|确实|实际上|相反)?"
)
_OTHER_PERSON = re.compile(
    _CLAUSE_CONNECTOR
    + r"(?:他|她|你|别人|对方|朋友|同学|同事|群友|室友|闺蜜|有人|那位|"
    + r"我(?:妈|爸|姐|哥|妹|弟|闺蜜|室友|同事|同学|朋友)|老[\u4e00-\u9fff])"
)
_OWN_CLAUSE = re.compile(_CLAUSE_CONNECTOR + r"(?:我(?!们|妈|爸|姐|哥|妹|弟|闺蜜|室友|同事|同学|朋友)|本人)")
_NON_NAME_PREFIXES = frozenset({
    "我", "我自己", "本人", "我们", "大家", "现在", "以前", "曾经", "过去", "从前",
    "原来", "之前", "后来", "最近", "今天", "昨天", "明天", "平时", "一直", "一向",
    "从小", "其实", "确实", "真的", "本来", "还是", "只是", "不过", "但是", "可是",
    "因为", "所以", "虽然", "如果", "而且", "并且", "或者", "还有", "另外", "根本",
    "完全", "非常", "特别", "超级", "比较", "有点", "稍微", "大概", "应该", "可能",
    "肯定", "一定", "经常", "有时", "从来", "反而", "倒是", "似乎", "好像", "这里",
    "那里", "这个", "那个", "这样", "那样", "什么", "怎么", "为什么", "哪怕", "就算",
    "只要", "只有", "不仅", "不但", "既", "又", "也", "都", "才", "就", "还", "再",
    "自己", "个人", "味道", "口感", "颜色", "风格", "天气", "心情", "时候", "小时",
    "小的", "早年", "当时", "那时", "那时候", "周末", "晚上", "早上", "中午", "下午",
    "刚才", "刚刚", "目前", "目前为止", "至今",
})
_CLAUSE_CONNECTOR_PREFIX_RE = re.compile(
    r"^(?:但(?:是)?|而|至于|不过|只是|其实|反而(?:是)?|反倒是|倒是|主要是|"
    r"只有|仅仅|就只有|相比之下|确实|实际上|相反)+"
)
_GENERIC_ZH_NAMED_PREF_RE = re.compile(
    r"^([\u4e00-\u9fff]{2,3}?)"
    + r"(?:其实|一向|一直|平时|最|也|都|很|挺|特别|非常|超级|更|偏|才|不太|不怎么|没那么|不){0,3}"
    + r"(?:喜欢|偏爱|偏好|喜爱|热爱|爱吃|爱喝|爱看|爱听|讨厌|反感)"
)
_PAST_PREFERENCE_RE = re.compile(
    r"(?:小的时候|小时候|以前|曾经|过去|从前|早年|那时候)"
)
_PRESENT_NEGATE_PREF_RE = re.compile(
    r"(?:(?:但|不过|可是|只是|然而)?现在|(?:但|不过|可是)?(?:我)?根本|后来)"
    r"[^，,。！？!?]{0,6}(?:不(?:太|怎么|再)?(?:爱|喜欢|吃|喝)|戒了|讨厌|反感)"
)
_NAMED_PREFERENCE = re.compile(
    _CLAUSE_CONNECTOR
    + r"(?:小(?!的?时候|的)[\u4e00-\u9fff]{1,2}?|阿[\u4e00-\u9fff]|老[\u4e00-\u9fff]|[A-Za-z]{2,20})"
    + r"(?:其实|一向|一直|最|也|都|很|挺|特别|非常|超级|更|偏|才|不太|不怎么|没那么|不){0,3}"
    + r"(?:喜欢|偏爱|偏好|喜爱|热爱|爱|讨厌|反感)"
)


def _is_generic_named_preference(part: str) -> bool:
    """Detect ordinary 2-3 char Chinese third-party names (e.g. '林夏最喜欢吃...') without false positives."""
    stripped = _CLAUSE_CONNECTOR_PREFIX_RE.sub("", part.strip())
    m = _GENERIC_ZH_NAMED_PREF_RE.match(stripped)
    if not m:
        return False
    cand = m.group(1)
    if cand in _NON_NAME_PREFIXES or cand[:2] in _NON_NAME_PREFIXES:
        return False
    if cand.startswith(("我", "你", "他", "她", "它", "这", "那", "不", "没", "很", "挺", "超", "最", "太", "真", "好", "多", "少", "并", "非", "只", "也", "都", "才", "就", "还", "更", "偏", "反")):
        return False
    if cand.endswith(("很", "挺", "最", "也", "都", "更", "才", "就", "还", "不", "没", "超", "太", "真", "偏", "只", "爱", "反", "并", "非")):
        return False
    if cand.endswith(("时候", "天气", "味道", "感觉", "心情", "颜色", "东西", "地方", "电影", "音乐", "游戏", "咖啡", "奶茶", "圆子")):
        return False
    return True
_POST_DOUBLE_NEG_SPLIT_RE = re.compile(
    r"(?:其实|反而|反倒是|确实|实际上|还是|只是|不过|挺|很|非常|超级|一直)"
)
_INLINE_OTHER_SUBJECT_RE = re.compile(
    r"(?:他|她|对方|别人)(?:其实|一向|一直|最|也|都|很|挺|特别|非常|超级|更|偏|才|不太|不怎么|没那么|不){0,3}$"
)
_CONTRASTIVE_NAMED_SUBJECT_RE = re.compile(
    r"(?:不一样|不同|相反|倒是|相比之下)[^，,。！？!?]{0,6}"
    r"(?:小(?!的?时候|的)[\u4e00-\u9fff]{1,2}?|阿[\u4e00-\u9fff]|[A-Za-z]{2,20})"
    r"(?:其实|一向|一直|最|也|都|很|挺|特别|非常|超级|更|偏|才|不太|不怎么|没那么|不){0,3}$"
)


def _verb_belongs_to_other(clause: str, verb_start: int) -> bool:
    """Return True when a preference verb inside a joint/contrastive clause has a third-party subject."""
    prefix = clause[:verb_start]
    return bool(
        _INLINE_OTHER_SUBJECT_RE.search(prefix)
        or _CONTRASTIVE_NAMED_SUBJECT_RE.search(prefix)
    )


def _preference_topic(value: str) -> str:
    """Normalize particles and optional activity verbs, keeping the actual object."""
    text = value.strip(" \t。！？!?，,；;“”「」\"'《》")
    text = re.sub(r"(?:了|呀|呢|啦|啊|哦|的)$", "", text)
    text = re.sub(r"^的(?:是|东西是|饮料是|颜色是)", "", text)
    return re.sub(r"^(?:吃|喝|听|看|玩)(?=.)", "", text).strip(" \"'“”「」《》")


def preference_has_direct_support(
    claim: str,
    subject: str,
    citations: Sequence[tuple[str, str]],
    *,
    ambiguous: bool,
) -> bool:
    """Check automatic preference attribution against its exact cited utterances.

    Args:
        claim: Proposed preference, which can be a paraphrase.
        subject: Stable actor ID of the proposed memory.
        citations: Validated sender and original text for each cited revision.
        ambiguous: Whether current evidence has an unresolved identity collision.

    Returns:
        Whether the cited speaker can support this attribution. Mixed evidence
        requires support for the specific object in a separate assertion.
    """
    mixed = ambiguous
    assertions: list[str] = []
    for sender, original in citations:
        if sender != subject:
            mixed = True
            continue
        # Do not split on punctuation inside a quotation. A quoted title after
        # the speaker's own preference verb remains part of the assertion.
        pieces: list[str] = []
        cursor = 0
        for start, end in sorted(_find_quote_ranges(original)):
            if start <= cursor:
                continue
            prefix = original[cursor : start - 1]
            pieces.append(prefix)
            if _PREFERENCE_VERB.search(prefix[-2:]) and not _REPORTED_SPEECH_RE.search(
                prefix
            ):
                pieces.append(original[start:end])
            else:
                mixed = True
                pieces.append("。")
            cursor = end + 1
        pieces.append(original[cursor:])
        sentences = re.split(r"(?<=[。！？!?\r\n；;])", "".join(pieces))
        for position, sentence in enumerate(sentences):
            # “她说，我喜欢…” is still reported. “她说她喜欢…，我喜欢…”
            # has an independent second subject.
            # An unquoted performed line can also contain a first-person claim.
            # Keep independent assertions in later sentences eligible.
            if re.search(
                r"(?:歌词(?:里|中)?(?:唱|写|说|是|[:：])|(?:角色扮演|扮演角色|台词|念白|剧本)\s*[:：，,])",
                sentence,
            ):
                mixed = True
                continue
            offset = 0
            clauses = []
            for comma in re.finditer(r"[,，]\s*", sentence):
                prev_chunk = sentence[offset : comma.start()]
                if (
                    _OTHER_PERSON.match(sentence, comma.end())
                    or _NAMED_PREFERENCE.match(sentence, comma.end())
                    or _is_generic_named_preference(sentence[comma.end() :])
                    or _TEMPORARY_MOOD_RE.match(sentence, comma.end())
                    or (
                        _DOUBLE_NEGATION_RE.search(prev_chunk)
                        and _POST_DOUBLE_NEG_SPLIT_RE.match(sentence, comma.end())
                    )
                    or (
                        _OWN_CLAUSE.match(sentence, comma.end())
                        and not _has_reported_speech_prefix(
                            sentence[offset : comma.end()], comma.end() - offset
                        )
                    )
                ):
                    clauses.append(prev_chunk)
                    offset = comma.end()
            clauses.append(sentence[offset:])
            # A change of mind can follow a full stop. Resolve an omitted
            # object only against the immediately preceding past preference.
            following = (
                sentences[position + 1].strip() if position + 1 < len(sentences) else ""
            )
            superseded = bool(
                _PAST_PREFERENCE_RE.search(sentence)
                and _PRESENT_NEGATE_PREF_RE.match(following)
                and re.match(
                    r"^(?:但|不过|可是|只是|然而)?(?:现在|后来)(?:我)?(?:已经|早就)?"
                    r"(?:不(?:太|怎么|再)?(?:爱|喜欢|吃|喝)|戒|讨厌|反感)(?:它|这个)?了?[。！？!?，,；;\s]*$",
                    following,
                )
            )
            for part in clauses:
                part = part.strip("。；; \t\r\n")
                part = re.sub(r"^(?:我|我自己|本人)说[:：,\s]*(?=我|本人)", "", part)
                if not part:
                    continue
                if (
                    _NAMED_PREFERENCE.match(part)
                    or _is_generic_named_preference(part)
                    or _OTHER_PERSON.match(part)
                    or (
                        _PAST_PREFERENCE_RE.search(part)
                        and (superseded or _PRESENT_NEGATE_PREF_RE.search(part))
                    )
                    or not _analyze_polarity(part, (), sender)["permanent_preference"]
                    or (ambiguous and not _OWN_CLAUSE.match(part))
                ):
                    mixed = True
                    continue
                part_verbs = list(_PREFERENCE_VERB.finditer(part))
                if part_verbs and any(
                    _verb_belongs_to_other(part, verb.start()) for verb in part_verbs
                ):
                    mixed = True
                    if all(
                        _verb_belongs_to_other(part, verb.start())
                        for verb in part_verbs
                    ):
                        continue
                assertions.append(part)
    match = _PREFERENCE_VERB.search(claim)
    if not match:
        # Keep non-verbal paraphrases unless attribution is mixed.
        return (
            any(claim.strip() in part for part in assertions)
            if mixed
            else bool(assertions)
        )

    # A separate preference is not evidence for this one, even if the speaker
    # is unambiguous. Only compare polarity within the same verb's object.
    topic = _preference_topic(claim[match.end() :])
    if not topic:
        return False
    negative = bool(match["negation"]) != (match["verb"] in {"讨厌", "反感"})
    for part in reversed(assertions):
        verbs = list(_PREFERENCE_VERB.finditer(part))
        for index in reversed(range(len(verbs))):
            verb = verbs[index]
            if _verb_belongs_to_other(part, verb.start()):
                continue
            end = verbs[index + 1].start() if index + 1 < len(verbs) else len(part)
            # Match complete coordinated objects. A shared substring is
            # insufficient, especially when the later clause is a negation.
            objects = re.split(
                r"[，,。；;]|因为|但是|所以", part[verb.end() : end], maxsplit=1
            )[0]
            if index + 1 < len(verbs):
                objects = re.sub(
                    r"(?:而且|但是|不过|也|又|更|还|但|却|而|并|反而)+$", "", objects
                )
            if topic != _preference_topic(objects) and not any(
                topic == _preference_topic(item)
                for item in re.split(
                    r"、|以及|还有|(?<=.)(?:和|跟|与)(?=.)",
                    objects,
                )
            ):
                continue
            is_negative = bool(verb["negation"]) != (verb["verb"] in {"讨厌", "反感"})
            return negative == is_negative
    return False


def is_short_response(text: str) -> bool:
    """Reuse the exact response grammar at the private history read boundary."""
    return bool(_SHORT_ACK_RE.match(text) or _SHORT_DISMISSAL_RE.match(text))


def resolve_turn_references(
    current_text: str,
    *,
    reply_to_id: str | Sequence[str] | None = None,
    history_turns: Sequence[Any] = (),
    current_sender_id: str = "",
    current_sender_name: str = "",
    current_audience: str | None = None,
) -> dict[str, Any]:
    """Build short-lived per-turn reference candidates and attribution signals.

    Strict resolution order:
    1. Explicit ``reply_to_id`` target (never overridden by newer unrelated turns).
    2. Confirmed delivery filtering when asking what the assistant previously said.
    3. Compatible object kind (``image`` vs ``audio``/``music`` vs ``video``) and
       ordinal media-part selection ``(source_id, revision, part_index)``.
    4. Same-name distinct-``sender_id`` ambiguity preservation (never merges by nickname).
    5. Scoped short-response binding for ``算了`` / ``嗯`` (never authorizes multiple
       actions from one minimal acknowledgment or cancels unrelated tasks by keyword).
    """
    text = str(current_text or "").strip()
    sender_id = str(current_sender_id or "").strip()
    sender_name = str(current_sender_name or "").strip()

    candidates = [
        _normalize_candidate(item, idx, current_audience=current_audience)
        for idx, item in enumerate(history_turns or ())
    ]
    by_id = {cand.source_id: cand for cand in candidates if cand.source_id}
    authorized_candidates = [cand for cand in candidates if cand.authorized]

    quoted_spans = extract_quoted_spans(text)
    in_quotation = bool(quoted_spans) or _has_non_self_reported_speech(text)
    polarity = _analyze_polarity(text, authorized_candidates, sender_id)

    reply_ids = _normalize_reply_to(reply_to_id)
    explicit_cand: ReferenceCandidate | None = None
    for rid in reply_ids:
        found = by_id.get(rid)
        if found is not None and found.authorized:
            if found.role != "assistant" or found.confirmed_delivery:
                explicit_cand = found
                break

    ord_index, is_last_part, unit_kind = _parse_ordinal_request(text)
    requested_kind = _detect_requested_kind(text, unit_kind)

    resolved_cand: ReferenceCandidate | None = explicit_cand
    resolved_part: tuple[str, str, int] | None = None
    resolved_part_index: int | None = None
    ambiguous = False
    ambiguity_reason = ""
    ambiguity_candidates: list[ReferenceCandidate] = []

    # 1. Explicit reply target + optional ordinal media part resolution.
    if explicit_cand is not None:
        resolved_part, resolved_part_index = _resolve_part_on_candidate(
            explicit_cand, ord_index, is_last_part, requested_kind
        )

    # 2. Confirmed assistant spoken-history lookup (e.g. "你上次说了什么").
    confirmed_assistant = [
        cand
        for cand in authorized_candidates
        if cand.role == "assistant" and cand.confirmed_delivery
    ]
    if resolved_cand is None and _ASSISTANT_SPOKEN_QUERY_RE.search(text):
        if confirmed_assistant:
            resolved_cand = confirmed_assistant[-1]

    # 3. Same-name distinct-sender_id ambiguity check (never merge by nickname!).
    if explicit_cand is None:
        senders_by_name: dict[str, dict[str, ReferenceCandidate]] = {}
        for cand in authorized_candidates:
            if cand.role == "assistant" or not cand.sender_name or not cand.sender_id:
                continue
            senders_by_name.setdefault(cand.sender_name, {})[cand.sender_id] = cand

        for name, id_map in senders_by_name.items():
            if len(id_map) >= 2 and (
                name in text
                or (_THIRD_PERSON_PRONOUN_RE.search(text) and not requested_kind)
            ):
                ambiguous = True
                ambiguity_reason = "same_name_distinct_senders"
                ambiguity_candidates = list(id_map.values())
                resolved_cand = None
                break

    # 4. Compatible object-kind narrowing (when no explicit reply and not name-ambiguous).
    if not ambiguous and resolved_cand is None and requested_kind is not None:
        kind_matches = [
            cand
            for cand in authorized_candidates
            if (cand.role != "assistant" or cand.confirmed_delivery)
            and (
                _kinds_compatible(requested_kind, cand.object_kind)
                or any(
                    part.get("authorized", True)
                    and _kinds_compatible(requested_kind, part["kind"])
                    for part in cand.parts
                )
            )
        ]
        if kind_matches:
            resolved_cand = kind_matches[-1]
            resolved_part, resolved_part_index = _resolve_part_on_candidate(
                resolved_cand, ord_index, is_last_part, requested_kind
            )

    # 5. Scoped short-response binding ("算了" / "嗯").
    short_response: dict[str, Any] | None = None
    is_dismissal = bool(_SHORT_DISMISSAL_RE.match(text))
    is_ack = bool(_SHORT_ACK_RE.match(text))
    if is_dismissal or is_ack:
        resp_kind = "dismissal" if is_dismissal else "acknowledgment"
        if explicit_cand is not None:
            can_authorize = (
                resp_kind == "acknowledgment"
                and explicit_cand.role == "assistant"
                and explicit_cand.confirmed_delivery
                and not explicit_cand.in_quotation
            )
            short_response = {
                "kind": resp_kind,
                "bound_target": explicit_cand.to_dict(),
                "bound_targets": [explicit_cand.to_dict()],
                "target_role": explicit_cand.role,
                "target_in_quotation": explicit_cand.in_quotation,
                "ambiguous": False,
                "ambiguity_reason": "",
                "cancel_unrelated_tasks": False,
                "review_target_only": resp_kind == "dismissal",
                "authorized_action_count": 1 if can_authorize else 0,
            }
        else:
            # Find recent open questions/proposals since the current speaker's last turn.
            open_questions: list[ReferenceCandidate] = []
            for cand in reversed(authorized_candidates):
                if cand.role == "user" and (
                    (sender_id and cand.sender_id == sender_id)
                    or (not sender_id and sender_name and cand.sender_name == sender_name)
                ):
                    break
                if cand.role == "assistant" and not cand.confirmed_delivery:
                    continue
                if _OPEN_QUESTION_RE.search(cand.text):
                    open_questions.append(cand)
            open_questions.reverse()
            if len(open_questions) == 1:
                only = open_questions[0]
                resolved_cand = only
                can_authorize = (
                    resp_kind == "acknowledgment"
                    and only.role == "assistant"
                    and only.confirmed_delivery
                    and not only.in_quotation
                )
                short_response = {
                    "kind": resp_kind,
                    "bound_target": only.to_dict(),
                    "bound_targets": [only.to_dict()],
                    "target_role": only.role,
                    "target_in_quotation": only.in_quotation,
                    "ambiguous": False,
                    "ambiguity_reason": "",
                    "cancel_unrelated_tasks": False,
                    "review_target_only": resp_kind == "dismissal",
                    "authorized_action_count": 1 if can_authorize else 0,
                }
            else:
                ambiguous = True
                ambiguity_reason = (
                    "multiple_open_questions"
                    if len(open_questions) >= 2
                    else "no_explicit_target"
                )
                ambiguity_candidates = list(open_questions)
                resolved_cand = None
                short_response = {
                    "kind": resp_kind,
                    "bound_target": None,
                    "bound_targets": [],
                    "target_role": "",
                    "target_in_quotation": False,
                    "ambiguous": True,
                    "ambiguity_reason": ambiguity_reason,
                    "cancel_unrelated_tasks": False,
                    "review_target_only": resp_kind == "dismissal",
                    "authorized_action_count": 0,
                }

    allow_long_term_attribution = not (
        ambiguous
        or in_quotation
        or polarity["rhetorical_question"]
        or polarity["temporary_mood"]
        or polarity["double_negation"]
        or polarity["denies_self_attribution"]
        or polarity["reattributed_to_other"]
        or polarity["mixed_emotion"]
        or not polarity["asserts_fact"]
    )

    return {
        "candidates": [cand.to_dict() for cand in authorized_candidates],
        "confirmed_assistant_candidates": [cand.to_dict() for cand in confirmed_assistant],
        "explicit_target": explicit_cand.to_dict() if explicit_cand is not None else None,
        "resolved_target": resolved_cand.to_dict() if resolved_cand is not None else None,
        "resolved_part": resolved_part,
        "part_index": resolved_part_index,
        "requested_kind": requested_kind,
        "ambiguous": ambiguous,
        "ambiguity_reason": ambiguity_reason,
        "ambiguity_candidates": [cand.to_dict() for cand in ambiguity_candidates],
        "in_quotation": in_quotation,
        "quoted_spans": quoted_spans,
        "polarity": polarity,
        "short_response": short_response,
        "allow_long_term_attribution": allow_long_term_attribution,
    }
