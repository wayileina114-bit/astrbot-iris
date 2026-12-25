"""Validate the content-addressed media required by a backup."""

import hashlib
import json
import re
from pathlib import Path, PureWindowsPath
from zipfile import ZipFile

from astrbot.core.utils.owned_media import (
    HISTORY_IMAGE_PREFIX,
    history_image_descriptor,
    history_images,
    legacy_owned_media_digest,
    resolve_legacy_owned_media,
)

_SHA256_RE = re.compile(r"[a-f0-9]{64}")


class OwnedMediaCollector:
    """Collect owned-media references incrementally during streaming database export."""

    def __init__(self) -> None:
        from astrbot.core.companion.life import LIFE_DOMAIN

        self._life_domain = LIFE_DOMAIN
        self.registered_references: list[object] = []
        self.history_image_urls: list[str] = []
        self.references: list[object] = []
        self.legacy_media: list[tuple[str, str]] = []
        self._authorized_revisions: set[tuple[object, object, object]] = set()
        self._seen_legacy_digests: set[str] = set()
        self._deferred_error: Exception | None = None

    def observe(self, table_name: str, row: dict) -> None:
        """Record owned-media references from one exported database row.

        Args:
            table_name: Main database table name.
            row: Serialized row dictionary for the table.
        """
        if table_name == "external_source_media":
            self.registered_references.append(row.get("sha256"))
            return

        if table_name == "conversations":
            for _, _, image in history_images(row.get("content")):
                if image["url"].startswith(HISTORY_IMAGE_PREFIX):
                    self.history_image_urls.append(image["url"])
            return

        if table_name == "source_heads":
            if row.get("allowed") is True and not row.get("conflicted"):
                self._authorized_revisions.add(
                    (row.get("scope"), row.get("source_id"), row.get("revision"))
                )
            return

        if table_name == "source_revisions":
            content = row.get("content")
            if not isinstance(content, str):
                return
            source = None
            if '"owned_sha256"' in content:
                try:
                    source = json.loads(content)
                except json.JSONDecodeError as exc:
                    if self._deferred_error is None:
                        self._deferred_error = exc
                    return
                if (
                    isinstance(source, dict)
                    and source.get("source_kind") == "protocol_accepted"
                ):
                    for asset in source.get("assets", []):
                        if isinstance(asset, dict) and "owned_sha256" in asset:
                            self.references.append(asset["owned_sha256"])
            if (
                '"protocol_accepted"' in content
                and (row.get("scope"), row.get("source_id"), row.get("revision"))
                in self._authorized_revisions
                and "file:" in content.lower()
                and hashlib.sha256(content.encode()).hexdigest() == row.get("revision")
            ):
                if source is None:
                    try:
                        source = json.loads(content)
                    except json.JSONDecodeError:
                        return
                if (
                    not isinstance(source, dict)
                    or source.get("source_kind") != "protocol_accepted"
                ):
                    return
                assets = source.get("assets")
                if not isinstance(assets, list):
                    return
                for asset in assets:
                    if not isinstance(asset, dict) or "owned_sha256" in asset:
                        continue
                    reference = asset.get("reference")
                    if not isinstance(
                        reference, str
                    ) or not reference.strip().lower().startswith("file:"):
                        continue
                    try:
                        digest = legacy_owned_media_digest(reference)
                    except ValueError:
                        continue
                    if digest is None or digest in self._seen_legacy_digests:
                        continue
                    self._seen_legacy_digests.add(digest)
                    self.legacy_media.append((digest, reference))
            return

        if table_name == "external_action_jobs":
            receipt = row.get("receipt")
            if (
                row.get("namespace")
                not in {"image_generation", "image_generation_item"}
                or not isinstance(receipt, str)
                or '"owned"' not in receipt
            ):
                return
            try:
                parsed = json.loads(receipt)
            except json.JSONDecodeError as exc:
                if self._deferred_error is None:
                    self._deferred_error = exc
                return
            creation = parsed.get("creation") if isinstance(parsed, dict) else None
            if isinstance(creation, dict):
                for resource in creation.get("resources", []):
                    if isinstance(resource, dict) and set(resource) == {"owned"}:
                        self.references.append(resource["owned"])
            return

        if table_name == "companion_revisions":
            if row.get("domain") != self._life_domain or row.get("kind") != "life_entry":
                return
            payload = row.get("payload")
            if not isinstance(payload, str) or '"explore_pixiv"' not in payload:
                return
            try:
                entry = json.loads(payload)
            except (json.JSONDecodeError, TypeError):
                return
            if (
                not isinstance(entry, dict)
                or entry.get("kind") != "explore_pixiv"
                or entry.get("outcome") != "completed"
                or not isinstance(entry.get("artifacts"), list)
            ):
                return
            for artifact in entry["artifacts"]:
                if not isinstance(artifact, dict):
                    continue
                if "sha256" in artifact or (
                    isinstance(artifact.get("path"), str) and artifact["path"].strip()
                ):
                    self.references.append(artifact.get("sha256"))

    def release_source_heads(self) -> None:
        """Free authorized source-head keys once source revisions have been scanned."""
        self._authorized_revisions.clear()

    @classmethod
    def from_main_data(
        cls,
        main_data: dict[str, list[dict]],
        *,
        tables: tuple[str, ...] = (
            "external_source_media",
            "conversations",
            "source_heads",
            "source_revisions",
            "external_action_jobs",
            "companion_revisions",
        ),
    ) -> "OwnedMediaCollector":
        """Build a collector from an already-loaded main database dictionary.

        Args:
            main_data: Main database tables and rows.
            tables: Ordered table subset to inspect.

        Returns:
            Populated collector with the same references as streaming inspection.
        """
        collector = cls()
        for table_name in tables:
            for row in main_data.get(table_name, []):
                collector.observe(table_name, row)
            if table_name == "source_revisions":
                collector.release_source_heads()
        return collector


