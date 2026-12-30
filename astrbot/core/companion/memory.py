"""MemoryService using shared original-host source and transaction authority."""

import asyncio
import hashlib
import json
import math
import re
import time
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import (
    bindparam,
    func,
    literal_column,
    or_,
    select,
    text,
)
from sqlalchemy.exc import SQLAlchemyError

from astrbot import logger
from astrbot.core.agent.message import (
    HistorySourceBinding,
    SourceReference,
    bind_checkpoint_messages,
)
from astrbot.core.db import session_transaction_invalid
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ConversationV2,
    SourceHead,
    SourceRevision,
)
from astrbot.core.exceptions import NumericPreparationPermissionChanged
from astrbot.core.source_manager import (
    _parse_scope_or_domain_tuple,
    _session_ro_json_memo,
)
from astrbot.core.utils.turn_timing import get_turn_timing

from .authority import (
    _call_legacy_available,
    _event_is_private,
    is_non_firsthand_reality,
)
from .continuity import (
    ALL_GROUP_INSTRUCTION,
    FOLLOWUP_TYPES,
    LOCAL_CONTINUITY_TYPES,
    continuity_records,
    current_personal_records,
    recent_continuity_context,
)
from .continuity import VISIBILITY as CONTINUITY_VISIBILITY
from .memory_references import ACTOR_SCOPED_KINDS, revision_invalidates, truthy
from .reference_resolver import preference_has_direct_support
from .semantic import memory_semantic_scores
from .settings import (
    capability_enabled,
    configured_flag,
    memory_read_policy,
    memory_scope_enabled,
)
from .soul.service import (
    SoulService,
    get_companion_turn_context,
    resolve_soul_persona_id,
    verified_owner_turn_domain,
)
from .temporal import (
    LOCAL_TZ,
    extract_mentioned_windows,
    memory_time_ranges,
    overlaps_time_window,
    parse_time_intent,
    timestamp,
)

CHAT_RERANK_PREPARATION_TIMEOUT = 2.0
_recall_deadline = ContextVar("companion_recall_deadline", default=None)


@contextmanager
def chat_recall_budget(deadline):
    """Keep mandatory source checks inside the caller's existing deadline."""
    token = _recall_deadline.set(deadline.when())
    try:
        yield
    finally:
        _recall_deadline.reset(token)


def _optional_ranking_timeout(configured, *, rerank=False):
    end = _recall_deadline.get()
    if end is None:
        return configured
    available = max(0.0, end - asyncio.get_running_loop().time())
    reserve = CHAT_RERANK_PREPARATION_TIMEOUT
    if rerank:
        # Embedding still has ranking ahead. At the last optional stage keep
        # a proportional window for fallback and fresh authority checks.
        reserve = min(reserve, max(0.75, available * 0.25))
    remaining = max(0.0, available - reserve)
    return remaining if configured is None else min(configured, remaining)


_MEMORY_TYPE_ALIASES = {
    "fact": "observation",
    "事实": "observation",
    "preference": "preference",
    "偏好": "preference",
    "commitment": "commitment",
    "约定": "commitment",
}


def automatic_capture_minimum(configuration) -> int:
    capture = configuration.get("memory_capture", {})
    try:
        return max(1, int(capture.get("capture_min_chars", 2)))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid configured memory capture length") from exc


def automatic_capture_text_allowed(text_value: str, minimum: int) -> bool:
    if not isinstance(text_value, str):
        return False
    original_text = text_value.strip()
    undecorated = original_text
    while undecorated:
        stripped = re.sub(
            r"^(?:\[(?:CQ:at,|at:|reply:|引用消息)[^\]]*\]|<(?:at|reply)\b[^>]*>|@\S{1,64}\s+)\s*",
            "",
            undecorated,
            flags=re.I,
        ).strip()
        if stripped == undecorated:
            break
        undecorated = stripped
    return (
        len(original_text) >= minimum
        and any(char.isalnum() for char in original_text)
        and not undecorated.startswith(("/", "／", "!", "！", "#", "＃", "﹟"))
    )


def automatic_capture_source_allowed(event, source, configuration, minimum) -> bool:
    flag = (
        "capture_bot_responses"
        if source["sender_id"] == event.get_self_id()
        else "capture_user_messages"
    )
    return configured_flag(
        configuration, "memory_capture", flag
    ) and automatic_capture_text_allowed(source["text"], minimum)


class MemoryCommitReceipts(list):
    """Memory receipts with the number of new review markers committed alongside them."""

    def __init__(self, outcomes, reviewed_count: int):
        super().__init__(outcomes)
        self.reviewed_count = reviewed_count


def normalize_memory_type(value) -> str | None:
    """Map 3-category shorthand aliases to canonical types while preserving all 9 enums."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    folded = cleaned.casefold()
    if folded in _MEMORY_TYPE_ALIASES:
        return _MEMORY_TYPE_ALIASES[folded]
    return cleaned


def _resolve_memory_original_ts(payload, record_created_at) -> float | None:
    """Resolve the memory's true historical timestamp.

    Checks ``_legacy_import.original_created_at`` -> ``payload.occurred_at`` ->
    ``record_created_at`` so legacy imports never lose their original date or
    appear brand-new after an index rebuild.
    """
    if isinstance(payload, Mapping):
        legacy = payload.get("_legacy_import")
        if isinstance(legacy, Mapping):
            legacy_ts = timestamp(legacy.get("original_created_at"))
            if legacy_ts is not None and 0 < legacy_ts < 253402214400:
                return legacy_ts
        occurred_ts = timestamp(payload.get("occurred_at"))
        if occurred_ts is not None and 0 < occurred_ts < 253402214400:
            return occurred_ts
    return timestamp(record_created_at)


def _epistemic_effective_ts(payload, record_created_at) -> float | None:
    """Resolve the epistemic time when a revision's claim became known/effective."""
    if isinstance(payload, Mapping):
        for field in ("explanation_effective_at", "observed_at"):
            val = timestamp(payload.get(field))
            if val is not None and 0 < val < 253402214400:
                return val
    return _resolve_memory_original_ts(payload, record_created_at)


def _injection_budget_size(row):
    """Estimate prompt-rendered size without unrendered SHA-256 source_ref bloat."""
    content = str(row.get("content") or "")
    meta_len = 24
    for field in (
        "memory_id",
        "title",
        "behavior_key",
        "continuity_key",
        "continuity_status",
        "subject_id",
        "author_id",
        "recorded_on",
        "occurred_at",
        "observed_at",
        "explanation_effective_at",
        "memory_type",
        "reality_level",
        "revision_kind",
        "former_claim",
        "sayability",
        "evidence",
    ):
        value = row.get(field)
        if value:
            meta_len += len(str(value)) + 10
    provenance = row.get("provenance")
    if isinstance(provenance, Mapping) and provenance:
        meta_len += len(json.dumps(provenance, ensure_ascii=False, separators=(",", ":"))) + 12
    elif isinstance(provenance, str) and provenance:
        meta_len += len(provenance) + 12
    return len(content) + meta_len


def _resolve_event_tz(context, event, now=None):
    """Resolve the active conversation timezone, falling back to now.tzinfo or LOCAL_TZ."""
    get_config = getattr(context, "get_config", None)
    if callable(get_config):
        try:
            cfg = get_config(getattr(event, "unified_msg_origin", None))
        except Exception:
            cfg = None
        if isinstance(cfg, Mapping):
            tz_name = cfg.get("timezone")
            if isinstance(tz_name, str) and tz_name.strip():
                try:
                    return ZoneInfo(tz_name.strip())
                except (ValueError, ZoneInfoNotFoundError):
                    pass
    if isinstance(now, datetime) and now.tzinfo is not None:
        return now.tzinfo
    return LOCAL_TZ


def _extract_lineage_parents(memory_id: str, raw_payload) -> tuple[str, ...]:
    """Return explicit parent memory IDs from _derivation or provenance lineage fields."""
    if not isinstance(raw_payload, Mapping):
        return ()
    parents: list[str] = []
    derivation = raw_payload.get("_derivation")
    if isinstance(derivation, Mapping):
        for ref in derivation.get("memory", ()):
            if (
                isinstance(ref, Mapping)
                and ref.get("kind") == "memory"
                and isinstance(ref.get("id"), str)
                and ref["id"].strip()
                and ref["id"].strip() != memory_id
            ):
                parents.append(ref["id"].strip())
    provenance = raw_payload.get("provenance")
    if isinstance(provenance, Mapping):
        for field in (
            "lineage_root",
            "origin_memory_id",
            "source_memory_id",
            "parent_memory_id",
            "derived_from",
        ):
            val = provenance.get(field)
            if isinstance(val, str) and val.strip() and val.strip() != memory_id:
                parents.append(val.strip())
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str) and item.strip() and item.strip() != memory_id:
                        parents.append(item.strip())
    raw_root = raw_payload.get("_lineage_root")
    if isinstance(raw_root, str) and raw_root.strip() and raw_root.strip() != memory_id:
        parents.append(raw_root.strip())
    return tuple(dict.fromkeys(parents))


def _resolve_lineage_roots(
    memory_id: str,
    parents_by_id: Mapping[str, tuple[str, ...]],
    *,
    memo: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    """Resolve a memory's canonical lineage root tuple through its derivation DAG."""
    if memo is not None and memory_id in memo:
        return memo[memory_id]
    roots: set[str] = set()
    stack = [memory_id]
    visited: set[str] = set()
    saw_cycle = False
    while stack:
        current = stack.pop()
        if current in visited:
            saw_cycle = True
            continue
        if memo is not None and current in memo:
            roots.update(memo[current])
            visited.add(current)
            continue
        visited.add(current)
        parents = parents_by_id.get(current, ())
        unseen = [parent for parent in parents if parent not in visited]
        if not unseen:
            if not parents:
                roots.add(current)
            else:
                saw_cycle = True
                roots.add(current)
        else:
            stack.extend(unseen)
    resolved = tuple(sorted(roots))
    if memo is not None and not saw_cycle:
        memo[memory_id] = resolved
    return resolved


def _injection_origin(
    row,
    *,
    origin_key: str | None = None,
    derivation: Mapping | None = None,
    lineage_roots: tuple[str, ...] | None = None,
    is_legacy: bool = False,
):
    """Return canonical origin keys for collapsing same-witness equivalent/derived facts.

    Collapses:
    - Exact-content equivalents sharing the exact same native witness set.
    - Same logical slot (``_origin_key`` / provenance ``key_slot``) sharing the exact
      same underlying native witness set (e.g. paraphrased summaries across passes).
    - Same derivation lineage root(s) (``_derivation.memory`` / provenance lineage)
      sharing the exact same underlying native witness set.

    Never collapses distinct independent facts sharing one source message (different
    slots, different lineage roots, and different content) and never uses text
    similarity thresholds.
    """
    refs = row.get("source_refs")
    content = row.get("content")
    if (
        row.get("memory_type") not in {"observation", "event", "preference", "person"}
        or not refs
        or "source_ref_count" in row  # only a bounded tail is visible
        or not isinstance(content, str)
        or not content.strip()
        or is_legacy
        or row.get("_legacy_import")
        or row.get("visibility") in {"shared_personal", CONTINUITY_VISIBILITY}
    ):
        return None
    witnesses: set[tuple[str, str]] = set()
    for ref in refs:
        if not isinstance(ref, Mapping):
            return None
        witness = (ref.get("message_id"), ref.get("revision"))
        if not all(isinstance(value, str) and value for value in witness):
            return None
        witnesses.add(witness)
    if isinstance(derivation, Mapping):
        for ref in derivation.get("native", ()):
            if not isinstance(ref, Mapping):
                return None
            witness = (ref.get("message_id"), ref.get("revision"))
            if not all(isinstance(value, str) and value for value in witness):
                return None
            witnesses.add(witness)
    witnesses_key = tuple(sorted(witnesses))
    qualifiers = (
        "subject_id", "sensitivity", "visibility", "reality_level", "sayability",
        "occurred_at", "valid_from", "valid_to", "time_range", "provenance",
    )
    lineage_qualifiers = (
        "subject_id", "sensitivity", "visibility", "reality_level", "sayability",
        "occurred_at", "valid_from", "valid_to", "time_range",
    )
    provenance = row.get("provenance")
    verified_flag = (
        bool(provenance["original_source_verified"])
        if isinstance(provenance, Mapping)
        and "original_source_verified" in provenance
        and provenance["original_source_verified"] is not None
        else None
    )
    content_sig = json.dumps([row.get(key) for key in qualifiers], sort_keys=True)
    lineage_sig = json.dumps(
        [*(row.get(key) for key in lineage_qualifiers), verified_flag],
        sort_keys=True,
    )
    keys: list[tuple] = [
        ("content", witnesses_key, content.strip(), content_sig),
    ]
    slot = origin_key
    if not slot and isinstance(provenance, Mapping):
        raw_slot = provenance.get("key_slot") or provenance.get("slot")
        if isinstance(raw_slot, str) and raw_slot.strip():
            slot = raw_slot.strip().casefold()
    if isinstance(slot, str) and slot.strip():
        keys.append(("slot", witnesses_key, slot.strip().casefold(), lineage_sig))
    if lineage_roots:
        keys.append(("lineage", witnesses_key, tuple(lineage_roots), lineage_sig))
    return tuple(keys)


def _ranked_memory_page(found, policy, *, for_injection=False):
    selected, used = [], 2
    for _, _, row in found:
        size = (
            _injection_budget_size(row)
            if for_injection
            else len(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            + bool(selected)
        )
        if (
            policy.character_budget is not None
            and used + size > policy.character_budget
        ):
            continue
        selected.append(row)
        used += size
        if len(selected) == policy.limit:
            break
    return selected


_INJECTION_DROP_FIELDS = frozenset(
    {
        "associations",
        "persona_summary",
        "canonical_summary",
        "key_facts",
        "routine_check_notes",
        "participants",
        "tags",
        "topics",
    }
)
_INJECTION_MAX_SOURCE_REFS = 3
_INJECTION_MAX_EVIDENCE_CHARS = 120


def _compact_injection_evidence(value) -> str | None:
    if isinstance(value, str):
        text_val = " ".join(value.split())
    elif isinstance(value, list):
        parts = [
            " ".join(str(item).split())
            for item in value
            if isinstance(item, str) and item.strip()
        ]
        text_val = "; ".join(parts)
    else:
        return None
    if not text_val:
        return None
    if len(text_val) > _INJECTION_MAX_EVIDENCE_CHARS:
        return text_val[: _INJECTION_MAX_EVIDENCE_CHARS - 1].rstrip() + "…"
    return text_val


def _compact_injection_provenance(value):
    if isinstance(value, Mapping):
        compact = {}
        kind = value.get("kind")
        if isinstance(kind, str) and kind.strip():
            compact["kind"] = kind.strip()[:64]
        if "original_source_verified" in value and value["original_source_verified"] is not None:
            compact["original_source_verified"] = bool(value["original_source_verified"])
        return compact or None
    if isinstance(value, str) and value.strip():
        return value.strip()[:64]
    return None


def _memory_injection_projection(payload):
    """Strip bulky archival metadata while keeping epistemic qualifiers concise and bounded."""
    projected = {}
    for key, value in payload.items():
        if key in _INJECTION_DROP_FIELDS:
            continue
        if key in {"valid_from", "valid_to"} and not value:
            continue
        if key in {"reality_level", "sayability"}:
            if isinstance(value, str) and value.strip():
                projected[key] = value.strip()[:40]
            continue
        if key == "provenance":
            compact_prov = _compact_injection_provenance(value)
            if compact_prov is not None:
                projected[key] = compact_prov
            continue
        if key == "evidence":
            compact_ev = _compact_injection_evidence(value)
            if compact_ev is not None:
                projected[key] = compact_ev
            continue
        projected[key] = value
    return projected


def _compact_injection_refs(refs):
    """Keep source_refs bounded for prompt injection so huge ref arrays never drop memories."""
    if not isinstance(refs, list) or len(refs) <= _INJECTION_MAX_SOURCE_REFS:
        return refs, {}
    return refs[-_INJECTION_MAX_SOURCE_REFS:], {"source_ref_count": len(refs)}


def _memory_searchable_text(payload):
    """Collect only semantic text fields so JSON keys and metadata enums never match."""
    parts = []
    title = payload.get("title")
    if isinstance(title, str) and title.strip():
        parts.append(title.strip())
    content = payload.get("content")
    if isinstance(content, str) and content:
        parts.append(content)
    origin_prompt = payload.get("_origin_prompt_text")
    if isinstance(origin_prompt, str) and origin_prompt.strip():
        parts.append(origin_prompt.strip())
    if payload.get("revision_kind") == "revision":
        former = payload.get("former_claim")
        if isinstance(former, str) and former.strip():
            parts.append(former.strip())
    for summary_field in ("canonical_summary", "persona_summary"):
        summary = payload.get(summary_field)
        if isinstance(summary, str) and summary and summary != content:
            parts.append(summary)
    for field in ("topics", "key_facts", "tags"):
        values = payload.get(field)
        if isinstance(values, list):
            parts.extend(item for item in values if isinstance(item, str) and item)
        elif isinstance(values, str) and values:
            parts.append(values)
    evidence = payload.get("evidence")
    if isinstance(evidence, str) and evidence:
        parts.append(evidence)
    elif isinstance(evidence, list):
        parts.extend(item for item in evidence if isinstance(item, str) and item)
    elif isinstance(evidence, Mapping):
        parts.extend(item for item in evidence.values() if isinstance(item, str) and item)
    for field in ("jargon", "expression"):
        value = payload.get(field)
        if isinstance(value, str) and value:
            parts.append(value)
        elif isinstance(value, Mapping):
            parts.extend(
                item for item in value.values() if isinstance(item, str) and item
            )
        elif isinstance(value, list):
            parts.extend(item for item in value if isinstance(item, str) and item)
    legacy_graph = payload.get("_legacy_graph")
    if isinstance(legacy_graph, list):
        for edge in legacy_graph:
            if not isinstance(edge, Mapping):
                continue
            for edge_field in (
                "source_label",
                "target_label",
                "tag",
                "relation",
                "label",
                "entity",
                "content",
            ):
                val = edge.get(edge_field)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
    return "\n".join(parts).casefold()


_CHINESE_STOPWORD_BIGRAMS = frozenset(
    {
        "主人",
        "猫猫",
        "人家",
        "宝宝",
        "今晚",
        "今天",
        "明天",
        "昨天",
        "前天",
        "后天",
        "昨晚",
        "明晚",
        "现在",
        "刚刚",
        "刚才",
        "时候",
        "之前",
        "之后",
        "以前",
        "以后",
        "一直",
        "一下",
        "一点",
        "一些",
        "一起",
        "一样",
        "一般",
        "怎么",
        "什么",
        "为什",
        "么样",
        "么时",
        "么办",
        "哪里",
        "这里",
        "那里",
        "这个",
        "那个",
        "哪个",
        "这些",
        "那些",
        "哪些",
        "可以",
        "不是",
        "就是",
        "也是",
        "都是",
        "还是",
        "或者",
        "还有",
        "而且",
        "但是",
        "不过",
        "虽然",
        "因为",
        "所以",
        "如果",
        "已经",
        "只是",
        "只要",
        "只有",
        "觉得",
        "感觉",
        "以为",
        "知道",
        "不知",
        "希望",
        "想要",
        "应该",
        "肯定",
        "可能",
        "好像",
        "大概",
        "其实",
        "然后",
        "接着",
        "帮我",
        "给我",
        "我们",
        "你们",
        "他们",
        "她们",
        "它们",
        "咱们",
        "大家",
        "自己",
        "东西",
        "事情",
        "问题",
        "说话",
        "真的",
        "确实",
        "比较",
        "非常",
        "有点",
        "这么",
        "那么",
        "没有",
        "有没",
        "是不",
        "好嘛",
        "好的",
        "好吧",
        "行吧",
        "对啊",
        "是啊",
        "嗯嗯",
        "哈哈",
        "呜呜",
        "呵呵",
        "嘻嘻",
        "嘿嘿",
        "晚安",
        "早安",
        "好呀",
        "是的",
        "对的",
        "嗯哼",
        "干嘛",
        "干啥",
        "在吗",
        "人在",
        "起来",
        "下来",
        "出来",
        "回去",
        "回来",
        "过来",
        "进去",
        "上去",
        "不要",
        "不能",
        "不会",
        "不用",
        "不想",
        "没啥",
        "没事",
        "吃点",
        "喝点",
        "的吧",
        "了吧",
        "了吗",
        "的吗",
        "的啊",
        "的呀",
        "的呢",
        "的嘛",
        "的哦",
        "了啊",
        "了呀",
        "了呢",
        "了嘛",
        "着呢",
        "我的",
        "你的",
        "他的",
        "她的",
        "它的",
    }
)

_CHINESE_STOPWORD_CHARS = frozenset(
    "的了是在我有你他她它这那就不也都还要去来看说吃喝玩给把被和跟对吗呢吧啊呀哦嘛啦喵嗯唔哈呜"
    "很太真好大小多上中下里外前后左右一二三四五六七八九十个只些次件点子着过得地而与或及等为以因由从"
    "向到让叫想问听见做用找买拿带穿放走跑坐站躺睡醒哭笑爱怕懂知觉能可会该愿欲须再又才刚已曾正仍却"
    "但虽若则既便即乃所之其此彼每各某全整半双两几谁啥哪怎何么哇唉咳哼喂嘿哟"
    "主人家自己什时候现依然如果且者经比较非常应肯定直起样般帮话事情东西题安嘻嘿呵"
    "今明昨早晚天日别色回咱您咋呗喽咧办"
)

_MEMORY_TYPE_QUALITY_WEIGHTS = {
    "preference": 1.35,
    "commitment": 1.35,
    "open_task": 1.35,
    "behavior": 1.35,
    "person": 1.35,
    "observation": 1.20,
    "event": 1.20,
    "jargon": 1.20,
    "expression": 1.20,
    "tool_memory": 1.20,
    "self_utterance": 0.88,
    # Self-narrated assistant actions are weakly informative and must not
    # outrank partner facts, even when they match the query verbatim.
    "self_action": 0.65,
    "conversation_summary": 0.85,
}
_SINGLE_CJK_TERM_WEIGHT = 0.28
_SINGLE_CJK_ONLY_PRUNE_RATIO = 0.09
_OPEN_FOLLOWUP_FALLBACK_WINDOW = 14 * 86400
_RECENT_DURABLE_FALLBACK_WINDOW = 48 * 3600
_RECENT_DURABLE_FALLBACK_TYPES = frozenset(
    {"observation", "preference", "event", "commitment", "open_task", "person"}
)


_SELF_RECALL_QUERY_RE = re.compile(
    r"(?:你|您|猫猫|杰米妮).{0,10}(?:说过|提过|讲过|聊过|选|喜欢|爱吃|爱喝|偏好|记得|决定|打算|画|听过|写过|最爱|那(?:次|天|时候|会儿)|上次|之前|刚才)"
    r"|(?:上次|之前|那天|刚才|之前说).{0,12}(?:你|您|猫猫|杰米妮)"
)
_SELF_RECALL_ACTION_CHARS = frozenset("吃喝玩听看画写读买穿带去睡梦选配唱拍聊")


def _is_self_recall_query(query: str) -> bool:
    """Return True when the query grammatically asks about what the companion previously said/chose."""
    if not isinstance(query, str) or not query.strip():
        return False
    return bool(_SELF_RECALL_QUERY_RE.search(query))


def classify_self_utterance_attribution(
    src: Mapping,
    *,
    target_persona: str | None,
    self_id: str,
    corroborated_personas: set[str] | frozenset[str] | None = None,
    origin_occurred_at: float | None = None,
) -> tuple[str, bool, str]:
    """Read-only attribution interpreter for protocol_accepted self-utterances (Buckets A/B/C).

    Bucket A: explicit non-empty persona_id matching target_persona.
    Bucket B: missing/empty persona_id corroborated unambiguously by event-time
        conversation source bindings with known occurred_at.
    Bucket C: uncorroborated, conflicting, or unknown-persona legacy rows (never
        promoted to verified self-utterance recall; retained untouched for legacy uses).
    """
    if (
        src.get("source_kind") != "protocol_accepted"
        or str(src.get("sender_id") or "") != str(self_id or "")
    ):
        return "rejected", False, "not_protocol_self"
    norm_target = str(target_persona).strip() if isinstance(target_persona, str) else ""
    raw_persona = src.get("persona_id")
    rec_persona = str(raw_persona).strip() if isinstance(raw_persona, str) else ""
    if rec_persona:
        if not norm_target:
            return "C", False, "unknown_target_persona"
        if rec_persona != norm_target:
            return "rejected", False, "wrong_persona"
        return "A", True, "explicit_persona"
    if not norm_target:
        return "C", False, "missing_persona_and_target"
    occ_ts = timestamp(src.get("occurred_at"))
    if occ_ts is None and origin_occurred_at is not None:
        occ_ts = timestamp(origin_occurred_at)
    corroborated = {
        str(p).strip()
        for p in (corroborated_personas or ())
        if isinstance(p, str) and p.strip()
    }
    if len(corroborated) > 1:
        return "C", False, "conflicting_corroboration"
    if corroborated and norm_target not in corroborated:
        return "rejected", False, "corroborated_other_persona"
    if corroborated == {norm_target}:
        if occ_ts is None:
            return "C", False, "corroborated_missing_timestamp"
        return "B", True, "corroborated_conversation_binding"
    return "C", False, "uncorroborated_missing_persona"


def _legacy_reply_index(
    history: list[dict],
) -> tuple[list[tuple[str, str, str]], dict[tuple[str, str], list[tuple[int, int]]]]:
    """Index validated replies without expanding each binding's ancestors.

    Args:
        history: One conversation's persisted checkpoint messages.

    Returns:
        Reply evidence in depth-first order and disjoint half-open ranges of
        replies per source revision. Every descendant inherits its base's refs,
        so a whole subtree needs only one range per direct reference.
    """
    children: dict[int, list] = {}
    for msg in bind_checkpoint_messages(history):
        binding = msg._source_binding
        if binding is not None:
            children.setdefault(id(binding.base), []).append(msg)

    replies = []
    ranges: dict[tuple[str, str], list[tuple[int, int]]] = {}
    # Visit incomplete and non-assistant nodes too: their children can inherit
    # evidence from them. Use an explicit stack for deep checkpoint chains.
    stack = [(msg, None) for msg in children.get(id(None), ())]
    while stack:
        msg, start = stack.pop()
        binding = msg._source_binding
        if start is None:
            stack.append((msg, len(replies)))
            stack.extend((child, None) for child in children.get(id(binding), ()))
            if msg.role == "assistant" and binding.complete:
                body = msg.content
                if isinstance(body, list):
                    body = "".join(getattr(part, "text", "") or "" for part in body)
                text_norm = body.strip() if isinstance(body, str) else ""
                replies.append((binding.scope, binding.persona_id.strip(), text_norm))
        elif start < len(replies):
            # Subtrees finish in nondecreasing end order. Coalesce repeated
            # direct references, including those already seen in descendants.
            for key in binding._refs:
                spans = ranges.setdefault(key, [])
                left = start
                while spans and spans[-1][1] >= left:
                    left = min(left, spans.pop()[0])
                spans.append((left, len(replies)))
    return replies, ranges


def _legacy_corroboration(rows, targets):
    """Compare the same window, authorship and exact text in live and offline reads."""
    found = {}
    for umo, conv_persona, raw in rows:
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(parsed, list):
                continue
            messages = bind_checkpoint_messages(parsed)
        except (ValueError, TypeError, AttributeError):
            continue
        for msg in messages:
            binding = getattr(msg, "_source_binding", None)
            if msg.role != "assistant" or not binding or not binding.complete:
                continue
            persona = str(binding.persona_id or "").strip()
            text = msg.content
            if isinstance(text, list):
                text = "".join(getattr(part, "text", "") or "" for part in text)
            for sid, rev in binding.source_refs:
                key = (umo, sid, rev)
                if key not in targets:
                    continue
                scope, source_text = targets[key]
                people = found.setdefault((scope, sid, rev), set())
                matches = (
                    isinstance(text, str)
                    and isinstance(source_text, str)
                    and text.strip()
                    and text.strip() == source_text.strip()
                )
                if not (
                    matches
                    and persona
                    and binding.scope == scope
                    and (not conv_persona or str(conv_persona).strip() == persona)
                ):
                    people.update(("<conflict>", "<invalid>"))
                else:
                    people.add(persona)
    return found


def audit_legacy_self_utterance_buckets(
    conn,
    *,
    target_persona: str | None = None,
    limit: int | None = None,
) -> dict[str, object]:
    """Read-only SQLite audit summarizing Bucket A/B/C counts without modifying data."""
    sql = """
        SELECT h.scope, h.source_id, h.revision, r.content
        FROM source_heads h
        JOIN source_revisions r
          ON h.scope = r.scope AND h.source_id = r.source_id AND h.revision = r.revision
        WHERE h.allowed = 1 AND h.conflicted = 0
          AND instr(r.content, '"protocol_accepted"') > 0
    """
    if isinstance(limit, int) and limit > 0:
        sql += f" LIMIT {limit}"
    rows = conn.execute(sql).fetchall()
    # Build read-only event-time corroboration index from conversations if table exists
    conv_index: dict[tuple[str, str, str], set[str]] = {}
    has_convs = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversations'"
        ).fetchone()
    )
    if has_convs:
        targets = {}
        for scope, sid, rev, raw in rows:
            try:
                _, platform, _, kind, target = _parse_scope_or_domain_tuple(scope)
                body = json.loads(raw).get("text")
            except (TypeError, ValueError, AttributeError):
                continue
            targets[(f"{platform}:{kind}:{target}", sid, rev)] = (scope, body)
        conv_index = _legacy_corroboration(
            conn.execute(
                "SELECT user_id, persona_id, content FROM conversations WHERE content IS NOT NULL"
            ),
            targets,
        )
    counts = {"A": 0, "B": 0, "C": 0, "rejected": 0, "total_protocol_accepted": 0, "missing_occurred_at": 0, "substantive_text": 0}
    reasons: dict[str, int] = {}
    for scope, sid, srev, raw in rows:
        try:
            src = json.loads(raw)
        except Exception:
            continue
        if not isinstance(src, Mapping) or src.get("source_kind") != "protocol_accepted":
            continue
        counts["total_protocol_accepted"] += 1
        if isinstance(src.get("text"), str) and len(src["text"].strip()) >= 2:
            counts["substantive_text"] += 1
        if timestamp(src.get("occurred_at")) is None:
            counts["missing_occurred_at"] += 1
        try:
            scope_parts = _parse_scope_or_domain_tuple(scope)
            self_id = str(scope_parts[2]) if isinstance(scope_parts, (list, tuple)) and len(scope_parts) >= 3 else str(src.get("sender_id") or "")
        except Exception:
            self_id = str(src.get("sender_id") or "")
        corroborated = conv_index.get((scope, sid, srev), set())
        effective_target = target_persona or (
            str(src.get("persona_id")).strip()
            if isinstance(src.get("persona_id"), str) and src.get("persona_id").strip()
            else (next(iter(corroborated)) if len(corroborated) == 1 else None)
        )
        origin_time = None
        origin = src.get("origin_source")
        if isinstance(origin, dict) and not timestamp(src.get("occurred_at")):
            linked = conn.execute(
                "SELECT r.content FROM source_heads h JOIN source_revisions r USING(scope,source_id,revision) "
                "WHERE h.allowed=1 AND h.conflicted=0 AND h.scope=? AND h.source_id=? AND h.revision=?",
                (scope, origin.get("message_id"), origin.get("revision")),
            ).fetchone()
            if linked:
                try:
                    origin_time = json.loads(linked[0]).get("occurred_at")
                except (ValueError, TypeError, AttributeError):
                    pass
        bucket, _allowed, reason = classify_self_utterance_attribution(
            src,
            origin_occurred_at=origin_time,
            target_persona=effective_target,
            self_id=self_id,
            corroborated_personas=corroborated,
        )
        counts[bucket] = counts.get(bucket, 0) + 1
        reasons[reason] = reasons.get(reason, 0) + 1
    return {"counts": counts, "reasons": reasons}


