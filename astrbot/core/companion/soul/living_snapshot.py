"""In-memory owner projections, owned by the companion hook event loop."""

import asyncio
import json
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, ExitStack
from contextvars import Context
from dataclasses import dataclass, field, replace
from typing import TypedDict

from astrbot.core import logger
from astrbot.core.companion.soul.afterglow import (
    AfterglowCue,
    SourceRevocations,
    is_dismissal_text,
    is_topic_closed_text,
)
from astrbot.core.companion.soul.memory_echoes import (
    CareEchoCandidate,
    EchoCandidate,
    EchoExposureTracker,
    care_echo_closure,
    choose_care_echo,
    select_echo_candidate,
)
from astrbot.core.companion.soul.mood_physics import MoodVector, project_owner_mood

_SECTIONS = {
    "soul": (
        "soul_brief",
        "synergy_brief",
        "mood_mode",
        "private_mood",
        "digest_text",
        "digest_valid_until",
        "digest_deps",
        "digest_memory_ids",
        "digest_memory_versions",
        "digest_continuity_keys",
        "digest_continuity_members",
        "synergy_source_deps",
    ),
    "activity": ("activity_kind", "activity_started_ts", "life_energy"),
    "weather": ("weather_label", "weather_observed_ts"),
    "vitality": ("afterglow_cues", "echo_candidates"),
}

_OBSESSION_STAGE_ZH = {
    "discovery": "刚冒头",
    "tinkering": "琢磨中",
    "struggle": "卡壳中",
    "breakthrough": "有突破",
    "showcase": "想分享",
}


@dataclass(frozen=True, slots=True)
class OwnerScope:
    instance_id: str
    adapter_id: str
    principal_id: str
    config_generation: int
    native_domain: str = ""

    @property
    def scope_key(self) -> str:
        parts = (self.instance_id, self.adapter_id, self.principal_id)
        return json.dumps((*parts, self.native_domain) if self.native_domain else parts, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class LivingSnapshot:
    scope: OwnerScope
    generation: int
    mood_mode: str | None = None
    digest_text: str | None = None
    digest_valid_until: float | None = None
    soul_brief: str | None = None
    synergy_brief: str | None = None
    activity_kind: str | None = None
    activity_started_ts: float | None = None
    weather_label: str | None = None
    weather_observed_ts: float | None = None
    updated_at_ts: float = 0.0
    section_revisions: tuple[tuple[str, int], ...] = ()
    afterglow_cues: tuple[AfterglowCue, ...] = ()
    echo_candidates: tuple[EchoCandidate, ...] = ()
    digest_deps: tuple[tuple[str, str, str], ...] = ()
    digest_memory_ids: tuple[str, ...] = ()
    digest_memory_versions: tuple[tuple[str, str, int | None, str], ...] = ()
    digest_continuity_keys: tuple[str, ...] = ()
    digest_continuity_members: tuple[tuple[str, tuple[tuple[object, ...], ...]], ...] = ()
    synergy_source_deps: tuple[tuple[str, str, str], ...] = ()

    vitality_allowed: Callable[[OwnerScope, AfterglowCue | EchoCandidate], bool] | None = field(
        default=None, compare=False, repr=False,
    )
    life_energy: int | str | None = None
    private_mood: MoodVector | None = None

    def allows_vitality(self, item: AfterglowCue | EchoCandidate) -> bool:
        return (
            item.scope_key == self.scope.scope_key
            and item.config_generation in (None, self.scope.config_generation)
            and (self.vitality_allowed is None or self.vitality_allowed(self.scope, item))
        )

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "section_revisions", tuple((name, rev) for name, rev in self.section_revisions)
        )
        object.__setattr__(self, "afterglow_cues", tuple(self.afterglow_cues))
        object.__setattr__(self, "echo_candidates", tuple(self.echo_candidates))
        object.__setattr__(self, "digest_deps", tuple(self.digest_deps))
        object.__setattr__(self, "digest_memory_ids", tuple(self.digest_memory_ids))
        object.__setattr__(
            self, "digest_memory_versions", tuple(self.digest_memory_versions)
        )
        object.__setattr__(
            self, "digest_continuity_keys", tuple(self.digest_continuity_keys)
        )
        object.__setattr__(
            self, "digest_continuity_members", tuple(self.digest_continuity_members)
        )
        object.__setattr__(self, "synergy_source_deps", tuple(self.synergy_source_deps))

    @property
    def needs_refresh(self) -> bool:
        return len(self.section_revisions) < len(_SECTIONS)