def scan_legacy_owned_media(
    main_data: dict[str, list[dict]] | OwnedMediaCollector, media_root: Path
) -> tuple[list[str], list[str]]:
    """Split authorized legacy file media into recoverable and already-missing digests.

    Raises:
        ValueError: An on-disk legacy media file exists but fails SHA-256 or root checks.
    """
    collector = (
        main_data
        if isinstance(main_data, OwnedMediaCollector)
        else OwnedMediaCollector.from_main_data(
            main_data, tables=("source_heads", "source_revisions")
        )
    )
    base = media_root.resolve()
    recoverable: list[str] = []
    missing: list[str] = []
    for digest, reference in collector.legacy_media:
        candidate = base / f"{digest}.media"
        if candidate.exists() or candidate.is_symlink():
            if resolve_legacy_owned_media(reference, root=base) is None:
                raise ValueError(
                    f"Invalid or corrupted legacy companion media {digest}"
                )
            recoverable.append(digest)
        else:
            missing.append(digest)
    return sorted(recoverable), sorted(missing)


def validate_owned_media(
    archive: ZipFile,
    main_data: dict[str, list[dict]] | OwnedMediaCollector,
    *,
    includes_media: bool,
    validate_registered: bool = True,
    legacy_media_root: Path | None = None,
    missing_legacy_media: list[str] | None = None,
) -> list[str]:
    """Verify that the archive can restore owned database references byte for byte.

    Args:
        archive: Backup containing the media directory.
        main_data: Main database rows or incremental collector captured by the backup.
        includes_media: Whether this backup restores the companion media directory.
        validate_registered: Check the original-media ledger. Older archives
            without a media directory may still carry instance-local paths.
        legacy_media_root: Live owned media directory to check during export.
        missing_legacy_media: Digests explicitly recorded as absent before export.

    Returns:
        Sorted list of legacy digests confirmed absent before export.

    Raises:
        ValueError: An owned reference is invalid, missing, or has different bytes.
    """
    declared_missing: set[str] = set()
    if missing_legacy_media is not None:
        if not isinstance(missing_legacy_media, list) or any(
            not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest)
            for digest in missing_legacy_media
        ):
            raise ValueError("Invalid missing_legacy_media manifest entry")
        declared_missing = set(missing_legacy_media)

    collector = (
        main_data
        if isinstance(main_data, OwnedMediaCollector)
        else OwnedMediaCollector.from_main_data(main_data)
    )
    if collector._deferred_error is not None:
        raise collector._deferred_error

    references: list[object] = []
    if validate_registered:
        references.extend(collector.registered_references)

    for image_url in collector.history_image_urls:
        references.append(history_image_descriptor(image_url)[1])

    references.extend(collector.references)

    legacy_digests: set[str] = set()
    unavailable_legacy: set[str] = set()
    archive_names = set(archive.namelist())
    for digest, reference in collector.legacy_media:
        if legacy_media_root is not None:
            base = legacy_media_root.resolve()
            candidate = base / f"{digest}.media"
            if candidate.exists() or candidate.is_symlink():
                if resolve_legacy_owned_media(reference, root=base) is None:
                    raise ValueError(
                        f"Invalid or corrupted legacy companion media {digest}"
                    )
                legacy_digests.add(digest)
            else:
                if missing_legacy_media is not None and digest not in declared_missing:
                    raise ValueError(
                        f"Unrecorded missing legacy companion media {digest}"
                    )
                unavailable_legacy.add(digest)
        else:
            member = f"directories/companion_media/{digest}.media"
            if digest in declared_missing and member not in archive_names:
                unavailable_legacy.add(digest)
            else:
                legacy_digests.add(digest)

    if legacy_digests and not includes_media:
        raise ValueError(
            f"Backup is missing legacy companion media {min(legacy_digests)}"
        )
    if references and not includes_media:
        raise ValueError("Backup omits the companion media directory")
    digests = legacy_digests
    for digest in references:
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ValueError("Invalid companion media digest")
        digests.add(digest)
    for digest in sorted(digests):
        member = f"directories/companion_media/{digest}.media"
        try:
            with archive.open(member) as media:
                actual = hashlib.file_digest(media, "sha256").hexdigest()
        except KeyError as exc:
            raise ValueError(f"Backup is missing companion media {digest}") from exc
        if actual != digest:
            raise ValueError(f"Backup companion media checksum mismatch for {digest}")
    return sorted(unavailable_legacy)


