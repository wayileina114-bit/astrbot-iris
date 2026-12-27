"""R2 backup and maintenance guards using synthetic data only."""

from __future__ import annotations

import base64
import json
import sqlite3
import struct
import time
import zipfile
from pathlib import Path

import pytest
from sqlmodel import select

from astrbot.core.backup.exporter import AstrBotExporter
from astrbot.core.backup.importer import AstrBotImporter
from astrbot.core.companion.vector_codec import (
    compact_embedding_receipt,
    exact_f32_blob,
)
from astrbot.core.db.po import CompanionVectorJob
from astrbot.core.db.sqlite import SQLiteDatabase
from scripts import compact_db_media_and_revisions as compact


@pytest.mark.asyncio
async def test_binary_vector_backup_roundtrip_preserves_legacy_rows(
    tmp_path: Path, monkeypatch
):
    """Verify ZIP export and import preserve binary and legacy vector values."""
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    source = SQLiteDatabase(str(tmp_path / "source.db"))
    target = SQLiteDatabase(str(tmp_path / "target.db"))
    binary = exact_f32_blob([0.25, -0.5, 1.0])
    assert binary is not None
    legacy = json.dumps([0.25, -0.5, 1.0], separators=(",", ":"))
    try:
        async with source.get_db() as session:
            async with session.begin():
                session.add_all(
                    [
                        CompanionVectorJob(
                            domain="synthetic-owner",
                            identity="binary",
                            memory_id="memory-binary",
                            memory_revision=1,
                            provider_id="provider",
                            configuration_hash="config",
                            text_hash="text-binary",
                            state="complete",
                            values=binary,
                            created_at=1.0,
                            updated_at=1.0,
                        ),
                        CompanionVectorJob(
                            domain="synthetic-owner",
                            identity="legacy",
                            memory_id="memory-legacy",
                            memory_revision=1,
                            provider_id="provider",
                            configuration_hash="config",
                            text_hash="text-legacy",
                            state="complete",
                            values=legacy,
                            created_at=1.0,
                            updated_at=1.0,
                        ),
                    ]
                )

        exporter = AstrBotExporter(
            main_db=source, config_path=str(tmp_path / "missing-config.json")
        )
        zip_path = await exporter.export_all(output_dir=str(tmp_path / "backups"))
        with zipfile.ZipFile(zip_path) as archive:
            main_data = json.loads(archive.read("databases/main_db.json"))
        rows = {row["identity"]: row for row in main_data["companion_vector_jobs"]}
        assert rows["binary"]["values"] == {
            "__astrbot_bytes__": base64.b64encode(binary).decode("ascii")
        }
        assert rows["legacy"]["values"] == legacy

        result = await AstrBotImporter(main_db=target).import_all(zip_path)
        assert result.success, result.errors
        async with target.get_db() as session:
            restored = {
                row.identity: row
                for row in (
                    await session.execute(
                        select(CompanionVectorJob).order_by(CompanionVectorJob.identity)
                    )
                ).scalars()
            }
        assert restored["binary"].values == binary
        assert restored["legacy"].values == legacy
    finally:
        await source.engine.dispose()
        await target.engine.dispose()


def test_binary_backup_envelope_rejects_bad_base64():
    """Malformed binary envelopes fail before a row can be imported."""
    importer = AstrBotImporter.__new__(AstrBotImporter)
    with pytest.raises(ValueError, match="base64"):
        importer._preprocess_main_table_rows(
            "companion_vector_jobs",
            [{"values": {"__astrbot_bytes__": "not base64!"}}],
        )


def test_materialized_main_db_writer_uses_binary_envelope(tmp_path: Path):
    """The non-streaming exporter path uses the same reversible envelope."""
    archive_path = tmp_path / "materialized.zip"
    exporter = AstrBotExporter.__new__(AstrBotExporter)
    exporter._checksums = {}
    with zipfile.ZipFile(archive_path, "w") as archive:
        exporter._write_main_database(
            archive,
            {"companion_vector_jobs": [{"values": b"synthetic-binary"}]},
        )
    with zipfile.ZipFile(archive_path) as archive:
        payload = json.loads(archive.read("databases/main_db.json"))
    assert payload["companion_vector_jobs"][0]["values"] == {
        "__astrbot_bytes__": base64.b64encode(b"synthetic-binary").decode("ascii")
    }


