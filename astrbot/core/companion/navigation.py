"""Original bounded memory navigation over exact retained host revisions."""

import copy
import json
import re
from collections.abc import Mapping

from sqlalchemy import bindparam, select, text

from astrbot.core.agent.message import SourceReference
from astrbot.core.db.po import CompanionHead, SourceHead

from .memory import memory_projection
from .settings import capability_enabled, configured_flag, memory_scope_enabled
from .temporal import (
    memory_time_ranges,
    overlaps_time_window,
    parse_time_intent,
    timeline_time_range,
)

ACTIONS = frozenset(
    {
        "search",
        "tag_events",
        "event_time",
        "event_context",
        "person_aspect",
        "topic_events",
        "reverse_cues",
    }
)

_TIME_MARKER_PATTERN = re.compile(
    r"(前天|昨晚|昨天晚上|昨日晚上|昨天夜里|昨日夜里|昨夜|昨天|昨日|今天|今日|"
    r"上个月|上月|这个月|本月|这月|最近一个月|近一个月|过去一个月|"
    r"上周|上一周|本周|这周|这一周|最近一周|近一周|过去一周|"
    r"最近7天|最近七天|过去7天|过去七天|"
    r"(?:最近|过去|近)(?:\d{1,2}|[一二两三四五六七八九十])天|"
    r"这几天|最近几天|近几天|最近)"
)

_RETAINED_SUBKINDS = (
    "retained_relationship",
    "retained_identity",
    "retained_timeline",
)


def _strip_time_markers(text_value):
    return _TIME_MARKER_PATTERN.sub(" ", text_value).strip()


def _text_matches(haystack, needles):
    if not needles:
        return True
    folded = haystack.casefold()
    return any(needle in folded for needle in needles if needle)


def _collect_source_times(refs, sources):
    times = []
    for ref in refs:
        key = (ref["message_id"], ref["revision"])
        source = sources.get(key)
        if not isinstance(source, dict) or source.get("state") != "available":
            continue
        ts = source.get("timestamp")
        if ts is None:
            ts = source.get("created_at")
        if ts is not None and ts not in times:
            times.append(ts)
    return times


def _collect_source_context(refs, sources):
    context_rows = []
    for ref in refs:
        key = (ref["message_id"], ref["revision"])
        source = sources.get(key)
        if not isinstance(source, dict) or source.get("state") != "available":
            continue
        entry = {
            "message_id": ref["message_id"],
            "revision": ref["revision"],
            "sender_id": source.get("sender_id", ""),
            "text": source.get("text", ""),
        }
        sender_name = source.get("sender_name")
        if isinstance(sender_name, str) and sender_name:
            entry["sender_name"] = sender_name
        ts = source.get("timestamp")
        if ts is None:
            ts = source.get("created_at")
        if ts is not None:
            entry["timestamp"] = ts
        context_rows.append(entry)
    return context_rows