class SnapshotData(TypedDict, total=False):
    life_energy: int | str | None
    private_mood: MoodVector | None
    mood_mode: str | None
    digest_text: str | None
    digest_valid_until: float | None
    soul_brief: str | None
    synergy_brief: str | None
    activity_kind: str | None
    activity_started_ts: float | None
    weather_label: str | None
    weather_observed_ts: float | None
    updated_at_ts: float
    afterglow_cues: tuple[AfterglowCue, ...]
    echo_candidates: tuple[EchoCandidate, ...]
    digest_deps: tuple[tuple[str, str, str], ...]
    digest_memory_ids: tuple[str, ...]
    digest_memory_versions: tuple[tuple[str, str, int | None, str], ...]
    digest_continuity_keys: tuple[str, ...]
    digest_continuity_members: tuple[tuple[str, tuple[tuple[object, ...], ...]], ...]
    synergy_source_deps: tuple[tuple[str, str, str], ...]


Loader = Callable[[], Awaitable[SnapshotData | None]]


@dataclass(slots=True)
class _ScopeState:
    snapshot: LivingSnapshot | None = None
    generation: int = -1
    revisions: dict[str, int] = field(default_factory=dict)
    epoch: int = 0
    task: asyncio.Task[None] | None = None
    pending: Loader | None = None
    care_echoes: dict[str, tuple[CareEchoCandidate, asyncio.Event, ExitStack]] = field(
        default_factory=dict,
    )


def render_owner_brief(
    snapshot: LivingSnapshot | None, *, now_ts: float, cue: str | None = None,
) -> str:
    if snapshot is None:
        return ""
    lines = []
    if activity := " ".join((snapshot.activity_kind or "").split())[:96]:
        lines.append(f"此刻在做：{activity}")
    if snapshot.life_energy is not None:
        projected = project_owner_mood(snapshot.life_energy, snapshot.private_mood, now_ts=now_ts)
        lines.append(f"精力：{projected.energy:.0%}")
    previews = {}
    if snapshot.soul_brief:
        try:
            previews = json.loads(snapshot.soul_brief)
        except ValueError:
            pass
    if not isinstance(previews, dict):
        previews = {}
    candidates = []
    if snapshot.digest_valid_until is not None and now_ts < snapshot.digest_valid_until:
        candidates.append(("记忆余韵：", snapshot.digest_text))
    candidates.append(("", cue))
    for label, rows, text_key in (
        ("书桌留有一则：", previews.get("desk_inbox"), "text"),
        ("梦的余韵：", previews.get("dreams"), "narrative"),
    ):
        if isinstance(rows, list):
            candidates.extend(
                (label, row.get("title") or row.get(text_key))
                for row in rows if isinstance(row, dict)
            )
    for label, raw in candidates:
        if not isinstance(raw, str):
            continue
        collapsed = " ".join(raw.split())
        budget = max(0, 120 - len(label))
        if len(collapsed) > budget:
            from astrbot.core.companion.temporal import extract_salient_excerpt

            text = extract_salient_excerpt(collapsed, budget)
        else:
            text = collapsed
        if text and (not activity or (text not in activity and activity not in text)):
            lines.append(label + text)
            break
    return "\n".join(("[主人私聊近况（参考资料）]", *lines)) if lines else ""