def _extract_lexical_terms(query: str) -> tuple[set[str], set[str]]:
    """Extract filtered bigram/alphanumeric terms and salient single-CJK terms."""
    raw_terms = set(re.findall(r"[a-z0-9_]+", query.casefold()))
    chinese = re.findall(r"[\u3400-\u9fff]+", query)
    for part in chinese:
        raw_terms.update(
            part[index : index + 2] for index in range(len(part) - 1)
        )
    filtered_terms = {
        term for term in raw_terms if term not in _CHINESE_STOPWORD_BIGRAMS
    }
    terms = filtered_terms or raw_terms
    if not filtered_terms:
        return terms, set()
    char_terms = {
        ch
        for part in chinese
        for ch in part
        if ch not in _CHINESE_STOPWORD_CHARS and ch not in terms
    }
    return terms, char_terms


def _lexical_score_multiplier(
    payload, recency_ts, now_ts, *, is_legacy: bool | None = None
) -> float:
    """Apply structured memory quality weighting and a mild bounded recency boost."""
    multiplier = _MEMORY_TYPE_QUALITY_WEIGHTS.get(payload.get("memory_type"), 1.0)
    legacy_flag = bool(payload.get("_legacy_import")) if is_legacy is None else bool(is_legacy)
    if legacy_flag:
        # Legacy batches contain repeated low-signal daily fragments; they
        # remain eligible but must not crowd out newer, structured evidence.
        multiplier *= 0.7
    if is_non_firsthand_reality(payload):
        # Dreams, speculations, and unverified inferences remain recallable with
        # explicit epistemic tags but must not outrank verified firsthand facts.
        multiplier *= 0.8
    if recency_ts is not None and 0 < recency_ts < 253402214400:
        age_days = max(0.0, (now_ts - recency_ts) / 86400.0)
        multiplier *= 1.0 + 0.12 * math.exp(-age_days / 14.0)
    return multiplier


_QUOTED_SPAN_RE = re.compile(
    r"“[^”]*”|「[^」]*」|『[^』]*』|‘[^’]*’|\"[^\"]*\"|'[^']*'|《[^》]*》"
)
_THIRD_PARTY_REPORTED_PREFIX_RE = re.compile(
    r"(?:"
    r"(?:^|[\s，,、:：;；。！？!])"
    r"(?:他|她|它|他们|她们|别人|人家|对方|朋友|同事|同学|老板|领导|老师|家人|爸妈|爸爸|妈妈|室友|群友|网友|客服)"
    r"(?:刚才|刚刚|昨天|今天|之前|还|也|又|曾|都){0,2}"
    r"(?:说|讲|提到|提起|告诉我|跟我说|发消息说|留言说|回复说|回复|写道|写着|答应|承诺|约定|原话(?:是)?)"
    r"|(?:转述|原话|引述|引用|台词|摘录|转发|听说|据说|听人说|听朋友说|听他说|听她说)"
    r")"
    r"[^。！？!\n；;]{0,16}$"
)
_THIRD_PARTY_PHRASE_LEAD_RE = re.compile(
    r"^\s*(?:他|她|它|他们|她们|别人|人家|对方|朋友|同事|同学|老板|领导|老师|家人|爸妈|爸爸|妈妈|室友|群友|网友|客服)"
    r"(?:刚才|刚刚|昨天|今天|之前|还|也|又|曾|都){0,2}"
    r"(?:说|讲|提到|提起|告诉我|跟我说|发消息说|留言说|回复说|回复|写道|写着|答应|承诺|约定|原话(?:是)?)"
)


def _is_quoted_or_reported_speech(original: str, phrase: str) -> bool:
    """Return True if ``phrase`` only appears inside quotes or third-party reported speech."""
    cleaned = phrase.strip()
    if not original or not cleaned:
        return False
    if _THIRD_PARTY_PHRASE_LEAD_RE.search(cleaned):
        return True
    quote_spans = [(m.start(), m.end()) for m in _QUOTED_SPAN_RE.finditer(original)]
    pos = 0
    matched_any = False
    while True:
        idx = original.find(cleaned, pos)
        if idx == -1:
            break
        matched_any = True
        end = idx + len(cleaned)
        in_quotes = any(q_start <= idx and end <= q_end for q_start, q_end in quote_spans)
        if not in_quotes:
            clause_start = 0
            for sep in ("。", "！", "!", "？", "?", "\n", "；", ";"):
                found_sep = original.rfind(sep, 0, idx)
                if found_sep != -1:
                    clause_start = max(clause_start, found_sep + 1)
            prefix = original[clause_start:idx]
            if not _THIRD_PARTY_REPORTED_PREFIX_RE.search(prefix):
                return False
        pos = idx + 1
    return matched_any


_FOLLOWUP_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?\n；;]+")
_FOLLOWUP_CLAUSE_SPLIT_RE = re.compile(r"[,，、]+")
_FOLLOWUP_INTERROGATIVE_RE = re.compile(
    r"(?:[?？]\s*$|(?:要不要|能不能|可不可以|行不行|好不好|吗|呢)\s*[?？]?$|"
    r"(?:要是|如果|假如|万一|说不定|也许|可能|看情况))"
)
_FOLLOWUP_NEG_CANCEL_RE = re.compile(
    r"(?:不[会要去打算想再]|没[有要打算]|别|取消|算了|放弃|作罢|推掉)"
)
_FOLLOWUP_META_PREFIX_RE = re.compile(
    r"^(?:(?:主人|用户|对方|我们|双方)?(?:约定|承诺|待办|说好|计划|答应|提醒)[：:，,\s]*)+"
)
_FOLLOWUP_TIME_ANCHOR_RE = re.compile(
    r"(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|"
    r"\d{1,2}月\d{1,2}[日号]|"
    r"(?:今天|明天|后天|大后天|今晚|明晚|明早|今早|昨晚|本周|这周|下周|下下周|这个?周末|下个?周末)(?:早上|上午|中午|下午|傍晚|晚上|夜里|凌晨)?|"
    r"(?:周|星期|礼拜)[一二三四五六日天1-7]|"
    r"(?:上午|早上|中午|下午|傍晚|晚上|夜里|凌晨)?\s*\d{1,2}\s*(?:点半|点\d{1,2}分?|:\d{2}|点)|"
    r"\d+\s*(?:个?小时|分钟|天|周|个月)|"
    r"半个?小时|"
    r"(?:一|二|两|三|四|五|六|七|八|九|十|十一|十二)点半?|"
    r"\d+)"
)
_FOLLOWUP_CN_NUM_MAP = (
    ("十二", "12"),
    ("十一", "11"),
    ("十", "10"),
    ("九", "9"),
    ("八", "8"),
    ("七", "7"),
    ("六", "6"),
    ("五", "5"),
    ("四", "4"),
    ("三", "3"),
    ("两", "2"),
    ("二", "2"),
    ("一", "1"),
)
_FOLLOWUP_STOP_CHARS = frozenset(
    "的了呢吧啊呀哦嘛嗯哈和跟与把被给让向从在到就也还又都只才再很太更挺这那我你他她它"
)


def _normalize_followup_text(text: str) -> str:
    norm = re.sub(r"\s+", "", text.strip())
    norm = norm.replace("半个小时", "半小时")
    norm = norm.replace("礼拜", "周").replace("星期", "周")
    norm = norm.replace("明早", "明天早上").replace("今早", "今天早上")
    norm = norm.replace("今晚", "今天晚上").replace("明晚", "明天晚上")
    norm = norm.replace("这个周末", "这周末").replace("下个周末", "下周末")
    for cn, digit in _FOLLOWUP_CN_NUM_MAP:
        norm = norm.replace(f"{cn}点", f"{digit}点")
        norm = norm.replace(f"{cn}个小时", f"{digit}小时")
        norm = norm.replace(f"{cn}小时", f"{digit}小时")
        norm = norm.replace(f"{cn}分钟", f"{digit}分钟")
        norm = norm.replace(f"{cn}天", f"{digit}天")
    norm = re.sub(r"(\d+)个小时", r"\1小时", norm)
    return norm


def _followup_anchors(text: str) -> set[str]:
    norm = _normalize_followup_text(text)
    anchors: set[str] = set()
    for match in _FOLLOWUP_TIME_ANCHOR_RE.finditer(norm):
        token = match.group().strip()
        if not token:
            continue
        anchors.add(token)
        # Also break compound day+time (e.g. "明天上午") into base day token so
        # sentence "明天上午9点..." covers content "明天9点...".
        for day_prefix in ("今天", "明天", "后天", "大后天", "这周末", "下周末", "这周", "本周", "下周"):
            if token.startswith(day_prefix) and token != day_prefix:
                anchors.add(day_prefix)
    return anchors


def _followup_effective_chars(text: str) -> str:
    norm = _normalize_followup_text(text)
    cleaned = re.sub(r"[^\u3400-\u9fffa-z0-9]", "", norm.casefold())
    return "".join(ch for ch in cleaned if ch not in _FOLLOWUP_STOP_CHARS)


def _followup_bigrams(chars: str) -> set[str]:
    if len(chars) < 2:
        return set()
    return {chars[i : i + 2] for i in range(len(chars) - 1)}


def _strip_followup_reported(sentence: str) -> str:
    s = _QUOTED_SPAN_RE.sub("", sentence).strip()
    if not s or _THIRD_PARTY_PHRASE_LEAD_RE.search(s):
        return ""
    if _THIRD_PARTY_REPORTED_PREFIX_RE.search(s):
        return ""
    # Drop any comma-delimited subclause introduced by third-party reported speech
    kept = []
    for clause in _FOLLOWUP_CLAUSE_SPLIT_RE.split(s):
        c = clause.strip()
        if not c:
            continue
        if _THIRD_PARTY_PHRASE_LEAD_RE.search(c) or _THIRD_PARTY_REPORTED_PREFIX_RE.search(c):
            continue
        kept.append(c)
    return "，".join(kept)


def _followup_has_direct_support(
    original: str,
    content: str,
    *,
    status: str = "open",
    evidence_quote: object = None,
) -> tuple[bool, str]:
    """Validate same-window commitment/open_task against 5 deterministic anti-hallucination guards."""
    cleaned = content.strip()
    if not original or not cleaned:
        return False, "empty"
    if _THIRD_PARTY_PHRASE_LEAD_RE.search(cleaned):
        return False, "third_party_lead"
    # Path A: exact verbatim substring (100% backward-compatible fast path,
    # while still blocking purely tentative/hypothetical suggestions like "...好不好？")
    if cleaned in original:
        if _is_quoted_or_reported_speech(original, cleaned):
            return False, "quoted_or_reported"
        if status != "resolved":
            pos = original.find(cleaned)
            s_start = 0
            for sep in ("。", "！", "!", "？", "?", "\n", "；", ";"):
                found = original.rfind(sep, 0, pos)
                if found != -1:
                    s_start = max(s_start, found + 1)
            s_end = len(original)
            for sep in ("。", "！", "!", "？", "?", "\n", "；", ";"):
                found = original.find(sep, pos + len(cleaned))
                if found != -1:
                    s_end = min(s_end, found + 1)
            containing = original[s_start:s_end].strip()
            if (
                cleaned != containing
                and re.search(
                    r"(?:(?:要不要|好不好|行不行)\s*[?？]?$|(?:要是|如果|假如|万一|说不定))",
                    containing,
                )
            ):
                return False, "tentative_exact"
        return True, "exact_ok"

    # Path B: faithful concise summary with 5 deterministic guards
    core_content = _FOLLOWUP_META_PREFIX_RE.sub("", cleaned).strip() or cleaned
    content_chars = _followup_effective_chars(core_content)
    if len(content_chars) < 4:
        return False, "too_short"
    content_bigrams = _followup_bigrams(content_chars)
    content_anchors = _followup_anchors(core_content)
    content_has_neg = bool(_FOLLOWUP_NEG_CANCEL_RE.search(_normalize_followup_text(core_content)))

    quote_clean = (
        evidence_quote.strip()
        if isinstance(evidence_quote, str) and evidence_quote.strip()
        else ""
    )
    if quote_clean and (
        len(_followup_effective_chars(quote_clean)) < 4
        or _is_quoted_or_reported_speech(original, quote_clean)
    ):
        return False, "invalid_evidence_quote"

    raw_sentences = [
        seg.strip() for seg in _FOLLOWUP_SENTENCE_SPLIT_RE.split(original) if seg.strip()
    ]
    direct_sentences = [
        ds for seg in raw_sentences if (ds := _strip_followup_reported(seg))
    ]
    if not direct_sentences:
        return False, "no_direct_clause"

    last_reason = "lexical_mismatch"
    for sent in direct_sentences:
        if quote_clean and quote_clean not in sent:
            last_reason = "quote_not_in_sentence"
            continue
        if status != "resolved":
            if _FOLLOWUP_INTERROGATIVE_RE.search(sent):
                last_reason = "interrogative_or_tentative"
                continue
            sent_anchors = _followup_anchors(sent)
            if content_anchors and not content_anchors.issubset(sent_anchors):
                last_reason = "anchor_mismatch"
                continue
            # Polarity conservation on the core action sub-clause inside the sentence
            clauses = [c.strip() for c in _FOLLOWUP_CLAUSE_SPLIT_RE.split(sent) if c.strip()]
            if not clauses:
                clauses = [sent]
            best_clause = max(
                clauses,
                key=lambda cl: (
                    len(content_bigrams & _followup_bigrams(_followup_effective_chars(cl))),
                    len(set(content_chars) & set(_followup_effective_chars(cl))),
                ),
            )
            clause_has_neg = bool(
                _FOLLOWUP_NEG_CANCEL_RE.search(_normalize_followup_text(best_clause))
            )
            if clause_has_neg != content_has_neg:
                last_reason = "polarity_mismatch"
                continue
        sent_chars = _followup_effective_chars(sent)
        sent_bigrams = _followup_bigrams(sent_chars)
        matched_chars = sum(1 for ch in content_chars if ch in sent_chars)
        if matched_chars < 4:
            last_reason = "char_overlap_low"
            continue
        if content_bigrams:
            precision = len(content_bigrams & sent_bigrams) / len(content_bigrams)
            if precision < 0.60:
                last_reason = "bigram_precision_low"
                continue
        return True, "path_b_ok"
    return False, last_reason


def _is_privacy_or_retraction_marker(payload) -> bool:
    """Return True if a revision carries privacy, redaction, deletion, or retraction markers."""
    if not isinstance(payload, Mapping):
        return False
    if str(payload.get("operation") or "").strip().casefold() in {
        "retract",
        "delete",
        "redact",
        "scrub",
    }:
        return True
    if any(
        truthy(payload.get(flag))
        for flag in (
            "deleted",
            "_deleted",
            "redacted",
            "_redacted",
            "retracted",
            "_retracted",
            "scrubbed",
            "_scrubbed",
            "revoked",
            "_revoked",
            "scope_narrowed",
            "_scope_narrowed",
        )
    ):
        return True
    for privacy_key in ("_privacy", "_privacy_tombstone"):
        if privacy_key in payload and payload[privacy_key] is not None:
            privacy = payload[privacy_key]
            if not isinstance(privacy, Mapping):
                return True
            action = str(privacy.get("action") or "").strip().casefold()
            if action in {
                "redact",
                "scrub",
                "revoke",
                "retract",
                "forget",
                "delete",
                "scope_narrow",
                "scope_narrowing",
            }:
                return True
            if any(
                truthy(privacy.get(flag))
                for flag in (
                    "redacted",
                    "scrubbed",
                    "revoked",
                    "retracted",
                    "deleted",
                    "scope_narrowed",
                )
            ):
                return True
            if privacy:
                return True
    return False


def _privacy_marker_floor_revision(
    payload: Mapping, row_revision: int
) -> tuple[int, bool]:
    """Return ``(floor_revision, is_inclusive_clean_floor)`` for a privacy marker.

    Aligned with ``_privacy.min_valid_revision`` replay semantics: revisions
    strictly below ``floor_revision`` are tainted. The marker row itself may
    serve as a clean ancestor baseline only when it carries an explicit positive
    ``min_valid_revision <= row_revision`` without hard deletion/redaction flags
    or a retract/delete/redact/scrub operation.
    """
    privacy = payload.get("_privacy", payload.get("_privacy_tombstone"))
    tombstone = payload.get("_privacy_tombstone")
    has_hard_flag = any(
        truthy(payload.get(flag))
        for flag in (
            "deleted",
            "_deleted",
            "redacted",
            "_redacted",
            "retracted",
            "_retracted",
            "scrubbed",
            "_scrubbed",
            "revoked",
            "_revoked",
            "scope_narrowed",
            "_scope_narrowed",
        )
    )
    has_explicit_floor = (
        isinstance(privacy, Mapping)
        and privacy.get("min_valid_revision") is not None
        and not has_hard_flag
    )
    if has_explicit_floor:
        raw_min = privacy.get("min_valid_revision")
        if not isinstance(raw_min, (bool, float)):
            try:
                minimum = int(raw_min)
            except (TypeError, ValueError, OverflowError):
                minimum = 0
            if minimum > 0:
                hard_op = str(payload.get("operation") or "").strip().casefold() in {
                    "retract",
                    "delete",
                    "redact",
                    "scrub",
                }
                privacy_hard_flag = any(
                    truthy(mapping.get(flag))
                    for mapping in (privacy, tombstone)
                    if isinstance(mapping, Mapping)
                    for flag in (
                        "redacted",
                        "scrubbed",
                        "revoked",
                        "retracted",
                        "deleted",
                        "scope_narrowed",
                    )
                )
                return minimum, (
                    minimum <= row_revision and not hard_op and not privacy_hard_flag
                )
    return row_revision + 1, False


