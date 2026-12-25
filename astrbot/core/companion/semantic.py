"""Version-bound semantic candidates, separate from memory access and publication."""

import math
from collections.abc import Mapping
from operator import mul

from astrbot.core.utils.turn_timing import get_turn_timing

from .settings import configured_flag

try:
    from ._vector_math import cosine as _native_cosine
except (ImportError, OSError):
    _native_cosine = None


try:
    from ._iris_recall import score as _shared_norm_score
except (ImportError, OSError):
    _shared_norm_score = None


def _cosine(query, candidate, query_norm):
    """Score verified values only. Authorization and ranking stay in the caller."""
    if len(query) != len(candidate) or not query_norm or not math.isfinite(query_norm):
        return None
    if _native_cosine is not None:
        value = _native_cosine(query, candidate)
        if value is not NotImplemented:
            return value
    candidate_norm = math.sqrt(sum(map(mul, candidate, candidate)))
    denominator = query_norm * candidate_norm
    if not denominator or not math.isfinite(denominator):
        return None
    similarity = sum(map(mul, query, candidate)) / denominator
    return similarity if math.isfinite(similarity) else None


async def memory_semantic_scores(
    event,
    query,
    vectors,
    configuration,
    *,
    authorize=None,
    candidates=None,
    capture_records=None,
):
    """Score complete current vectors without applying an old score to new content.

    Args:
        event: Actual host persona/account/window owning the recall.
        query: Current exact query, shared only as a mechanical computation.
        vectors: Lifecycle-owned original-provider and persistent-index service.
        configuration: Original retrieval settings, never a parallel route selection.
        authorize: Optional trusted consumer admission/consumption check.
        candidates: Optional exact currently authorized temporal revision set.

    Returns:
        The query vector and weighted scores keyed by exact memory ID/revision.

    Raises:
        ValueError: Configured ranking settings are invalid.
        Exception: The original index/provider error, without an implicit retry.
    """
    threshold = configuration.get("embedding_score_threshold", 0.34)
    weight = configuration.get("embedding_weight", 0.55)
    top_k = configuration.get("embedding_top_k", 32)
    if (
        type(threshold) not in {int, float}
        or not math.isfinite(threshold)
        or not 0 <= threshold <= 1
        or type(weight) not in {int, float}
        or not math.isfinite(weight)
        or not 0 <= weight <= 2
        or type(top_k) is not int
        or top_k < 1
    ):
        raise ValueError("Invalid configured embedding ranking settings")
    notes = getattr(getattr(vectors, "context", None), "companion_notes", None)

    timing = get_turn_timing(event)
    track_timing = timing is not None and timing.enabled

    from .history import HistorySources
    from .settings import capability_enabled
    from .vector_index import _authority_commit_stamp, _authority_stamp_matches

    def _notes_enabled():
        return bool(
            notes is not None
            and notes.current(event)
            and configured_flag(
                vectors.context.companion_configuration.get("memory", {}),
                "visibility",
                "allow_self_timeline_everywhere",
            )
        )

    def _current_route():
        route_fn = getattr(vectors, "_route", None)
        return route_fn("embedding") if callable(route_fn) else None

    def _current_domain():
        ctx = getattr(vectors, "context", None)
        companion = getattr(ctx, "companion", None)
        domain_fn = getattr(companion, "domain", None)
        if not callable(domain_fn):
            return None
        try:
            return domain_fn(event)
        except Exception:
            return None

    def _policy_state():
        ctx = getattr(vectors, "context", None)
        cfg = getattr(ctx, "companion_configuration", None)
        if not isinstance(cfg, Mapping):
            return None
        mem_cfg = cfg.get("memory", {})
        if not isinstance(mem_cfg, Mapping):
            return None
        scope_cfg = mem_cfg.get("scope_control", {})
        if not isinstance(scope_cfg, Mapping):
            return None
        sources_obj = getattr(
            getattr(getattr(vectors, "indexer", None), "authority", None),
            "sources",
            None,
        )
        ext_policies = getattr(sources_obj, "external_source_policies", {}) or {}
        if not all(
            HistorySources._is_builtin_ext_policy(p) for p in ext_policies.values()
        ):
            return None
        ext_fp = tuple(sorted((str(k), id(v)) for k, v in ext_policies.items()))
        desk_path = getattr(
            getattr(getattr(ctx, "companion_soul", None), "store", None),
            "desk_snapshot_path",
            None,
        )
        desk_ver = None
        if desk_path is not None:
            try:
                st = desk_path.stat()
                desk_ver = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            except OSError:
                desk_ver = None
        grp = scope_cfg.get("group_recall_enabled")
        prv = scope_cfg.get("private_recall_enabled")
        return (
            bool(capability_enabled(cfg, "memory")),
            (type(grp), grp),
            (type(prv), prv),
            ext_fp,
            desk_ver,
        )

    indexer_db = getattr(getattr(vectors, "indexer", None), "database", None)
    event_scope = None
    try:
        sources = getattr(
            getattr(getattr(vectors, "indexer", None), "authority", None),
            "sources",
            None,
        )
        scope_fn = getattr(sources, "_scope", None)
        if callable(scope_fn):
            event_scope = scope_fn(event)
    except Exception:
        event_scope = None
    stamp_before = _authority_commit_stamp(indexer_db, scope=event_scope)
    route_before = _current_route()
    notes_enabled_before = _notes_enabled()
    domain_before = _current_domain()
    policy_before = _policy_state()

    def _stamp_reusable():
        if (
            stamp_before is None
            or route_before is None
            or domain_before is None
            or policy_before is None
            or getattr(getattr(vectors, "indexer", None), "_closed", False)
            or getattr(vectors, "_closed", False)
        ):
            return False
        if not _authority_stamp_matches(indexer_db, stamp_before):
            return False
        route_now = _current_route()
        if (
            route_now is None
            or route_now[0] is not route_before[0]
            or route_now[1] != route_before[1]
        ):
            return False
        if _notes_enabled() != notes_enabled_before:
            return False
        if _current_domain() != domain_before:
            return False
        if _policy_state() != policy_before:
            return False
        return True

    async def available(*, capture_out=None):
        if track_timing:
            try:
                timing.record_counter("vector_index_available_calls", 1)
            except Exception:
                pass
        notes_on = _notes_enabled()
        indexer = vectors.indexer
        if callable(getattr(indexer, "available_many", None)) and (
            notes_on or capture_out is not None
        ):
            kinds = ("memory", "note") if notes_on else ("memory",)
            kwargs = {}
            if candidates is not None:
                kwargs["candidates"] = candidates
            if capture_out is not None:
                kwargs["capture_records"] = capture_out
            try:
                res = await indexer.available_many(event, kinds=kinds, **kwargs)
            except TypeError:
                kwargs.pop("capture_records", None)
                res = await indexer.available_many(event, kinds=kinds, **kwargs)
            if notes_on:
                return res
            return res[0], []
        if candidates is not None:
            try:
                current = await indexer.available(event, candidates=candidates)
            except TypeError:
                current = await indexer.available(event)
        else:
            current = await indexer.available(event)
        if notes_on:
            if candidates is not None:
                try:
                    personal_rows = await indexer.available(
                        event, kind="note", candidates=candidates
                    )
                except TypeError:
                    personal_rows = await indexer.available(event, kind="note")
            else:
                personal_rows = await indexer.available(event, kind="note")
            return current, personal_rows
        return current, []

    _a1_ns = timing.now_ns() if track_timing else 0
    try:
        native, personal = await available(capture_out=capture_records)
    finally:
        if track_timing:
            try:
                timing.record_span_duration(
                    "recall_available_1", _a1_ns, timing.now_ns()
                )
            except Exception:
                pass
    indexed = native + personal
    if candidates is not None:
        indexed = [
            item
            for item in indexed
            if (item["memory_id"], item["memory_revision"]) in candidates
        ]
    if not indexed:
        return None, {}

    def revision_key(item):
        return item["memory_id"], item["memory_revision"], item["text_hash"]

    indexed_keys = {revision_key(item) for item in indexed}
    native_entry_id = next(
        (
            item["memory_id"]
            for item in native
            if item.get("origin") is None and revision_key(item) in indexed_keys
        ),
        None,
    )
    note_entry_id = next(
        (item["memory_id"] for item in personal if revision_key(item) in indexed_keys),
        None,
    )
    verified_result = None

    async def permitted(*, for_result=False):
        nonlocal verified_result
        if authorize is not None and not await authorize():
            return False
        if not for_result and native_entry_id is not None:
            current = await vectors.indexer.available(
                event, native_entry_id=native_entry_id
            )
            if any(revision_key(item) in indexed_keys for item in current):
                return True
        if (
            not for_result
            and note_entry_id is not None
            and notes.current(event)
            and configured_flag(
                vectors.context.companion_configuration.get("memory", {}),
                "visibility",
                "allow_self_timeline_everywhere",
            )
        ):
            from .vector_index import MemoryVectorIndex

            if isinstance(vectors.indexer, MemoryVectorIndex):
                single = await vectors.indexer.available(
                    event, kind="note", native_entry_id=note_entry_id
                )
                if any(revision_key(item) in indexed_keys for item in single):
                    return True
        if for_result and _stamp_reusable():
            if track_timing:
                try:
                    timing.record_counter("semantic_stamp_reused", 1)
                except Exception:
                    pass
            verified_result = indexed
            return True
        _v_ns = timing.now_ns() if track_timing else 0
        if isinstance(capture_records, dict):
            capture_records.clear()
        try:
            memory_rows, note_rows = await available()
        finally:
            if track_timing:
                try:
                    timing.record_span_duration(
                        "recall_available_verify", _v_ns, timing.now_ns()
                    )
                except Exception:
                    pass
        rows = memory_rows + note_rows
        allowed = any(revision_key(item) in indexed_keys for item in rows)
        if allowed and for_result:
            verified_result = rows
        return allowed

    async def verify_result():
        return await permitted(for_result=True)

    vector = await vectors.query(
        event,
        query,
        **(
            {"authorize": permitted, "authorize_result": verify_result}
            if notes is not None
            else {"authorize": authorize}
            if authorize is not None
            else {}
        ),
    )
    if vector is None:
        return None, {}
    norm = math.sqrt(sum(map(mul, vector.values, vector.values)))
    scored = {}
    native_score_hits = 0
    native_score_fallbacks = 0
    for item in indexed:
        if (
            item["provider_id"] != vector.provider_id
            or item["configuration_hash"] != vector.configuration_hash
        ):
            continue
        similarity = (
            _shared_norm_score(vector.values, item["values"], norm)
            if _shared_norm_score is not None
            else NotImplemented
        )
        if similarity is NotImplemented:
            if _shared_norm_score is not None:
                native_score_fallbacks += 1
            similarity = _cosine(vector.values, item["values"], norm)
        elif _shared_norm_score is not None:
            native_score_hits += 1
        if similarity is not None and similarity >= threshold:
            identity = (
                item["memory_id"],
                item["memory_revision"],
                item["provider_id"],
                item["configuration_hash"],
                item["text_hash"],
            )
            scored[identity] = (similarity, item["values"])
    if track_timing:
        try:
            if native_score_hits:
                timing.record_counter("iris_recall_score_hits", native_score_hits)
            if native_score_fallbacks:
                timing.record_counter(
                    "iris_recall_score_fallbacks", native_score_fallbacks
                )
        except Exception:
            pass
    if not scored:
        if track_timing:
            try:
                timing.record_counter("semantic_indexed_count", len(indexed))
                timing.record_counter("semantic_scored_count", 0)
            except Exception:
                pass
        return vector, {}
    if verified_result is None:
        auth_ok = None
        if _stamp_reusable():
            auth_ok = True if authorize is None else await authorize()
        if auth_ok is True:
            if track_timing:
                try:
                    timing.record_counter("semantic_stamp_reused", 1)
                except Exception:
                    pass
            verified_result = indexed
        elif auth_ok is False:
            return vector, {}
        else:
            _v2_ns = timing.now_ns() if track_timing else 0
            try:
                memory_rows, note_rows = await available()
            finally:
                if track_timing:
                    try:
                        timing.record_span_duration(
                            "recall_available_verify", _v2_ns, timing.now_ns()
                        )
                    except Exception:
                        pass
            verified_result = memory_rows + note_rows
    current = {
        (
            item["memory_id"],
            item["memory_revision"],
            item["provider_id"],
            item["configuration_hash"],
            item["text_hash"],
        ): item["values"]
        for item in verified_result
    }
    ranked = sorted(
        (
            (identity, score)
            for identity, (score, values) in scored.items()
            if (cur := current.get(identity)) is values or cur == values
        ),
        key=lambda item: (-item[1], item[0]),
    )[:top_k]
    if track_timing:
        try:
            timing.record_counter("semantic_indexed_count", len(indexed))
            timing.record_counter("semantic_scored_count", len(scored))
            timing.record_counter("semantic_verified_count", len(ranked))
        except Exception:
            pass
    return vector, {
        (identity[0], identity[1]): weight
        * max(
            0.0,
            min(
                1.0, (score - threshold) / (1.0 - threshold) if threshold < 1 else score
            ),
        )
        for identity, score in ranked
    }
