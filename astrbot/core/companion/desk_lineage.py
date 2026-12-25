"""Resolve desk ancestry once per snapshot, without granting access to a source."""

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

DESK_NAMESPACES = frozenset(
    {"", "desk", "desk_card", "desk_note", "desk_context", "companion_desk_note"}
)
NATIVE_NAMESPACES = frozenset(
    {"qq", "native", "platform_message", "aiocqhttp", "message"}
)


def desk_card_version(item: Any) -> str:
    """Return the version of the content, independent of position and pin state."""
    if not isinstance(item, Mapping):
        return ""
    payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
    return hashlib.sha256(
        json.dumps(
            [
                item.get("id"),
                item.get("updated_at"),
                payload.get("title"),
                payload.get("text"),
                payload.get("url"),
                payload.get("sha256"),
            ],
            ensure_ascii=True,
        ).encode()
    ).hexdigest()


def desk_ancestry(cards: Mapping, revoked=()) -> dict[str, tuple[str, ...]]:
    """Find the complete set of live parents of each card in a bounded hub.

    Args:
        cards: Candidate cards already scoped to the intended audience.
        revoked: Unavailable roots, including denied grants. Never inferred
            from text or from a card belonging to a different owner.

    Returns:
        Each valid key and its ancestors, nearest first. A missing required
        parent, a changed source version or a cycle invalidates its descendants.
    """
    denied = set(revoked)
    links = {}
    for key, card in cards.items():
        if key in denied or card.get("revoked_ancestor"):
            continue
        payload = card.get("payload") or {}
        if not isinstance(payload, Mapping):
            continue
        refs = [*(card.get("source_refs") or ()), *(payload.get("source_refs") or ())]
        if parent := payload.get("reply_to"):
            refs.insert(
                0, {"source_id": parent, "revision": payload.get("reply_to_version")}
            )
        parents = []
        for ref in refs:
            if isinstance(ref, str):
                ref = {"source_id": ref}
            if (
                not isinstance(ref, Mapping)
                or not isinstance(ref.get("source_id"), str)
                or not ref["source_id"]
            ):
                break
            if ref.get("namespace", "") not in DESK_NAMESPACES:
                continue
            sid = ref["source_id"]
            target = cards.get(sid)
            if sid in denied:
                break
            if target is None:
                # Optional context can rotate out. Explicit withdrawal is
                # recorded on descendants before removing the source.
                if ref.get("source_kind") == "desk_context":
                    continue
                break
            if any(
                card.get(k) and target.get(k) and card[k] != target[k]
                for k in ("domain_hash", "persona_id")
            ):
                break
            source_scope, target_scope = (
                card.get("owner_scope"),
                target.get("owner_scope"),
            )
            if source_scope and target_scope and source_scope != target_scope:
                # A background creation has no dashboard session. A signed-in
                # note may reference it only in its exact private QQ domain.
                if not (
                    target_scope == "owner_private"
                    and target.get("sender") == "companion"
                    and target.get("kind") in {"artwork_card", "dream_card"}
                    and target.get("visibility")
                    == card.get("visibility")
                    == "owner_private"
                    and target.get("persona_id")
                    and target.get("persona_id") == card.get("persona_id")
                    and target.get("domain_hash")
                    and target.get("domain_hash") == card.get("domain_hash")
                ):
                    break
            version = ref.get("revision")
            if version and version not in (
                desk_card_version(target),
                (target.get("payload") or {}).get("version"),
            ):
                break
            parents.append(sid)
        else:
            links[key] = tuple(dict.fromkeys(parents))

    # A worklist, rather than recursive DFS, also rejects cycles and dangling
    # branches without trusting the depth of an imported hub.
    valid: dict[str, tuple[str, ...]] = {}
    while links:
        ready = [k for k, parents in links.items() if all(p in valid for p in parents)]
        if not ready:
            break
        for key in ready:
            parents = links.pop(key)
            valid[key] = tuple(
                dict.fromkeys((*parents, *(a for p in parents for a in valid[p])))
            )
    return valid


def scoped_desk_items(cards: Mapping, revoked, authority) -> set[str]:
    """Validate the heads needed by synchronous capsule and REM readers.

    Args:
        cards: A single canonical hub snapshot, indexed by ID.
        revoked: The hub's explicit withdrawals.
        authority: A trusted (database path, transport scope, domain hash)
            from the running owner binding. Never a path from a desk card.

    Returns:
        Keys whose entire lineage is still valid. If the authority is
        unavailable, unlinked cards remain independent of the failed reads.
    """
    invalid = set(revoked)
    external = {}
    path, scope, domain_hash = authority or (None, None, None)
    for key, item in cards.items():
        if domain_hash and item.get("domain_hash") not in (None, "", domain_hash):
            invalid.add(key)
            continue
        payload = item.get("payload") or {}
        for ref in (
            *(item.get("source_refs") or ()),
            *(payload.get("source_refs") or ()),
        ):
            if (
                isinstance(ref, Mapping)
                and ref.get("namespace", "") not in DESK_NAMESPACES
            ):
                external.setdefault(key, []).append(ref)
    if not path or not scope or not domain_hash:
        invalid.update(external)
    elif cards:
        try:
            with closing(
                sqlite3.connect(
                    Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2
                )
            ) as conn:
                conn.execute("BEGIN")
                for (sid,) in conn.execute(
                    "SELECT source_id FROM external_source_heads "
                    "WHERE scope=? AND namespace='companion_desk_note' AND allowed=0 "
                    "AND source_id IN (SELECT value FROM json_each(?))",
                    (scope, json.dumps(list(cards))),
                ):
                    if sid in cards:
                        invalid.add(sid)
                for key, refs in external.items():
                    if cards[key].get("domain_hash") != domain_hash:
                        invalid.add(key)
                        continue
                    for ref in refs:
                        ns, sid, rev = (
                            ref.get("namespace"),
                            ref.get("source_id"),
                            ref.get("revision"),
                        )
                        if not sid or not rev:
                            invalid.add(key)
                            break
                        if ns in NATIVE_NAMESPACES:
                            found = conn.execute(
                                "SELECT r.content FROM source_heads h JOIN source_revisions r "
                                "USING(scope,source_id,revision) WHERE h.scope=? AND h.source_id=? "
                                "AND h.revision=? AND h.allowed=1 AND h.conflicted=0",
                                (scope, sid, rev),
                            ).fetchone()
                            part = ref.get("part_index")
                            if (
                                found
                                and part is not None
                                and not any(
                                    a.get("position") == part
                                    for a in json.loads(found[0]).get("assets", ())
                                    if isinstance(a, Mapping)
                                )
                            ):
                                found = None
                        else:
                            found = conn.execute(
                                "SELECT 1 FROM external_source_heads WHERE scope=? AND namespace=? "
                                "AND source_id=? AND revision=? AND allowed=1",
                                (scope, ns, sid, rev),
                            ).fetchone()
                        if not found:
                            invalid.add(key)
                            break
        except (OSError, ValueError, TypeError, sqlite3.Error):
            invalid.update(external)
    return set(desk_ancestry(cards, invalid))