async def memory_paths(
    session, event, domain, *, action, query, cue, tag, node_type, identities, scan
):
    """Select matching revision-local graph paths before the original scan bound.

    Args:
        session: Actual original database transaction, shared with record authorization.
        event: Actual consumer; names and labels never grant account access.
        domain: Frozen actual account/persona/window domain.
        action: Original graph navigation action.
        query: Optional natural-language label query.
        cue: Optional actual prior association cue.
        tag: Optional association dimension.
        node_type: Optional endpoint type.
        identities: Original exact memory ID filter.
        scan: Existing maximum matching path count.

    Returns:
        Private candidate paths, not authorized evidence. The caller must recheck
        every selected actual revision and its sources in this same transaction.
        JSON projection avoids another graph database or duplicate stored text.
    """
    statement = text("""
        WITH base AS (
            SELECT h.entry_id AS memory_id, h.revision AS memory_revision,
                r.created_at AS recorded_at, r.payload,
                json_extract(r.payload, '$.content') AS body
            FROM companion_heads h JOIN companion_revisions r
              ON h.domain=r.domain AND h.kind=r.kind
             AND h.entry_id=r.entry_id AND h.revision=r.revision
            WHERE h.domain=:domain AND h.kind='memory' AND h.allowed=1
              AND coalesce(json_extract(r.payload, '$.graph_indexed'), 1)=1
        ), edges(memory_id,memory_revision,recorded_at,
                  source_type,source_label,source_id,target_type,target_label,target_id,tag,content,layer) AS (
            SELECT b.memory_id,b.memory_revision,b.recorded_at,
                'window',:window_label,'','memory',b.body,'','contains_memory',b.body,''
            FROM base b
            UNION
            SELECT b.memory_id,b.memory_revision,b.recorded_at,
                CASE WHEN json_extract(b.payload,'$.subject_id')=:self_id THEN 'bot' ELSE 'person' END,
                json_extract(b.payload,'$.subject_id'),coalesce(json_extract(b.payload,'$.subject_id'),''),
                'memory',b.body,'','participated_in',b.body,''
            FROM base b
            UNION
            SELECT b.memory_id,b.memory_revision,b.recorded_at,
                CASE WHEN p.value=:self_id THEN 'bot' ELSE 'person' END,
                p.value,p.value,'memory',b.body,'','participated_in',b.body,''
            FROM base b, json_each(b.payload,'$.participants') p
            UNION
            SELECT b.memory_id,b.memory_revision,b.recorded_at,
                'memory',b.body,'','topic',t.value,'','has_topic',b.body,''
            FROM base b, json_each(b.payload,'$.topics') t
            UNION
            SELECT b.memory_id,b.memory_revision,b.recorded_at,
                'memory',b.body,'','fact',f.value,'','has_fact',b.body,''
            FROM base b, json_each(b.payload,'$.key_facts') f
            UNION
            SELECT b.memory_id,b.memory_revision,b.recorded_at,
                'memory',b.body,'','tag',t.value,'',t.value,b.body,''
            FROM base b, json_each(b.payload,'$.tags') t
            UNION
            SELECT b.memory_id,b.memory_revision,b.recorded_at,
                'cue',json_extract(a.value,'$.cue'),'',
                CASE WHEN EXISTS(SELECT 1 FROM json_each(b.payload,'$.key_facts') f
                    WHERE lower(f.value)=lower(json_extract(a.value,'$.content'))) THEN 'fact'
                     WHEN EXISTS(SELECT 1 FROM json_each(b.payload,'$.topics') t
                    WHERE lower(t.value)=lower(json_extract(a.value,'$.content'))) THEN 'topic'
                     ELSE 'memory' END,
                CASE WHEN EXISTS(SELECT 1 FROM json_each(b.payload,'$.key_facts') f
                    WHERE lower(f.value)=lower(json_extract(a.value,'$.content')))
                       OR EXISTS(SELECT 1 FROM json_each(b.payload,'$.topics') t
                    WHERE lower(t.value)=lower(json_extract(a.value,'$.content')))
                     THEN json_extract(a.value,'$.content') ELSE b.body END,'',
                json_extract(a.value,'$.tag'),json_extract(a.value,'$.content'),json_extract(a.value,'$.layer')
            FROM base b, json_each(b.payload,'$.associations') a
            UNION
            SELECT b.memory_id,b.memory_revision,b.recorded_at,
                json_extract(g.value,'$.source_type'),json_extract(g.value,'$.source_label'),
                coalesce(json_extract(g.value,'$.source_id'),''),
                json_extract(g.value,'$.target_type'),json_extract(g.value,'$.target_label'),
                coalesce(json_extract(g.value,'$.target_id'),''),
                json_extract(g.value,'$.tag'),json_extract(g.value,'$.content'),json_extract(g.value,'$.layer')
            FROM base b, json_each(b.payload,'$._legacy_graph') g
        )
        SELECT * FROM edges
        WHERE (:has_ids=0 OR memory_id IN :memory_ids)
          AND (:reverse=0 OR source_type='cue' OR target_type='cue')
          AND (:node_type='' OR source_type=:node_type OR target_type=:node_type)
          AND (:tag='' OR instr(lower(tag),:tag)>0)
          AND ((:cue='' AND :query='')
            OR (:cue<>'' AND (instr(lower(source_label),:cue)>0 OR instr(lower(target_label),:cue)>0
                OR (:cue<>'' AND (lower(source_id)=:cue OR lower(target_id)=:cue))))
            OR (:query<>'' AND (instr(lower(source_label),:query)>0 OR instr(lower(target_label),:query)>0
                OR lower(source_id)=:query OR lower(target_id)=:query)))
        ORDER BY recorded_at DESC,memory_id,source_type,source_label,target_type,target_label,content,layer
        LIMIT :scan
    """).bindparams(bindparam("memory_ids", expanding=True))
    rows = await session.execute(
        statement,
        {
            "domain": domain,
            "window_label": str(event.unified_msg_origin),
            "self_id": str(event.get_self_id()),
            "memory_ids": tuple(identities),
            "has_ids": int(bool(identities)),
            "reverse": int(action == "reverse_cues"),
            "node_type": node_type,
            "tag": tag.casefold(),
            "cue": cue.casefold(),
            "query": query.casefold(),
            "scan": scan,
        },
    )
    return [dict(row) for row in rows.mappings()]


