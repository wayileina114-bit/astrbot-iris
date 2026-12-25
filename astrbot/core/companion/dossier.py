"""Structured five-section person and group dossiers with view-time state decay."""

import copy
import hashlib
import json
import re
import time
from collections.abc import Mapping
from datetime import date, datetime

from astrbot.core.db.po import CompanionHead, CompanionRevision

from .read_cache import CompanionReadCache, ScopeKey
from .settings import capability_enabled, configured_flag, memory_scope_enabled

PERSON_SECTIONS = (
    "他是谁",
    "怎么相处",
    "重要的事",
    "最近的状态",
    "进行中的事",
)
PERSON_STABLE_SECTIONS = ("他是谁", "怎么相处", "重要的事")

GROUP_SECTIONS = (
    "这个群是什么",
    "相处与规矩",
    "重要的事",
    "最近的状态",
    "进行中的事",
)
GROUP_STABLE_SECTIONS = ("这个群是什么", "相处与规矩", "重要的事")

TRANSIENT_SECTION = "最近的状态"
TRANSIENT_ALIASES = frozenset({"最近的状态", "最近状态", "近况"})
ONGOING_SECTION = "进行中的事"

_HEADING_RE = re.compile(r"^\s*##\s+(.+?)\s*$")
_ISO_DATE_ITEM_RE = re.compile(
    r"^(\s*[-*•]\s*)(\d{4})-(\d{1,2})-(\d{1,2})(\s*[：:]\s*|\s+|(?=[~～—–-]\s*\d{4}-\d{1,2}-\d{1,2}))(.*)$"
)
_MD_DATE_ITEM_RE = re.compile(r"^(\s*[-*•]\s*)(\d{1,2})/(\d{1,2})(\s*[：:]\s*)(.*)$")
_AGE_TAG_RE = re.compile(r"\s*[（(](?:今天|昨天|\d+天前)[）)]\s*$")
_ONGOING_END_DATE_RE = re.compile(
    r"^(?:\s*(?:\d{1,2}[:：]\d{2}|[早上午晚凌晨]+\s*\d{1,2}[:：]\d{2}|[（(][^）)\n]{1,12}[）)])\s*)*(?:至|到|[~～—–-])\s*(\d{4})-(\d{1,2})-(\d{1,2})\b"
)
_PLACEHOLDER_RE = re.compile(r"^\s*[-*•]?\s*(?:暂无|无|none)\s*$", re.IGNORECASE)


def canonical_heading(heading: str) -> str:
    cleaned = heading.strip()
    if cleaned in TRANSIENT_ALIASES:
        return TRANSIENT_SECTION
    return cleaned


def parse_dossier_sections(content: str) -> list[tuple[str, list[str]]]:
    """Parse top-level ## sections while preserving line order inside each section."""
    sections: list[tuple[str, list[str]]] = []
    current_title: str | None = None
    current_lines: list[str] = []
    for line in content.splitlines():
        match = _HEADING_RE.match(line)
        if match:
            if current_title is not None:
                sections.append((current_title, current_lines))
            current_title = canonical_heading(match.group(1))
            current_lines = []
        elif current_title is not None:
            current_lines.append(line)
    if current_title is not None:
        sections.append((current_title, current_lines))
    return sections


def validate_dossier_structure(content: str, *, scope_kind: str) -> tuple[bool, str]:
    """Require all five canonical headings for a person or group dossier."""
    required = GROUP_SECTIONS if scope_kind == "group" else PERSON_SECTIONS
    parsed = parse_dossier_sections(content)
    seen = [title for title, _ in parsed]
    missing = [title for title in required if title not in seen]
    if missing:
        return False, f"missing_sections:{','.join(missing)}"
    return True, "ok"


def _resolve_reference_date(today: date | str | None) -> date:
    if isinstance(today, date) and not isinstance(today, datetime):
        return today
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, str) and today.strip():
        return date.fromisoformat(today.strip()[:10])
    return datetime.now().astimezone().date()


