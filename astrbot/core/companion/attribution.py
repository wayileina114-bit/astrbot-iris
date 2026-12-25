"""Source-bound participant metadata and reversible local attribution errata."""

import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path

from astrbot.core.utils.astrbot_path import get_astrbot_data_path


def token(parts, category, identity):
    """Keep identifiers stable within a bot/persona without exporting account numbers."""
    key = json.dumps([*parts[:4], category, identity], ensure_ascii=False)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def actor(parts, sender, owners):
    if not sender or not isinstance(sender, str):
        return {}
    result = {"actor": token(parts, "account", sender)}
    if sender == parts[2]:
        result["role"] = "自己"
    elif parts[0] == "aiocqhttp" and owners:
        result["role"] = "主人" if sender in owners else "非主人"
    return result


def participants(parts, messages, owners):
    """Separate the actual interlocutors from mentioned accounts and quoted context."""
    speakers = {}
    mentioned = {}
    pokes = []
    for msg in messages:
        uid = msg.get("sender_id")
        if msg.get("source_kind") == "platform_action":
            action = msg.get("platform_action")
            if (
                isinstance(action, dict)
                and action.get("kind") == "poke"
                and action.get("actor_id") == uid
            ):
                target = action.get("target_id")
                if all(
                    isinstance(x, str) and x.isascii() and x.isdigit() and x.strip("0")
                    for x in (uid, target)
                ):
                    pokes.append(
                        {
                            "by": actor(parts, uid, owners),
                            "target": actor(parts, target, owners),
                        }
                    )
            continue
        if msg.get("source_kind") != "platform_message":
            continue
        person = actor(parts, uid, owners)
        if not person:
            continue
        name = msg.get("sender_name")
        if isinstance(name, str) and name.strip() and not name.strip().isdecimal():
            person["nickname"] = " ".join(name.split())[:32]
        speakers[uid] = person
        for target in msg.get("mentions") or ():
            if (
                isinstance(target, str)
                and target
                and target not in mentioned
                and len(mentioned) < 8
            ):
                mentioned[target] = actor(parts, target, owners)
    result = {
        "window_key": token(parts, parts[4], parts[5]),
        "speakers": list(speakers.values()),
    }
    if pokes:
        result["pokes"] = pokes
    if mentioned:
        result["mentions"] = list(mentioned.values())
    return result


def signature(*fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


@lru_cache(maxsize=4)
def _edits(root):
    path = Path(get_astrbot_data_path()) / "companion" / "attribution.json"
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def projected(row, payload):
    """Read-only overlay. Changed revisions, different instances and malformed spans do not match."""
    if row.kind not in {"diary", "reflection"} or not isinstance(payload, dict):
        return payload
    key = "text" if row.kind == "reflection" else "content"
    body = payload.get(key)
    revised = corrected_text(
        row.domain,
        row.kind,
        row.entry_id,
        row.revision,
        row.payload,
        row.source_refs,
        body,
    )
    return payload if body == revised else {**payload, key: revised}


def corrected_text(domain, kind, entry_id, revision, raw, refs, body):
    edits = _edits(os.environ.get("ASTRBOT_ROOT") or os.getcwd())
    if not edits:
        return body
    edit = edits.get(signature(domain, kind, entry_id, revision, raw, refs))
    if not isinstance(edit, list) or len(edit) != 3:
        return body
    start, stop, label = edit
    if not (
        isinstance(body, str)
        and type(start) is int
        and type(stop) is int
        and 0 <= start < stop <= len(body)
        and label in ("这位朋友", "一位朋友", "另一位朋友", "一位群友")
    ):
        return body
    return body[:start] + label + body[stop:]