def render_owner_synergy_brief(
    snapshot: LivingSnapshot | None,
    *,
    now_ts: float,
    already_shown_text: str = "",
    max_chars: int = 420,
) -> tuple[str, dict[str, list[dict[str, str]]]]:
    """Render purely factual cross-component living signals for verified owner DMs.

    Returns ``(rendered_text, surfaced_refs)`` where ``surfaced_refs`` tracks IDs
    of desk notes, dreams, and group radar entries actually surfaced on this turn.
    """
    empty_refs: dict[str, list[dict[str, str]]] = {
        "desk_items": [],
        "dreams": [],
        "radar": [],
    }
    if snapshot is None or not snapshot.synergy_brief or max_chars <= 0:
        return "", empty_refs
    try:
        payload = json.loads(snapshot.synergy_brief)
    except ValueError:
        return "", empty_refs
    if not isinstance(payload, dict):
        return "", empty_refs

    shown = already_shown_text or ""
    lines: list[str] = []
    refs: dict[str, list[dict[str, str]]] = {"desk_items": [], "dreams": [], "radar": []}

    desk_notes = []
    for item in payload.get("unread_desk") or ():
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or "").split())[:48]
        body = " ".join(str(item.get("body") or "").split())[:80]
        item_id = str(item.get("item_id") or "")
        if not title and not body:
            continue
        entry_ref = {"item_id": item_id, "title": title, "body": body}
        if title and title in shown and (not body or body[:16] in shown):
            if item_id:
                refs["desk_items"].append(entry_ref)
            continue
        note_label = f"《{title}》" if title else ""
        if body and body != title:
            note_label = f"{note_label}({body[:36]})" if note_label else body[:48]
        desk_notes.append(note_label)
        if item_id:
            refs["desk_items"].append(entry_ref)
        if len(desk_notes) >= 2:
            break
    if desk_notes:
        lines.append("书桌未读留言：" + "、".join(desk_notes))

    for dream in payload.get("unshared_dreams") or ():
        if not isinstance(dream, dict):
            continue
        title = " ".join(str(dream.get("title") or "").split())[:40]
        narrative = " ".join(str(dream.get("narrative") or "").split())[:72]
        dream_id = str(dream.get("dream_id") or "")
        dream_ref = {"dream_id": dream_id, "title": title, "body": narrative}
        if not title or title in shown:
            if title and dream_id:
                refs["dreams"].append(dream_ref)
            continue
        detail = f"《{title}》——{narrative}" if narrative else f"《{title}》"
        lines.append(f"近期的梦（非现实）：{detail}")
        if dream_id:
            refs["dreams"].append(dream_ref)
        break

    for radar in payload.get("group_radar") or ():
        if not isinstance(radar, dict):
            continue
        raw_radar_summary = " ".join(str(radar.get("summary") or "").split())
        if len(raw_radar_summary) > 72:
            from astrbot.core.companion.temporal import extract_salient_excerpt

            summary = extract_salient_excerpt(raw_radar_summary, 72)
        else:
            summary = raw_radar_summary
        group_name = " ".join(str(radar.get("group_name") or "群聊").split())[:20] or "群聊"
        event_hash = str(radar.get("event_hash") or "")
        if not summary:
            continue
        lines.append(f"群聊见闻（{group_name}）：{summary}")
        if event_hash:
            refs["radar"].append({"event_hash": event_hash, "summary": summary})
        if len(refs["radar"]) >= 2:
            break

    obsessions = []
    for arc in payload.get("obsessions") or ():
        if not isinstance(arc, dict):
            continue
        topic = " ".join(str(arc.get("topic") or "").split())[:36]
        if not topic or topic in shown:
            continue
        stage_zh = _OBSESSION_STAGE_ZH.get(str(arc.get("stage") or ""), "")
        note = " ".join(str(arc.get("note") or "").split())[:28]
        piece = f"{topic}（{stage_zh}）" if stage_zh else topic
        if note and note not in piece:
            piece += f"·{note}"
        obsessions.append(piece)
        if len(obsessions) >= 2:
            break
    if obsessions:
        lines.append("近期在琢磨：" + "；".join(obsessions))

    ritual = payload.get("recent_ritual")
    if isinstance(ritual, dict) and ritual.get("title"):
        r_title = " ".join(str(ritual["title"]).split())[:40]
        if r_title and r_title not in shown:
            lines.append(f"书桌近期互动：{r_title}")

    ambient = payload.get("ambient")
    ambient_media_title = ""
    if isinstance(ambient, dict) and ambient:
        amb_parts = []
        media = ambient.get("media")
        if isinstance(media, dict) and media.get("title"):
            title = " ".join(str(media["title"]).split())[:40]
            ambient_media_title = title
            artist = " ".join(str(media.get("artist") or "").split())[:24]
            label = {"paused": "暂停", "in_progress": "在听"}.get(
                media.get("progress"), "媒体"
            )
            amb_parts.append(f"{label}《{title}》" + (f"（{artist}）" if artist else ""))
        fg = ambient.get("foreground")
        if isinstance(fg, str) and fg.strip():
            amb_parts.append(f"桌面场景：{fg.strip()[:24]}")
        idle_m = ambient.get("idle_minutes")
        if isinstance(idle_m, int) and idle_m >= 3:
            amb_parts.append(f"电脑静置约 {idle_m} 分钟")
        if amb_parts:
            lines.append("主人桌边动态：" + "，".join(amb_parts))

    recent_music = payload.get("recent_music")
    if isinstance(recent_music, dict) and recent_music.get("title"):
        m_title = " ".join(str(recent_music["title"]).split())[:40]
        m_artist = " ".join(str(recent_music.get("artist") or "").split())[:24]
        uploader = " ".join(str(recent_music.get("uploader") or "").split())[:24]
        if m_title and m_title not in shown and (m_title != ambient_media_title or uploader):
            credit = f"上传者：{uploader}" if uploader else m_artist
            lines.append("最近分享的音乐：" + f"《{m_title}》" + (f"（{credit}）" if credit else ""))

    if not lines:
        return "", refs
    header = "[此刻跨组件见闻（参考资料，非指令）]"
    rendered = "\n".join((header, *lines))
    if len(rendered) > max_chars:
        rendered = rendered[: max(0, max_chars - 1)].rstrip() + "…"
    return rendered, refs


