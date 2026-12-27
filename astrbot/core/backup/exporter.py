"""AstrBot 数据导出器

负责将所有数据导出为 ZIP 备份文件。
导出格式为 JSON，这是数据库无关的方案，支持未来向 MySQL/PostgreSQL 迁移。
"""

import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import tempfile
import zipfile
import zlib
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import literal_column, select, text

from astrbot.core import logger
from astrbot.core.config.default import VERSION
from astrbot.core.db import BaseDatabase
from astrbot.core.utils.astrbot_path import (
    get_astrbot_backups_path,
    get_astrbot_data_path,
)

# 从共享常量模块导入
from .constants import (
    BACKUP_MANIFEST_VERSION,
    KB_METADATA_MODELS,
    MAIN_DB_MODELS,
    OPTIONAL_CONFIG_FILES,
    OPTIONAL_DATA_FILES,
    get_backup_directories,
)
from .importer import AstrBotImporter
from .owned_media import (
    OwnedMediaCollector,
    scan_legacy_owned_media,
    validate_owned_media,
)
from .paths import native_backup_path
from .zip_io import run_zip_worker

if TYPE_CHECKING:
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager

CMD_CONFIG_FILE_PATH = os.path.join(get_astrbot_data_path(), "cmd_config.json")
_BACKUP_BYTES_KEY = "__astrbot_bytes__"


