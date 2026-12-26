"""Bounded ZIP extraction for installer-owned staging directories."""

import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

MAX_EXPANDED_BYTES = 1024**3
MAX_MEMBERS = 50_000
MAX_COMPRESSION_RATIO = 500
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024


def validate_archive(archive: zipfile.ZipFile) -> None:
    """Validate the entire manifest before creating any output file.

    Args:
        archive: Open ZIP file to inspect.

    Raises:
        ValueError: If a name, file type or expansion budget is unsafe.
    """
    members = archive.infolist()
    if not members or len(members) > MAX_MEMBERS:
        raise ValueError("Invalid archive member count")
    total = 0
    total_compressed = 0
    # A directory can be implicit before its explicit manifest entry. Treat
    # differently cased paths as aliases even on case-sensitive filesystems.
    nodes: dict[str, tuple[str, bool]] = {}
    explicit: set[str] = set()
    for member in members:
        total += member.file_size
        total_compressed += member.compress_size
        if total > MAX_EXPANDED_BYTES:
            raise ValueError("Archive exceeds expanded size limit")
        if (
            member.file_size >= 1024 * 1024
            and member.file_size > MAX_COMPRESSION_RATIO * max(member.compress_size, 1)
        ):
            raise ValueError("Excessive archive compression ratio")
        if stat.S_IFMT(member.external_attr >> 16) not in (
            0,
            stat.S_IFREG,
            stat.S_IFDIR,
        ):
            raise ValueError(
                "Unsafe archive member: path escapes root directory or is invalid"
            )
        name = member.orig_filename.replace("\\", "/")
        parts = PurePosixPath(name).parts
        if name == "./" and member.is_dir() and not member.file_size:
            continue
        if (
            "\x00" in name
            or not parts
            or name.startswith("/")
            or ":" in name
            or any(
                part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
                for part in parts
            )
        ):
            raise ValueError("Unsafe archive member: path escapes root directory or is invalid")
        if len(parts) > 128:
            raise ValueError("Archive path is too deep")
        path = ""
        for i, part in enumerate(parts):
            path = f"{path}/{part}" if path else part
            key = path.casefold()
            node = (path, i < len(parts) - 1 or member.is_dir())
            if nodes.setdefault(key, node) != node:
                raise ValueError("Conflicting archive paths")
        if key in explicit:
            raise ValueError("Duplicate archive path")
        explicit.add(key)
    if (
        total >= 1024 * 1024
        and total > MAX_COMPRESSION_RATIO * max(total_compressed, 1)
    ):
        raise ValueError("Excessive archive compression ratio")


def extract_member(archive: zipfile.ZipFile, member: zipfile.ZipInfo, root: Path, *, strip: int = 0) -> None:
    """Write a validated member into a private, resolved staging directory.

    Args:
        archive: Open ZIP with a validated manifest.
        member: Entry to extract.
        root: Resolved staging path.
        strip: Number of repository wrapper directories to skip.

    Raises:
        ValueError: If the resulting target escapes staging.
    """
    parts = PurePosixPath(member.filename.replace("\\", "/")).parts[strip:]
    if not parts:
        if member.is_dir():
            return
        raise ValueError("Invalid archive root")
    path = root.joinpath(*parts)
    if not path.resolve().is_relative_to(root):
        raise ValueError("Archive path escapes root directory")
    if member.is_dir():
        path.mkdir(parents=True, exist_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # ZipExtFile enforces the declared size and CRC. Exclusive creation
    # rejects duplicates and platform-specific filename aliases.
    with archive.open(member) as source, path.open("xb") as target:
        shutil.copyfileobj(source, target, length=1024 * 1024)
