"""Lossless legacy archive and scoped projections in the original host database."""

import hashlib
import json
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text

from astrbot.core.db.po import CompanionHead, CompanionRevision

from .temporal import timeline_time_range

try:
    from astrbot.core.instance_memory import (
        MemoryDatabaseSnapshot,
        MemoryTableSnapshot,
        memory_domain_candidates,
        memory_snapshot_digest,
    )
except ImportError:

    @dataclass(frozen=True)
    class MemoryTableSnapshot:
        """Immutable canonical snapshot of one legacy SQLite table."""

        name: str
        schema: str
        columns: tuple
        rows: tuple

    @dataclass(frozen=True)
    class MemoryDatabaseSnapshot:
        """Immutable canonical snapshot and digest of a legacy SQLite store."""

        tables: tuple
        digest: str

    @dataclass(frozen=True)
    class _MemoryDomainCandidate:
        """Resolved or unresolved native domain candidate for one legacy memory row."""

        memory_id: str
        domain: str | None
        reason: str = ""
        session_id: str = ""

    def memory_snapshot_digest(tables) -> str:
        """Compute canonical SHA-256 digest over ordered table snapshots."""
        digest = hashlib.sha256(b"astrbot-canonical-memory-snapshot-v1\0")
        for table in tables:
            header = json.dumps(
                [table.name, table.schema, list(table.columns), len(table.rows)],
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            digest.update(header)
            digest.update(b"\0")
            for row in table.rows:
                encoded_row = json.dumps(
                    [
                        ["blob", value.hex()]
                        if isinstance(value, bytes)
                        else ["scalar", value]
                        for value in row
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
                digest.update(encoded_row)
                digest.update(b"\0")
        return digest.hexdigest()

    def memory_domain_candidates(snapshot, conversations):
        """Resolve legacy memory rows to exact 6-tuple native companion domains."""
        persona_by_origin = {}
        for origin, persona in conversations:
            if (
                not isinstance(origin, str)
                or not origin
                or not isinstance(persona, str)
                or not persona
            ):
                raise ValueError("Invalid conversation persona target mapping")
            if origin in persona_by_origin and persona_by_origin[origin] != persona:
                raise ValueError("Conflicting persona mapping for conversation origin")
            persona_by_origin[origin] = persona
        memories_table = next(
            (table for table in snapshot.tables if table.name == "memories"), None
        )
        if memories_table is None:
            return ()
        results = []
        for values in memories_table.rows:
            row = dict(zip(memories_table.columns, values, strict=True))
            memory_id = str(row.get("id") or "").strip()
            session_id = str(row.get("session_id") or "").strip()
            if not memory_id:
                continue
            parts = session_id.split(":")
            if (
                len(parts) != 3
                or parts[1] not in {"FriendMessage", "GroupMessage"}
                or not all(parts)
            ):
                results.append(
                    _MemoryDomainCandidate(
                        memory_id, None, "invalid_session", session_id
                    )
                )
                continue
            scope = str(row.get("scope") or "").strip().lower()
            expected_scope = "private" if parts[1] == "FriendMessage" else "group"
            if scope and scope != expected_scope:
                results.append(
                    _MemoryDomainCandidate(
                        memory_id, None, "scope_mismatch", session_id
                    )
                )
                continue
            self_id = str(
                row.get("bot_id") or row.get("self_id") or row.get("account_id") or ""
            ).strip()
            if not self_id:
                raw_meta = row.get("metadata")
                if isinstance(raw_meta, str) and raw_meta.strip():
                    try:
                        parsed_meta = json.loads(raw_meta)
                        if isinstance(parsed_meta, dict):
                            self_id = str(
                                parsed_meta.get("bot_id")
                                or parsed_meta.get("self_id")
                                or ""
                            ).strip()
                    except ValueError:
                        pass
            if not self_id:
                results.append(
                    _MemoryDomainCandidate(
                        memory_id, None, "account_unknown", session_id
                    )
                )
                continue
            persona = persona_by_origin.get(session_id)
            if not persona:
                results.append(
                    _MemoryDomainCandidate(
                        memory_id, None, "persona_unknown", session_id
                    )
                )
                continue
            domain = json.dumps(
                ["aiocqhttp", parts[0], self_id, persona, parts[1], parts[2]],
                separators=(",", ":"),
            )
            results.append(_MemoryDomainCandidate(memory_id, domain, "", session_id))
        return tuple(results)


async def _append(
    session, domain, kind, identity, payload, *, allowed=True, created_at=None
):
    """Append an archive/table/projection revision in the caller's one transaction.

    Args:
        session: Original locked database transaction; this helper never commits.
        domain: Exact archive or physical account/persona/window domain.
        kind: Native archive/table/memory category.
        identity: Stable original source/table/record identity.
        payload: Already validated private archive or public interpretation.
        allowed: Current projection availability, independent of row retention.
        created_at: Original interpretation timestamp when known.

    Returns:
        Exact current revision, reusing unchanged content without a new revision.
    """
    key = domain, kind, identity
    head = await session.get(CompanionHead, key)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    if head is not None:
        previous = await session.get(CompanionRevision, (*key, head.revision))
        if previous is None:
            raise ValueError("Original import revision is missing")
        if previous.payload == encoded and head.allowed == allowed:
            return head.revision
        revision = head.revision + 1
    else:
        head = CompanionHead(domain=domain, kind=kind, entry_id=identity, revision=0)
        revision = 1
    head.revision, head.allowed = revision, allowed
    session.add(head)
    timestamp_value = (
        float(created_at)
        if type(created_at) in (int, float) and math.isfinite(created_at)
        else time.time()
    )
    session.add(
        CompanionRevision(
            domain=domain,
            kind=kind,
            entry_id=identity,
            revision=revision,
            payload=encoded,
            source_refs="[]",
            created_at=timestamp_value,
        )
    )
    return revision


def _parse_iso_timestamp(value):
    if type(value) in (int, float):
        return float(value) if math.isfinite(value) else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        ts = parsed.timestamp()
        return float(ts) if math.isfinite(ts) else None
    except (ValueError, OverflowError, OSError):
        return None


def _parse_json_object(raw):
    if isinstance(raw, dict):
        return dict(raw), None
    if not isinstance(raw, str) or not raw.strip():
        return {}, None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}, raw
    if isinstance(parsed, dict):
        return parsed, None
    return {}, raw


def _parse_json_list(raw):
    if isinstance(raw, list):
        return list(raw), None
    if not isinstance(raw, str) or not raw.strip():
        return [], None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return [], raw
    if isinstance(parsed, list):
        return parsed, None
    return [], raw


def _finite_number(value, default=None):
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    return default


def _normalize_node_type(raw_type):
    kind = str(raw_type or "").strip().casefold()
    if kind == "bot":
        return "bot"
    if kind in {"user", "person"}:
        return "person"
    return kind or "memory"


def _validate_domain(domain):
    if not isinstance(domain, str) or not domain:
        raise ValueError("Invalid native target domain")
    try:
        parts = json.loads(domain)
    except ValueError as exc:
        raise ValueError("Invalid native target domain JSON") from exc
    if (
        not isinstance(parts, list)
        or len(parts) != 6
        or parts[0] != "aiocqhttp"
        or not all(isinstance(part, str) and part for part in parts)
        or parts[4] not in {"FriendMessage", "GroupMessage"}
    ):
        raise ValueError("Invalid native target domain parts")
    return parts


def _clean_string_list(values):
    cleaned = []
    for item in values:
        if isinstance(item, str):
            text_val = item.strip()
            if text_val and text_val not in cleaned:
                cleaned.append(text_val)
    return cleaned


def _normalize_associations(raw_assoc):
    if not isinstance(raw_assoc, list):
        return []
    normalized = []
    for item in raw_assoc:
        if not isinstance(item, dict):
            continue
        cue = str(item.get("cue") or "").strip()
        tag = str(item.get("tag") or "").strip()
        content = str(item.get("content") or "").strip()
        layer = str(item.get("layer") or "").strip()
        if cue and content:
            normalized.append(
                {"cue": cue, "tag": tag, "content": content, "layer": layer}
            )
    return normalized


async def import_memory_snapshot(
    database,
    snapshot,
    conversations,
    *,
    source_identity,
    expected_previous_digest=None,
):
    """Atomically archive full canonical rows and promote exact scoped projections.

    Args:
        database: Original host SQLite database instance.
        snapshot: Immutable canonical legacy SQLite snapshot and digest.
        conversations: Exact host `(origin, persona_id)` pairs or pre-resolved
            domain candidates used to bind projections to native domains.
        source_identity: Stable original archive source identifier.
        expected_previous_digest: Required CAS for an existing changed import.

    Returns:
        Committed or unchanged import summary including exact projection maps
        for memories, relationships, identities, timeline, and unresolved count.

    Raises:
        ValueError: Snapshot digest, target domain, CAS digest, or native
            correction conflicts. Every archive/projection write then rolls back.
    """
    if not isinstance(source_identity, str) or not source_identity.strip():
        raise ValueError("Original memory archive source_identity is required")
    if (
        not isinstance(snapshot, MemoryDatabaseSnapshot)
        or not isinstance(snapshot.digest, str)
        or memory_snapshot_digest(snapshot.tables) != snapshot.digest
    ):
        raise ValueError("Original memory snapshot digest mismatch")

    archive_id = hashlib.sha256(source_identity.encode()).hexdigest()
    archive_domain = json.dumps(["legacy_memory", archive_id], separators=(",", ":"))
    tables = {table.name: table for table in snapshot.tables}

    memories = tables.get("memories")
    memories_by_id = {}
    if memories is not None:
        for values in memories.rows:
            row = dict(zip(memories.columns, values, strict=True))
            mem_id = str(row.get("id") or "").strip()
            if mem_id:
                memories_by_id[mem_id] = row

    # Support either raw (origin, persona) conversation pairs or pre-built candidates.
    target_list = list(conversations or ())
    if target_list and all(hasattr(item, "domain") for item in target_list):
        resolved_candidates = tuple(target_list)
        conversation_pairs = ()
    else:
        conversation_pairs = tuple(target_list)
        resolved_candidates = memory_domain_candidates(snapshot, conversation_pairs)

    candidate_by_memory = {}
    domain_by_scope_session = {}
    all_target_domains = {}
    for candidate in resolved_candidates:
        mem_id = str(
            getattr(candidate, "memory_id", "") or getattr(candidate, "id", "")
        ).strip()
        cand_domain = getattr(candidate, "domain", None)
        if cand_domain is not None:
            parts = _validate_domain(cand_domain)
            expected_scope = "private" if parts[4] == "FriendMessage" else "group"
            expected_session = f"{parts[1]}:{parts[4]}:{parts[5]}"
            existing_dom = domain_by_scope_session.get(
                (expected_scope, expected_session)
            )
            if existing_dom is not None and existing_dom != cand_domain:
                raise ValueError("Conflicting target domains for legacy session")
            domain_by_scope_session[(expected_scope, expected_session)] = cand_domain
            all_target_domains[cand_domain] = parts
        if mem_id:
            candidate_by_memory[mem_id] = candidate

    # Also register any explicit conversation pairs whose self_id can be inferred from
    # resolved domains or table rows (so timeline/relationships/identities work even if
    # a window has no memory rows yet).
    inferred_self_ids = {parts[2] for parts in all_target_domains.values()}
    single_self_id = next(iter(inferred_self_ids)) if len(inferred_self_ids) == 1 else ""
    for origin, persona in conversation_pairs:
        if (
            isinstance(origin, str)
            and isinstance(persona, str)
            and origin
            and persona
            and single_self_id
        ):
            oparts = origin.split(":")
            if (
                len(oparts) == 3
                and oparts[1] in {"FriendMessage", "GroupMessage"}
                and all(oparts)
            ):
                scope_key = "private" if oparts[1] == "FriendMessage" else "group"
                if (scope_key, origin) not in domain_by_scope_session:
                    dom = json.dumps(
                        [
                            "aiocqhttp",
                            oparts[0],
                            single_self_id,
                            persona,
                            oparts[1],
                            oparts[2],
                        ],
                        separators=(",", ":"),
                    )
                    domain_by_scope_session[(scope_key, origin)] = dom
                    all_target_domains[dom] = _validate_domain(dom)

    blocked_memories = set()
    if "review_queue" in tables:
        review_table = tables["review_queue"]
        for values in review_table.rows:
            rq = dict(zip(review_table.columns, values, strict=True))
            rq_status = str(
                rq.get("status") or rq.get("review_status") or ""
            ).strip().lower()
            rq_mem_id = str(rq.get("memory_id") or "").strip()
            if rq_mem_id and rq_status in {"pending", "quarantined", "rejected"}:
                blocked_memories.add(rq_mem_id)

    nodes_by_id = {}
    if "knowledge_nodes" in tables:
        node_table = tables["knowledge_nodes"]
        nodes_by_id = {
            str(row.get("id") or ""): row
            for values in node_table.rows
            if (row := dict(zip(node_table.columns, values, strict=True))).get("id")
        }

    legacy_graph_by_memory = {}
    if "knowledge_edges" in tables:
        edge_table = tables["knowledge_edges"]
        for values in edge_table.rows:
            edge = dict(zip(edge_table.columns, values, strict=True))
            edge_status = str(edge.get("review_status") or "").strip().lower()
            if edge_status in {"pending", "quarantined", "rejected"}:
                continue
            src_mem_id = str(edge.get("source_memory_id") or "").strip()
            if not src_mem_id or src_mem_id in blocked_memories:
                continue
            mem_row = memories_by_id.get(src_mem_id)
            if mem_row is None:
                continue
            edge_scope = str(edge.get("scope") or "").strip().lower()
            mem_scope = str(mem_row.get("scope") or "").strip().lower()
            if edge_scope and mem_scope and edge_scope != mem_scope:
                continue
            edge_session = str(edge.get("session_id") or "").strip()
            mem_session = str(mem_row.get("session_id") or "").strip()
            if edge_session and mem_session and edge_session != mem_session:
                continue
            edge_group = str(edge.get("group_id") or "").strip()
            mem_group = str(mem_row.get("group_id") or "").strip()
            if edge_group and mem_group and edge_group != mem_group:
                continue
            src_node = nodes_by_id.get(str(edge.get("source_node_id") or ""))
            dst_node = nodes_by_id.get(str(edge.get("target_node_id") or ""))
            if src_node is None or dst_node is None:
                continue
            src_type = _normalize_node_type(
                src_node.get("node_type") or src_node.get("type") or src_node.get("kind")
            )
            dst_type = _normalize_node_type(
                dst_node.get("node_type") or dst_node.get("type") or dst_node.get("kind")
            )
            src_label = str(
                src_node.get("label") or src_node.get("name") or src_node.get("id") or ""
            ).strip()
            dst_label = str(
                dst_node.get("label") or dst_node.get("name") or dst_node.get("id") or ""
            ).strip()
            if not src_label or not dst_label:
                continue
            edge_meta, _ = _parse_json_object(edge.get("metadata"))
            relation_type = str(edge.get("relation_type") or "").strip()
            edge_content = str(
                edge.get("evidence")
                or edge_meta.get("content")
                or dst_label
                or mem_row.get("content")
                or ""
            ).strip()
            edge_layer = str(edge_meta.get("layer") or "").strip()
            src_entity_id = str(
                src_node.get("entity_id") or src_node.get("canonical_id") or ""
            ).strip()
            dst_entity_id = str(
                dst_node.get("entity_id") or dst_node.get("canonical_id") or ""
            ).strip()
            graph_entry = {
                "source_type": src_type,
                "source_label": src_label,
                "target_type": dst_type,
                "target_label": dst_label,
                "tag": relation_type,
                "content": edge_content,
                "layer": edge_layer,
            }
            if src_entity_id:
                graph_entry["source_id"] = src_entity_id
            if dst_entity_id:
                graph_entry["target_id"] = dst_entity_id
            legacy_graph_by_memory.setdefault(src_mem_id, []).append(graph_entry)

    for mem_id, edge_list in legacy_graph_by_memory.items():
        edge_list.sort(
            key=lambda item: (
                item["source_type"],
                item["source_label"],
                item.get("source_id", ""),
                item["target_type"],
                item["target_label"],
                item.get("target_id", ""),
                item["tag"],
                item["content"],
                item["layer"],
            )
        )

    target_signature = hashlib.sha256(
        json.dumps(
            sorted(
                (
                    str(
                        getattr(cand, "memory_id", "") or getattr(cand, "id", "")
                    ),
                    getattr(cand, "domain", None),
                    str(getattr(cand, "reason", "") or ""),
                )
                for cand in resolved_candidates
            ),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()

    blocked_batches = set()
    if "chat_import_batches" in tables:
        batch_table = tables["chat_import_batches"]
        for values in batch_table.rows:
            batch = dict(zip(batch_table.columns, values, strict=True))
            batch_id = str(batch.get("id") or "").strip()
            batch_state = str(
                batch.get("state") or batch.get("status") or ""
            ).strip().lower()
            if batch_id and batch_state not in {"", "completed", "done", "imported"}:
                blocked_batches.add(batch_id)

    # Track per-domain observed entity IDs and local display names to prevent
    # cross-window alias leakage during identity projection.
    local_names_by_domain_entity = {}
    observed_entities_by_domain = {}

    for mem_id, candidate in candidate_by_memory.items():
        if candidate.domain is None:
            continue
        mem_row = memories_by_id.get(mem_id)
        if mem_row is None or mem_id in blocked_memories:
            continue
        subj_id = str(mem_row.get("subject_id") or "").strip()
        if subj_id:
            observed_entities_by_domain.setdefault(candidate.domain, set()).add(subj_id)

    timeline_items = {}
    timeline_msg_by_id = {}
    if "timeline" in tables:
        tl_table = tables["timeline"]
        for values in tl_table.rows:
            tl = dict(zip(tl_table.columns, values, strict=True))
            tl_id = str(tl.get("id") or "").strip()
            if not tl_id:
                continue
            batch_id = str(tl.get("import_batch_id") or "").strip()
            if batch_id and batch_id in blocked_batches:
                continue
            tl_meta, _ = _parse_json_object(tl.get("metadata"))
            meta_mem_id = str(tl_meta.get("memory_id") or "").strip()
            if meta_mem_id and meta_mem_id in blocked_memories:
                continue
            tl_session = str(tl.get("session_id") or "").strip()
            tl_parts = tl_session.split(":")
            if (
                len(tl_parts) != 3
                or tl_parts[1] not in {"FriendMessage", "GroupMessage"}
                or not all(tl_parts)
            ):
                continue
            tl_scope = str(tl.get("scope") or "").strip().lower()
            expected_scope = "private" if tl_parts[1] == "FriendMessage" else "group"
            if tl_scope and tl_scope != expected_scope:
                continue
            tl_group = str(tl.get("group_id") or "").strip()
            if expected_scope == "group" and tl_group and tl_group != tl_parts[2]:
                continue
            if (
                expected_scope == "private"
                and tl_parts[1] == "FriendMessage"
                and tl_group
                and tl_group != tl_parts[2]
            ):
                continue
            tl_domain = domain_by_scope_session.get((expected_scope, tl_session))
            if tl_domain is None:
                continue
            tl_occurred_at = str(tl.get("occurred_at") or "").strip()
            if tl_occurred_at and not timeline_time_range(tl_occurred_at):
                tl_occurred_at = ""
            tl_created_raw = str(tl.get("created_at") or "").strip()
            tl_created = (
                _parse_iso_timestamp(tl_occurred_at)
                or _parse_iso_timestamp(tl_created_raw)
                or 0.0
            )
            try:
                source_sequence = int(tl.get("source_sequence") or 0)
            except (TypeError, ValueError):
                source_sequence = 0
            tl_msg_id = str(tl.get("message_id") or "").strip()
            if tl_msg_id:
                timeline_msg_by_id[tl_id] = tl_msg_id
            tl_subject_id = str(tl.get("subject_id") or "").strip()
            tl_object_id = str(tl.get("object_id") or "").strip()
            for entity_id in (tl_subject_id, tl_object_id):
                if entity_id:
                    observed_entities_by_domain.setdefault(tl_domain, set()).add(
                        entity_id
                    )
            sender_name = str(
                tl_meta.get("sender_name") or tl_meta.get("display_name") or ""
            ).strip()
            if tl_subject_id and sender_name:
                local_names_by_domain_entity.setdefault(
                    (tl_domain, tl_subject_id), set()
                ).add(sender_name)
            tl_payload = {
                "content": str(tl.get("content") or ""),
                "event_type": str(tl.get("event_type") or ""),
                "import_batch_id": batch_id,
                "interpretation": "retained_legacy_timeline",
                "legacy_metadata": tl_meta,
                "message_id": tl_msg_id,
                "object_id": tl_object_id,
                "occurred_at": tl_occurred_at,
                "provenance": {
                    "kind": "retained_legacy_timeline",
                    "original_source_verified": False,
                },
                "retention_class": str(tl.get("retention_class") or "normal"),
                "source_sequence": source_sequence,
                "subject_id": tl_subject_id,
                "_legacy_import": {
                    "archive_id": archive_id,
                    "original_timeline_id": tl_id,
                    "original_created_at": tl_created_raw,
                },
            }
            timeline_items[tl_id] = {
                "domain": tl_domain,
                "raw_id": tl_id,
                "payload": tl_payload,
                "created_at": tl_created,
            }

    relationship_items = {}
    if "relationship_edges" in tables:
        rel_table = tables["relationship_edges"]
        for values in rel_table.rows:
            rel = dict(zip(rel_table.columns, values, strict=True))
            rel_id = str(rel.get("id") or "").strip()
            rel_status = str(rel.get("review_status") or "").strip().lower()
            if rel_status in {"pending", "quarantined", "rejected"}:
                continue
            src_mem_id = str(rel.get("source_memory_id") or "").strip()
            if src_mem_id and src_mem_id in blocked_memories:
                continue
            subj_kind = str(rel.get("subject_kind") or "").strip()
            subj_id = str(rel.get("subject_id") or "").strip()
            subj_name = str(rel.get("subject_name") or "").strip()
            obj_kind = str(rel.get("object_kind") or "").strip()
            obj_id = str(rel.get("object_id") or "").strip()
            obj_name = str(rel.get("object_name") or "").strip()
            relation_type = str(rel.get("relation_type") or "").strip()
            if (
                not rel_id
                or not relation_type
                or not subj_kind
                or not obj_kind
            ):
                continue
            rel_session = str(rel.get("session_id") or "").strip()
            rel_parts = rel_session.split(":")
            if (
                len(rel_parts) != 3
                or rel_parts[1] not in {"FriendMessage", "GroupMessage"}
                or not all(rel_parts)
            ):
                continue
            rel_scope = str(rel.get("scope") or "").strip().lower()
            expected_scope = "private" if rel_parts[1] == "FriendMessage" else "group"
            if rel_scope and rel_scope != expected_scope:
                continue
            rel_group = str(rel.get("group_id") or "").strip()
            if expected_scope == "group" and rel_group and rel_group != rel_parts[2]:
                continue
            if (
                expected_scope == "private"
                and rel_parts[1] == "FriendMessage"
                and rel_group
                and rel_group != rel_parts[2]
            ):
                continue
            rel_domain = domain_by_scope_session.get((expected_scope, rel_session))
            if rel_domain is None:
                continue
            dom_parts = all_target_domains[rel_domain]
            self_id = dom_parts[2]
            window_target_id = dom_parts[5]

            src_node_type = (
                "bot"
                if subj_kind == "bot"
                else ("person" if subj_kind in {"user", "person"} else subj_kind)
            )
            dst_node_type = (
                "bot"
                if obj_kind == "bot"
                else ("person" if obj_kind in {"user", "person"} else obj_kind)
            )

            if (
                subj_kind == "bot"
                and subj_id.isascii()
                and subj_id.isdigit()
                and subj_id != self_id
            ):
                continue
            if (
                obj_kind == "bot"
                and obj_id.isascii()
                and obj_id.isdigit()
                and obj_id != self_id
            ):
                continue

            if dom_parts[4] == "FriendMessage" and (
                (
                    subj_kind in {"user", "person"}
                    and subj_id
                    and subj_id != window_target_id
                )
                or (
                    obj_kind in {"user", "person"}
                    and obj_id
                    and obj_id != window_target_id
                )
            ):
                continue

            actual_subj_id = self_id if subj_kind == "bot" and not subj_id else subj_id
            actual_obj_id = self_id if obj_kind == "bot" and not obj_id else obj_id
            for e_kind, e_id, e_name in (
                (subj_kind, subj_id, subj_name),
                (obj_kind, obj_id, obj_name),
            ):
                actual_id = self_id if e_kind == "bot" and not e_id else e_id
                if actual_id:
                    observed_entities_by_domain.setdefault(rel_domain, set()).add(
                        actual_id
                    )
                    if e_name:
                        local_names_by_domain_entity.setdefault(
                            (rel_domain, actual_id), set()
                        ).add(e_name)

            rel_meta, _ = _parse_json_object(rel.get("metadata"))
            rel_created_raw = str(rel.get("created_at") or "").strip()
            rel_occurred_at = str(
                rel.get("occurred_at") or rel_meta.get("occurred_at") or ""
            ).strip()
            rel_created = 0.0
            for ts_candidate in (rel_occurred_at, rel_created_raw):
                if not ts_candidate:
                    continue
                try:
                    parsed_ts = datetime.fromisoformat(
                        ts_candidate.replace("Z", "+00:00")
                    )
                    if parsed_ts.tzinfo is None:
                        parsed_ts = parsed_ts.replace(tzinfo=UTC)
                    rel_created = parsed_ts.timestamp()
                    break
                except (ValueError, OverflowError, OSError):
                    pass

            tl_ref_id = str(
                rel.get("timeline_id") or rel_meta.get("timeline_id") or ""
            ).strip()
            tl_message_id = str(
                rel.get("timeline_message_id")
                or rel.get("message_id")
                or rel_meta.get("timeline_message_id")
                or rel_meta.get("message_id")
                or timeline_msg_by_id.get(tl_ref_id, "")
                or ""
            ).strip()
            rel_content = str(
                rel.get("evidence")
                or rel.get("content")
                or rel.get("summary")
                or f"{subj_name or actual_subj_id} {relation_type} {obj_name or actual_obj_id}"
            ).strip()
            rel_payload = {
                "subject_kind": src_node_type,
                "subject_id": actual_subj_id,
                "subject_name": subj_name,
                "object_kind": dst_node_type,
                "object_id": actual_obj_id,
                "object_name": obj_name,
                "relation_type": relation_type,
                "content": rel_content,
                "layer": str(rel.get("layer") or rel_meta.get("layer") or ""),
                "confidence": _finite_number(rel.get("confidence")),
                "visibility": str(rel.get("visibility") or "internal"),
                "occurred_at": rel_occurred_at,
                "source_memory_id": src_mem_id,
                "timeline_message_id": tl_message_id,
                "interpretation": "retained_legacy_relationship",
                "provenance": {
                    "kind": "retained_legacy_relationship",
                    "original_source_verified": False,
                },
                "_legacy_import": {
                    "archive_id": archive_id,
                    "original_relationship_id": rel_id,
                    "original_created_at": rel_created_raw,
                },
            }
            relationship_items[rel_id] = {
                "domain": rel_domain,
                "raw_id": rel_id,
                "payload": rel_payload,
                "created_at": rel_created,
            }

    identity_items = {}
    if "identities" in tables:
        ident_table = tables["identities"]
        for values in ident_table.rows:
            ident = dict(zip(ident_table.columns, values, strict=True))
            ident_id = str(ident.get("id") or "").strip()
            entity_kind = str(ident.get("entity_kind") or "user").strip()
            entity_id = str(
                ident.get("entity_id") or ident.get("user_id") or ident_id
            ).strip()
            if (
                not ident_id
                or not entity_id
                or entity_kind not in {"user", "person", "bot"}
            ):
                continue
            raw_aliases, _ = _parse_json_list(ident.get("aliases"))
            candidate_names = _clean_string_list(raw_aliases)
            display_name = str(
                ident.get("display_name") or ident.get("name") or ""
            ).strip()
            ident_created_raw = str(
                ident.get("created_at") or ident.get("updated_at") or ""
            ).strip()
            ident_created = 0.0
            if ident_created_raw:
                try:
                    parsed_ts = datetime.fromisoformat(
                        ident_created_raw.replace("Z", "+00:00")
                    )
                    if parsed_ts.tzinfo is None:
                        parsed_ts = parsed_ts.replace(tzinfo=UTC)
                    ident_created = parsed_ts.timestamp()
                except (ValueError, OverflowError, OSError):
                    pass

            # Determine which resolved domains are authorized to receive this identity.
            ident_session = str(ident.get("session_id") or "").strip()
            ident_scope = str(ident.get("scope") or "").strip().lower()
            target_domains = []
            if entity_kind == "bot":
                for dom, dom_parts in all_target_domains.items():
                    if (
                        entity_id.isascii()
                        and entity_id.isdigit()
                        and entity_id != dom_parts[2]
                    ):
                        continue
                    if ident_session:
                        expected_session = f"{dom_parts[1]}:{dom_parts[4]}:{dom_parts[5]}"
                        if ident_session != expected_session:
                            continue
                    target_domains.append((dom, dom_parts))
            else:
                if ident_session:
                    iparts = ident_session.split(":")
                    if (
                        len(iparts) == 3
                        and iparts[1] in {"FriendMessage", "GroupMessage"}
                        and all(iparts)
                    ):
                        expected_scope = (
                            "private" if iparts[1] == "FriendMessage" else "group"
                        )
                        if not ident_scope or ident_scope == expected_scope:
                            dom = domain_by_scope_session.get(
                                (expected_scope, ident_session)
                            )
                            if dom is not None:
                                dom_parts = all_target_domains[dom]
                                if (
                                    dom_parts[4] != "FriendMessage"
                                    or dom_parts[5] == entity_id
                                ):
                                    target_domains.append((dom, dom_parts))
                else:
                    for dom, dom_parts in all_target_domains.items():
                        if dom_parts[4] == "FriendMessage":
                            if dom_parts[5] == entity_id:
                                target_domains.append((dom, dom_parts))
                        elif entity_id in observed_entities_by_domain.get(dom, ()):
                            target_domains.append((dom, dom_parts))

            raw_role = str(ident.get("role") or "unknown").strip() or "unknown"
            ident_confidence = _finite_number(ident.get("confidence"))

            for dom, dom_parts in target_domains:
                actual_entity_id = (
                    dom_parts[2] if entity_kind == "bot" else entity_id
                )
                direct_names = local_names_by_domain_entity.get(
                    (dom, actual_entity_id), set()
                )
                foreign_names = set()
                for (other_dom, other_eid), names in local_names_by_domain_entity.items():
                    if other_eid == actual_entity_id and other_dom != dom:
                        foreign_names.update(names)
                foreign_only = foreign_names - direct_names

                if dom_parts[4] == "FriendMessage":
                    private_local = set(direct_names) | set(
                        [display_name] if display_name and display_name not in foreign_only else []
                    )
                    for name in candidate_names:
                        if name in direct_names:
                            private_local.add(name)
                    scoped_aliases = [
                        name
                        for name in candidate_names
                        if name in private_local or name not in foreign_only
                    ]
                    scoped_display = (
                        display_name
                        if (not display_name or display_name in private_local or display_name not in foreign_only)
                        else (next(iter(sorted(direct_names)), actual_entity_id))
                    )
                else:
                    group_local = set(direct_names)
                    if display_name and display_name not in foreign_only:
                        group_local.add(display_name)
                    scoped_aliases = [
                        name
                        for name in candidate_names
                        if name in group_local or name not in foreign_only
                    ]
                    scoped_display = (
                        display_name
                        if (not display_name or display_name in group_local or display_name not in foreign_only)
                        else (next(iter(sorted(direct_names)), actual_entity_id))
                    )

                if scoped_display and scoped_display in scoped_aliases:
                    scoped_aliases = [
                        alias for alias in scoped_aliases if alias != scoped_display
                    ]
                ident_content = str(
                    ident.get("notes")
                    or ident.get("summary")
                    or ident.get("content")
                    or (
                        f"{scoped_display or actual_entity_id} ({actual_entity_id})"
                        + (
                            f" aliases: {', '.join(scoped_aliases)}"
                            if scoped_aliases
                            else ""
                        )
                    )
                ).strip()
                ident_payload = {
                    "entity_kind": "bot" if entity_kind == "bot" else "person",
                    "entity_id": actual_entity_id,
                    "display_name": scoped_display,
                    "aliases": scoped_aliases,
                    "content": ident_content,
                    "confidence": ident_confidence,
                    "authority": "retained_observation_only",
                    "role_escalation": "forbidden",
                    "legacy_observed_role": raw_role,
                    "interpretation": "retained_legacy_identity",
                    "provenance": {
                        "kind": "retained_legacy_identity",
                        "original_source_verified": False,
                    },
                    "_legacy_import": {
                        "archive_id": archive_id,
                        "original_identity_id": ident_id,
                        "original_created_at": ident_created_raw,
                    },
                }
                scoped_item_key = f"{dom}::{ident_id}"
                identity_items[scoped_item_key] = {
                    "domain": dom,
                    "raw_id": ident_id,
                    "payload": ident_payload,
                    "created_at": ident_created,
                }

    async with database.get_db() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        root_key = archive_domain, "legacy_memory_import", archive_id
        head = await session.get(CompanionHead, root_key)
        root = (
            await session.get(CompanionRevision, (*root_key, head.revision))
            if head
            else None
        )
        previous = json.loads(root.payload) if root is not None else {}
        if (
            previous
            and previous.get("digest") == snapshot.digest
            and previous.get("targets") == target_signature
            and previous.get("projection_version") == 4
        ):
            return {
                "state": "unchanged",
                "digest": snapshot.digest,
                "memories": previous["memories"],
                "relationships": previous.get("relationships", {}),
                "identities": previous.get("identities", {}),
                "timeline": previous.get("timeline", {}),
                "unresolved_count": previous.get("unresolved_count", 0),
            }
        if previous and expected_previous_digest != previous.get("digest"):
            raise ValueError(
                "Original memory archive changed; expected_previous_digest mismatch"
            )
        prior = previous.get("memories", {})
        projections, unresolved = {}, 0
        for candidate in resolved_candidates:
            identity = str(
                getattr(candidate, "memory_id", "") or getattr(candidate, "id", "")
            ).strip()
            if not identity:
                continue
            if candidate.domain is None:
                unresolved += 1
                continue
            row = memories_by_id.get(identity)
            if row is None:
                unresolved += 1
                continue
            dom_parts = all_target_domains[candidate.domain]
            tags_list, unparsed_tags = _parse_json_list(row.get("tags"))
            meta, unparsed_meta = _parse_json_object(row.get("metadata"))
            raw_subject = str(row.get("subject_id") or "").strip()
            if not raw_subject:
                raw_subject = (
                    dom_parts[5]
                    if json.loads(candidate.domain)[4] == "FriendMessage"
                    else dom_parts[2]
                )
            raw_created = str(row.get("created_at") or "").strip()
            occurred_at = str(
                row.get("occurred_at") or meta.get("occurred_at") or ""
            ).strip()
            valid_from = str(
                row.get("valid_from") or meta.get("valid_from") or ""
            ).strip()
            valid_to = str(
                row.get("valid_to") or meta.get("valid_to") or ""
            ).strip()
            payload = {
                "content": str(row.get("content") or ""),
                "memory_type": str(row.get("memory_type") or "observation"),
                "subject_id": raw_subject,
                "confidence": _finite_number(row.get("confidence")),
                "visibility": str(row.get("visibility") or "internal"),
                "occurred_at": occurred_at,
                "valid_from": valid_from,
                "valid_to": valid_to,
                "interpretation": "legacy_memory",
                "provenance": {
                    "kind": "retained_legacy_interpretation",
                    "original_source_verified": False,
                },
                "_legacy_import": {
                    "archive_id": archive_id,
                    "original_memory_id": identity,
                    "original_created_at": raw_created,
                },
            }
            if row.get("evidence"):
                payload["evidence"] = str(row["evidence"])
            clean_tags = _clean_string_list(tags_list)
            if clean_tags:
                payload["tags"] = clean_tags
            for list_key in ("topics", "key_facts", "participants"):
                raw_val = meta.get(list_key)
                if isinstance(raw_val, list):
                    cleaned = _clean_string_list(raw_val)
                    if cleaned:
                        payload[list_key] = cleaned
            for text_key in (
                "canonical_summary",
                "persona_summary",
                "routine_check_notes",
                "sayability",
                "reality_level",
            ):
                raw_val = meta.get(text_key)
                if isinstance(raw_val, str) and raw_val.strip():
                    payload[text_key] = raw_val.strip()
            if isinstance(meta.get("time_range"), dict):
                payload["time_range"] = meta["time_range"]
            assoc = _normalize_associations(meta.get("associations"))
            if assoc:
                payload["associations"] = assoc
            unparsed = {}
            if unparsed_tags is not None:
                unparsed["tags"] = unparsed_tags
            if unparsed_meta is not None:
                unparsed["metadata"] = unparsed_meta
            if unparsed:
                payload["legacy_semantic_unparsed"] = unparsed
            graph_edges = legacy_graph_by_memory.get(identity)
            if graph_edges:
                payload["_legacy_graph"] = graph_edges

            review_status = str(row.get("review_status") or "").strip().lower()
            mem_status = str(row.get("status") or "active").strip().lower()
            mem_batch = str(
                row.get("import_batch_id") or meta.get("import_batch_id") or ""
            ).strip()
            allowed = (
                identity not in blocked_memories
                and review_status not in {"pending", "quarantined", "rejected"}
                and mem_status not in {"deleted", "archived", "rejected", "superseded"}
                and not bool(row.get("deleted_at"))
                and (not mem_batch or mem_batch not in blocked_batches)
            )
            projection_hash = hashlib.sha256(
                json.dumps(
                    [payload, allowed],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode()
            ).hexdigest()
            previous_memory = prior.get(identity)
            if (
                previous_memory is not None
                and previous_memory["domain"] == candidate.domain
                and previous_memory["projection_hash"] == projection_hash
            ):
                projections[identity] = previous_memory
                continue
            native_id = hashlib.sha256(
                json.dumps(
                    [archive_id, identity], separators=(",", ":")
                ).encode()
            ).hexdigest()
            native_key = candidate.domain, "memory", native_id
            native = await session.get(CompanionHead, native_key)
            if native is not None and (
                previous_memory is None
                or previous_memory["domain"] != candidate.domain
                or previous_memory["memory_id"] != native_id
                or native.revision != previous_memory["revision"]
            ):
                raise ValueError(
                    "Newer native memory conflicts with retained source edit"
                )
            created_at = 0.0
            if raw_created:
                try:
                    original_time = datetime.fromisoformat(
                        raw_created.replace("Z", "+00:00")
                    )
                    if original_time.tzinfo is None:
                        original_time = original_time.replace(tzinfo=UTC)
                    created_at = original_time.timestamp()
                except (ValueError, OverflowError, OSError):
                    pass
            revision = await _append(
                session, *native_key, payload, allowed=allowed, created_at=created_at
            )
            projections[identity] = {
                "domain": candidate.domain,
                "memory_id": native_id,
                "revision": revision,
                "projection_hash": projection_hash,
            }
        for identity, old in prior.items():
            if (
                identity in projections
                and projections[identity]["domain"] == old["domain"]
            ):
                continue
            key = old["domain"], "memory", old["memory_id"]
            native = await session.get(CompanionHead, key)
            if native is None or native.revision != old["revision"]:
                raise ValueError(
                    "Native memory conflicts with source removal or retarget"
                )
            record = await session.get(CompanionRevision, (*key, native.revision))
            await _append(
                session,
                *key,
                json.loads(record.payload),
                allowed=False,
                created_at=record.created_at,
            )

        category_projections = {}
        for root_field, head_kind, id_field, current_items in (
            (
                "relationships",
                "retained_relationship",
                "relationship_id",
                relationship_items,
            ),
            ("identities", "retained_identity", "identity_id", identity_items),
            ("timeline", "retained_timeline", "timeline_id", timeline_items),
        ):
            prior_map = previous.get(root_field, {})
            next_map = {}
            for item_key, spec in current_items.items():
                item_domain = spec["domain"]
                raw_id = spec["raw_id"]
                item_payload = spec["payload"]
                item_hash = hashlib.sha256(
                    json.dumps(
                        item_payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode()
                ).hexdigest()
                prev_entry = prior_map.get(item_key)
                if (
                    prev_entry is not None
                    and prev_entry["domain"] == item_domain
                    and prev_entry["projection_hash"] == item_hash
                ):
                    next_map[item_key] = prev_entry
                    continue
                native_entry_id = hashlib.sha256(
                    json.dumps(
                        [archive_id, head_kind, raw_id], separators=(",", ":")
                    ).encode()
                ).hexdigest()
                entry_key = item_domain, head_kind, native_entry_id
                existing_head = await session.get(CompanionHead, entry_key)
                if existing_head is not None and (
                    prev_entry is None
                    or prev_entry["domain"] != item_domain
                    or prev_entry[id_field] != native_entry_id
                    or existing_head.revision != prev_entry["revision"]
                ):
                    raise ValueError(
                        f"Newer native {head_kind} conflicts with retained source edit"
                    )
                rev = await _append(
                    session,
                    *entry_key,
                    item_payload,
                    allowed=True,
                    created_at=spec["created_at"],
                )
                next_map[item_key] = {
                    "domain": item_domain,
                    id_field: native_entry_id,
                    "revision": rev,
                    "projection_hash": item_hash,
                }
            for item_key, old_entry in prior_map.items():
                if (
                    item_key in next_map
                    and next_map[item_key]["domain"] == old_entry["domain"]
                ):
                    continue
                old_key = old_entry["domain"], head_kind, old_entry[id_field]
                old_head = await session.get(CompanionHead, old_key)
                if old_head is None or old_head.revision != old_entry["revision"]:
                    raise ValueError(
                        f"Native {head_kind} conflicts with source removal or retarget"
                    )
                old_rec = await session.get(
                    CompanionRevision, (*old_key, old_head.revision)
                )
                await _append(
                    session,
                    *old_key,
                    json.loads(old_rec.payload),
                    allowed=False,
                    created_at=old_rec.created_at,
                )
            category_projections[root_field] = next_map
        table_refs = []
        for table in snapshot.tables:
            table_id = hashlib.sha256(table.name.encode()).hexdigest()
            payload = {
                "name": table.name,
                "schema": table.schema,
                "columns": table.columns,
                "rows": [
                    [
                        ["blob", value.hex()]
                        if isinstance(value, bytes)
                        else ["scalar", value]
                        for value in row
                    ]
                    for row in table.rows
                ],
            }
            revision = await _append(
                session, archive_domain, "legacy_memory_table", table_id, payload
            )
            table_refs.append({"id": table_id, "revision": revision})
        await _append(
            session,
            *root_key,
            {
                "digest": snapshot.digest,
                "projection_version": 4,
                "targets": target_signature,
                "tables": table_refs,
                "memories": projections,
                "relationships": category_projections["relationships"],
                "identities": category_projections["identities"],
                "timeline": category_projections["timeline"],
                "unresolved_count": unresolved,
            },
        )
        await session.commit()
    return {
        "state": "committed",
        "digest": snapshot.digest,
        "memories": projections,
        "relationships": category_projections["relationships"],
        "identities": category_projections["identities"],
        "timeline": category_projections["timeline"],
        "unresolved_count": unresolved,
    }


async def load_memory_archive(database, *, source_identity):
    """Rebuild exact canonical snapshot from the original private archive revisions.

    Args:
        database: Original database holding the committed import, without network.
        source_identity: Exact original instance/store identity used during import.

    Returns:
        Verified complete immutable snapshot; no schema is executed or row promoted.

    Raises:
        ValueError: Archive is absent, incomplete or its canonical digest mismatches.
    """
    archive_id = hashlib.sha256(source_identity.encode()).hexdigest()
    domain = json.dumps(["legacy_memory", archive_id], separators=(",", ":"))
    async with database.get_db() as session:
        await session.execute(text("BEGIN"))
        key = domain, "legacy_memory_import", archive_id
        head = await session.get(CompanionHead, key)
        root = (
            await session.get(CompanionRevision, (*key, head.revision))
            if head
            else None
        )
        if root is None:
            raise ValueError("Original memory archive is unavailable")
        payload = json.loads(root.payload)
        tables = []
        for reference in payload["tables"]:
            row = await session.get(
                CompanionRevision,
                (domain, "legacy_memory_table", reference["id"], reference["revision"]),
            )
            if row is None:
                raise ValueError("Original memory table archive is incomplete")
            table = json.loads(row.payload)
            values = tuple(
                tuple(
                    bytes.fromhex(value) if kind == "blob" else value
                    for kind, value in record
                )
                for record in table["rows"]
            )
            tables.append(
                MemoryTableSnapshot(
                    table["name"], table["schema"], tuple(table["columns"]), values
                )
            )
        if memory_snapshot_digest(tables) != payload["digest"]:
            raise ValueError("Original memory archive digest differs")
        return MemoryDatabaseSnapshot(tuple(tables), payload["digest"])
