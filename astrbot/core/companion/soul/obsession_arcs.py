"""Cross-day obsession arcs with idempotent stage transitions."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
import unicodedata
import uuid
from collections.abc import Mapping
from pathlib import Path

from .store import SoulStateStore

STAGES = ("discovery", "tinkering", "struggle", "breakthrough", "showcase", "completed")
DEFAULT_ARC_TTL = 21 * 86400
_BRACKET_PREFIX_RE = re.compile(r"^(?:【[^】]{1,16}】|\[[^\]]{1,16}\])\s*")
_SITE_SUFFIX_RE = re.compile(
    r"(?:\s*[:：]\s*r/[\w-]+|\s*[|｜]\s*[^|｜]{2,40}|_[^_]{2,20}_下厨房.*|_下厨房.*|\s*[-–—]\s*(?:知乎|哔哩哔哩|小红书|豆瓣|百度经验).*)$",
    re.IGNORECASE,
)


def _clean_obsession_topic(raw: str) -> str:
    """Strip SEO/site boilerplate and reject single-char or emoji-only junk."""
    text = " ".join(unicodedata.normalize("NFKC", str(raw or "")).split()).strip()
    if not text:
        return ""
    text = _BRACKET_PREFIX_RE.sub("", text).strip()
    text = _SITE_SUFFIX_RE.sub("", text).strip(" -_|｜:：")
    if "_" in text and len(text) > 24:
        head = text.split("_", 1)[0].strip()
        if len(head) >= 4:
            text = head
    alnum = re.sub(r"[\W_]+", "", text, flags=re.UNICODE)
    if len(alnum) < 2:
        return ""
    return text[:80]


def _topics_match(a: str, b: str) -> bool:
    """Return whether two obsession topics belong to the same ongoing thread."""
    na = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(a or "")).casefold(), flags=re.UNICODE)
    nb = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(b or "")).casefold(), flags=re.UNICODE)
    if not na or not nb:
        return False
    if na == nb:
        return True
    shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(shorter) >= 3 and shorter in longer:
        return True
    if len(na) < 2 or len(nb) < 2:
        return False
    ga = {na[i : i + 2] for i in range(len(na) - 1)}
    gb = {nb[i : i + 2] for i in range(len(nb) - 1)}
    overlap = len(ga & gb)
    return (2 * overlap / (len(ga) + len(gb))) >= 0.45


class ObsessionEngine:
    def __init__(self, store: SoulStateStore):
        self.store = store

    @staticmethod
    def activity_progress(kind, value):
        """Preserve explicit state, never infer consumption from a title or send."""
        if kind == "media":
            state = str(
                value.get("playback_status")
                or value.get("playback_state")
                or value.get("status")
                or value.get("state")
                or ""
            ).casefold()
            if state == "paused" or value.get("paused") is True:
                return "paused"
            if state == "playing" or value.get("is_playing") is True:
                return "in_progress"
            return "unknown"
        if kind == "qzone_draft" and value.get("state") == "rejected":
            return "draft_cancelled"
        if kind == "create_art" and value.get("local_result") == "keep":
            return "kept_private"
        return "completed" if value.get("outcome")=="completed" else "unknown"

    @staticmethod
    def topic_slug(topic: str) -> str:
        value = unicodedata.normalize("NFKC", topic).casefold().strip()
        return re.sub(r"[^\w]+", "-", value, flags=re.UNICODE).strip("-")[:48] or "idea"

    async def observe_life_action(
        self,
        *,
        persona_id: str,
        action: str,
        evidence: list[Mapping] | tuple[Mapping, ...] = (),
        now_ts: float | None = None,
        note: str = "",
        artifact_sha256: str = "",
        action_id: str = "",
    ) -> dict | None:
        """Create or advance one public-life arc for a meaningful life action."""
        if action not in {"create_art", "explore_pixiv", "explore_web", "publish_qzone", "journal"}:
            return None
        now = time.time() if now_ts is None else now_ts
        raw_topic = ""
        found_sha = artifact_sha256 or ""
        for item in evidence:
            if isinstance(item, Mapping):
                if not raw_topic:
                    raw_topic = str(
                        item.get("topic") or item.get("title") or item.get("prompt") or ""
                    ).strip()
                if not found_sha and isinstance(item.get("sha256"), str):
                    found_sha = item["sha256"].strip()
            if raw_topic and found_sha:
                break
        topic = _clean_obsession_topic(raw_topic)
        if not topic:
            return None
        active = await self.store.list_active_obsessions(
            persona_id, include_owner_private=False, now=now,
        )
        matched = next(
            (
                arc for arc in reversed(active)
                if _topics_match(arc.get("topic", ""), topic)
            ),
            None,
        )
        if matched is not None:
            current_stage = str(matched.get("stage") or "discovery")
            if action == "create_art":
                next_stage = "showcase" if current_stage in {"breakthrough", "showcase"} else "breakthrough"
            elif action == "publish_qzone":
                next_stage = "completed" if current_stage == "showcase" else "showcase"
            else:
                next_stage = "tinkering" if current_stage == "discovery" else current_stage
            milestone_note = (
                " ".join(str(note or "").split())[:120]
                or (f"画了一张关于{topic[:24]}的新图" if action == "create_art"
                    else f"分享了关于{topic[:24]}的动态" if action == "publish_qzone"
                    else f"继续了解：{topic[:36]}")
            )
            return await self.on_milestone(
                persona_id=persona_id,
                arc_id=matched["arc_id"],
                stage=next_stage,
                note=milestone_note,
                artifact_sha256=found_sha,
                last_action_id=action_id or f"{action}:{uuid.uuid4().hex[:12]}",
                now_ts=now,
            )
        if action not in {"create_art", "explore_pixiv", "explore_web"}:
            return None
        first_note = " ".join(str(note or "").split())[:120] or f"刚注意到：{topic[:40]}"
        row = await self.on_project_start(
            persona_id=persona_id,
            topic=topic,
            now_ts=now,
            scope_tag="public_life",
            initial_note=first_note,
            artifact_sha256=found_sha,
        )
        return row

    async def on_project_start(
        self,
        *,
        persona_id: str,
        topic: str,
        now_ts: float | None = None,
        scope_tag: str = "public_life",
        ttl: float = DEFAULT_ARC_TTL,
        initial_note: str = "First spark",
        artifact_sha256: str = "",
    ) -> dict:
        now = time.time() if now_ts is None else now_ts
        if scope_tag not in {"public_life", "owner_private"}:
            scope_tag = "public_life"
        arc_id = f"arc:{persona_id}:{self.topic_slug(topic)}:{day(now)}"
        artifacts = [artifact_sha256] if artifact_sha256 else []
        row = {"arc_id": arc_id, "persona_id": persona_id, "topic": topic[:100], "stage": "discovery", "intensity": 0.55, "notes": [initial_note[:160] or "First spark"], "artifacts": artifacts, "last_action_id": f"start:{arc_id}", "scope_tag": scope_tag, "started_at": now, "stage_updated_at": now, "expires_at": now + ttl}
        await self._save(row)
        return row

    async def on_milestone(self, *, persona_id: str, stage: str, arc_id: str | None = None, topic: str | None = None, note: str = "", artifact_sha256: str = "", last_action_id: str = "", now_ts: float | None = None) -> dict | None:
        if stage not in STAGES or (stage == "discovery" and last_action_id):
            return None  # rewinds are rejected, never replayed
        now = time.time() if now_ts is None else now_ts
        arcs = await self.store.list_active_obsessions(persona_id, now=now)
        arc = next((a for a in arcs if arc_id and a["arc_id"] == arc_id), None)
        if arc is None and topic:
            arc = next((a for a in arcs if a["topic"].casefold() == topic.casefold()), None)
        if arc is None:
            return None
        if STAGES.index(stage) < STAGES.index(arc["stage"]):
            return None
        if stage == arc["stage"] and last_action_id and last_action_id == arc.get("last_action_id"):
            return None
        notes = arc["notes"]
        if isinstance(notes, str):
            notes = json.loads(notes)
        notes = [*notes, note[:160] or f"Reached {stage}"][-8:]
        artifacts = arc["artifacts"]
        if isinstance(artifacts, str):
            artifacts = json.loads(artifacts)
        if artifact_sha256:
            artifacts = [*artifacts, artifact_sha256][-20:]
        arc.update(stage=stage, intensity=min(1.0, float(arc["intensity"]) + (0.08 if stage in {"breakthrough", "completed"} else 0.035)), notes=notes, artifacts=artifacts, last_action_id=last_action_id or f"{stage}:{uuid.uuid4().hex}", stage_updated_at=now)
        if stage == "completed":
            arc["intensity"] = 0.4
        if arc.get("scope_tag") == "owner_private":
            arc["expires_at"] = now + DEFAULT_ARC_TTL
        await self._save(arc)
        return arc

    async def _save(self, row: dict) -> None:
        def write(conn):
            conn.execute(
                """INSERT INTO obsession_arcs (arc_id,persona_id,topic,stage,intensity,notes_json,artifacts_json,last_action_id,scope_tag,started_at,stage_updated_at,expires_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(arc_id) DO UPDATE SET topic=excluded.topic,stage=excluded.stage,
                intensity=excluded.intensity,notes_json=excluded.notes_json,artifacts_json=excluded.artifacts_json,
                last_action_id=excluded.last_action_id,stage_updated_at=excluded.stage_updated_at,expires_at=excluded.expires_at
                WHERE obsession_arcs.persona_id=excluded.persona_id AND obsession_arcs.scope_tag=excluded.scope_tag""",
                (row["arc_id"], row["persona_id"], row["topic"], row["stage"], row["intensity"], json.dumps(row["notes"], ensure_ascii=False), json.dumps(row["artifacts"]), row["last_action_id"], row["scope_tag"], row["started_at"], row["stage_updated_at"], row["expires_at"]),
            )
        await self.store.run(write)

    async def sync_dossier_projects(self, *, persona_id: str, dossiers: list[Mapping], now_ts: float | None = None) -> list[dict]:
        """Reconcile human-written dossiers without changing their source of truth."""
        now = time.time() if now_ts is None else now_ts
        active = await self.store.list_active_obsessions(persona_id, now=now)
        by_topic = {arc["topic"].casefold(): arc for arc in active}
        synced = []
        for index, dossier in enumerate(dossiers):
            topic = str(dossier.get("topic") or dossier.get("title") or dossier.get("project") or "")
            if not topic:
                continue
            arc = by_topic.get(topic.casefold())
            if arc is None:
                synced.append(await self.on_project_start(persona_id=persona_id, topic=topic, now_ts=now))
            else:
                notes = arc["notes"] if isinstance(arc["notes"], list) else json.loads(arc["notes"])
                note = str(dossier.get("summary") or dossier.get("stage") or "")[:160]
                if note and note not in notes:
                    notes = [*notes, note][-8:]
                    arc["notes"] = notes
                    await self._save(arc)
                synced.append(arc)
        return synced

    async def list_exhibition_items(
        self,
        persona_id: str,
        *,
        include_owner_private: bool = False,
        now_ts: float | None = None,
    ) -> list[dict]:
        """Return strictly read-only exhibition items backed by real evidence/artifacts/notes.

        Never synthesizes placeholder items, never mutates state or boosts intensity on read,
        and enforces the scope_tag firewall so owner_private items never appear unless requested.
        """
        if not persona_id or not isinstance(persona_id, str):
            return []
        now = time.time() if now_ts is None else now_ts
        allowed_scopes = (
            {"public_life", "owner_private"} if include_owner_private else {"public_life"}
        )

        db_path = getattr(self.store, "db_path", None)
        if db_path is not None and str(db_path) != ":memory:" and not Path(db_path).is_file():
            return []

        sql_scopes = "'public_life','owner_private'" if include_owner_private else "'public_life'"

        def read(conn: sqlite3.Connection) -> list[dict]:
            try:
                rows = conn.execute(
                    f"""SELECT * FROM obsession_arcs
                    WHERE persona_id=?
                      AND stage <> 'abandoned'
                      AND (stage = 'completed' OR expires_at > ?)
                      AND scope_tag IN ({sql_scopes})
                    ORDER BY stage_updated_at DESC, started_at DESC, arc_id DESC""",
                    (persona_id, now),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
            return self.store._decode([dict(row) for row in rows])

        run_ro = getattr(self.store, "run_readonly", None)
        if callable(run_ro):
            raw_rows = await run_ro(read)
        else:
            raw_rows = await self.store.list_active_obsessions(
                persona_id, include_owner_private=include_owner_private, now=now,
            )

        items: list[dict] = []
        for row in raw_rows or []:
            if not isinstance(row, Mapping):
                continue
            scope_tag = str(row.get("scope_tag") or "")
            if scope_tag not in allowed_scopes:
                continue
            stage = str(row.get("stage") or "")
            if stage not in STAGES:
                continue
            expires_at = float(row.get("expires_at") or 0.0)
            if stage != "completed" and expires_at <= now:
                continue
            topic = str(row.get("topic") or "").strip()
            if not topic:
                continue

            raw_notes = row.get("notes")
            if raw_notes is None:
                raw_notes = row.get("notes_json")
            if isinstance(raw_notes, str):
                try:
                    raw_notes = json.loads(raw_notes)
                except ValueError:
                    raw_notes = []
            notes = [
                n.strip()
                for n in (raw_notes if isinstance(raw_notes, list) else [])
                if isinstance(n, str) and n.strip()
            ]

            raw_artifacts = row.get("artifacts")
            if raw_artifacts is None:
                raw_artifacts = row.get("artifacts_json")
            if isinstance(raw_artifacts, str):
                try:
                    raw_artifacts = json.loads(raw_artifacts)
                except ValueError:
                    raw_artifacts = []
            artifacts = [
                a.strip() if isinstance(a, str) else dict(a)
                for a in (raw_artifacts if isinstance(raw_artifacts, list) else [])
                if (isinstance(a, str) and a.strip()) or (isinstance(a, Mapping) and bool(a))
            ]

            if not notes and not artifacts:
                continue

            try:
                intensity = float(row.get("intensity", 0.0))
            except (TypeError, ValueError):
                intensity = 0.0
            if not math.isfinite(intensity):
                intensity = 0.0
            started_at = float(row.get("started_at") or 0.0)
            updated_at = float(row.get("stage_updated_at") or started_at)
            items.append(
                {
                    "arc_id": str(row.get("arc_id") or ""),
                    "persona_id": str(row.get("persona_id") or persona_id),
                    "topic": topic,
                    "stage": stage,
                    "status": "completed" if stage == "completed" else "active",
                    "intensity": max(0.0, min(1.0, intensity)),
                    "notes": notes,
                    "artifacts": artifacts,
                    "evidence_count": len(notes) + len(artifacts),
                    "scope_tag": scope_tag,
                    "started_at": started_at,
                    "stage_updated_at": updated_at,
                    "expires_at": expires_at,
                }
            )
        return items


def day(now: float) -> str:
    from .sleep_memory import day_key
    return day_key(now)
