"""Content-addressed retention and verified readback of legacy memory/diary files."""

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from sqlalchemy import select, text

from astrbot.core.db.po import CompanionHead, CompanionRevision


@dataclass(frozen=True)
class MemoryFile:
    """One captured retained file with its exact relative POSIX path and raw bytes."""

    name: str
    content: bytes


@dataclass(frozen=True)
class MemoryFilesSnapshot:
    """Ordered, digest-verified snapshot of retained legacy memory files."""

    files: tuple[MemoryFile, ...]
    digest: str


def memory_files_digest(files) -> str:
    """Compute a deterministic domain-separated SHA-256 over ordered memory files."""
    digest = hashlib.sha256(b"astrbot-retained-memory-files-v1\0")
    for file in sorted(files, key=lambda item: item.name):
        encoded_name = file.name.encode("utf-8")
        digest.update(len(encoded_name).to_bytes(8, "big"))
        digest.update(encoded_name)
        digest.update(len(file.content).to_bytes(8, "big"))
        digest.update(file.content)
    return digest.hexdigest()


def capture_memory_files(root, names) -> MemoryFilesSnapshot:
    """Read exact named files beneath root without following escaping paths."""
    base = Path(root).resolve()
    captured = []
    for raw_name in sorted(set(names)):
        posix = PurePosixPath(str(raw_name))
        if posix.is_absolute() or ".." in posix.parts:
            raise ValueError(f"Invalid retained memory file name: {raw_name}")
        target = (base / Path(*posix.parts)).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            raise ValueError(f"Missing retained memory file: {raw_name}")
        captured.append(MemoryFile(name=posix.as_posix(), content=target.read_bytes()))
    files = tuple(captured)
    return MemoryFilesSnapshot(files=files, digest=memory_files_digest(files))


async def archive_memory_files(database, snapshot, *, source_identity: str):
    """Persist a verified MemoryFilesSnapshot into companion revisions."""
    if (
        not isinstance(snapshot, MemoryFilesSnapshot)
        or not isinstance(source_identity, str)
        or not source_identity.strip()
    ):
        raise ValueError("Invalid retained memory files snapshot or identity")
    if memory_files_digest(snapshot.files) != snapshot.digest:
        raise ValueError("Retained memory files digest mismatch")
    identity = hashlib.sha256(source_identity.encode()).hexdigest()
    domain = json.dumps(["legacy_memory_files", identity], separators=(",", ":"))
    now = time.time()
    async with database.get_db() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        key = domain, "legacy_memory_files", identity
        head = await session.get(CompanionHead, key)
        root = (
            await session.get(CompanionRevision, (*key, head.revision))
            if head is not None
            else None
        )
        if root is not None:
            existing = json.loads(root.payload)
            if existing.get("digest") == snapshot.digest:
                return {"state": "unchanged", "revision": head.revision}
        refs = []
        for file in snapshot.files:
            file_id = hashlib.sha256(
                f"{domain}\0{file.name}".encode("utf-8")
            ).hexdigest()
            file_key = (domain, "legacy_memory_file", file_id)
            file_head = await session.get(CompanionHead, file_key)
            file_sha = hashlib.sha256(file.content).hexdigest()
            next_rev = 1
            if file_head is not None:
                prev = await session.get(
                    CompanionRevision, (*file_key, file_head.revision)
                )
                prev_payload = json.loads(prev.payload) if prev is not None else {}
                if prev_payload.get("sha256") == file_sha:
                    refs.append({"id": file_id, "revision": file_head.revision})
                    continue
                next_rev = file_head.revision + 1
            file_payload = json.dumps(
                {
                    "name": file.name,
                    "raw_hex": file.content.hex(),
                    "sha256": file_sha,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="legacy_memory_file",
                    entry_id=file_id,
                    revision=next_rev,
                    payload=file_payload,
                    source_refs="[]",
                    created_at=now,
                )
            )
            if file_head is None:
                session.add(
                    CompanionHead(
                        domain=domain,
                        kind="legacy_memory_file",
                        entry_id=file_id,
                        revision=next_rev,
                        allowed=True,
                        updated_at=now,
                    )
                )
            else:
                file_head.revision = next_rev
                file_head.allowed = True
                file_head.updated_at = now
            refs.append({"id": file_id, "revision": next_rev})
        root_rev = 1 if head is None else head.revision + 1
        root_payload = json.dumps(
            {"digest": snapshot.digest, "files": refs},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        session.add(
            CompanionRevision(
                domain=domain,
                kind="legacy_memory_files",
                entry_id=identity,
                revision=root_rev,
                payload=root_payload,
                source_refs="[]",
                created_at=now,
            )
        )
        if head is None:
            session.add(
                CompanionHead(
                    domain=domain,
                    kind="legacy_memory_files",
                    entry_id=identity,
                    revision=root_rev,
                    allowed=True,
                    updated_at=now,
                )
            )
        else:
            head.revision = root_rev
            head.allowed = True
            head.updated_at = now
        await session.commit()
    return {"state": "archived", "revision": root_rev}


async def load_memory_files(
    database, *, source_identity: str
) -> MemoryFilesSnapshot | None:
    """Reload and verify a previously archived MemoryFilesSnapshot."""
    identity = hashlib.sha256(source_identity.encode()).hexdigest()
    domain = json.dumps(["legacy_memory_files", identity], separators=(",", ":"))
    async with database.get_db() as session:
        key = domain, "legacy_memory_files", identity
        head = await session.get(CompanionHead, key)
        if head is None or not head.allowed:
            return None
        root = await session.get(CompanionRevision, (*key, head.revision))
        if root is None:
            raise ValueError("Retained memory files root revision missing")
        root_payload = json.loads(root.payload)
        loaded = []
        for ref in root_payload.get("files", []):
            row = await session.get(
                CompanionRevision,
                (domain, "legacy_memory_file", ref["id"], ref["revision"]),
            )
            if row is None:
                raise ValueError("Retained memory file revision missing")
            value = json.loads(row.payload)
            content = bytes.fromhex(value["raw_hex"])
            if hashlib.sha256(content).hexdigest() != value["sha256"]:
                raise ValueError("Retained memory file digest differs")
            loaded.append(MemoryFile(name=value["name"], content=content))
        files = tuple(loaded)
        digest = memory_files_digest(files)
        if digest != root_payload.get("digest"):
            raise ValueError("Retained memory files snapshot digest differs")
        return MemoryFilesSnapshot(files=files, digest=digest)


async def retained_diaries(database):
    """List all verified retained archived diaries without exposing filesystem paths."""
    result = []
    async with database.get_db() as session:
        await session.execute(text("BEGIN"))
        roots = (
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
                    CompanionHead.kind == "legacy_memory_files", CompanionHead.allowed
                )
            )
        ).all()
        for head, row in roots:
            for ref in json.loads(row.payload)["files"]:
                file = await session.get(
                    CompanionRevision,
                    (head.domain, "legacy_memory_file", ref["id"], ref["revision"]),
                )
                if file is None:
                    raise ValueError("Retained diary archive is incomplete")
                value = json.loads(file.payload)
                if re.fullmatch(r"diaries/[^/]+\.txt", value["name"]) is None:
                    continue
                content = bytes.fromhex(value["raw_hex"])
                if hashlib.sha256(content).hexdigest() != value["sha256"]:
                    raise ValueError("Retained diary digest differs")
                try:
                    body = content.decode("utf-8-sig")
                except UnicodeDecodeError:
                    body = ""
                day = PurePosixPath(value["name"]).stem
                result.append(
                    {
                        "entry_id": ref["id"],
                        "revision": ref["revision"],
                        "date": day,
                        "title": body.splitlines()[0][:120]
                        if body.splitlines()
                        else day,
                        "bytes": len(content),
                        "interpretation": "retained_bot_diary",
                    }
                )
    return {
        "state": "available",
        "diaries": sorted(
            result, key=lambda item: (item["date"], item["entry_id"]), reverse=True
        ),
    }


