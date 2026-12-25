"""Original scoped history lookup on the native archive/source/media owners."""

import base64
import hashlib
import json
import math
import re
from datetime import UTC, datetime

import mcp.types
from sqlalchemy import func, select, text

from astrbot.core.agent.message import ImageSourceReference, SourceReference
from astrbot.core.agent.tool_result import HostToolResult
from astrbot.core.db.po import CompanionHead, CompanionRevision, SourceHead

from .memory_import import _append, load_memory_archive
from .memory_tools import CompanionMemoryTools
from .settings import capability_enabled, memory_scope_enabled
from .temporal import overlaps_time_window, parse_time_intent, timeline_time_range

NAMESPACE = "retained_history"


class RetainedHistory:
    """Read-only lookup over explicitly bound legacy chat and timeline archives."""

    def __init__(self, context):
        self.context, self.authority, self.sources = (
            context,
            context.companion,
            context.sources,
        )
        self.database = self.sources.database
        self.tools = CompanionMemoryTools(context)
        self._active, self._closed = False, False

    def initialize(self):
        """Attach this exact native lifecycle's archive-source namespace."""
        if (
            self._closed
            or getattr(self.context, "companion_retained_history", None)
            not in (None, self)
            or self.sources.external_source_policies.get(NAMESPACE) not in (None, self)
        ):
            raise ValueError("Another retained-history owner is attached")
        self.context.companion_retained_history = self
        self.sources.external_source_policies[NAMESPACE] = self
        self._active = True

    def _current(self, event=None):
        """Recheck exact live owners and actual consumer, without a permission cache."""
        if not (
            self._active
            and not self._closed
            and self.context.companion is self.authority
            and getattr(self.context, "companion_retained_history", None) is self
            and self.sources.external_source_policies.get(NAMESPACE) is self
            and capability_enabled(
                getattr(self.context, "companion_configuration", {}), "memory"
            )
        ):
            return False
        if event is None:
            return True
        owner = event.get_extra("_companion_hook_owner")
        prepared = event.get_extra("_companion_prepared")
        return (
            owner is not None
            and owner.active
            and owner.context is self.context
            and getattr(self.context, "companion_hooks", None) is owner
            and prepared is not None
            and prepared.domain == self.authority.domain(event)
        )

    async def bind(self, *, source_identity, domains, expected_previous_digest=None):
        """Index one exact archived snapshot at explicitly resolved native targets.

        Args:
            source_identity: Stable original source-store identity already archived.
            domains: Trusted exact old self_id:UMO to current native domain mapping.
            expected_previous_digest: Explicit previous binding digest for a change.

        Returns:
            Bound/unchanged state. The canonical archive retains every original
            field; the small lookup projection never claims historical persona.

        Raises:
            ValueError: Scope, original digest or actual lifecycle changed.
        """
        if not self._current() or not isinstance(domains, dict):
            raise ValueError("Retained-history binding owner is unavailable")
        archive_id = hashlib.sha256(source_identity.encode()).hexdigest()
        archive_domain = json.dumps(
            ["legacy_memory", archive_id], separators=(",", ":")
        )
        snapshot = await load_memory_archive(
            self.database, source_identity=source_identity
        )
        for scope, domain in domains.items():
            parts = json.loads(domain)
            if (
                len(parts) != 6
                or parts[0] != "aiocqhttp"
                or not all(isinstance(part, str) and part for part in parts)
                or scope != parts[2] + ":" + parts[1] + ":" + parts[4] + ":" + parts[5]
            ):
                raise ValueError("Original history scope differs from native target")
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            key = archive_domain, "legacy_memory_import", archive_id
            head = await session.get(CompanionHead, key)
            root = (
                await session.get(CompanionRevision, (*key, head.revision))
                if head and head.allowed
                else None
            )
            if root is None or json.loads(root.payload)["digest"] != snapshot.digest:
                raise ValueError("Original history archive changed during binding")
            root_payload = json.loads(root.payload)
            table_revisions = {
                entry["id"]: entry["revision"]
                for entry in root_payload.get("tables", [])
                if isinstance(entry, dict)
                and isinstance(entry.get("id"), str)
                and type(entry.get("revision")) is int
            }
            tables_by_name = {table.name: table for table in snapshot.tables}
            blocked_memory_ids = set()
            if "review_queue" in tables_by_name:
                review_table = tables_by_name["review_queue"]
                for values in review_table.rows:
                    row = dict(zip(review_table.columns, values, strict=True))
                    status = str(row.get("status") or "").strip().lower()
                    memory_id = str(row.get("memory_id") or "").strip()
                    if memory_id and status in {"pending", "quarantined", "rejected"}:
                        blocked_memory_ids.add(memory_id)
            blocked_batch_ids = set()
            if "chat_import_batches" in tables_by_name:
                batch_table = tables_by_name["chat_import_batches"]
                for values in batch_table.rows:
                    row = dict(zip(batch_table.columns, values, strict=True))
                    batch_id = str(row.get("id") or "").strip()
                    state = str(row.get("state") or "").strip().lower()
                    if batch_id and state not in {"", "completed", "done", "imported"}:
                        blocked_batch_ids.add(batch_id)
            changed = False
            old_bindings = (
                await session.execute(
                    select(CompanionHead, CompanionRevision)
                    .join(
                        CompanionRevision,
                        (CompanionHead.domain == CompanionRevision.domain)
                        & (CompanionHead.kind == CompanionRevision.kind)
                        & (CompanionHead.entry_id == CompanionRevision.entry_id)
                        & (CompanionHead.revision == CompanionRevision.revision),
                    )
                    .where(
                        CompanionHead.kind == "retained_history_binding",
                        CompanionHead.allowed,
                        func.json_extract(CompanionRevision.payload, "$.archive_id")
                        == archive_id,
                    )
                )
            ).all()
            for old_head, old_record in old_bindings:
                old_payload = json.loads(old_record.payload)
                if domains.get(old_payload["original_scope"]) == old_head.domain:
                    continue
                if expected_previous_digest != old_payload["archive_digest"]:
                    raise ValueError(
                        "Retained-history retarget requires original archive digest"
                    )
                await _append(
                    session,
                    old_head.domain,
                    "retained_history_binding",
                    old_head.entry_id,
                    old_payload,
                    allowed=False,
                )
                changed = True
            for scope, domain in domains.items():
                binding_id = hashlib.sha256(
                    json.dumps([archive_id, scope], separators=(",", ":")).encode()
                ).hexdigest()
                binding_key = domain, "retained_history_binding", binding_id
                current_head = await session.get(CompanionHead, binding_key)
                previous_record = (
                    await session.get(
                        CompanionRevision, (*binding_key, current_head.revision)
                    )
                    if current_head
                    else None
                )
                binding = {
                    "archive_id": archive_id,
                    "archive_domain": archive_domain,
                    "archive_digest": snapshot.digest,
                    "original_scope": scope,
                }
                if previous_record is not None:
                    previous = json.loads(previous_record.payload)
                    if previous == binding and current_head.allowed:
                        continue
                    if expected_previous_digest != previous["archive_digest"]:
                        raise ValueError("Retained-history archive changed")
                version = await _append(
                    session, domain, "retained_history_binding", binding_id, binding
                )
                changed = True
                for table in snapshot.tables:
                    if table.name not in {"sources", "assets", "sequences"}:
                        continue
                    table_id = hashlib.sha256(table.name.encode()).hexdigest()
                    table_revision = table_revisions.get(table_id)
                    uri_index = (
                        table.columns.index("uri") if table.name == "assets" else None
                    )
                    for row_index, values in enumerate(table.rows):
                        row = dict(zip(table.columns, values, strict=True))
                        if row.get("scope") != scope:
                            continue
                        original_id = row.get("id")
                        if not isinstance(original_id, str) or not original_id:
                            continue
                        created_at = None
                        if table.name == "sources":
                            raw_body = row.get("body")
                            try:
                                original = (
                                    json.loads(raw_body)
                                    if isinstance(raw_body, str) and raw_body
                                    else (raw_body if isinstance(raw_body, dict) else {})
                                )
                            except ValueError:
                                original = {}
                            if not isinstance(original, dict):
                                original = {}
                            row_data = {
                                "role": original.get("role"),
                                "tool_calls": original.get("tool_calls"),
                                "tool_call_id": original.get("tool_call_id"),
                                "text": str(row.get("text") or ""),
                            }
                            raw_created = row.get("created")
                            if type(raw_created) in (int, float) and math.isfinite(
                                raw_created
                            ):
                                created_at = float(raw_created)
                        elif table.name == "sequences":
                            raw_ids = row.get("ids")
                            try:
                                decoded_ids = (
                                    json.loads(raw_ids)
                                    if isinstance(raw_ids, str)
                                    else raw_ids
                                )
                            except ValueError:
                                continue
                            if not isinstance(decoded_ids, list):
                                continue
                            row_data = {
                                "source_ids": [
                                    str(item)
                                    for item in decoded_ids
                                    if isinstance(item, str) and item
                                ]
                            }
                            raw_created = row.get("created")
                            if type(raw_created) in (int, float) and math.isfinite(
                                raw_created
                            ):
                                created_at = float(raw_created)
                        else:
                            uri = row.get("uri")
                            if (
                                table_revision is None
                                or uri_index is None
                                or not isinstance(uri, str)
                                or not uri.startswith("data:image/")
                            ):
                                continue
                            row_data = {
                                "caption": str(row.get("caption") or ""),
                                "table_id": table_id,
                                "table_revision": table_revision,
                                "uri_path": f"$.rows[{row_index}][{uri_index}][1]",
                            }
                        native_id = hashlib.sha256(
                            json.dumps(
                                [binding_id, table.name, original_id],
                                separators=(",", ":"),
                            ).encode()
                        ).hexdigest()
                        await _append(
                            session,
                            domain,
                            "retained_history_row",
                            native_id,
                            {
                                "binding_id": binding_id,
                                "binding_revision": version,
                                "table": table.name,
                                "original_id": original_id,
                                "data": row_data,
                            },
                            created_at=created_at,
                        )
                if "timeline" in tables_by_name:
                    dom_parts = json.loads(domain)
                    expected_scope = (
                        "group" if dom_parts[4] == "GroupMessage" else "private"
                    )
                    expected_session = (
                        dom_parts[1] + ":" + dom_parts[4] + ":" + dom_parts[5]
                    )
                    timeline_table = tables_by_name["timeline"]
                    timeline_entries = []
                    for values in timeline_table.rows:
                        row = dict(zip(timeline_table.columns, values, strict=True))
                        if (
                            row.get("scope") != expected_scope
                            or row.get("session_id") != expected_session
                        ):
                            continue
                        tl_id = row.get("id")
                        if not isinstance(tl_id, str) or not tl_id:
                            continue
                        batch_id = str(row.get("import_batch_id") or "").strip()
                        if batch_id and batch_id in blocked_batch_ids:
                            continue
                        raw_meta = row.get("metadata")
                        meta = {}
                        if isinstance(raw_meta, str) and raw_meta.strip():
                            try:
                                parsed_meta = json.loads(raw_meta)
                                if isinstance(parsed_meta, dict):
                                    meta = parsed_meta
                            except ValueError:
                                meta = {}
                        elif isinstance(raw_meta, dict):
                            meta = raw_meta
                        meta_mem_id = str(meta.get("memory_id") or "").strip()
                        if meta_mem_id and meta_mem_id in blocked_memory_ids:
                            continue
                        occurred_at = str(row.get("occurred_at") or "").strip()
                        occurred_ts = 0.0
                        for candidate_ts in (occurred_at, str(row.get("created_at") or "").strip()):
                            if not candidate_ts:
                                continue
                            try:
                                parsed_dt = datetime.fromisoformat(
                                    candidate_ts.replace("Z", "+00:00")
                                )
                                if parsed_dt.tzinfo is None:
                                    parsed_dt = parsed_dt.replace(tzinfo=UTC)
                                occurred_ts = float(parsed_dt.timestamp())
                                break
                            except (ValueError, OverflowError, OSError):
                                continue
                        try:
                            source_sequence = int(row.get("source_sequence") or 0)
                        except (TypeError, ValueError):
                            source_sequence = 0
                        message_id = str(row.get("message_id") or "")
                        tl_data = {
                            "event_type": str(row.get("event_type") or ""),
                            "subject_id": str(row.get("subject_id") or ""),
                            "object_id": str(row.get("object_id") or ""),
                            "text": str(row.get("content") or ""),
                            "occurred_at": occurred_at,
                            "occurred_ts": occurred_ts,
                            "message_id": message_id,
                            "source_sequence": source_sequence,
                        }
                        native_id = hashlib.sha256(
                            json.dumps(
                                [binding_id, "timeline", tl_id],
                                separators=(",", ":"),
                            ).encode()
                        ).hexdigest()
                        await _append(
                            session,
                            domain,
                            "retained_history_row",
                            native_id,
                            {
                                "binding_id": binding_id,
                                "binding_revision": version,
                                "table": "timeline",
                                "original_id": tl_id,
                                "data": tl_data,
                            },
                            created_at=occurred_ts if occurred_ts > 0 else None,
                        )
                        timeline_entries.append(
                            (occurred_ts, source_sequence, tl_id, message_id)
                        )
                    if timeline_entries:
                        timeline_entries.sort(key=lambda item: (item[0], item[1], item[2]))
                        seq_original_id = (
                            "tlq_"
                            + hashlib.sha256(
                                json.dumps(
                                    [archive_id, scope], separators=(",", ":")
                                ).encode()
                            ).hexdigest()[:16]
                        )
                        seq_native_id = hashlib.sha256(
                            json.dumps(
                                [binding_id, "timeline_sequences", seq_original_id],
                                separators=(",", ":"),
                            ).encode()
                        ).hexdigest()
                        seq_created = max(
                            (item[0] for item in timeline_entries if item[0] > 0),
                            default=None,
                        )
                        await _append(
                            session,
                            domain,
                            "retained_history_row",
                            seq_native_id,
                            {
                                "binding_id": binding_id,
                                "binding_revision": version,
                                "table": "timeline_sequences",
                                "original_id": seq_original_id,
                                "data": {
                                    "source_ids": [item[2] for item in timeline_entries],
                                    "message_ids": {
                                        item[2]: item[3]
                                        for item in timeline_entries
                                        if item[3]
                                    },
                                },
                            },
                            created_at=seq_created,
                        )
            if not self._current():
                raise ValueError("Retained-history owner changed during binding")
            await session.commit()
        return {
            "state": "bound" if changed else "unchanged",
            "archive_digest": snapshot.digest,
        }

    async def _bindings(self, session, event):
        """Read current exact account/window/persona archive bindings keyed by archive_id."""
        if not self._current(event) or not await memory_scope_enabled(
            session,
            event,
            self.context.companion_configuration.get("memory", {}),
            "recall",
        ):
            return {}
        get_rows = getattr(self.sources, "source_validation_rows", None)
        pinned = get_rows(session, "archive_bindings") if callable(get_rows) else None
        domain = self.authority.domain(event)
        key = (domain, event.get_self_id(), event.unified_msg_origin)
        if pinned is not None and key in pinned:
            rows = pinned[key]
        else:
            rows = (
                await session.execute(
                    select(CompanionHead, CompanionRevision)
                    .join(
                        CompanionRevision,
                        (CompanionHead.domain == CompanionRevision.domain)
                        & (CompanionHead.kind == CompanionRevision.kind)
                        & (CompanionHead.entry_id == CompanionRevision.entry_id)
                        & (CompanionHead.revision == CompanionRevision.revision),
                    )
                    .where(
                        CompanionHead.domain == self.authority.domain(event),
                        CompanionHead.kind == "retained_history_binding",
                        CompanionHead.allowed,
                        func.json_extract(CompanionRevision.payload, "$.original_scope")
                        == f"{event.get_self_id()}:{event.unified_msg_origin}",
                    )
                    .order_by(CompanionHead.entry_id)
                )
            ).all()
            if pinned is not None:
                pinned[key] = rows
        active, seen_archives = {}, set()
        for head, record in rows:
            binding = json.loads(record.payload)
            archive_id = binding["archive_id"]
            if archive_id in seen_archives:
                return {}
            seen_archives.add(archive_id)
            root_key = (
                binding["archive_domain"],
                "legacy_memory_import",
                archive_id,
            )

            async def stored(model, identity):
                if pinned is None:
                    return await session.get(model, identity)
                if (model, identity) not in pinned:
                    pinned[model, identity] = await session.get(model, identity)
                return pinned[model, identity]

            root = await stored(CompanionHead, root_key)
            original = (
                await stored(CompanionRevision, (*root_key, root.revision))
                if root and root.allowed
                else None
            )
            if (
                original is None
                or json.loads(original.payload)["digest"] != binding["archive_digest"]
            ):
                continue
            active[archive_id] = (head, binding)
        if not self._current(event):
            return {}
        return dict(sorted(active.items()))

    async def _lookup(self, session, event, bindings, source_id, query, offset):
        """Project original text, sequence, timeline or image rows across bound archives."""
        if not bindings:
            return None
        domain = self.authority.domain(event)
        scope = self.sources._scope(event)
        assets, timeline_messages = [], []
        if source_id:
            table = (
                "timeline_sequences"
                if source_id.startswith("tlq_")
                else "timeline"
                if source_id.startswith("tl_")
                else "sequences"
                if source_id.startswith("q_")
                else "assets"
                if source_id.startswith("i_")
                else "sources"
            )
            found_rows = []
            for head, binding in bindings.values():
                identity = hashlib.sha256(
                    json.dumps(
                        [head.entry_id, table, source_id], separators=(",", ":")
                    ).encode()
                ).hexdigest()
                matched = (
                    await session.execute(
                        select(CompanionHead, CompanionRevision)
                        .join(
                            CompanionRevision,
                            (CompanionHead.domain == CompanionRevision.domain)
                            & (CompanionHead.kind == CompanionRevision.kind)
                            & (CompanionHead.entry_id == CompanionRevision.entry_id)
                            & (CompanionHead.revision == CompanionRevision.revision),
                        )
                        .where(
                            CompanionHead.domain == domain,
                            CompanionHead.kind == "retained_history_row",
                            CompanionHead.allowed,
                            CompanionHead.entry_id == identity,
                            func.json_extract(CompanionRevision.payload, "$.binding_id")
                            == head.entry_id,
                            func.json_extract(
                                CompanionRevision.payload, "$.binding_revision"
                            )
                            == head.revision,
                        )
                    )
                ).all()
                if matched:
                    found_rows.append((head, binding, *matched[0]))
            if len(found_rows) != 1:
                return None
            head, binding, row_head, row = found_rows[0]
            data = json.loads(row.payload)["data"]
            if table == "sequences":
                end = offset + 40
                public = {
                    "id": source_id,
                    "source_ids": data["source_ids"][offset:end],
                    "next_offset": end if end < len(data["source_ids"]) else None,
                }
            elif table == "timeline_sequences":
                msg_map = data.get("message_ids", {})
                existing_sources = set()
                if msg_map:
                    if scope is None:
                        return None
                    existing_sources = set(
                        (
                            await session.execute(
                                select(SourceHead.source_id).where(
                                    SourceHead.scope == scope,
                                    SourceHead.source_id.in_(
                                        sorted(set(msg_map.values()))
                                    ),
                                )
                            )
                        ).scalars()
                    )
                active_ids = [
                    tl_id
                    for tl_id in data["source_ids"]
                    if msg_map.get(tl_id, "") not in existing_sources
                ]
                if not active_ids:
                    return None
                end = offset + 40
                page_ids = active_ids[offset:end]
                timeline_messages = sorted(
                    {msg_map[tl_id] for tl_id in page_ids if tl_id in msg_map}
                )
                public = {
                    "id": source_id,
                    "source_ids": page_ids,
                    "next_offset": end if end < len(active_ids) else None,
                }
            elif table == "timeline":
                msg_id = data.get("message_id", "")
                if msg_id:
                    if scope is None:
                        return None
                    existing = await session.get(SourceHead, (scope, msg_id))
                    if existing is not None:
                        return None
                    timeline_messages = [msg_id]
                end = offset + 12000
                public = {
                    "id": source_id,
                    "event_type": data["event_type"],
                    "subject_id": data["subject_id"],
                    "object_id": data["object_id"],
                    "occurred_at": data["occurred_at"] or None,
                    "text": data["text"][offset:end],
                    "next_offset": end if end < len(data["text"]) else None,
                }
            elif table == "sources":
                end = offset + 12000
                public = {
                    "id": source_id,
                    **{
                        key: data[key] for key in ("role", "tool_calls", "tool_call_id")
                    },
                    "text": data["text"][offset:end],
                    "next_offset": end if end < len(data["text"]) else None,
                }
            else:
                uri = (
                    await session.execute(
                        select(
                            func.json_extract(
                                CompanionRevision.payload, data["uri_path"]
                            )
                        ).where(
                            CompanionRevision.domain == binding["archive_domain"],
                            CompanionRevision.kind == "legacy_memory_table",
                            CompanionRevision.entry_id == data["table_id"],
                            CompanionRevision.revision == data["table_revision"],
                        )
                    )
                ).scalar_one_or_none()
                if not isinstance(uri, str) or not uri.startswith("data:image/"):
                    return None
                assets = [{"kind": "image", "uri": uri}]
                public = {
                    "id": source_id,
                    "caption": data["caption"],
                    "caption_origin": "retained_legacy_interpretation",
                }
            refs = [[row_head.entry_id, row_head.revision]]
            used_bindings = [[head.entry_id, head.revision]]
        else:
            source_candidates = []
            sequence_rows = []
            tl_candidates = []
            tl_seq_rows = []
            for head, _binding in bindings.values():
                base_stmt = (
                    select(CompanionHead, CompanionRevision)
                    .join(
                        CompanionRevision,
                        (CompanionHead.domain == CompanionRevision.domain)
                        & (CompanionHead.kind == CompanionRevision.kind)
                        & (CompanionHead.entry_id == CompanionRevision.entry_id)
                        & (CompanionHead.revision == CompanionRevision.revision),
                    )
                    .where(
                        CompanionHead.domain == domain,
                        CompanionHead.kind == "retained_history_row",
                        CompanionHead.allowed,
                        func.json_extract(CompanionRevision.payload, "$.binding_id")
                        == head.entry_id,
                        func.json_extract(
                            CompanionRevision.payload, "$.binding_revision"
                        )
                        == head.revision,
                    )
                )
                source_candidates.extend(
                    (
                        await session.execute(
                            base_stmt.where(
                                func.json_extract(CompanionRevision.payload, "$.table")
                                == "sources",
                                func.instr(
                                    func.json_extract(
                                        CompanionRevision.payload, "$.data.text"
                                    ),
                                    query,
                                )
                                > 0,
                            )
                            .order_by(
                                CompanionRevision.created_at.desc(),
                                func.json_extract(
                                    CompanionRevision.payload, "$.original_id"
                                ),
                            )
                            .limit(offset + 11)
                        )
                    ).all()
                )
                sequence_rows.extend(
                    (
                        await session.execute(
                            base_stmt.where(
                                func.json_extract(CompanionRevision.payload, "$.table")
                                == "sequences"
                            )
                            .order_by(CompanionRevision.created_at.desc())
                            .limit(2)
                        )
                    ).all()
                )
                tl_candidates.extend(
                    (
                        await session.execute(
                            base_stmt.where(
                                func.json_extract(CompanionRevision.payload, "$.table")
                                == "timeline"
                            )
                        )
                    ).all()
                )
                tl_seq_rows.extend(
                    (
                        await session.execute(
                            base_stmt.where(
                                func.json_extract(CompanionRevision.payload, "$.table")
                                == "timeline_sequences"
                            )
                            .order_by(CompanionRevision.created_at.desc())
                            .limit(2)
                        )
                    ).all()
                )
            all_tl_msg_ids = sorted(
                {
                    json.loads(tl_rec.payload)["data"].get("message_id", "")
                    for _tl_head, tl_rec in tl_candidates
                    if json.loads(tl_rec.payload)["data"].get("message_id", "")
                }
            )
            existing_tl_sources = set()
            if all_tl_msg_ids and scope is not None:
                existing_tl_sources = set(
                    (
                        await session.execute(
                            select(SourceHead.source_id).where(
                                SourceHead.scope == scope,
                                SourceHead.source_id.in_(all_tl_msg_ids),
                            )
                        )
                    ).scalars()
                )
            intent = parse_time_intent(query)
            residual_query = query
            if intent.active:
                residual_query = re.sub(
                    r"(前天|昨天|昨日|今天|今日|上个月|上月|这个月|本月|这月|最近一个月|近一个月|过去一个月|上周|上一周|本周|这周|这一周|最近一周|近一周|过去一周|最近7天|最近七天|过去7天|过去七天|(?:最近|过去|近)(?:\d{1,2}|[一二两三四五六七八九十])天|这几天|最近几天|近几天|最近)",
                    " ",
                    query,
                ).strip()
            matched_tl = []
            active_tl_exists = False
            for tl_head, tl_rec in tl_candidates:
                tl_decoded = json.loads(tl_rec.payload)
                tl_data = tl_decoded["data"]
                tl_mid = tl_data.get("message_id", "")
                if tl_mid and (scope is None or tl_mid in existing_tl_sources):
                    continue
                active_tl_exists = True
                if intent.active:
                    tranges = timeline_time_range(tl_data.get("occurred_at"))
                    if not overlaps_time_window(tranges, intent):
                        continue
                    if (
                        residual_query
                        and not intent.summary_like
                        and residual_query not in tl_data["text"]
                        and not any(
                            tok in tl_data["text"]
                            for tok in residual_query.split()
                            if tok
                        )
                    ):
                        continue
                elif query and query not in tl_data["text"]:
                    continue
                matched_tl.append((tl_head, tl_rec))
            combined = []
            for r_head, r_rec in [*source_candidates, *matched_tl]:
                decoded_row = json.loads(r_rec.payload)
                combined.append((r_head, r_rec, decoded_row))
            combined.sort(
                key=lambda item: (-item[1].created_at, item[2]["original_id"])
            )
            selected = combined[offset : offset + 11]
            active_seq_rows = list(sequence_rows)
            if active_tl_exists:
                active_seq_rows.extend(tl_seq_rows)
            active_seq_rows.sort(
                key=lambda item: (
                    -item[1].created_at,
                    json.loads(item[1].payload)["original_id"],
                )
            )
            selected_page = selected[:10]
            timeline_messages = sorted(
                {
                    decoded["data"]["message_id"]
                    for _h, _r, decoded in selected_page
                    if decoded["table"] == "timeline"
                    and decoded["data"].get("message_id")
                }
            )
            public = {
                "snapshots": [
                    json.loads(row.payload)["original_id"]
                    for _head, row in active_seq_rows
                ],
                "sources": [
                    {
                        "id": decoded["original_id"],
                        "excerpt": decoded["data"]["text"][:500],
                        **(
                            {"occurred_at": decoded["data"]["occurred_at"] or None}
                            if decoded["table"] == "timeline"
                            else {}
                        ),
                    }
                    for _head, _row, decoded in selected_page
                ],
                "next_offset": offset + 10 if len(selected) > 10 else None,
            }
            refs = [
                [row_head.entry_id, row_head.revision]
                for row_head, _row in [
                    *((h, r) for h, r, _d in selected_page),
                    *active_seq_rows,
                ]
            ]
            used_bindings = [
                [b_head.entry_id, b_head.revision] for b_head, _b in bindings.values()
            ]
        public.update(
            interpretation="retained_archived_conversation",
            historical_persona_identity="not_recorded",
            original_platform_sources_verified=False,
        )
        return public, assets, refs, used_bindings, timeline_messages

    def __call__(self, event, source, grant):
        """Keep source permission tied to this actual current native owner."""
        return self._current(event) and source["payload"].get(
            "domain"
        ) == self.authority.domain(event)

    async def in_session(self, session, event, source, grant):
        """Reconstruct the exact public/source projection inside the caller's read."""
        if not self(event, source, grant):
            return False
        bindings = await self._bindings(session, event)
        payload = source["payload"]
        active_pairs = {
            (head.entry_id, head.revision) for head, _binding in bindings.values()
        }
        expected_bindings = payload.get("bindings")
        if expected_bindings is None and payload.get("binding_id"):
            expected_bindings = [
                [payload["binding_id"], payload.get("binding_revision")]
            ]
        if not expected_bindings or any(
            (pair[0], pair[1]) not in active_pairs for pair in expected_bindings
        ):
            return False
        tl_msgs = payload.get("timeline_messages", [])
        if tl_msgs:
            scope = self.sources._scope(event)
            if scope is None:
                return False
            s_heads = (
                await session.execute(
                    select(SourceHead).where(
                        SourceHead.scope == scope,
                        SourceHead.source_id.in_(tl_msgs),
                    )
                )
            ).scalars()
            if any(not sh.allowed or sh.conflicted for sh in s_heads):
                return False
        record_refs = payload.get("record_refs", [])
        if record_refs:
            head_rows = (
                await session.execute(
                    select(
                        CompanionHead.entry_id,
                        CompanionHead.revision,
                        CompanionHead.allowed,
                    ).where(
                        CompanionHead.domain == payload["domain"],
                        CompanionHead.kind == "retained_history_row",
                        CompanionHead.entry_id.in_([ref[0] for ref in record_refs]),
                    )
                )
            ).all()
            if {(eid, rev) for eid, rev, allowed in head_rows if allowed} != {
                (ref[0], ref[1]) for ref in record_refs
            }:
                return False
        if tl_msgs:
            return self(event, source, grant)
        scoped_bindings = {
            arch_id: (h, b)
            for arch_id, (h, b) in bindings.items()
            if [h.entry_id, h.revision] in expected_bindings
        }
        actual = await self._lookup(
            session, event, scoped_bindings, **payload["selection"]
        )
        return (
            actual is not None
            and actual[:3]
            == (
                payload.get("public"),
                payload.get("assets"),
                payload.get("record_refs"),
            )
            and self(event, source, grant)
        )

    async def read(self, event, source_id="", query="", offset=0):
        """Read preserved original h_/i_/q_ references through native tools.

        Args:
            event: Actual prepared native account/window/persona consumer.
            source_id: Original source/image/sequence ID, never a local path.
            query: Original literal search query.
            offset: Original text/search/sequence page offset.

        Returns:
            Typed source-bound complete original page or an explicit unavailable
            result, with original pixels or current configured visual description.

        Raises:
            ValueError: Input, current source or consumer authority is invalid.
        """
        if (
            not isinstance(source_id, str)
            or not isinstance(query, str)
            or type(offset) is not int
            or offset < 0
        ):
            raise ValueError("Invalid original history lookup arguments")
        prepared = await self.tools._prepared(event)
        if not self._current(event):
            return HostToolResult(
                content=[
                    mcp.types.TextContent(type="text", text='{"state":"unavailable"}')
                ]
            )
        selection = {"source_id": source_id, "query": query, "offset": offset}
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            bindings = await self._bindings(session, event)
            found = (
                await self._lookup(session, event, bindings, **selection)
                if bindings
                else None
            )
            if found is None:
                return HostToolResult(
                    content=[
                        mcp.types.TextContent(
                            type="text", text='{"state":"unavailable"}'
                        )
                    ]
                )
            public, assets, refs, used_bindings, timeline_messages = found
            payload = {
                "domain": self.authority.domain(event),
                "binding_id": used_bindings[0][0],
                "binding_revision": used_bindings[0][1],
                "bindings": used_bindings,
                "selection": selection,
                "public": public,
                "assets": assets,
                "record_refs": refs,
                **(
                    {"timeline_messages": timeline_messages}
                    if timeline_messages
                    else {}
                ),
                "text": public.get("text", ""),
            }
        identity = hashlib.sha256(
            json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        await self.tools._prepared(event)
        observed = await self.sources.observe_external_source(
            event,
            NAMESPACE,
            identity,
            payload,
            grant_source=prepared.execution.source_refs[0]
            if prepared.execution and prepared.execution.source_refs
            else None,
        )
        reference = SourceReference(
            scope=self.sources._scope(event),
            persona_id=event.get_extra("_trace_persona_id"),
            namespace=NAMESPACE,
            source_id=identity,
            revision=observed["revision"],
        )
        sources, resources, content = {0: (reference,)}, {}, []
        if assets:
            selected = event.get_extra("selected_provider")
            main = (
                self.context.get_provider_by_id(selected)
                if isinstance(selected, str) and selected
                else await self.context.get_using_provider_async(
                    umo=event.unified_msg_origin
                )
            )
            if main is None:
                raise ValueError("Original main image consumer is unavailable")
            configuration = json.dumps(main.provider_config, sort_keys=True)

            async def permitted():
                if not self._current(event):
                    return False
                await self.tools._prepared(event)
                source = await self.sources.read_external_source(
                    event, NAMESPACE, identity
                )
                selected = event.get_extra("selected_provider")
                actual = (
                    self.context.get_provider_by_id(selected)
                    if isinstance(selected, str) and selected
                    else await self.context.get_using_provider_async(
                        umo=event.unified_msg_origin
                    )
                )
                return (
                    actual is main
                    and configuration
                    == json.dumps(main.provider_config, sort_keys=True)
                    and source.get("state") == "available"
                    and source.get("revision") == reference.revision
                    and self._current(event)
                )

            media_ref = ImageSourceReference(**reference.model_dump(), positions=(0,))
            modalities = main.provider_config.get("modalities", [])
            if not modalities or "image" in modalities:
                image = await self.context.companion_images.image(
                    event, identity, reference.revision, 0, namespace=NAMESPACE
                )
                body, mime, _size = await self.context.companion_images._disk(
                    self.context.companion_images._read, image.path, image.sha256
                )
                content.append(
                    mcp.types.ImageContent(
                        type="image",
                        data=base64.b64encode(body).decode("ascii"),
                        mimeType=mime,
                    )
                )
                sources[1], resources[1] = (media_ref,), image
                public["understanding"] = "original_pixels"
            else:
                view = await self.context.companion_visual.describe(
                    event, NAMESPACE, identity, reference.revision, authorize=permitted
                )
                if view.get("state") != "available":
                    raise ValueError(
                        "Original history image understanding is unavailable"
                    )
                public["visual"] = view
                sources[0] = (reference, media_ref)
            if not await permitted():
                raise ValueError("Original image consumer changed during lookup")
        await self.tools._prepared(event)
        latest = await self.sources.read_external_source(event, NAMESPACE, identity)
        if (
            latest.get("state") != "available"
            or latest.get("revision") != reference.revision
        ):
            raise ValueError("Original archived history changed before return")
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(public, ensure_ascii=False, separators=(",", ":")),
                ),
                *content,
            ],
            content_sources=sources,
            image_resources=resources,
        )

    async def close(self):
        """Detach only this source reader, retaining shared action/media owners."""
        self._active, self._closed = False, True
        if getattr(self.context, "companion_retained_history", None) is self:
            self.context.companion_retained_history = None
        if self.sources.external_source_policies.get(NAMESPACE) is self:
            self.sources.external_source_policies.pop(NAMESPACE)
