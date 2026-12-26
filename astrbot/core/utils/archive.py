"""Bounded ZIP extraction for installer-owned staging directories."""

import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

MAX_EXPANDED_BYTES = 1024**3
MAX_MEMBERS = 50_000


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
    for member in members:
        total += member.file_size
        if total > MAX_EXPANDED_BYTES:
            raise ValueError("Archive exceeds expanded size limit")
        name = member.orig_filename.replace("\\", "/")
        parts = PurePosixPath(name).parts
        if (
            "\x00" in name
            or name.startswith("/")
            or ":" in name
            or any(
                part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
                for part in parts
            )
            or stat.S_IFMT(member.external_attr >> 16)
            not in (0, stat.S_IFREG, stat.S_IFDIR)
        ):
            raise ValueError("Unsafe archive member: path escapes root directory or is invalid")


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