async def navigate_memory(
    tools,
    event,
    action="",
    *,
    query="",
    cue="",
    tag="",
    memory_ids=None,
    node_type="",
    limit=0,
):
    """Take one original navigation step without another model or storage owner.

    Args:
        tools: Actual lifecycle-owned native memory tool consumer.
        event: Original prepared event and selected persona.
        action: One of the original seven evidence navigation actions.
        query: Optional complete natural-language retrieval question.
        cue: Previous evidence's association or exact account cue.
        tag: Stored association dimension, not an inferred relationship.
        memory_ids: Optional exact current memory identities from previous evidence.
        node_type: Optional original graph endpoint type.
        limit: Requested page size, bounded by the existing reconstruction setting.

    Returns:
        Attributed complete evidence and private typed original source references.
        Source timestamps and interpreted occurrence are distinct from record time.

    Raises:
        ValueError: Actual owner/input changed or original configuration is malformed.
    """
    if not all(
        isinstance(value, str) for value in (action, query, cue, tag, node_type)
    ):
        return {"ok": False, "error": "invalid navigation arguments"}
    action, query, cue, tag, node_type = (
        action.strip().casefold(),
        query.strip(),
        cue.strip(),
        tag.strip(),
        node_type.strip().casefold(),
    )
    if isinstance(memory_ids, str):
        try:
            parsed = (
                json.loads(memory_ids)
                if memory_ids.strip().startswith("[")
                else [memory_ids]
            )
        except ValueError:
            parsed = [memory_ids]
        memory_ids = parsed
    if memory_ids is None:
        memory_ids = []
    if not isinstance(memory_ids, list) or any(
        not isinstance(item, str) or not item.strip() for item in memory_ids
    ):
        return {"ok": False, "error": "invalid navigation arguments"}
    identities = list(dict.fromkeys(item.strip() for item in memory_ids))
    if action not in ACTIONS:
        return {"ok": False, "error": "unsupported navigation action"}
    if type(limit) is not int or limit < 0:
        return {"ok": False, "error": "invalid navigation arguments"}

    context, authority = tools.context, tools.context.companion
    configuration = tools.configuration
    recon = configuration.get("memory_reconstruction", {})
    if not isinstance(recon, Mapping):
        raise ValueError("Invalid memory reconstruction configuration")
    max_steps = recon.get("max_steps", 3)
    per_step = recon.get("per_step_limit", 6)
    scan = recon.get("candidate_scan_limit", 96)
    if (
        type(max_steps) is not int
        or max_steps < 1
        or type(per_step) is not int
        or per_step < 1
        or type(scan) is not int
        or scan < 1
    ):
        raise ValueError("Invalid memory reconstruction limits")
    page_limit = max(1, min(100, per_step if limit == 0 else min(limit, per_step)))

    def enabled_now():
        return (
            context.companion is authority
            and capability_enabled(
                getattr(context, "companion_configuration", {}), "memory"
            )
            and configured_flag(
                tools.configuration, "memory_tools", "enable_reconstruction_tool"
            )
            and configured_flag(
                tools.configuration, "memory_reconstruction", "enabled"
            )
        )

    if not enabled_now():
        return {
            "ok": False,
            "status": "disabled",
            "error": "memory navigation is disabled",
            "action": action,
            "evidence": [],
            "paths": [],
        }

    domain, owner = authority.domain(event), event.get_extra("_companion_hook_owner")
    prepared = await tools._prepared(event)

    def current():
        return (
            enabled_now()
            and authority.domain(event) == domain
            and owner is not None
            and owner.active
            and owner.context is context
            and getattr(context, "companion_hooks", None) in (None, owner)
            and event.get_extra("_companion_hook_owner") is owner
            and event.get_extra("_companion_prepared") is prepared
        )

    async def authorized():
        if not current():
            return False
        actual = await tools._prepared(event)
        async with authority.database.get_db() as session:
            await session.execute(text("BEGIN"))
            allowed = await memory_scope_enabled(
                session, event, tools.configuration, "recall"
            )
        return allowed and actual is prepared and current()

    if not await authorized():
        return {"ok": False, "error": "scope recall disabled or input unavailable"}

    state = event.get_extra("_companion_navigation_state")
    if (
        not isinstance(state, dict)
        or state.get("owner") is not tools
        or state.get("prepared") is not prepared
        or state.get("domain") != domain
    ):
        state = {
            "owner": tools,
            "prepared": prepared,
            "domain": domain,
            "steps": 0,
        }
        event.set_extra("_companion_navigation_state", state)
    if state["steps"] >= max_steps:
        return {
            "ok": False,
            "status": "step_limit_reached",
            "error": "navigation step limit reached",
            "action": action,
            "step": state["steps"],
            "max_steps": max_steps,
            "evidence": [],
            "paths": [],
        }
    state["steps"] += 1
    step = state["steps"]

    time_intent = parse_time_intent(query) if query else parse_time_intent("")
    residual_query = _strip_time_markers(query) if time_intent.active else query

    matches = []
    if action == "search" and (query or cue or tag) and not identities:
        matches = await authority.memory.recall(
            event,
            query or cue or tag,
            limit=page_limit,
            for_tool=True,
            consumer_authorize=authorized,
        )
    elif action == "event_time" and query and not identities:
        matches = await authority.memory.recall(
            event,
            query,
            limit=page_limit,
            for_tool=True,
            consumer_authorize=authorized,
        )

    evidence = []
    all_paths = []
    source_context = []
    scope = authority.sources._scope(event)

    async with authority.database.get_db() as session:
        await session.execute(text("BEGIN"))
        if not current() or not await memory_scope_enabled(
            session, event, tools.configuration, "recall"
        ):
            return {"ok": False, "error": "scope recall disabled or input unavailable"}

        path_query = query
        path_cue = cue
        path_tag = tag
        path_node_type = node_type
        if action == "tag_events":
            if not path_tag:
                path_tag = cue or query
                path_cue = ""
                path_query = ""
        elif action == "topic_events":
            if not path_node_type and not path_tag:
                path_node_type = "topic"
        elif action == "event_time" and time_intent.active:
            path_query = residual_query

        raw_paths = []
        should_query_paths = bool(
            identities
            or path_query
            or path_cue
            or path_tag
            or path_node_type
            or action == "reverse_cues"
        )
        if should_query_paths:
            raw_paths = await memory_paths(
                session,
                event,
                domain,
                action=action,
                query=path_query,
                cue=path_cue,
                tag=path_tag,
                node_type=path_node_type,
                identities=identities,
                scan=scan,
            )
            if (
                action == "topic_events"
                and not raw_paths
                and not node_type
                and path_node_type == "topic"
                and (path_query or path_cue)
            ):
                raw_paths = await memory_paths(
                    session,
                    event,
                    domain,
                    action=action,
                    query=path_query,
                    cue=path_cue,
                    tag=path_tag,
                    node_type="",
                    identities=identities,
                    scan=scan,
                )

        candidate_ids = list(
            dict.fromkeys(
                [
                    *identities,
                    *(
                        row["memory_id"]
                        for row in matches
                        if isinstance(row.get("memory_id"), str)
                    ),
                    *(
                        row["memory_id"]
                        for row in raw_paths
                        if isinstance(row.get("memory_id"), str)
                    ),
                ]
            )
        )

        rows = (
            await authority._authorized_records(
                session, event, "memory", entry_ids=tuple(candidate_ids)
            )
            if candidate_ids
            else []
        )
        by_id = {
            head.entry_id: (head, record, payload, refs)
            for head, record, payload, refs in rows
        }
        missing = tuple(mid for mid in candidate_ids if mid not in by_id)
        notes = getattr(context, "companion_notes", None)
        if missing and notes is not None:
            for head, record, payload, refs in await notes.records(
                session, event, for_recall=True, entry_ids=missing
            ):
                by_id[head.entry_id] = (head, record, payload, refs)

        selected_native = [
            by_id[mid] for mid in candidate_ids if mid in by_id
        ]
        ref_keys = tuple(
            dict.fromkeys(
                (ref["message_id"], ref["revision"])
                for _head, _record, _payload, refs in selected_native
                for ref in refs
                if isinstance(ref, dict)
                and isinstance(ref.get("message_id"), str)
                and isinstance(ref.get("revision"), str)
            )
        )
        sources = (
            await authority.sources.read_many_in_session(session, event, ref_keys)
            if ref_keys
            else {}
        )

        native_evidence = []
        seen_source_keys = set()
        for head, record, payload, refs in selected_native:
            projected = memory_projection(copy.deepcopy(payload))
            source_times = _collect_source_times(refs, sources)
            if action == "event_time" and time_intent.active and not identities:
                ranges = memory_time_ranges(
                    payload, record.created_at, source_times=source_times
                )
                if not overlaps_time_window(ranges, time_intent):
                    continue
            item = {
                "memory_id": head.entry_id,
                "revision": head.revision,
                **projected,
                "recorded_at": record.created_at,
                "source_refs": refs,
            }
            if source_times:
                item["source_times"] = source_times
            if action == "event_context" or (identities and refs):
                item_ctx = _collect_source_context(refs, sources)
                if item_ctx:
                    item["source_context"] = item_ctx
                    for ctx_entry in item_ctx:
                        ctx_key = (ctx_entry["message_id"], ctx_entry["revision"])
                        if ctx_key not in seen_source_keys:
                            seen_source_keys.add(ctx_key)
                            source_context.append(ctx_entry)
            native_evidence.append(item)

        # Resolve retained legacy identities, relationships, and timeline records
        # under the same transaction, source authority, and window isolation.
        unmatched_ids = set(identities) - set(by_id)
        base_needles = [
            term.casefold()
            for term in (cue, residual_query if time_intent.active else query, tag)
            if term
        ]
        expanded_needles = list(dict.fromkeys(base_needles))

        need_identities = (
            action in {"person_aspect", "search", "event_context", "reverse_cues"}
            or bool(unmatched_ids)
        )
        ident_evidence = []
        ident_rows = []
        if need_identities:
            ident_rows = await authority._authorized_records(
                session,
                event,
                "retained_identity",
                entry_ids=tuple(unmatched_ids) if unmatched_ids and action == "event_context" else None,
            )
            for _head, _record, ipayload, _refs in ident_rows:
                entity_id = str(ipayload.get("entity_id") or "").strip()
                display_name = str(ipayload.get("display_name") or "").strip()
                aliases = [
                    str(alias).strip()
                    for alias in (ipayload.get("aliases") or ())
                    if isinstance(alias, str) and alias.strip()
                ]
                terms = [
                    value.casefold()
                    for value in (entity_id, display_name, *aliases)
                    if value
                ]
                if base_needles and any(
                    needle in term or term in needle
                    for needle in base_needles
                    for term in terms
                ):
                    for term in terms:
                        if term not in expanded_needles:
                            expanded_needles.append(term)

        rel_evidence = []
        rel_paths = []
        need_relationships = (
            action
            in {
                "person_aspect",
                "search",
                "tag_events",
                "topic_events",
                "event_context",
                "reverse_cues",
            }
            or bool(unmatched_ids)
        )
        if need_relationships:
            rel_rows = await authority._authorized_records(
                session,
                event,
                "retained_relationship",
                entry_ids=tuple(unmatched_ids) if unmatched_ids and action == "event_context" else None,
            )
            rel_msg_ids = sorted(
                {
                    msg_id
                    for _h, _r, rpayload, _refs in rel_rows
                    for field in ("timeline_message_id", "message_id")
                    if isinstance((msg_id := rpayload.get(field)), str) and msg_id
                }
            )
            rel_source_heads = {}
            if rel_msg_ids and scope is not None:
                rel_source_heads = {
                    sh.source_id: sh
                    for sh in (
                        await session.execute(
                            select(SourceHead).where(
                                SourceHead.scope == scope,
                                SourceHead.source_id.in_(rel_msg_ids),
                            )
                        )
                    ).scalars()
                }
            rel_needles = expanded_needles if action == "person_aspect" else base_needles
            for head, record, rpayload, _refs in rel_rows:
                blocked_by_source = False
                for field in ("timeline_message_id", "message_id"):
                    tl_mid = rpayload.get(field)
                    if isinstance(tl_mid, str) and tl_mid:
                        if scope is None:
                            blocked_by_source = True
                            break
                        sh = rel_source_heads.get(tl_mid)
                        if sh is not None and (not sh.allowed or sh.conflicted):
                            blocked_by_source = True
                            break
                if blocked_by_source:
                    continue
                if identities and head.entry_id not in identities:
                    continue
                sk = str(rpayload.get("subject_kind") or "").casefold()
                ok = str(rpayload.get("object_kind") or "").casefold()
                if node_type and node_type not in (sk, ok):
                    continue
                rel_type = str(rpayload.get("relation_type") or "")
                if tag and tag.casefold() not in rel_type.casefold():
                    continue
                subj_id = str(rpayload.get("subject_id") or "")
                subj_name = str(rpayload.get("subject_name") or "")
                obj_id = str(rpayload.get("object_id") or "")
                obj_name = str(rpayload.get("object_name") or "")
                rel_content = str(rpayload.get("content") or "")
                rel_layer = str(rpayload.get("layer") or "")
                searchable = "\n".join(
                    (subj_id, subj_name, obj_id, obj_name, rel_type, rel_content, rel_layer)
                )
                if not identities and rel_needles and not _text_matches(searchable, rel_needles):
                    continue
                if not identities and not rel_needles and not tag and not node_type:
                    if action != "person_aspect":
                        continue
                projected = memory_projection(copy.deepcopy(rpayload))
                rel_evidence.append(
                    {
                        "memory_id": head.entry_id,
                        "revision": head.revision,
                        "memory_type": "retained_relationship",
                        **projected,
                        "recorded_at": record.created_at,
                        "source_refs": [],
                    }
                )
                rel_paths.append(
                    {
                        "memory_id": head.entry_id,
                        "memory_revision": head.revision,
                        "recorded_at": record.created_at,
                        "source_type": sk or "person",
                        "source_label": subj_name or subj_id,
                        "source_id": subj_id,
                        "target_type": ok or "person",
                        "target_label": obj_name or obj_id,
                        "target_id": obj_id,
                        "tag": rel_type,
                        "content": rel_content,
                        "layer": rel_layer,
                    }
                )

        if ident_rows:
            ident_needles = expanded_needles if action == "person_aspect" else base_needles
            for head, record, ipayload, _refs in ident_rows:
                if identities and head.entry_id not in identities:
                    continue
                ikind = str(ipayload.get("entity_kind") or "person").casefold()
                if node_type and node_type != ikind:
                    continue
                searchable = "\n".join(
                    (
                        str(ipayload.get("entity_id") or ""),
                        str(ipayload.get("display_name") or ""),
                        " ".join(
                            str(a)
                            for a in (ipayload.get("aliases") or ())
                            if isinstance(a, str)
                        ),
                        str(ipayload.get("content") or ""),
                        str(ipayload.get("legacy_observed_role") or "").casefold(),
                        ikind,
                    )
                )
                if not identities and ident_needles and not _text_matches(searchable, ident_needles):
                    continue
                if not identities and not ident_needles and not node_type:
                    if action != "person_aspect":
                        continue
                projected = memory_projection(copy.deepcopy(ipayload))
                ident_evidence.append(
                    {
                        "memory_id": head.entry_id,
                        "revision": head.revision,
                        "memory_type": "retained_identity",
                        **projected,
                        "recorded_at": record.created_at,
                        "source_refs": [],
                    }
                )

        tl_evidence = []
        need_timeline = (
            action in {"event_time", "event_context", "search", "person_aspect"}
            or bool(unmatched_ids)
        )
        if need_timeline:
            tl_rows = await authority._authorized_records(
                session,
                event,
                "retained_timeline",
                entry_ids=tuple(unmatched_ids) if unmatched_ids and action == "event_context" else None,
            )
            tl_msg_ids = sorted(
                {
                    msg_id
                    for _h, _r, tpayload, _refs in tl_rows
                    if isinstance((msg_id := tpayload.get("message_id")), str)
                    and msg_id
                }
            )
            existing_tl_sources = set()
            if tl_msg_ids and scope is not None:
                existing_tl_sources = set(
                    (
                        await session.execute(
                            select(SourceHead.source_id).where(
                                SourceHead.scope == scope,
                                SourceHead.source_id.in_(tl_msg_ids),
                            )
                        )
                    ).scalars()
                )
            tl_needles = [
                term.casefold()
                for term in (cue, residual_query if time_intent.active else query, tag)
                if term
            ]
            if action == "person_aspect":
                tl_needles = expanded_needles
            for head, record, tpayload, _refs in tl_rows:
                tl_mid = str(tpayload.get("message_id") or "").strip()
                if tl_mid and (scope is None or tl_mid in existing_tl_sources):
                    continue
                if identities and head.entry_id not in identities:
                    continue
                if time_intent.active and not identities:
                    tranges = timeline_time_range(tpayload.get("occurred_at"))
                    if not overlaps_time_window(tranges, time_intent):
                        continue
                searchable = "\n".join(
                    (
                        str(tpayload.get("content") or ""),
                        str(tpayload.get("subject_id") or ""),
                        str(tpayload.get("object_id") or ""),
                        str(tpayload.get("event_type") or ""),
                    )
                )
                if not identities:
                    if tl_needles:
                        if not _text_matches(searchable, tl_needles):
                            continue
                    elif not (action == "event_time" and time_intent.active):
                        continue
                projected = memory_projection(copy.deepcopy(tpayload))
                tl_evidence.append(
                    {
                        "memory_id": head.entry_id,
                        "revision": head.revision,
                        "memory_type": "retained_timeline",
                        **projected,
                        "recorded_at": record.created_at,
                        "source_refs": [],
                    }
                )

        # Merge evidence respecting page_limit while preserving matched retained types.
        ordered_groups = (
            [ident_evidence, rel_evidence, native_evidence, tl_evidence]
            if action == "person_aspect"
            else [native_evidence, tl_evidence, rel_evidence, ident_evidence]
            if action == "event_time"
            else [native_evidence, rel_evidence, ident_evidence, tl_evidence]
        )
        seen_items = set()
        deduped_groups = []
        for group in ordered_groups:
            clean_group = []
            for item in group:
                dedup_key = (item.get("memory_type"), item["memory_id"])
                if dedup_key not in seen_items:
                    seen_items.add(dedup_key)
                    clean_group.append(item)
            if clean_group:
                deduped_groups.append(clean_group)

        if sum(len(group) for group in deduped_groups) <= page_limit:
            for group in deduped_groups:
                evidence.extend(group)
        else:
            # Reserve at least one slot per non-empty group when possible, then fill in order.
            reserved = []
            remainder = []
            for group in deduped_groups:
                if len(reserved) < page_limit:
                    reserved.append(group[0])
                    remainder.extend(group[1:])
                else:
                    remainder.extend(group)
            evidence.extend(reserved)
            for item in remainder:
                if len(evidence) >= page_limit:
                    break
                evidence.append(item)

        selected_ids = {item["memory_id"] for item in evidence}
        all_paths = [
            path
            for path in (*raw_paths, *rel_paths)
            if path.get("memory_id") in selected_ids
        ][:scan]

    # Final re-authorization snapshot before publishing evidence or references.
    actual_prepared = await tools._prepared(event)
    if actual_prepared is not prepared or not current():
        return {"ok": False, "error": "scope recall disabled or input unavailable"}

    async with authority.database.get_db() as session:
        await session.execute(text("BEGIN"))
        if not current() or not await memory_scope_enabled(
            session, event, tools.configuration, "recall"
        ):
            return {"ok": False, "error": "scope recall disabled or input unavailable"}

        retained_subkinds = _RETAINED_SUBKINDS
        memory_expected = {
            item["memory_id"]: item["revision"]
            for item in evidence
            if item.get("memory_type") not in ("companion_note", *retained_subkinds)
        }
        note_expected = {
            item["memory_id"]: item["revision"]
            for item in evidence
            if item.get("memory_type") == "companion_note"
        }
        if note_expected:
            notes = getattr(context, "companion_notes", None)
            if notes is None:
                raise ValueError("Selected note owner changed before publication")
            actual_notes = await notes.records(
                session, event, for_recall=True, entry_ids=tuple(note_expected)
            )
            if {
                head.entry_id: head.revision for head, *_ in actual_notes
            } != note_expected:
                raise ValueError("Selected note changed before publication")

        for check_kind, expected_map in (
            ("memory", memory_expected),
            *(
                (
                    subkind,
                    {
                        item["memory_id"]: item["revision"]
                        for item in evidence
                        if item.get("memory_type") == subkind
                    },
                )
                for subkind in retained_subkinds
            ),
        ):
            if not expected_map:
                continue
            heads = (
                await session.execute(
                    select(
                        CompanionHead.entry_id,
                        CompanionHead.revision,
                        CompanionHead.allowed,
                    ).where(
                        CompanionHead.domain == domain,
                        CompanionHead.kind == check_kind,
                        CompanionHead.entry_id.in_(expected_map),
                    )
                )
            ).all()
            actual_map = {
                identity: revision for identity, revision, allowed in heads if allowed
            }
            if actual_map != expected_map:
                raise ValueError("Selected memory changed before publication")

        recheck_rel_msg_ids = sorted(
            {
                msg_id
                for item in evidence
                if item.get("memory_type") == "retained_relationship"
                for field in ("timeline_message_id", "message_id")
                if isinstance((msg_id := item.get(field)), str) and msg_id
            }
        )
        recheck_tl_msg_ids = sorted(
            {
                msg_id
                for item in evidence
                if item.get("memory_type") == "retained_timeline"
                if isinstance((msg_id := item.get("message_id")), str) and msg_id
            }
        )
        all_recheck_msg_ids = sorted(set(recheck_rel_msg_ids) | set(recheck_tl_msg_ids))
        if all_recheck_msg_ids:
            if scope is None:
                raise ValueError("Original source scope changed before publication")
            recheck_heads = {
                sh.source_id: sh
                for sh in (
                    await session.execute(
                        select(SourceHead).where(
                            SourceHead.scope == scope,
                            SourceHead.source_id.in_(all_recheck_msg_ids),
                        )
                    )
                ).scalars()
            }
            for msg_id in recheck_rel_msg_ids:
                sh = recheck_heads.get(msg_id)
                if sh is not None and (not sh.allowed or sh.conflicted):
                    raise ValueError(
                        "Retained relationship source changed before publication"
                    )
            for msg_id in recheck_tl_msg_ids:
                if msg_id in recheck_heads:
                    raise ValueError(
                        "Retained timeline source changed before publication"
                    )

        final_refs = tuple(
            dict.fromkeys(
                (ref["message_id"], ref["revision"])
                for item in evidence
                for ref in item.get("source_refs", ())
                if isinstance(ref, dict)
                and isinstance(ref.get("message_id"), str)
                and isinstance(ref.get("revision"), str)
            )
        )
        if final_refs:
            checked = await authority.sources.read_many_in_session(
                session, event, final_refs, states_only=True
            )
            if any(
                checked.get(pair, {}).get("state") != "available"
                for pair in final_refs
            ):
                raise ValueError("Selected source changed before publication")

    reference_owner = getattr(context, "companion_memory_references", None)
    if reference_owner is None:
        raise ValueError("Original memory reference owner is unavailable")
    interpreted = await reference_owner.issue(event, evidence)
    platform_refs = tuple(
        SourceReference(
            namespace="platform",
            source_id=message_id,
            revision=revision,
            scope=scope,
            persona_id=event.get_extra("_trace_persona_id"),
        )
        for message_id, revision in dict.fromkeys(
            (ref["message_id"], ref["revision"])
            for item in evidence
            for ref in item.get("source_refs", ())
            if isinstance(ref, dict)
            and isinstance(ref.get("message_id"), str)
            and isinstance(ref.get("revision"), str)
        )
    )
    references = (*interpreted, *platform_refs)
    result = {
        "ok": True,
        "status": "evidence_found" if evidence else "empty",
        "action": action,
        "step": step,
        "max_steps": max_steps,
        "evidence": evidence,
        "paths": all_paths,
        "_references": references,
    }
    if source_context:
        result["source_context"] = source_context
    return result
