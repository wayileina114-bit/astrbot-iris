"""Evidence links between declared interests, life history and private decisions."""

from __future__ import annotations

import json
import re
import unicodedata
from uuid import uuid4


def key(value):
    return re.sub(
        r"[\W_]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold()
    )


def changes(before, after, declared, removed):
    """Only explicit changes count. Never infer rejection from expiry or eviction."""
    prior = {key(row["topic"]): row for row in before}
    chosen = {key(row["topic"]) for row in declared}
    dropped = {key(topic) for topic in removed if isinstance(topic, str)} - {""}
    result = []
    for row in after:
        name = key(row["topic"])
        if not name or name not in chosen or name in dropped:
            continue
        old = prior.get(name)
        if old and all(old.get(k) == row.get(k) for k in ("progress", "why")):
            continue
        result.append(
            {
                "topic": row["topic"],
                "progress": (row.get("progress") or row.get("why") or "")[:160],
            }
        )
    return result, dropped


async def record_interests(store, persona, entry, dropped, now):
    """One serialized transaction. No owner or chat material enters this store."""
    from .soul.obsession_arcs import DEFAULT_ARC_TTL

    def write(conn):
        rows = conn.execute(
            """SELECT * FROM obsession_arcs WHERE persona_id=? AND scope_tag='public_life'
            AND stage NOT IN ('completed','abandoned') AND expires_at>? ORDER BY stage_updated_at""",
            (persona, now),
        ).fetchall()
        current = {
            key(r["topic"]): r for r in rows if r["arc_id"] not in store.browse_only_ids
        }
        for r in rows:
            if key(r["topic"]) in dropped and r["stage_updated_at"] <= now:
                conn.execute(
                    "UPDATE obsession_arcs SET stage='abandoned',stage_updated_at=? WHERE arc_id=?",
                    (now, r["arc_id"]),
                )
        action_id = "life:" + entry["entry_id"]
        for item in entry.get("interest_updates", ()):
            topic = item["topic"]
            name = key(topic)
            note = item["progress"]
            r = current.get(name)
            if name in dropped:
                continue
            if r is None:
                conn.execute(
                    """INSERT INTO obsession_arcs
                    (arc_id,persona_id,topic,stage,intensity,notes_json,last_action_id,scope_tag,started_at,stage_updated_at,expires_at)
                    VALUES(?,?,?,'discovery',0.55,?,?,'public_life',?,?,?)""",
                    (
                        "arc:life:" + uuid4().hex,
                        persona,
                        topic,
                        json.dumps([note] if note else [], ensure_ascii=False),
                        action_id,
                        now,
                        now,
                        now + DEFAULT_ARC_TTL,
                    ),
                )
                continue
            if (
                not note
                or r["last_action_id"] == action_id
                or r["stage_updated_at"] >= now
            ):
                continue
            notes = json.loads(r["notes_json"])
            if not isinstance(notes, list) or any(key(note) == key(n) for n in notes):
                continue
            conn.execute(
                """UPDATE obsession_arcs SET stage=CASE WHEN stage='discovery' THEN 'tinkering' ELSE stage END,
                intensity=min(1.0,intensity+0.035), notes_json=?,last_action_id=?,stage_updated_at=?,expires_at=max(expires_at,?)
                WHERE arc_id=?""",
                (
                    json.dumps([*notes, note][-8:], ensure_ascii=False),
                    action_id,
                    now,
                    now + DEFAULT_ARC_TTL,
                    r["arc_id"],
                ),
            )

    await store.run(write)


def related(topic, text, updates):
    """Literal subject or a distinctive phrase repeated in independent progress notes."""
    if len(topic) >= 2 and (topic == text or (len(topic) >= 3 and topic in text)):
        return True
    if len(text) < 5:
        return False
    grams = {text[i : i + 5] for i in range(len(text) - 4)}
    seen = set()
    for note in updates:
        words = {note[i : i + 5] for i in range(len(note) - 4)} & grams
        if seen & words:
            return True
        seen.update(words)
    return False


def link_scenes(entries, active):
    """A QQ scene stays a receipt-backed reference, never a milestone."""
    topics = {key(r.get("topic")) for r in active if isinstance(r, dict)}
    notes = {t: set() for t in topics if t}
    for e in entries:
        for item in e.get("interest_updates", ()):
            t = key(item.get("topic"))
            if t in notes:
                notes[t].add(key(item.get("progress")))
    refs = {}
    for e in entries:
        if e.get("grounding") != "confirmed_qq_reply":
            continue
        text = key(e.get("summary"))
        matches = [t for t, updates in notes.items() if related(t, text, updates)]
        if len(matches) == 1:
            refs[e["entry_id"]] = matches[0]
    return refs, notes


def interest_history(entries, active, visible, days):
    """Keep dated, distinct progress outside the short scene window."""
    topics = {key(row.get("topic")) for row in active if row.get("topic")}
    seen = {name: set() for name in topics}
    shown = {row.get("entry_id") for row in visible}
    for row in visible:
        for item in row.get("interest_updates", ()):
            name = key(item.get("topic"))
            if name in seen:
                seen[name].add(key(item.get("progress")))
    evidence = []
    for row in sorted(entries, key=lambda r: r["occurred_at"], reverse=True):
        if (
            row["day"] not in days
            or row["entry_id"] in shown
            or row.get("outcome") != "completed"
            or row.get("desk_by_choice")
            or row["kind"]
            not in {"live_activity", "daily_moment", "explore_web", "explore_pixiv"}
        ):
            continue
        updates = []
        for item in row.get("interest_updates", ()):
            name = key(item.get("topic"))
            progress = key(item.get("progress"))
            if (
                name not in seen
                or not progress
                or progress in seen[name]
                or len(seen[name]) >= 4
            ):
                continue
            seen[name].add(progress)
            updates.append({"topic": item["topic"], "progress": item["progress"][:160]})
        if updates:
            shown.add(row["entry_id"])
            evidence.append(
                {
                    **{k: row[k] for k in ("entry_id", "day", "occurred_at", "kind")},
                    "interest_updates": updates,
                }
            )
            if len(evidence) == 8:
                break
    return evidence