def _rerank_document_text(row: Mapping) -> str:
    """Build concise rerank input text carrying date, subject, type, and reality context."""
    content = str(row.get("content") or "")
    prefixes = []
    mem_type = row.get("memory_type")
    if isinstance(mem_type, str) and mem_type.strip():
        prefixes.append(f"type={mem_type.strip()}")
    subject = row.get("subject_id")
    if isinstance(subject, str) and subject.strip():
        prefixes.append(f"subject={subject.strip()}")
    date_hint = (
        row.get("source_occurred_on")
        or row.get("occurred_at")
        or row.get("recorded_on")
    )
    if isinstance(date_hint, str) and date_hint.strip():
        prefixes.append(f"date={date_hint.strip()[:32]}")
    reality = row.get("reality_level")
    if isinstance(reality, str) and reality.strip():
        prefixes.append(f"reality={reality.strip()[:24]}")
    if not prefixes:
        return content
    return f"[{' | '.join(prefixes)}] {content}"


def _source_field(item, name, default=None):
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def expand_adjacent_source_context(sources, target_refs, *, radius: int = 1) -> list:
    """Retrieve immediate prior/next authorized turns along reply_to or chronology.

    Pure read-only helper operating exclusively on already-authorized source items
    within the same scope without introducing a third store. Preserves confirmed
    assistant replies and media placeholders.
    """
    if type(radius) is not int or radius < 0:
        raise ValueError("Adjacent context radius must be a non-negative integer")
    if not sources or not target_refs:
        return []
    target_pairs: set[tuple[str, str | None]] = set()
    target_ids: set[str] = set()
    for ref in target_refs:
        if isinstance(ref, str) and ref:
            target_ids.add(ref)
        elif isinstance(ref, tuple) and len(ref) == 2 and isinstance(ref[0], str) and ref[0]:
            target_pairs.add((ref[0], str(ref[1]) if ref[1] is not None else None))
        elif isinstance(ref, Mapping) and isinstance(ref.get("message_id"), str) and ref["message_id"]:
            rev = ref.get("revision")
            target_pairs.add((ref["message_id"], str(rev) if rev is not None else None))
    if not target_pairs and not target_ids:
        return []

    authorized: list[tuple[int, str, str, str | None, float | None, str | None, object]] = []
    for idx, item in enumerate(sources):
        state = _source_field(item, "state", "available")
        if state is not None and state != "available":
            continue
        msg_id = _source_field(item, "message_id") or _source_field(item, "source_id")
        if not isinstance(msg_id, str) or not msg_id:
            continue
        raw_rev = _source_field(item, "revision")
        rev = str(raw_rev) if raw_rev is not None else None
        raw_scope = _source_field(item, "scope")
        scope = str(raw_scope) if raw_scope is not None else ""
        ts = timestamp(_source_field(item, "occurred_at"))
        if ts is None:
            ts = timestamp(_source_field(item, "created_at"))
        reply_to = (
            _source_field(item, "reply_to")
            or _source_field(item, "reply_to_id")
            or _source_field(item, "parent_message_id")
        )
        if not isinstance(reply_to, str) or not reply_to:
            reply_to = None
        authorized.append((idx, scope, msg_id, rev, ts, reply_to, item))

    if not authorized:
        return []

    by_scope: dict[str, list[tuple[int, str, str, str | None, float | None, str | None, object]]] = {}
    for entry in authorized:
        by_scope.setdefault(entry[1], []).append(entry)

    selected_entries: list[tuple[int, float, object]] = []
    seen_keys: set[tuple[str, str, str | None]] = set()
    for scope, bucket in by_scope.items():
        bucket.sort(
            key=lambda e: (
                0 if e[4] is not None else 1,
                e[4] if e[4] is not None else float(e[0]),
                e[0],
            )
        )
        id_to_indices: dict[str, list[int]] = {}
        reply_children: dict[str, list[int]] = {}
        for pos, entry in enumerate(bucket):
            id_to_indices.setdefault(entry[2], []).append(pos)
            if entry[5] is not None:
                reply_children.setdefault(entry[5], []).append(pos)

        seed_positions: set[int] = set()
        for pos, entry in enumerate(bucket):
            msg_id, rev = entry[2], entry[3]
            if (
                msg_id in target_ids
                or (msg_id, rev) in target_pairs
                or (msg_id, None) in target_pairs
            ):
                seed_positions.add(pos)
        if not seed_positions:
            continue

        included: set[int] = set(seed_positions)
        n = len(bucket)
        for pos in list(seed_positions):
            lo = max(0, pos - radius)
            hi = min(n - 1, pos + radius)
            included.update(range(lo, hi + 1))

        frontier = set(seed_positions)
        for _hop in range(max(1, radius)):
            next_frontier: set[int] = set()
            for pos in frontier:
                entry = bucket[pos]
                parent_id = entry[5]
                if parent_id is not None:
                    for p_pos in id_to_indices.get(parent_id, ()):
                        if p_pos not in included:
                            included.add(p_pos)
                            next_frontier.add(p_pos)
                for c_pos in reply_children.get(entry[2], ()):
                    if c_pos not in included:
                        included.add(c_pos)
                        next_frontier.add(c_pos)
            if not next_frontier:
                break
            frontier = next_frontier

        for pos in sorted(included):
            entry = bucket[pos]
            dedupe_key = (scope, entry[2], entry[3])
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            sort_ts = entry[4] if entry[4] is not None else float(entry[0])
            selected_entries.append((entry[0], sort_ts, entry[6]))

    selected_entries.sort(key=lambda item: (item[1], item[0]))
    return [item[2] for item in selected_entries]


def memory_projection(payload):
    """Keep interpreted content separate from storage-only index admission.

    Args:
        payload: Complete canonical stored interpretation.

    Returns:
        The complete public/semantic interpretation without internal index state.
    """
    return {
        key: value
        for key, value in payload.items()
        if key
        not in {
            "graph_indexed",
            "_derivation",
            "_legacy_import",
            "_legacy_graph",
            "_behavior_key",
            "_continuity_key",
            "_continuity_group",
            "_origin_key",
            "_privacy",
            "_privacy_tombstone",
        }
    }


# Bumped on every local memory/source write. Cache readers also pin the
# originating session, so another transaction can never inherit its snapshot.
_prior_revision_generation = 0


def _quantized_recall_now() -> float:
    return float(math.floor(time.time() / 900.0) * 900)


@lru_cache(maxsize=128)
def _utterance_query(token_count, fragment_count):
    """Extract each receipt and its live origin once for all recall lanes.

    All scope, actor, content hints and limits remain per-read parameters.
    Only SQL structure is shared. No source or authorization outlives the read.
    """

    def score(column):
        return " + ".join(
            f"(instr({column}, :fragment_{i}) > 0)" for i in range(fragment_count)
        )

    def matches(column):
        return " OR ".join(f"instr({column}, :cue_{i}) > 0" for i in range(token_count))

    lanes = []
    if fragment_count:
        for lane, column in enumerate(("body", "prompt")):
            lanes.append(f"""
                SELECT sid, rev, pos, {lane} AS lane, strength FROM (
                    SELECT sid, rev, pos, {score(column)} AS strength FROM utterances
                    ORDER BY strength DESC, pos DESC LIMIT :half
                ) WHERE strength > 0
            """)
    lanes.append(f"""
        SELECT sid, rev, pos, 2 AS lane, 0 AS strength FROM (
            SELECT sid, rev, pos FROM utterances
            WHERE {matches("body")} OR {matches("prompt")}
            ORDER BY pos DESC LIMIT :cap
        )
    """)
    return text(f"""
        WITH utterances AS MATERIALIZED (
            SELECT h.source_id AS sid, h.revision AS rev, h.rowid AS pos,
                   lower(json_extract(r.content,'$.text')) AS body,
                   lower(json_extract(q.content,'$.text')) AS prompt
              FROM source_heads h JOIN source_revisions r
                ON r.scope=h.scope AND r.source_id=h.source_id AND r.revision=h.revision
              LEFT JOIN source_heads p
                ON p.scope=h.scope AND p.allowed=1 AND p.conflicted=0
               AND p.source_id=json_extract(r.content,'$.origin_source.message_id')
               AND p.revision=json_extract(r.content,'$.origin_source.revision')
              LEFT JOIN source_revisions q
                ON q.scope=p.scope AND q.source_id=p.source_id AND q.revision=p.revision
             WHERE h.scope=:utterance_scope AND h.allowed=1 AND h.conflicted=0
               AND instr(r.content,'"protocol_accepted"')>0
               AND instr(r.content,:utterance_actor)>0
               AND json_valid(r.content)=1
               AND json_extract(r.content,'$.source_kind')='protocol_accepted'
               AND json_extract(r.content,'$.sender_id')=:utterance_actor
        )
        SELECT sid, rev, pos FROM ({" UNION ALL ".join(lanes)})
        ORDER BY lane, strength DESC, pos DESC
    """)


@lru_cache(maxsize=1)
def _utterance_statement():
    """Cache only SQL shape. Bind the live scope, sender and search terms on every execution."""
    scope = bindparam("utterance_scope")
    self_id = bindparam("utterance_actor")
    stmt = (
        select(
            SourceHead.source_id,
            SourceHead.revision,
            literal_column("source_heads.rowid"),
        )
        .join(
            SourceRevision,
            (SourceHead.scope == SourceRevision.scope)
            & (SourceHead.source_id == SourceRevision.source_id)
            & (SourceHead.revision == SourceRevision.revision),
        )
        .where(
            SourceHead.scope == scope,
            SourceHead.allowed.is_(True),
            ~SourceHead.conflicted,
            func.instr(SourceRevision.content, '"protocol_accepted"') > 0,
            func.instr(SourceRevision.content, self_id) > 0,
            func.json_valid(SourceRevision.content) == 1,
            func.json_extract(SourceRevision.content, "$.source_kind")
            == "protocol_accepted",
            func.json_extract(SourceRevision.content, "$.sender_id") == self_id,
        )
    )
    return stmt


