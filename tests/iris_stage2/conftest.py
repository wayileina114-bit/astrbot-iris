"""Pytest fixtures for Iris Stage 2."""

from __future__ import annotations

import pathlib
from typing import Any

import pytest

from tests.iris_stage2._harness import IsolatedExternalLedger


@pytest.fixture
def stage2_sandbox(tmp_path: pathlib.Path) -> dict[str, Any]:
    """Provide a fully isolated writable root and persistent fake external ledger."""
    data_root = tmp_path / "isolated_data"
    data_root.mkdir(parents=True, exist_ok=True)
    ledger = IsolatedExternalLedger(
        ledger_file=tmp_path / "external_ledger.json",
        sandbox_root=tmp_path,
    )
    return {
        "root": tmp_path,
        "data_root": data_root,
        "ledger": ledger,
    }