def private_links(payload, items):
    """Reference existing authorized facts by index. Never copy private text into an arc."""
    interests = (payload.get("life_state") or {}).get("active_interests") or []
    scenes = [
        *(payload.get("life_entries") or []),
        *reversed(payload.get("yesterday_life") or []),
        *(payload.get("interest_history") or []),
    ]
    refs, notes = link_scenes(scenes, interests)
    linked_plans = {}
    for i, item in enumerate(items):
        if item.get("_details", {}).get("state") != "active":
            continue
        text = key(item.get("text"))
        hits = [
            topic for topic, values in notes.items() if related(topic, text, values)
        ]
        if len(hits) == 1:
            linked_plans.setdefault(hits[0], []).append(i)
    links = []
    for index, row in enumerate(interests[:5]):
        if not isinstance(row, dict):
            continue
        topic = key(row.get("topic"))
        if len(topic) < 2:
            continue
        matches = []
        for scene in scenes:
            if not isinstance(scene, dict):
                continue
            if any(key(x["topic"]) == topic for x in scene.get("interest_updates", ())):
                matches.append(scene["entry_id"])
            elif refs.get(scene.get("entry_id")) == topic:
                matches.append(scene["entry_id"])
        plans = linked_plans.get(topic, [])
        if matches or plans:
            links.append(
                {
                    "interest_index": index,
                    "related_entry_ids": matches[:8],
                    "related_plan_detail_indexes": plans,
                }
            )
    return links


def interest_paths(arcs, entries, active):
    """Join only visible actions. Separate article titles from self-declared topics."""
    points = {}
    searches = set()
    refs, _ = link_scenes(entries, active)
    for e in entries:
        if name := refs.get(e.get("entry_id")):
            points.setdefault(name, []).append(
                {
                    "topic": name,
                    "progress": e["summary"],
                    "occurred_at": e["occurred_at"],
                    "kind": e["kind"],
                }
            )
            continue
        if e.get("outcome") != "completed":
            continue
        if e.get("kind") == "explore_web":
            from .soul.obsession_arcs import _clean_obsession_topic

            for source in e.get("evidence", []):
                searches.add(key(_clean_obsession_topic(source.get("title"))))
        for item in e.get("interest_updates", ()):
            name = key(item.get("topic"))
            if not name:
                continue
            bucket = points.setdefault(name, [])
            if not any(old["progress"] == item["progress"] for old in bucket):
                bucket.append(
                    {**item, "occurred_at": e["occurred_at"], "kind": e["kind"]}
                )
    declared = {key(item["topic"]): item for item in active}
    result = []
    linked = set()
    for arc in arcs:
        name = key(arc.get("topic"))
        if not name:
            continue
        stage = arc.get("stage", "discovery")
        if (
            name in searches
            and name not in declared
            and stage == "discovery"
            and arc.get("scope_tag") == "public_life"
        ):
            continue
        history = points.get(name, [])
        if arc.get("arc_id", "").startswith("arc:life:"):
            from .life import _timestamp

            history = [
                item
                for item in history
                if (_timestamp(item["occurred_at"]) or 0) >= arc.get("started_at", 0)
            ]
        linked.add(name)
        result.append({**arc, "history": history[:6]})
    for name, history in points.items():
        if (
            name in linked
            or name not in declared
            or not any(x["kind"] != "共同经历" for x in history)
        ):
            continue
        result.append(
            {
                "topic": declared[name]["topic"],
                "stage": "tinkering"
                if sum(x["kind"] != "共同经历" for x in history) > 1
                else "discovery",
                "history": history[:6],
                "notes": [
                    item["progress"]
                    for item in reversed(history[:3])
                    if item["progress"] and item["kind"] != "共同经历"
                ],
            }
        )
    return sorted(
        result,
        key=lambda r: (
            bool(r["history"]),
            r["history"][0]["occurred_at"] if r["history"] else "",
            r.get("stage_updated_at") or 0,
        ),
        reverse=True,
    )


async def identify_browse_only(context, store):
    """Recognize legacy first-result titles by exact public event, not a title heuristic."""
    import time

    from astrbot.core.db.po import CompanionRevision

    from .life import _stream
    from .soul.obsession_arcs import _clean_obsession_topic
    from .soul.service import resolve_soul_persona_id

    persona = resolve_soul_persona_id(context)
    arcs = await store.list_active_obsessions(persona, include_owner_private=False)
    candidates = {
        (a["started_at"], key(a["topic"])): a["arc_id"]
        for a in arcs
        if a.get("stage") == "discovery"
        and a.get("last_action_id") == "start:" + a["arc_id"]
        and a["started_at"] <= time.time()
    }
    if not candidates:
        return
    async with context.companion.database.get_db() as session:
        rows = await session.scalars(
            _stream().where(
                CompanionRevision.created_at.in_([t for t, _ in candidates])
            )
        )
        for row in rows:
            entry = json.loads(row.payload)
            if (
                entry.get("kind") != "explore_web"
                or entry.get("outcome") != "completed"
            ):
                continue
            for src in entry.get("evidence", []):
                match = candidates.get(
                    (row.created_at, key(_clean_obsession_topic(src.get("title"))))
                )
                if match:
                    store.browse_only_ids.add(match)
