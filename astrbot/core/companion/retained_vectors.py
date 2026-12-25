"""Original archived numeric values, without inventing embedding-job receipts."""

import hashlib
import json
import re
from collections.abc import Mapping
from functools import lru_cache

from sqlalchemy import select, text, tuple_

from astrbot.core.db.po import CompanionHead, CompanionRevision

from .memory_import import _append
from .vector_codec import decode_vector


def legacy_memory_embedding_hash(row, *, max_chars=1200):
    """Reproduce the stored legacy document contract without loading its runtime.

    Args:
        row: Original complete canonical memory row, never a shortened projection.
        max_chars: Original configured embedding-document limit.

    Returns:
        Exact original SHA1, or None when stored tags/metadata cannot be decoded.
        This bounds only the old embedding representation, not retained memory.
    """
    try:
        tags = json.loads(row.get("tags", "[]"))
        metadata = json.loads(row.get("metadata", "{}"))
    except (TypeError, ValueError):
        return None
    if not isinstance(tags, list):
        return None
    if not isinstance(metadata, dict):
        metadata = {}
    normalized_tags = []
    for tag in tags:
        value = (
            re.sub(r"\s+", " ", str(tag).replace("\u3000", " ")).strip()
            if tag is not None
            else ""
        )
        if len(value) > 80:
            value = value[:79].rstrip() + "…"
        if value:
            normalized_tags.append(value)
    parts = [
        f"类型: {row.get('memory_type', 'observation')}",
        f"范围: {row.get('scope', 'unknown')}/{row.get('visibility', 'internal')}",
        f"标签: {' '.join(normalized_tags)}",
        f"内容: {row.get('content', '')}",
    ]
    for key in (
        "canonical_summary",
        "persona_summary",
        "key_facts",
        "routine_check_notes",
        "topics",
    ):
        value = metadata.get(key)
        if isinstance(value, list):
            value = " ".join(str(item) for item in value if item)
        value = (
            ""
            if value is None
            else re.sub(r"\s+", " ", str(value).replace("\u3000", " ")).strip()
        )
        if len(value) > 1000:
            value = value[:999].rstrip() + "…"
        if value:
            parts.append(f"{key}: {value}")
    if row.get("evidence"):
        parts.append(f"证据: {row['evidence']}")
    document = re.sub(r"\s+", " ", "\n".join(parts).replace("\u3000", " ")).strip()
    maximum = max(200, max_chars)
    if len(document) > maximum:
        document = document[: maximum - 1].rstrip() + "…"
    return hashlib.sha1(document.encode("utf8", errors="ignore")).hexdigest()