async def retained_diary(database, identity, *, expected_revision):
    """Read one exact current retained diary without accepting a filesystem path.

    Args:
        database: Original database under original dashboard authentication.
        identity: Exact opaque retained file identity from the list operation.
        expected_revision: Exact displayed file revision.

    Returns:
        Complete decoded original diary or unavailable for stale/non-diary input.
        The raw bytes remain preserved when an original encoding is unsupported.
    """
    if (
        not isinstance(identity, str)
        or re.fullmatch(r"[a-f0-9]{64}", identity) is None
        or type(expected_revision) is not int
        or expected_revision < 1
    ):
        return {"state": "unavailable"}
    async with database.get_db() as session:
        await session.execute(text("BEGIN"))
        heads = (
            await session.execute(
                select(CompanionHead).where(
                    CompanionHead.kind == "legacy_memory_file",
                    CompanionHead.entry_id == identity,
                    CompanionHead.revision == expected_revision,
                    CompanionHead.allowed,
                )
            )
        ).scalars().all()
        if len(heads) != 1:
            return {"state": "unavailable"}
        head = heads[0]
        try:
            domain_parts = json.loads(head.domain)
        except ValueError:
            return {"state": "unavailable"}
        if (
            not isinstance(domain_parts, list)
            or len(domain_parts) != 2
            or domain_parts[0] != "legacy_memory_files"
            or not isinstance(domain_parts[1], str)
        ):
            return {"state": "unavailable"}
        archive_id = domain_parts[1]
        root_key = head.domain, "legacy_memory_files", archive_id
        root = await session.get(CompanionHead, root_key)
        if root is None or not root.allowed:
            return {"state": "unavailable"}
        root_row = await session.get(CompanionRevision, (*root_key, root.revision))
        if root_row is None:
            return {"state": "unavailable"}
        root_files = json.loads(root_row.payload).get("files", [])
        if not any(
            ref.get("id") == identity and ref.get("revision") == expected_revision
            for ref in root_files
            if isinstance(ref, dict)
        ):
            return {"state": "unavailable"}
        row = await session.get(
            CompanionRevision, (head.domain, head.kind, head.entry_id, head.revision)
        )
        if row is None:
            return {"state": "unavailable"}
        payload = json.loads(row.payload)
        name = payload.get("name", "")
        if re.fullmatch(r"diaries/[^/]+\.txt", name) is None:
            return {"state": "unavailable"}
        content = bytes.fromhex(payload["raw_hex"])
        if hashlib.sha256(content).hexdigest() != payload["sha256"]:
            raise ValueError("Retained diary digest differs")
        try:
            body = content.decode("utf-8-sig")
            decoded = True
        except UnicodeDecodeError:
            body = ""
            decoded = False
        day = PurePosixPath(name).stem
        return {
            "state": "available",
            "entry_id": head.entry_id,
            "revision": head.revision,
            "date": day,
            "title": body.splitlines()[0][:120] if body.splitlines() else day,
            "text": body,
            "decoded": decoded,
            "bytes": len(content),
            "interpretation": "retained_bot_diary",
        }