def _parse_entry_date(line: str, ref_date: date) -> tuple[date | None, str]:
    """Extract date from a transient-state bullet, handling MM/DD year rollover."""
    iso_match = _ISO_DATE_ITEM_RE.match(line)
    if iso_match:
        prefix, year_s, month_s, day_s, sep, rest = iso_match.groups()
        try:
            parsed = date(int(year_s), int(month_s), int(day_s))
        except ValueError:
            return None, line
        clean_rest = _AGE_TAG_RE.sub("", rest).strip()
        return parsed, f"{prefix}{parsed.isoformat()}{sep}{clean_rest}"
    md_match = _MD_DATE_ITEM_RE.match(line)
    if md_match:
        prefix, month_s, day_s, sep, rest = md_match.groups()
        month, day_num = int(month_s), int(day_s)
        try:
            candidate = date(ref_date.year, month, day_num)
        except ValueError:
            if month == 2 and day_num == 29:
                try:
                    candidate = date(ref_date.year - 1, month, day_num)
                except ValueError:
                    return None, line
            else:
                return None, line
        if (candidate - ref_date).days > 7:
            try:
                candidate = date(ref_date.year - 1, month, day_num)
            except ValueError:
                return None, line
        clean_rest = _AGE_TAG_RE.sub("", rest).strip()
        return candidate, f"{prefix}{month:02d}/{day_num:02d}{sep}{clean_rest}"
    return None, line


def _relative_age_label(age_days: int) -> str:
    if age_days <= 0:
        return "今天"
    if age_days == 1:
        return "昨天"
    return f"{age_days}天前"


def _parse_ongoing_end_date(line: str, start_date: date) -> date | None:
    """Extract an explicit finite end date after a dated ongoing-item prefix."""
    iso_match = _ISO_DATE_ITEM_RE.match(line)
    if not iso_match:
        return None
    rest = iso_match.group(6)
    end_match = _ONGOING_END_DATE_RE.match(rest)
    if not end_match:
        return None
    year_s, month_s, day_s = end_match.groups()
    try:
        end_date = date(int(year_s), int(month_s), int(day_s))
    except ValueError:
        return None
    if end_date < start_date:
        return None
    return end_date


def _project_ongoing_section(content: str, *, ref_date: date) -> str:
    """Attach age labels and hide past-ended finite ranges in '进行中的事' at view time."""
    sections = parse_dossier_sections(content)
    if not sections:
        return content.strip()
    rendered_blocks: list[str] = []
    for title, lines in sections:
        if title != ONGOING_SECTION:
            body = "\n".join(lines).strip()
            rendered_blocks.append(f"## {title}\n{body}" if body else f"## {title}")
            continue
        kept: list[str] = []
        for raw_line in lines:
            if not raw_line.strip():
                continue
            entry_date, normalized = _parse_entry_date(raw_line, ref_date)
            if entry_date is None:
                kept.append(raw_line)
                continue
            end_date = _parse_ongoing_end_date(normalized, entry_date)
            if end_date is not None and end_date < ref_date:
                continue
            age_days = (ref_date - entry_date).days
            if age_days >= 0:
                kept.append(f"{normalized}（{_relative_age_label(age_days)}）")
            else:
                kept.append(normalized)
        meaningful = [line for line in kept if not _PLACEHOLDER_RE.match(line)]
        body = "\n".join(meaningful) if meaningful else "- 暂无"
        rendered_blocks.append(f"## {title}\n{body}")
    return "\n\n".join(rendered_blocks)


