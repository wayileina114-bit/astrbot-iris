"""Shared isolation harness, protection verifier, and fake external ledger for Iris Stage 2."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
from dataclasses import dataclass, field
from typing import Any

CORE_ROOT = pathlib.Path(__file__).resolve().parents[2]
PROD_DATA_DIR = (CORE_ROOT / "data").resolve()

# Stage 2 R0 (930c0d4) byte lengths and SHA-256 values, except where noted.
FROZEN_PROTECTED_MANIFEST: dict[str, tuple[int, str]] = {
    "data/plugins/astrbot_plugin_gemini_reborn/__init__.py": (
        203,
        "a075d3fb3010e03d5701dafba518249ddfffe37673dc25577ddc9d40cec5555b",
    ),
    "data/plugins/astrbot_plugin_gemini_reborn/_conf_schema.json": (
        10281,
        "1e62c90d1247815b6c809e14fdfc9006ce710b9d7cd026704f26a4b04c0072c6",
    ),
    "data/plugins/astrbot_plugin_gemini_reborn/clean.py": (
        11275,
        "eb0568b6b403a8f2709d386f2048bac96fb2f680d93e10a201e8b269b638500d",
    ),
    "data/plugins/astrbot_plugin_gemini_reborn/layers.py": (
        12080,
        "59ec69995ef2db8360e78d636c7fea539ab7eeeb755a0616f0415a7c0e2e82c2",
    ),
    # Updated only for the approved weak event reference in the response factory.
    "data/plugins/astrbot_plugin_gemini_reborn/main.py": (
        20946,
        "6010adcb2bf76b279ef188f93710394ee14063ca40adf741b0a4eb1e07b4d042",
    ),
    "data/plugins/astrbot_plugin_gemini_reborn/metadata.yaml": (
        366,
        "b10a9fcc5677532b2a32b786ef99e3240d02f3860b8e28c78c436f13ca23c663",
    ),
    "data/plugins/astrbot_plugin_gemini_reborn/params.py": (
        15568,
        "64a6c9d8b2d00eb6c6c5f1bb8739262f18fa166f7d661b546b6a05dea549bbdd",
    ),
    "data/plugins/astrbot_plugin_gemini_reborn/README.md": (
        805,
        "75d87954476542c99d7915a0234760f510410d0a81a67610878e9d54c9370813",
    ),
    "data/plugins/astrbot_plugin_gemini_reborn/route.py": (
        2438,
        "539d9b375503d9ea58d5ec08935c439a8fc943087b030da02e10d71926cd6cbd",
    ),
    "data/plugins/astrbot_plugin_gemini_reborn/util.py": (
        2999,
        "3f0e8accab7b79079d2c2827662a91ba307aa5888c3d13113cba979d7a6ea7dc",
    ),
    "data/config/astrbot_plugin_gemini_reborn_config.json": (
        768,
        "e1aca5821a397d7912127db13021c1f744173692711fb860a02ff54531ecb54c",
    ),
}

# Reproducible read-only SQLite personas table hash recipe:
#   SQL: SELECT persona_id, system_prompt, begin_dialogs, tools FROM personas ORDER BY persona_id ASC
#   Serialization: json.dumps(list(row), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
FROZEN_PERSONAS_CANONICAL_MANIFEST: dict[str, tuple[int, str]] = {
    "Gemini": (
        2080,
        "797625f747896493ef1bebaef578f8e6f939aa69d0a5e5808da0c2788431c163",
    ),
    "default": (
        67,
        "09438c92dbabffe8154ffb80b3ab40d80fbc4056e060e65e7aaacaaa77cccd1d",
    ),
}


class IsolationViolationError(RuntimeError):
    """Raised before any write or outbound call escapes an isolated test sandbox."""


def verify_protected_files(
    root: pathlib.Path,
    expected_manifest: dict[str, tuple[int, str]],
) -> list[str]:
    """Compare all files in expected_manifest against root; return list of drift strings."""
    diffs: list[str] = []
    for rel_path, (expected_size, expected_sha) in sorted(expected_manifest.items()):
        target = root / rel_path
        if not target.is_file():
            diffs.append(f"MISSING:{rel_path}")
            continue
        raw = target.read_bytes()
        actual_size = len(raw)
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_size != expected_size or actual_sha != expected_sha:
            diffs.append(
                f"CHANGED:{rel_path}:size={actual_size}!={expected_size}:sha={actual_sha[:16]}!={expected_sha[:16]}"
            )
    return diffs


def hash_personas_table_readonly(db_path: pathlib.Path) -> dict[str, tuple[int, str]]:
    """Compute canonical UTF-8 JSON SHA-256 digests for `personas` rows without exposing text."""
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT persona_id, system_prompt, begin_dialogs, tools "
            "FROM personas ORDER BY persona_id ASC"
        ).fetchall()
    finally:
        con.close()
    result: dict[str, tuple[int, str]] = {}
    for row in rows:
        payload = json.dumps(list(row), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        result[str(row[0])] = (len(payload), hashlib.sha256(payload).hexdigest())
    return result


def assert_isolated_write_target(target_path: pathlib.Path, sandbox_root: pathlib.Path) -> None:
    """Fail closed BEFORE writing if target_path resolves inside live prod data or outside sandbox."""
    resolved = target_path.resolve()
    sandbox = sandbox_root.resolve()
    if resolved == PROD_DATA_DIR or PROD_DATA_DIR in resolved.parents:
        raise IsolationViolationError(
            f"Refused write targeting production data directory: {resolved}"
        )
    if resolved != sandbox and sandbox not in resolved.parents:
        raise IsolationViolationError(
            f"Refused write escaping isolated sandbox ({sandbox}): {resolved}"
        )


@dataclass
class IsolatedExternalLedger:
    """Persistent fake external platform ledger that blocks real OneBot/network calls."""

    ledger_file: pathlib.Path
    sandbox_root: pathlib.Path
    allow_live_network: bool = False
    entries: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        assert_isolated_write_target(self.ledger_file, self.sandbox_root)
        if self.ledger_file.is_file():
            try:
                loaded = json.loads(self.ledger_file.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    self.entries = loaded
            except Exception:
                self.entries = []

    def guard_endpoint(self, endpoint: str) -> None:
        lower = str(endpoint or "").lower()
        if any(tok in lower for tok in ("http://", "https://", "ws://", "wss://", "onebot", "qq.com")):
            if not self.allow_live_network:
                raise IsolationViolationError(f"Refused live external endpoint in isolated test: {endpoint}")

    def record_send(
        self,
        *,
        occurrence_key: str,
        attempt: int,
        target: str,
        segment_index: int = 0,
        kind: str = "message",
        text_marker: str = "",
        status: str = "accepted",
    ) -> dict[str, Any]:
        assert_isolated_write_target(self.ledger_file, self.sandbox_root)
        row = {
            "occurrence_key": occurrence_key,
            "attempt": attempt,
            "target": target,
            "segment_index": segment_index,
            "kind": kind,
            "text_marker": text_marker,
            "status": status,
        }
        self.entries.append(row)
        self.ledger_file.parent.mkdir(parents=True, exist_ok=True)
        self.ledger_file.write_text(
            json.dumps(self.entries, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return row