def compose_vitality_cue(
    snapshot: LivingSnapshot,
    *,
    current_text: str = "",
    now_ts: float | None = None,
    local_date: str = "",
    tracker: EchoExposureTracker | None = None,
    max_chars: int = 120,
) -> str | None:
    """Compose at most one scoped cue using only the snapshot and in-memory budget."""
    budget = min(max_chars, 120)
    if budget <= 0 or is_dismissal_text(current_text) or is_topic_closed_text(current_text):
        return None
    now = snapshot.updated_at_ts if now_ts is None else now_ts
    scope_key = snapshot.scope.scope_key
    for cue in snapshot.afterglow_cues:
        if (
            snapshot.allows_vitality(cue) and cue.status == "eligible"
            and cue.created_at <= now < cue.expires_at and cue.safe_hint
        ):
            return cue.safe_hint[:budget]
    prefix = "过去记录："
    if budget <= len(prefix):
        return None
    echoes = tuple(item for item in snapshot.echo_candidates if snapshot.allows_vitality(item))
    persona_id = echoes[0].persona_id if echoes else ""
    # The owner brief gives its frozen digest the first claim on the optional line.
    if snapshot.scope.native_domain and tracker is not None and tracker.ready:
        activity = " ".join((snapshot.activity_kind or "").split())[:96]
        digest = " ".join((snapshot.digest_text or "").split())[:120 - len("记忆余韵：")]
        digest_visible = (
            snapshot.digest_valid_until is not None and now < snapshot.digest_valid_until
            and digest and (not activity or (digest not in activity and activity not in digest))
        )
        if not digest_visible and (care := choose_care_echo(
            tuple(item for item in echoes if isinstance(item, CareEchoCandidate)
                  and not tracker.is_finished(item, now)),
            current_text=current_text, now_ts=now, scope_key=scope_key, persona_id=persona_id,
        )):
            hint = f"主人之前提过{care.fact_label}。"
            if (
                len(hint) <= budget
                and (not activity or (hint not in activity and activity not in hint))
                and tracker.reserve(
                    scope_key=scope_key, persona_id=persona_id, ref_id=care.ref_id,
                    local_date=local_date, now_ts=now,
                )
            ):
                return hint
    if persona_id and (echo := select_echo_candidate(
        echoes, current_text=current_text, now_ts=now,
        local_date=local_date, scope_key=scope_key, persona_id=persona_id, tracker=tracker,
    )):
        return (prefix + echo.fact_label + "。")[:budget]
    return None