def prune_transient_states(
    content: str, *, today: date | str | None = None, max_age_days: int = 7
) -> tuple[str, int]:
    """Filter expired dated bullets from '最近的状态' for view-time projection only.

    The stored mother copy is never modified. Undated lines are preserved intact.
    """
    ref_date = _resolve_reference_date(today)
    sections = parse_dossier_sections(content)
    if not sections:
        return content.strip(), 0
    pruned_count = 0
    rendered_blocks: list[str] = []
    for title, lines in sections:
        if title != TRANSIENT_SECTION:
            body = "\n".join(lines).strip()
            rendered_blocks.append(f"## {title}\n{body}" if body else f"## {title}")
            continue
        dated: list[tuple[date, str]] = []
        undated: list[str] = []
        for raw_line in lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            entry_date, normalized = _parse_entry_date(raw_line, ref_date)
            if entry_date is None:
                undated.append(raw_line)
                continue
            age_days = (ref_date - entry_date).days
            if age_days > max_age_days:
                pruned_count += 1
                continue
            dated.append(
                (entry_date, f"{normalized}（{_relative_age_label(age_days)}）")
            )
        dated.sort(key=lambda item: item[0], reverse=True)
        kept = [line for _, line in dated]
        kept.extend(undated)
        meaningful = [line for line in kept if not _PLACEHOLDER_RE.match(line)]
        body = "\n".join(meaningful) if meaningful else "- 暂无"
        rendered_blocks.append(f"## {title}\n{body}")
    return "\n\n".join(rendered_blocks), pruned_count


def _allocate_section_budgets(
    section_lengths: list[int], min_lengths: list[int], pool: int
) -> list[int]:
    """Distribute character budget via water-filling so short sections lend surplus."""
    count = len(section_lengths)
    if count == 0:
        return []
    if sum(section_lengths) <= pool:
        return list(section_lengths)
    budgets = list(min_lengths)
    remaining_pool = max(0, pool - sum(budgets))
    active = [i for i in range(count) if section_lengths[i] > budgets[i]]
    while active and remaining_pool > 0:
        fair = remaining_pool // len(active)
        if fair == 0:
            for idx in active:
                if remaining_pool <= 0:
                    break
                budgets[idx] += 1
                remaining_pool -= 1
            break
        progressed = False
        still_active: list[int] = []
        for idx in active:
            need = section_lengths[idx] - budgets[idx]
            if need <= fair:
                budgets[idx] = section_lengths[idx]
                remaining_pool -= need
                progressed = True
            else:
                still_active.append(idx)
        if not progressed:
            share, extra = divmod(remaining_pool, len(active))
            for pos, idx in enumerate(active):
                budgets[idx] += share + (1 if pos < extra else 0)
            remaining_pool = 0
            break
        active = still_active
    return budgets


def _trim_section_lines(
    lines: list[str],
    body_budget: int,
    *,
    ref_date: date,
    newest_first: bool,
) -> list[str]:
    """Trim section lines within body_budget, keeping newest dated bullets when requested."""
    non_empty = [line for line in lines if line.strip()]
    if not non_empty or body_budget <= 0:
        return []
    suffix = "…"
    if not newest_first:
        trimmed: list[str] = []
        used = 0
        for line in non_empty:
            addition = len(line) + (1 if trimmed else 0)
            if used + addition <= body_budget:
                trimmed.append(line)
                used += addition
            else:
                remaining = body_budget - used - (1 if trimmed else 0)
                if remaining > 12:
                    trimmed.append(line[: remaining - len(suffix)].rstrip() + suffix)
                elif trimmed and remaining >= len(suffix):
                    trimmed.append(suffix)
                break
        return trimmed

    scored = []
    for idx, line in enumerate(non_empty):
        entry_date, _ = _parse_entry_date(line, ref_date)
        scored.append((entry_date is not None, entry_date or date.min, idx, line))
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)

    marker_reserve = len(suffix) + 1
    effective_budget = max(0, body_budget - marker_reserve)
    picked: list[tuple[int, str]] = []
    used = 0
    for _, _, idx, line in scored:
        addition = len(line) + (1 if picked else 0)
        if used + addition <= effective_budget:
            picked.append((idx, line))
            used += addition
    if not picked:
        newest_line = scored[0][3]
        keep = max(1, body_budget - len(suffix))
        return [newest_line[:keep].rstrip() + suffix]
    picked.sort(key=lambda item: item[0])
    result = [line for _, line in picked]
    if len(picked) < len(non_empty):
        if used + marker_reserve <= body_budget:
            result.insert(0, suffix)
    return result


