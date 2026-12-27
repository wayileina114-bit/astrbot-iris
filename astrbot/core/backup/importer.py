"""AstrBot 数据导入器

负责从 ZIP 备份文件恢复所有数据。
导入时进行版本校验：
- 主版本（前两位）不同时直接拒绝导入
- 小版本（第三位）不同时提示警告，用户可选择强制导入
- 版本匹配时也需要用户确认
"""

import base64
import binascii
import collections
import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select

from astrbot.core import logger
from astrbot.core.config.default import VERSION
from astrbot.core.db import BaseDatabase
from astrbot.core.utils.astrbot_path import (
    get_astrbot_data_path,
    get_astrbot_knowledge_base_path,
)
from astrbot.core.utils.version_comparator import VersionComparator

# 从共享常量模块导入
from .constants import (
    EXCLUDED_MAIN_DB_MODELS,
    KB_METADATA_MODELS,
    MAIN_DB_MODELS,
    OPTIONAL_CONFIG_FILES,
    OPTIONAL_DATA_FILES,
    get_backup_directories,
)
from .owned_media import relocate_owned_media_paths, validate_owned_media
from .paths import native_backup_path
from .zip_io import run_zip_worker

if TYPE_CHECKING:
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager


def _get_major_version(version_str: str) -> str:
    """提取版本的主版本部分（前两位）

    Args:
        version_str: 版本字符串，如 "4.9.1", "4.10.0-beta"

    Returns:
        主版本字符串，如 "4.9", "4.10"
    """
    if not version_str:
        return "0.0"
    # 移除 v 前缀和预发布标签
    version = version_str.lower().replace("v", "").split("-")[0].split("+")[0]
    parts = [p for p in version.split(".") if p]  # 过滤空字符串
    if len(parts) >= 2:
        return f"{parts[0]}.{parts[1]}"
    elif len(parts) == 1 and parts[0]:
        return f"{parts[0]}.0"
    return "0.0"


def _validate_path_within(target_path: Path, base_dir: Path) -> bool:
    """Validate that target_path is within base_dir after resolving symlinks.

    Prevents path traversal attacks (CWE-22) by ensuring the resolved
    target path is relative to the resolved base directory.
    """
    try:
        resolved = target_path.resolve(strict=False)
        base_resolved = base_dir.resolve(strict=False)
        return resolved.is_relative_to(base_resolved)
    except (OSError, ValueError):
        return False


CMD_CONFIG_FILE_PATH = os.path.join(get_astrbot_data_path(), "cmd_config.json")
KB_PATH = get_astrbot_knowledge_base_path()
DEFAULT_PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT = 5
PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT_ENV = (
    "ASTRBOT_PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT"
)


def _load_platform_stats_invalid_count_warn_limit() -> int:
    raw_value = os.getenv(PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT_ENV)
    if raw_value is None:
        return DEFAULT_PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT

    try:
        value = int(raw_value)
        if value < 0:
            raise ValueError("negative")
        return value
    except (TypeError, ValueError):
        logger.warning(
            "Invalid env %s=%r, fallback to default %d",
            PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT_ENV,
            raw_value,
            DEFAULT_PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT,
        )
        return DEFAULT_PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT


PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT = (
    _load_platform_stats_invalid_count_warn_limit()
)
_BACKUP_BYTES_KEY = "__astrbot_bytes__"


def _decode_backup_bytes(value: Any) -> bytes:
    """Decode a strict binary envelope produced by the backup exporter.

    Args:
        value: JSON object stored in a binary-capable database field.

    Returns:
        The original bytes.

    Raises:
        ValueError: If the envelope is malformed or not valid base64.
    """
    if not isinstance(value, dict) or set(value) != {_BACKUP_BYTES_KEY}:
        raise ValueError("Invalid binary value in backup")
    encoded = value[_BACKUP_BYTES_KEY]
    if not isinstance(encoded, str):
        raise ValueError("Invalid binary encoding in backup")
    try:
        decoded = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise ValueError("Invalid base64 binary value in backup") from exc
    if base64.b64encode(decoded).decode("ascii") != encoded:
        raise ValueError("Non-canonical base64 binary value in backup")
    return decoded


