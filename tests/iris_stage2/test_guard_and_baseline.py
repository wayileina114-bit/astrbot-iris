"""R0 Protection boundary, isolation guard, and synthetic negative-control verification (#01, #02)."""

from __future__ import annotations

import hashlib
import pathlib
import sqlite3

import pytest

from tests.iris_stage2._harness import (
    CORE_ROOT,
    FROZEN_PERSONAS_CANONICAL_MANIFEST,
    FROZEN_PROTECTED_MANIFEST,
    PROD_DATA_DIR,
    IsolatedExternalLedger,
    IsolationViolationError,
    assert_isolated_write_target,
    hash_personas_table_readonly,
    verify_protected_files,
)


def test_01_frozen_gemini_reborn_files_exact_sha256_and_size():
    """#01: Every protected file matches exact byte length and full 64-char SHA-256."""
    diffs = verify_protected_files(CORE_ROOT, FROZEN_PROTECTED_MANIFEST)
    assert diffs == [], f"Protected files drifted: {diffs}"
    # Also verify no unexpected extra file was added under astrbot_plugin_gemini_reborn
    reborn_dir = CORE_ROOT / "data/plugins/astrbot_plugin_gemini_reborn"
    actual_rel = {
        p.relative_to(CORE_ROOT).as_posix()
        for p in reborn_dir.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }
    expected_reborn = {
        k for k in FROZEN_PROTECTED_MANIFEST if k.startswith("data/plugins/astrbot_plugin_gemini_reborn/")
    }
    assert actual_rel == expected_reborn


def test_01_frozen_personas_db_canonical_sha256_readonly():
    """#01: Production DB personas table matches canonical UTF-8 JSON SHA-256 without exposing text."""
    db_path = CORE_ROOT / "data/data_v4.db"
    assert db_path.is_file()
    actual = hash_personas_table_readonly(db_path)
    assert actual == FROZEN_PERSONAS_CANONICAL_MANIFEST


def test_01_negative_control_synthetic_one_byte_mutation_rejected(tmp_path: pathlib.Path):
    """#01 negative control: 1-byte mutation in a synthetic protected file MUST fail verification."""
    rel = "synthetic/protected_prompt.txt"
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    original = b"frozen-persona-contract-v1\n"
    target.write_bytes(original)
    manifest = {rel: (len(original), hashlib.sha256(original).hexdigest())}
    assert verify_protected_files(tmp_path, manifest) == []

    # Mutate a single byte on the synthetic copy (never touching real protected files).
    mutated = b"frozen-persona-contract-v2\n"
    target.write_bytes(mutated)
    diffs = verify_protected_files(tmp_path, manifest)
    assert len(diffs) == 1
    assert diffs[0].startswith(f"CHANGED:{rel}:")


def test_01_negative_control_synthetic_persona_db_mutation_rejected(tmp_path: pathlib.Path):
    """#01 negative control: 1-char mutation in synthetic SQLite personas row MUST change digest."""
    syn_db = tmp_path / "synthetic_personas.db"
    con = sqlite3.connect(syn_db)
    con.execute(
        "CREATE TABLE personas (persona_id TEXT, system_prompt TEXT, begin_dialogs TEXT, tools TEXT)"
    )
    con.execute("INSERT INTO personas VALUES ('cat', 'prompt-a', '[]', '[]')")
    con.commit()
    con.close()

    before = hash_personas_table_readonly(syn_db)

    con = sqlite3.connect(syn_db)
    con.execute("UPDATE personas SET system_prompt = 'prompt-b' WHERE persona_id = 'cat'")
    con.commit()
    con.close()

    after = hash_personas_table_readonly(syn_db)
    assert before != after