def project_dossier_for_injection(
    content: str,
    *,
    today: date | str | None = None,
    max_age_days: int = 7,
    max_chars: int = 2400,
) -> tuple[str, int, bool]:
    """Build a bounded injected view while preserving all section headings."""
    ref_date = _resolve_reference_date(today)
    pruned, expired_count = prune_transient_states(
        content, today=today, max_age_days=max_age_days
    )
    pruned = _project_ongoing_section(pruned, ref_date=ref_date)
    if max_chars <= 0:
        return "", expired_count, bool(pruned)
    if len(pruned) <= max_chars:
        return pruned, expired_count, False
    sections = parse_dossier_sections(pruned)
    if not sections:
        marker = "\n……（部分已略，可调工具读取完整母本）"
        keep = max(0, max_chars - len(marker))
        return pruned[:keep].rstrip() + marker, expired_count, True
    raw_blocks: list[tuple[str, str, list[str], str]] = []
    for title, lines in sections:
        heading = f"## {title}"
        body = "\n".join(line for line in lines if line.strip()).strip()
        block = f"{heading}\n{body}" if body else heading
        raw_blocks.append((title, heading, lines, block))
    separator_chars = 2 * max(0, len(raw_blocks) - 1)
    pool = max(0, max_chars - separator_chars)
    budgets = _allocate_section_budgets(
        [len(item[3]) for item in raw_blocks],
        [len(item[1]) for item in raw_blocks],
        pool,
    )
    parts: list[str] = []
    for (title, heading, lines, block), section_budget in zip(raw_blocks, budgets):
        if len(block) > section_budget:
            body_budget = max(0, section_budget - len(heading) - 1)
            trimmed_lines = _trim_section_lines(
                lines,
                body_budget,
                ref_date=ref_date,
                newest_first=(title in {TRANSIENT_SECTION, ONGOING_SECTION}),
            )
            block = (
                f"{heading}\n" + "\n".join(trimmed_lines) if trimmed_lines else heading
            )
        parts.append(block)
    combined = "\n\n".join(parts)
    if len(combined) > max_chars:
        marker = "\n……"
        combined = combined[: max(0, max_chars - len(marker))].rstrip() + marker
    return combined, expired_count, True


def _stable_section_chars(content: str, *, scope_kind: str) -> int:
    stable = GROUP_STABLE_SECTIONS if scope_kind == "group" else PERSON_STABLE_SECTIONS
    total = 0
    for title, lines in parse_dossier_sections(content):
        if title in stable:
            for line in lines:
                stripped = line.strip()
                if stripped and not _PLACEHOLDER_RE.match(stripped):
                    total += len(stripped)
    return total