class _InvalidCountWarnLimiter:
    """Rate-limit warnings for invalid platform_stats count values."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._count = 0
        self._suppression_logged = False

    def warn_invalid_count(self, value: Any, key_for_log: tuple[Any, ...]) -> None:
        if self.limit > 0:
            if self._count < self.limit:
                logger.warning(
                    "platform_stats count 非法，已按 0 处理: value=%r, key=%s",
                    value,
                    key_for_log,
                )
                self._count += 1
                if self._count == self.limit and not self._suppression_logged:
                    logger.warning(
                        "platform_stats 非法 count 告警已达到上限 (%d)，后续将抑制",
                        self.limit,
                    )
                    self._suppression_logged = True
            return

        if not self._suppression_logged:
            # limit <= 0: emit only one suppression warning.
            logger.warning(
                "platform_stats 非法 count 告警已达到上限 (%d)，后续将抑制",
                self.limit,
            )
            self._suppression_logged = True


@dataclass
class ImportPreCheckResult:
    """导入预检查结果

    用于在实际导入前检查备份文件的版本兼容性，
    并返回确认信息让用户决定是否继续导入。
    """

    # 检查是否通过（文件有效且版本可导入）
    valid: bool = False
    # 是否可以导入（版本兼容）
    can_import: bool = False
    # 版本状态: match（完全匹配）, minor_diff（小版本差异）, major_diff（主版本不同，拒绝）
    version_status: str = ""
    # 备份文件中的 AstrBot 版本
    backup_version: str = ""
    # 当前运行的 AstrBot 版本
    current_version: str = VERSION
    # 备份创建时间
    backup_time: str = ""
    # 确认消息（显示给用户）
    confirm_message: str = ""
    # 警告消息列表
    warnings: list[str] = field(default_factory=list)
    # 错误消息（如果检查失败）
    error: str = ""
    # 备份包含的内容摘要
    backup_summary: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "valid": self.valid,
            "can_import": self.can_import,
            "version_status": self.version_status,
            "backup_version": self.backup_version,
            "current_version": self.current_version,
            "backup_time": self.backup_time,
            "confirm_message": self.confirm_message,
            "warnings": self.warnings,
            "error": self.error,
            "backup_summary": self.backup_summary,
        }


class ImportResult:
    """导入结果"""

    def __init__(self) -> None:
        self.success = True
        self.imported_tables: dict[str, int] = {}
        self.imported_files: dict[str, int] = {}
        self.imported_directories: dict[str, int] = {}
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def add_warning(self, msg: str) -> None:
        self.warnings.append(msg)
        logger.warning(msg)

    def add_error(self, msg: str) -> None:
        self.errors.append(msg)
        self.success = False
        logger.error(msg)

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "imported_tables": self.imported_tables,
            "imported_files": self.imported_files,
            "imported_directories": self.imported_directories,
            "warnings": self.warnings,
            "errors": self.errors,
        }


class DatabaseClearError(RuntimeError):
    """Raised when clearing the main database in replace mode fails."""


class AstrBotImporter:
    """AstrBot 数据导入器

    导入备份文件中的所有数据，包括：
    - 主数据库所有表
    - 知识库元数据和文档
    - 配置文件
    - 附件文件
    - 知识库多媒体文件
    - 插件目录（data/plugins）
    - 插件数据目录（data/plugin_data）
    - 配置目录（data/config）
    - T2I 模板目录（data/t2i_templates）
    - WebChat 数据目录（data/webchat）
    - 临时文件目录（data/temp）
    """

    def __init__(
        self,
        main_db: BaseDatabase,
        kb_manager: "KnowledgeBaseManager | None" = None,
        config_path: str = CMD_CONFIG_FILE_PATH,
        kb_root_dir: str = KB_PATH,
    ) -> None:
        self.main_db = main_db
        self.kb_manager = kb_manager
        self.config_path = config_path
        self.kb_root_dir = kb_root_dir

    def pre_check(self, zip_path: str) -> ImportPreCheckResult:
        """预检查备份文件

        在实际导入前检查备份文件的有效性和版本兼容性。
        返回检查结果供前端显示确认对话框。

        Args:
            zip_path: ZIP 备份文件路径

        Returns:
            ImportPreCheckResult: 预检查结果
        """
        result = ImportPreCheckResult()
        result.current_version = VERSION

        if not os.path.exists(zip_path):
            result.error = f"备份文件不存在: {zip_path}"
            return result

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                # 读取 manifest
                try:
                    manifest_data = zf.read("manifest.json")
                    manifest = json.loads(manifest_data)
                except KeyError:
                    result.error = "备份文件缺少 manifest.json，不是有效的 AstrBot 备份"
                    return result
                except json.JSONDecodeError as e:
                    result.error = f"manifest.json 格式错误: {e}"
                    return result

                self._validate_directory_counts(zf, manifest)

                # 提取基本信息
                result.backup_version = manifest.get("astrbot_version", "未知")
                result.backup_time = manifest.get("exported_at", "未知")
                result.valid = True

                tables = manifest.get("tables", {})
                names = zf.namelist()
                document_tables = [
                    name.removeprefix("databases/").removesuffix(".json")
                    for name in names
                    if name.startswith("databases/kb_")
                    and name.endswith("/documents.json")
                    and name.count("/") == 2
                ]
                table_names = list(tables)
                if isinstance(tables.get("main_db"), list):
                    table_names = list(tables["main_db"])
                    if "databases/kb_metadata.json" in names:
                        table_names.extend(tables.get("kb_metadata", []))
                    table_names.extend(document_tables)

                result.backup_summary = {
                    "tables": table_names,
                    "has_knowledge_bases": bool(
                        document_tables or manifest.get("has_knowledge_bases")
                    ),
                    "has_config": bool(manifest.get("has_config"))
                    or any(
                        name == "config/cmd_config.json"
                        or (
                            name.startswith("config/")
                            and name.removeprefix("config/") in OPTIONAL_CONFIG_FILES
                        )
                        or name.startswith("directories/config/")
                        and not name.endswith("/")
                        for name in names
                    ),
                    "directories": manifest.get("directories", []),
                }

                # 检查版本兼容性
                version_check = self._check_version_compatibility(result.backup_version)
                result.version_status = version_check["status"]
                result.can_import = version_check["can_import"]

                # 版本信息由前端根据 version_status 和 i18n 生成显示
                # 不再将版本消息添加到 warnings 列表中，避免中文硬编码
                # warnings 列表保留用于其他非版本相关的警告

                return result

        except zipfile.BadZipFile:
            result.error = "无效的 ZIP 文件"
            return result
        except Exception as e:
            result.error = f"检查备份文件失败: {e}"
            return result

    @staticmethod
    def _validate_directory_counts(zf: zipfile.ZipFile, manifest: dict) -> None:
        """Reject incomplete current-format directories before any restore writes."""
        if VersionComparator.compare_version(manifest.get("version", "1.0"), "1.1") < 0:
            return

        directories = manifest.get("directories", [])
        declared = manifest.get("statistics", {}).get("directories", {})
        if not declared:
            return
        actual: collections.Counter[str] = collections.Counter()
        for entry in zf.infolist():
            if entry.is_dir() or not entry.filename.startswith("directories/"):
                continue
            directory, separator, _ = entry.filename.removeprefix(
                "directories/"
            ).partition("/")
            if separator:
                actual[directory] += 1

        known = get_backup_directories()
        for directory in directories:
            if directory not in known:
                continue
            expected = declared.get(directory, {}).get("files")
            if type(expected) is int and actual[directory] != expected:
                raise ValueError(
                    f"备份目录 {directory.replace('_', ' ')} 文件数量不符："
                    f"清单 {expected}，归档 {actual[directory]}"
                )

    def _check_version_compatibility(self, backup_version: str) -> dict:
        """检查版本兼容性

        规则：
        - 主版本（前两位，如 4.9）必须一致，否则拒绝
        - 小版本（第三位，如 4.9.1 vs 4.9.2）不同时，警告但允许导入

        Returns:
            dict: {status, can_import, message}
        """
        if not backup_version:
            return {
                "status": "major_diff",
                "can_import": False,
                "message": "备份文件缺少版本信息",
            }

        # 提取主版本（前两位）进行比较
        backup_major = _get_major_version(backup_version)
        current_major = _get_major_version(VERSION)

        # 比较主版本
        if VersionComparator.compare_version(backup_major, current_major) != 0:
            return {
                "status": "major_diff",
                "can_import": False,
                "message": (
                    f"主版本不兼容: 备份版本 {backup_version}, 当前版本 {VERSION}。"
                    f"跨主版本导入可能导致数据损坏，请使用相同主版本的 AstrBot。"
                ),
            }

        # 比较完整版本
        version_cmp = VersionComparator.compare_version(backup_version, VERSION)
        if version_cmp != 0:
            return {
                "status": "minor_diff",
                "can_import": True,
                "message": (
                    f"小版本差异: 备份版本 {backup_version}, 当前版本 {VERSION}。"
                ),
            }

        return {
            "status": "match",
            "can_import": True,
            "message": "版本匹配",
        }

    async def import_all(
        self,
        zip_path: str,
        mode: str = "replace",  # "replace" 清空后导入
        progress_callback: Any | None = None,
    ) -> ImportResult:
        """从 ZIP 文件导入所有数据

        Args:
            zip_path: ZIP 备份文件路径
            mode: 导入模式，目前仅支持 "replace"（清空后导入）
            progress_callback: 进度回调函数，接收参数 (stage, current, total, message)

        Returns:
            ImportResult: 导入结果
        """
        result = ImportResult()
        published = []
        rollback_kb = []
        committed = False

        if not os.path.exists(zip_path):
            result.add_error(f"备份文件不存在: {zip_path}")
            return result

        logger.info(f"开始从 {zip_path} 导入备份")

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                # 1. 读取并验证 manifest
                if progress_callback:
                    await progress_callback("validate", 0, 100, "正在验证备份文件...")

                try:
                    manifest_data = zf.read("manifest.json")
                    manifest = json.loads(manifest_data)
                except KeyError:
                    result.add_error("备份文件缺少 manifest.json")
                    return result
                except json.JSONDecodeError as e:
                    result.add_error(f"manifest.json 格式错误: {e}")
                    return result

                # 版本校验
                try:
                    self._validate_version(manifest)
                    self._validate_directory_counts(zf, manifest)
                except ValueError as e:
                    result.add_error(str(e))
                    return result

                if progress_callback:
                    await progress_callback(
                        "validate", 10, 100, "正在校验备份文件完整性..."
                    )
                # Read each entry through the ZIP CRC check before publishing anything.
                names = zf.namelist()
                duplicates = sorted(
                    name
                    for name, count in collections.Counter(names).items()
                    if count > 1
                )
                if duplicates:
                    result.add_error(f"备份文件包含重复条目: {duplicates[0]}")
                    return result
                corrupt_entry = await run_zip_worker(zf.testzip)
                if corrupt_entry is not None:
                    result.add_error(f"备份文件损坏: {corrupt_entry}")
                    return result

                if progress_callback:
                    await progress_callback("validate", 100, 100, "验证完成")

                # 2. 导入主数据库
                if progress_callback:
                    await progress_callback("main_db", 0, 100, "正在导入主数据库...")

                try:
                    checksums = manifest.get("checksums", {})
                    data_dir = Path(self.config_path).parent
                    config_files = (
                        ("config/cmd_config.json", Path(self.config_path), "config"),
                        *(
                            (f"config/{name}", data_dir / name, label)
                            for name, label in OPTIONAL_CONFIG_FILES.items()
                        ),
                        *(
                            (member, data_dir / rel_name, label)
                            for rel_name, (
                                member,
                                label,
                            ) in OPTIONAL_DATA_FILES.items()
                        ),
                    )
                    for member, _, label in config_files:
                        if member not in names and member not in checksums:
                            continue
                        if label == "skills_config" and member not in checksums:
                            raise ValueError(f"备份缺少校验和 ({member})")
                        try:
                            config = await run_zip_worker(
                                self._read_backup_json, zf, member, checksums
                            )
                        except (KeyError, UnicodeError, json.JSONDecodeError) as exc:
                            raise ValueError(
                                f"备份配置文件无效 ({member}): {exc}"
                            ) from exc
                        if not isinstance(config, dict):
                            raise ValueError(f"备份配置文件必须是 JSON 对象 ({member})")

                    main_data = await run_zip_worker(
                        self._read_backup_json,
                        zf,
                        "databases/main_db.json",
                        checksums,
                    )
                    attachment_members = {
                        Path(name).stem: Path(name).name
                        for name in zf.namelist()
                        if name.startswith("files/attachments/")
                        and name.count("/") == 2
                        and not name.endswith("/")
                    }
                    for row in main_data.get("attachments", []):
                        attachment_id = row.get("attachment_id")
                        member = attachment_members.get(attachment_id)
                        if member is None:
                            raise ValueError(
                                f"Backup attachment file is missing ({attachment_id})"
                            )
                        local = data_dir / "attachments" / member
                        if not _validate_path_within(local, data_dir / "attachments"):
                            raise ValueError("Invalid attachment destination")
                        row["path"] = str(local.resolve())
                    supports_directories = (
                        VersionComparator.compare_version(
                            manifest.get("version", "1.0"), "1.1"
                        )
                        >= 0
                    )
                    includes_media = supports_directories and "companion_media" in (
                        manifest.get("directories", [])
                    )
                    unavailable_legacy = await run_zip_worker(
                        validate_owned_media,
                        zf,
                        main_data,
                        includes_media=includes_media,
                        validate_registered=supports_directories,
                        missing_legacy_media=manifest.get("missing_legacy_media"),
                    )
                    if unavailable_legacy:
                        warning = (
                            f"备份包含 {len(unavailable_legacy)} 个导出前已缺失的历史媒体原件，"
                            f"已跳过字节校验: {', '.join(unavailable_legacy)}"
                        )
                        result.warnings.append(warning)
                        logger.warning(warning)
                    if includes_media:
                        await run_zip_worker(
                            relocate_owned_media_paths,
                            main_data,
                            data_dir / "companion" / "media",
                        )

                    async with self.main_db.get_db() as session:
                        async with session.begin():
                            if mode == "replace":
                                await self._clear_main_db(session)
                            imported = await self._import_main_database(
                                main_data, session
                            )
                            await session.flush()
                            for member, destination, label in config_files:
                                if member in names:
                                    await run_zip_worker(
                                        self._publish_file,
                                        zf,
                                        member,
                                        destination,
                                        published,
                                    )
                                    result.imported_files[label] = 1
                            result.imported_files[
                                "attachments"
                            ] = await self._import_attachments(
                                zf,
                                main_data.get("attachments", []),
                                published=published,
                            )
                            result.imported_directories = (
                                await self._import_directories(
                                    zf, manifest, result, published=published
                                )
                            )
                            if not result.success:
                                raise ValueError("Directory restore failed")
                            if (
                                self.kb_manager
                                and "databases/kb_metadata.json" in zf.namelist()
                            ):
                                if progress_callback:
                                    await progress_callback(
                                        "kb", 0, 100, "正在验证并恢复知识库..."
                                    )
                                counts = await self._restore_knowledge_bases(
                                    zf, manifest, mode, rollback_kb=rollback_kb
                                )
                                result.imported_tables.update(counts)
                    committed = True
                    result.imported_tables.update(imported)
                except DatabaseClearError as e:
                    result.add_error(f"清空主数据库失败: {e}")
                    return result
                except Exception as e:
                    result.add_error(f"数据库恢复失败: {e}")
                    return result

                if progress_callback:
                    await progress_callback("main_db", 100, 100, "主数据库导入完成")

            logger.info(f"备份导入完成: {result.to_dict()}")
            return result

        except zipfile.BadZipFile:
            result.add_error("无效的 ZIP 文件")
            return result
        except Exception as e:
            result.add_error(f"导入失败: {e}")
            return result
        finally:
            if not committed:
                for restore, work in reversed(rollback_kb):
                    try:
                        await restore()
                    except Exception as exc:
                        result.add_error(
                            f"Knowledge base rollback failed ({work}): {exc}"
                        )
                    else:
                        shutil.rmtree(work, ignore_errors=True)
                for target, previous, work in reversed(published):
                    try:
                        if target.exists():
                            target.rename(work / "rejected")
                        if previous is not None:
                            previous.rename(target)
                    except OSError as exc:
                        result.add_error(f"File rollback failed ({work}): {exc}")
                    else:
                        shutil.rmtree(work, ignore_errors=True)
            else:
                for _, work in rollback_kb:
                    shutil.rmtree(work, ignore_errors=True)
                for _, _, work in published:
                    shutil.rmtree(work, ignore_errors=True)

    @staticmethod
    def _publish_restore_path(staged, target, work, published):
        previous = target.rename(work / "original") if target.exists() else None
        published.append((target, previous, work))
        staged.rename(target)

    def _publish_file(self, archive, member, target, published):
        target.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=".restore-", dir=target.parent))
        staged = work / "new"
        try:
            with archive.open(member) as source, staged.open("xb") as dest:
                shutil.copyfileobj(source, dest)
            self._publish_restore_path(staged, target, work, published)
        finally:
            if not published or published[-1][2] != work:
                shutil.rmtree(work, ignore_errors=True)

        previous = published[-1][1]
        if member == "config/mcp_server.json" and previous is not None:
            # Preserve the previous MCP configuration as part of the same rollback.
            backup = target.with_suffix(".json.bak")
            backup_work = Path(tempfile.mkdtemp(prefix=".restore-", dir=target.parent))
            try:
                staged_backup = backup_work / "new"
                shutil.copy2(previous, staged_backup)
                self._publish_restore_path(
                    staged_backup, backup, backup_work, published
                )
            finally:
                if published[-1][2] != backup_work:
                    shutil.rmtree(backup_work, ignore_errors=True)

    def _validate_version(self, manifest: dict) -> None:
        """验证版本兼容性 - 仅允许相同主版本导入

        注意：此方法仅在 import_all 中调用，用于双重校验。
        前端应先调用 pre_check 获取详细的版本信息并让用户确认。
        """
        backup_version = manifest.get("astrbot_version")
        if not backup_version:
            raise ValueError("备份文件缺少版本信息")

        # 使用新的版本兼容性检查
        version_check = self._check_version_compatibility(backup_version)

        if version_check["status"] == "major_diff":
            raise ValueError(version_check["message"])

        # minor_diff 和 match 都允许导入
        if version_check["status"] == "minor_diff":
            logger.warning(f"版本差异警告: {version_check['message']}")

    async def _clear_main_db(self, session) -> None:
        """清空主数据库所有表"""
        # Replace restores also invalidate device trust on the target instance.
        for table_name, model_class in (
            MAIN_DB_MODELS | EXCLUDED_MAIN_DB_MODELS
        ).items():
            try:
                await session.execute(delete(model_class))
                logger.debug(f"已清空表 {table_name}")
            except Exception as e:
                raise DatabaseClearError(f"清空表 {table_name} 失败: {e}") from e

    async def _import_main_database(
        self, data: dict[str, list[dict]], session
    ) -> dict[str, int]:
        """导入主数据库数据"""
        imported: dict[str, int] = {}

        for table_name, rows in data.items():
            model_class = MAIN_DB_MODELS.get(table_name)
            if not model_class:
                logger.warning(f"未知的表: {table_name}")
                continue
            normalized_rows = self._preprocess_main_table_rows(table_name, rows)

            count = 0
            for row in normalized_rows:
                try:
                    # 转换 datetime 字符串为 datetime 对象
                    row = self._convert_datetime_fields(row, model_class)
                    obj = model_class(**row)
                    session.add(obj)
                    count += 1
                except Exception as e:
                    raise ValueError(f"Could not import row into {table_name}") from e

            imported[table_name] = count
            logger.debug(f"导入表 {table_name}: {count} 条记录")

        return imported

    def _preprocess_main_table_rows(
        self, table_name: str, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if table_name == "platform_stats":
            normalized_rows = self._merge_platform_stats_rows(rows)
            duplicate_count = len(rows) - len(normalized_rows)
            if duplicate_count > 0:
                logger.warning(
                    "检测到 %s 重复键 %d 条，已在导入前聚合",
                    table_name,
                    duplicate_count,
                )
            return normalized_rows
        if table_name == "companion_vector_jobs":
            normalized_rows = []
            for row in rows:
                if not isinstance(row, dict):
                    normalized_rows.append(row)
                    continue
                values = row.get("values")
                if values is not None and not isinstance(values, str):
                    row = dict(row)
                    row["values"] = _decode_backup_bytes(values)
                normalized_rows.append(row)
            return normalized_rows
        return rows

    def _merge_platform_stats_rows(
        self, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Merge duplicate platform_stats rows by normalized timestamp/platform key.

        Note:
        - Invalid/empty timestamps are kept as distinct rows to avoid accidental merging.
        - Non-string platform_id/platform_type are kept as distinct rows.
        - Invalid count warnings are rate-limited per function invocation.
        """
        merged: dict[tuple[str, str, str], dict[str, Any]] = {}
        result: list[dict[str, Any]] = []
        warn_limiter = _InvalidCountWarnLimiter(PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT)

        for row in rows:
            normalized_row, normalized_timestamp, count = (
                self._normalize_platform_stats_entry(row, warn_limiter)
            )
            platform_id = normalized_row.get("platform_id")
            platform_type = normalized_row.get("platform_type")

            if (
                normalized_timestamp is None
                or not isinstance(platform_id, str)
                or not isinstance(platform_type, str)
            ):
                result.append(normalized_row)
                continue

            merge_key = (normalized_timestamp, platform_id, platform_type)
            existing = merged.get(merge_key)
            if existing is None:
                merged[merge_key] = normalized_row
                result.append(normalized_row)
            else:
                existing["count"] += count

        return result

    def _normalize_platform_stats_entry(
        self,
        row: dict[str, Any],
        warn_limiter: _InvalidCountWarnLimiter,
    ) -> tuple[dict[str, Any], str | None, int]:
        normalized_row = dict(row)
        raw_timestamp = normalized_row.get("timestamp")
        normalized_timestamp = self._normalize_platform_stats_timestamp(raw_timestamp)

        if normalized_timestamp is not None:
            normalized_row["timestamp"] = normalized_timestamp
        elif isinstance(raw_timestamp, str):
            normalized_row["timestamp"] = raw_timestamp.strip()
        elif raw_timestamp is None:
            normalized_row["timestamp"] = ""
        else:
            normalized_row["timestamp"] = str(raw_timestamp)

        raw_count = normalized_row.get("count", 0)
        try:
            count = int(raw_count)
        except (TypeError, ValueError):
            key_for_log = (
                normalized_row.get("timestamp"),
                repr(normalized_row.get("platform_id")),
                repr(normalized_row.get("platform_type")),
            )
            warn_limiter.warn_invalid_count(raw_count, key_for_log)
            count = 0

        normalized_row["count"] = count
        return normalized_row, normalized_timestamp, count

    def _normalize_platform_stats_timestamp(self, value: Any) -> str | None:
        if isinstance(value, datetime):
            dt = value
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt.isoformat()
        if isinstance(value, str):
            timestamp = value.strip()
            if not timestamp:
                return None
            if timestamp.endswith("Z"):
                timestamp = f"{timestamp[:-1]}+00:00"
            try:
                dt = datetime.fromisoformat(timestamp)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
                return dt.isoformat()
            except ValueError:
                return None
        return None

    @staticmethod
    def _read_backup_json(zf, name, checksums):
        content = zf.read(name)
        expected = checksums.get(name)
        if expected and expected != "sha256:" + hashlib.sha256(content).hexdigest():
            raise ValueError(f"备份校验失败 ({name})")
        return json.loads(content)

    async def _restore_knowledge_bases(self, zf, manifest, mode, *, rollback_kb=None):
        checksums = manifest.get("checksums", {})
        metadata = self._read_backup_json(zf, "databases/kb_metadata.json", checksums)
        if not isinstance(metadata.get("knowledge_bases"), list):
            raise ValueError("知识库元数据格式无效")
        ids = [row["kb_id"] for row in metadata["knowledge_bases"]]
        root = Path(self.kb_root_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)

        def directory(kb_id):
            if not isinstance(kb_id, str) or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,36}", kb_id
            ):
                raise ValueError("无效的知识库 ID")
            path = root / kb_id
            if (
                path.resolve().parent != root
                or path.resolve() != path
                or path.is_reserved()
            ):
                raise ValueError("无效的知识库目录")
            return path

        destinations = {key: directory(key) for key in ids}
        if len(set(destinations.values())) != len(ids):
            raise ValueError("知识库 ID 重复")
        kb_model = KB_METADATA_MODELS["knowledge_bases"]
        manager = self.kb_manager
        counts = {}
        # Both staging and rollback live on the destination volume for rename().
        work = Path(tempfile.mkdtemp(prefix=".restore-", dir=root))
        stage, previous = work / "new", work / "old"
        previous.mkdir()
        saved, installed = [], []
        stopped = False
        keep_rollback = False
        previous_rows = []
        try:
            await self._stage_kb_files(zf, metadata, stage, destinations, checksums)
            async with manager.kb_db.get_db() as session:
                async with session.begin():
                    old_ids = (
                        (await session.execute(select(kb_model.kb_id))).scalars().all()
                    )
                    old_dirs = {directory(key) for key in old_ids}
                    for path in destinations.values():
                        if path.exists() and (
                            mode != "replace" or path not in old_dirs
                        ):
                            raise ValueError("知识库目标目录已存在")
                    if rollback_kb is not None:
                        for model in KB_METADATA_MODELS.values():
                            rows = (await session.execute(select(model))).scalars()
                            previous_rows.append(
                                (model, [row.model_dump() for row in rows])
                            )
                    if mode == "replace":
                        for model in reversed(KB_METADATA_MODELS.values()):
                            await session.execute(delete(model))
                    for table, model in KB_METADATA_MODELS.items():
                        rows = metadata.get(table, [])
                        for row in rows:
                            if row["kb_id"] not in destinations:
                                raise ValueError("知识库记录引用了缺失的知识库")
                            session.add(
                                model(**self._convert_datetime_fields(row, model))
                            )
                        await session.flush()
                        counts[f"kb_{table}"] = len(rows)
                    stopped = True
                    for helper in list(manager.kb_insts.values()):
                        await helper.terminate()
                    manager.kb_insts.clear()
                    if mode == "replace":
                        for path in old_dirs:
                            if path.is_dir():
                                path.rename(previous / path.name)
                                saved.append(path)
                    for key, dest in destinations.items():
                        (stage / key).rename(dest)
                        installed.append(dest)
        except BaseException:
            # Keep recovery material if the OS refuses a rollback (e.g. a file lock).
            keep_rollback = True
            for path in reversed(installed):
                path.rename(stage / path.name)
            for path in reversed(saved):
                (previous / path.name).rename(path)
            keep_rollback = False
            if stopped:
                await manager.load_kbs()
            raise
        finally:
            if not keep_rollback and (
                rollback_kb is None or not installed and not saved
            ):
                shutil.rmtree(work, ignore_errors=True)

        if rollback_kb is not None:

            async def restore_previous():
                for helper in list(manager.kb_insts.values()):
                    await helper.terminate()
                manager.kb_insts.clear()
                async with manager.kb_db.get_db() as session, session.begin():
                    for model in reversed(KB_METADATA_MODELS.values()):
                        await session.execute(delete(model))
                    for model, rows in previous_rows:
                        session.add_all(model(**row) for row in rows)
                        await session.flush()
                    for path in reversed(installed):
                        path.rename(stage / path.name)
                    for path in reversed(saved):
                        (previous / path.name).rename(path)
                await manager.load_kbs()

            rollback_kb.append((restore_previous, work))
        await manager.load_kbs()
        return counts

    async def _stage_kb_files(self, zf, metadata, stage, destinations, checksums):
        names = set(zf.namelist())
        for kb in metadata["knowledge_bases"]:
            key = kb["kb_id"]
            dest = stage / key
            dest.mkdir(parents=True)
            doc_file = f"databases/kb_{key}/documents.json"
            index = f"databases/kb_{key}/index.faiss"
            documents = []
            if doc_file in names:
                documents = self._read_backup_json(zf, doc_file, checksums)["documents"]
                if documents and index not in names:
                    raise ValueError("知识库缺少向量索引")
                await self._restore_chunks(dest / "doc.db", documents)
            elif kb.get("chunk_count") or index in names:
                raise ValueError("知识库缺少文档块")
            if index in names:
                await run_zip_worker(
                    self._stage_kb_index,
                    zf,
                    index,
                    dest / "index.faiss",
                    checksums.get(index),
                    {row["id"] for row in documents},
                )
            prefix = f"files/kb_media/{key}/"
            for name in names:
                if not name.startswith(prefix) or name.endswith("/"):
                    continue
                rel = Path(name[len(prefix) :])
                if (
                    not rel.parts
                    or rel.parts[0] != "medias"
                    or not _validate_path_within(dest / rel, dest / "medias")
                ):
                    raise ValueError("知识库媒体路径无效")
                (dest / rel).parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src, (dest / rel).open("xb") as dst:
                    shutil.copyfileobj(src, dst)
        for row in metadata.get("kb_media", []):
            key = row["kb_id"]
            rel = (
                Path("medias")
                / key
                / row["doc_id"]
                / Path(row["file_path"].replace(chr(92), "/")).name
            )
            src = stage / key / rel
            if (
                key not in destinations
                or not _validate_path_within(src, stage / key / "medias")
                or not src.is_file()
            ):
                raise ValueError("知识库媒体文件缺失")
            row["file_path"] = str(destinations[key] / rel)

    @staticmethod
    def _stage_kb_index(archive, member, destination, checksum, document_ids):
        """Copy and validate a FAISS index before replacing a live database.

        Args:
            archive: Open backup archive.
            member: Index member in the archive.
            destination: Staging path on the destination filesystem.
            checksum: Optional checksum from the backup manifest.
            document_ids: Exact SQLite IDs from the staged document store.

        Raises:
            ValueError: The index is unreadable or references different documents.
        """
        import faiss

        from astrbot.core.db.vec_db.faiss_impl.embedding_storage import EmbeddingStorage

        with archive.open(member) as source, destination.open("xb") as target:
            shutil.copyfileobj(source, target)
        if checksum:
            with destination.open("rb") as stored:
                digest = hashlib.file_digest(stored, "sha256").hexdigest()
            if checksum != "sha256:" + digest:
                raise ValueError(f"备份校验失败 ({member})")
        try:
            index = EmbeddingStorage._read_index(str(destination))
            indexed_ids = faiss.vector_to_array(index.id_map)
        except (AttributeError, OSError, RuntimeError, TypeError) as exc:
            raise ValueError(f"知识库向量索引无法读取 ({member})") from exc
        if index.ntotal != len(document_ids) or set(indexed_ids) != document_ids:
            raise ValueError(f"知识库向量索引与文档 ID 不匹配 ({member})")

    async def _restore_chunks(self, path, rows):
        from astrbot.core.db.vec_db.faiss_impl.document_storage import (
            Document,
            DocumentStorage,
        )

        storage = DocumentStorage(str(path))
        try:
            await storage.initialize()
            # FAISS addresses SQLite integer IDs, including gaps left by deletions.
            async with storage.get_session() as session, session.begin():
                for row in rows:
                    fields = self._convert_datetime_fields(row, Document)
                    raw = fields.get("metadata")
                    metadata = json.loads(raw) if isinstance(raw, str) else raw
                    session.add(
                        Document(
                            id=fields["id"],
                            doc_id=fields["doc_id"],
                            text=fields["text"],
                            metadata_=json.dumps(metadata),
                            created_at=fields.get("created_at"),
                            updated_at=fields.get("updated_at"),
                        )
                    )
            await storage.ensure_fts_index()
        finally:
            await storage.close()

    async def _import_attachments(
        self,
        zf: zipfile.ZipFile,
        attachments: list[dict],
        *,
        published=None,
    ) -> int:
        """导入附件文件"""
        count = 0

        attachments_dir = Path(self.config_path).parent / "attachments"
        attachments_dir.mkdir(parents=True, exist_ok=True)

        attachment_prefix = "files/attachments/"
        for name in zf.namelist():
            if name.startswith(attachment_prefix) and name != attachment_prefix:
                try:
                    # 从附件记录中找到原始路径
                    attachment_id = os.path.splitext(os.path.basename(name))[0]
                    original_path = None
                    for att in attachments:
                        if att.get("attachment_id") == attachment_id:
                            original_path = att.get("path")
                            break

                    if original_path:
                        target_path = Path(original_path)
                    else:
                        target_path = attachments_dir / os.path.basename(name)

                    # Validate path is within attachments directory (CWE-22)
                    if not _validate_path_within(target_path, attachments_dir):
                        if published is not None:
                            raise ValueError("Invalid attachment destination")
                        logger.warning(f"附件路径越界，已跳过: {target_path}")
                        continue

                    if name.endswith("/"):
                        continue
                    if published is not None:
                        await run_zip_worker(
                            self._publish_file, zf, name, target_path, published
                        )
                    else:
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(name) as src, open(target_path, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                    count += 1
                except Exception as e:
                    if published is not None:
                        raise
                    logger.warning(f"导入附件 {name} 失败: {e}")

        return count

    async def _import_directories(
        self,
        zf: zipfile.ZipFile,
        manifest: dict,
        result: ImportResult,
        *,
        published=None,
    ) -> dict[str, int]:
        return await run_zip_worker(
            self._restore_directories, zf, manifest, result, published=published
        )

    def _restore_directories(self, zf, manifest, result, *, published):
        """导入插件和其他数据目录

        Args:
            zf: ZIP 文件对象
            manifest: 备份清单
            result: 导入结果对象

        Returns:
            dict: 每个目录导入的文件数量
        """
        dir_stats: dict[str, int] = {}

        # 检查备份版本是否支持目录备份（需要版本 >= 1.1）
        backup_version = manifest.get("version", "1.0")
        if VersionComparator.compare_version(backup_version, "1.1") < 0:
            logger.info("备份版本不支持目录备份，跳过目录导入")
            return dir_stats

        backup_directories = get_backup_directories()
        members = zf.infolist()
        directories = dict.fromkeys(manifest.get("directories", []))
        # Older archives can contain files for a removed directory without listing
        # it in the manifest. Acknowledge that skipped data without restoring it.
        archived_directories = {
            member.filename.removeprefix("directories/").partition("/")[0]
            for member in members
            if member.filename.startswith("directories/")
            and "/" in member.filename.removeprefix("directories/")
        }
        for directory in sorted(archived_directories - directories.keys()):
            if directory not in backup_directories:
                result.add_warning(f"未知的目录类型: {directory}")
        for dir_name in directories:
            if dir_name not in backup_directories:
                result.add_warning(f"未知的目录类型: {dir_name}")
                continue

            prefix = f"directories/{dir_name}/"
            entries = [
                member
                for member in members
                if member.filename.startswith(prefix) and member.filename != prefix
            ]
            declared = (
                manifest.get("statistics", {})
                .get("directories", {})
                .get(dir_name, {})
                .get("files")
            )
            if not entries and declared != 0:
                continue

            target = native_backup_path(backup_directories[dir_name])
            backup = target.with_name(target.name + ".bak")
            work = None
            previous_backup = None
            moved_target = False
            keep_recovery = False
            file_count = 0
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                work = Path(tempfile.mkdtemp(prefix=".restore-", dir=target.parent))
                staged = work / "new"
                staged.mkdir()
                for entry in entries:
                    relative = entry.filename[len(prefix) :]
                    path = staged / relative
                    if not _validate_path_within(path, staged):
                        raise ValueError(f"文件路径越界: {entry.filename}")
                    if entry.is_dir():
                        path.mkdir(parents=True, exist_ok=True)
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(entry) as src, path.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                    file_count += 1

                if published is not None:
                    try:
                        self._publish_restore_path(staged, target, work, published)
                    finally:
                        if published and published[-1][2] == work:
                            work = None
                    dir_stats[dir_name] = file_count
                    continue
                if target.exists():
                    if backup.exists():
                        previous_backup = backup.rename(work / "previous-backup")
                    target.rename(backup)
                    moved_target = True
                staged.rename(target)
            except Exception as exc:
                try:
                    if moved_target:
                        backup.rename(target)
                    if previous_backup is not None:
                        previous_backup.rename(backup)
                except OSError as rollback_error:
                    keep_recovery = True
                    result.add_error(
                        f"目录 {dir_name} 回滚失败，恢复文件位于 {work}: {rollback_error}"
                    )
                result.add_error(f"导入目录 {dir_name} 失败: {exc}")
                dir_stats[dir_name] = 0
                break
            else:
                dir_stats[dir_name] = file_count
                logger.debug(
                    "Restored directory %s with %d files", dir_name, file_count
                )
            finally:
                if work is not None and not keep_recovery:
                    shutil.rmtree(work, ignore_errors=True)

        return dir_stats

    def _convert_datetime_fields(self, row: dict, model_class: type) -> dict:
        """转换 datetime 字符串字段为 datetime 对象"""
        result = row.copy()

        # 获取模型的 datetime 字段
        from sqlalchemy import inspect as sa_inspect

        try:
            mapper = sa_inspect(model_class)
            for column in mapper.columns:
                if column.name in result and result[column.name] is not None:
                    # 检查是否是 datetime 类型的列
                    from sqlalchemy import DateTime

                    if isinstance(column.type, DateTime):
                        value = result[column.name]
                        if isinstance(value, str):
                            # 解析 ISO 格式的日期时间字符串
                            result[column.name] = datetime.fromisoformat(value)
        except Exception:
            pass

        return result
