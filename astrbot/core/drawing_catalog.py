"""Read-only native artist metadata; selection is always explicit and exact."""

import copy
import hashlib
import json
import math
import os
import stat as stat_mod
import threading
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


class DrawingCatalog:
    """Keep mechanical catalog parsing out of prompts and the provider lifecycle."""

    def __init__(self, directory, *, bundled=None):
        self.directory = Path(directory)
        self.bundled = (
            Path(bundled)
            if bundled is not None
            else Path(__file__).parent / "resources/drawing_catalog.json"
        )
        self._lock = threading.Lock()
        self._signature, self._entries, self.revision = None, (), None
        self._by_id: dict[str, dict] = {}
        self._by_exact: dict[str, list[dict]] = {}

    def _load_snapshot(self):
        """Load complete versioned metadata and preserve exact artist combinations.

        Returns:
            Atomic ``(entries, by_id, by_exact, revision)`` snapshot under lock.

        Raises:
            ValueError: Source metadata, IDs or exact recipes are inconsistent.
            OSError: A configured present source cannot be fully read.
        """
        paths = [
            self.bundled,
            *(
                self.directory / name
                for name in (
                    "nax_v5_popular.json",
                    "nax_v5_trending.json",
                    "artists.json",
                    "combos.json",
                )
            ),
        ]
        with self._lock:
            signature = []
            present_paths = []
            for path in paths:
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if not stat_mod.S_ISREG(st.st_mode):
                    continue
                signature.append((str(path), st.st_ino, st.st_mtime_ns, st.st_size))
                present_paths.append(path)
            if signature == self._signature:
                return self._entries, self._by_id, self._by_exact, self.revision
            artists, combinations, versions = {}, {}, []
            for path in present_paths:
                raw = path.read_bytes()
                versions.append((path.name, hashlib.sha256(raw).hexdigest()))
                value = json.loads(raw.decode("utf-8-sig"))
                if path == self.bundled:
                    groups = (
                        (artists, value["artists"]),
                        (combinations, value["combos"]),
                    )
                elif path.name.startswith("nax_v5_"):
                    groups = ((artists, value["artists"]),)
                else:
                    groups = (
                        (
                            combinations if path.name == "combos.json" else artists,
                            value,
                        ),
                    )
                for target, rows in groups:
                    if not isinstance(rows, list):
                        raise ValueError("Artist metadata requires complete row arrays")
                    for row in rows:
                        if not isinstance(row, dict) or not row.get("id"):
                            raise ValueError(
                                "Artist metadata requires stable identities"
                            )
                        target[str(row["id"])] = row
            records, tags = [], {}
            for identity, row in artists.items():
                tag = row.get("tag") or row.get("danbooru_tag")
                if not tag:
                    tag = (
                        parse_qs(
                            urlsplit((row.get("urls") or {}).get("danbooru", "")).query
                        ).get("tags")
                        or [row.get("name", "")]
                    )[0]
                tag = str(tag).replace("\\(", "(").replace("\\)", ")").strip()
                if not tag:
                    raise ValueError("Artist metadata is missing its exact tag")
                tags[identity] = tag if tag.startswith("artist:") else "artist:" + tag
                record = {
                    "id": "artist:" + identity,
                    "kind": "artist",
                    "name": str(row.get("name") or tag),
                    "prompt": tags[identity],
                    "style_desc": str(row.get("style_desc") or ""),
                    "model": str(row.get("model") or "未标注，需确认模型适配"),
                    "source": str(row.get("source") or "Configured artist metadata"),
                }
                for key in ("preview_url", "popularity"):
                    if row.get(key):
                        record[key] = copy.deepcopy(row[key])
                records.append((record, row))
            for identity, row in combinations.items():
                prompt = row.get("prompt")
                if not prompt:
                    parts = []
                    for item in row.get("items", []):
                        tag = tags.get(str(item["artist_id"]))
                        weight = float(item.get("weight", 1))
                        if not tag or not math.isfinite(weight):
                            raise ValueError(
                                "Artist combination contains invalid references or weight"
                            )
                        parts.append(f"{weight:g}::{tag} ::")
                    prompt = ", ".join(parts)
                if not isinstance(prompt, str) or not prompt.strip():
                    raise ValueError("Artist combination has no exact recipe")
                record = {
                    "id": "combo:" + identity,
                    "kind": "combo",
                    "name": str(row.get("name") or identity),
                    "prompt": prompt,
                    "style_desc": str(
                        row.get("style_desc")
                        or row.get("description")
                        or row.get("style_category")
                        or ""
                    ),
                    "model": str(row.get("model") or "未标注，需确认模型适配"),
                    "source": str(
                        row.get("source") or "Configured combination metadata"
                    ),
                }
                records.append((record, row))
            current = []
            for record, row in records:
                extra_terms = []
                for key in ("aliases", "tags", "keywords", "style_category", "notes"):
                    val = row.get(key)
                    if isinstance(val, str):
                        extra_terms.append(val)
                    elif isinstance(val, list):
                        extra_terms.extend(str(item) for item in val if item)
                haystack = unicodedata.normalize(
                    "NFKC",
                    " ".join(
                        filter(
                            None,
                            (
                                record["id"],
                                record["kind"],
                                record["name"],
                                record["prompt"],
                                record["style_desc"],
                                record["model"],
                                record["source"],
                                *extra_terms,
                            ),
                        )
                    ),
                ).casefold()
                current.append((record, haystack))
            by_id: dict[str, dict] = {}
            by_exact: dict[str, list[dict]] = {}
            for record, _haystack in current:
                norm_id = unicodedata.normalize("NFKC", record["id"]).casefold()
                by_id.setdefault(norm_id, record)
                norm_name = unicodedata.normalize("NFKC", record["name"]).casefold()
                norm_prompt = unicodedata.normalize("NFKC", record["prompt"]).casefold()
                by_exact.setdefault(norm_name, []).append(record)
                if norm_prompt != norm_name:
                    by_exact.setdefault(norm_prompt, []).append(record)
            self.revision = hashlib.sha256(
                json.dumps(
                    versions, ensure_ascii=False, separators=(",", ":")
                ).encode()
            ).hexdigest()
            self._signature = signature
            self._entries = tuple(current)
            self._by_id = by_id
            self._by_exact = by_exact
            return self._entries, self._by_id, self._by_exact, self.revision

    def _load(self):
        """Return ``(entries, by_id, by_exact)`` atomically under ``self._lock``."""
        entries, by_id, by_exact, _revision = self._load_snapshot()
        return entries, by_id, by_exact

    def resolve(self, selector):
        """Resolve one exact artist or combination recipe without guessing.

        Args:
            selector: Exact catalog ID, recipe prompt, or unambiguous name.

        Returns:
            Detached copy of the matched catalog record.

        Raises:
            ValueError: Selector is invalid, missing, or ambiguous.
        """
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError("Artist selector is required")
        needle = unicodedata.normalize("NFKC", selector.strip()).casefold()
        _entries, by_id, by_exact = self._load()
        matched_id = by_id.get(needle)
        if matched_id is not None:
            return copy.deepcopy(matched_id)
        exact_matches = by_exact.get(needle, ())
        if len(exact_matches) == 1:
            return copy.deepcopy(exact_matches[0])
        if len(exact_matches) > 1:
            raise ValueError("Artist selector is ambiguous")
        raise ValueError("Artist selector was not found")

    def search(self, query="", *, kind="all", limit=10, offset=0):
        """Search local read-only artist and combination catalog metadata.

        Args:
            query: Space-separated keywords matched against normalized metadata.
            kind: Filter kind ('all', 'artist', or 'combo').
            limit: Positive maximum number of rows returned for this page.
            offset: Non-negative starting index for pagination.

        Returns:
            Complete selected public metadata and explicit next-page information.

        Raises:
            ValueError: Search query, kind, limit or offset is invalid.
        """
        if not isinstance(query, str):
            raise ValueError("Catalog search query must be text")
        if kind is None:
            kind = "all"
        if kind not in {"all", "artist", "combo"}:
            raise ValueError("Catalog search kind is invalid")
        if type(limit) is not int or limit < 1 or type(offset) is not int or offset < 0:
            raise ValueError("Catalog search pagination is invalid")
        entries, _by_id, _by_exact, revision = self._load_snapshot()
        needle = unicodedata.normalize("NFKC", query.strip()).casefold()
        terms = needle.split() if needle else []
        matched = [
            record
            for record, haystack in entries
            if (kind == "all" or record["kind"] == kind)
            and all(term in haystack for term in terms)
        ]
        total = len(matched)
        page = matched[offset : offset + limit]
        next_offset = offset + len(page) if offset + len(page) < total else None
        return {
            "state": "available",
            "revision": revision,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": next_offset is not None,
            "next_offset": next_offset,
            "results": [copy.deepcopy(record) for record in page],
        }