def relocate_owned_media_paths(
    main_data: dict[str, list[dict]], media_root: Path
) -> None:
    """Point validated media rows and their owned life artwork at the restored root."""
    from astrbot.core.companion.life import LIFE_DOMAIN

    life_paths = {}
    for row in main_data.get("external_source_media", []):
        digest = row["sha256"]
        destination = str((media_root / f"{digest}.media").resolve())
        row["owned_path"] = destination
        if (
            row.get("scope") == LIFE_DOMAIN
            and row.get("namespace") == "action:life-drawing"
            and row.get("position") == 0
        ):
            life_paths[digest] = destination

    for row in main_data.get("companion_revisions", []):
        if row.get("domain") != LIFE_DOMAIN or row.get("kind") != "life_entry":
            continue
        try:
            entry = json.loads(row.get("payload"))
        except (json.JSONDecodeError, TypeError):
            continue
        if (
            not isinstance(entry, dict)
            or entry.get("kind") not in {"create_art", "explore_pixiv"}
            or entry.get("outcome") != "completed"
            or not isinstance(entry.get("artifacts"), list)
        ):
            continue
        is_pixiv = entry.get("kind") == "explore_pixiv"
        changed = False
        for artifact in entry["artifacts"]:
            if not isinstance(artifact, dict):
                continue
            digest, original = artifact.get("sha256"), artifact.get("path")
            if not isinstance(digest, str) or not isinstance(original, str):
                continue
            if is_pixiv:
                if not _SHA256_RE.fullmatch(digest):
                    continue
                destination = str((media_root / f"{digest}.media").resolve())
            else:
                if digest not in life_paths:
                    continue
                destination = life_paths[digest]
            if (
                PureWindowsPath(original).name == f"{digest}.media"
                and original != destination
            ):
                artifact["path"] = destination
                changed = True
        if changed:
            row["payload"] = json.dumps(
                entry, ensure_ascii=False, separators=(",", ":")
            )