class MemoryService:
    """Own one interpretation category without a separate store or runtime."""

    expand_adjacent_source_context = staticmethod(expand_adjacent_source_context)

    def __init__(self, authority):
        self.authority = authority
        self._semantic_injection_cooldown = {}
        self._prior_revision_cache = {}
        self._legacy_corroboration_cache = {}

    async def _latest_valid_prior_revision(
        self, session, domain, kind, identity, before, scope=None
    ):
        global _prior_revision_generation
        # Session.info dies with the transaction. Python can recycle the session
        # object's id, which must never turn a different transaction's revision
        # into a cache hit. Lightweight session doubles without info stay uncached.
        info = getattr(session, "info", None)
        if info is None:
            return await self._lookup_latest_valid_prior_revision(
                session, domain, kind, identity, before, scope
            )
        cache_key = (domain, kind, identity, before, scope)
        cache = info.setdefault("_companion_prior_revision", {})
        cached = cache.get(cache_key)
        if cached is not None and cached[0] == _prior_revision_generation:
            return cached[1]
        result = await self._lookup_latest_valid_prior_revision(
            session, domain, kind, identity, before, scope
        )
        cache[cache_key] = (_prior_revision_generation, result)
        return result

    @staticmethod
    async def _lookup_latest_valid_prior_revision(
        session, domain, kind, identity, before, scope=None
    ):
        """Recover latest allowed, non-deleted prior lineage with valid refs.

        A revision is only a clean ancestor when every native source it cites
        is still an allowed, unconflicted ``SourceHead`` in ``scope``. A
        lineage tainted by a recalled or revoked user message must never be
        reused as derivation or as the dossier shrinkage baseline.
        """
        if before is None:
            return None
        rows = (
            await session.execute(
                select(CompanionRevision)
                .join(
                    CompanionHead,
                    (CompanionHead.domain == CompanionRevision.domain)
                    & (CompanionHead.kind == CompanionRevision.kind)
                    & (CompanionHead.entry_id == CompanionRevision.entry_id),
                )
                .where(
                    CompanionRevision.domain == domain,
                    CompanionRevision.kind == kind,
                    CompanionRevision.entry_id == identity,
                    CompanionRevision.revision < before,
                    CompanionHead.allowed,
                )
                .order_by(CompanionRevision.revision.desc())
            )
        ).scalars()
        floor_revision = 1
        for row in rows:
            row_rev = getattr(row, "revision", None)
            if type(row_rev) is int and row_rev < floor_revision:
                return None
            try:
                payload = json.loads(row.payload)
                refs = json.loads(row.source_refs)
            except (TypeError, ValueError):
                continue
            if not (
                isinstance(payload, dict)
                and isinstance(refs, list)
                and all(
                    isinstance(ref, dict)
                    and isinstance(ref.get("message_id"), str)
                    and (
                        type(ref.get("revision")) is int
                        or (
                            isinstance(ref.get("revision"), str)
                            and ref["revision"]
                        )
                    )
                    for ref in refs
                )
            ):
                continue
            if _is_privacy_or_retraction_marker(payload):
                # Respect explicit _privacy.min_valid_revision floor semantics:
                # fail closed for revisions below the floor while allowing a
                # clean inclusive baseline at or above it.
                if type(row_rev) is not int:
                    return None
                marker_floor, inclusive = _privacy_marker_floor_revision(
                    payload, row_rev
                )
                floor_revision = max(floor_revision, marker_floor)
                if row_rev < floor_revision:
                    return None
                if not inclusive or not str(payload.get("content") or "").strip():
                    continue
            if refs:
                if not scope:
                    continue
                heads = (
                    await session.execute(
                        select(SourceHead.source_id, SourceHead.revision).where(
                            SourceHead.scope == scope,
                            SourceHead.allowed.is_(True),
                            SourceHead.conflicted.is_(False),
                            SourceHead.source_id.in_(
                                sorted({ref["message_id"] for ref in refs})
                            ),
                        )
                    )
                ).all()
                states = dict(heads)
                if any(
                    states.get(ref["message_id"]) != str(ref["revision"])
                    for ref in refs
                ):
                    continue
            return row
        return None

    async def _consumed_dependencies(
        self, session, event, prepared, identity, previous, *, kind="memory"
    ):
        """Capture actual native lineage without granting model-selected authorities.

        Args:
            session: The existing memory write transaction.
            event: Actual original generation/tool consumer.
            prepared: Immutable same-generation source preparation.
            identity: Memory being created or explicitly corrected.
            previous: Its current revision, if one exists.

        Returns:
            Additional native citations and private interpretation dependencies.

        Raises:
            ValueError: Consumed lineage belongs to another domain or is unavailable.
        """
        authority = self.authority
        sources = authority.sources
        domain, scope = authority.domain(event), sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        if previous is not None:
            previous = await self._latest_valid_prior_revision(
                session, domain, kind, identity, previous.revision + 1, scope
            )
        # Ambient prompt injection is not evidence that this update consumed
        # every memory. Keep only lineage inherited from the corrected revision;
        # current model-selected evidence is added separately.
        native = set()
        prior_derivation = (
            json.loads(previous.payload).get("_derivation", {})
            if previous is not None
            else {}
        )
        external = [
            SourceReference(**ref)
            for ref in prior_derivation.get("external", [])
            if isinstance(ref, dict)
        ]
        binding = event.get_extra("_companion_history_binding")
        if isinstance(binding, HistorySourceBinding):
            if binding.scope != scope or binding.persona_id != persona:
                raise ValueError("Memory history belongs to another consumer")
            native.update(binding.source_refs)
            # Keep native conversation lineage: a redaction must still revoke
            # derived memories. Do NOT copy binding.external_refs, since those
            # describe the whole ambient injection set rather than evidence
            # consumed by this additive update. Inherited external lineage and
            # explicit proposal evidence are recorded independently.
        memory, other = [], []
        for ref in dict.fromkeys(external):
            if (
                not isinstance(ref, SourceReference)
                or ref.scope != scope
                or ref.persona_id != persona
            ):
                raise ValueError("Consumed memory source belongs to another domain")
            if ref.namespace == "platform":
                native.add((ref.source_id, ref.revision))
                continue
            source = await sources._read_external_in_session(
                session, event, ref.namespace, ref.source_id
            )
            if (
                source.get("state") != "available"
                or source.get("revision") != ref.revision
            ):
                raise ValueError("Consumed interpretation is no longer available")
            payload = source["payload"]
            if ref.namespace != "companion_memory":
                other.append(ref.model_dump())
                continue
            # Aggregate pointers are decomposed only after their real policy has
            # authorized every member. Removing the corrected member must retain
            # the rest of the aggregate, including its existing derivations.
            kind = payload.get("memory_kind", "memory")
            if kind in ACTOR_SCOPED_KINDS:
                # Its actor and exact origin window are checked by the source
                # policy, not by the local memory head table.
                other.append(ref.model_dump())
                continue
            if payload.get("memory_domain") != domain or kind not in {
                "memory",
                "core_memory",
                "companion_dossier",
                "retained_relationship",
                "retained_identity",
                "retained_timeline",
            }:
                raise ValueError("Consumed memory interpretation has another domain")
            for item in payload["memory_refs"]:
                if (
                    kind in {"memory", "companion_dossier"}
                    and item["memory_id"] == identity
                ):
                    if previous is None or item["revision"] != previous.revision:
                        raise ValueError(
                            "Self-correction has no current prior revision"
                        )
                    inherited = json.loads(previous.payload).get("_derivation", {})
                    memory.extend(inherited.get("memory", []))
                    other.extend(inherited.get("external", []))
                    native.update(
                        (ref["message_id"], ref["revision"])
                        for ref in inherited.get("native", [])
                    )
                    native.update(
                        (ref["message_id"], ref["revision"])
                        for ref in json.loads(previous.source_refs)
                    )
                else:
                    memory.append(
                        {
                            "kind": kind,
                            "id": item["memory_id"],
                            "revision": item["revision"],
                        }
                    )
        citations = tuple(sorted(native))
        if citations:
            states = await sources.read_many_in_session(
                session, event, citations, states_only=True
            )
            if any(
                states.get(key, {}).get("state") != "available" for key in citations
            ):
                raise ValueError("Consumed native source is no longer available")
        dependencies = {
            "memory": sorted(
                {
                    (ref["kind"], ref["id"], ref["revision"]): ref for ref in memory
                }.values(),
                key=lambda ref: (ref["kind"], ref["id"], ref["revision"]),
            ),
            "external": sorted(
                {
                    (ref["namespace"], ref["source_id"], ref["revision"]): ref
                    for ref in other
                }.values(),
                key=lambda ref: (ref["namespace"], ref["source_id"], ref["revision"]),
            ),
        }
        if authority.domain(
            event
        ) != domain or not await authority._interpretation_dependencies_available(
            session, event, {"_derivation": dependencies} if memory or other else {}
        ):
            raise ValueError("Consumed memory dependencies changed before commit")
        authority.history._injected_refs(event, prepared)
        dependencies.setdefault("native", [])
        return [
            {"message_id": identifier, "revision": revision}
            for identifier, revision in citations
        ], dependencies

    async def remember(
        self, event, prepared, proposals, *, automatic=False, reviewed=()
    ):
        """Atomically validate and commit same-generation memory interpretations.

        Args:
            event: Same host event and persona that prepared the input evidence.
            prepared: Trusted immutable preparation, never fields decoded from a model.
            proposals: Optional private memory commands from the existing main response.
            automatic: Respect original capture settings for voluntary same-response
                learning; explicit manual tools remain independent.
            reviewed: Exact older sources acknowledged by a complete automatic review.

        Returns:
            Memory commit or duplicate receipts with the committed review marker count.

        Raises:
            ValueError: A command, source or compare-and-swap revision is invalid.
        """
        domain = self.authority.domain(event)
        if type(automatic) is not bool:
            raise ValueError("Invalid memory capture mode")
        if reviewed and (
            not automatic or any(item not in prepared.sources for item in reviewed)
        ):
            raise ValueError("Memory review needs exact prepared sources")
        if not capability_enabled(
            getattr(self.authority.context, "companion_configuration", {}), "memory"
        ):
            return MemoryCommitReceipts([], 0)
        outcomes = []
        withheld_proposals = 0
        reviewed_count = 0
        async with self.authority._feedback_transaction(event, prepared, proposals) as (
            session,
            evidence,
        ):
            configuration, minimum = {}, 2
            if automatic:
                configuration = getattr(
                    self.authority.context, "companion_configuration", {}
                )
                if not isinstance(configuration, Mapping) or not isinstance(
                    configuration.get("memory", {}), Mapping
                ):
                    raise ValueError("Original memory configuration is unavailable")
                configuration = configuration.get("memory", {})
                if not configured_flag(
                    configuration, "memory_capture", "enabled"
                ) or not await memory_scope_enabled(
                    session, event, configuration, "capture"
                ):
                    return MemoryCommitReceipts([], 0)
                minimum = automatic_capture_minimum(configuration)
            for proposed in proposals:
                if not isinstance(proposed, dict) or set(proposed) - {
                    "key",
                    "operation",
                    "content",
                    "source_ids",
                    "subject_id",
                    "memory_type",
                    "type",
                    "confidence",
                    "sensitivity",
                    "memory_id",
                    "expected_revision",
                    "jargon",
                    "expression",
                    "tags",
                    "participants",
                    "topics",
                    "key_facts",
                    "associations",
                    "occurred_at",
                    "observed_at",
                    "explanation_effective_at",
                    "time_range",
                    "continuity_status",
                    "continuity_key",
                    "target_group",
                    "author_id",
                    "reality_level",
                    "revision_kind",
                    "former_claim",
                }:
                    raise ValueError("Unknown memory feedback fields")
                key = proposed.get("key")
                if "operation" in proposed:
                    operation = proposed.get("operation")
                    if operation == "add":
                        operation = "remember"
                elif not proposed.get("memory_id"):
                    operation = "remember"
                else:
                    operation = None
                identifiers = proposed.get("source_ids")
                if (
                    not isinstance(key, str)
                    or not key.strip()
                    or len(key) > 128
                    or operation not in {"remember", "revise", "retract"}
                    or not isinstance(identifiers, list)
                    or not identifiers
                    or any(
                        not isinstance(item, str) or item not in evidence
                        for item in identifiers
                    )
                ):
                    raise ValueError("Invalid memory identity or unprepared source")
                refs, actors, originals = [], {event.get_self_id()}, []
                capture_allowed = True
                for identifier in dict.fromkeys(identifiers):
                    expected = evidence[identifier]
                    source = await self.authority.sources.read_in_session(
                        session, event, identifier, revision=expected.revision
                    )
                    if source.get("state") != "available":
                        raise ValueError(
                            "Prepared memory source is no longer available"
                        )
                    actors.add(source["sender_id"])
                    actors.update(source["mentions"])
                    actors.update(expected.action_targets)
                    originals.append(source["text"])
                    if automatic and capture_allowed:
                        capture_allowed = automatic_capture_source_allowed(
                            event, source, configuration, minimum
                        )
                    refs.append(
                        {"message_id": identifier, "revision": expected.revision}
                    )
                if "subject_id" in proposed:
                    subject = proposed.get("subject_id")
                else:
                    speaker = event.get_sender_id() if operation == "remember" else None
                    if (
                        prepared.execution is None
                        and isinstance(speaker, str)
                        and speaker
                        and speaker in actors
                        and any(src.sender_id == speaker for src in prepared.sources)
                    ):
                        subject = speaker
                    else:
                        subject = evidence[identifiers[-1]].sender_id
                content = proposed.get("content", "")
                has_memory_type = "memory_type" in proposed
                has_type = "type" in proposed
                if has_memory_type and has_type:
                    kind = normalize_memory_type(proposed["memory_type"])
                    alias_kind = normalize_memory_type(proposed["type"])
                    if kind is None or alias_kind is None or kind != alias_kind:
                        kind = None
                elif has_memory_type:
                    kind = normalize_memory_type(proposed["memory_type"])
                elif has_type:
                    kind = normalize_memory_type(proposed["type"])
                else:
                    kind = "observation"
                confidence = proposed.get("confidence")
                sensitivity = proposed.get("sensitivity", "internal")
                if automatic and (
                    not capture_allowed
                    or (
                        kind in {"preference", "person"}
                        and not configured_flag(
                            configuration, "memory_capture", "extract_stable_facts"
                        )
                    )
                ):
                    withheld_proposals += 1
                    continue
                if (
                    not isinstance(subject, str)
                    or subject not in actors
                    or not isinstance(content, str)
                    or (operation != "retract" and not content.strip())
                    or kind
                    not in {
                        "observation",
                        "preference",
                        "event",
                        "jargon",
                        "person",
                        "expression",
                        "behavior",
                        *FOLLOWUP_TYPES,
                    }
                    or sensitivity not in {"internal", "private", "restricted"}
                    or (
                        confidence is not None
                        and (
                            type(confidence) not in {int, float}
                            or not math.isfinite(confidence)
                            or not 0 <= confidence <= 1
                        )
                    )
                ):
                    raise ValueError("Invalid memory interpretation or subject")
                if automatic and kind == "preference" and operation != "retract":
                    resolution = event.get_extra("_companion_reference_resolution")
                    if not preference_has_direct_support(
                        content,
                        subject,
                        [
                            (evidence[ref["message_id"]].sender_id, original)
                            for ref, original in zip(refs, originals, strict=True)
                        ],
                        ambiguous=(
                            prepared.current_id in identifiers
                            and isinstance(resolution, Mapping)
                            and resolution.get("ambiguous") is True
                        ),
                    ):
                        # A reviewed quotation is still reviewed. Avoid submitting
                        # the same source repeatedly until a model guesses a label.
                        withheld_proposals += 1
                        continue
                continuity_key = proposed.get("continuity_key")
                if "continuity_key" in proposed and continuity_key is not None:
                    if (
                        kind not in FOLLOWUP_TYPES
                        or not isinstance(continuity_key, str)
                        or not continuity_key.strip()
                        or len(continuity_key) > 128
                    ):
                        raise ValueError("Invalid memory continuity key")
                if kind in LOCAL_CONTINUITY_TYPES:
                    is_confirmed_self_behavior = (
                        kind == "behavior"
                        and subject == event.get_self_id()
                        and all(
                            evidence[sid].sender_id == subject
                            and evidence[sid].source_kind == "protocol_accepted"
                            for sid in identifiers
                        )
                    )
                    if (
                        prepared.execution is not None
                        or sensitivity == "restricted"
                        or (
                            not is_confirmed_self_behavior
                            and (
                                subject != evidence[prepared.current_id].sender_id
                                or evidence[prepared.current_id].source_kind
                                != "platform_message"
                            )
                        )
                    ):
                        withheld_proposals += 1
                        continue
                if kind in FOLLOWUP_TYPES:
                    # Only the current speaker's actual burst can establish an
                    # agreement. Nearby messages and quoted history are also
                    # prepared evidence, but cannot create a new promise.
                    cited = evidence[identifiers[0]]
                    if (
                        len(identifiers) != 1
                        or subject != event.get_sender_id()
                        or cited.sender_id != subject
                        or cited.source_kind != "platform_message"
                        or (
                            identifiers[0] != prepared.current_id
                            and (identifiers[0], cited.revision)
                            not in (event.get_extra("_companion_batch_refs") or ())
                        )
                        or len(content) > 280
                    ):
                        withheld_proposals += 1
                        logger.debug(
                            "Companion followup withheld (reason=source_or_length, kind=%s)",
                            kind,
                        )
                        continue
                    raw_status = proposed.get("continuity_status")
                    if "continuity_status" not in proposed or raw_status is None:
                        status = "open"
                    else:
                        status = raw_status
                    target_group = proposed.get("target_group")
                    if status not in ("open", "resolved"):
                        withheld_proposals += 1
                        continue
                    if target_group is not None:
                        if (
                            content.strip() not in originals[0]
                            or _is_quoted_or_reported_speech(originals[0], content)
                        ):
                            withheld_proposals += 1
                            logger.debug(
                                "Companion followup withheld (reason=cross_group_verbatim, kind=%s)",
                                kind,
                            )
                            continue
                    else:
                        supported, reason = _followup_has_direct_support(
                            originals[0],
                            content,
                            status=status,
                            evidence_quote=proposed.get("evidence_quote"),
                        )
                        if not supported:
                            withheld_proposals += 1
                            logger.debug(
                                "Companion followup withheld (reason=%s, kind=%s)",
                                reason,
                                kind,
                            )
                            continue
                    if target_group == "all":
                        if not (
                            originals[0].strip().startswith(content.strip())
                            and ALL_GROUP_INSTRUCTION.match(content.strip())
                        ):
                            withheld_proposals += 1
                            continue
                    elif target_group is not None and (
                        not isinstance(target_group, str)
                        or not re.fullmatch(r"[1-9][0-9]*", target_group)
                        or not re.search(
                            rf"群(?:聊|号)?\s*[:：]?\s*{target_group}(?![0-9])",
                            originals[0],
                        )
                    ):
                        withheld_proposals += 1
                        continue
                if not event.get_group_id():
                    sensitivity = (
                        "restricted" if sensitivity == "restricted" else "private"
                    )
                payload = {
                    "content": content,
                    "subject_id": subject,
                    "memory_type": kind,
                    "confidence": confidence,
                    "sensitivity": sensitivity,
                    "interpretation": "model_memory",
                    "_origin_key": key.strip().casefold(),
                    "graph_indexed": configured_flag(
                        getattr(
                            self.authority.context, "companion_configuration", {}
                        ).get("memory", {}),
                        "knowledge_graph",
                        "enabled",
                    ),
                }
                if kind == "behavior":
                    payload["_behavior_key"] = key.strip().casefold()
                if kind in FOLLOWUP_TYPES:
                    resolved_continuity_key = (
                        continuity_key.strip().casefold()
                        if isinstance(continuity_key, str) and continuity_key.strip()
                        else key.strip().casefold()
                    )
                    payload["_continuity_key"] = resolved_continuity_key
                    payload["continuity_status"] = status
                    if target_group is not None:
                        payload["_continuity_group"] = target_group
                if "tags" in proposed:
                    tags = proposed["tags"]
                    if not isinstance(tags, list) or any(
                        not isinstance(tag, str) or not tag.strip() for tag in tags
                    ):
                        raise ValueError("Invalid memory interpretation tags")
                    if tags:
                        payload["tags"] = list(dict.fromkeys(tags))
                for field in ("participants", "topics", "key_facts"):
                    if field not in proposed:
                        continue
                    values = proposed[field]
                    if not isinstance(values, list) or any(
                        not isinstance(value, str)
                        or not value.strip()
                        or field == "participants"
                        and value not in actors
                        for value in values
                    ):
                        raise ValueError(f"Invalid memory {field}")
                    payload[field] = list(
                        dict.fromkeys(value.strip() for value in values)
                    )
                if "associations" in proposed:
                    associations = proposed["associations"]
                    if not isinstance(associations, list):
                        raise ValueError("Invalid memory associations")
                    linked, seen = [], set()
                    for item in associations:
                        if (
                            not isinstance(item, dict)
                            or set(item) != {"cue", "tag", "content", "layer"}
                            or any(
                                not isinstance(value, str) or not value.strip()
                                for value in item.values()
                            )
                            or item["layer"].strip().casefold()
                            not in {"episodic", "semantic", "abstraction"}
                        ):
                            raise ValueError("Invalid memory association")
                        entry = {key: value.strip() for key, value in item.items()}
                        entry["layer"] = entry["layer"].casefold()
                        signature = tuple(
                            entry[key].casefold()
                            for key in ("cue", "tag", "content", "layer")
                        )
                        if signature not in seen:
                            linked.append(entry)
                            seen.add(signature)
                    payload["associations"] = linked
                if "author_id" in proposed and proposed["author_id"] is not None:
                    author_val = proposed["author_id"]
                    if not isinstance(author_val, str) or author_val not in actors:
                        raise ValueError("Invalid interpreted memory author")
                    payload["author_id"] = author_val
                if "reality_level" in proposed and proposed["reality_level"] is not None:
                    rl_val = proposed["reality_level"]
                    if (
                        not isinstance(rl_val, str)
                        or rl_val.strip().casefold()
                        not in {
                            "confirmed",
                            "dream",
                            "plan",
                            "joke",
                            "quote",
                            "speculation",
                            "hypothesis",
                            "inferred",
                            "unverified",
                            "fiction",
                            "imagined",
                        }
                    ):
                        raise ValueError("Invalid interpreted memory reality_level")
                    payload["reality_level"] = rl_val.strip().casefold()
                rev_kind = proposed.get("revision_kind")
                if "revision_kind" in proposed and rev_kind is not None:
                    if (
                        operation == "remember"
                        or not isinstance(rev_kind, str)
                        or rev_kind.strip().casefold()
                        not in {"revision", "correction", "retraction"}
                    ):
                        raise ValueError("Invalid interpreted memory revision_kind")
                    rev_kind = rev_kind.strip().casefold()
                    payload["revision_kind"] = rev_kind
                else:
                    rev_kind = None
                if "former_claim" in proposed and proposed["former_claim"] is not None:
                    fc_val = proposed["former_claim"]
                    if (
                        rev_kind != "revision"
                        or not isinstance(fc_val, str)
                        or not fc_val.strip()
                        or len(fc_val) > 280
                    ):
                        raise ValueError("Invalid interpreted memory former_claim")
                    payload["former_claim"] = fc_val.strip()
                if "occurred_at" in proposed:
                    value = proposed["occurred_at"]
                    if not isinstance(value, str) or len(value) > 80:
                        raise ValueError("Invalid interpreted memory occurrence")
                    payload["occurred_at"] = value.strip()
                for epistemic_field in ("observed_at", "explanation_effective_at"):
                    if epistemic_field not in proposed or proposed[epistemic_field] is None:
                        continue
                    value = proposed[epistemic_field]
                    if isinstance(value, str):
                        if len(value) > 80 or not value.strip() or timestamp(value) is None:
                            raise ValueError(f"Invalid interpreted memory {epistemic_field}")
                        payload[epistemic_field] = value.strip()
                    elif type(value) in {int, float} and math.isfinite(value):
                        payload[epistemic_field] = float(value)
                    else:
                        raise ValueError(f"Invalid interpreted memory {epistemic_field}")
                if "time_range" in proposed:
                    interval = proposed["time_range"]
                    if (
                        not isinstance(interval, dict)
                        or set(interval) - {"start_at", "end_at", "timezone"}
                        or any(
                            not isinstance(value, str) or len(value) > 80
                            for value in interval.values()
                        )
                    ):
                        raise ValueError("Invalid interpreted memory time range")
                    payload["time_range"] = {
                        key: value.strip() for key, value in interval.items()
                    }
                for name, keys in (
                    ("jargon", {"term", "meaning"}),
                    ("expression", {"situation", "style"}),
                ):
                    if name not in proposed:
                        continue
                    structured = proposed[name]
                    if (
                        kind != name
                        or not isinstance(structured, dict)
                        or set(structured) != keys
                        or any(
                            not isinstance(value, str) or not value.strip()
                            for value in structured.values()
                        )
                    ):
                        raise ValueError("Invalid contextual memory interpretation")
                    if name == "jargon" and not any(
                        structured["term"].casefold() in value.casefold()
                        for value in originals
                    ):
                        raise ValueError(
                            "Jargon term was not observed in its actual source"
                        )
                    payload[name] = structured
                anchor = (
                    sorted((ref["message_id"], ref["revision"]) for ref in refs)
                    if automatic and prepared.current_id not in identifiers
                    else prepared.current_id
                )
                if kind in FOLLOWUP_TYPES:
                    # Use the same identity if consolidation later reads this
                    # message as a standalone turn.
                    anchor = identifiers[0]
                identity = hashlib.sha256(
                    json.dumps([domain, anchor, key]).encode()
                ).hexdigest()
                if operation != "remember":
                    identity = proposed.get("memory_id")
                    if not isinstance(identity, str) or not identity:
                        raise ValueError("A correction requires an actual memory ID")
                head = await session.get(CompanionHead, (domain, "memory", identity))
                previous = (
                    await session.get(
                        CompanionRevision, (domain, "memory", identity, head.revision)
                    )
                    if head is not None
                    else None
                )
                if head is not None and previous is None and head.allowed:
                    previous = await self._latest_valid_prior_revision(
                        session, domain, "memory", identity, head.revision + 1,
                        self.authority.sources._scope(event),
                    )
                if operation == "revise" and head is not None:
                    next_rev = head.revision + 1
                    if (
                        rev_kind == "revision"
                        and "former_claim" not in payload
                        and previous is not None
                    ):
                        try:
                            prev_text = str(
                                json.loads(previous.payload).get("content") or ""
                            ).strip()
                        except (TypeError, ValueError):
                            prev_text = ""
                        if prev_text and prev_text != content.strip():
                            payload["former_claim"] = prev_text[:280]
                    elif rev_kind == "correction":
                        payload.pop("former_claim", None)
                        payload["_privacy"] = {
                            "action": "redact",
                            "min_valid_revision": next_rev,
                        }
                literal_observation = (
                    automatic
                    and operation == "remember"
                    and kind == "observation"
                    and len(refs) == 1
                    and subject == evidence[identifiers[0]].sender_id
                    and evidence[identifiers[0]].source_kind == "platform_message"
                    and content.strip() == originals[0].strip()
                    and set(proposed)
                    <= {
                        "key",
                        "operation",
                        "content",
                        "source_ids",
                        "subject_id",
                        "memory_type",
                        "type",
                        "sensitivity",
                    }
                )
                if (
                    operation != "retract"
                    and kind not in LOCAL_CONTINUITY_TYPES
                    and not literal_observation
                ):
                    native, dependencies = await self._consumed_dependencies(
                        session,
                        event,
                        prepared,
                        identity,
                        previous,
                    )
                    explicit = {(ref["message_id"], ref["revision"]) for ref in refs}
                    inherited_native = [
                        ref
                        for ref in native
                        if (ref["message_id"], ref["revision"]) not in explicit
                    ]
                    if inherited_native:
                        dependencies["native"] = inherited_native
                    if any(dependencies.values()):
                        payload["_derivation"] = dependencies
                encoded = json.dumps(
                    payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
                encoded_refs = json.dumps(
                    refs, ensure_ascii=False, separators=(",", ":")
                )
                if operation == "remember" and head is not None:
                    prior_payload = json.loads(previous.payload)
                    candidate_payload = dict(payload)
                    # Index admission is derived state. Replaying the same
                    # interpretation after its index switch changes is still
                    # idempotent and must not rewrite the original admission.
                    prior_payload.pop("graph_indexed", None)
                    candidate_payload.pop("graph_indexed", None)
                    if "_origin_key" not in prior_payload:
                        candidate_payload.pop("_origin_key", None)
                    if (
                        head.revision != 1
                        or prior_payload != candidate_payload
                        or previous.source_refs != encoded_refs
                    ):
                        raise ValueError("Memory identity has conflicting feedback")
                    outcomes.append(
                        {"state": "duplicate", "memory_id": identity, "revision": 1}
                    )
                    continue
                if operation != "remember" and (
                    head is None
                    or not head.allowed
                    or type(proposed.get("expected_revision")) is not int
                    or proposed["expected_revision"] != head.revision
                ):
                    raise ValueError("Memory correction revision is stale")
                revision = head.revision + 1 if head is not None else 1
                if head is None:
                    head = CompanionHead(
                        domain=domain,
                        kind="memory",
                        entry_id=identity,
                        revision=revision,
                    )
                head.revision, head.allowed = revision, operation != "retract"
                session.add(head)
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id=identity,
                        revision=revision,
                        payload=encoded,
                        source_refs=encoded_refs,
                        created_at=time.time(),
                    )
                )
                await session.flush()
                global _prior_revision_generation
                _prior_revision_generation += 1
                self._prior_revision_cache.clear()
                outcomes.append(
                    {"state": "committed", "memory_id": identity, "revision": revision}
                )
            if (
                reviewed
                and len(outcomes) + withheld_proposals == len(proposals)
                and configured_flag(
                    configuration, "memory_capture", "capture_user_messages"
                )
                and await memory_scope_enabled(session, event, configuration, "recall")
            ):
                exact = tuple(
                    dict.fromkeys((item.message_id, item.revision) for item in reviewed)
                )
                states = await self.authority.sources.read_many_in_session(
                    session, event, exact, states_only=True
                )
                if any(
                    source.get("state") != "available" for source in states.values()
                ):
                    raise ValueError("Reviewed memory source changed before commit")
                for source_id, source_revision in exact:
                    marker = f"{source_id}:{source_revision}"
                    if (
                        await session.get(
                            CompanionHead, (domain, "memory_reviewed", marker)
                        )
                        is None
                    ):
                        session.add(
                            CompanionHead(
                                domain=domain,
                                kind="memory_reviewed",
                                entry_id=marker,
                                revision=1,
                            )
                        )
                        session.add(
                            CompanionRevision(
                                domain=domain,
                                kind="memory_reviewed",
                                entry_id=marker,
                                revision=1,
                                payload="{}",
                                source_refs=json.dumps(
                                    [
                                        {
                                            "message_id": source_id,
                                            "revision": source_revision,
                                        }
                                    ]
                                ),
                                created_at=time.time(),
                            )
                        )
                        reviewed_count += 1
        return MemoryCommitReceipts(outcomes, reviewed_count)

    async def _nextgen_activation_boost(self, event, memory_id, *, now_ts):
        """Add a bounded retrieval cue without changing stored memory truth.

        The cue is observation-only: no scores or revisions are persisted. Soul
        failures deliberately return the exact zero-boost baseline used when the
        optional integration is unavailable.
        """
        try:
            soul = self.authority.context.companion_soul
            if soul is None:
                return 0.0
            turn_ctx = get_companion_turn_context(event, self.authority.context)
            persona_id = (
                turn_ctx.persona_id
                if turn_ctx is not None
                else resolve_soul_persona_id(self.authority.context, event=event)
            )
            act_fn = getattr(soul, "activation_boost", None)
            is_real_soul_method = (
                getattr(act_fn, "__func__", None) is SoulService.activation_boost
            )
            if turn_ctx is not None and is_real_soul_method:
                await turn_ctx.wait_mood_state()
                if not turn_ctx.has_mood_state:
                    mood_val = await soul.store.get_mood_state(persona_id)
                    turn_ctx.set_mood_state(mood_val if isinstance(mood_val, dict) else None)
                value = await soul.activation_boost(
                    persona_id=persona_id,
                    now_ts=now_ts,
                    mood_state=turn_ctx.mood_state,
                )
            else:
                value = await soul.activation_boost(
                    persona_id=persona_id,
                    now_ts=now_ts,
                )
            if type(value) in (int, float) and math.isfinite(value):
                return max(0.0, min(float(value), 0.25))
            return 0.0
        except (AttributeError, TypeError):
            raise  # A broken seam must not be disguised as an unavailable cue.
        except Exception:  # noqa: BLE001
            return 0.0

    async def _corroborate_legacy_self_personas(
        self,
        session,
        scope: str,
        umo: str,
        target_keys: dict[tuple[str, str], str],
    ) -> dict[tuple[str, str], set[str]]:
        """Read-only event-time corroboration from ConversationV2 source bindings (Bucket B)."""
        if not target_keys or not umo:
            return {}
        try:
            meta_rows = (
                await session.execute(
                    select(
                        ConversationV2.conversation_id,
                        ConversationV2.updated_at,
                        ConversationV2.persona_id,
                    ).where(
                        ConversationV2.user_id == umo,
                        ConversationV2.content.is_not(None),
                    )
                )
            ).all()
        except Exception as exc:
            if isinstance(exc, SQLAlchemyError) or session_transaction_invalid(session):
                raise
            return {}
        if not meta_rows:
            return {}
        missing_cids: list[str] = []
        meta_by_cid: dict[str, tuple[object, str]] = {}
        # Eviction must not remove conflicting evidence from the current read.
        current = {}
        for cid, updated_at, conv_persona in meta_rows:
            cid_str = str(cid or "")
            conv_p = str(conv_persona).strip() if isinstance(conv_persona, str) else ""
            meta_by_cid[cid_str] = (updated_at, conv_p)
            cached = self._legacy_corroboration_cache.get((umo, cid_str))
            if cached is None or cached[0] != updated_at or cached[1] != conv_p:
                missing_cids.append(cid_str)
            else:
                current[cid_str] = cached[2]
        if missing_cids:
            try:
                content_rows = (
                    await session.execute(
                        select(
                            ConversationV2.conversation_id,
                            ConversationV2.content,
                        ).where(
                            ConversationV2.user_id == umo,
                            ConversationV2.conversation_id.in_(missing_cids),
                            ConversationV2.content.is_not(None),
                        )
                    )
                ).all()
            except Exception as exc:
                if isinstance(exc, SQLAlchemyError) or session_transaction_invalid(
                    session
                ):
                    raise
                return {}
            for cid, raw in content_rows:
                cid_str = str(cid or "")
                updated_at, conv_p = meta_by_cid.get(cid_str, (None, ""))
                try:
                    parsed = json.loads(raw) if isinstance(raw, str) else raw
                    index = (
                        _legacy_reply_index(parsed)
                        if isinstance(parsed, list)
                        else ([], {})
                    )
                except (ValueError, TypeError, AttributeError):
                    index = ([], {})
                current[cid_str] = index
                self._legacy_corroboration_cache.pop((umo, cid_str), None)
                if len(self._legacy_corroboration_cache) >= 16:
                    self._legacy_corroboration_cache.pop(
                        next(iter(self._legacy_corroboration_cache))
                    )
                self._legacy_corroboration_cache[(umo, cid_str)] = (
                    updated_at,
                    conv_p,
                    index,
                )
        found: dict[tuple[str, str], set[str]] = {}
        for cid_str, (replies, by_ref) in current.items():
            _, conv_p = meta_by_cid[cid_str]
            for (sid, rev), source_text in target_keys.items():
                spans = by_ref.get((sid, rev))
                if not spans:
                    continue
                src_norm = source_text.strip() if isinstance(source_text, str) else ""
                people = found.setdefault((sid, rev), set())
                for start, stop in spans:
                    for pos in range(start, stop):
                        b_scope, persona, text_norm = replies[pos]
                        if (
                            src_norm
                            and text_norm == src_norm
                            and persona
                            and b_scope == scope
                            and (not conv_p or conv_p == persona)
                        ):
                            people.add(persona)
                        else:
                            people.update(("<conflict>", "<invalid>"))
        return found

    async def _self_utterance_records(
        self,
        session,
        event,
        *,
        entry_id=None,
        local_entry_ids=None,
        terms=(),
        query: str = "",
        char_terms=(),
        for_injection=False,
        as_of=None,
        limit: int = 64,
    ):
        """Read confirmed protocol_accepted self-utterances in this window only.

        Never creates a parallel store, never invokes an LLM, never reads
        unconfirmed drafts/segments, never crosses window/account/persona
        boundaries, rejects uncorroborated NULL/empty persona rows (Bucket C),
        links authorized origin_source prompt cues without misattributing them,
        and stops returning any utterance once recalled or when its origin
        source is revoked.
        """
        scope = self.authority.sources._scope(event)
        self_id = str(event.get_self_id() or "")
        if not scope or not self_id:
            return []
        self_recall_mode = _is_self_recall_query(query)
        if (
            for_injection
            and not self_recall_mode
            and re.search(
                r"我(?!们)(?:自己)?(?:上次|之前|刚才|那天|当时|后来)?(?:选|挑|说|提|喜欢|决定)",
                query,
            )
        ):
            return []
        topic = set()
        if (
            for_injection
            and entry_id is None
            and local_entry_ids is None
            and not terms
            and not self_recall_mode
        ):
            return []
        target_ids = None
        if entry_id is not None:
            if not isinstance(entry_id, str) or not entry_id.startswith("self_utt:"):
                return []
            target_ids = {entry_id[len("self_utt:") :]}
        elif local_entry_ids is not None:
            target_ids = {
                item[len("self_utt:") :]
                for item in local_entry_ids
                if isinstance(item, str) and item.startswith("self_utt:")
            }
            if not target_ids:
                return []
        domain = self.authority.domain(event)
        persona = event.get_extra("_trace_persona_id")
        match_tokens = []
        if target_ids is None and (terms or self_recall_mode):
            sql_terms = sorted(
                {
                    t.strip().casefold()
                    for t in (terms or ())
                    if isinstance(t, str) and len(t.strip()) >= 2
                }
            )[:16]
            self_chars = sorted(
                {
                    ch
                    for ch in (
                        set(char_terms or ())
                        | (
                            set(query) & _SELF_RECALL_ACTION_CHARS
                            if self_recall_mode
                            else set()
                        )
                    )
                    if isinstance(ch, str) and len(ch) == 1
                }
            )[:12]
            match_tokens = sql_terms + (self_chars if self_recall_mode else [])
        topic = set()
        if match_tokens and self_recall_mode:
            topic = set(char_terms) - set("选挑聊喜欢提讲决定记打算时谈续接们最后种款")
            topic.update(set(query) & (_SELF_RECALL_ACTION_CHARS - set("选聊")))
        if match_tokens:
            fragments = sorted(topic)[:16]
            params = {
                "utterance_scope": scope,
                "utterance_actor": self_id,
                "cap": limit,
                "half": max(1, limit // 2),
            }
            params.update({f"cue_{i}": tok for i, tok in enumerate(match_tokens)})
            params.update({f"fragment_{i}": frag for i, frag in enumerate(fragments)})
            stmt = _utterance_query(len(match_tokens), len(fragments))
        else:
            stmt = _utterance_statement()
            if target_ids is not None:
                sorted_targets = sorted(target_ids)
                if len(sorted_targets) <= 400:
                    raw_rows = list(
                        dict.fromkeys(
                            (
                                await session.execute(
                                    stmt.where(SourceHead.source_id.in_(sorted_targets))
                                    .order_by(literal_column("source_heads.rowid").desc())
                                    .limit(limit),
                                    {"utterance_scope": scope, "utterance_actor": self_id},
                                )
                            ).all()
                        )
                    )[:limit]
                else:
                    collected = []
                    for start in range(0, len(sorted_targets), 400):
                        batch = sorted_targets[start : start + 400]
                        collected.extend(
                            (
                                await session.execute(
                                    stmt.where(SourceHead.source_id.in_(batch)).order_by(
                                        literal_column("source_heads.rowid").desc()
                                    ),
                                    {"utterance_scope": scope, "utterance_actor": self_id},
                                )
                            ).all()
                        )
                    collected = list(dict.fromkeys(collected))
                    collected.sort(key=lambda r: r[2], reverse=True)
                    raw_rows = collected[:limit]
                stmt = None
            else:
                stmt = stmt.order_by(literal_column("source_heads.rowid").desc()).limit(
                    limit
                )
                params = {"utterance_scope": scope, "utterance_actor": self_id}
        if stmt is not None:
            raw_rows = list(dict.fromkeys((await session.execute(stmt, params)).all()))[
                :limit
            ]
        if not raw_rows:
            return []
        superseded_sids: set[str] = set()
        if as_of is None and entry_id is None:
            cand_sids = {str(row[0]) for row in raw_rows}
            sup_cache = (
                self.authority.sources.source_validation_rows(
                    session, "self_utterance_superseded"
                )
                if getattr(self.authority.sources, "source_validation_rows", None)
                else None
            )
            sup_key = (domain, frozenset(cand_sids))
            if sup_cache is not None and sup_key in sup_cache:
                superseded_sids = sup_cache[sup_key]
            else:
                # Only prefilter with SQLite instr() when every candidate ID is plain
                # ASCII without JSON escape characters, guaranteeing zero false negatives.
                all_safe_ascii = all(
                    sid.isascii() and '"' not in sid and "\\" not in sid
                    for sid in cand_sids
                )
                old_base_stmt = (
                    select(CompanionRevision.source_refs)
                    .join(
                        CompanionHead,
                        (CompanionRevision.domain == CompanionHead.domain)
                        & (CompanionRevision.kind == CompanionHead.kind)
                        & (CompanionRevision.entry_id == CompanionHead.entry_id),
                    )
                    .where(
                        CompanionRevision.domain == domain,
                        CompanionRevision.kind == "memory",
                        (CompanionRevision.revision < CompanionHead.revision)
                        | CompanionHead.allowed.is_(False),
                    )
                )
                if all_safe_ascii:
                    sorted_cands = sorted(cand_sids)
                    old_revs = []
                    for start in range(0, len(sorted_cands), 128):
                        batch = sorted_cands[start : start + 128]
                        old_revs.extend(
                            (
                                await session.execute(
                                    old_base_stmt.where(
                                        or_(
                                            *(
                                                func.instr(
                                                    CompanionRevision.source_refs, sid
                                                )
                                                > 0
                                                for sid in batch
                                            )
                                        )
                                    )
                                )
                            ).all()
                        )
                else:
                    old_revs = (await session.execute(old_base_stmt)).all()
                old_matched_sids: set[str] = set()
                for (refs_raw,) in old_revs:
                    try:
                        refs_obj = json.loads(refs_raw)
                    except Exception:
                        continue
                    if isinstance(refs_obj, list):
                        for ref in refs_obj:
                            if isinstance(ref, Mapping):
                                mid = str(ref.get("message_id") or "")
                                if mid in cand_sids:
                                    old_matched_sids.add(mid)
                if old_matched_sids:
                    cited_cache = (
                        self.authority.sources.source_validation_rows(
                            session, "current_memory_cited_sids"
                        )
                        if getattr(
                            self.authority.sources, "source_validation_rows", None
                        )
                        else None
                    )
                    if cited_cache is not None and domain in cited_cache:
                        cur_cited = cited_cache[domain]
                    else:
                        cur_base_stmt = (
                            select(CompanionRevision.source_refs)
                            .join(
                                CompanionHead,
                                (CompanionRevision.domain == CompanionHead.domain)
                                & (CompanionRevision.kind == CompanionHead.kind)
                                & (CompanionRevision.entry_id == CompanionHead.entry_id)
                                & (
                                    CompanionRevision.revision
                                    == CompanionHead.revision
                                ),
                            )
                            .where(
                                CompanionHead.domain == domain,
                                CompanionHead.kind == "memory",
                                CompanionHead.allowed.is_(True),
                            )
                        )
                        cur_cited = set()
                        if all(
                            sid.isascii() and '"' not in sid and "\\" not in sid
                            for sid in old_matched_sids
                        ):
                            sorted_old = sorted(old_matched_sids)
                            cur_rows = []
                            for start in range(0, len(sorted_old), 128):
                                batch = sorted_old[start : start + 128]
                                cur_rows.extend(
                                    (
                                        await session.execute(
                                            cur_base_stmt.where(
                                                or_(
                                                    *(
                                                        func.instr(
                                                            CompanionRevision.source_refs,
                                                            sid,
                                                        )
                                                        > 0
                                                        for sid in batch
                                                    )
                                                )
                                            )
                                        )
                                    ).all()
                                )
                        else:
                            cur_rows = (await session.execute(cur_base_stmt)).all()
                        for (refs_raw,) in cur_rows:
                            try:
                                refs_obj = json.loads(refs_raw)
                            except Exception:
                                continue
                            if isinstance(refs_obj, list):
                                for ref in refs_obj:
                                    if isinstance(ref, Mapping) and ref.get(
                                        "message_id"
                                    ):
                                        cur_cited.add(str(ref["message_id"]))
                    superseded_sids = old_matched_sids - cur_cited
                if sup_cache is not None:
                    sup_cache[sup_key] = superseded_sids
            if superseded_sids:
                raw_rows = [row for row in raw_rows if str(row[0]) not in superseded_sids]
                if not raw_rows:
                    return []
        pairs = [(row[0], row[1]) for row in raw_rows]
        authorized = await self.authority.sources.read_many_in_session(
            session, event, list(dict.fromkeys(pairs))
        )
        origin_pairs = []
        missing_persona_keys = {}
        for sid, srev in pairs:
            src = authorized.get((sid, srev), {})
            if src.get("state") != "available":
                continue
            raw_p = src.get("persona_id")
            if not (isinstance(raw_p, str) and raw_p.strip()):
                missing_persona_keys[(sid,srev)] = src.get("text")
            origin = src.get("origin_source")
            if (
                isinstance(origin, Mapping)
                and origin.get("message_id")
                and origin.get("revision")
            ):
                origin_pairs.append(
                    (str(origin["message_id"]), str(origin["revision"]))
                )
        origins_auth = (
            await self.authority.sources.read_many_in_session(
                session, event, list(dict.fromkeys(origin_pairs))
            )
            if origin_pairs
            else {}
        )
        corroborated_map = (
            await self._corroborate_legacy_self_personas(
                session,
                scope,
                str(getattr(event, "unified_msg_origin", "") or ""),
                missing_persona_keys,
            )
            if missing_persona_keys and persona
            else {}
        )
        is_private = not bool(event.get_group_id())
        out = []
        for sid, srev, _rowid in raw_rows:
            src = authorized.get((sid, srev), {})
            if (
                src.get("state") != "available"
                or src.get("source_kind") != "protocol_accepted"
                or str(src.get("sender_id") or "") != self_id
            ):
                continue
            body = src.get("text")
            if not isinstance(body, str) or len(body.strip()) < 2:
                continue
            origin_ref = None
            origin_prompt_text = ""
            origin_occ_ts = None
            origin = src.get("origin_source")
            if (
                isinstance(origin, Mapping)
                and origin.get("message_id")
                and origin.get("revision")
            ):
                origin_ref = (str(origin["message_id"]), str(origin["revision"]))
                origin_data = origins_auth.get(origin_ref, {})
                if origin_data.get("state") != "available":
                    continue
                origin_occ_ts = origin_data.get("occurred_at")
                raw_origin_txt = origin_data.get("text")
                if isinstance(raw_origin_txt, str) and raw_origin_txt.strip():
                    origin_prompt_text = raw_origin_txt.strip()
            if topic and not topic.intersection(body + origin_prompt_text):
                continue
            bucket, attr_allowed, _attr_reason = classify_self_utterance_attribution(
                src,
                target_persona=persona,
                self_id=self_id,
                corroborated_personas=corroborated_map.get((sid, srev)),
                origin_occurred_at=origin_occ_ts,
            )
            if not attr_allowed:
                continue
            occ_ts = timestamp(src.get("occurred_at"))
            time_source = "self_occurred_at" if occ_ts is not None else "missing"
            if occ_ts is None and timestamp(origin_occ_ts) is not None:
                time_source = "origin_cue_only"
            occ_iso = (
                datetime.fromtimestamp(occ_ts, UTC).isoformat()
                if occ_ts is not None and 0 < occ_ts < 253402214400
                else None
            )
            mem_id = f"self_utt:{sid}"
            refs = [{"message_id": sid, "revision": srev}]
            payload = {
                "content": body.strip(),
                "subject_id": self_id,
                "author_id": self_id,
                "memory_type": "self_utterance",
                "sensitivity": "private" if is_private else "internal",
                "visibility": "window_self",
                "interpretation": "confirmed_self_utterance",
                "reality_level": "confirmed",
                "_origin_key": mem_id,
                "_attribution_bucket": bucket,
                "timestamp_source":time_source,
                **({"_origin_prompt_text": origin_prompt_text} if origin_prompt_text else {}),
                **({"occurred_at": occ_iso} if occ_iso else {}),
            }
            head = CompanionHead(
                domain=domain,
                kind="self_utterance",
                entry_id=mem_id,
                revision=1,
                allowed=True,
            )
            record = CompanionRevision(
                domain=domain,
                kind="self_utterance",
                entry_id=mem_id,
                revision=1,
                payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                source_refs=json.dumps(refs, ensure_ascii=False, separators=(",", ":")),
                created_at=occ_ts if occ_ts is not None else 0.0,
            )
            out.append((head, record, payload, refs))
        return out

    async def _recall_records(
        self,
        session,
        event,
        *,
        entry_id=None,
        local_entry_ids=None,
        terms=(),
        query: str = "",
        char_terms=(),
        recent=False,
        include_continuity=True,
        for_injection=False,
    ):
        """Combine authorized factual records and bot-owned notes before ranking.

        Args:
            session: Original current read transaction.
            event: Actual account/window/persona selected by the host.
            entry_id: Optional exact citation for the ordinary native read tool.
            local_entry_ids: Known exact native memory and note candidates to recheck.
            terms: Local search terms for bounded cross-window candidates.
            recent: Recover recent actual evidence for automatic injection if needed.
            include_continuity: Include authorized cross-window personal memory.
                Rerank admission only verifies exact eligible native and note rows.

        Returns:
            Original record tuples with note interpretations separately labeled.
            Notes carry no origin-window platform citations or copied chat grants.
        """
        # Exact candidate sets of any size are chunked safely inside each
        # reader so >500 keys never degrade to a full scan or alter continuity
        # exact-ID semantics.
        bind_call_memo = getattr(self.authority.sources, "_bind_call_memo", None)
        record_timing = getattr(
            self.authority.sources, "_record_source_graph_timing", None
        )
        memo_cm = (
            bind_call_memo(session, None)
            if callable(bind_call_memo)
            else nullcontext((None, False))
        )
        call_memo, own_memo = memo_cm.__enter__()
        try:
            return await self._recall_records_inner(
                session,
                event,
                entry_id=entry_id,
                local_entry_ids=local_entry_ids,
                terms=terms,
                query=query,
                char_terms=char_terms,
                recent=recent,
                include_continuity=include_continuity,
                for_injection=for_injection,
            )
        finally:
            try:
                if own_memo and call_memo is not None and callable(record_timing):
                    cstats = call_memo["stats"]
                    if (
                        cstats["nodes"]
                        or cstats["ref_occurrences"]
                        or cstats["raw_rows_read"]
                        or cstats["cache_hits"]
                        or cstats["policy_calls"]
                    ):
                        record_timing(event, cstats)
            finally:
                memo_cm.__exit__(None, None, None)

    async def _recall_records_inner(
        self,
        session,
        event,
        *,
        entry_id=None,
        local_entry_ids=None,
        terms=(),
        query="",
        char_terms=(),
        recent=False,
        include_continuity=True,
        for_injection=False,
    ):
        auth_kwargs = {"for_injection": True} if for_injection else {}
        if local_entry_ids is not None:
            local_entry_ids = tuple(dict.fromkeys(local_entry_ids))
            try:
                records = await self.authority._authorized_records(
                    session, event, "memory", entry_ids=local_entry_ids, **auth_kwargs
                )
            except TypeError:
                records = await self.authority._authorized_records(
                    session, event, "memory", entry_ids=local_entry_ids
                )
        else:
            try:
                records = await self.authority._authorized_records(
                    session, event, "memory", entry_id=entry_id, **auth_kwargs
                )
            except TypeError:
                records = await self.authority._authorized_records(
                    session, event, "memory", entry_id=entry_id
                )
        notes = getattr(self.authority.context, "companion_notes", None)
        if notes is not None:
            if local_entry_ids is not None and len(local_entry_ids) > 400:
                seen_notes: set[tuple[str, str]] = set()
                for start in range(0, len(local_entry_ids), 400):
                    chunk = local_entry_ids[start : start + 400]
                    for nrow in await notes.records(
                        session,
                        event,
                        for_recall=True,
                        entry_id=entry_id,
                        entry_ids=chunk,
                    ):
                        nkey = (nrow[0].domain, nrow[0].entry_id)
                        if nkey not in seen_notes:
                            seen_notes.add(nkey)
                            records.append(nrow)
            else:
                records.extend(
                    await notes.records(
                        session,
                        event,
                        for_recall=True,
                        entry_id=entry_id,
                        entry_ids=local_entry_ids,
                    )
                )
        records.extend(
            await self._self_utterance_records(
                session,
                event,
                entry_id=entry_id,
                local_entry_ids=local_entry_ids,
                terms=terms,
                query=query,
                char_terms=char_terms,
                for_injection=for_injection,
            )
        )
        if not include_continuity:
            return records
        cross_window = await continuity_records(
            self.authority,
            session,
            event,
            ids=(
                (entry_id,)
                if entry_id is not None
                else (tuple(sorted(local_entry_ids)) if local_entry_ids else None)
            ),
            terms=terms,
            # Active prompt injection and exact reads never receive resolved
            # tasks or closure tombstones.
            include_resolved=False,
        )
        records.extend(cross_window)
        if (recent and terms) or (entry_id is not None and not records):
            records.extend(
                await recent_continuity_context(
                    self.authority,
                    session,
                    event,
                    ids=(entry_id,) if entry_id is not None else None,
                    terms=terms,
                )
            )
        if entry_id is not None:
            correction_keys = {
                (payload.get("memory_type"), key)
                for _, _, payload, _ in records
                if isinstance(
                    key := payload.get("_behavior_key") or payload.get("_continuity_key"),
                    str,
                )
                and key
            }
            if correction_keys:
                # The cited head can still be valid after a new, separately
                # recorded correction. Query only local siblings sharing the
                # same (memory_type, _behavior_key/_continuity_key) and run full
                # authorization on just those candidates.
                domain = self.authority.domain(event)
                mtype_expr = func.json_extract(CompanionRevision.payload, "$.memory_type")
                key_expr = func.coalesce(
                    func.json_extract(CompanionRevision.payload, "$._behavior_key"),
                    func.json_extract(CompanionRevision.payload, "$._continuity_key"),
                )
                sibling_ids: list[str] = []
                sorted_ckeys = sorted(
                    (mt or "", ck) for mt, ck in correction_keys
                )
                from sqlalchemy import tuple_

                for start in range(0, len(sorted_ckeys), 200):
                    batch = sorted_ckeys[start : start + 200]
                    rows = (
                        await session.execute(
                            select(CompanionHead.entry_id)
                            .join(
                                CompanionRevision,
                                (CompanionRevision.domain == CompanionHead.domain)
                                & (CompanionRevision.kind == CompanionHead.kind)
                                & (CompanionRevision.entry_id == CompanionHead.entry_id)
                                & (
                                    CompanionRevision.revision
                                    == CompanionHead.revision
                                ),
                            )
                            .where(
                                CompanionHead.domain == domain,
                                CompanionHead.kind == "memory",
                                CompanionHead.allowed,
                                CompanionHead.entry_id != entry_id,
                                tuple_(
                                    func.coalesce(mtype_expr, ""), key_expr
                                ).in_(batch),
                            )
                        )
                    ).scalars().all()
                    sibling_ids.extend(rows)
                if sibling_ids:
                    records.extend(
                        await self.authority._authorized_records(
                            session,
                            event,
                            "memory",
                            entry_ids=tuple(dict.fromkeys(sibling_ids)),
                        )
                    )
        multi_speaker = bool(
            getattr(event, "get_group_id", lambda: "")()
            or (
                callable(getattr(event, "get_extra", None))
                and event.get_extra("companion_technical_wake")
            )
        )
        records = current_personal_records(
            records,
            event.get_sender_id(),
            preserve_other_speakers=multi_speaker,
            self_id=event.get_self_id(),
        )
        if entry_id is not None:
            return [row for row in records if row[0].entry_id == entry_id]
        return records

    async def _temporal_records(
        self, session, event, intent, *, tz=None, entry_ids=None
    ):
        """Select authorized actual intervals before page and paid-query admission.

        Args:
            session: Original read transaction shared by memory/source authority.
            event: Actual host-selected persona and physical window.
            intent: Explicit original relative time window; no inferred event.
            tz: Active conversation timezone for display/date alignment.
            entry_ids: Optional exact candidate entry IDs to re-verify without
                re-scanning unrelated records during numeric authorization checks.

        Returns:
            Current exact revision keys mapped to complete records and attributed
            intervals. Reused for initial selection, numeric admission and final
            consumption; no permission survives its transaction.
        """
        active_tz = tz or LOCAL_TZ
        domain = self.authority.domain(event)
        if entry_ids:
            # Batch-prime raw derivation ancestor rows and native sources strictly
            # inside this read transaction so narrowed candidate checks do not
            # devolve into per-ancestor point queries.
            shared_derived = (
                self.authority.sources.source_validation_rows(session, "derived_memory")
                if getattr(self.authority.sources, "source_validation_rows", None)
                else None
            )
            if shared_derived is not None:
                decoded_rows = self.authority.sources.source_validation_rows(
                    session, "derived_memory_decoded"
                )
                frontier = {str(eid) for eid in entry_ids if isinstance(eid, str)}
                seen_ids: set[str] = set()
                native_ids: set[str] = set()
                while frontier:
                    batch = sorted(eid for eid in frontier if eid not in seen_ids)
                    frontier.clear()
                    if not batch:
                        break
                    seen_ids.update(batch)
                    for start in range(0, len(batch), 300):
                        chunk = batch[start : start + 300]
                        rows = (
                            await session.execute(
                                select(CompanionHead, CompanionRevision)
                                .join(
                                    CompanionRevision,
                                    (CompanionRevision.domain == CompanionHead.domain)
                                    & (CompanionRevision.kind == CompanionHead.kind)
                                    & (
                                        CompanionRevision.entry_id
                                        == CompanionHead.entry_id
                                    )
                                    & (
                                        CompanionRevision.revision
                                        == CompanionHead.revision
                                    ),
                                )
                                .where(
                                    CompanionHead.domain == domain,
                                    CompanionHead.kind == "memory",
                                    CompanionHead.allowed,
                                    CompanionHead.entry_id.in_(chunk),
                                )
                            )
                        ).all()
                        for head, record in rows:
                            shared_derived[domain, "memory", head.entry_id] = (
                                head.entry_id,
                                record.revision,
                                record.source_refs,
                                record.payload,
                            )
                            # Reuse revision-bound bytes within this snapshot.
                            # The authority reader still runs every policy check.
                            key = (domain, "memory", head.entry_id, record.revision)
                            parsed = (
                                decoded_rows.get(key)
                                if decoded_rows is not None
                                else None
                            )
                            if parsed is None:
                                try:
                                    parsed = (
                                        json.loads(record.payload),
                                        json.loads(record.source_refs),
                                    )
                                except (TypeError, ValueError):
                                    continue
                                if decoded_rows is not None:
                                    decoded_rows[key] = parsed
                            payload_obj, refs_obj = parsed
                            if isinstance(refs_obj, list):
                                for r in refs_obj:
                                    if isinstance(r, Mapping) and isinstance(
                                        r.get("message_id"), str
                                    ):
                                        native_ids.add(r["message_id"])
                            if not isinstance(payload_obj, Mapping):
                                continue
                            derived = payload_obj.get("_derivation")
                            if not isinstance(derived, Mapping):
                                continue
                            for dref in derived.get("memory") or ():
                                if (
                                    isinstance(dref, Mapping)
                                    and dref.get("kind") == "memory"
                                    and isinstance(dref.get("id"), str)
                                    and dref["id"] not in seen_ids
                                ):
                                    frontier.add(dref["id"])
                            for nref in derived.get("native") or ():
                                if isinstance(nref, Mapping) and isinstance(
                                    nref.get("message_id"), str
                                ):
                                    native_ids.add(nref["message_id"])
                prime_native = getattr(
                    self.authority.sources, "prime_native_rows", None
                )
                scope = self.authority.sources._scope(event)
                if native_ids and scope and callable(prime_native):
                    await prime_native(session, scope, native_ids)
        records = await self._recall_records(session, event, local_entry_ids=entry_ids)
        refs = tuple(
            dict.fromkeys(
                (ref["message_id"], ref["revision"])
                for _head, _record, _payload, citations in records
                for ref in citations
            )
        )
        checked = (
            await self.authority.sources.read_many_in_session(session, event, refs)
            if refs
            else {}
        )
        if self.authority.domain(event) != domain:
            return {}
        scheduled_mode = getattr(intent, "target_mode", "recorded") == "scheduled"
        intent_start = timestamp(intent.start_at) if scheduled_mode else None
        intent_end = timestamp(intent.end_at) if scheduled_mode else None
        closed_statuses = {
            "resolved",
            "closure",
            "closed",
            "cancelled",
            "canceled",
            "done",
            "completed",
            "abandoned",
            "expired",
        }
        selected = {}
        for head, record, payload, citations in records:
            actual = [
                checked[(ref["message_id"], ref["revision"])] for ref in citations
            ]
            if any(source.get("state") != "available" for source in actual):
                continue
            legacy_created = (
                payload["_legacy_import"].get("original_created_at")
                if isinstance(payload.get("_legacy_import"), Mapping)
                else None
            )
            ranges = memory_time_ranges(
                payload,
                legacy_created
                if timestamp(legacy_created) is not None
                else record.created_at,
                source_times=[source.get("occurred_at") for source in actual],
                tz=active_tz,
            )
            direct_overlap = overlaps_time_window(ranges, intent)
            scheduled_commitment = False
            mtype = payload.get("memory_type")
            cstatus = str(payload.get("continuity_status") or "").strip().lower()
            is_plan_record = (
                mtype in FOLLOWUP_TYPES
                or mtype in {"commitment", "open_task", "plan", "reminder"}
                or cstatus == "open"
            )
            if (
                scheduled_mode
                and is_plan_record
                and intent_start is not None
                and intent_end is not None
            ):
                # In scheduled mode, a plan explicitly targeting another execution day
                # must NOT match merely because it was proposed on the queried day.
                explicit_targets = [
                    timestamp(payload.get(k))
                    for k in ("scheduled_for", "due_at", "target_at", "planned_at")
                    if payload.get(k) is not None
                ]
                valid_targets = [t for t in explicit_targets if t is not None]
                if valid_targets:
                    target_matches = any(
                        intent_start <= t < intent_end for t in valid_targets
                    )
                    direct_overlap = target_matches
                    scheduled_commitment = target_matches and cstatus not in closed_statuses
                else:
                    text_parts = [
                        str(payload.get(k) or "").strip()
                        for k in ("content", "summary", "title", "topic", "notes")
                    ]
                    plan_text = " ".join(p for p in text_parts if p)
                    ref_ts = max(r.start for r in ranges) if ranges else None
                    mentioned = ()
                    if plan_text and ref_ts is not None:
                        ref_dt = datetime.fromtimestamp(ref_ts, active_tz)
                        mentioned = extract_mentioned_windows(
                            plan_text,
                            now=ref_dt,
                            allow_future=True,
                            exclude_proposal_dates=True,
                            tz=active_tz,
                        )
                    if mentioned:
                        max_span = max(86400 * 7, (intent_end - intent_start) * 2)
                        target_matches = any(
                            t_start < intent_end
                            and t_end > intent_start
                            and (t_end - t_start) <= max_span
                            for t_start, t_end in mentioned
                        )
                        direct_overlap = target_matches
                        scheduled_commitment = (
                            target_matches and cstatus not in closed_statuses
                        )
                    elif (
                        not direct_overlap
                        and cstatus not in closed_statuses
                        and ref_ts is not None
                        and any(r.start < intent_end for r in ranges)
                        and not any(
                            k in plan_text
                            for k in ("下个月", "下月", "明年", "改天", "以后再说")
                        )
                        and ref_ts >= intent_start - 86400 * 7
                    ):
                        scheduled_commitment = True
            if direct_overlap or scheduled_commitment:
                selected[head.entry_id, head.revision] = (
                    (head, record, payload, citations),
                    ranges,
                )
        return selected

    async def _authorized_revision_entries(
        self, session, event, head, *, for_injection: bool = False
    ) -> list[tuple[CompanionRevision, dict, list]]:
        """Return authorized, non-redacted revisions for a currently allowed head.

        Never bypasses current head authorization, enforces privacy/retraction
        barriers fail-closed (stopping history before any scrub/redaction floor),
        and re-verifies every revision's native citations and legacy validity.
        """
        rows = (
            await session.execute(
                select(CompanionRevision)
                .where(
                    CompanionRevision.domain == head.domain,
                    CompanionRevision.kind == head.kind,
                    CompanionRevision.entry_id == head.entry_id,
                    CompanionRevision.revision <= head.revision,
                )
                .order_by(CompanionRevision.revision.asc())
            )
        ).scalars().all()
        if not rows:
            return []
        decoded: list[tuple[CompanionRevision, dict, list]] = []
        floor_revision = 1
        ro_memo = _session_ro_json_memo(session)
        # Walk newest -> oldest to establish the strict fail-closed privacy floor.
        for row in reversed(rows):
            memo_key = (
                "companion_rev",
                head.domain,
                head.kind,
                head.entry_id,
                row.revision,
            )
            cached_pair = ro_memo.get(memo_key) if ro_memo is not None else None
            if cached_pair is not None:
                payload, refs = cached_pair
            else:
                try:
                    payload = json.loads(row.payload)
                    refs = json.loads(row.source_refs)
                except (TypeError, ValueError):
                    floor_revision = max(floor_revision, row.revision + 1)
                    continue
                if ro_memo is not None:
                    ro_memo[memo_key] = (payload, refs)
            if not isinstance(payload, dict) or not isinstance(refs, list):
                floor_revision = max(floor_revision, row.revision + 1)
                continue
            if _is_privacy_or_retraction_marker(payload):
                marker_floor, _ = _privacy_marker_floor_revision(payload, row.revision)
                floor_revision = max(floor_revision, marker_floor)
                continue
            if revision_invalidates(
                payload, marker_revision=row.revision, ref_revision=row.revision
            ):
                floor_revision = max(floor_revision, row.revision + 1)
                continue
            decoded.append((row, payload, refs))
        decoded.reverse()
        candidates = [
            (row, payload, refs)
            for row, payload, refs in decoded
            if row.revision >= floor_revision
        ]
        if not candidates:
            return []
        all_refs = tuple(
            dict.fromkeys(
                (ref["message_id"], ref["revision"])
                for _row, _payload, refs in candidates
                for ref in refs
                if isinstance(ref, Mapping)
                and isinstance(ref.get("message_id"), str)
                and isinstance(ref.get("revision"), str)
            )
        )
        checked = (
            await self.authority.sources.read_many_in_session(
                session, event, all_refs, states_only=True
            )
            if all_refs
            else {}
        )
        is_private = _event_is_private(event)
        verified: list[tuple[CompanionRevision, dict, list]] = []
        for row, payload, refs in candidates:
            if not _call_legacy_available(
                self.authority,
                payload,
                for_injection=for_injection,
                is_private=is_private,
            ):
                continue
            if refs and not all(
                isinstance(ref, Mapping)
                and checked.get((ref.get("message_id"), ref.get("revision")), {}).get(
                    "state"
                )
                == "available"
                for ref in refs
            ):
                continue
            if payload.get("_derivation") is not None or payload.get("_retained_thought") is not None:
                dep_check = getattr(
                    self.authority, "_interpretation_dependencies_available", None
                )
                if not callable(dep_check) or not await dep_check(
                    session, event, payload
                ):
                    continue
            verified.append((row, payload, refs))
        return verified

    async def recall(
        self,
        event,
        query,
        *,
        limit=12,
        for_injection=False,
        for_tool=False,
        consumer_authorize=None,
        now=None,
        context_text=None,
        time_query=None,
        as_of=None,
        trace_out: list[dict] | None = None,
    ):
        """Rank only currently authorized memories in this persona and physical window.

        Args:
            event: Current host-selected persona and session.
            query: Current query text; empty reads the latest authorized records.
            limit: One output page, without truncating individual memory content.
            for_injection: Apply configured automatic injection switch and page budget.
            for_tool: Apply the configured recall tool switch, independently of injection.
            consumer_authorize: Optional trusted async admission/consumption check
                for another original reader such as memory navigation.

        Returns:
            Full attributed interpretations and exact source citations.

        Raises:
            ValueError: Query, page size or host persona is invalid.
        """
        self.authority.domain(event)
        if consumer_authorize is not None and not await consumer_authorize():
            raise ValueError("Memory consumer changed before retrieval")
        if (
            not isinstance(query, str)
            or type(limit) is not int
            or not 1 <= limit <= 100
            or type(for_injection) is not bool
            or type(for_tool) is not bool
            or (for_injection and for_tool)
            or (trace_out is not None and not isinstance(trace_out, list))
        ):
            raise ValueError("Invalid memory recall request")
        timing = get_turn_timing(event)
        track_timing = timing is not None and timing.enabled
        recall_t0_ns = time.monotonic_ns()
        if track_timing:
            try:
                timing.mark_if_absent("t_recall_begin")
                dl_end = _recall_deadline.get()
                if dl_end is not None:
                    timing.record_counter(
                        "recall_entry_remaining_ms",
                        round(
                            max(0.0, dl_end - asyncio.get_running_loop().time()) * 1000
                        ),
                    )
            except Exception:
                pass
        as_of_ts = None
        if as_of is not None:
            as_of_ts = timestamp(as_of)
            if as_of_ts is None:
                raise ValueError("Invalid as_of timestamp")
        trace_records: list[dict] = []
        trace_by_ident: dict[tuple[str, int], dict] = {}
        legacy_flags_by_ident: dict[tuple[str, int], bool] = {}
        event_tz = _resolve_event_tz(self.authority.context, event, now=now)
        # ``parse_time_intent`` itself only activates for an explicit time
        # constraint; casual "今天" is conversational context, never a demand
        # to discard behavior/follow-ups when today happens to contain no records.
        intent = parse_time_intent(
            query if time_query is None else time_query,
            now=now,
            context_text=context_text,
            tz=event_tz,
        )
        set_extra_fn = getattr(event, "set_extra", None)
        if callable(set_extra_fn):
            set_extra_fn("_companion_last_recall_intent", intent)
            set_extra_fn("_companion_last_recall_coverage", "pending")
        # Explicit time windows with zero surviving records must NEVER silently
        # fall back to unrelated dates and present them as answer evidence.
        temporal_fallback = False
        time_candidates, numeric_candidates = None, None
        temporal_domain = self.authority.domain(event)
        configuration = getattr(self.authority.context, "companion_configuration", {})
        memory = (
            configuration.get("memory") if isinstance(configuration, Mapping) else None
        )
        retrieval = memory.get("retrieval") if isinstance(memory, Mapping) else None
        local_basic = (
            isinstance(retrieval, Mapping)
            and retrieval.get("mode") == "basic"
            and isinstance(memory.get("retrieval_advanced", {}), Mapping)
            and not configured_flag(memory, "retrieval", "embedding_enabled", False)
        )
        local_actor = event.get_sender_id() if local_basic else None
        # Numeric retrieval needs a separate admission snapshot before provider I/O.
        # Local basic reads can admit and rank candidates in the same transaction.
        from .authority import _call_legacy_available, _event_is_private
        from .history import HistorySources
        from .vector_index import _authority_commit_stamp, _authority_stamp_matches

        event_scope = None
        try:
            scope_fn = getattr(self.authority.sources, "_scope", None)
            if callable(scope_fn):
                event_scope = scope_fn(event)
        except Exception:
            event_scope = None

        note_owner = getattr(self.authority.context, "companion_notes", None)

        def _strict_val(val):
            return (type(val), val)

        def _policy_config_snapshot():
            ctx = self.authority.context
            if (
                getattr(ctx, "companion", None) is not self.authority
                or getattr(ctx, "sources", None) is not self.authority.sources
                or getattr(ctx, "companion_notes", None) is not note_owner
            ):
                return None
            cfg = getattr(ctx, "companion_configuration", None)
            if not isinstance(cfg, Mapping):
                return None
            mem_cfg = cfg.get("memory", {})
            if not isinstance(mem_cfg, Mapping):
                return None
            ident_cfg = cfg.get("identity", {})
            raw_owners = (
                ident_cfg.get("owner_ids", ())
                if isinstance(ident_cfg, Mapping)
                else ()
            )
            owners_fp = (
                tuple(str(o).strip() for o in raw_owners if type(o) in (str, int))
                if isinstance(raw_owners, (list, tuple, set, frozenset))
                else ()
            )
            inj_cfg = mem_cfg.get("memory_injection", {})
            tools_cfg = mem_cfg.get("memory_tools", {})
            scope_cfg = mem_cfg.get("scope_control", {})
            vis_cfg = mem_cfg.get("visibility", {})
            if not all(
                isinstance(sub, Mapping)
                for sub in (inj_cfg, tools_cfg, scope_cfg, vis_cfg)
            ):
                return None
            raw_ocg = vis_cfg.get("owner_continuity_groups", ())
            ocg_fp = (
                tuple(str(v).strip() for v in raw_ocg if type(v) in (str, int))
                if isinstance(raw_ocg, (list, tuple, set, frozenset))
                else ()
            )
            ext_policies = (
                getattr(self.authority.sources, "external_source_policies", {}) or {}
            )
            if not all(
                HistorySources._is_builtin_ext_policy(p)
                for p in ext_policies.values()
            ):
                return None
            ext_policies_fp = tuple(
                sorted((str(k), id(v)) for k, v in ext_policies.items())
            )
            desk_path = getattr(
                getattr(getattr(ctx, "companion_soul", None), "store", None),
                "desk_snapshot_path",
                None,
            )
            desk_hub_ver = None
            if desk_path is not None:
                try:
                    st = desk_path.stat()
                    desk_hub_ver = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                except OSError:
                    desk_hub_ver = None
            return (
                bool(capability_enabled(cfg, "memory")),
                _strict_val(inj_cfg.get("enabled")),
                _strict_val(inj_cfg.get("top_k")),
                _strict_val(inj_cfg.get("max_chars")),
                _strict_val(tools_cfg.get("enable_recall_tool")),
                _strict_val(scope_cfg.get("group_recall_enabled")),
                _strict_val(scope_cfg.get("private_recall_enabled")),
                _strict_val(vis_cfg.get("allow_self_timeline_everywhere")),
                ocg_fp,
                owners_fp,
                event.get_group_id(),
                event.get_sender_id(),
                event.get_self_id(),
                note_owner.current(event) if note_owner is not None else None,
                ext_policies_fp,
                desk_hub_ver,
            )

        policy = None
        policy_stamp = None
        policy_config_snap = None
        records_stamp = None
        records_config_snap = None
        verified_candidate_ids: set[tuple[str, int]] | None = None
        time_bounded_legacy_payloads: dict[tuple[str, int], Mapping] = {}
        prefetched_records = None

        def _legacy_time_bounds_still_valid(identities=None, *, check_for_injection=False) -> bool:
            if not time_bounded_legacy_payloads:
                return True
            is_priv = _event_is_private(event)
            if identities is None:
                items = time_bounded_legacy_payloads.values()
            else:
                items = (
                    time_bounded_legacy_payloads[ident]
                    for ident in identities
                    if ident in time_bounded_legacy_payloads
                )
            return all(
                _call_legacy_available(
                    self.authority,
                    raw_p,
                    for_injection=check_for_injection,
                    is_private=is_priv,
                )
                for raw_p in items
            )
        if not local_basic:
            policy_stamp = _authority_commit_stamp(
                self.authority.database, scope=event_scope
            )
            policy_config_snap = _policy_config_snapshot()
            async with self.authority.database.get_db() as session:
                await session.execute(text("BEGIN"))
                self.authority.sources.share_source_validation_rows(session)
                policy = await memory_read_policy(
                    self.authority.context,
                    session,
                    event,
                    limit=limit,
                    for_injection=for_injection,
                    for_tool=for_tool,
                )
                if not policy.enabled:
                    return []
                if intent.active:
                    time_candidates = await self._temporal_records(
                        session, event, intent, tz=event_tz
                    )
                    if self.authority.domain(event) != temporal_domain:
                        raise ValueError(
                            "Temporal memory consumer changed during admission"
                        )
                    if not time_candidates:
                        numeric_candidates = None
                    else:
                        numeric_candidates = set(time_candidates)

        async def temporal_authorized():
            if self.authority.domain(event) != temporal_domain or (
                consumer_authorize is not None and not await consumer_authorize()
            ):
                return False
            async with self.authority.database.get_db() as session:
                await session.execute(text("BEGIN"))
                self.authority.sources.share_source_validation_rows(session)
                current_policy = await memory_read_policy(
                    self.authority.context,
                    session,
                    event,
                    limit=limit,
                    for_injection=for_injection,
                    for_tool=for_tool,
                )
                if not current_policy.enabled:
                    return False
                actual = await self._temporal_records(
                    session,
                    event,
                    intent,
                    tz=event_tz,
                    entry_ids=(
                        {entry for entry, _ in numeric_candidates}
                        if numeric_candidates
                        else None
                    ),
                )
                return bool(numeric_candidates) and numeric_candidates <= actual.keys()

        async def current_consumer():
            if self.authority.domain(event) != temporal_domain or (
                consumer_authorize is not None and not await consumer_authorize()
            ):
                return False
            live_cfg_snap = _policy_config_snapshot()
            if (
                numeric_candidates is None
                and policy is not None
                and policy.enabled
                and policy_stamp is not None
                and policy_config_snap is not None
                and live_cfg_snap == policy_config_snap
                and _authority_stamp_matches(self.authority.database, policy_stamp)
            ):
                return self.authority.domain(event) == temporal_domain
            if (
                numeric_candidates is not None
                and verified_candidate_ids is not None
                and numeric_candidates <= verified_candidate_ids
                and policy is not None
                and policy.enabled
                and records_stamp is not None
                and records_config_snap is not None
                and live_cfg_snap == records_config_snap
                and _authority_stamp_matches(self.authority.database, records_stamp)
                and _legacy_time_bounds_still_valid(
                    numeric_candidates, check_for_injection=False
                )
            ):
                return self.authority.domain(event) == temporal_domain
            async with self.authority.database.get_db() as session:
                await session.execute(text("BEGIN"))
                self.authority.sources.share_source_validation_rows(session)
                actual_policy = await memory_read_policy(
                    self.authority.context,
                    session,
                    event,
                    limit=limit,
                    for_injection=for_injection,
                    for_tool=for_tool,
                )
                if not actual_policy.enabled:
                    return False
                if numeric_candidates is not None:
                    actual = {
                        (head.entry_id, head.revision)
                        for head, _record, _payload, _refs in await self._recall_records(
                            session,
                            event,
                            local_entry_ids={entry for entry, _ in numeric_candidates},
                            include_continuity=False,
                        )
                    }
                    return numeric_candidates <= actual
                return self.authority.domain(event) == temporal_domain

        numeric_authorize = (
            temporal_authorized
            if intent.active
            else current_consumer
            if note_owner is not None
            else consumer_authorize
        )
        terms, char_terms = _extract_lexical_terms(query)
        # An interrogative can split the evidence into two non-adjacent
        # characters. Require both anchors in order within one short clause.
        gaps = [
            re.compile(re.escape(left) + r"[\u3400-\u9fff]{0,8}" + re.escape(right))
            for left, right in re.findall(
                r"([\u3400-\u9fff])(?:什么|哪种|哪款|哪一款|哪一种)([\u3400-\u9fff])", query
            )
            if right not in _CHINESE_STOPWORD_CHARS and left != right
        ]
        semantic_scores, vector = {}, None
        semantic_attempted = False
        semantic_outcome = "skipped"
        vectors = getattr(self.authority.context, "companion_vectors", None)
        semantic_candidate_ready = (
            not local_basic
            and bool(query.strip())
            and (
                not for_injection
                or len(terms) >= 1
                or len(char_terms) >= 2
                or intent.active
            )
            and vectors is not None
            and vectors._route("embedding") is not None
        )

        sem_captured: dict = {}

        async def _run_semantic(*, capture_records=None):
            nonlocal semantic_attempted, semantic_outcome, vector, semantic_scores
            from .vector_reads import EmbeddingAttempt, recall_embedding_attempt

            budget_limited = False
            attempt = EmbeddingAttempt()
            cooldown_key = self.authority.domain(event)
            try:
                adv_cfg = self.authority.context.companion_configuration.get(
                    "memory", {}
                ).get("retrieval_advanced", {})
                cooldown_until = self._semantic_injection_cooldown.get(cooldown_key, 0)
                if for_injection and time.monotonic() < cooldown_until:
                    vector, semantic_scores = None, {}
                    semantic_outcome = "cooldown"
                else:
                    semantic_attempted = True
                    semantic_call = memory_semantic_scores(
                        event,
                        query,
                        vectors,
                        adv_cfg,
                        **(
                            {"authorize": numeric_authorize}
                            if numeric_authorize is not None
                            else {}
                        ),
                        **(
                            {"candidates": set(time_candidates)}
                            if intent.active
                            else {}
                        ),
                        **(
                            {"capture_records": capture_records}
                            if capture_records is not None
                            else {}
                        ),
                    )
                    if for_injection:
                        raw_ms = adv_cfg.get("embedding_timeout_ms", 3500)
                        try:
                            provider_timeout = min(max(float(raw_ms) / 1000.0, 2.0), 5.0)
                        except (TypeError, ValueError):
                            provider_timeout = 3.5
                        # Keep bounded local preparation/auth headroom on top of
                        # the provider network timeout (which vectors.query still
                        # enforces), while _optional_ranking_timeout enforces the
                        # overall chat recall budget.
                        embed_timeout = (
                            provider_timeout + CHAT_RERANK_PREPARATION_TIMEOUT
                        )
                        available = _optional_ranking_timeout(embed_timeout)
                        budget_limited = available < embed_timeout
                        token = recall_embedding_attempt.set(attempt)
                        try:
                            vector, semantic_scores = await asyncio.wait_for(
                                semantic_call, timeout=available
                            )
                        finally:
                            recall_embedding_attempt.reset(token)
                    else:
                        vector, semantic_scores = await semantic_call
                    semantic_outcome = "ok" if semantic_scores else "empty"
            except asyncio.CancelledError:
                semantic_outcome = "cancelled"
                raise
            except Exception as exc:
                # A shielded producer may settle during the consumer recheck.
                provider_expired = attempt.provider_timeout()
                if consumer_authorize is not None and not await consumer_authorize():
                    semantic_outcome = "error"
                    raise ValueError(
                        "Memory consumer changed during retrieval"
                    ) from exc
                if for_injection and isinstance(exc, TimeoutError):
                    if provider_expired:
                        semantic_outcome = "timeout_provider"
                        self._semantic_injection_cooldown[cooldown_key] = (
                            time.monotonic() + 20
                        )
                    elif budget_limited:
                        semantic_outcome = "timeout_budget"
                    else:
                        semantic_outcome = "timeout_local"
                    logger.debug("Semantic recall timed out (%s)", semantic_outcome)
                else:
                    semantic_outcome = "error"
                    logger.warning(
                        "Configured memory embedding unavailable (%s)",
                        type(exc).__name__,
                    )

        async def _scan_records_in_own_session():
            async with self.authority.database.get_db() as scan_session:
                await scan_session.execute(text("BEGIN"))
                self.authority.sources.share_source_validation_rows(scan_session)
                _rec_track = timing is not None and timing.enabled
                _rec_ns = timing.now_ns() if _rec_track else 0
                try:
                    return await self._recall_records(
                        scan_session,
                        event,
                        terms=terms,
                        query=query,
                        char_terms=char_terms,
                        recent=for_injection,
                        for_injection=for_injection,
                    )
                finally:
                    if _rec_track:
                        try:
                            timing.record_span_duration(
                                "recall_records", _rec_ns, timing.now_ns()
                            )
                        except Exception:
                            pass

        async def _scan_recall_tail_in_own_session(*, skip_bot_notes: bool):
            """Fetch only records not already authorized by ``available_many``."""
            async with self.authority.database.get_db() as scan_session:
                await scan_session.execute(text("BEGIN"))
                self.authority.sources.share_source_validation_rows(scan_session)
                _rec_track = timing is not None and timing.enabled
                _rec_ns = timing.now_ns() if _rec_track else 0
                bind_call_memo = getattr(self.authority.sources, "_bind_call_memo", None)
                record_timing = getattr(
                    self.authority.sources, "_record_source_graph_timing", None
                )
                memo_cm = (
                    bind_call_memo(scan_session, None)
                    if callable(bind_call_memo)
                    else nullcontext((None, False))
                )
                call_memo, own_memo = memo_cm.__enter__()
                try:
                    tail: list = []
                    if note_owner is not None:
                        if skip_bot_notes:
                            try:
                                tail.extend(
                                    await note_owner.records(
                                        scan_session,
                                        event,
                                        for_recall=True,
                                        only_personal=True,
                                    )
                                )
                            except TypeError:
                                tail.extend(
                                    await note_owner.records(
                                        scan_session,
                                        event,
                                        for_recall=True,
                                    )
                                )
                        else:
                            tail.extend(
                                await note_owner.records(
                                    scan_session,
                                    event,
                                    for_recall=True,
                                )
                            )
                    tail.extend(
                        await self._self_utterance_records(
                            scan_session,
                            event,
                            terms=terms,
                            query=query,
                            char_terms=char_terms,
                            for_injection=for_injection,
                        )
                    )
                    tail.extend(
                        await continuity_records(
                            self.authority,
                            scan_session,
                            event,
                            ids=None,
                            terms=terms,
                            include_resolved=False,
                        )
                    )
                    if for_injection and terms:
                        tail.extend(
                            await recent_continuity_context(
                                self.authority,
                                scan_session,
                                event,
                                ids=None,
                                terms=terms,
                            )
                        )
                    return tail
                finally:
                    try:
                        if (
                            own_memo
                            and call_memo is not None
                            and callable(record_timing)
                        ):
                            cstats = call_memo["stats"]
                            if (
                                cstats["nodes"]
                                or cstats["ref_occurrences"]
                                or cstats["raw_rows_read"]
                                or cstats["cache_hits"]
                                or cstats["policy_calls"]
                            ):
                                record_timing(event, cstats)
                    finally:
                        memo_cm.__exit__(None, None, None)
                        if _rec_track:
                            try:
                                timing.record_span_duration(
                                    "recall_records", _rec_ns, timing.now_ns()
                                )
                            except Exception:
                                pass

        if semantic_candidate_ready and not intent.active:
            indexer_obj = getattr(vectors, "indexer", None)
            can_share_available = (
                policy_stamp is not None
                and callable(getattr(indexer_obj, "available_many", None))
                and not (
                    for_injection
                    and time.monotonic()
                    < self._semantic_injection_cooldown.get(temporal_domain, 0)
                )
            )
            notes_on_for_share = bool(
                can_share_available
                and note_owner is not None
                and note_owner.current(event)
                and configured_flag(
                    self.authority.context.companion_configuration.get("memory", {}),
                    "visibility",
                    "allow_self_timeline_everywhere",
                )
            )
            if can_share_available:
                sem_task = asyncio.create_task(
                    _run_semantic(capture_records=sem_captured)
                )
                rec_task = asyncio.create_task(
                    _scan_recall_tail_in_own_session(skip_bot_notes=notes_on_for_share)
                )
            else:
                sem_task = asyncio.create_task(_run_semantic())
                rec_task = asyncio.create_task(_scan_records_in_own_session())
            try:
                _, scanned_records = await asyncio.gather(sem_task, rec_task)
            except BaseException:
                for t in (sem_task, rec_task):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(sem_task, rec_task, return_exceptions=True)
                raise
            if (
                policy_stamp is not None
                and policy_config_snap is not None
                and _policy_config_snapshot() == policy_config_snap
                and _authority_stamp_matches(self.authority.database, policy_stamp)
            ):
                if can_share_available:
                    mem_cap = sem_captured.get("memory")
                    note_cap = sem_captured.get("note") if notes_on_for_share else None
                    note_domain_ok = not notes_on_for_share or (
                        note_cap is not None
                        and note_owner is not None
                        and note_owner.current(event)
                        and note_cap[0] == note_owner.domain(event)
                    )
                    if (
                        mem_cap is not None
                        and mem_cap[0] == temporal_domain
                        and note_domain_ok
                    ):
                        is_priv = _event_is_private(event)
                        mem_rows = [
                            row
                            for row in mem_cap[1]
                            if _call_legacy_available(
                                self.authority,
                                row[2],
                                for_injection=for_injection,
                                is_private=is_priv,
                            )
                        ]
                        bot_notes = list(note_cap[1]) if note_cap is not None else []
                        if bot_notes and scanned_records:
                            seen_bot = {
                                (row[0].domain, row[0].entry_id) for row in bot_notes
                            }
                            tail_filtered = [
                                row
                                for row in scanned_records
                                if (row[0].domain, row[0].entry_id) not in seen_bot
                            ]
                        else:
                            tail_filtered = list(scanned_records)
                        multi_speaker = bool(
                            getattr(event, "get_group_id", lambda: "")()
                            or (
                                callable(getattr(event, "get_extra", None))
                                and event.get_extra("companion_technical_wake")
                            )
                        )
                        prefetched_records = current_personal_records(
                            [*mem_rows, *bot_notes, *tail_filtered],
                            event.get_sender_id(),
                            preserve_other_speakers=multi_speaker,
                            self_id=event.get_self_id(),
                        )
                else:
                    prefetched_records = scanned_records
        elif semantic_candidate_ready:
            await _run_semantic()
        found = []
        configuration = self.authority.context.companion_configuration.get(
            "memory", {}
        ).get("retrieval_advanced", {})
        need_post_session = (
            prefetched_records is None
            or as_of_ts is not None
            or (
                bool(semantic_scores)
                and as_of_ts is None
                and not intent.active
                and _is_self_recall_query(query)
            )
        )
        if not need_post_session:
            records = prefetched_records
            records_stamp = policy_stamp
            records_config_snap = policy_config_snap
        else:
            post_stamp = _authority_commit_stamp(
                self.authority.database, scope=event_scope
            )
            post_config_snap = _policy_config_snapshot()
            async with self.authority.database.get_db() as session:
                await session.execute(text("BEGIN"))
                self.authority.sources.share_source_validation_rows(session)
                if prefetched_records is None:
                    policy = await memory_read_policy(
                        self.authority.context,
                        session,
                        event,
                        limit=limit,
                        for_injection=for_injection,
                        for_tool=for_tool,
                    )
                    if not policy.enabled:
                        return []
                if intent.active:
                    time_candidates = await self._temporal_records(
                        session, event, intent, tz=event_tz
                    )
                    if local_basic:
                        if (
                            self.authority.domain(event) != temporal_domain
                            or event.get_sender_id() != local_actor
                        ):
                            raise ValueError(
                                "Temporal memory consumer changed during admission"
                            )
                if intent.active and not time_candidates:
                    if callable(set_extra_fn):
                        set_extra_fn("_companion_last_recall_coverage", "empty_verified_scope")
                    return []
                if prefetched_records is not None:
                    records = prefetched_records
                    records_stamp = policy_stamp
                    records_config_snap = policy_config_snap
                elif not time_candidates:
                    _rec_track = timing is not None and timing.enabled
                    _rec_ns = timing.now_ns() if _rec_track else 0
                    try:
                        records = await self._recall_records(
                            session,
                            event,
                            terms=terms,
                            query=query,
                            char_terms=char_terms,
                            recent=for_injection,
                            for_injection=for_injection,
                        )
                    finally:
                        if _rec_track:
                            try:
                                timing.record_span_duration(
                                    "recall_records", _rec_ns, timing.now_ns()
                                )
                            except Exception:
                                pass
                    records_stamp = post_stamp
                    records_config_snap = post_config_snap
                else:
                    records = [row[0] for row in time_candidates.values()]
                    records_stamp = post_stamp
                    records_config_snap = post_config_snap
                if as_of_ts is not None:
                    as_of_filtered = []
                    for head, record, payload, refs in records:
                        is_leg = bool(payload.get("_legacy_import"))
                        eff_ts = _epistemic_effective_ts(payload, record.created_at)
                        if eff_ts is not None and eff_ts <= as_of_ts:
                            as_of_filtered.append((head, record, payload, refs))
                            continue
                        resolved_prior = None
                        if getattr(head, "revision", 1) > 1 and hasattr(head, "domain"):
                            hist = await self._authorized_revision_entries(
                                session, event, head, for_injection=for_injection
                            )
                            eligible_hist = [
                                (rev_row, rev_payload, rev_refs)
                                for rev_row, rev_payload, rev_refs in hist
                                if (
                                    (rev_eff := _epistemic_effective_ts(rev_payload, rev_row.created_at))
                                    is not None
                                    and rev_eff <= as_of_ts
                                )
                            ]
                            if eligible_hist:
                                rev_row, rev_payload, rev_refs = eligible_hist[-1]
                                hist_head = CompanionHead(
                                    domain=getattr(head, "domain", temporal_domain),
                                    kind=getattr(head, "kind", "memory"),
                                    entry_id=head.entry_id,
                                    revision=rev_row.revision,
                                    allowed=True,
                                )
                                resolved_prior = (hist_head, rev_row, rev_payload, rev_refs)
                        if resolved_prior is not None:
                            as_of_filtered.append(resolved_prior)
                        elif trace_out is not None:
                            trace_records.append(
                                {
                                    "id": head.entry_id,
                                    "generation": "legacy" if is_leg else "native",
                                    "revision": head.revision,
                                    "score_components": {
                                        "lexical": 0.0,
                                        "semantic": 0.0,
                                        "mood_boost": 0.0,
                                        "rerank": None,
                                        "fused": None,
                                    },
                                    "kept": False,
                                    "drop_reason": "after_as_of",
                                }
                            )
                    records = as_of_filtered
                if semantic_scores:
                    current = vectors._route("embedding")
                    if (
                        current is None
                        or current[1] != vector.configuration_hash
                        or str(current[0].provider_config["id"]) != vector.provider_id
                    ):
                        semantic_scores = {}
                if (
                    semantic_scores
                    and as_of_ts is None
                    and not intent.active
                    and _is_self_recall_query(query)
                ):
                    # A vector points to a witness, never to an author. Reopen the
                    # exact accepted reply through the ordinary attribution gate.
                    from sqlalchemy import tuple_

                    weights = {}
                    for head, _, payload, citations in records:
                        value = semantic_scores.get((head.entry_id, head.revision), 0)
                        if (
                            value < 0.7 * configuration.get("embedding_weight", 0.55)
                            or value <= 0
                            or len(citations) != 1
                        ):
                            continue
                        ref = citations[0]
                        key = (ref["message_id"], ref["revision"])
                        weights[key] = max(value, weights.get(key, 0))
                    if weights:
                        roots = sorted(weights, key=weights.get, reverse=True)[:12]
                        origin_id = func.json_extract(
                            SourceRevision.content, "$.origin_source.message_id"
                        )
                        origin_revision = func.json_extract(
                            SourceRevision.content, "$.origin_source.revision"
                        )
                        hits = (
                            await session.execute(
                                select(
                                    SourceHead.source_id,
                                    SourceHead.revision,
                                    origin_id,
                                    origin_revision,
                                )
                                .join(
                                    SourceRevision,
                                    (SourceHead.scope == SourceRevision.scope)
                                    & (SourceHead.source_id == SourceRevision.source_id)
                                    & (SourceHead.revision == SourceRevision.revision),
                                )
                                .where(
                                    SourceHead.scope
                                    == self.authority.sources._scope(event),
                                    SourceHead.allowed,
                                    ~SourceHead.conflicted,
                                    func.json_valid(SourceRevision.content) == 1,
                                    func.json_extract(
                                        SourceRevision.content, "$.source_kind"
                                    )
                                    == "protocol_accepted",
                                    or_(
                                        tuple_(
                                            SourceHead.source_id, SourceHead.revision
                                        ).in_(roots),
                                        tuple_(origin_id, origin_revision).in_(roots),
                                    ),
                                )
                                .order_by(literal_column("source_heads.rowid").desc())
                                .limit(12)
                            )
                        ).all()
                        scores = {
                            f"self_utt:{sid}": max(
                                weights.get((sid, rev), 0), weights.get((mid, ver), 0)
                            )
                            for sid, rev, mid, ver in hits
                        }
                        if scores:
                            replies = await self._self_utterance_records(
                                session,
                                event,
                                local_entry_ids=set(scores),
                                for_injection=for_injection,
                                limit=12,
                            )
                            known = {h.entry_id for h, *_ in records}
                            route = vectors._route("embedding")
                            if (
                                route
                                and route[1] == vector.configuration_hash
                                and str(route[0].provider_config["id"])
                                == vector.provider_id
                            ):
                                for reply in replies:
                                    h = reply[0]
                                    if h.entry_id not in known:
                                        records.append(reply)
                                    semantic_scores[(h.entry_id,h.revision)]=scores[h.entry_id]
        if prefetched_records is not None and semantic_scores:
            current = vectors._route("embedding")
            if (
                current is None
                or current[1] != vector.configuration_hash
                or str(current[0].provider_config["id"]) != vector.provider_id
            ):
                semantic_scores = {}
        fallback = set()
        recent_durable_fallback = set()
        if for_injection and not intent.active:
            now_q = _quantized_recall_now()
            recent = now_q - _OPEN_FOLLOWUP_FALLBACK_WINDOW
            recent_durable_cutoff = now_q - _RECENT_DURABLE_FALLBACK_WINDOW
            followups = []
            recent_durables = []
            for head, record, payload, _refs in records:
                effective_ts = _resolve_memory_original_ts(
                    payload, record.created_at
                )
                if effective_ts is None or effective_ts < recent:
                    continue
                status = payload.get("continuity_status")
                mtype = payload.get("memory_type")
                if (
                    payload.get("_continuity_key")
                    and status == "open"
                ) or (
                    mtype in FOLLOWUP_TYPES
                    and status not in ("resolved", "closure")
                ):
                    followups.append((effective_ts, head.entry_id))
                elif (
                    effective_ts >= recent_durable_cutoff
                    and not payload.get("_legacy_import")
                    and not payload.get("_behavior_key")
                    and mtype in _RECENT_DURABLE_FALLBACK_TYPES
                ):
                    recent_durables.append((effective_ts, head.entry_id))
            ranked_followups = [
                identity for _, identity in sorted(followups, reverse=True)
            ]
            fallback.update(ranked_followups[:3])
            ranked_durables = [
                identity for _, identity in sorted(recent_durables, reverse=True)
            ]
            recent_durable_fallback.update(ranked_durables[:2])
        candidates = []
        origin_meta_by_ident: dict[tuple[str, int], tuple[str | None, Mapping | None, bool]] = {}
        lineage_parents_by_id: dict[str, tuple[str, ...]] = {}
        custom_legacy_hook = (
            "_legacy_memory_available" in getattr(self.authority, "__dict__", {})
            or not (
                getattr(
                    getattr(type(self.authority), "_legacy_memory_available", None),
                    "__module__",
                    "",
                )
                or ""
            ).startswith("astrbot.core.")
        )
        for head, record, raw_payload, refs in records:
            is_legacy = bool(raw_payload.get("_legacy_import"))
            if is_legacy and (
                custom_legacy_hook
                or raw_payload.get("valid_from")
                or raw_payload.get("valid_to")
            ):
                time_bounded_legacy_payloads[(head.entry_id, head.revision)] = raw_payload
            raw_origin_key = raw_payload.get("_origin_key")
            origin_meta_by_ident[(head.entry_id, head.revision)] = (
                raw_origin_key if isinstance(raw_origin_key, str) and raw_origin_key.strip() else None,
                raw_payload.get("_derivation")
                if isinstance(raw_payload.get("_derivation"), Mapping)
                else None,
                is_legacy,
            )
            parents = _extract_lineage_parents(head.entry_id, raw_payload)
            if parents:
                lineage_parents_by_id[head.entry_id] = parents
            behavior = raw_payload.get("_behavior_key")
            followup = raw_payload.get("_continuity_key")
            original_ts = _resolve_memory_original_ts(
                raw_payload, record.created_at
            )
            recorded = original_ts if for_injection else None
            searchable = _memory_searchable_text(raw_payload)
            payload = memory_projection(raw_payload)
            candidates.append(
                (
                    head,
                    record,
                    payload,
                    refs,
                    behavior,
                    followup,
                    recorded,
                    original_ts,
                    searchable,
                    is_legacy,
                )
            )
        doc_count = len(candidates)
        avg_len = (
            sum(max(1, len(item[8])) for item in candidates) / doc_count
            if doc_count
            else 1.0
        )
        term_idf = {}
        if terms and doc_count:
            for term in terms:
                df = sum(1 for item in candidates if term in item[8])
                if df:
                    term_idf[term] = math.log(
                        1.0 + (doc_count - df + 0.5) / (df + 0.5)
                    )
        is_self_recall = _is_self_recall_query(query)
        self_char_terms = (
            char_terms | (set(query) & _SELF_RECALL_ACTION_CHARS)
            if is_self_recall
            else char_terms
        )
        char_idf = {}
        if self_char_terms and doc_count:
            max_char_df = max(2, int(doc_count * 0.25))
            for ch in self_char_terms:
                df = sum(1 for item in candidates if ch in item[8])
                if df and (
                    (doc_count >= 3 and df < doc_count and df <= max_char_df)
                    or (doc_count < 3 and (not term_idf or is_self_recall))
                ):
                    char_idf[ch] = _SINGLE_CJK_TERM_WEIGHT * math.log(
                        1.0 + (doc_count - df + 0.5) / (df + 0.5)
                    )
        recall_now = _quantized_recall_now()
        scored_candidates = []
        max_bigram_score = 0.0
        for (
            head,
            record,
            payload,
            refs,
            behavior,
            followup,
            recorded,
            original_ts,
            searchable,
            is_legacy,
        ) in candidates:
            bigram_raw = (
                sum(idf for term, idf in term_idf.items() if term in searchable)
                if term_idf
                else 0.0
            )
            char_raw = (
                sum(idf for ch, idf in char_idf.items() if ch in searchable)
                if char_idf
                else 0.0
            )
            if gaps and not bigram_raw and any(gap.search(searchable) for gap in gaps):
                bigram_raw = math.log1p(doc_count) * _SINGLE_CJK_TERM_WEIGHT
            raw_score = bigram_raw + char_raw
            score = (
                raw_score / (0.5 + 0.5 * (max(1, len(searchable)) / avg_len))
                if raw_score > 0.0
                else 0.0
            )
            if score > 0.0:
                if bigram_raw <= 0.0:
                    # A lone salient CJK character cannot flood ordinary lexical
                    # recall, except when a retrospective self-recall query matches
                    # a substantive confirmed self-utterance via salient char/verb cue.
                    if (
                        is_self_recall
                        and payload.get("memory_type") == "self_utterance"
                        and char_raw > 0.0
                        and len(str(payload.get("content") or "").strip()) >= 6
                    ):
                        score *= _lexical_score_multiplier(
                            payload, original_ts, recall_now, is_legacy=is_legacy
                        )
                    else:
                        score = 0.0
                else:
                    score *= _lexical_score_multiplier(
                        payload, original_ts, recall_now, is_legacy=is_legacy
                    )
                    max_bigram_score = max(max_bigram_score, score)
            scored_candidates.append(
                (
                    head,
                    record,
                    payload,
                    refs,
                    behavior,
                    followup,
                    recorded,
                    original_ts,
                    score,
                    bigram_raw > 0.0,
                    is_legacy,
                )
            )
        # Mood is one private signal per turn. It must not admit an unrelated
        # memory, change fallback eligibility, or be read in a group window.
        boost = 0.0
        turn_ctx = get_companion_turn_context(event, self.authority.context)
        owner_domain_for_boost = (
            turn_ctx.owner_domain
            if turn_ctx is not None
            else verified_owner_turn_domain(
                self.authority.context,
                persona_id=resolve_soul_persona_id(self.authority.context, event=event),
                event=event,
            )
        )
        if (
            max_bigram_score > 0
            and getattr(self.authority.context, "companion_soul", None) is not None
            and owner_domain_for_boost == temporal_domain
        ):
            try:
                boost = await self._nextgen_activation_boost(
                    event, memory_id=None, now_ts=recall_now
                )
            except (AttributeError, TypeError) as exc:
                logger.debug("Memory mood boost unavailable (%s)", type(exc).__name__)
        for (
            head,
            record,
            payload,
            refs,
            behavior,
            followup,
            recorded,
            original_ts,
            score,
            has_bigram,
            is_legacy,
        ) in scored_candidates:
            identity = (head.entry_id, head.revision)
            legacy_flags_by_ident[identity] = is_legacy
            sem_score = semantic_scores.get(identity, 0.0)
            in_recent_durable = (
                for_injection and head.entry_id in recent_durable_fallback
            )
            scheduled_mode = (
                intent.active
                and getattr(intent, "target_mode", "recorded") == "scheduled"
            )
            cstatus_norm = str(payload.get("continuity_status") or "").strip().lower()
            is_open_scheduled = scheduled_mode and (
                cstatus_norm
                not in {
                    "resolved",
                    "closure",
                    "closed",
                    "cancelled",
                    "canceled",
                    "done",
                    "completed",
                    "abandoned",
                    "expired",
                }
                and (
                    payload.get("memory_type") in FOLLOWUP_TYPES
                    or payload.get("memory_type")
                    in {"commitment", "open_task", "plan", "reminder"}
                    or cstatus_norm == "open"
                )
            )
            keep_unmatched = (
                identity in semantic_scores
                or (
                    for_injection
                    and (
                        behavior
                        or head.entry_id in fallback
                        or in_recent_durable
                    )
                )
                or (intent.active and intent.summary_like and not scheduled_mode)
                or is_open_scheduled
                # An explicit window that held no surviving record must not
                # strip behaviour/open follow-ups from the answer.
                or (temporal_fallback and (behavior or followup))
            )
            if (terms or for_injection) and not score and not keep_unmatched:
                if trace_out is not None:
                    trace_records.append(
                        {
                            "id": head.entry_id,
                            "generation": "legacy" if is_legacy else "native",
                            "revision": head.revision,
                            "score_components": {
                                "lexical": round(float(score), 6),
                                "semantic": round(float(sem_score), 6),
                                "mood_boost": 0.0,
                                "rerank": None,
                                "fused": None,
                            },
                            "kept": False,
                            "drop_reason": "unmatched",
                        }
                    )
                continue
            if (
                score > 0.0
                and not has_bigram
                and max_bigram_score > 0.0
                and not keep_unmatched
                and score < _SINGLE_CJK_ONLY_PRUNE_RATIO * max_bigram_score
            ):
                if trace_out is not None:
                    trace_records.append(
                        {
                            "id": head.entry_id,
                            "generation": "legacy" if is_legacy else "native",
                            "revision": head.revision,
                            "score_components": {
                                "lexical": round(float(score), 6),
                                "semantic": round(float(sem_score), 6),
                                "mood_boost": 0.0,
                                "rerank": None,
                                "fused": None,
                            },
                            "kept": False,
                            "drop_reason": "single_cjk_pruned",
                        }
                    )
                continue
            row_payload = (
                _memory_injection_projection(payload) if for_injection else payload
            )
            lex_score = score
            applied_boost = boost if has_bigram else 0.0
            if has_bigram:
                score += boost
            if for_injection:
                row_refs, ref_extra = _compact_injection_refs(refs)
            else:
                row_refs, ref_extra = refs, {}
            if trace_out is not None:
                entry_trace = {
                    "id": head.entry_id,
                    "generation": "legacy" if is_legacy else "native",
                    "revision": head.revision,
                    "score_components": {
                        "lexical": round(float(lex_score), 6),
                        "semantic": round(float(sem_score), 6),
                        "mood_boost": round(float(applied_boost), 6),
                        "rerank": None,
                        "fused": None,
                    },
                    "kept": True,
                    "drop_reason": None,
                }
                trace_records.append(entry_trace)
                trace_by_ident[identity] = entry_trace
            if for_injection:
                if is_open_scheduled:
                    rank_key = (3, score + sem_score + 2.0)
                elif score > 0.0 or sem_score > 0.0:
                    rank_key = (3, score + sem_score + (0.25 if behavior else 0.0))
                elif (
                    (intent.active and intent.summary_like and not scheduled_mode)
                    or head.entry_id in fallback
                ):
                    rank_key = (2, 0.0)
                elif in_recent_durable or (temporal_fallback and followup):
                    rank_key = (1, 0.0)
                else:
                    rank_key = (0, 0.0)
            else:
                rank_key = score + sem_score + (2.0 if is_open_scheduled else 0.0)
            source_occurred_on = None
            primary_time_basis = None
            if intent.active and identity in time_candidates:
                cand_ranges = time_candidates[identity][1]
                for interval in cand_ranges:
                    if interval.basis != "record_created" and 0 < interval.start < 253402214400:
                        source_occurred_on = (
                            datetime.fromtimestamp(interval.start, event_tz)
                            .date()
                            .isoformat()
                        )
                        primary_time_basis = interval.basis
                        break
            found.append(
                (
                    rank_key,
                    max(interval.start for interval in time_candidates[identity][1])
                    if intent.active
                    else (
                        original_ts
                        if original_ts is not None
                        else record.created_at
                    ),
                    {
                        "memory_id": head.entry_id,
                        "revision": head.revision,
                        **row_payload,
                        **({"behavior_key": behavior} if behavior else {}),
                        **({"continuity_key": followup} if followup else {}),
                        "source_refs": row_refs,
                        **ref_extra,
                        **(
                            {
                                "source_occurred_on": source_occurred_on,
                                "time_basis": primary_time_basis,
                            }
                            if source_occurred_on
                            else {}
                        ),
                        **(
                            {
                                "recorded_at": recorded,
                                "recorded_on": datetime.fromtimestamp(
                                    recorded, event_tz
                                )
                                .date()
                                .isoformat(),
                            }
                            if recorded is not None and 0 < recorded < 253402214400
                            else {}
                        ),
                        **(
                            {
                                "time_match": {
                                    "basis": list(
                                        dict.fromkeys(
                                            interval.basis
                                            for interval in time_candidates[
                                                identity
                                            ][1]
                                        )
                                    ),
                                    "window_start": intent.start_at,
                                    "window_end": intent.end_at,
                                }
                            }
                            if intent.active
                            else {}
                        ),
                    },
                )
            )
        found.sort(
            key=lambda item: (item[0], item[1], item[2]["memory_id"]), reverse=True
        )
        if for_injection:
            # Avoid spending either rerank slots or prompt budget on multiple
            # summaries/derived views of one fact. Keep every record available
            # for inspection.
            seen_origins = set()
            seen_curated_witnesses: set[tuple[str, str]] = set()
            lineage_roots_memo: dict[str, tuple[str, ...]] = {}
            distinct = []
            for item in found:
                row = item[2]
                ident = (row["memory_id"], row["revision"])
                if row.get("memory_type") == "self_utterance":
                    srefs = row.get("source_refs") or ()
                    if (
                        isinstance(srefs, list)
                        and len(srefs) == 1
                        and isinstance(srefs[0], Mapping)
                        and (srefs[0].get("message_id"), srefs[0].get("revision"))
                        in seen_curated_witnesses
                    ):
                        if trace_out is not None and ident in trace_by_ident:
                            trace_by_ident[ident]["kept"] = False
                            trace_by_ident[ident]["drop_reason"] = "same_source_fact"
                        continue
                o_key, deriv, row_legacy = origin_meta_by_ident.get(
                    ident, (None, None, False)
                )
                roots = _resolve_lineage_roots(
                    row["memory_id"], lineage_parents_by_id, memo=lineage_roots_memo
                )
                origins = _injection_origin(
                    row,
                    origin_key=o_key,
                    derivation=deriv,
                    lineage_roots=roots,
                    is_legacy=row_legacy,
                )
                if origins:
                    if isinstance(origins, tuple) and origins and isinstance(origins[0], tuple):
                        origin_keys = origins
                    else:
                        origin_keys = (origins,)
                    if any(key in seen_origins for key in origin_keys):
                        seen_origins.update(origin_keys)
                        if trace_out is not None and ident in trace_by_ident:
                            trace_by_ident[ident]["kept"] = False
                            trace_by_ident[ident]["drop_reason"] = "same_source_fact"
                        continue
                    seen_origins.update(origin_keys)
                if row.get("memory_type") != "self_utterance":
                    for ref in row.get("source_refs") or ():
                        if (
                            isinstance(ref, Mapping)
                            and isinstance(ref.get("message_id"), str)
                            and isinstance(ref.get("revision"), str)
                        ):
                            seen_curated_witnesses.add(
                                (ref["message_id"], ref["revision"])
                            )
                distinct.append(item)
            found = distinct
        rerankable = [
            item
            for item in found
            if item[2].get("visibility")
            not in {"shared_personal", CONTINUITY_VISIBILITY}
            and item[2].get("memory_type") not in LOCAL_CONTINUITY_TYPES
        ]
        checked_page = None
        rerank_awaited = False
        rerank_submitted_count = 0
        rerank_skip_reason = "none"
        rerank_outcome = "skipped"
        rerank_adopted_count = 0
        raw_rerank: dict[tuple[str, int], float] = {}
        if (
            query.strip()
            and len(rerankable) > 1
            and vectors is not None
            and (rerank_route := vectors._route("rerank")) is not None
        ):
            configuration = self.authority.context.companion_configuration.get(
                "memory", {}
            ).get("retrieval", {})
            multiplier = configuration.get("rerank_candidate_multiplier", 5)
            ceiling = configuration.get("rerank_candidate_limit", 32)
            if (
                type(multiplier) is not int
                or multiplier < 1
                or type(ceiling) is not int
                or ceiling < 1
            ):
                raise ValueError("Invalid configured rerank candidate limits")
            candidates = rerankable[: min(ceiling, policy.limit * multiplier)]
            rerank_submitted_count = len(candidates)
            if not intent.active and as_of_ts is None:
                verified_candidate_ids = {
                    (item[2]["memory_id"], item[2]["revision"]) for item in rerankable
                }
            if intent.active or note_owner is not None:
                numeric_candidates = {
                    (item[2]["memory_id"], item[2]["revision"]) for item in candidates
                }
            provider_timeout_ms = rerank_route[2]
            rerank_timeout = (
                provider_timeout_ms / 1000 + CHAT_RERANK_PREPARATION_TIMEOUT
                if for_injection
                and event.get_extra("companion_technical_wake") is None
                and provider_timeout_ms
                else None
            )
            gate = None
            try:
                # The provider timeout starts after authorization and intent admission.
                # Keep time for the local ranking and fresh source checks if those stall.
                if for_injection:
                    # The adapter already bounds network time. Charge admission
                    # and final validation to the same chat deadline, rather than
                    # cancelling an acknowledged result at network timeout + 2s.
                    rerank_timeout = _optional_ranking_timeout(
                        None if _recall_deadline.get() is not None else rerank_timeout,
                        rerank=True,
                    )
                    if track_timing and rerank_timeout is not None:
                        try:
                            timing.record_counter(
                                "rerank_gate_remaining_ms", round(rerank_timeout * 1000)
                            )
                        except Exception:
                            pass
                    if rerank_timeout == 0:
                        rerank_skip_reason = "budget_exhausted_pre_call"
                        rerank_outcome = "timeout_pre_call"
                        raise TimeoutError
                rerank_awaited = True
                async with asyncio.timeout(rerank_timeout) as gate:
                    scores = await vectors.rerank(
                        event,
                        query,
                        [_rerank_document_text(item[2]) for item in candidates],
                        top_n=min(len(candidates), policy.limit),
                        **(
                            {"authorize": numeric_authorize}
                            if numeric_authorize is not None
                            else {}
                        ),
                    )
                rerank_outcome = "adopted" if scores else "empty"
            except NumericPreparationPermissionChanged:
                scores = None
                rerank_outcome = "permission_changed"
            except Exception as exc:
                if consumer_authorize is not None and not await consumer_authorize():
                    raise ValueError(
                        "Memory consumer changed during retrieval"
                    ) from exc
                scores = None
                if rerank_outcome == "skipped":
                    rerank_outcome = (
                        "timeout_budget"
                        if gate is not None and gate.expired()
                        else "timeout_provider"
                        if isinstance(exc, TimeoutError)
                        else "error"
                    )
                logger.warning(
                    "Configured memory rerank unavailable (%s)", type(exc).__name__
                )
            if scores:
                raw_rerank = {
                    (
                        candidates[index][2]["memory_id"],
                        candidates[index][2]["revision"],
                    ): float(score)
                    for index, score in scores
                    if 0 <= index < len(candidates)
                }
                rerank_adopted_count = len(raw_rerank)
                rerank_order = {
                    ident: pos
                    for pos, (ident, _score) in enumerate(
                        sorted(raw_rerank.items(), key=lambda pair: pair[1], reverse=True),
                        start=1,
                    )
                }
                base_order = {
                    (item[2]["memory_id"], item[2]["revision"]): pos
                    for pos, item in enumerate(rerankable, start=1)
                }
                event_sender = event.get_sender_id() if callable(getattr(event, "get_sender_id", None)) else None
                rrf_k = 10.0
                fused_scores: dict[tuple[str, int], float] = {}
                for item in rerankable:
                    row = item[2]
                    ident = (row["memory_id"], row["revision"])
                    b_rank = base_order[ident]
                    base_rrf = 1.0 / (rrf_k + b_rank)
                    r_rank = rerank_order.get(ident)
                    rerank_rrf = (1.0 / (rrf_k + r_rank)) if r_rank is not None else 0.0
                    # Blend base rank with rerank rank, then apply type/legacy/subject/reality
                    # protections so raw rerank scores cannot obliterate structured guards.
                    prot = _MEMORY_TYPE_QUALITY_WEIGHTS.get(row.get("memory_type"), 1.0)
                    if legacy_flags_by_ident.get(ident, False):
                        prot *= 0.7
                    if is_non_firsthand_reality(row):
                        prot *= 0.75
                    if (
                        isinstance(event_sender, str)
                        and event_sender
                        and row.get("subject_id") == event_sender
                    ):
                        prot *= 1.1
                    fused = (0.45 * base_rrf + 0.55 * rerank_rrf) * prot
                    fused_scores[ident] = fused
                    if trace_out is not None and ident in trace_by_ident:
                        sc = trace_by_ident[ident]["score_components"]
                        sc["rerank"] = (
                            round(raw_rerank[ident], 6)
                            if ident in raw_rerank
                            else None
                        )
                        sc["fused"] = round(fused, 6)
                rerankable.sort(
                    key=lambda item: (
                        fused_scores.get(
                            (item[2]["memory_id"], item[2]["revision"]), 0.0
                        ),
                        item[1],
                        item[2]["memory_id"],
                    ),
                    reverse=True,
                )
                ranked = iter(rerankable)
                found = [
                    item
                    if item[2].get("visibility")
                    in {"shared_personal", CONTINUITY_VISIBILITY}
                    or item[2].get("memory_type") in LOCAL_CONTINUITY_TYPES
                    else next(ranked)
                    for item in found
                ]
            # Even pre-call expiry may await the consumer before falling back.
            post_rerank_reusable = (
                for_injection
                and not intent.active
                and as_of_ts is None
                and policy is not None
                and policy.enabled
                and records_stamp is not None
                and records_config_snap is not None
                and self.authority.domain(event) == temporal_domain
                and (consumer_authorize is None or await consumer_authorize())
                and self.authority.domain(event) == temporal_domain
                and _policy_config_snapshot() == records_config_snap
                and _authority_stamp_matches(self.authority.database, records_stamp)
                and _legacy_time_bounds_still_valid(
                    check_for_injection=for_injection
                )
            )
            if post_rerank_reusable:
                checked_page = _ranked_memory_page(found, policy, for_injection=True)
            else:
                async with self.authority.database.get_db() as session:
                    await session.execute(text("BEGIN"))
                    policy = await memory_read_policy(
                        self.authority.context,
                        session,
                        event,
                        limit=limit,
                        for_injection=for_injection,
                        for_tool=for_tool,
                    )
                    if not policy.enabled:
                        return []

                    self.authority.sources.share_source_validation_rows(session)

                    async def current_ids(rows):
                        rechecked = await self._recall_records(
                            session,
                            event,
                            local_entry_ids={row["memory_id"] for row in rows},
                            terms=terms,
                            recent=for_injection,
                            for_injection=for_injection,
                        )
                        if as_of_ts is not None:
                            return {head.entry_id for head, *_ in rechecked}
                        return {(head.entry_id, head.revision) for head, *_ in rechecked}

                    if for_injection and not intent.active and as_of_ts is None:
                        page = _ranked_memory_page(found, policy, for_injection=True)
                        # If every row in the page is still current, filtering other
                        # candidates cannot change the selected page or its order.
                        if not page or {
                            (row["memory_id"], row["revision"]) for row in page
                        } <= await current_ids(page):
                            checked_page = page
                    if checked_page is None:
                        allowed = await current_ids(item[2] for item in found)
                        kept_after_recheck = []
                        for item in found:
                            ident = (item[2]["memory_id"], item[2]["revision"])
                            is_ok = (
                                item[2]["memory_id"] in allowed
                                if as_of_ts is not None
                                else ident in allowed
                            )
                            if is_ok:
                                kept_after_recheck.append(item)
                            elif trace_out is not None and ident in trace_by_ident:
                                trace_by_ident[ident]["kept"] = False
                                trace_by_ident[ident]["drop_reason"] = (
                                    "post_rerank_unauthorized"
                                )
                        found = kept_after_recheck
        else:
            if len(rerankable) <= 1:
                rerank_skip_reason = "lt_2_candidates"
            else:
                rerank_skip_reason = "disabled_or_no_route"
        if intent.active:
            # Candidate selection and source withdrawal can interleave even without ranking.
            async with self.authority.database.get_db() as session:
                await session.execute(text("BEGIN"))
                self.authority.sources.share_source_validation_rows(session)
                policy = await memory_read_policy(
                    self.authority.context,
                    session,
                    event,
                    limit=limit,
                    for_injection=for_injection,
                    for_tool=for_tool,
                )
                if not policy.enabled:
                    return []
                # Recheck native candidates in a fresh transaction. Preserve
                # full projection semantics for as-of and cross-window rows.
                candidates = {
                    (item[2]["memory_id"], item[2]["revision"]) for item in found
                }
                local_only = (
                    as_of_ts is None
                    and candidates
                    and all(
                        ident in time_candidates
                        and getattr(time_candidates[ident][0][0], "domain", None)
                        == temporal_domain
                        and getattr(time_candidates[ident][0][0], "kind", None)
                        == "memory"
                        for ident in candidates
                    )
                )
                current = await self._temporal_records(
                    session,
                    event,
                    intent,
                    tz=event_tz,
                    entry_ids={eid for eid, _ in candidates} if local_only else None,
                )
            kept_temporal = []
            for item in found:
                ident = (item[2]["memory_id"], item[2]["revision"])
                if ident in current or (
                    as_of_ts is not None
                    and any(entry_id == ident[0] for entry_id, _ in current)
                ):
                    kept_temporal.append(item)
                elif trace_out is not None and ident in trace_by_ident:
                    trace_by_ident[ident]["kept"] = False
                    trace_by_ident[ident]["drop_reason"] = "temporal_recheck_dropped"
            found = kept_temporal
            if len(intent.windows) >= 2 and len(found) > 1:
                # Fair multi-window quota: guarantee each non-empty discrete window
                # at least one top-ranked representative before filling remaining slots.
                win_bounds = [
                    (timestamp(w_start), timestamp(w_end))
                    for w_start, w_end in intent.windows
                ]
                buckets: dict[int, list] = {idx: [] for idx in range(len(win_bounds))}
                for item in found:
                    ident = (item[2]["memory_id"], item[2]["revision"])
                    ranges = current.get(ident, (None, ()))[1]
                    for w_idx, (ws, we) in enumerate(win_bounds):
                        if (
                            ws is not None
                            and we is not None
                            and any(r.start < we and r.end > ws for r in ranges)
                        ):
                            buckets[w_idx].append(item)
                fair_ordered = []
                seen_idents: set[tuple] = set()
                for w_idx in range(len(win_bounds)):
                    for item in buckets[w_idx]:
                        ident = (item[2]["memory_id"], item[2]["revision"])
                        if ident not in seen_idents:
                            seen_idents.add(ident)
                            fair_ordered.append(item)
                            break
                for item in found:
                    ident = (item[2]["memory_id"], item[2]["revision"])
                    if ident not in seen_idents:
                        seen_idents.add(ident)
                        fair_ordered.append(item)
                found = fair_ordered
        selected = (
            checked_page
            if checked_page is not None
            else _ranked_memory_page(found, policy, for_injection=for_injection)
        )
        if trace_out is not None:
            selected_idents = {
                (row["memory_id"], row["revision"]) for row in selected
            }
            for item in found:
                ident = (item[2]["memory_id"], item[2]["revision"])
                if ident not in selected_idents and ident in trace_by_ident:
                    trace_by_ident[ident]["kept"] = False
                    trace_by_ident[ident]["drop_reason"] = "budget_or_limit"
        excluded_days = set(getattr(intent, "excluded_days", ()) or ())
        if excluded_days and not intent.active and selected:
            filtered_selected = []
            for item in selected:
                item_days: set[str] = set()
                for key in ("source_occurred_on", "occurred_at", "recorded_on"):
                    raw_val = item.get(key)
                    if isinstance(raw_val, str) and len(raw_val) >= 10 and raw_val[4] == "-" and raw_val[7] == "-":
                        item_days.add(raw_val[:10])
                    else:
                        ts_val = timestamp(raw_val)
                        if ts_val is not None:
                            item_days.add(datetime.fromtimestamp(ts_val, event_tz).date().isoformat())
                if item_days and item_days.issubset(excluded_days):
                    ident = (item["memory_id"], item["revision"])
                    if trace_out is not None and ident in trace_by_ident:
                        trace_by_ident[ident]["kept"] = False
                        trace_by_ident[ident]["drop_reason"] = "excluded_day"
                    continue
                filtered_selected.append(item)
            selected = filtered_selected
        window_coverage: list[dict[str, object]] = []
        if intent.active and len(intent.windows) >= 2:
            w_labels = getattr(intent, "window_labels", ()) or ()
            for w_idx, (ws_iso, we_iso) in enumerate(intent.windows):
                ws = timestamp(ws_iso)
                we = timestamp(we_iso)
                w_lbl = (
                    str(w_labels[w_idx])
                    if w_idx < len(w_labels) and w_labels[w_idx]
                    else (ws_iso[:10] if isinstance(ws_iso, str) else f"window_{w_idx}")
                )
                cnt = 0
                if ws is not None and we is not None:
                    for item in selected:
                        ident = (item.get("memory_id"), item.get("revision"))
                        ranges = (
                            current.get(ident, (None, ()))[1]
                            if "current" in locals() and isinstance(current, Mapping)
                            else ()
                        )
                        if any(r.start < we and r.end > ws for r in ranges):
                            cnt += 1
                window_coverage.append(
                    {
                        "label": w_lbl,
                        "start_at": ws_iso,
                        "end_at": we_iso,
                        "status": "hit" if cnt > 0 else "empty_verified_scope",
                        "count": cnt,
                    }
                )
        if callable(set_extra_fn):
            set_extra_fn("_companion_last_recall_windows", window_coverage)
            if intent.active:
                has_empty_win = any(w["count"] == 0 for w in window_coverage)
                if not selected:
                    cov = "empty_verified_scope"
                elif has_empty_win:
                    cov = "partial_empty_verified_scope"
                else:
                    cov = "hit"
                set_extra_fn("_companion_last_recall_coverage", cov)
            else:
                set_extra_fn("_companion_last_recall_coverage", "hit" if selected else "empty")
        if consumer_authorize is not None and not await consumer_authorize():
            raise ValueError("Memory consumer changed before result consumption")
        if intent.active and self.authority.domain(event) != temporal_domain:
            raise ValueError("Temporal memory consumer changed before return")
        if local_basic and (
            self.authority.domain(event) != temporal_domain
            or event.get_sender_id() != local_actor
        ):
            raise ValueError("Memory consumer changed before result consumption")
        if track_timing:
            try:
                recall_end_ns = time.monotonic_ns()
                timing.mark("t_recall_end")
                rerank_selected = frozenset(
                    key
                    for row in selected
                    if (key := (row.get("memory_id"), row.get("revision")))
                    in raw_rerank
                )
                semantic_selected_count = sum(
                    1
                    for row in selected
                    if (row.get("memory_id"), row.get("revision")) in semantic_scores
                )
                if for_injection and callable(set_extra_fn):
                    # Keep revision keys on the event only. Reference issuance and
                    # final provider projection can still discard this entire page.
                    set_extra_fn("_companion_rerank_selection", rerank_selected)
                timing.record_span_duration(
                    "memory_recall_detail",
                    recall_t0_ns,
                    recall_end_ns,
                    hit_path=rerank_outcome,
                    counts={
                        "intent_active": int(bool(intent.active)),
                        "rerank_eligible": len(rerankable),
                        "rerank_submitted": rerank_submitted_count,
                        "rerank_entered": int(rerank_awaited),
                        "rerank_adopted": rerank_adopted_count,
                        "rerank_selected": len(rerank_selected),
                        "semantic_attempted": int(semantic_attempted),
                        "semantic_outcome": semantic_outcome,
                        "semantic_scores_used": len(semantic_scores),
                        "semantic_selected": semantic_selected_count,
                        "selected": len(selected),
                        "skip_reason": rerank_skip_reason,
                    },
                )
                timing.record_counter("rerank_eligible_count", len(rerankable))
                timing.record_counter("rerank_submitted_count", rerank_submitted_count)
                timing.record_counter("rerank_adopted_count", rerank_adopted_count)
                timing.record_counter("rerank_adopted", 1 if raw_rerank else 0)
                timing.record_counter("rerank_selected", len(rerank_selected))
                timing.record_counter("semantic_attempted", int(semantic_attempted))
                timing.record_counter("semantic_scores_used", len(semantic_scores))
                timing.record_counter("semantic_selected", semantic_selected_count)
            except Exception:
                pass
        if trace_out is not None:
            trace_out.extend(trace_records)
        return selected

    async def read_revision_history(self, event, identity, *, as_of=None):
        """Read authorized revision history for an entry without bypassing revocation.

        Enables callers to contrast earliest vs latest claims or inspect what was
        known ``as_of`` time T1 vs current corrected understanding at T2, while
        strictly honoring current head authorization and privacy/retraction barriers.
        """
        self.authority.domain(event)
        if not isinstance(identity, str) or not identity:
            raise ValueError("Invalid memory citation")
        as_of_ts = None
        if as_of is not None:
            as_of_ts = timestamp(as_of)
            if as_of_ts is None:
                raise ValueError("Invalid as_of timestamp")
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN"))
            policy = await memory_read_policy(
                self.authority.context,
                session,
                event,
                limit=1,
                for_injection=False,
                for_tool=True,
            )
            if not policy.enabled:
                return {"state": "disabled"}
            rows = await self._recall_records(session, event, entry_id=identity)
            if not rows:
                return {"state": "unavailable"}
            head = rows[0][0]
            entries = await self._authorized_revision_entries(
                session, event, head, for_injection=False
            )
            if not entries:
                return {"state": "unavailable"}
            projected = []
            for rev_row, rev_payload, rev_refs in entries:
                eff_ts = _epistemic_effective_ts(rev_payload, rev_row.created_at)
                projected.append(
                    {
                        "memory_id": head.entry_id,
                        "revision": rev_row.revision,
                        "created_at": rev_row.created_at,
                        "effective_at": eff_ts,
                        **memory_projection(rev_payload),
                        "source_refs": rev_refs,
                    }
                )
            result = {
                "state": "available",
                "memory_id": head.entry_id,
                "current_revision": head.revision,
                "revisions": projected,
                "earliest": projected[0],
                "latest": projected[-1],
            }
            if as_of_ts is not None:
                as_of_revisions = [
                    item
                    for item in projected
                    if item["effective_at"] is not None
                    and item["effective_at"] <= as_of_ts
                ]
                result["as_of"] = as_of_ts
                result["as_of_revisions"] = as_of_revisions
                result["as_of_revision"] = (
                    as_of_revisions[-1] if as_of_revisions else None
                )
            return result

    async def read(self, event, identity, *, expected_revision=None):
        """Read a complete current memory by exact ID under fresh host authority.

        Args:
            event: Actual host-selected persona and physical window.
            identity: An exact memory citation, never an account or persona selector.
            expected_revision: Optional citation revision; stale content is not substituted.

        Returns:
            Available full interpretation, stale citation, or unavailable without
            leaking whether another account/persona/window has that identifier.

        Raises:
            ValueError: The citation has an invalid shape.
        """
        self.authority.domain(event)
        if (
            not isinstance(identity, str)
            or not identity
            or (
                expected_revision is not None
                and (type(expected_revision) is not int or expected_revision < 1)
            )
        ):
            raise ValueError("Invalid memory citation")
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN"))
            policy = await memory_read_policy(
                self.authority.context,
                session,
                event,
                limit=1,
                for_injection=False,
                for_tool=True,
            )
            if not policy.enabled:
                return {"state": "disabled"}
            rows = await self._recall_records(session, event, entry_id=identity)
            if not rows:
                return {"state": "unavailable"}
            head, _record, payload, refs = rows[0]
            if expected_revision is not None and head.revision != expected_revision:
                return {"state": "stale", "revision": head.revision}
            return {
                "state": "available",
                "memory": {
                    "memory_id": head.entry_id,
                    "revision": head.revision,
                    **memory_projection(payload),
                    "source_refs": refs,
                },
            }
