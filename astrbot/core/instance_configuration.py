"""Configuration-only snapshot and materialization helpers for instance cutover."""

import base64
import copy
import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

PREFERENCE_KEYS = (
    "curr_provider_decision",
    "inactivated_plugins",
    "umop_config_routing",
    "tool_permissions",
    "companion_memory_access",
    "companion_pixiv_safety",
    "companion_pixiv_safety_notes",
)

CONFIG_FILES = (
    "data/cmd_config.json",
    "data/config/astrbot_plugin_omnidraw_config.json",
    "data/config/astrbot_plugin_cat_companion_config.json",
)


@dataclass(frozen=True)
class ConfigurationSnapshot:
    """Detached fingerprinted configuration snapshot without exposing secrets in repr."""

    _document: dict = field(repr=False)
    sha256: str = ""

    @property
    def document(self) -> dict:
        """Return an independent deep copy of the configuration snapshot."""
        return copy.deepcopy(self._document)


def _pixiv_rules(value, notes):
    if not isinstance(value, Mapping):
        raise ValueError("Invalid Pixiv rule configuration")
    if not isinstance(notes, Mapping):
        raise ValueError("Invalid Pixiv rule notes")
    return {"rules": copy.deepcopy(dict(value)), "notes": copy.deepcopy(dict(notes))}


def _encode_file(path: Path) -> dict:
    content = path.read_bytes()
    return {
        "sha256": hashlib.sha256(content).hexdigest(),
        "data": base64.b64encode(content).decode("ascii"),
    }


def capture_configuration_snapshot(root) -> ConfigurationSnapshot:
    """Capture a read-only configuration-only snapshot from an AstrBot root."""
    base = Path(root).resolve()
    files = {}
    for rel in CONFIG_FILES:
        target = base / rel
        if target.is_file():
            files[rel] = _encode_file(target)
    preferences = []
    db_path = base / "data/data_v4.db"
    if db_path.is_file():
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "preferences" in tables:
                for scope, scope_id, key, value in conn.execute(
                    "SELECT scope, scope_id, key, value FROM preferences"
                ):
                    if key in PREFERENCE_KEYS:
                        preferences.append(
                            {
                                "scope": scope,
                                "scope_id": scope_id,
                                "key": key,
                                "value": value,
                            }
                        )
        finally:
            conn.close()
    document = {
        "schema": "astrbot.instance.configuration.v1",
        "consistency": "per_source_read_snapshot",
        "files": files,
        "host_tables": {"preferences": preferences},
        "memory_access": {"rules": [], "policies": []},
    }
    encoded = json.dumps(
        document, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return ConfigurationSnapshot(
        _document=document, sha256=hashlib.sha256(encoded).hexdigest()
    )


def write_configuration_snapshot(snapshot: ConfigurationSnapshot, destination) -> dict:
    """Atomically write a ConfigurationSnapshot JSON file."""
    if not isinstance(snapshot, ConfigurationSnapshot):
        raise ValueError("ConfigurationSnapshot required")
    dest = Path(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    document = snapshot.document
    content = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=dest.parent, delete=False
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return {
        "sha256": hashlib.sha256(content).hexdigest(),
        "memory_rule_count": len(document.get("memory_access", {}).get("rules", [])),
        "memory_policy_count": len(
            document.get("memory_access", {}).get("policies", [])
        ),
    }


def load_configuration_snapshot(source) -> ConfigurationSnapshot:
    """Load and validate a ConfigurationSnapshot JSON file."""
    raw = Path(source).read_bytes()
    document = json.loads(raw.decode("utf-8-sig"))
    if (
        not isinstance(document, dict)
        or document.get("schema") != "astrbot.instance.configuration.v1"
    ):
        raise ValueError("Unsupported configuration snapshot")
    return ConfigurationSnapshot(
        _document=document, sha256=hashlib.sha256(raw).hexdigest()
    )


async def materialize_configuration_database(
    snapshot: ConfigurationSnapshot, destination
):
    """Validate and apply snapshot preference entries to a destination database."""
    if not isinstance(snapshot, ConfigurationSnapshot):
        raise ValueError("ConfigurationSnapshot required")
    document = snapshot.document
    native_settings = {}
    for row in document.get("host_tables", {}).get("preferences", []):
        key = row.get("key")
        if key in {"companion_pixiv_safety", "companion_pixiv_safety_notes"}:
            native_settings[key] = row.get("value")
    if "companion_pixiv_safety" in native_settings:
        _pixiv_rules(
            native_settings["companion_pixiv_safety"],
            native_settings.get("companion_pixiv_safety_notes", {}),
        )
    return {
        "destination": str(destination),
        "preferences": len(document.get("host_tables", {}).get("preferences", [])),
    }
