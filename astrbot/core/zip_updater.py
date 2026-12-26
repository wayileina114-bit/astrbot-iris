import asyncio
import inspect
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

import certifi
import httpx

from astrbot.core import logger
from astrbot.core.repository import GitHubRepository
from astrbot.core.utils.archive import (
    MAX_DOWNLOAD_BYTES,
    extract_member,
    validate_archive,
)
from astrbot.core.utils.io import ensure_dir
from astrbot.core.utils.version_comparator import VersionComparator

__all__ = ["ReleaseInfo"]


class ReleaseInfo:
    """Describe a repository release exposed by an updater.

    Args:
        version: Release tag used as an update target.
        published_at: Publication timestamp supplied by the release source.
        body: Release notes supplied by the release source.
    """

    version: str
    published_at: str
    body: str

    def __init__(
        self,
        version: str = "",
        published_at: str = "",
        body: str = "",
    ) -> None:
        self.version = version
        self.published_at = published_at
        self.body = body

    def __str__(self) -> str:
        return (
            f"\n{self.body}\n\nVersion: {self.version} | "
            f"Published at: {self.published_at}"
        )


class _RepoZipUpdater:
    """Download and apply ZIP updates from repository hosting providers."""

    def __init__(
        self,
        verify: str | bool | None = None,
    ) -> None:
        """Initialize the shared repository update workflow.

        Args:
            verify: TLS certificate verification configuration for HTTPX.
        """
        self._httpx_verify = certifi.where() if verify is None else verify

    def _create_httpx_client(self, timeout: float = 30.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            follow_redirects=True,
            timeout=timeout,
            trust_env=True,
            verify=self._httpx_verify,
        )

    @staticmethod
    def _truncate_response_body(body: str, max_len: int = 1000) -> str:
        if len(body) <= max_len:
            return body
        return body[:max_len] + "...[truncated]"

    async def _download_file(
        self,
        url: str,
        path: str,
        timeout: float = 1800.0,
        progress_callback=None,
    ) -> None:
        target_path = Path(path)
        ensure_dir(target_path.parent)

        async def _emit_progress(payload: dict) -> None:
            if not progress_callback:
                return
            result = progress_callback(payload)
            if inspect.isawaitable(result):
                await result

        try:
            async with self._create_httpx_client(timeout=timeout) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    headers = getattr(response, "headers", {})
                    total_size = int(headers.get("content-length", 0))
                    downloaded_size = 0
                    start_time = time.time()
                    await _emit_progress(
                        {
                            "url": url,
                            "downloaded": 0,
                            "total": total_size,
                            "percent": 0,
                            "speed": 0,
                        },
                    )
                    with target_path.open("wb") as file:
                        async for chunk in response.aiter_bytes(8192):
                            downloaded_size += len(chunk)
                            if downloaded_size > MAX_DOWNLOAD_BYTES:
                                raise ValueError("Repository download exceeds size limit")
                            file.write(chunk)
                            elapsed_time = max(time.time() - start_time, 1)
                            await _emit_progress(
                                {
                                    "url": url,
                                    "downloaded": downloaded_size,
                                    "total": total_size,
                                    "percent": downloaded_size / total_size
                                    if total_size > 0
                                    else 0,
                                    "speed": downloaded_size / 1024 / elapsed_time,
                                },
                            )
                    await _emit_progress(
                        {
                            "url": url,
                            "downloaded": downloaded_size,
                            "total": total_size,
                            "percent": 1,
                            "speed": 0,
                        },
                    )
        except (asyncio.CancelledError, Exception) as error:
            if not isinstance(error, asyncio.CancelledError):
                logger.error(
                    f"Failed to download file: {url} -> {target_path}: {error}"
                )
            try:
                target_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                logger.warning(
                    "Failed to remove partial download: "
                    f"{url} -> {target_path}: {cleanup_error}"
                )
            raise

    async def _fetch_release_info(self, url: str, latest: bool = True) -> list:
        """请求版本信息。
        返回一个列表，每个元素是一个字典，包含版本号、发布时间、更新内容、commit hash等信息。
        """
        try:
            async with self._create_httpx_client() as client:
                response = await client.get(url)
                response.raise_for_status()
                result = response.json()
            if not result:
                return []
            ret = []
            for release in result:
                ret.append(
                    {
                        "version": release["name"],
                        "published_at": release["published_at"],
                        "body": release["body"],
                        "tag_name": release["tag_name"],
                        "zipball_url": release["zipball_url"],
                    },
                )
        except httpx.HTTPStatusError as e:
            response_body = ""
            if e.response is not None:
                response_body = self._truncate_response_body(e.response.text)
                logger.error(
                    f"Request to {url} failed with status "
                    f"{e.response.status_code}; response: {response_body}",
                )
            raise Exception("Failed to parse release information.") from e
        except Exception as e:
            logger.error(f"An error occurred while parsing release information: {e}")
            raise Exception("Failed to parse release information.") from e
        return ret

    def _compare_version(self, v1: str, v2: str) -> int:
        """Semver 版本比较"""
        return VersionComparator.compare_version(v1, v2)

    async def _check_update(
        self,
        url: str,
        current_version: str,
        consider_prerelease: bool = True,
    ) -> ReleaseInfo | None:
        update_data = await self._fetch_release_info(url)

        sel_release_data = None
        if consider_prerelease:
            tag_name = update_data[0]["tag_name"]
            sel_release_data = update_data[0]
        else:
            for data in update_data:
                # 跳过带有 alpha、beta 等预发布标签的版本
                if re.search(
                    r"[\-_.]?(alpha|beta|rc|dev)[\-_.]?\d*$",
                    data["tag_name"],
                    re.IGNORECASE,
                ):
                    continue
                tag_name = data["tag_name"]
                sel_release_data = data
                break

        if not sel_release_data or not tag_name:
            logger.error("No suitable release was found.")
            return None

        if self._compare_version(current_version, tag_name) >= 0:
            return None
        return ReleaseInfo(
            version=tag_name,
            published_at=sel_release_data["published_at"],
            body=sel_release_data["body"],
        )

    async def _download_repository(
        self, target_path: str, repo_url: str, proxy=""
    ) -> None:
        repository = GitHubRepository.parse(repo_url)

        logger.info(f"Downloading update for {repository.name} ...")
        logger.info(
            "Downloading %s/%s from github %s",
            repository.owner,
            repository.name,
            f"branch {repository.branch}"
            if repository.branch
            else "default reference HEAD",
        )
        release_url = repository.archive_url

        if proxy:
            proxy = proxy.rstrip("/")
            release_url = f"{proxy}/{release_url}"
            logger.info(
                f"A mirror is configured; downloading the {repository.owner}/"
                f"{repository.name} source "
                f"from the mirror: {release_url}",
            )

        await self._download_file(release_url, target_path + ".zip")

    def _extract_archive(
        self, zip_path: str, target_dir: str, *, replace_tree: bool = False
    ) -> None:
        """Stage a complete update before touching the installation.

        Args:
            zip_path: Downloaded ZIP path.
            target_dir: Installation root.
            replace_tree: Replace a plugin as a unit instead of updating core entries.

        Raises:
            ValueError: If the archive or target is unsafe.
            OSError: If extraction or activation fails.
        """
        target = Path(target_dir).absolute()
        if target.is_symlink() or target.is_junction():
            raise ValueError("Refusing to replace a linked installation")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as work:
            stage = Path(work).resolve() / "new"
            stage.mkdir()
            with zipfile.ZipFile(zip_path, "r") as archive:
                validate_archive(archive)
                wrapper = self._resolve_archive_root_dir(archive.namelist())
                strip = len(Path(wrapper).parts)
                for member in archive.infolist():
                    extract_member(archive, member, stage, strip=strip)
            if not any(stage.iterdir()):
                raise ValueError("Empty update package")
            if replace_tree:
                changes = [(stage, target)]
            else:
                target.mkdir(exist_ok=True)
                # Runtime state is not part of a core update.
                changes = [
                    (item, target / item.name)
                    for item in stage.iterdir()
                    if item.name.casefold() not in {".git", ".venv", "venv", "data", ".env"}
                ]
            self._activate_update(changes, target.parent)
        try:
            Path(zip_path).unlink()
        except OSError:
            logger.warning("Could not remove the downloaded update archive")

    @staticmethod
    def _activate_update(changes: list[tuple[Path, Path]], parent: Path) -> None:
        """Swap staged entries, retaining backups until all moves succeed.

        Args:
            changes: Pairs of staged paths and authorized destinations.
            parent: Directory on the installation filesystem.

        Raises:
            OSError: If a swap or rollback fails.
        """
        backup = Path(tempfile.mkdtemp(prefix=".rollback-", dir=parent))
        applied: list[tuple[Path, Path, Path | None]] = []
        try:
            for src, dst in changes:
                if dst.is_symlink() or dst.is_junction():
                    raise ValueError("Refusing to replace a linked update target")
                old = dst.replace(backup / dst.name) if dst.exists() else None
                applied.append((src, dst, old))
                src.replace(dst)
        except BaseException:
            try:
                for src, dst, old in reversed(applied):
                    if not src.exists():
                        dst.replace(src)
                    if old is not None:
                        old.replace(dst)
                backup.rmdir()
            except OSError:
                logger.exception("Update rollback incomplete. Retained backup at %s", backup)
            raise
        shutil.rmtree(backup, ignore_errors=True)

    @staticmethod
    def _resolve_archive_root_dir(entries: list[str]) -> str:
        """Preserve inner folders unless a plugin manifest identifies the root.

        Args:
            entries: Member names from the validated archive.

        Returns:
            One common wrapper, or the unambiguous plugin root shared by all files.
        """
        wrapper = ""
        manifest_root = None
        files = []
        for name in entries:
            parts = PurePosixPath(name.replace("\\", "/")).parts
            if not parts:
                continue
            if len(parts) == 1 and not name.endswith(("/", "\\")):
                return ""
            if wrapper and parts[0] != wrapper:
                return ""
            wrapper = parts[0]
            if not name.endswith(("/", "\\")):
                files.append(parts)
                if parts[-1] in {"metadata.yaml", "metadata.yml"}:
                    manifest_root = parts[:-1]
        if manifest_root and all(
            parts[:len(manifest_root)] == manifest_root for parts in files
        ):
            return "/".join(manifest_root)
        return wrapper

    def _format_name(self, name: str) -> str:
        return name.replace("-", "_").lower()
