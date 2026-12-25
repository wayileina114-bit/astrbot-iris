"""Configured library cosine retrieval through original providers and file contracts."""

import hashlib
import json
import math
import re
from importlib.util import find_spec
from pathlib import Path

from astrbot.core.companion.evidence import extends_preparation
from astrbot.core.companion.meme_caption import PURPOSE, MemeSemanticCaption
from astrbot.core.companion.meme_catalog import MemeCatalogEntry
from astrbot.core.companion.meme_index import MemeSemanticIndex
from astrbot.core.companion.settings import configured_flag
from astrbot.core.provider.provider import EmbeddingProvider


class MemeSemanticSearch:
    """Read actual configured indexes without importing a retired plugin runtime."""

    def __init__(self, owner):
        self.owner = owner
        self.context = owner.context
        self.indexer = MemeSemanticIndex(self)

    async def rebuild_index(self, event, pack_id, *, index_only=False):
        """Build a complete generation through original source and compute owners.

        Args:
            event: Original prepared current consumer.
            pack_id: A currently selected library pack.
            index_only: Use existing complete descriptions without new vision.

        Returns:
            Complete native manifest; partial/uncertain work cannot replace it.
        """
        return await self.indexer.rebuild(event, pack_id, index_only=index_only)

    async def caption(self, event, entry):
        """Interpret an actual original library asset through its configured route.

        Args:
            event: Actual prepared source consumer for native indexing or review.
            entry: Trusted current catalog candidate, never a model file locator.

        Returns:
            The existing source-bound visual receipt with semantic attribution,
            or an explicit unavailable outcome. No image is sent to the chat and
            ordinary image-caption configuration is never changed.
        """
        purpose = MemeSemanticCaption(self.context)
        prepared = event.get_extra("_companion_prepared")
        try:
            provider_id = purpose.provider_id(event)
            provider = self.context.get_provider_by_id(provider_id)
            if provider is None:
                raise ValueError("Configured semantic vision provider is unavailable")
            configuration = json.dumps(provider.provider_config, sort_keys=True)
            model = provider.get_model()
            visual = self.context.companion_visual
            snapshot = self.owner._snapshot(event, include_candidates=False)
            request = self.owner._request(
                event, snapshot, "prepare_meme", entry.identifier
            )

            async def permitted():
                if not extends_preparation(
                    event.get_extra("_companion_prepared"), prepared
                ):
                    return False
                if not await self.owner._allowed(event, request, sending=False):
                    return False
                try:
                    return (
                        purpose.provider_id(event) == provider_id
                        and self.context.get_provider_by_id(provider_id) is provider
                        and self.context.companion_visual is visual
                        and provider.get_model() == model
                        and json.dumps(provider.provider_config, sort_keys=True)
                        == configuration
                        and extends_preparation(
                            event.get_extra("_companion_prepared"), prepared
                        )
                    )
                except (ValueError, RuntimeError):
                    return False

            if not await permitted():
                raise ValueError("Semantic interpretation permission changed")
            reference, _metadata, _resource = await self.owner.prepare_source(
                event, entry
            )
            force, retry, origin = self.owner.jobs.operation(event)
            refresh_id = origin if force else None
            if retry and not force:
                previous = await visual.frozen(
                    event,
                    "meme",
                    reference["source_id"],
                    reference["revision"],
                    purpose=PURPOSE,
                )
                if previous.get("outcome") in {
                    "incomplete",
                    "rejected",
                    "not_submitted",
                    "stale",
                }:
                    refresh_id = origin
            return await visual.describe(
                event,
                "meme",
                reference["source_id"],
                reference["revision"],
                purpose=PURPOSE,
                authorize=permitted,
                refresh_id=refresh_id,
            )
        except (OSError, ValueError, RuntimeError):
            return {"state": "unavailable", "outcome": "not_submitted"}

    async def describe_library(self, event, pack_id):
        """Prepare durable library descriptions independently of vector indexing.

        Args:
            event: Actual current source consumer or typed library-management event.
            pack_id: Trusted currently selected installed pack.

        Returns:
            Actual description and review counts from the original visual owner.
        """
        return await self.indexer.caption_only(event, pack_id)

    def route(self, event, pack_id):
        """Resolve the explicit or pinned original embedding provider for a pack.

        Args:
            event: Actual prepared caller used for live pack selection.
            pack_id: A currently bound catalog pack, never a model locator.

        Returns:
            Original provider/configuration/timeout tuple, or None when disabled
            or unavailable. A zero wrapper timeout retains the provider's own
            configured request timeout rather than introducing another deadline.
        """
        snapshot = self.owner._snapshot(event, include_candidates=False)
        if pack_id not in snapshot.pack_ids:
            return None
        settings = self.owner.catalog._settings()
        if not configured_flag(settings, "semantic", "enabled", False):
            return None
        return self._embedding_route(pack_id, settings["semantic"])

    def job_unavailability(self, pack_id, settings):
        """Report local capability failures by library workflow mode."""
        modes = ("full", "caption_only", "retry_failed", "index_only")
        if not configured_flag(settings, "semantic", "enabled", False):
            return dict.fromkeys(modes, "semantic_disabled")

        semantic = settings["semantic"]
        unavailable = {}
        if self._embedding_route(pack_id, semantic) is None:
            unavailable["index_only"] = "embedding_provider_unavailable"
        elif find_spec("faiss") is None:
            unavailable["index_only"] = "vector_index_unavailable"

        vision_id = str(semantic.get("vision_provider_id") or "").strip()
        if not vision_id or (
            self.context.get_provider_by_id(vision_id) is None
            or getattr(self.context, "companion_visual", None) is None
        ):
            unavailable["caption_only"] = "vision_provider_unavailable"
        reason = unavailable.get("index_only") or unavailable.get("caption_only")
        if reason:
            unavailable.update(full=reason, retry_failed=reason)
        return unavailable

    def _embedding_route(self, pack_id, semantic):
        vectors = getattr(self.context, "companion_vectors", None)
        if vectors is None or vectors._closed:
            return None
        selected = str(semantic.get("embedding_provider_id") or "").strip()
        provider = self.context.get_provider_by_id(selected) if selected else None
        if not selected:
            saved = self.owner.catalog._read_json(
                self.owner.catalog.root
                / "semantic_indexes"
                / pack_id
                / "provider_selection.json"
            )
            pinned = str(saved.get("effective_provider_id") or "").strip()
            provider = self.context.get_provider_by_id(pinned) if pinned else None
            if not isinstance(provider, EmbeddingProvider):
                provider = next(
                    (
                        item
                        for item in self.context.get_all_embedding_providers()
                        if isinstance(item, EmbeddingProvider) and item.get_dim()
                    ),
                    None,
                )
        if not isinstance(provider, EmbeddingProvider) or not provider.get_dim():
            return None
        return provider, vectors.provider_fingerprint(provider), 0

    def record(self, pack_id, identity, row, declared):
        """Validate complete portable semantic text against its current index hash.

        Args:
            pack_id: Current selected library pack identity.
            identity: Exact original content/category/path semantic entry hash.
            row: Detached portable metadata, including explicit manual overrides.
            declared: Corresponding actual FAISS manifest item.

        Returns:
            A private native catalog entry and attributed text, or None for stale,
            incomplete, malformed or review-only material. No image is opened.
        """
        if not isinstance(row, dict) or not isinstance(declared, dict):
            return None
        category = str(row.get("category") or "").strip()
        relative = str(row.get("relative_path") or "").replace("\\", "/")
        path = Path(relative)
        digest = str(row.get("content_sha256") or "").lower()
        manual = bool(row.get("manual_override")) or row.get("provenance") in {
            "manual",
            "mixed",
        }
        if (
            not re.fullmatch(r"[0-9a-f]{64}", digest)
            or path.parts != ("memes", category, path.name)
            or category == "needs_review"
            or row.get("caption_status") in {"failed", "running"}
            or row.get("embedding_status") != "done"
            or (not manual or row.get("operator_entry_edited"))
            and row.get("category_fit") == "conflict"
            or identity
            != hashlib.sha256(f"{digest}\0{category}\0{relative}".encode()).hexdigest()
        ):
            return None
        tags = (
            row.get("manual_tags")
            if manual and row.get("manual_tags")
            else row.get("tags", [])
        )
        tags = [tags] if isinstance(tags, str) else tags
        if not isinstance(tags, (list, tuple)):
            return None
        tags = list(
            dict.fromkeys(
                str(item or "").strip() for item in tags if str(item or "").strip()
            )
        )
        if not tags:
            return None
        content_tags = [
            tag for tag in tags if not tag.startswith(("category:", "分类:"))
        ]
        tags = ["category:" + category, *content_tags]
        caption = str(
            (row.get("manual_caption") if manual else "") or row.get("caption") or ""
        ).strip()
        if not caption:
            return None
        visible = str(
            row.get("manual_visible_text", row.get("visible_text", ""))
            if manual
            else row.get("visible_text", "")
        ).strip()
        description = str(row.get("category_description") or "").strip()
        text = ["图片含义：" + caption, "固定分类标签：category:" + category]
        if description:
            text.append("分类含义：" + description)
        text.extend(["语义标签：" + "、".join(content_tags), "图片文字：" + visible])
        if (
            declared.get("text_hash")
            != hashlib.sha256("\n".join(text).encode()).hexdigest()
        ):
            return None
        native_id = (
            "meme:"
            + hashlib.sha256(
                json.dumps(
                    [pack_id, category, path.name, digest],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        )
        return (
            MemeCatalogEntry(native_id, pack_id, category, digest, path.name),
            {"caption": caption, "tags": tags, "visible_text": visible},
        )

    def pack(self, event, pack_id, route):
        """Load a matching complete FAISS index and current portable descriptions.

        Args:
            event: Current original caller used to check catalog bindings.
            pack_id: Actual selected pack.
            route: Exact original provider tuple resolved for this consumer.

        Returns:
            Index, validated metadata records and a revision fingerprint, or None.
            File work runs through the original resource owner's disk operation.
        """
        import faiss

        catalog = self.owner.catalog
        manifest_path = catalog.root / "semantic_indexes" / pack_id / "index_manifest.json"
        manifest = catalog._read_json(manifest_path)
        if not manifest:
            return None
        binding = self.owner._snapshot(event, include_candidates=False)
        if pack_id not in binding.pack_ids:
            return None
        legacy_path = catalog.root / "packs" / pack_id / "semantic_metadata.json"
        if not catalog._owned(legacy_path):
            return None
        if "native_metadata" in manifest:
            try:
                body = legacy_path.read_bytes() if legacy_path.exists() else b""
            except OSError:
                return None
            digest = hashlib.sha256(body).hexdigest()
            if digest != manifest.get("legacy_metadata_sha256") or manifest.get(
                "category_definitions"
            ) != [
                list(row) for row in binding.category_definitions if row[0] == pack_id
            ]:
                return None
            metadata = manifest.get("native_metadata")
        else:
            metadata = catalog._read_json(legacy_path)
        provider, _fingerprint, _timeout = route
        if (
            not isinstance(metadata, dict)
            or not isinstance(metadata.get("images"), dict)
            or manifest.get("pack_id", pack_id) != pack_id
            or manifest.get("index_format") != "faiss-indexflatip-v1"
            or manifest.get("metadata_schema_version") != "2.0"
            or manifest.get("embedding_provider_id") != provider.provider_config["id"]
            or manifest.get("embedding_model") != provider.get_model()
            or manifest.get("embedding_dimension") != provider.get_dim()
            or not isinstance(manifest.get("items"), dict)
        ):
            return None
        filename = manifest.get("index_file") or "index.faiss"
        if not isinstance(filename, str) or not re.fullmatch(
            r"index(?:-[0-9a-f]{32})?\.faiss", filename
        ):
            return None
        index_file = catalog.root / "semantic_indexes" / pack_id / filename
        if not catalog._owned(index_file) or not index_file.is_file():
            return None
        try:
            before = index_file.stat()
            index = faiss.read_index(str(index_file))
            after = index_file.stat()
        except (OSError, RuntimeError):
            return None
        items = manifest["items"]
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or index.d != provider.get_dim()
            or index.metric_type != faiss.METRIC_INNER_PRODUCT
            or index.ntotal != manifest.get("item_count")
            or index.ntotal != len(items)
            or index.ntotal <= 0
        ):
            return None
        entries = {}
        for identity, declared in items.items():
            if not isinstance(declared, dict):
                return None
            faiss_id = declared.get("faiss_id")
            if type(faiss_id) is not int or faiss_id in entries:
                return None
            parsed = self.record(
                pack_id, identity, metadata["images"].get(identity), declared
            )
            if parsed is None:
                return None
            entry, _description = parsed
            if (entry.pack_id, entry.category) not in binding.category_bindings:
                return None
            entries[faiss_id] = parsed
        if len(entries) != index.ntotal:
            return None
        if hasattr(index, "id_map"):
            if set(entries) != set(faiss.vector_to_array(index.id_map).tolist()):
                return None
        if catalog._read_json(manifest_path) != manifest:
            return None
        signature = hashlib.sha256(
            json.dumps(
                [manifest, before.st_size, before.st_mtime_ns],
                ensure_ascii=False,
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return index, entries, signature

    def rank(self, event, prepared, values, top_k, minimum):
        """Rank exact vectors and verify only candidates needed for the result page.

        Args:
            event: Actual prepared caller used to verify live asset bindings.
            prepared: Loaded index, validated records and signature tuple.
            values: Complete original provider query vector.
            top_k: Maximum verified candidates to return.
            minimum: Minimum cosine similarity score.

        Returns:
            Ranked private entries plus public semantic descriptions. Deleted or
            replaced high-ranked assets are skipped by expanding the same search;
            no extra query embedding is requested and no image is decoded.
        """
        import faiss
        import numpy as np

        index, entries, _signature = prepared
        if index.ntotal <= 0 or top_k <= 0:
            return []
        vector = np.asarray([values], dtype="float32")
        faiss.normalize_L2(vector)
        catalog = self.owner.catalog
        catalog_args = self.owner._catalog_args(event)
        found, seen = [], set()
        count = min(index.ntotal, max(top_k, 1))
        while True:
            scores, identities = index.search(vector, count)
            for score, identity in zip(
                scores[0].tolist(), identities[0].tolist(), strict=True
            ):
                if identity < 0 or identity in seen:
                    continue
                seen.add(identity)
                if not math.isfinite(score) or score < minimum:
                    continue
                item = entries.get(identity)
                if item is None:
                    continue
                entry, description = item
                try:
                    path = catalog.entry_path(entry, **catalog_args)
                    with path.open("rb") as original:
                        if (
                            hashlib.file_digest(original, "sha256").hexdigest()
                            != entry.sha256
                        ):
                            continue
                except (OSError, ValueError):
                    continue
                found.append((float(score), entry, description))
                if len(found) >= top_k:
                    break
            if len(found) >= top_k or count >= index.ntotal or scores[0][-1] < minimum:
                break
            count = min(index.ntotal, count * 2)
        return found

    async def search(self, event, query, request):
        """Search currently bound healthy packs using their actual configured models.

        Args:
            event: Actual prepared source consumer.
            query: Intended expression text from the main model.
            request: Canonical host request dictionary bound to this turn.

        Returns:
            Public exact candidates and their descriptions, plus private entries
            used by the existing sending owner. No path, vector or score is public.
        """
        settings = self.owner.catalog._settings()
        semantic = settings.get("semantic", {})
        raw_top_k = semantic.get("top_k", 5)
        raw_min = semantic.get("min_score", 0.25)
        try:
            if type(raw_top_k) is bool or type(raw_min) is bool:
                raise ValueError("Invalid configured semantic threshold")
            top_k, minimum = int(raw_top_k), float(raw_min)
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid configured semantic threshold") from error
        if top_k < 0 or not math.isfinite(minimum) or not -1.0 <= minimum <= 1.0:
            raise ValueError("Invalid configured semantic threshold")
        if top_k == 0:
            return {
                "state": "available",
                "search_mode": "semantic_cosine",
                "candidates": [],
            }
        vectors = getattr(self.context, "companion_vectors", None)
        if vectors is None or vectors._closed:
            return {"state": "unavailable", "reason": "semantic_provider_unavailable"}
        snapshot = self.owner._snapshot(event, include_candidates=False)
        prepared_input = event.get_extra("_companion_prepared")
        ranked, searched = [], 0

        async def permitted():
            return extends_preparation(
                event.get_extra("_companion_prepared"), prepared_input
            ) and await self.owner._allowed(event, request, sending=False)

        # Keep failed mechanical reads for this entire search, so another pack
        # cannot resubmit the same uncertain provider request implicitly.
        async with vectors.reads.scope(self.context.companion.domain(event)):
            for pack_id in snapshot.pack_ids:
                route = self.route(event, pack_id)
                if route is None:
                    continue
                prepared = await self.owner.images._disk(
                    self.pack, event, pack_id, route
                )
                if prepared is None:
                    continue

                def live_route(pack=pack_id, admitted=route):
                    current = self.route(event, pack)
                    return (
                        current
                        if current is not None
                        and current[0] is admitted[0]
                        and current[1] == admitted[1]
                        and current[0].get_model() == admitted[0].get_model()
                        and current[0].get_dim() == admitted[0].get_dim()
                        else None
                    )

                query_vector = await vectors.embedding_from(
                    event,
                    query,
                    resolve=live_route,
                    authorize=permitted,
                    purpose="meme_embedding",
                )
                if query_vector is None:
                    continue
                matches = await self.owner.images._disk(
                    self.rank, event, prepared, query_vector.values, top_k, minimum
                )
                current = await self.owner.images._disk(
                    self.pack, event, pack_id, route
                )
                if current is None or current[2] != prepared[2]:
                    continue
                ranked.extend(matches)
                searched += 1
        if not await permitted():
            return {"state": "permission_denied"}
        if not searched:
            return {"state": "unavailable", "reason": "semantic_index_unavailable"}
        ranked.sort(key=lambda item: (-item[0], item[1].identifier))
        candidates, seen = [], set()
        for _score, entry, description in ranked:
            identity = (entry.sha256, entry.category, entry._filename)
            if identity in seen:
                continue
            seen.add(identity)
            candidates.append(
                {
                    "id": entry.identifier,
                    "pack_id": entry.pack_id,
                    "category": entry.category,
                    "source_kind": "configured_meme",
                    "interpretation": "model_semantic_metadata",
                    **description,
                }
            )
            if len(candidates) >= top_k:
                break
        return {
            "state": "available",
            "search_mode": "semantic_cosine",
            "candidates": candidates,
        }