def _create_stage_b_db(db_path: Path, compact_receipt: str) -> None:
    now = time.time()
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE external_action_jobs (
            job_id TEXT PRIMARY KEY, account TEXT, namespace TEXT, domain TEXT,
            fingerprint TEXT, source_refs TEXT, request TEXT, claim_token TEXT,
            state TEXT, receipt TEXT, created_at REAL, updated_at REAL,
            parent_job_id TEXT
        )
        """
    )
    legacy_values = [0.25, -0.5] * 32
    legacy_receipt = json.dumps(
        {"state": "acknowledged", "values": legacy_values},
        separators=(",", ":"),
    )
    rows = [
        ("legacy", "numeric_embedding", legacy_receipt),
        ("compact", "numeric_embedding", compact_receipt),
        (
            "malformed",
            "numeric_embedding",
            json.dumps(
                {"state": "acknowledged", "values_f32": "not-base64"},
                separators=(",", ":"),
            ),
        ),
        ("other-namespace", "meme_index_embedding", legacy_receipt),
        ("unknown", "numeric_embedding", '{"state":"unknown"}'),
        ("requested", "numeric_embedding", '{"state":"requested"}'),
    ]
    conn.executemany(
        """
        INSERT INTO external_action_jobs
        VALUES (?, 'synthetic-owner', ?, 'synthetic-domain', ?, '[]', '{}', '',
                ?, ?, ?, ?, NULL)
        """,
        [
            (
                job_id,
                namespace,
                f"fingerprint-{job_id}",
                (
                    "unknown"
                    if job_id == "unknown"
                    else "requested"
                    if job_id == "requested"
                    else "acknowledged"
                ),
                receipt,
                now - 48 * 3600,
                now - 48 * 3600,
            )
            for job_id, namespace, receipt in rows
        ],
    )
    conn.commit()
    conn.close()


def test_stage_b_accepts_compact_receipts_and_preserves_invalid_rows(
    tmp_path: Path, capsys
):
    """Dry-run is byte-stable and apply prunes legacy and compact receipts."""
    values = [
        struct.unpack("<f", struct.pack("<f", ((index % 97) - 48) / 17.0))[0]
        for index in range(64)
    ]
    receipt = compact_embedding_receipt({"state": "acknowledged", "values": values})
    assert "values_f32" in receipt
    db_path = tmp_path / "stage-b.db"
    _create_stage_b_db(db_path, json.dumps(receipt, separators=(",", ":")))
    before = db_path.read_bytes()

    assert (
        compact.main(
            [
                "--db",
                str(db_path),
                "--stages",
                "B",
                "--numeric-keep-hours",
                "1",
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    dry_report = json.loads(capsys.readouterr().out)["stage_b"]
    assert dry_report["candidates"] == 2
    assert dry_report["skipped_invalid_json"] == 1
    assert "0.25" not in json.dumps(dry_report)
    assert db_path.read_bytes() == before

    assert (
        compact.main(
            [
                "--db",
                str(db_path),
                "--stages",
                "B",
                "--numeric-keep-hours",
                "1",
                "--apply",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    conn = sqlite3.connect(str(db_path))
    try:
        pruned = {
            row[0]: json.loads(row[1])
            for row in conn.execute("SELECT job_id, receipt FROM external_action_jobs")
        }
    finally:
        conn.close()
    assert pruned["legacy"]["dim"] == 64
    assert pruned["compact"]["dim"] == 64
    assert pruned["legacy"]["pruned"] is True
    assert pruned["compact"]["pruned"] is True
    assert "values" not in pruned["legacy"]
    assert "values_f32" not in pruned["compact"]
    assert "values_f32" in pruned["malformed"]
    assert "values" in pruned["other-namespace"]
    assert pruned["unknown"]["state"] == "unknown"
    assert pruned["requested"]["state"] == "requested"


def test_stage_c_reclaims_utf8_bytes_not_characters(tmp_path: Path, capsys):
    """Stage C byte accounting remains exact for multibyte text payloads."""
    now = time.time()
    db_path = tmp_path / "stage-c.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE companion_heads (
            domain TEXT, kind TEXT, entry_id TEXT, revision INT, allowed INT,
            PRIMARY KEY (domain, kind, entry_id)
        );
        CREATE TABLE companion_vector_jobs (
            domain TEXT, identity TEXT, memory_id TEXT, memory_revision INT,
            provider_id TEXT, configuration_hash TEXT, text_hash TEXT,
            state TEXT, "values" TEXT, created_at REAL, updated_at REAL,
            PRIMARY KEY (domain, identity)
        );
        """
    )
    conn.execute("INSERT INTO companion_heads VALUES ('d','memory','m',1,1)")
    conn.execute(
        "INSERT INTO companion_vector_jobs VALUES ('d','keep','m',1,'p','cfg-new','t','complete','[]',?,?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO companion_vector_jobs VALUES ('d','old','m',1,'p','cfg-old','t','complete','é',?,?)",
        (now - 100, now - 100),
    )
    conn.commit()
    conn.close()

    assert (
        compact.main(
            [
                "--db",
                str(db_path),
                "--stages",
                "C",
                "--active-vector-config",
                "cfg-new",
                "--stale-provider-grace-days",
                "0",
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)["stage_c"]
    assert report["candidates_old_provider"] == 1
    assert report["reclaimable_bytes"] == len("é".encode())


def test_compaction_backup_is_exact_rollback_point(tmp_path: Path, capsys):
    """The pre-compaction backup retains rows needed by an old code path."""
    values = [0.25, -0.5] * 32
    receipt = json.dumps(
        {"state": "acknowledged", "values": values}, separators=(",", ":")
    )
    db_path = tmp_path / "rollback.db"
    _create_stage_b_db(db_path, receipt)
    conn = sqlite3.connect(str(db_path))
    baseline = {
        table: conn.execute(f"SELECT * FROM {table} ORDER BY job_id").fetchall()
        for table in ("external_action_jobs",)
    }
    conn.close()

    assert (
        compact.main(
            [
                "--db",
                str(db_path),
                "--stages",
                "B",
                "--apply",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    backups = list(tmp_path.glob("rollback.pre-compact-*.db"))
    assert len(backups) == 1
    backup = sqlite3.connect(str(backups[0]))
    try:
        assert backup.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        restored_rows = backup.execute(
            "SELECT * FROM external_action_jobs ORDER BY job_id"
        ).fetchall()
    finally:
        backup.close()
    assert restored_rows == baseline["external_action_jobs"]