class DossierService:
    """Maintain per-person and per-group five-section dossiers under host authority."""

    KIND = "companion_dossier"

    def __init__(self, authority):
        self.authority = authority
        self._read_cache = CompanionReadCache()

    def _policy(self, for_injection: bool):
        configuration = getattr(self.authority.context, "companion_configuration", {})
        if not isinstance(configuration, Mapping):
            raise ValueError("Original dossier configuration is unavailable")
        memory = configuration.get("memory", {})
        if not isinstance(memory, Mapping):
            raise ValueError("Original dossier configuration is unavailable")
        dossier = memory.get("dossier", {})
        if dossier is None:
            dossier = {}
        if not isinstance(dossier, Mapping):
            raise ValueError("Original dossier configuration is unavailable")
        enabled_flag = (
            configured_flag(memory, "dossier", "enabled")
            if "enabled" in dossier
            else True
        )
        active = capability_enabled(configuration, "memory") and enabled_flag
        if for_injection:
            active = active and configured_flag(memory, "memory_injection", "enabled")
        try:
            max_chars = max(500, int(dossier.get("max_chars", 6000)))
            inject_max_chars = max(200, int(dossier.get("inject_max_chars", 2400)))
            state_max_age_days = max(1, int(dossier.get("state_max_age_days", 7)))
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("Invalid configured dossier limits") from error
        if "llm_management_enabled" in dossier:
            llm_manage = configured_flag(memory, "dossier", "llm_management_enabled")
        else:
            llm_manage = configured_flag(
                memory, "core_memory", "llm_management_enabled"
            )
        return active, max_chars, inject_max_chars, state_max_age_days, llm_manage

    def _resolve_identity(self, domain, content):
        """Project only explicit subject claims contradicted by the active account."""
        from .diary import _owner_ids_from_config

        owners = _owner_ids_from_config(
            getattr(self.authority.context, "companion_configuration", {})
        )
        if not owners:
            return content
        try:
            parts = json.loads(domain)
        except (ValueError, TypeError):
            return content
        if (
            not isinstance(parts, list)
            or len(parts) != 6
            or parts[0] != "aiocqhttp"
            or parts[4] != "FriendMessage"
        ):
            return content
        target = parts[-1]
        if (
            not isinstance(target, str)
            or not target.isascii()
            or not target.isdecimal()
            or target in owners
            or target == parts[2]
        ):
            return content
        pattern = (
            rf"(?m)^([ \t]*[-*][ \t]*[^\n，。！？“”「」:：,()（）]{{1,64}}[（(]{target}[）)])"
            r"[，,][ \t]*是(我|“[^”\r\n]{1,64}”|「[^」\r\n]{1,64}」)的(?:唯一)?主人(?=[。！.!，,；;\r]|$)"
        )

        def resolve(match):
            label = match[2].strip("“”「」").strip()
            persona = str(parts[3]).strip()
            if label != "我" and not (
                persona
                and (
                    label.casefold() == persona.casefold()
                    or re.fullmatch(
                        r"[^()（）]+[（(]" + re.escape(persona) + r"[)）]", label, re.I
                    )
                )
            ):
                return match[0]
            return match[1] + "，是私聊联系人"

        return re.sub(pattern, resolve, content)

    def _target(self, event) -> tuple[str, str, str]:
        domain = self.authority.domain(event)
        group_id = event.get_group_id()
        if group_id:
            scope_kind = "group"
            target_id = str(group_id)
            seed = [domain, "group_dossier", target_id]
        else:
            scope_kind = "person"
            target_id = str(json.loads(domain)[-1])
            seed = [domain, "person_dossier", target_id]
        identity = hashlib.sha256(
            json.dumps(seed, ensure_ascii=False).encode()
        ).hexdigest()
        return scope_kind, target_id, identity

    async def _read_in_session(
        self, session, event, *, for_injection: bool, today=None
    ):
        policy = self._policy(for_injection)
        if not policy[0]:
            return None
        scope_kind, target_id, identity = self._target(event)
        domain = self.authority.domain(event)
        records = await self.authority._authorized_records(
            session, event, self.KIND, entry_id=identity
        )
        if not records:
            return None
        head, record, payload, refs = records[0]
        if (
            payload.get("scope_kind") != scope_kind
            or payload.get("target_id") != target_id
        ):
            return None
        mother_content = self._resolve_identity(domain, payload["content"])
        # Authorization and the current head always run live above. Only the
        # deterministic, content-checked projection is cached. Realm and viewer
        # principal are part of the key, preventing cross-scope cache reuse.
        if for_injection:
            cache_key = ScopeKey(
                "group" if scope_kind == "group" else "private",
                domain,
                hashlib.sha256(str(event.get_sender_id()).encode()).hexdigest()[:16],
                "dossier:" + identity,
                _resolve_reference_date(today).toordinal(),
            )
            epoch = self._read_cache.scope_epoch(domain)
            signature = hashlib.sha256(
                json.dumps(
                    [
                        head.revision,
                        mother_content,
                        refs,
                        record.created_at.isoformat()
                        if hasattr(record.created_at, "isoformat")
                        else record.created_at,
                        list(policy),
                    ],
                    ensure_ascii=False,
                    default=str,
                ).encode()
            ).hexdigest()
            cached = self._read_cache.get_projection(cache_key, scope_epoch=epoch)
            if cached is not None:
                if cached.get("_signature") != signature:
                    self._read_cache.invalidate_scope(domain)
                    epoch = self._read_cache.scope_epoch(domain)
                elif (
                    self.authority.domain(event) == domain
                    and self._policy(for_injection) == policy
                ):
                    return copy.deepcopy(cached["value"])
                else:
                    self._read_cache.invalidate_scope(domain)
                    epoch = self._read_cache.scope_epoch(domain)
            projected, expired_count, truncated = project_dossier_for_injection(
                mother_content,
                today=today,
                max_age_days=policy[3],
                max_chars=policy[2],
            )
            result = {
                "id": head.entry_id,
                "revision": head.revision,
                "scope_kind": scope_kind,
                "target_id": target_id,
                "content": projected,
                "interpretation": payload.get("interpretation", "model_dossier"),
                "updated_at": record.created_at,
                "source_refs": refs,
                **(
                    {"expired_state_items_hidden": expired_count}
                    if expired_count
                    else {}
                ),
                **({"truncated": True} if truncated else {}),
            }
        else:
            result = {
                "id": head.entry_id,
                "revision": head.revision,
                "scope_kind": scope_kind,
                "target_id": target_id,
                "content": mother_content,
                "interpretation": payload.get("interpretation", "model_dossier"),
                "updated_at": record.created_at,
                "source_refs": refs,
            }
        if (
            self.authority.domain(event) != domain
            or self._policy(for_injection) != policy
        ):
            return None
        if for_injection:
            self._read_cache.set_projection(
                cache_key,
                {"_signature": signature, "value": result},
                scope_epoch=epoch,
            )
        return result

    async def read(self, event):
        """Read the complete authorized mother copy for the current window."""
        async with self.authority.database.get_db() as session:
            return await self._read_in_session(session, event, for_injection=False)

    async def _clean_ancestor_in_session(self, session, event, head):
        """Return the latest clean prior revision behind an unauthorized head.

        Only a revision whose payload is not a tombstone and whose native
        sources are all still allowed is a clean ancestor. Retracted or denied
        heads (``head.allowed`` false) never have one.
        """
        if head is None or not head.allowed:
            return None
        domain = self.authority.domain(event)
        scope_kind, target_id, identity = self._target(event)
        sources = getattr(self.authority, "sources", None)
        scope = sources._scope(event) if sources is not None else None
        previous = await self.authority.memory._latest_valid_prior_revision(
            session, domain, self.KIND, identity, head.revision + 1, scope
        )
        if previous is None or previous.revision >= head.revision:
            return None
        try:
            payload = json.loads(previous.payload)
        except (TypeError, ValueError):
            return None
        if (
            not isinstance(payload, dict)
            or payload.get("scope_kind") != scope_kind
            or payload.get("target_id") != target_id
            or not isinstance(payload.get("content"), str)
        ):
            return None
        return {
            "id": head.entry_id,
            # The storage revision stays the head revision so the CAS check
            # in :meth:`update` keeps protecting concurrent writers.
            "revision": head.revision,
            "clean_ancestor_revision": previous.revision,
            "scope_kind": scope_kind,
            "target_id": target_id,
            "content": self._resolve_identity(domain, payload["content"]),
            "interpretation": payload.get("interpretation", "model_dossier"),
            "updated_at": previous.created_at,
            "source_refs": [],
        }

    async def consolidation_snapshot(self, event):
        """Return the authorized dossier and its storage revision from one snapshot.

        Args:
            event: The window being consolidated.

        Returns:
            The visible dossier, if any, and the current head revision (zero if absent).
            When the current revision is a redaction tombstone, the latest clean
            ancestor is returned instead of ``None`` so consolidation keeps
            editing real content and the shrinkage guard keeps a baseline.
        """
        domain = self.authority.domain(event)
        _, _, identity = self._target(event)
        async with self.authority.database.get_db() as session:
            dossier = await self._read_in_session(session, event, for_injection=False)
            head = await session.get(CompanionHead, (domain, self.KIND, identity))
            if dossier is None and head is not None and head.allowed:
                dossier = await self._clean_ancestor_in_session(session, event, head)
            return dossier, head.revision if head is not None else 0

    async def injected_view(self, event, *, today=None):
        """Build the view-time pruned and budgeted copy for model injection."""
        async with self.authority.database.get_db() as session:
            return await self._read_in_session(
                session, event, for_injection=True, today=today
            )

    async def update(
        self,
        event,
        prepared,
        *,
        content: str,
        expected_revision: int | None = None,
        source_ids: list[str] | None = None,
        allow_shrink: bool = False,
        base_visible: bool | None = None,
    ):
        """Atomically write or revise the window's five-section dossier mother copy.

        When supplied by consolidation, base_visible records whether the generation
        saw the authorized prior text. Its visibility must still match at commit.
        """
        policy = self._policy(False)
        if not policy[0]:
            return {"ok": False, "code": "disabled"}
        if not isinstance(content, str) or not content.strip():
            return {"ok": False, "code": "missing_content"}
        cleaned = self._resolve_identity(self.authority.domain(event), content.strip())
        if len(cleaned) > policy[1]:
            return {"ok": False, "code": "content_too_long", "max_chars": policy[1]}
        scope_kind, target_id, identity = self._target(event)
        valid, reason = validate_dossier_structure(cleaned, scope_kind=scope_kind)
        if not valid:
            return {"ok": False, "code": "invalid_structure", "detail": reason}
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            return {"ok": False, "code": "invalid_expected_revision"}
        if not isinstance(allow_shrink, bool):
            return {"ok": False, "code": "invalid_allow_shrink"}
        domain = self.authority.domain(event)
        sources = getattr(self.authority, "sources", None)
        scope = sources._scope(event) if sources is not None else None
        async with self.authority._feedback_transaction(event, prepared, []) as (
            session,
            evidence,
        ):
            configuration = getattr(
                self.authority.context, "companion_configuration", {}
            )
            memory = configuration.get("memory", {})
            if not await memory_scope_enabled(session, event, memory, "capture"):
                return {"ok": False, "code": "capture_disabled"}
            if source_ids is not None:
                if (
                    not isinstance(source_ids, list)
                    or not source_ids
                    or any(
                        not isinstance(sid, str) or sid not in evidence
                        for sid in source_ids
                    )
                ):
                    return {"ok": False, "code": "invalid_source_ids"}
                chosen_ids = list(dict.fromkeys(source_ids))
            else:
                if prepared.current_id in evidence:
                    chosen_ids = [prepared.current_id]
                elif prepared.sources:
                    chosen_ids = [prepared.sources[0].message_id]
                else:
                    return {"ok": False, "code": "missing_sources"}
            refs = []
            for sid in chosen_ids:
                item = evidence[sid]
                if item.source_kind != "platform_message" or (
                    item.sender_id == event.get_self_id()
                ):
                    return {"ok": False, "code": "invalid_source_actor"}
                if scope_kind == "person" and item.sender_id != target_id:
                    return {"ok": False, "code": "invalid_source_actor"}
                source = await self.authority.sources.read_in_session(
                    session, event, sid, revision=item.revision
                )
                if source.get("state") != "available":
                    return {"ok": False, "code": "source_unavailable"}
                refs.append({"message_id": sid, "revision": item.revision})
            head = await session.get(CompanionHead, (domain, self.KIND, identity))
            version = head.revision if head else 0
            if head is not None and head.allowed:
                if expected_revision is None:
                    return {
                        "ok": False,
                        "code": "expected_revision_required",
                        "current_revision": version,
                    }
                if expected_revision != version:
                    return {
                        "ok": False,
                        "code": "revision_conflict",
                        "current_revision": version,
                    }
            elif expected_revision is not None and expected_revision != version:
                return {
                    "ok": False,
                    "code": "revision_conflict",
                    "current_revision": version,
                }
            previous = None
            guard_previous = None
            # The shrinkage baseline and lineage never depend on the caller's
            # claim that the base was invisible: a denied, tombstoned or
            # missing immediate revision must not bypass protection (RC-3).
            ancestor_visible = False
            if head is not None and head.allowed:
                previous = await self.authority.memory._latest_valid_prior_revision(
                    session, domain, self.KIND, identity, version + 1, scope
                )
                guard_previous = previous
                ancestor_visible = previous is not None and previous.revision != version
            if base_visible is not None and head is not None:
                visible = await self._read_in_session(
                    session, event, for_injection=False
                )
                if (visible is not None or ancestor_visible) != base_visible:
                    return {
                        "ok": False,
                        "code": "revision_conflict",
                        "current_revision": version,
                    }
                if (
                    not base_visible
                    and head.allowed
                    and guard_previous is None
                    and not allow_shrink
                ):
                    # The stored dossier exists but no clean revision survives.
                    # Replacing it wholesale would be an unguarded rewrite.
                    return {
                        "ok": False,
                        "code": "base_not_visible",
                        "current_revision": version,
                    }
            if guard_previous is not None and head.allowed and not allow_shrink:
                old_payload = json.loads(guard_previous.payload)
                old_stable = _stable_section_chars(
                    self._resolve_identity(domain, old_payload.get("content", "")),
                    scope_kind=scope_kind,
                )
                new_stable = _stable_section_chars(cleaned, scope_kind=scope_kind)
                if old_stable >= 80 and new_stable < int(old_stable * 0.5):
                    return {
                        "ok": False,
                        "code": "stable_section_shrinkage_blocked",
                        "previous_stable_chars": old_stable,
                        "new_stable_chars": new_stable,
                    }
            payload = {
                "scope_kind": scope_kind,
                "target_id": target_id,
                "content": cleaned,
                "interpretation": "model_dossier",
            }
            native, dependencies = await self.authority.memory._consumed_dependencies(
                session, event, prepared, identity, previous, kind=self.KIND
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
            encoded_refs = json.dumps(refs, ensure_ascii=False, separators=(",", ":"))
            duplicate = (
                head is not None
                and head.allowed
                and previous is not None
                and previous.payload == encoded
                and previous.source_refs == encoded_refs
            )
            if not duplicate:
                self._read_cache.invalidate_scope(domain)
                version += 1
                head = head or CompanionHead(
                    domain=domain,
                    kind=self.KIND,
                    entry_id=identity,
                    revision=version,
                )
                head.revision, head.allowed = version, True
                session.add(head)
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind=self.KIND,
                        entry_id=identity,
                        revision=version,
                        payload=encoded,
                        source_refs=encoded_refs,
                        created_at=time.time(),
                    )
                )
                await session.flush()
            if self.authority.domain(event) != domain or self._policy(False) != policy:
                raise ValueError("Dossier permission changed before commit")
            return {
                "ok": True,
                "state": "duplicate" if duplicate else "committed",
                "id": identity,
                "revision": version,
                "scope_kind": scope_kind,
            }

    async def manage(
        self,
        event,
        prepared,
        *,
        action: str,
        content: str = "",
        expected_revision: int | None = None,
        source_ids: list[str] | None = None,
        allow_shrink: bool = False,
    ):
        """Tool entry point for reading or updating the window's structured dossier."""
        policy = self._policy(False)
        if not policy[0]:
            return {"ok": False, "code": "disabled"}
        if not policy[4]:
            return {"ok": False, "code": "llm_management_disabled"}
        owner = event.get_extra("_companion_hook_owner")
        context = self.authority.context
        if (
            owner is None
            or not owner.active
            or owner.context is not context
            or getattr(context, "companion_hooks", None) not in (None, owner)
            or context.companion is not self.authority
        ):
            raise ValueError("Dossier consumer is no longer current")
        aliases = {
            "read": "read",
            "get": "read",
            "list": "read",
            "查看": "read",
            "update": "update",
            "set": "update",
            "write": "update",
            "更新": "update",
            "修改": "update",
        }
        normalized = (
            aliases.get(action.strip().lower()) if isinstance(action, str) else None
        )
        if normalized is None:
            return {"ok": False, "code": "invalid_action"}
        if normalized == "read":
            dossier = await self.read(event)
            return {
                "ok": True,
                "dossier": dossier,
                "required_sections": list(
                    GROUP_SECTIONS if event.get_group_id() else PERSON_SECTIONS
                ),
            }
        return await self.update(
            event,
            prepared,
            content=content,
            expected_revision=expected_revision,
            source_ids=source_ids,
            allow_shrink=allow_shrink,
        )