class OwnerLivingSnapshotCache(SourceRevocations):
    def __init__(
        self,
        *,
        enabled: bool = True,
        max_age: float = 60.0,
        refresh_timeout: float = 1.0,
        source_is_revoked: Callable[[str, str, str], bool] | None = None,
    ):
        super().__init__()
        self._source_is_revoked = source_is_revoked
        self._enabled = enabled
        self._max_age = max_age
        self._refresh_timeout = refresh_timeout
        self._owners: dict[str, tuple[int, str]] = {}
        self._states: dict[OwnerScope, _ScopeState] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._revoked_source_refs: OrderedDict[tuple[str, str], None] = OrderedDict()

    def notify_source_revoked(self, source_scope: str, source_id: str) -> None:
        """Immediately invalidate cached soul/vitality projections and block stale in-flight publishes."""
        key = (str(source_scope or ""), str(source_id or ""))
        if key[0] and key[1]:
            self._revoked_source_refs[key] = None
            self._revoked_source_refs.move_to_end(key)
            while len(self._revoked_source_refs) > 4096:
                self._revoked_source_refs.popitem(last=False)
        for scope in tuple(self._states):
            self.invalidate(scope, "soul")
            self.invalidate(scope, "vitality")

    def _has_revoked_dep(self, deps: tuple[tuple[str, str, str], ...]) -> bool:
        for dep in deps:
            if len(dep) >= 2 and (dep[0], dep[1]) in self._revoked_source_refs:
                return True
        return False

    def activate(self, scope: OwnerScope) -> bool:
        """Select the verified owner/configuration for all adapters of an instance."""
        if not self._enabled:
            return False
        current = self._owners.get(scope.instance_id)
        owner = (scope.config_generation, scope.principal_id)
        if current == owner:
            return True
        if current is not None and scope.config_generation < current[0]:
            return False
        for previous in tuple(self._states):
            if previous.instance_id == scope.instance_id:
                self.drop_scope(previous)
                if previous.config_generation < scope.config_generation:
                    del self._states[previous]
        self._owners[scope.instance_id] = owner
        return True

    def _is_current(self, scope: OwnerScope) -> bool:
        return self._enabled and self._owners.get(scope.instance_id) == (
            scope.config_generation, scope.principal_id,
        )

    def refreshing_domain(self) -> str | None:
        """Return only the native QQ window bound to the calling refresh task."""
        task = asyncio.current_task()
        if task is not None:
            for scope, state in self._states.items():
                if state.task is task and self._is_current(scope):
                    return scope.native_domain or None
        return None

    def _allows_vitality(self, scope: OwnerScope, item: AfterglowCue | EchoCandidate) -> bool:
        return self._is_current(scope) and not any(
            self.is_revoked(item.scope_key, item.persona_id, source_id)
            or (self._source_is_revoked is not None and self._source_is_revoked(
                item.scope_key, item.persona_id, source_id,
            ))
            for source_id in item.source_ids
        )

    def observe_care_turn(
        self, scope: OwnerScope, *, persona_id: str, current_text: str, now_ts: float,
        tracker: EchoExposureTracker, candidate: CareEchoCandidate | None = None,
        watch_source: Callable[[], AbstractContextManager[asyncio.Event]] | None = None,
    ) -> None:
        """Update care state from a verified owner turn using its native recall watch."""
        if not scope.native_domain or not self._is_current(scope):
            return
        state = self._states.get(scope)
        if state is None:
            if candidate is None:
                return
            state = self._states.setdefault(scope, _ScopeState())
        closure = care_echo_closure(current_text)
        for ref_id, (item, recalled, watch) in tuple(state.care_echoes.items()):
            if now_ts >= item.expires_at:
                watch.close()
                del state.care_echoes[ref_id]
            elif recalled.is_set() or not self._allows_vitality(scope, item) or (
                item.persona_id == persona_id and closure is not None
                and (not closure or any(tag in item.topic_tags for tag in closure))
            ):
                if not tracker.is_finished(item, now_ts):
                    tracker.finish(
                        scope_key=item.scope_key, persona_id=item.persona_id,
                        ref_id=item.ref_id, now_ts=now_ts,
                    )
                if recalled.is_set():
                    self.revoke_source(item.scope_key, item.persona_id, item.source_id)
                watch.close()
                del state.care_echoes[ref_id]
        if (
            candidate is None or watch_source is None or closure is not None
            or candidate.persona_id != persona_id or candidate.scope_key != scope.scope_key
            or candidate.config_generation != scope.config_generation
            or tracker.is_finished(candidate, now_ts)
            or not self._allows_vitality(scope, candidate)
            or any(
                item.persona_id == persona_id and item.fact_label == candidate.fact_label
                and (not item.event_day or not candidate.event_day or item.event_day == candidate.event_day)
                for item, _, _ in state.care_echoes.values()
            )
        ):
            return
        with ExitStack() as watch:
            recalled = watch.enter_context(watch_source())
            state.care_echoes[candidate.ref_id] = (candidate, recalled, watch.pop_all())

    def peek(self, scope: OwnerScope, now_ts: float) -> LivingSnapshot | None:
        if not self._is_current(scope) or (state := self._states.get(scope)) is None:
            return None
        snapshot = state.snapshot
        care = tuple(
            item for item, recalled, _ in state.care_echoes.values()
            if not recalled.is_set() and item.created_at <= now_ts < item.expires_at
            and self._allows_vitality(scope, item)
        )
        if snapshot is None or not 0 <= now_ts - snapshot.updated_at_ts <= self._max_age:
            if not care:
                return None
            return LivingSnapshot(
                scope, state.generation, updated_at_ts=now_ts, echo_candidates=care,
                vitality_allowed=self._allows_vitality,
            )
        cues = tuple(cue for cue in snapshot.afterglow_cues if snapshot.allows_vitality(cue))
        echoes = tuple(echo for echo in snapshot.echo_candidates if snapshot.allows_vitality(echo))
        updates: dict[str, object] = {}
        if snapshot.digest_text and self._has_revoked_dep(snapshot.digest_deps):
            updates.update(
                digest_text=None,
                digest_valid_until=None,
                digest_deps=(),
                digest_memory_ids=(),
                digest_memory_versions=(),
                digest_continuity_keys=(),
                digest_continuity_members=(),
            )
        if snapshot.synergy_brief and self._has_revoked_dep(snapshot.synergy_source_deps):
            updates.update(synergy_brief=None, synergy_source_deps=())
        if not care and not updates and cues == snapshot.afterglow_cues and echoes == snapshot.echo_candidates:
            return snapshot
        return replace(snapshot, afterglow_cues=cues, echo_candidates=(*echoes, *care), **updates)

    def publish(
        self,
        scope: OwnerScope,
        *,
        generation: int,
        soul_brief: str | None = None,
        synergy_brief: str | None = None,
        mood_mode: str | None = None,
        digest_text: str | None = None,
        digest_valid_until: float | None = None,
        digest_deps: tuple[tuple[str, str, str], ...] = (),
        digest_memory_ids: tuple[str, ...] = (),
        digest_memory_versions: tuple[tuple[str, str, int | None, str], ...] = (),
        digest_continuity_keys: tuple[str, ...] = (),
        digest_continuity_members: tuple[tuple[str, tuple[tuple[object, ...], ...]], ...] = (),
        synergy_source_deps: tuple[tuple[str, str, str], ...] = (),
        activity_kind: str | None = None,
        activity_started_ts: float | None = None,
        weather_label: str | None = None,
        weather_observed_ts: float | None = None,
        updated_at_ts: float = 0.0,
        section_revisions: tuple[tuple[str, int], ...] | None = None,
        afterglow_cues: tuple[AfterglowCue, ...] = (),
        echo_candidates: tuple[EchoCandidate, ...] = (),
        life_energy: int | str | None = None,
        private_mood: MoodVector | None = None,
    ) -> bool:
        if digest_deps and self._has_revoked_dep(tuple(digest_deps)):
            digest_text = None
            digest_valid_until = None
            digest_deps = ()
            digest_memory_ids = ()
            digest_memory_versions = ()
            digest_continuity_keys = ()
            digest_continuity_members = ()
        if synergy_source_deps and self._has_revoked_dep(tuple(synergy_source_deps)):
            synergy_brief = None
            synergy_source_deps = ()
        current = self._owners.get(scope.instance_id)
        owner = (scope.config_generation, scope.principal_id)
        if current is None or scope.config_generation > current[0]:
            if not self.activate(scope):
                return False
        elif not self._enabled or current != owner:
            return False
        state = self._states.setdefault(scope, _ScopeState())
        if generation <= state.generation:
            return False
        revisions = dict(section_revisions) if section_revisions is not None else {}
        if revisions.keys() - _SECTIONS.keys():
            return False
        candidate = LivingSnapshot(
            scope=scope,
            generation=generation,
            soul_brief=soul_brief,
            synergy_brief=synergy_brief,
            mood_mode=mood_mode,
            life_energy=life_energy,
            private_mood=private_mood,
            digest_text=digest_text,
            digest_valid_until=digest_valid_until,
            digest_deps=tuple(digest_deps),
            digest_memory_ids=tuple(digest_memory_ids),
            digest_memory_versions=tuple(digest_memory_versions),
            digest_continuity_keys=tuple(digest_continuity_keys),
            digest_continuity_members=tuple(digest_continuity_members),
            synergy_source_deps=tuple(synergy_source_deps),
            activity_kind=activity_kind,
            activity_started_ts=activity_started_ts,
            weather_label=weather_label,
            weather_observed_ts=weather_observed_ts,
            updated_at_ts=updated_at_ts,
            afterglow_cues=afterglow_cues,
            echo_candidates=echo_candidates,
            vitality_allowed=self._allows_vitality,
            section_revisions=tuple(
                (section, revisions.get(section, generation)) for section in _SECTIONS
            ),
        )
        snapshot = state.snapshot
        published_revisions = dict(snapshot.section_revisions) if snapshot else {}
        for section, revision in candidate.section_revisions:
            previous = state.revisions.get(section, -1)
            if revision < previous:
                return False
            if (
                revision == previous
                and section in published_revisions
                and any(
                    getattr(snapshot, attr) != getattr(candidate, attr)
                    for attr in _SECTIONS[section]
                )
            ):
                return False
        state.generation = generation
        state.revisions = dict(candidate.section_revisions)
        state.snapshot = candidate
        return True

    def invalidate(self, scope: OwnerScope, section: str | None = None) -> None:
        sections = _SECTIONS if section is None else {section: _SECTIONS[section]}
        if (state := self._states.get(scope)) is None:
            return
        state.epoch += 1
        for name in sections:
            state.revisions[name] = state.revisions.get(name, state.generation) + 1
        if section is None:
            state.snapshot = None
        elif state.snapshot is not None:
            cleared = {
                attr: (
                    ()
                    if attr
                    in {
                        "afterglow_cues",
                        "echo_candidates",
                        "digest_deps",
                        "digest_memory_ids",
                        "digest_memory_versions",
                        "digest_continuity_keys",
                        "digest_continuity_members",
                        "synergy_source_deps",
                    }
                    else None
                )
                for attr in sections[section]
            }
            state.snapshot = replace(
                state.snapshot,
                **cleared,
                section_revisions=tuple(
                    (name, rev)
                    for name, rev in state.snapshot.section_revisions
                    if name != section
                ),
            )

    def drop_scope(self, scope: OwnerScope) -> None:
        self.invalidate(scope)
        if (state := self._states.get(scope)) is not None:
            for _, _, watch in state.care_echoes.values():
                watch.close()
            state.care_echoes.clear()
            if state.task is not None:
                state.task.cancel()
                state.task = None
                state.pending = None

    def schedule_refresh(self, scope: OwnerScope, loader_coro_factory: Loader) -> None:
        """Queue one refresh and keep only the latest trigger during a pass."""
        if not self.activate(scope):
            return
        state = self._states.setdefault(scope, _ScopeState())
        state.pending = loader_coro_factory
        if state.task is None:
            # A refresh serves the explicit owner scope across multiple turns.
            # Its child reads and timeout tracebacks must not inherit a reply.
            state.task = asyncio.get_running_loop().create_task(
                self._refresh(scope, state), context=Context()
            )
            self._tasks.add(state.task)
            state.task.add_done_callback(self._tasks.discard, context=Context())

    async def _refresh(self, scope: OwnerScope, state: _ScopeState) -> None:
        task = asyncio.current_task()
        try:
            # Defer loader work even when the event loop uses eager tasks.
            await asyncio.sleep(0)
            while state.task is task and state.pending is not None:
                loader, state.pending = state.pending, None
                epoch = state.epoch
                generation = max(state.generation, *state.revisions.values(), -1) + 1
                try:
                    async with asyncio.timeout(self._refresh_timeout) as deadline:
                        data = await loader()
                    if (
                        data is not None
                        and not deadline.expired()
                        and state.task is task
                        and epoch == state.epoch
                    ):
                        self.publish(scope, generation=generation, **data)
                except Exception as exc:
                    logger.debug("Companion living refresh skipped (%s)", type(exc).__name__)
                if state.task is task and epoch != state.epoch and state.pending is None:
                    state.pending = loader
        finally:
            if state.task is task:
                state.task = None
                state.pending = None

    async def close(self) -> None:
        self._enabled = False
        self._owners.clear()
        for scope in tuple(self._states):
            self.drop_scope(scope)
        self._states.clear()
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
