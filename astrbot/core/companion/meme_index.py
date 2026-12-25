"""Incremental native meme generations using existing source/vector/action owners."""

import asyncio
import hashlib
import json
import math
import os
import re
import time
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import func, or_, select

from astrbot.core.companion.meme_caption import PURPOSE, VIEW_KEY
from astrbot.core.db.po import CompanionHead, ExternalActionJob


def _windows_atomic_replace(src, dst, *, payload_bytes: bytes | None = None, attempts: int = 5) -> None:
    """Atomically replace dst on Windows, tolerating transient WinError 5 sharing locks."""
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if payload_bytes is not None:
                try:
                    if dst.exists() and dst.read_bytes() == payload_bytes:
                        return
                except OSError:
                    pass
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.02 * (attempt + 1))


class MemeSemanticIndex:
    """Build complete local generations without another provider/store/runtime."""

    def __init__(self, semantic):
        self.semantic = semantic
        self.owner = semantic.owner
        self._locks = {}

    def inventory(self, event, pack_id):
        """Snapshot exact current pack bytes and category metadata.

        Args:
            event: Actual original prepared consumer.
            pack_id: A currently bound configured pack.

        Returns:
            Immutable candidates and category descriptions for this pack only.

        Raises:
            ValueError: The current pack or original lifecycle is unavailable.
        """
        admitted = self.owner.jobs.admission(event)
        snapshot = self.owner._snapshot(event, include_candidates=admitted is None)
        if pack_id not in snapshot.pack_ids:
            raise ValueError("Index pack is not currently selected")
        if admitted is not None:
            entries, categories = admitted[0]
            if categories != tuple(
                row for row in snapshot.category_definitions if row[0] == pack_id
            ):
                raise ValueError("Admitted library categories changed")
            for entry in entries:
                path = self.owner.catalog.entry_path(
                    entry, **self.owner._catalog_args(event)
                )
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                if entry.pack_id != pack_id or digest.hexdigest() != entry.sha256:
                    raise ValueError("Admitted library asset changed")
            return entries, categories
        return (
            tuple(entry for entry in snapshot.entries if entry.pack_id == pack_id),
            tuple(row for row in snapshot.category_definitions if row[0] == pack_id),
        )

    def metadata(self, pack_id, manifest):
        """Read the selected native snapshot or untouched portable legacy import.

        Args:
            pack_id: Actual configured pack.
            manifest: Detached currently selected index manifest.

        Returns:
            Metadata, exact legacy input digest and its detached contents. A
            changed legacy import overlays old rows during an explicit rebuild.

        Raises:
            ValueError: A present metadata input is malformed or outside its root.
        """
        catalog = self.owner.catalog
        path = catalog.root / "packs" / pack_id / "semantic_metadata.json"
        if not catalog._owned(path):
            raise ValueError("Semantic metadata input escaped its configured root")
        body = path.read_bytes() if path.exists() else b""
        legacy = json.loads(body.decode("utf-8-sig")) if body else {}
        if not isinstance(legacy, dict) or not isinstance(
            legacy.get("images", {}), dict
        ):
            raise ValueError("Semantic metadata input is invalid")
        digest = hashlib.sha256(body).hexdigest()
        native = manifest.get("native_metadata")
        metadata = json.loads(
            json.dumps(native if isinstance(native, dict) else legacy)
        )
        if not isinstance(metadata.get("images", {}), dict):
            raise ValueError("Selected semantic metadata is invalid")
        metadata.setdefault("images", {})
        if native is not None and manifest.get("legacy_metadata_sha256") != digest:
            metadata["images"].update(legacy.get("images", {}))
        return metadata, digest, legacy

    def manage_entries(
        self, pack_id, *, offset=0, limit=30, category=None, query=None, edit=None
    ):
        """Inspect or update descriptions in the original installed library.

        Args:
            pack_id: Actual installed pack selected by local dashboard management.
            offset: First displayed row of the exact catalog snapshot.
            limit: Maximum entries to return in one page.
            category: Optional exact category filter.
            query: Optional case-insensitive text search across entry fields.
            edit: Optional exact entry identity, revision, operation and values.

        Returns:
            The safe description page or a committed/stale correction outcome.
        """
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("Invalid library entry limit")
        owner, catalog = self.owner, self.owner.catalog
        configuration = owner.jobs.configuration(pack_id)
        snapshot = catalog.snapshot(installed_pack=pack_id)
        categories = {
            cat: description
            for pack, cat, description in snapshot.category_definitions
            if pack == pack_id
        }
        folder = catalog.root / "semantic_indexes" / pack_id
        selector = folder / "index_manifest.json"
        manifest = catalog._read_json(selector)
        if not catalog._owned(selector) or (selector.exists() and not manifest):
            raise ValueError("Selected library metadata is invalid")
        metadata, digest, _legacy = self.metadata(pack_id, manifest)
        rows, selected = [], None
        for entry in snapshot.entries:
            relative = f"memes/{entry.category}/{entry._filename}"
            identity = hashlib.sha256(
                f"{entry.sha256}\0{entry.category}\0{relative}".encode()
            ).hexdigest()
            raw = metadata["images"].get(identity)
            row = raw if isinstance(raw, dict) else {}
            revision = hashlib.sha256(
                json.dumps(
                    [identity, row, categories], ensure_ascii=False, sort_keys=True
                ).encode()
            ).hexdigest()
            manual = bool(row.get("manual_override")) or row.get("provenance") in {
                "manual",
                "mixed",
            }
            if edit is not None:
                if identity == edit[0]:
                    selected = entry, identity, revision, dict(row), manual
                    break
            else:
                tags = (
                    (row.get("manual_tags") or row.get("tags", []))
                    if manual
                    else row.get("tags", [])
                )
                tags = [tags] if isinstance(tags, str) else tags
                rows.append(
                    {
                        "entry_id": identity,
                        "revision": revision,
                        "category": entry.category,
                        "name": entry._filename,
                        "caption": (
                            row.get("manual_caption") or row.get("caption", "")
                            if manual
                            else row.get("caption", "")
                        ),
                        "tags": [
                            tag
                            for tag in tags
                            if isinstance(tag, str)
                            and not tag.startswith(("category:", "分类:"))
                        ]
                        if isinstance(tags, (list, tuple))
                        else [],
                        "visible_text": (
                            row.get("manual_visible_text", row.get("visible_text", ""))
                            if manual
                            else row.get("visible_text", "")
                        ),
                        "category_fit": row.get("category_fit", "uncertain"),
                        "embedding_status": row.get("embedding_status", "pending"),
                        "provenance": "manual"
                        if manual
                        else "auto"
                        if row.get("caption")
                        else "pending",
                    }
                )
        if edit is None:
            category_counts = {key: 0 for key in categories}
            for row in rows:
                category_counts[row["category"]] = (
                    category_counts.get(row["category"], 0) + 1
                )
            filtered = rows
            if isinstance(category, str) and category:
                filtered = [row for row in filtered if row["category"] == category]
            if isinstance(query, str) and query:
                q = query.casefold()
                filtered = [
                    row
                    for row in filtered
                    if any(
                        isinstance(value, str) and q in value.casefold()
                        for value in (
                            row["name"],
                            row["category"],
                            row["caption"],
                            row["visible_text"],
                            *row["tags"],
                        )
                    )
                ]
            return {
                "state": "available",
                "items": filtered[offset : offset + limit],
                "categories": list(categories),
                "total": len(filtered),
                "offset": offset,
                "limit": limit,
                "total_all": len(rows),
                "category_counts": category_counts,
            }
        if selected is None or selected[2] != edit[1]:
            return {"state": "stale"}
        entry, identity, _revision, row, manual = selected
        operation, changes = edit[2:]
        if operation == "image" and not changes:
            image = catalog.prepare(
                entry.identifier, entry=entry, installed_pack=pack_id
            )
            if (
                owner.jobs.configuration(pack_id) != configuration
                or catalog._read_json(selector) != manifest
            ):
                return {"state": "stale"}
            return {"state": "available", "image": image}
        fields = (
            "caption",
            "tags",
            "visible_text",
            "category_fit",
            "category_review_status",
            "category_review_reason",
        )
        target_category = entry.category
        if operation == "edit" and set(changes) == {"caption", "tags", "visible_text"}:
            caption, tags, visible = (
                changes["caption"],
                changes["tags"],
                changes["visible_text"],
            )
            if (
                not isinstance(caption, str)
                or not caption.strip()
                or len(caption) > 4000
                or not isinstance(visible, str)
                or len(visible) > 4000
                or not isinstance(tags, list)
                or len(tags) > 50
                or any(
                    not isinstance(tag, str)
                    or not tag.strip()
                    or len(tag) > 80
                    or tag.strip().startswith(("category:", "分类:"))
                    for tag in tags
                )
            ):
                raise ValueError("Invalid manual description")
            if not manual:
                for key in fields:
                    row["auto_" + key] = row.get(key, [] if key == "tags" else "")
            row.update(
                caption=caption.strip(),
                manual_caption=caption.strip(),
                tags=[
                    "category:" + target_category,
                    *dict.fromkeys(tag.strip() for tag in tags),
                ],
                visible_text=visible,
                manual_visible_text=visible,
                manual_override=True,
                provenance="manual",
                caption_status="done",
            )
            row["manual_tags"] = row["tags"][1:]
        elif operation == "restore_auto" and not changes and manual:
            for key in fields:
                row[key] = row.get("auto_" + key, [] if key == "tags" else "")
            for key in ("manual_caption", "manual_tags", "manual_visible_text"):
                row.pop(key, None)
            row.pop("operator_category_confirmed", None)
            row.update(
                manual_override=False,
                provenance="ai",
                caption_status="done" if row["caption"] and row["tags"] else "pending",
            )
        elif (
            operation == "confirm"
            and not changes
            or (
                operation == "move"
                and set(changes) == {"category"}
                and isinstance(changes["category"], str)
                and changes["category"] in categories
                and changes["category"] != target_category
            )
        ):
            target_category = changes.get("category", target_category)
            row.update(
                category_fit="match",
                category_review_status="manual_confirmed",
                category_review_reason="",
                operator_category_confirmed=True,
            )
        else:
            raise ValueError("Invalid library entry operation")
        relative = f"memes/{target_category}/{entry._filename}"
        new_identity = hashlib.sha256(
            f"{entry.sha256}\0{target_category}\0{relative}".encode()
        ).hexdigest()
        row.update(
            entry_id=new_identity,
            content_sha256=entry.sha256,
            relative_path=relative,
            category=target_category,
            category_description=categories[target_category],
            embedding_status="pending",
            operator_entry_edited=True,
        )
        metadata["images"].pop(identity, None)
        metadata["images"][new_identity] = row
        current = {
            **manifest,
            "native_metadata": metadata,
            "legacy_metadata_sha256": digest,
            "category_definitions": [
                [pack_id, key, value] for key, value in categories.items()
            ],
        }
        source = catalog.entry_path(entry, installed_pack=pack_id)
        target = source.parent.parent / target_category / source.name
        if not catalog._owned(target) or (operation == "move" and target.exists()):
            raise ValueError("Selected category target is unavailable")
        actual = hashlib.sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                actual.update(chunk)
        if (
            actual.hexdigest() != entry.sha256
            or owner.jobs.configuration(pack_id) != configuration
            or catalog._read_json(selector) != manifest
        ):
            return {"state": "stale"}
        folder.mkdir(parents=True, exist_ok=True)
        manifest_tmp = folder / f".index_manifest-{uuid4().hex}.tmp"
        moved = False
        try:
            if operation == "move":
                target.parent.mkdir(parents=True, exist_ok=True)
                _windows_atomic_replace(source, target)
                moved = True
            manifest_bytes = json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8")
            manifest_tmp.write_bytes(manifest_bytes)
            _windows_atomic_replace(manifest_tmp, selector, payload_bytes=manifest_bytes)
        except BaseException:
            if moved and target.exists() and not source.exists():
                try:
                    _windows_atomic_replace(target, source)
                except OSError:
                    pass
            raise
        finally:
            manifest_tmp.unlink(missing_ok=True)
        result = {"state": "committed", "entry_id": new_identity}
        if operation == "edit":
            result["revision"] = hashlib.sha256(
                json.dumps(
                    [new_identity, row, categories], ensure_ascii=False, sort_keys=True
                ).encode()
            ).hexdigest()
        return result

    def publish(self, folder, manifest, results, current, retained_rows=None):
        """Atomically select complete metadata and an immutable local FAISS file.

        Args:
            folder: Actual owned library index directory.
            manifest: Base manifest fields bound to this generation.
            results: Complete validated entry IDs, metadata and numeric vectors.
            current: Synchronous check verifying sources/settings did not change.
            retained_rows: Operator corrections awaiting a usable description or vector.

        Returns:
            The published manifest dictionary after atomic selection.

        Raises:
            ValueError: Current sources, configuration or vectors are invalid.
            OSError: Complete local index/metadata publication failed.
        """
        import faiss
        import numpy as np

        if not results:
            raise ValueError("Cannot publish an empty semantic index")
        folder.mkdir(parents=True, exist_ok=True)
        dimension = manifest["embedding_dimension"]
        index = faiss.IndexIDMap2(faiss.IndexFlatIP(dimension))
        vectors = np.asarray(
            [values for _identity, _row, _text_hash, values in results],
            dtype="float32",
        )
        if vectors.ndim != 2 or vectors.shape != (len(results), dimension):
            raise ValueError("Published semantic vector matrix shape is invalid")
        faiss.normalize_L2(vectors)
        ids = np.arange(1, len(results) + 1, dtype="int64")
        index.add_with_ids(vectors, ids)
        index_file = f"index-{uuid4().hex}.faiss"
        index_path = folder / index_file
        manifest_tmp = folder / f".index_manifest-{uuid4().hex}.tmp"
        items = {}
        images_map = dict(retained_rows or {})
        for faiss_id, (identity, row, text_hash, _values) in enumerate(results, 1):
            items[identity] = {
                "faiss_id": faiss_id,
                "text_hash": text_hash,
                "content_sha256": row["content_sha256"],
                "category": row["category"],
                "relative_path": row["relative_path"],
            }
            images_map[identity] = row
        payload = {
            "pack_id": manifest["pack_id"],
            "index_format": "faiss-indexflatip-v1",
            "metadata_schema_version": "2.0",
            "index_file": index_file,
            "embedding_provider_id": manifest["embedding_provider_id"],
            "embedding_model": manifest["embedding_model"],
            "embedding_dimension": dimension,
            "item_count": len(items),
            "items": items,
            "native_metadata": {"images": images_map},
            "legacy_metadata_sha256": manifest["legacy_metadata_sha256"],
            "category_definitions": manifest["category_definitions"],
            "updated_at": datetime.now(UTC).isoformat(),
        }
        selected = False
        try:
            faiss.write_index(index, str(index_path))
            manifest_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            manifest_tmp.write_bytes(manifest_bytes)
            if not current():
                raise ValueError("Library changed before local index selection")
            _windows_atomic_replace(
                manifest_tmp,
                folder / "index_manifest.json",
                payload_bytes=manifest_bytes,
            )
            selected = True
        finally:
            manifest_tmp.unlink(missing_ok=True)
            if not selected:
                index_path.unlink(missing_ok=True)
        return payload

    async def description(self, event, entry, metadata, *, authorize, generate=True):
        """Prepare one original and reuse or generate its actual description.

        Args:
            event: Actual prepared source consumer.
            entry: Trusted current catalog entry.
            metadata: Existing selected or portable description rows.
            authorize: Current caller admission and consumption check.
            generate: Allow a new caption, or read only existing attributed text.

        Returns:
            Exact entry identity, complete attributed row and original reference.
            Generated results persist under the existing visual owner; this adds
            no description database or independent model client. Read-only mode
            returns None for an entry without a complete usable description.

        Raises:
            ValueError: The original source or consumer has changed.
            RuntimeError: Interpretation is incomplete or uncertain.
        """
        owner = self.owner
        if not await authorize():
            raise ValueError("Library permission changed while waiting")
        reference, _image, _resource = await owner.prepare_source(event, entry)
        source = await owner.sources.read_external_source(
            event, "meme", reference["source_id"]
        )
        if (
            source.get("state") != "available"
            or source.get("revision") != reference["revision"]
        ):
            raise ValueError("Index original source is unavailable")
        description = source["payload"]["category_description"]
        relative = f"memes/{entry.category}/{entry._filename}"
        identity = hashlib.sha256(
            f"{entry.sha256}\0{entry.category}\0{relative}".encode()
        ).hexdigest()
        previous = metadata["images"].get(identity, {})
        row = dict(previous) if isinstance(previous, dict) else {}
        category_confirmed = (
            row.get("operator_category_confirmed") is True
            and row.get("category_description") == description
        )
        manual = bool(row.get("manual_override")) or row.get("provenance") in {
            "manual",
            "mixed",
        }
        if manual:
            row["manual_override"] = True
        force, _retry, _origin = owner.jobs.operation(event)
        force = force and generate
        selected_id = hashlib.sha256(
            json.dumps(
                ["meme", reference["source_id"], reference["revision"], VIEW_KEY]
            ).encode()
        ).hexdigest()
        async with owner.actions.database.get_db() as session:
            selected = await session.get(
                CompanionHead,
                (
                    event.get_extra("_companion_prepared").domain,
                    "meme_visual_selection",
                    selected_id,
                ),
            )
            selected_revision = (
                selected.revision if selected is not None and selected.allowed else 0
            )
        if (
            force
            or selected_revision != row.get("visual_selection_revision", 0)
            or not (
                row.get("content_sha256") == entry.sha256
                and row.get("relative_path") == relative
                and row.get("category") == entry.category
                and row.get("category_description", "") == description
                and row.get("caption_status") not in {"failed", "running"}
                and row.get("caption")
                and row.get("tags")
            )
        ) and not manual:
            caption = (
                await self.semantic.caption(event, entry)
                if generate
                else await owner.context.companion_visual.frozen(
                    event,
                    "meme",
                    reference["source_id"],
                    reference["revision"],
                    purpose=PURPOSE,
                )
            )
            if caption.get("state") != "available":
                if not generate:
                    return None
                raise RuntimeError(
                    "Semantic caption is unavailable: " + str(caption.get("outcome"))
                )
            row = json.loads(caption["text"])
            if force and not caption.get("selection_revision"):
                raise ValueError("Forced interpretation has been superseded")
            row.update(
                vision_model=caption["provider_id"],
                source_revision=reference["revision"],
                visual_selection_revision=caption.get("selection_revision", 0),
            )
            if category_confirmed:
                row.update(
                    category_fit="match",
                    category_review_status="manual_confirmed",
                    category_review_reason="",
                    operator_category_confirmed=True,
                )
        row.update(
            entry_id=identity,
            content_sha256=entry.sha256,
            relative_path=relative,
            category=entry.category,
            category_description=description,
            caption_status="done",
        )
        caption_text = (
            (row.get("manual_caption") if manual else "") or row.get("caption") or ""
        )
        tags = (
            row.get("manual_tags")
            if manual and row.get("manual_tags")
            else row.get("tags", [])
        )
        tags = [tags] if isinstance(tags, str) else tags
        if (
            not isinstance(tags, (list, tuple))
            or not str(caption_text).strip()
            or not any(str(tag or "").strip() for tag in tags)
        ):
            raise ValueError("Semantic description requires actual caption and tags")
        if not await authorize():
            raise ValueError(
                "Library permission changed before description consumption"
            )
        return identity, row, reference

    async def caption_only(self, event, pack_id):
        """Describe the installed library without requiring an embedding route.

        Args:
            event: Actual current prepared source consumer.
            pack_id: Trusted installed-pack selection.

        Returns:
            Actual complete description count and classification review count.
            Complete captions remain in their original source-bound visual
            ledger for subsequent full builds or explicit review. Existing
            portable/manual descriptions and FAISS selectors are untouched.

        Raises:
            ValueError: Original configuration, source or current owner changed.
            RuntimeError: Any requested description is incomplete or uncertain.
        """
        owner = self.owner
        images, catalog = owner.images, owner.catalog
        task = asyncio.current_task()
        owner._active.add(task)
        try:
            async with self._locks.setdefault(pack_id, asyncio.Lock()):
                snapshot = await images._disk(self.inventory, event, pack_id)
                settings = catalog._settings()
                concurrency = settings.get("semantic", {}).get("concurrency", 1)
                try:
                    concurrency = max(1, min(16, int(concurrency or 1)))
                except (ValueError, TypeError):
                    concurrency = 1
                admission = owner.jobs.admission(event)
                if admission is not None:
                    concurrency = admission[1]
                prepared = event.get_extra("_companion_prepared")
                request = owner._request(
                    event,
                    owner._snapshot(event, include_candidates=False),
                    "prepare_meme",
                    pack_id,
                )
                folder = catalog.root / "semantic_indexes" / pack_id
                baseline = await images._disk(
                    catalog._read_json, folder / "index_manifest.json"
                )
                metadata, import_digest, _legacy = await images._disk(
                    self.metadata, pack_id, baseline
                )

                async def allowed():
                    return (
                        not task.cancelling()
                        and prepared is event.get_extra("_companion_prepared")
                        and catalog._settings() == settings
                        and await owner._allowed(event, request, sending=False)
                    )

                slots = asyncio.Semaphore(concurrency)

                async def entry_result(entry):
                    async with slots:
                        return await self.description(
                            event, entry, metadata, authorize=allowed
                        )

                workers = [
                    asyncio.create_task(entry_result(entry)) for entry in snapshot[0]
                ]
                try:
                    results = await asyncio.gather(*workers)
                finally:
                    for worker in workers:
                        if not worker.done():
                            worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
                if (
                    not await allowed()
                    or await images._disk(self.inventory, event, pack_id) != snapshot
                    or await images._disk(self.metadata, pack_id, baseline)
                    != (metadata, import_digest, _legacy)
                    or not await allowed()
                ):
                    raise ValueError("Library changed during description preparation")
                return {
                    "item_count": len(results),
                    "review_required": sum(
                        not row.get("manual_override")
                        and row.get("category_fit") == "conflict"
                        for _identity, row, _reference in results
                    ),
                }
        finally:
            owner._active.discard(task)

    def incremental_index(self, folder, manifest, provider):
        """Read existing numeric vectors under the original update-only contract.

        Args:
            folder: Actual owned library index directory.
            manifest: Current selected generation, including legacy/manual input.
            provider: Exact original embedding instance selected for this task.

        Returns:
            A verified complete FAISS index, or None for a first index build.
            Description edits do not invalidate otherwise reusable old vectors.

        Raises:
            ValueError: Existing vectors are damaged, mismatched or unreadable;
                an explicit full vector rebuild is required before new spending.
        """
        import faiss

        if not manifest:
            if (folder / "index_manifest.json").exists() or any(
                folder.glob("index*.faiss")
            ):
                raise ValueError("Existing vectors require an explicit full rebuild")
            return None
        if (
            manifest.get("index_format") != "faiss-indexflatip-v1"
            or manifest.get("metadata_schema_version") != "2.0"
            or manifest.get("embedding_provider_id") != provider.provider_config["id"]
            or manifest.get("embedding_model") != provider.get_model()
            or manifest.get("embedding_dimension") != provider.get_dim()
            or not isinstance(manifest.get("items"), dict)
        ):
            raise ValueError("Existing vector route requires an explicit full rebuild")
        name = manifest.get("index_file") or "index.faiss"
        if not isinstance(name, str) or not re.fullmatch(
            r"index(?:-[0-9a-f]{32})?\.faiss", name
        ):
            raise ValueError("Selected vector filename is invalid")
        path = folder / name
        if not self.owner.catalog._owned(path):
            raise ValueError("Selected vector file escaped its original directory")
        try:
            before = path.stat()
            index = faiss.read_index(str(path))
            after = path.stat()
        except (OSError, RuntimeError) as error:
            raise ValueError(
                "Existing vectors require an explicit full rebuild"
            ) from error
        identities = {row.get("faiss_id") for row in manifest["items"].values()}
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or index.d != provider.get_dim()
            or index.metric_type != faiss.METRIC_INNER_PRODUCT
            or index.ntotal != manifest.get("item_count")
            or index.ntotal != len(manifest["items"])
            or len(identities) != index.ntotal
            or not all(type(identity) is int for identity in identities)
            or not hasattr(index, "id_map")
            or identities != set(faiss.vector_to_array(index.id_map).tolist())
        ):
            raise ValueError("Existing vectors require an explicit full rebuild")
        return index

    async def rebuild(self, event, pack_id, *, index_only=False):
        """Generate/reuse authorized semantic entries and publish one full index.

        Args:
            event: Actual prepared host input, never a fabricated human message.
            pack_id: Trusted currently selected library identity.
            index_only: Rebuild only ready descriptions; never start vision.

        Returns:
            Complete selected portable manifest with its immutable index file.

        Raises:
            ValueError: Sources, configuration, manual edits or original route changed.
            RuntimeError: A caption/vector outcome is incomplete or uncertain; no
                replacement request is made to conceal that paid outcome.
            CancelledError: This build was cancelled; started paid intents settle
                under their existing owners and partial files are not selected.
        """
        owner, semantic = self.owner, self.semantic
        force, _retry, force_origin = owner.jobs.operation(event)
        context, catalog, images = owner.context, owner.catalog, owner.images
        route = semantic.route(event, pack_id)
        if route is None:
            raise ValueError("Configured index embedding route is unavailable")
        provider, fingerprint, _timeout = route
        vectors = context.companion_vectors
        prepared = event.get_extra("_companion_prepared")
        account = json.dumps(
            json.loads(owner.sources._scope(event))[:3],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        task = asyncio.current_task()
        owner._active.add(task)
        try:
            async with self._locks.setdefault(pack_id, asyncio.Lock()):
                snapshot = await images._disk(self.inventory, event, pack_id)
                entries, categories = snapshot
                settings = catalog._settings()
                concurrency = settings.get("semantic", {}).get("concurrency", 1)
                try:
                    concurrency = max(1, min(16, int(concurrency or 1)))
                except (ValueError, TypeError):
                    concurrency = 1
                admission = owner.jobs.admission(event)
                if admission is not None:
                    concurrency = admission[1]
                request = owner._request(
                    event,
                    owner._snapshot(event, include_candidates=False),
                    "prepare_meme",
                    pack_id,
                )
                folder = catalog.root / "semantic_indexes" / pack_id
                manifest_path = folder / "index_manifest.json"
                baseline = await images._disk(catalog._read_json, manifest_path)
                metadata, import_digest, _legacy = await images._disk(
                    self.metadata, pack_id, baseline
                )
                model, dimension = provider.get_model(), provider.get_dim()

                def current_route():
                    current = semantic.route(event, pack_id)
                    return (
                        current
                        if current is not None
                        and current[0] is provider
                        and current[1] == fingerprint
                        and current[0].get_model() == model
                        and current[0].get_dim() == dimension
                        else None
                    )

                async def allowed(*, settling=False):
                    return (
                        (settling or not task.cancelling())
                        and prepared is event.get_extra("_companion_prepared")
                        and context.companion_vectors is vectors
                        and not vectors._closed
                        and catalog._settings() == settings
                        and current_route() is not None
                        and await owner._allowed(event, request, sending=False)
                    )

                def pin_provider():
                    if str(
                        settings.get("semantic", {}).get("embedding_provider_id") or ""
                    ).strip():
                        return
                    folder.mkdir(parents=True, exist_ok=True)
                    selection_path = folder / "provider_selection.json"
                    if not catalog._owned(selection_path):
                        raise ValueError("Provider selection path escaped root")
                    tmp = folder / f".provider_selection-{uuid4().hex}.tmp"
                    try:
                        selection_bytes = json.dumps(
                            {"effective_provider_id": provider.provider_config["id"]},
                            ensure_ascii=False,
                            indent=2,
                        ).encode("utf-8")
                        tmp.write_bytes(selection_bytes)
                        _windows_atomic_replace(
                            tmp, selection_path, payload_bytes=selection_bytes
                        )
                    finally:
                        tmp.unlink(missing_ok=True)

                if not await allowed():
                    raise ValueError("Library permission changed before indexing")
                previous_index = None
                if not force:
                    previous_index = await images._disk(
                        self.incremental_index, folder, baseline, provider
                    )
                await images._disk(pin_provider)

                slots = asyncio.Semaphore(concurrency)
                descriptions = {}
                if index_only:

                    async def existing(entry):
                        async with slots:
                            return entry, await self.description(
                                event,
                                entry,
                                metadata,
                                authorize=allowed,
                                generate=False,
                            )

                    probe_workers = [
                        asyncio.create_task(existing(entry)) for entry in entries
                    ]
                    try:
                        probed = await asyncio.gather(*probe_workers)
                    finally:
                        for worker in probe_workers:
                            if not worker.done():
                                worker.cancel()
                        await asyncio.gather(*probe_workers, return_exceptions=True)
                    for entry, result in probed:
                        if result is not None:
                            descriptions[entry.identifier] = result
                    if not descriptions or force and len(descriptions) != len(entries):
                        raise ValueError(
                            "Index-only requires complete existing descriptions"
                        )
                    entries = tuple(
                        entry for entry in entries if entry.identifier in descriptions
                    )
                if not entries:
                    raise ValueError("Cannot build an empty semantic library index")

                parent_job_id = owner.actions.current_job_id
                reusable_items = (
                    baseline.get("items", {})
                    if isinstance(baseline.get("items"), dict)
                    else {}
                )

                async def entry_result(entry):
                    async with slots:
                        identity, row, reference = (
                            descriptions[entry.identifier]
                            if index_only
                            else await self.description(
                                event, entry, metadata, authorize=allowed
                            )
                        )
                        manual = bool(row.get("manual_override")) or row.get(
                            "provenance"
                        ) in {"manual", "mixed"}
                        refresh_vector = force and (index_only or not manual)
                        row.update(embedding_status="done")
                        description = row["category_description"]
                        if row.get("category_fit") == "conflict" and (
                            not manual or row.get("operator_entry_edited")
                        ):
                            raise RuntimeError("Semantic category_review_required")
                        tags = (
                            row.get("manual_tags")
                            if manual and row.get("manual_tags")
                            else row.get("tags", [])
                        )
                        tags = [tags] if isinstance(tags, str) else tags
                        if not isinstance(tags, (list, tuple)):
                            raise ValueError("Semantic tags are invalid")
                        tags = list(
                            dict.fromkeys(
                                str(item or "").strip()
                                for item in tags
                                if str(item or "").strip()
                            )
                        )
                        tags = [
                            "category:" + entry.category,
                            *(
                                tag
                                for tag in tags
                                if not tag.startswith(("category:", "分类:"))
                            ),
                        ]
                        caption = str(
                            (row.get("manual_caption") if manual else "")
                            or row.get("caption")
                            or ""
                        ).strip()
                        visible = str(
                            row.get("manual_visible_text", row.get("visible_text", ""))
                            if manual
                            else row.get("visible_text", "")
                        ).strip()
                        vector_text = "\n".join(
                            [
                                "图片含义：" + caption,
                                "固定分类标签：category:" + entry.category,
                                *(["分类含义：" + description] if description else []),
                                "语义标签：" + "、".join(tags[1:]),
                                "图片文字：" + visible,
                            ]
                        )
                        text_hash = hashlib.sha256(vector_text.encode()).hexdigest()
                        if not refresh_vector and previous_index is not None:
                            declared = reusable_items.get(identity)
                            if (
                                isinstance(declared, dict)
                                and declared.get("text_hash") == text_hash
                                and type(declared.get("faiss_id")) is int
                                and semantic.record(pack_id, identity, row, declared)
                                is not None
                            ):
                                faiss_id = int(declared["faiss_id"])
                                values = await images._disk(
                                    lambda fid=faiss_id: previous_index.reconstruct(
                                        fid
                                    ).tolist()
                                )
                                if (
                                    len(values) != dimension
                                    or not all(
                                        math.isfinite(value) for value in values
                                    )
                                ):
                                    raise ValueError(
                                        "Previous semantic vector is invalid"
                                    )
                                return identity, row, text_hash, values
                        child_request = {
                            "kind": "meme_index_embedding_v1",
                            "pack_id": pack_id,
                            "entry_id": identity,
                            "source_id": reference["source_id"],
                            "source_revision": reference["revision"],
                            "text_hash": text_hash,
                            "embedding_provider_id": provider.provider_config["id"],
                            "embedding_model": model,
                            "embedding_dimension": dimension,
                            "configuration_hash": fingerprint,
                            "refresh_origin": force_origin if refresh_vector else None,
                        }
                        encoded = json.dumps(
                            child_request,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                        )
                        exact = hashlib.sha256(encoded.encode()).hexdigest()

                        async def authorized(
                            actual=event, _req=child_request, *, settling=False
                        ):
                            if actual is not event or not await allowed(
                                settling=settling
                            ):
                                return False
                            source = await owner.sources.read_external_source(
                                event, "meme", reference["source_id"]
                            )
                            return (
                                source.get("state") == "available"
                                and source.get("revision") == reference["revision"]
                            )

                        receipt = None
                        async with owner.actions.database.get_db() as session:
                            lineage_filter = (
                                ExternalActionJob.parent_job_id.in_(
                                    select(ExternalActionJob.job_id).where(
                                        ExternalActionJob.namespace
                                        == "meme_index_workflow",
                                        or_(
                                            ExternalActionJob.job_id == force_origin,
                                            func.json_extract(
                                                ExternalActionJob.request,
                                                "$.force_origin",
                                            )
                                            == force_origin,
                                        ),
                                    )
                                )
                                if force_origin
                                else ExternalActionJob.parent_job_id == parent_job_id
                            )
                            existing_rows = (
                                (
                                    await session.execute(
                                        select(ExternalActionJob)
                                        .where(
                                            ExternalActionJob.account == account,
                                            ExternalActionJob.namespace
                                            == "meme_index_embedding",
                                            ExternalActionJob.domain == prepared.domain,
                                            ExternalActionJob.fingerprint == exact,
                                            or_(
                                                ExternalActionJob.state
                                                == "acknowledged",
                                                lineage_filter,
                                            ),
                                        )
                                        .order_by(ExternalActionJob.created_at.desc())
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            for stored in existing_rows:
                                if stored.state == "acknowledged" and stored.receipt:
                                    receipt = json.loads(stored.receipt)
                                    break
                                if stored.state in {"unknown", "requested"}:
                                    raise RuntimeError(
                                        "Semantic embedding is unavailable: "
                                        + str(stored.state)
                                    )

                        async def compute():
                            async def settle_permission():
                                return await authorized(settling=True)

                            result = await vectors.embedding_from(
                                event,
                                vector_text,
                                resolve=current_route,
                                authorize=authorized,
                                authorize_result=settle_permission,
                                purpose="meme_index_embedding",
                                refresh_id=force_origin if refresh_vector else None,
                            )
                            if result is None:
                                return {"state": "not_submitted"}
                            return {
                                "state": "acknowledged",
                                "values": list(result.values),
                                "provider_id": result.provider_id,
                                "configuration_hash": result.configuration_hash,
                            }

                        if receipt is None:
                            receipt = await owner.actions.run(
                                event,
                                prepared,
                                "meme_index_embedding",
                                child_request,
                                compute,
                                authorize=authorized,
                            )
                        values = receipt.get("values")
                        if receipt.get("state") != "acknowledged":
                            raise RuntimeError(
                                "Semantic embedding is unavailable: "
                                + str(receipt.get("state"))
                            )
                        if (
                            not isinstance(values, list)
                            or len(values) != dimension
                            or not all(
                                type(value) in {int, float} and math.isfinite(value)
                                for value in values
                            )
                            or sum(value * value for value in values) <= 0
                        ):
                            raise ValueError("Retained semantic vector is invalid")
                        return identity, row, text_hash, values

                workers = [
                    asyncio.create_task(entry_result(entry)) for entry in entries
                ]
                try:
                    results = await asyncio.gather(*workers)
                finally:
                    for worker in workers:
                        if not worker.done():
                            worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)

                if not await allowed():
                    raise ValueError("Library permission changed before publication")

                indexed_ids = {identity for identity, _row, _th, _vals in results}
                retained_rows = {
                    key: value
                    for key, value in metadata["images"].items()
                    if key not in indexed_ids and isinstance(value, dict)
                }

                def unchanged():
                    return (
                        current_route() is not None
                        and catalog._settings() == settings
                        and catalog._read_json(manifest_path) == baseline
                        and self.inventory(event, pack_id) == snapshot
                        and self.metadata(pack_id, baseline)
                        == (metadata, import_digest, _legacy)
                    )

                manifest_meta = {
                    "pack_id": pack_id,
                    "embedding_provider_id": provider.provider_config["id"],
                    "embedding_model": model,
                    "embedding_dimension": dimension,
                    "legacy_metadata_sha256": import_digest,
                    "category_definitions": [list(row) for row in categories],
                }
                return await images._disk(
                    self.publish,
                    folder,
                    manifest_meta,
                    results,
                    unchanged,
                    retained_rows,
                )
        finally:
            owner._active.discard(task)