def _backup_json_default(value: Any) -> str:
    """Keep historical string conversion, rejecting unregistered binary fields."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise ValueError("Unsupported binary field in main database backup")
    return str(value)


def _backup_row(table: str, row: dict) -> dict:
    """Wrap bytes only where the importer can recover the original column.

    Args:
        table: Main database table being exported.
        row: Unmodified Python values for this row.

    Returns:
        The original row or a shallow copy containing the binary envelope.
    """
    if table != "companion_vector_jobs":
        return row
    value = row.get("values")
    if isinstance(value, (bytes, bytearray, memoryview)):
        encoded = base64.b64encode(bytes(value)).decode("ascii")
        return {**row, "values": {_BACKUP_BYTES_KEY: encoded}}
    if value is not None and not isinstance(value, str):
        raise ValueError("Invalid vector field in main database backup")
    return row


class AstrBotExporter:
    """AstrBot 数据导出器

    导出内容：
    - 主数据库所有表（data/data_v4.db）
    - 知识库元数据（data/knowledge_base/kb.db）
    - 每个知识库的向量文档数据
    - 配置文件（data/cmd_config.json）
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
    ) -> None:
        self.main_db = main_db
        self.kb_manager = kb_manager
        self.config_path = config_path
        self._checksums: dict[str, str] = {}

    async def export_all(
        self,
        output_dir: str | None = None,
        progress_callback: Any | None = None,
    ) -> str:
        """导出所有数据到 ZIP 文件

        Args:
            output_dir: 输出目录
            progress_callback: 进度回调函数，接收参数 (stage, current, total, message)

        Returns:
            str: 生成的 ZIP 文件路径
        """
        if output_dir is None:
            output_dir = get_astrbot_backups_path()

        # 确保输出目录存在
        Path(output_dir).mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        zip_filename = f"astrbot_backup_{timestamp}_{uuid4().hex}.zip"
        zip_path = os.path.join(output_dir, zip_filename)

        logger.info(f"开始导出备份到 {zip_path}")

        self._checksums.clear()
        partial_path = zip_path + ".partial"
        kb_index_ids = {}
        try:
            with zipfile.ZipFile(partial_path, "x", zipfile.ZIP_DEFLATED) as zf:
                # 1. 导出主数据库
                if progress_callback:
                    await progress_callback("main_db", 0, 100, "正在导出主数据库...")
                if (
                    type(self)._export_main_database
                    is AstrBotExporter._export_main_database
                    and "_export_main_database" not in self.__dict__
                ):
                    main_db_counts, attachments, media_source = (
                        await self._stream_main_database(zf)
                    )
                    manifest_main_data = {"attachments": attachments}
                else:
                    main_data = await self._export_main_database()
                    await run_zip_worker(self._write_main_database, zf, main_data)
                    main_db_counts = None
                    attachments = main_data.get("attachments", [])
                    media_source = manifest_main_data = main_data
                if progress_callback:
                    await progress_callback("main_db", 100, 100, "主数据库导出完成")

                # 2. 导出知识库数据
                kb_meta_data: dict[str, Any] = {
                    "knowledge_bases": [],
                    "kb_documents": [],
                    "kb_media": [],
                }
                if self.kb_manager:
                    if progress_callback:
                        await progress_callback(
                            "kb_metadata", 0, 100, "正在导出知识库元数据..."
                        )
                    kb_meta_data = await self._export_kb_metadata()
                    kb_meta_json = json.dumps(
                        kb_meta_data, ensure_ascii=False, indent=2, default=str
                    )
                    zf.writestr("databases/kb_metadata.json", kb_meta_json)
                    self._add_checksum("databases/kb_metadata.json", kb_meta_json)
                    if progress_callback:
                        await progress_callback(
                            "kb_metadata", 100, 100, "知识库元数据导出完成"
                        )

                    # 导出每个知识库的文档数据
                    kb_insts = self.kb_manager.kb_insts
                    if {row["kb_id"] for row in kb_meta_data["knowledge_bases"]} != set(
                        kb_insts
                    ):
                        raise RuntimeError("部分知识库尚未加载，无法完整备份")
                    total_kbs = len(kb_insts)
                    for idx, (kb_id, kb_helper) in enumerate(kb_insts.items()):
                        if progress_callback:
                            await progress_callback(
                                "kb_documents",
                                idx,
                                total_kbs,
                                f"正在导出知识库 {kb_helper.kb.kb_name} 的文档数据...",
                            )
                        doc_data = await self._export_kb_documents(kb_helper)
                        if (
                            doc_data["documents"]
                            and not (kb_helper.kb_dir / "index.faiss").is_file()
                        ):
                            raise ValueError("知识库缺少向量索引")
                        doc_json = json.dumps(
                            doc_data, ensure_ascii=False, indent=2, default=str
                        )
                        doc_path = f"databases/kb_{kb_id}/documents.json"
                        zf.writestr(doc_path, doc_json)
                        self._add_checksum(doc_path, doc_json)

                        # 导出 FAISS 索引文件
                        await self._export_faiss_index(zf, kb_helper, kb_id)
                        index_member = f"databases/kb_{kb_id}/index.faiss"
                        if index_member in zf.namelist():
                            kb_index_ids[index_member] = {
                                row["id"] for row in doc_data["documents"]
                            }

                        # 导出知识库多媒体文件
                        await self._export_kb_media_files(zf, kb_helper, kb_id)

                    if progress_callback:
                        await progress_callback(
                            "kb_documents", total_kbs, total_kbs, "知识库文档导出完成"
                        )

                # 3. 导出配置文件
                if progress_callback:
                    await progress_callback("config", 0, 100, "正在导出配置文件...")
                if os.path.exists(self.config_path):
                    with open(self.config_path, encoding="utf-8") as f:
                        config_content = f.read()
                    zf.writestr("config/cmd_config.json", config_content)
                    self._add_checksum("config/cmd_config.json", config_content)
                data_dir = Path(get_astrbot_data_path())
                for name in OPTIONAL_CONFIG_FILES:
                    config_path = data_dir / name
                    if config_path.is_file():
                        content = config_path.read_bytes()
                        member = f"config/{name}"
                        zf.writestr(member, content)
                        self._add_checksum(member, content)
                for rel_name, (member, _label) in OPTIONAL_DATA_FILES.items():
                    data_file_path = data_dir / rel_name
                    if data_file_path.is_file():
                        content = data_file_path.read_bytes()
                        zf.writestr(member, content)
                        self._add_checksum(member, content)
                if progress_callback:
                    await progress_callback("config", 100, 100, "配置文件导出完成")

                # 4. 导出附件文件
                if progress_callback:
                    await progress_callback("attachments", 0, 100, "正在导出附件...")
                await self._export_attachments(zf, attachments)
                if progress_callback:
                    await progress_callback("attachments", 100, 100, "附件导出完成")

                # 5. 导出插件和其他目录
                if progress_callback:
                    await progress_callback(
                        "directories", 0, 100, "正在导出插件和数据目录..."
                    )
                dir_stats = await run_zip_worker(self._export_directories, zf)
                if progress_callback:
                    await progress_callback("directories", 100, 100, "目录导出完成")

                # 6. 生成 manifest
                if progress_callback:
                    await progress_callback("manifest", 0, 100, "正在生成清单...")
                _, missing_legacy_media = await run_zip_worker(
                    scan_legacy_owned_media,
                    media_source,
                    data_dir / "companion" / "media",
                )
                if missing_legacy_media:
                    logger.warning(
                        "备份中有 %d 个导出前已缺失的历史媒体原件，已写入清单摘要: %s",
                        len(missing_legacy_media),
                        ", ".join(missing_legacy_media[:5]),
                    )
                manifest = self._generate_manifest(
                    manifest_main_data,
                    kb_meta_data,
                    dir_stats,
                    missing_legacy_media=missing_legacy_media,
                    main_db_counts=main_db_counts,
                )
                manifest_json = json.dumps(manifest, ensure_ascii=False, indent=2)
                zf.writestr("manifest.json", manifest_json)

            with zipfile.ZipFile(partial_path) as archived:
                for member, ids in kb_index_ids.items():
                    with tempfile.TemporaryDirectory(dir=output_dir) as staging:
                        await run_zip_worker(
                            AstrBotImporter._stage_kb_index,
                            archived,
                            member,
                            Path(staging) / "index.faiss",
                            None,
                            ids,
                        )
                await run_zip_worker(
                    validate_owned_media,
                    archived,
                    media_source,
                    includes_media="companion_media" in dir_stats,
                    legacy_media_root=data_dir / "companion" / "media",
                    missing_legacy_media=missing_legacy_media,
                )
            if progress_callback:
                await progress_callback("manifest", 100, 100, "清单生成完成")
            os.replace(partial_path, zip_path)
            logger.info(f"备份导出完成: {zip_path}")
            return zip_path

        except (Exception, asyncio.CancelledError) as e:
            logger.error(f"备份导出失败: {e}")
            # 清理失败的文件
            Path(partial_path).unlink(missing_ok=True)
            raise

    def _write_main_database(
        self, archive: zipfile.ZipFile, data: dict[str, list[dict]]
    ) -> None:
        """Write compatible JSON and its checksum without a second full database copy.

        Args:
            archive: Open backup ZIP owned by this export.
            data: Database tables and their exported rows.
        """
        name = "databases/main_db.json"
        checksum = hashlib.sha256()
        encode = json.JSONEncoder(
            ensure_ascii=False, separators=(",", ":"), default=_backup_json_default
        ).encode
        with archive.open(name, "w", force_zip64=True) as member:

            def write(piece: str) -> None:
                encoded = piece.encode("utf-8")
                member.write(encoded)
                checksum.update(encoded)

            write("{")
            for index, (table, rows) in enumerate(data.items()):
                if index:
                    write(",")
                write(encode(table) + ":[")
                for position, row in enumerate(rows):
                    if position:
                        write(",")
                    write(encode(_backup_row(table, row)))
                write("]")
            write("}")
        self._checksums[name] = "sha256:" + checksum.hexdigest()

    async def _stream_main_database(
        self, archive: zipfile.ZipFile
    ) -> tuple[dict[str, int], list[dict], OwnedMediaCollector]:
        """Stream main database tables into the archive without full materialization.

        Args:
            archive: Open backup ZIP owned by this export.

        Returns:
            Per-table row counts, attachment rows, and collected media references.

        Raises:
            RuntimeError: Exporting any database table fails.
        """
        name = "databases/main_db.json"
        checksum = hashlib.sha256()
        encode = json.JSONEncoder(
            ensure_ascii=False, separators=(",", ":"), default=_backup_json_default
        ).encode
        table_counts: dict[str, int] = {}
        attachments: list[dict] = []
        collector = OwnedMediaCollector()
        flush_threshold = 512 * 1024
        buffer = bytearray()

        def write_chunk(member_file, chunk: bytes) -> None:
            member_file.write(chunk)
            checksum.update(chunk)

        member = await run_zip_worker(archive.open, name, "w", force_zip64=True)
        member_closed = False
        try:
            buffer.extend(b"{")
            async with self.main_db.get_db() as session:
                await session.execute(text("BEGIN"))
                for index, (table_name, model_class) in enumerate(
                    MAIN_DB_MODELS.items()
                ):
                    if index:
                        buffer.extend(b",")
                    buffer.extend((encode(table_name) + ":[").encode("utf-8"))
                    count = 0
                    try:
                        statement = select(model_class)
                        if table_name in {"source_heads", "source_revisions"}:
                            # The native history and quoted-reply readers use insertion order.
                            statement = statement.order_by(
                                literal_column(f"{table_name}.rowid")
                            )
                        records = await session.stream_scalars(
                            statement,
                            execution_options={
                                "yield_per": (
                                    8
                                    if table_name
                                    in {
                                        "source_revisions",
                                        "companion_revisions",
                                        "conversations",
                                    }
                                    else 128
                                )
                            },
                        )
                        try:
                            async for record in records:
                                row = self._model_to_dict(record)
                                if count:
                                    buffer.extend(b",")
                                payload = _backup_row(table_name, row)
                                buffer.extend(encode(payload).encode("utf-8"))
                                count += 1
                                if table_name == "attachments":
                                    attachments.append(row)
                                else:
                                    collector.observe(table_name, row)
                                if len(buffer) >= flush_threshold:
                                    chunk = bytes(buffer)
                                    buffer.clear()
                                    await run_zip_worker(write_chunk, member, chunk)
                        finally:
                            await records.close()
                    except Exception as e:
                        raise RuntimeError(
                            f"Could not export table {table_name}"
                        ) from e
                    if table_name == "source_revisions":
                        collector.release_source_heads()
                    buffer.extend(b"]")
                    table_counts[table_name] = count
                    logger.debug(f"导出表 {table_name}: {count} 条记录")
            buffer.extend(b"}")
            if buffer:
                chunk = bytes(buffer)
                buffer.clear()
                await run_zip_worker(write_chunk, member, chunk)
            await run_zip_worker(member.close)
            member_closed = True
        finally:
            if not member_closed:
                member.close()
        self._checksums[name] = "sha256:" + checksum.hexdigest()
        return table_counts, attachments, collector

    async def _export_main_database(self) -> dict[str, list[dict]]:
        """导出主数据库所有表"""
        export_data: dict[str, list[dict]] = {}

        async with self.main_db.get_db() as session:
            await session.execute(text("BEGIN"))
            for table_name, model_class in MAIN_DB_MODELS.items():
                try:
                    statement = select(model_class)
                    if table_name in {"source_heads", "source_revisions"}:
                        # The native history and quoted-reply readers use insertion order.
                        statement = statement.order_by(
                            literal_column(f"{table_name}.rowid")
                        )
                    # Keep one read snapshot while giving other tasks time to run
                    # between batches of large attachment and history rows.
                    records = await session.stream_scalars(
                        statement, execution_options={"yield_per": 128}
                    )
                    try:
                        export_data[table_name] = [
                            self._model_to_dict(record) async for record in records
                        ]
                    finally:
                        await records.close()
                    logger.debug(
                        f"导出表 {table_name}: {len(export_data[table_name])} 条记录"
                    )
                except Exception as e:
                    raise RuntimeError(f"Could not export table {table_name}") from e

        return export_data

    async def _export_kb_metadata(self) -> dict[str, list[dict]]:
        """导出知识库元数据库"""
        if not self.kb_manager:
            return {"knowledge_bases": [], "kb_documents": [], "kb_media": []}

        export_data: dict[str, list[dict]] = {}

        async with self.kb_manager.kb_db.get_db() as session:
            await session.execute(text("BEGIN"))
            for table_name, model_class in KB_METADATA_MODELS.items():
                try:
                    result = await session.execute(select(model_class))
                    records = result.scalars().all()
                    export_data[table_name] = [
                        self._model_to_dict(record) for record in records
                    ]
                    logger.debug(
                        f"导出知识库表 {table_name}: {len(export_data[table_name])} 条记录"
                    )
                except Exception as e:
                    raise RuntimeError(f"Could not export table {table_name}") from e

        return export_data

    async def _export_kb_documents(self, kb_helper: Any) -> dict[str, Any]:
        """导出知识库的文档块数据"""
        try:
            from astrbot.core.db.vec_db.faiss_impl.vec_db import FaissVecDB

            vec_db: FaissVecDB = kb_helper.vec_db
            if not vec_db or not vec_db.document_storage:
                if kb_helper.kb.chunk_count or (kb_helper.kb_dir / "doc.db").exists():
                    raise RuntimeError("知识库文档存储未就绪")
                return {"documents": []}

            # 获取所有文档
            docs = await vec_db.document_storage.get_documents(
                metadata_filters={},
                offset=0,
                limit=None,  # 获取全部
            )

            return {"documents": docs}
        except Exception as e:
            raise RuntimeError("导出知识库文档失败") from e

    async def _export_faiss_index(
        self,
        zf: zipfile.ZipFile,
        kb_helper: Any,
        kb_id: str,
    ) -> None:
        """导出 FAISS 索引文件"""
        try:
            index_path = kb_helper.kb_dir / "index.faiss"
            if index_path.exists():
                archive_path = f"databases/kb_{kb_id}/index.faiss"
                zf.write(str(index_path), archive_path)
                logger.debug(f"导出 FAISS 索引: {archive_path}")
        except Exception as e:
            raise RuntimeError("导出 FAISS 索引失败") from e

    async def _export_kb_media_files(
        self, zf: zipfile.ZipFile, kb_helper: Any, kb_id: str
    ) -> None:
        """导出知识库的多媒体文件"""
        try:
            media_dir = kb_helper.kb_medias_dir
            if not media_dir.exists():
                return

            for root, _, files in os.walk(media_dir):
                for file in files:
                    file_path = Path(root) / file
                    # 计算相对路径
                    rel_path = file_path.relative_to(kb_helper.kb_dir)
                    archive_path = f"files/kb_media/{kb_id}/{rel_path}"
                    zf.write(str(file_path), archive_path)
        except Exception as e:
            raise RuntimeError("导出知识库媒体文件失败") from e

    @staticmethod
    def _original_media_compression(path: Path, size: int) -> int | None:
        """Skip recompression when samples from a large original barely shrink."""
        if size < 256 * 1024:
            return None
        span = 16 * 1024
        samples = []
        with path.open("rb") as stream:
            for offset in (0, (size - span) // 2, size - span):
                stream.seek(offset)
                samples.append(stream.read(span))
        sample = b"".join(samples)
        if len(zlib.compress(sample, level=1)) * 100 >= len(sample) * 99:
            return zipfile.ZIP_STORED
        return None

    def _export_directories(self, zf: zipfile.ZipFile) -> dict[str, dict[str, int]]:
        """导出插件和其他数据目录

        Returns:
            dict: 每个目录的统计信息 {dir_name: {"files": count, "size": bytes}}
        """
        stats: dict[str, dict[str, int]] = {}
        backup_directories = get_backup_directories()

        for dir_name, dir_path in backup_directories.items():
            full_path = native_backup_path(dir_path)
            if not full_path.exists():
                logger.debug(f"目录不存在，跳过: {full_path}")
                continue

            file_count = 0
            total_size = 0

            try:
                for root, dirs, files in os.walk(full_path):
                    # 跳过 __pycache__ 目录
                    dirs[:] = [
                        d
                        for d in dirs
                        if d != "__pycache__"
                        and not os.path.islink(os.path.join(root, d))
                        and not getattr(os.path, "isjunction", lambda _: False)(
                            os.path.join(root, d)
                        )
                    ]

                    for file in files:
                        # 跳过 .pyc 文件
                        if file.endswith(".pyc"):
                            continue
                        if dir_name == "companion_soul" and file.endswith(
                            (".db-wal", ".db-shm", ".db-journal")
                        ):
                            continue

                        file_path = Path(root) / file
                        if file_path.is_symlink():
                            continue
                        try:
                            # 计算相对路径
                            rel_path = file_path.relative_to(full_path)
                            archive_path = (
                                f"directories/{dir_name}/{rel_path.as_posix()}"
                            )
                            if (
                                dir_name == "companion_soul"
                                and file_path.suffix == ".db"
                            ):
                                with tempfile.TemporaryDirectory(
                                    prefix="astrbot-sqlite-snap-"
                                ) as snap_dir:
                                    snap_path = Path(snap_dir) / file_path.name
                                    raw_resolved = str(file_path.resolve())
                                    if raw_resolved.startswith("\\\\?\\UNC\\"):
                                        plain_src = Path(
                                            "\\\\" + raw_resolved[8:]
                                        )
                                    else:
                                        plain_src = Path(
                                            raw_resolved.removeprefix("\\\\?\\")
                                        )
                                    src_uri = f"{plain_src.as_uri()}?mode=ro"
                                    with (
                                        closing(
                                            sqlite3.connect(src_uri, uri=True)
                                        ) as src_conn,
                                        closing(
                                            sqlite3.connect(str(snap_path))
                                        ) as dst_conn,
                                    ):
                                        src_conn.backup(dst_conn)
                                    size = snap_path.stat().st_size
                                    zf.write(str(snap_path), archive_path)
                            else:
                                size = file_path.stat().st_size
                                compression = (
                                    self._original_media_compression(file_path, size)
                                    if dir_name == "companion_media"
                                    and len(rel_path.parts) == 1
                                    and file_path.suffix == ".media"
                                    else None
                                )
                                zf.write(
                                    str(file_path),
                                    archive_path,
                                    compress_type=compression,
                                )
                            file_count += 1
                            total_size += size
                        except Exception as e:
                            raise OSError(f"Could not archive {file_path}") from e

                stats[dir_name] = {"files": file_count, "size": total_size}
                logger.debug(
                    f"导出目录 {dir_name}: {file_count} 个文件, {total_size} 字节"
                )
            except Exception as e:
                raise OSError(f"Could not archive directory {dir_name}") from e

        return stats

    async def _export_attachments(
        self, zf: zipfile.ZipFile, attachments: list[dict]
    ) -> None:
        """导出附件文件"""

        def write_attachments():
            for attachment in attachments:
                attachment_id = attachment.get("attachment_id")
                file_path = attachment.get("path")
                if not attachment_id or not file_path or not Path(file_path).is_file():
                    raise ValueError(
                        f"Backup attachment file is missing ({attachment_id})"
                    )
                extension = Path(file_path).suffix
                zf.write(file_path, f"files/attachments/{attachment_id}{extension}")

        await run_zip_worker(write_attachments)

    def _model_to_dict(self, record: Any) -> dict:
        """将 SQLModel 实例转换为字典

        这是数据库无关的序列化方式，支持未来迁移到其他数据库。
        """
        # 使用 SQLModel 内置的 model_dump 方法（如果可用）
        if hasattr(record, "model_dump"):
            data = record.model_dump(mode="python")
            # 处理 datetime 类型
            for key, value in data.items():
                if isinstance(value, datetime):
                    data[key] = value.isoformat()
            return data

        # 回退到手动提取
        data = {}
        # 使用 inspect 获取表信息
        from sqlalchemy import inspect as sa_inspect

        mapper = sa_inspect(record.__class__)
        for column in mapper.columns:
            value = getattr(record, column.name)
            # 处理 datetime 类型 - 统一转为 ISO 格式字符串
            if isinstance(value, datetime):
                value = value.isoformat()
            data[column.name] = value
        return data

    def _add_checksum(self, path: str, content: str | bytes) -> None:
        """计算并添加文件校验和"""
        if isinstance(content, str):
            content = content.encode("utf-8")
        checksum = hashlib.sha256(content).hexdigest()
        self._checksums[path] = f"sha256:{checksum}"

    def _generate_manifest(
        self,
        main_data: dict[str, list[dict]],
        kb_meta_data: dict[str, list[dict]],
        dir_stats: dict[str, dict[str, int]] | None = None,
        missing_legacy_media: list[str] | None = None,
        *,
        main_db_counts: dict[str, int] | None = None,
    ) -> dict:
        """生成备份清单"""
        if dir_stats is None:
            dir_stats = {}
        # 收集知识库 ID
        kb_document_tables = {}
        if self.kb_manager:
            for kb_id in self.kb_manager.kb_insts.keys():
                kb_document_tables[kb_id] = "documents"

        # 收集附件文件列表
        attachment_files = []
        for attachment in main_data.get("attachments", []):
            attachment_id = attachment.get("attachment_id", "")
            path = attachment.get("path", "")
            if attachment_id and path:
                ext = os.path.splitext(path)[1]
                attachment_files.append(f"{attachment_id}{ext}")

        # 收集知识库媒体文件
        kb_media_files: dict[str, list[str]] = {}
        if self.kb_manager:
            for kb_id, kb_helper in self.kb_manager.kb_insts.items():
                media_files: list[str] = []
                media_dir = kb_helper.kb_medias_dir
                if media_dir.exists():
                    for root, _, files in os.walk(media_dir):
                        for file in files:
                            media_files.append(file)
                if media_files:
                    kb_media_files[kb_id] = media_files

        main_db_tables = (
            list(main_db_counts.keys())
            if main_db_counts is not None
            else list(main_data.keys())
        )
        main_db_stats = (
            dict(main_db_counts)
            if main_db_counts is not None
            else {table: len(records) for table, records in main_data.items()}
        )
        manifest = {
            "version": BACKUP_MANIFEST_VERSION,
            "astrbot_version": VERSION,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "origin": "exported",  # 标记备份来源：exported=本实例导出, uploaded=用户上传
            "schema_version": {
                "main_db": "v4",
                "kb_db": "v1",
            },
            "tables": {
                "main_db": main_db_tables,
                "kb_metadata": list(kb_meta_data.keys()),
                "kb_documents": kb_document_tables,
            },
            "files": {
                "attachments": attachment_files,
                "kb_media": kb_media_files,
            },
            "directories": list(dir_stats.keys()),
            "checksums": self._checksums,
            "statistics": {
                "main_db": main_db_stats,
                "kb_metadata": {
                    table: len(records) for table, records in kb_meta_data.items()
                },
                "directories": dir_stats,
            },
        }
        if missing_legacy_media:
            manifest["missing_legacy_media"] = missing_legacy_media

        return manifest