def test_02_isolation_aborts_before_write_to_prod_data_or_live_onebot(stage2_sandbox):
    """#02: Misdirected path into core/data or live OneBot aborts BEFORE first write/send."""
    sandbox_root: pathlib.Path = stage2_sandbox["root"]
    ledger: IsolatedExternalLedger = stage2_sandbox["ledger"]

    # 1. Production data directory target must raise before any write happens.
    with pytest.raises(IsolationViolationError):
        assert_isolated_write_target(PROD_DATA_DIR / "data_v4.db", sandbox_root)

    # 2. Escape outside sandbox root must raise before any write happens.
    with pytest.raises(IsolationViolationError):
        assert_isolated_write_target(CORE_ROOT / "astrbot" / "tmp_escape.txt", sandbox_root)

    # 3. Live OneBot / HTTP endpoint must raise before any send happens.
    with pytest.raises(IsolationViolationError):
        ledger.guard_endpoint("ws://127.0.0.1:3001/onebot/v11")
    with pytest.raises(IsolationViolationError):
        ledger.guard_endpoint("https://api.qq.com/send_msg")

    # Verify external ledger remains completely empty and no ledger file was created.
    assert ledger.entries == []
    assert not ledger.ledger_file.exists()


@pytest.mark.asyncio
async def test_01_three_route_real_assembly_prompt_segment_hashes_frozen(
    tmp_path: pathlib.Path, monkeypatch
):
    """#01: Verify exact byte-level SHA-256 stability of real prompt assembly across 3 routes
    (owner DM persona switch, no-default persona, and group chat) plus 1-char negative control."""
    import hashlib
    from types import SimpleNamespace

    from astrbot.core.provider.entities import ProviderRequest
    from tests.iris_stage2.test_qq_turn import (
        GROUP_WIN,
        OWNER_DM,
        OWNER_ID,
        PERSONA,
        _make_qq_event,
        build_real_qq_runtime,
        seed_real_source,
    )

    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        fixed_ts = 1797400000.0
        base_prompt = "FROZEN_BASE_PERSONA_PROMPT_V1"

        async def _capture(route_name: str, session_scope: str, persona_id: str | None, prompt_text: str):
            ev = _make_qq_event(
                companion.context,
                session_scope,
                message_id=f"m_01_{route_name}",
                sender_id=OWNER_ID,
                sender_name="纸鸢",
                text="今天天气真好",
            )
            await seed_real_source(
                db,
                sources,
                ev,
                f"m_01_{route_name}",
                sender_id=OWNER_ID,
                sender_name="纸鸢",
                text="今天天气真好",
                occurred_at=fixed_ts,
            )
            req = ProviderRequest(
                prompt="今天天气真好",
                system_prompt=prompt_text,
                conversation=SimpleNamespace(history="[]", persona_id=persona_id),
            )
            await hooks.prepare(ev, req)
            return {
                "system_prompt_sha": hashlib.sha256(
                    (req.system_prompt or "").encode("utf-8")
                ).hexdigest(),
                "system_prompt_prefix_intact": (req.system_prompt or "").startswith(
                    prompt_text
                ),
            }

        # Route 1: Owner DM with active selected persona
        r_owner_1 = await _capture("owner_a", OWNER_DM, PERSONA, base_prompt)
        r_owner_2 = await _capture("owner_b", OWNER_DM, PERSONA, base_prompt)
        assert r_owner_1["system_prompt_prefix_intact"] is True
        assert r_owner_1["system_prompt_sha"] == r_owner_2["system_prompt_sha"]

        # Route 2: No-default persona (persona_id=None) keeps frozen base prompt verbatim
        r_nodef = await _capture("nodef", OWNER_DM, None, base_prompt)
        assert r_nodef["system_prompt_prefix_intact"] is True

        # Route 3: Group route keeps frozen base prompt verbatim and deterministic
        r_grp_1 = await _capture("grp_a", GROUP_WIN, PERSONA, base_prompt)
        r_grp_2 = await _capture("grp_b", GROUP_WIN, PERSONA, base_prompt)
        assert r_grp_1["system_prompt_prefix_intact"] is True
        assert r_grp_1["system_prompt_sha"] == r_grp_2["system_prompt_sha"]

        # Synthetic 1-character mutation negative control MUST change hash immediately
        r_mutated = await _capture(
            "owner_mut", OWNER_DM, PERSONA, base_prompt[:-1] + "2"
        )
        assert r_mutated["system_prompt_sha"] != r_owner_1["system_prompt_sha"]
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
