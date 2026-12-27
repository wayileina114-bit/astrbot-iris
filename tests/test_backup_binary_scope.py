"""Binary backup envelopes are confined to the vector column."""

import json
import zipfile

import pytest

from astrbot.core.backup.exporter import AstrBotExporter
from astrbot.core.backup.importer import AstrBotImporter


def _write(path, tables):
    exporter = AstrBotExporter.__new__(AstrBotExporter)
    exporter._checksums = {}
    with zipfile.ZipFile(path, "w") as archive:
        exporter._write_main_database(archive, tables)
    with zipfile.ZipFile(path) as archive:
        return archive.read("databases/main_db.json")


@pytest.mark.parametrize(
    "table,field",
    [
        ("external_action_jobs", "receipt"),
        ("companion_vector_jobs", "identity"),
        ("conversations", "history"),
    ],
)
def test_unsupported_bytes_stop_export_without_stringification(tmp_path, table, field):
    with pytest.raises(ValueError, match="binary") as exc:
        _write(tmp_path / "wrong.zip", {table: [{field: b"PRIVATE_PAYLOAD"}]})
    assert "PRIVATE_PAYLOAD" not in str(exc.value)


@pytest.mark.parametrize("raw", [b"\x00\xff", bytearray(b"raw"), memoryview(b"buffer")])
def test_vector_envelope_keeps_other_columns_and_input_unchanged(tmp_path, raw):
    row = {"values": raw, "state": "complete", "memory_id": "synthetic"}
    data = json.loads(_write(tmp_path / "test.zip", {"companion_vector_jobs": [row]}))
    assert row["values"] is raw
    importer = AstrBotImporter.__new__(AstrBotImporter)
    restored = importer._preprocess_main_table_rows(
        "companion_vector_jobs", data["companion_vector_jobs"]
    )
    assert restored == [{**row, "values": bytes(raw)}]
    assert isinstance(restored[0]["values"], bytes)
    assert isinstance(data["companion_vector_jobs"][0]["values"], dict)


def test_legacy_json_and_unrelated_marker_unchanged(tmp_path):
    tables = {
        "companion_vector_jobs": [{"values": "[-0.0,0.125,1e-30]"}, {"values": None}],
        "external_action_jobs": [{"receipt": '{"__astrbot_bytes__":"AAAA"}'}],
        "other": [{"payload": {"__astrbot_bytes__": "AAAA"}}],
    }
    raw = _write(tmp_path / "legacy.zip", tables)
    assert (
        raw
        == json.dumps(
            tables, separators=(",", ":"), ensure_ascii=False, default=str
        ).encode()
    )
    importer = AstrBotImporter.__new__(AstrBotImporter)
    for table, rows in json.loads(raw).items():
        assert importer._preprocess_main_table_rows(table, rows) == tables[table]


@pytest.mark.parametrize(
    "value",
    [
        {"__astrbot_bytes__": "AAAA", "other": True},
        {"__astrbot_bytes__": None},
        {"__astrbot_bytes__": "not$$base64"},
        {"__astrbot_bytes__": "AB=="},
        {"unknown_format": "AAAA"},
        [1.0],
    ],
)
def test_malformed_envelope_cannot_become_text(value):
    importer = AstrBotImporter.__new__(AstrBotImporter)
    with pytest.raises(ValueError):
        importer._preprocess_main_table_rows(
            "companion_vector_jobs", [{"values": value}]
        )