async def bind_memory_vectors(vectors, *, source_identity):
    """Pin legacy retrieval compatibility to the actual current native route.

    Args:
        vectors: Current original CompanionVectorReads owner, with no model call.
        source_identity: Exact original store identity used by the archive import.

    Returns:
        Whether an exact current archive/route binding was committed or unchanged.
        Historical model identity remains explicitly not recorded; compatibility
        follows the original provider/document/dimension contract.

    Raises:
        ValueError: Owner, archive or route is absent/changed, or an existing
            binding would silently reinterpret original values under a new model.
    """
    context = vectors.context
    authority = context.companion
    route = vectors._route("embedding")
    if route is None or not isinstance(source_identity, str) or not source_identity:
        raise ValueError("Original embedding route or archive identity is unavailable")
    provider, fingerprint, _timeout = route
    advanced = context.companion_configuration.get("memory", {}).get(
        "retrieval_advanced", {}
    )
    maximum = (
        advanced.get("embedding_max_text_chars", 1200)
        if isinstance(advanced, Mapping)
        else None
    )
    if type(maximum) is not int or maximum < 1:
        raise ValueError("Invalid original embedding document length")
    dimension = provider.get_dim() or 0
    if type(dimension) is not int or dimension < 0:
        raise ValueError("Invalid original embedding dimension")
    archive_id = hashlib.sha256(source_identity.encode()).hexdigest()
    archive_domain = json.dumps(["legacy_memory", archive_id], separators=(",", ":"))

    def current():
        if (
            vectors._closed
            or vectors.indexer._closed
            or context.companion is not authority
            or getattr(context, "companion_vectors", vectors) is not vectors
        ):
            return False
        actual = vectors._route("embedding")
        return (
            actual is not None
            and actual[0] is provider
            and actual[1] == fingerprint
            and context.companion_configuration.get("memory", {})
            .get("retrieval_advanced", {})
            .get("embedding_max_text_chars", 1200)
            == maximum
        )

    if not current():
        raise ValueError("Original embedding owner changed")
    async with authority.database.get_db() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        root_key = archive_domain, "legacy_memory_import", archive_id
        root_head = await session.get(CompanionHead, root_key)
        root = (
            await session.get(CompanionRevision, (*root_key, root_head.revision))
            if root_head and root_head.allowed
            else None
        )
        if root is None:
            raise ValueError("Original memory archive is unavailable")
        payload = json.loads(root.payload)
        key = archive_domain, "legacy_memory_vector_binding", archive_id
        head = await session.get(CompanionHead, key)
        previous = (
            await session.get(CompanionRevision, (*key, head.revision))
            if head
            else None
        )
        if previous is not None:
            original = json.loads(previous.payload)
            if (
                original.get("configuration_hash") != fingerprint
                or original.get("embedding_max_text_chars") != maximum
            ):
                raise ValueError(
                    "Original vectors cannot silently bind to a changed model"
                )
        bound = {
            "archive_digest": payload["digest"],
            "provider_id": provider.provider_config["id"],
            "configuration_hash": fingerprint,
            "dimension": dimension,
            "embedding_max_text_chars": maximum,
            "compatibility": "legacy_provider_document_dimension",
            "historical_model_identity": "not_recorded",
        }
        encoded = json.dumps(
            bound, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        unchanged = previous is not None and previous.payload == encoded
        await _append(session, *key, bound)
        if not current():
            raise ValueError("Original embedding owner changed during binding")
        await session.commit()
    return {
        "state": "unchanged" if unchanged else "bound",
        "archive_digest": payload["digest"],
    }


def parse_retained_vector_lookup(
    memories_payload, embeddings_payload, provider_id, max_chars, dimension
):
    """Reuse numeric data for exact archive payloads without caching authorization."""

    def rows(payload):
        table = json.loads(payload)
        return (
            dict(
                zip(
                    table["columns"],
                    (
                        bytes.fromhex(value) if kind == "blob" else value
                        for kind, value in record
                    ),
                    strict=True,
                )
            )
            for record in table["rows"]
        )

    memories = {row["id"]: row for row in rows(memories_payload)}
    embeddings = {
        row.get("memory_id"): row
        for row in rows(embeddings_payload)
        if row.get("provider_id") == provider_id
    }

    @lru_cache(maxsize=1200)
    def lookup(original_id):
        original, embedding = memories.get(original_id), embeddings.get(original_id)
        if original is None or embedding is None:
            return None
        expected = legacy_memory_embedding_hash(original, max_chars=max_chars)
        if not expected or expected != embedding.get("text_hash"):
            return None
        size = embedding.get("dimension")
        if type(size) is not int or size < 1 or (dimension and size != dimension):
            return None
        values = decode_vector(embedding.get("vector"))
        if values is None or len(values) != size:
            return None
        return expected, values

    return lookup


async def retained_memory_vectors(
    indexer, session, domain, records, provider, fingerprint, maximum
):
    """Read exact authorized imported revisions against one current archived table.

    Args:
        indexer: Original native memory-vector index owner.
        session: Caller-owned original database read transaction.
        domain: Already resolved current physical account/persona/window.
        records: Currently authorized native memory IDs to revision/payload pairs.
        provider: Exact actual route provider; this function never invokes it.
        fingerprint: Actual current route configuration digest.
        maximum: Remaining original configured candidate allowance.

    Returns:
        Complete finite original values, with honest legacy provenance. Changed
        native revisions, stale archive bindings or documents are never scored.
    """
    archives = {}
    for identity, (revision, payload) in records.items():
        legacy = payload.get("_legacy_import")
        if isinstance(legacy, dict) and isinstance(legacy.get("archive_id"), str):
            archives.setdefault(legacy["archive_id"], []).append(
                (identity, revision, legacy.get("original_memory_id"))
            )
    found = []
    for archive_id, candidates in archives.items():
        archive_domain = json.dumps(
            ["legacy_memory", archive_id], separators=(",", ":")
        )
        # Join current allowed revisions inside the caller's read transaction.
        # The numeric cache never grants access to a retired archive table.
        head, row = CompanionHead, CompanionRevision
        visible = (
            select(head.kind, head.entry_id, row.payload)
            .join_from(
                head,
                row,
                (head.domain == row.domain)
                & (head.kind == row.kind)
                & (head.entry_id == row.entry_id)
                & (head.revision == row.revision),
            )
            .where(head.domain == archive_domain, head.allowed)
        )
        metadata = await session.execute(
            visible.where(
                head.entry_id == archive_id,
                head.kind.in_(("legacy_memory_import", "legacy_memory_vector_binding")),
            )
        )
        views = {kind: json.loads(payload) for kind, _, payload in metadata}
        root = views.get("legacy_memory_import", {})
        binding = views.get("legacy_memory_vector_binding", {})
        advanced = indexer.context.companion_configuration.get("memory", {}).get(
            "retrieval_advanced", {}
        )
        if (
            not binding
            or binding.get("archive_digest") != root.get("digest")
            or binding.get("provider_id") != provider.provider_config["id"]
            or binding.get("configuration_hash") != fingerprint
            or not isinstance(advanced, Mapping)
            or binding.get("embedding_max_text_chars")
            != advanced.get("embedding_max_text_chars", 1200)
        ):
            continue
        references = {ref["id"]: ref["revision"] for ref in root.get("tables", [])}
        names = {
            hashlib.sha256(name.encode()).hexdigest(): name
            for name in ("memories", "memory_embeddings")
        }
        if not all(type(references.get(key)) is int for key in names):
            continue
        current = await session.execute(
            visible.where(
                head.kind == "legacy_memory_table",
                tuple_(head.entry_id, head.revision).in_(
                    [(key, references[key]) for key in names]
                ),
            )
        )
        tables = {names[key]: payload for _, key, payload in current}
        if indexer._closed:
            return []
        if len(tables) != 2:
            continue
        lookup = indexer._retained_vector_lookup(
            tables["memories"],
            tables["memory_embeddings"],
            provider.provider_config["id"],
            binding["embedding_max_text_chars"],
            provider.get_dim() or 0,
        )
        for identity, revision, original_id in candidates:
            projection = root.get("memories", {}).get(original_id, {})
            if (
                projection.get("memory_id") != identity
                or projection.get("revision") != revision
                or projection.get("domain") != domain
            ):
                continue
            parsed = lookup(original_id)
            if parsed is None:
                continue
            expected, values = parsed
            found.append(
                {
                    "memory_id": identity,
                    "memory_revision": revision,
                    "provider_id": provider.provider_config["id"],
                    "configuration_hash": fingerprint,
                    "text_hash": expected,
                    "values": values,
                    "origin": "retained_legacy_embedding",
                    "historical_model_identity": "not_recorded",
                }
            )
            if len(found) >= maximum:
                return found
    return found
