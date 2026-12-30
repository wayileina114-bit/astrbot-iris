"""End-to-end isolated tests for scripts/compact_db_media_and_revisions.py."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import sqlite3
import time
from pathlib import Path

from scripts import compact_db_media_and_revisions as compact


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _canonical(obj: dict) -> str:
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _create_synthetic_db(db_path: Path, media_dir: Path) -> dict:
    media_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE source_heads (
            scope TEXT, source_id TEXT, revision TEXT, allowed INT, conflicted INT,
            PRIMARY KEY (scope, source_id)
        );
        CREATE TABLE source_revisions (
            scope TEXT, source_id TEXT, revision TEXT, content TEXT,
            PRIMARY KEY (scope, source_id, revision)
        );
        CREATE TABLE conversations (
            conversation_id TEXT PRIMARY KEY, content TEXT
        );
        CREATE TABLE external_action_jobs (
            job_id TEXT PRIMARY KEY, account TEXT, namespace TEXT, domain TEXT,
            fingerprint TEXT, source_refs TEXT, request TEXT, claim_token TEXT,
            state TEXT, receipt TEXT, created_at REAL, updated_at REAL, parent_job_id TEXT
        );
        CREATE TABLE companion_heads (
            domain TEXT, kind TEXT, entry_id TEXT, revision INT, allowed INT,
            PRIMARY KEY (domain, kind, entry_id)
        );
        CREATE TABLE companion_revisions (
            domain TEXT, kind TEXT, entry_id TEXT, revision INT,
            payload TEXT, source_refs TEXT, created_at REAL,
            PRIMARY KEY (domain, kind, entry_id, revision)
        );
        CREATE TABLE companion_pending_affect (
            domain TEXT, entry_id TEXT, revision INT, created_at REAL,
            PRIMARY KEY (domain, entry_id)
        );
        CREATE TABLE companion_vector_jobs (
            domain TEXT, identity TEXT, memory_id TEXT, memory_revision INT,
            provider_id TEXT, configuration_hash TEXT, text_hash TEXT,
            state TEXT, "values" TEXT, created_at REAL, updated_at REAL,
            PRIMARY KEY (domain, identity)
        );
        CREATE TABLE external_source_revisions (
            scope TEXT, namespace TEXT, source_id TEXT, revision TEXT, payload TEXT,
            PRIMARY KEY (scope, namespace, source_id, revision)
        );
        """
    )

    # --- Stage A fixtures ---
    # 1. Unreferenced >8KB inline image (should compact and externalize).
    img_raw_1 = b"\x89PNG\r\n\x1a\n" + (b"A" * 16000)
    b64_1 = base64.b64encode(img_raw_1).decode("ascii")
    payload_1 = {
        "source_kind": "protocol_accepted",
        "occurred_at": now,
        "assets": [{"kind": "Image", "position": 0, "reference": "base64://" + b64_1}],
    }
    content_1 = _canonical(payload_1)
    rev_1 = _sha256_str(content_1)
    conn.execute("INSERT INTO source_heads VALUES ('s1','src-compact',?,1,0)", (rev_1,))
    conn.execute(
        "INSERT INTO source_revisions VALUES ('s1','src-compact',?,?)",
        (rev_1, content_1),
    )

    # 2. Referenced >8KB inline image (MUST be skipped safely!).
    img_raw_2 = b"\x89PNG\r\n\x1a\n" + (b"B" * 16000)
    b64_2 = base64.b64encode(img_raw_2).decode("ascii")
    payload_2 = {
        "source_kind": "protocol_accepted",
        "occurred_at": now,
        "assets": [{"kind": "Image", "position": 0, "reference": "base64://" + b64_2}],
    }
    content_2 = _canonical(payload_2)
    rev_2 = _sha256_str(content_2)
    conn.execute("INSERT INTO source_heads VALUES ('s1','src-ref',?,1,0)", (rev_2,))
    conn.execute(
        "INSERT INTO source_revisions VALUES ('s1','src-ref',?,?)", (rev_2, content_2)
    )
    conn.execute(
        "INSERT INTO conversations VALUES ('conv-1', ?)",
        (json.dumps([{"role": "user", "ref": rev_2}]),),
    )

    # 3. Small <8KB inline image (MUST stay inline).
    img_small = b"\x89PNG" + (b"C" * 500)
    b64_small = base64.b64encode(img_small).decode("ascii")
    payload_small = {
        "source_kind": "protocol_accepted",
        "occurred_at": now,
        "assets": [
            {"kind": "Image", "position": 0, "reference": "base64://" + b64_small}
        ],
    }
    content_small = _canonical(payload_small)
    rev_small = _sha256_str(content_small)
    conn.execute(
        "INSERT INTO source_heads VALUES ('s1','src-small',?,1,0)", (rev_small,)
    )
    conn.execute(
        "INSERT INTO source_revisions VALUES ('s1','src-small',?,?)",
        (rev_small, content_small),
    )

    # 4. Pre-existing .media file on disk -> counted as reused_media_files in BOTH dry-run and apply!
    img_pre = b"\x89PNG\r\n\x1a\n" + (b"P" * 16000)
    sha_pre = hashlib.sha256(img_pre).hexdigest()
    (media_dir / f"{sha_pre}.media").write_bytes(img_pre)
    payload_pre = {
        "source_kind": "protocol_accepted",
        "occurred_at": now,
        "assets": [
            {
                "kind": "Image",
                "position": 0,
                "reference": "base64://" + base64.b64encode(img_pre).decode("ascii"),
            }
        ],
    }
    content_pre = _canonical(payload_pre)
    rev_pre = _sha256_str(content_pre)
    conn.execute("INSERT INTO source_heads VALUES ('s1','src-pre',?,1,0)", (rev_pre,))
    conn.execute(
        "INSERT INTO source_revisions VALUES ('s1','src-pre',?,?)",
        (rev_pre, content_pre),
    )

    # 5-8. Candidates referenced by previously missed columns (ALL must be protected skipped!).
    protected_refs = {}
    for tag, byte_ch in (
        ("derivation", b"D"),
        ("ext_dep", b"E"),
        ("origin_sources", b"F"),
        ("action_ref", b"G"),
    ):
        raw_img = b"\x89PNG\r\n\x1a\n" + (byte_ch * 16000)
        pl = {
            "source_kind": "protocol_accepted",
            "occurred_at": now,
            "assets": [
                {
                    "kind": "Image",
                    "position": 0,
                    "reference": "base64://"
                    + base64.b64encode(raw_img).decode("ascii"),
                }
            ],
        }
        ct = _canonical(pl)
        rv = _sha256_str(ct)
        conn.execute(
            "INSERT INTO source_heads VALUES ('s1',?,?,1,0)", (f"src-{tag}", rv)
        )
        conn.execute(
            "INSERT INTO source_revisions VALUES ('s1',?,?,?)", (f"src-{tag}", rv, ct)
        )
        protected_refs[tag] = rv

    # companion_revisions.payload._derivation
    conn.execute("INSERT INTO companion_heads VALUES ('d1','memory','m-deriv',1,1)")
    conn.execute(
        "INSERT INTO companion_revisions VALUES ('d1','memory','m-deriv',1,?,'[]',?)",
        (
            json.dumps({"_derivation": {"source_rev": protected_refs["derivation"]}}),
            now,
        ),
    )
    # external_source_revisions.payload.dependencies
    conn.execute(
        "INSERT INTO external_source_revisions VALUES ('s1','drawing','draw-1','dr1',?)",
        (json.dumps({"dependencies": [protected_refs["ext_dep"]]}),),
    )
    # source_revisions.content.origin_sources (plural)
    origin_pl = _canonical(
        {
            "source_kind": "other",
            "origin_sources": [{"revision": protected_refs["origin_sources"]}],
        }
    )
    conn.execute(
        "INSERT INTO source_revisions VALUES ('s1','src-holder',?,?)",
        (_sha256_str(origin_pl), origin_pl),
    )
    # external_action_jobs.source_refs
    conn.execute(
        "INSERT INTO external_action_jobs VALUES ('j-holder','a','qzone','d','fph',?,'{}','','acknowledged','{}',?,?,NULL)",
        (json.dumps([["src-action_ref", protected_refs["action_ref"]]]), now, now),
    )

    # --- Stage B fixtures ---
    big_vec = [0.001 * (i + 1) for i in range(1024)]
    old_rc = json.dumps(
        {"state": "acknowledged", "values": big_vec}, separators=(",", ":")
    )
    conn.execute(
        "INSERT INTO external_action_jobs VALUES ('j-old','a','numeric_embedding','d','fp1','[]','{}','','acknowledged',?,?,?,NULL)",
        (old_rc, now - 48 * 3600, now - 48 * 3600),
    )
    conn.execute(
        "INSERT INTO external_action_jobs VALUES ('j-recent','a','numeric_embedding','d','fp2','[]','{}','','acknowledged',?,?,?,NULL)",
        (old_rc, now - 3600, now - 3600),
    )
    conn.execute(
        "INSERT INTO external_action_jobs VALUES ('j-meme','a','meme_index_embedding','d','fp3','[]','{}','','acknowledged',?,?,?,NULL)",
        (old_rc, now - 10 * 86400, now - 10 * 86400),
    )
    conn.execute(
        "INSERT INTO external_action_jobs VALUES ('j-unk','a','numeric_embedding','d','fp4','[]','{}','','unknown','{\"state\":\"unknown\"}',?,?,NULL)",
        (now - 10 * 86400, now - 10 * 86400),
    )

    # --- Stage C fixtures ---
    conn.execute("INSERT INTO companion_heads VALUES ('d1','memory','m-cur',2,1)")
    conn.execute("INSERT INTO companion_heads VALUES ('d1','memory','m-dis',1,0)")
    vec_str = json.dumps(big_vec, separators=(",", ":"))
    # Active current -> KEEP
    conn.execute(
        "INSERT INTO companion_vector_jobs VALUES ('d1','v-keep','m-cur',2,'sf','cfg-new','th','complete',?,?,?)",
        (vec_str, now, now),
    )
    # Old rev -> DELETE
    conn.execute(
        "INSERT INTO companion_vector_jobs VALUES ('d1','v-oldrev','m-cur',1,'sf','cfg-new','th','complete',?,?,?)",
        (vec_str, now, now),
    )
    # Old provider past grace -> DELETE
    conn.execute(
        "INSERT INTO companion_vector_jobs VALUES ('d1','v-oldprov','m-cur',2,'old','cfg-old','th','complete',?,?,?)",
        (vec_str, now - 10 * 86400, now - 10 * 86400),
    )
    # Disallowed head -> DELETE
    conn.execute(
        "INSERT INTO companion_vector_jobs VALUES ('d1','v-dis','m-dis',1,'sf','cfg-new','th','complete',?,?,?)",
        (vec_str, now, now),
    )
    # Infligh/unknown -> MUST KEEP
    conn.execute(
        "INSERT INTO companion_vector_jobs VALUES ('d1','v-unk','m-missing',1,'old','cfg-old','th','unknown',NULL,?,?)",
        (now - 30 * 86400, now - 30 * 86400),
    )

    # --- Stage D fixtures ---
    # life_state: 10 revisions (head=10), revs 1..5 older than 24h, revs 6..10 recent.
    # keep=5 & keep_hours=24 -> delete 1,3,4,5 (rev=2 protected by pending_affect!).
    conn.execute("INSERT INTO companion_heads VALUES ('d1','life_state','cur',10,1)")
    conn.execute("INSERT INTO companion_pending_affect VALUES ('d1','cur',2,?)", (now,))
    for r in range(1, 11):
        ts = (now - 2 * 86400 - (11 - r) * 3600) if r <= 5 else (now - (11 - r) * 1800)
        conn.execute(
            "INSERT INTO companion_revisions VALUES ('d1','life_state','cur',?,?,?,?)",
            (r, json.dumps({"n": r, "pad": "x" * 2000}), "[]", ts),
        )
    # accepted_input: head=3 (old), non-head=1 (old, delete), non-head=2 (recent, keep)
    conn.execute(
        "INSERT INTO companion_heads VALUES ('d1','accepted_input','inp1',3,1)"
    )
    conn.execute(
        "INSERT INTO companion_revisions VALUES ('d1','accepted_input','inp1',1,'{}','[]',?)",
        (now - 3 * 86400,),
    )
    conn.execute(
        "INSERT INTO companion_revisions VALUES ('d1','accepted_input','inp1',2,'{}','[]',?)",
        (now - 3600,),
    )
    conn.execute(
        "INSERT INTO companion_revisions VALUES ('d1','accepted_input','inp1',3,'{}','[]',?)",
        (now - 3 * 86400,),
    )

    # Add non-HEAD dossier & memory rows to verify Stage D default whitelist + opt-in guards.
    conn.execute(
        "INSERT INTO companion_heads VALUES ('d1','companion_dossier','dos-1',8,1)"
    )
    for r in range(1, 9):
        pl = {"n": r}
        if r == 2:
            pl["_privacy_tombstone"] = {"action": "redact", "min_valid_revision": 3}
        conn.execute(
            "INSERT INTO companion_revisions VALUES ('d1','companion_dossier','dos-1',?,?,?,?)",
            (r, json.dumps(pl), "[]", now - (9 - r) * 3600),
        )
    # Active memory whose _derivation.memory references companion_dossier rev=1 (head=8 -> [1..8] protected!).
    conn.execute("INSERT INTO companion_heads VALUES ('d1','memory','m-der-ref',1,1)")
    conn.execute(
        "INSERT INTO companion_revisions VALUES ('d1','memory','m-der-ref',1,?,'[]',?)",
        (
            json.dumps(
                {
                    "_derivation": {
                        "memory": [
                            {"id": "dos-1", "kind": "companion_dossier", "revision": 1}
                        ]
                    }
                }
            ),
            now,
        ),
    )

    conn.commit()
    conn.close()
    return {
        "img_raw_1": img_raw_1,
        "img_sha_1": hashlib.sha256(img_raw_1).hexdigest(),
        "rev_1": rev_1,
        "rev_2": rev_2,
        "rev_small": rev_small,
        "rev_pre": rev_pre,
        "protected_refs": protected_refs,
    }


def test_dry_run_makes_zero_modifications(tmp_path: Path, capsys):
    db_path = tmp_path / "data_v4.db"
    media_dir = tmp_path / "media"
    _create_synthetic_db(db_path, media_dir)
    before_bytes = db_path.read_bytes()
    before_media = sorted(p.name for p in media_dir.iterdir())

    rc = compact.main(
        [
            "--db",
            str(db_path),
            "--media-dir",
            str(media_dir),
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    assert db_path.read_bytes() == before_bytes
    assert sorted(p.name for p in media_dir.iterdir()) == before_media
    payload = json.loads(capsys.readouterr().out)
    sa = payload["stage_a"]
    assert (
        sa["skipped_referenced"] == 5
    )  # conv + derivation + ext_dep + origin_sources + action_ref
    assert sa["new_media_files"] == 1
    assert sa["reused_media_files"] == 1


def test_apply_full_pipeline_lossless_and_vacuum(tmp_path: Path, capsys):
    db_path = tmp_path / "data_v4.db"
    media_dir = tmp_path / "media"
    backup_dir = tmp_path / "backups"
    export_gz = tmp_path / "pruned.jsonl.gz"
    meta = _create_synthetic_db(db_path, media_dir)
    before_size = db_path.stat().st_size

    rc = compact.main(
        [
            "--db",
            str(db_path),
            "--media-dir",
            str(media_dir),
            "--backup-dir",
            str(backup_dir),
            "--export-pruned-gz",
            str(export_gz),
            "--apply",
            "--vacuum",
            "--json",
        ]
    )
    assert rc == 0
    apply_report = json.loads(capsys.readouterr().out)
    assert apply_report["stage_a"]["new_media_files"] == 1
    assert apply_report["stage_a"]["reused_media_files"] == 1
    assert apply_report["stage_a"]["skipped_referenced"] == 5

    # Backup exists and passes quick_check.
    backups = list(backup_dir.glob("*.pre-compact-*.db"))
    assert len(backups) == 1
    bconn = sqlite3.connect(str(backups[0]))
    assert bconn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    bconn.close()

    # DB actually shrunk and integrity_check == ok.
    assert db_path.stat().st_size < before_size

    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    # Stage A assertions: unreferenced compacted & lossless, referenced & small untouched.
    new_rev_1, new_content_1 = conn.execute(
        """
        SELECT h.revision, r.content FROM source_heads h
        JOIN source_revisions r
          ON r.scope=h.scope AND r.source_id=h.source_id AND r.revision=h.revision
        WHERE h.source_id='src-compact'
        """
    ).fetchone()
    assert new_rev_1 != meta["rev_1"]
    assert _sha256_str(new_content_1) == new_rev_1
    p1 = json.loads(new_content_1)
    assert p1["assets"][0]["owned_sha256"] == meta["img_sha_1"]
    assert "reference" not in p1["assets"][0]
    assert (media_dir / f"{meta['img_sha_1']}.media").read_bytes() == meta["img_raw_1"]
    assert (
        conn.execute(
            "SELECT revision FROM source_heads WHERE source_id='src-ref'"
        ).fetchone()[0]
        == meta["rev_2"]
    )
    assert (
        conn.execute(
            "SELECT revision FROM source_heads WHERE source_id='src-small'"
        ).fetchone()[0]
        == meta["rev_small"]
    )
    for tag, ref_rev in meta["protected_refs"].items():
        assert (
            conn.execute(
                "SELECT revision FROM source_heads WHERE source_id=?", (f"src-{tag}",)
            ).fetchone()[0]
            == ref_rev
        )

    # Stage B assertions: only old numeric_embedding pruned; recent, meme_index_embedding, unknown intact.
    rc_old = json.loads(
        conn.execute(
            "SELECT receipt FROM external_action_jobs WHERE job_id='j-old'"
        ).fetchone()[0]
    )
    assert rc_old["state"] == "acknowledged"
    assert rc_old["pruned"] is True
    assert rc_old["dim"] == 1024
    assert "values" not in rc_old
    for jid in ("j-recent", "j-meme"):
        rc_keep = json.loads(
            conn.execute(
                "SELECT receipt FROM external_action_jobs WHERE job_id=?", (jid,)
            ).fetchone()[0]
        )
        assert len(rc_keep["values"]) == 1024
    assert (
        conn.execute(
            "SELECT state FROM external_action_jobs WHERE job_id='j-unk'"
        ).fetchone()[0]
        == "unknown"
    )

    # Stage C assertions: only v-keep and v-unk remain.
    remaining_vecs = {
        r[0]
        for r in conn.execute("SELECT identity FROM companion_vector_jobs").fetchall()
    }
    assert remaining_vecs == {"v-keep", "v-unk"}

    # Stage D assertions: head=10, pending_affect=2, latest 5 (6..10) kept; 1,3,4,5 deleted & exported.
    life_revs = {
        r[0]
        for r in conn.execute(
            "SELECT revision FROM companion_revisions WHERE kind='life_state'"
        ).fetchall()
    }
    assert life_revs == {2, 6, 7, 8, 9, 10}
    inp_revs = {
        r[0]
        for r in conn.execute(
            "SELECT revision FROM companion_revisions WHERE kind='accepted_input'"
        ).fetchall()
    }
    assert inp_revs == {2, 3}
    with gzip.open(export_gz, "rt", encoding="utf-8") as gz:
        exported = [json.loads(line) for line in gz if line.strip()]
    assert len(exported) == 5  # life_state 1,3,4,5 + accepted_input 1

    # Default Stage D whitelist MUST leave all companion_dossier revisions untouched!
    dossier_revs = {
        r[0]
        for r in conn.execute(
            "SELECT revision FROM companion_revisions WHERE kind='companion_dossier'"
        ).fetchall()
    }
    assert dossier_revs == set(range(1, 9))

    conn.close()


def test_stage_a_skips_revoked_and_conflicted_and_receipt_refs(tmp_path: Path, capsys):
    db_path = tmp_path / "data_a.db"
    media_dir = tmp_path / "media_a"
    media_dir.mkdir()
    now = time.time()
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE source_heads (
            scope TEXT, source_id TEXT, revision TEXT, allowed INT, conflicted INT,
            PRIMARY KEY (scope, source_id)
        );
        CREATE TABLE source_revisions (
            scope TEXT, source_id TEXT, revision TEXT, content TEXT,
            PRIMARY KEY (scope, source_id, revision)
        );
        CREATE TABLE external_action_jobs (
            job_id TEXT PRIMARY KEY, receipt TEXT
        );
        CREATE TABLE qzone_patrol_receipt_details (
            detail_json TEXT
        );
        """
    )

    def _add(sid: str, allowed: int, conflicted: int, fill: bytes) -> str:
        raw = b"\x89PNG" + (fill * 12000)
        pl = {
            "source_kind": "protocol_accepted",
            "occurred_at": now,
            "assets": [
                {
                    "kind": "Image",
                    "position": 0,
                    "reference": "base64://" + base64.b64encode(raw).decode("ascii"),
                }
            ],
        }
        ct = _canonical(pl)
        rv = _sha256_str(ct)
        conn.execute(
            "INSERT INTO source_heads VALUES ('s1',?,?,?,?)",
            (sid, rv, allowed, conflicted),
        )
        conn.execute("INSERT INTO source_revisions VALUES ('s1',?,?,?)", (sid, rv, ct))
        return rv

    _add("src-revoked", 0, 0, b"R")
    _add("src-conflict", 1, 1, b"C")
    rev_rc = _add("src-receipt-ref", 1, 0, b"J")
    rev_patrol = _add("src-patrol-ref", 1, 0, b"Q")
    conn.execute(
        "INSERT INTO external_action_jobs VALUES ('j1', ?)",
        (json.dumps({"ref": rev_rc}),),
    )
    conn.execute(
        "INSERT INTO qzone_patrol_receipt_details VALUES (?)",
        (json.dumps({"ref": rev_patrol}),),
    )
    conn.commit()
    conn.close()

    rc = compact.main(
        [
            "--db",
            str(db_path),
            "--media-dir",
            str(media_dir),
            "--stages",
            "A",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    sa = json.loads(capsys.readouterr().out)["stage_a"]
    assert sa["candidates"] == 2  # revoked & conflicted excluded from candidate query
    assert (
        sa["skipped_referenced"] == 2
    )  # receipt + qzone_patrol_receipt_details protected


def test_stage_c_skips_orphan_deletion_when_companion_heads_missing(
    tmp_path: Path, capsys
):
    db_path = tmp_path / "data_c.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE companion_vector_jobs (
            domain TEXT, identity TEXT, memory_id TEXT, memory_revision INT,
            provider_id TEXT, configuration_hash TEXT, text_hash TEXT,
            state TEXT, "values" TEXT, created_at REAL, updated_at REAL,
            PRIMARY KEY (domain, identity)
        )
        """
    )
    now = time.time()
    conn.execute(
        "INSERT INTO companion_vector_jobs VALUES ('d1','v1','m1',1,'sf','cfg-a','th','complete','[1,2]',?,?)",
        (now, now),
    )
    conn.commit()
    conn.close()

    rc = compact.main(["--db", str(db_path), "--stages", "C", "--dry-run", "--json"])
    assert rc == 0
    sc = json.loads(capsys.readouterr().out)["stage_c"]
    assert sc["skipped_missing_heads_table"] is True
    assert sc["candidates_orphan_or_disallowed"] == 0
    assert sc["candidates_old_rev"] == 0


def test_stage_d_opt_in_protects_privacy_tombstones_and_derivation_intervals(
    tmp_path: Path, capsys
):
    db_path = tmp_path / "data_d.db"
    now = time.time()
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE companion_heads (
            domain TEXT, kind TEXT, entry_id TEXT, revision INT, allowed INT,
            PRIMARY KEY (domain, kind, entry_id)
        );
        CREATE TABLE companion_revisions (
            domain TEXT, kind TEXT, entry_id TEXT, revision INT,
            payload TEXT, source_refs TEXT, created_at REAL,
            PRIMARY KEY (domain, kind, entry_id, revision)
        );
        """
    )
    # 1. memory with privacy tombstone at rev=2, head=9, keep=2 -> keep 8,9 AND tombstone rev=2!
    conn.execute("INSERT INTO companion_heads VALUES ('d1','memory','mem-priv',9,1)")
    for r in range(1, 10):
        pl = {"content": f"v{r}"}
        if r == 2:
            pl["_privacy"] = {"action": "redact", "min_valid_revision": 3}
        conn.execute(
            "INSERT INTO companion_revisions VALUES ('d1','memory','mem-priv',?,?,?,?)",
            (r, json.dumps(pl), "[]", now - (10 - r) * 3600),
        )
    # 2. companion_dossier referenced at rev=3 by active memory (head=9 -> [3..9] protected!).
    conn.execute(
        "INSERT INTO companion_heads VALUES ('d1','companion_dossier','dos-x',9,1)"
    )
    for r in range(1, 10):
        conn.execute(
            "INSERT INTO companion_revisions VALUES ('d1','companion_dossier','dos-x',?,?,?,?)",
            (r, json.dumps({"content": f"d{r}"}), "[]", now - (10 - r) * 3600),
        )
    conn.execute("INSERT INTO companion_heads VALUES ('d1','memory','mem-der',1,1)")
    conn.execute(
        "INSERT INTO companion_revisions VALUES ('d1','memory','mem-der',1,?,'[]',?)",
        (
            json.dumps(
                {
                    "_derivation": {
                        "memory": [
                            {"id": "dos-x", "kind": "companion_dossier", "revision": 3}
                        ]
                    }
                }
            ),
            now,
        ),
    )
    # 3. companion_dossier referenced at rev=2 by external_source_revisions.payload.memory_refs!
    conn.execute(
        "CREATE TABLE external_source_revisions (scope TEXT, namespace TEXT, source_id TEXT, revision TEXT, payload TEXT, PRIMARY KEY (scope, namespace, source_id, revision))"
    )
    conn.execute(
        "INSERT INTO companion_heads VALUES ('d1','companion_dossier','dos-ext',9,1)"
    )
    for r in range(1, 10):
        conn.execute(
            "INSERT INTO companion_revisions VALUES ('d1','companion_dossier','dos-ext',?,?,?,?)",
            (r, json.dumps({"content": f"e{r}"}), "[]", now - (10 - r) * 3600),
        )
    conn.execute(
        "INSERT INTO external_source_revisions VALUES ('s1','companion_memory','esr-1','r1',?)",
        (json.dumps({"memory_refs": [{"memory_id": "dos-ext", "revision": 2}]}),),
    )
    # 4. life_state with 8 revisions all within last 24h -> keep=2 MUST still keep all 8!
    conn.execute("INSERT INTO companion_heads VALUES ('d1','life_state','cur-24h',8,1)")
    for r in range(1, 9):
        conn.execute(
            "INSERT INTO companion_revisions VALUES ('d1','life_state','cur-24h',?,?,?,?)",
            (r, json.dumps({"n": r}), "[]", now - (9 - r) * 1800),
        )
    conn.commit()
    conn.close()

    rc = compact.main(
        [
            "--db",
            str(db_path),
            "--stages",
            "D",
            "--include-other-nonhead",
            "--life-state-keep",
            "2",
            "--life-state-keep-hours",
            "24",
            "--dossier-keep",
            "2",
            "--other-keep",
            "2",
            "--apply",
            "--json",
        ]
    )
    assert rc == 0
    sd = json.loads(capsys.readouterr().out)["stage_d"]
    assert sd["protected_privacy_markers"] == 1
    assert sd["protected_derivation_revs"] >= 10  # dos-x 3..7 + dos-ext 2..7

    conn = sqlite3.connect(str(db_path))
    mem_revs = {
        r[0]
        for r in conn.execute(
            "SELECT revision FROM companion_revisions WHERE entry_id='mem-priv'"
        ).fetchall()
    }
    assert mem_revs == {2, 8, 9}
    dos_revs = {
        r[0]
        for r in conn.execute(
            "SELECT revision FROM companion_revisions WHERE entry_id='dos-x'"
        ).fetchall()
    }
    # rev 1,2 deleted; 3..9 ALL protected by _derivation.memory interval!
    assert dos_revs == {3, 4, 5, 6, 7, 8, 9}
    dos_ext_revs = {
        r[0]
        for r in conn.execute(
            "SELECT revision FROM companion_revisions WHERE entry_id='dos-ext'"
        ).fetchall()
    }
    # rev 1 deleted; 2..9 ALL protected by external_source_revisions.payload.memory_refs!
    assert dos_ext_revs == {2, 3, 4, 5, 6, 7, 8, 9}
    life_24h_revs = {
        r[0]
        for r in conn.execute(
            "SELECT revision FROM companion_revisions WHERE entry_id='cur-24h'"
        ).fetchall()
    }
    assert life_24h_revs == set(range(1, 9))
    conn.close()


def test_stage_a_protects_external_source_media_and_symmetric_bad_base64(
    tmp_path: Path, capsys
):
    db_path = tmp_path / "data_a2.db"
    media_dir = tmp_path / "media_a2"
    media_dir.mkdir()
    now = time.time()
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE source_heads (
            scope TEXT, source_id TEXT, revision TEXT, allowed INT, conflicted INT,
            PRIMARY KEY (scope, source_id)
        );
        CREATE TABLE source_revisions (
            scope TEXT, source_id TEXT, revision TEXT, content TEXT,
            PRIMARY KEY (scope, source_id, revision)
        );
        CREATE TABLE external_source_media (
            scope TEXT, namespace TEXT, source_id TEXT, revision TEXT,
            position INT, sha256 TEXT, media_type TEXT, owned_path TEXT,
            PRIMARY KEY (scope, namespace, source_id, revision, position)
        );
        """
    )

    # 1. Referenced by external_source_media.revision -> MUST be skipped!
    raw_ok = b"\x89PNG" + (b"M" * 12000)
    pl_media = {
        "source_kind": "protocol_accepted",
        "occurred_at": now,
        "assets": [
            {
                "kind": "Image",
                "position": 0,
                "reference": "base64://" + base64.b64encode(raw_ok).decode("ascii"),
            }
        ],
    }
    ct_media = _canonical(pl_media)
    rv_media = _sha256_str(ct_media)
    conn.execute("INSERT INTO source_heads VALUES ('s1','src-esm',?,1,0)", (rv_media,))
    conn.execute(
        "INSERT INTO source_revisions VALUES ('s1','src-esm',?,?)", (rv_media, ct_media)
    )
    conn.execute(
        "INSERT INTO external_source_media VALUES ('s1','ns','e1',?,0,'sha','image/png','p')",
        (rv_media,),
    )

    # 2. Multi-asset row with 1 valid + 1 invalid base64 (len > 8192 and %4 == 0) -> MUST skip symmetrically!
    bad_b64 = "!" * 9000
    pl_bad = {
        "source_kind": "protocol_accepted",
        "occurred_at": now,
        "assets": [
            {
                "kind": "Image",
                "position": 0,
                "reference": "base64://" + base64.b64encode(raw_ok).decode("ascii"),
            },
            {"kind": "Image", "position": 1, "reference": "base64://" + bad_b64},
        ],
    }
    ct_bad = _canonical(pl_bad)
    rv_bad = _sha256_str(ct_bad)
    conn.execute("INSERT INTO source_heads VALUES ('s1','src-bad',?,1,0)", (rv_bad,))
    conn.execute(
        "INSERT INTO source_revisions VALUES ('s1','src-bad',?,?)", (rv_bad, ct_bad)
    )
    conn.commit()
    conn.close()

    # Dry-run
    rc_dry = compact.main(
        [
            "--db",
            str(db_path),
            "--media-dir",
            str(media_dir),
            "--stages",
            "A",
            "--dry-run",
            "--json",
        ]
    )
    assert rc_dry == 0
    sa_dry = json.loads(capsys.readouterr().out)["stage_a"]
    assert sa_dry["candidates"] == 2
    assert sa_dry["skipped_referenced"] == 1
    assert sa_dry["skipped_media_verify_failed"] == 1
    assert sa_dry["reclaimable_bytes"] == 0

    # Apply (must behave symmetrically and write zero media files!)
    rc_app = compact.main(
        [
            "--db",
            str(db_path),
            "--media-dir",
            str(media_dir),
            "--backup-dir",
            str(tmp_path / "bk"),
            "--stages",
            "A",
            "--apply",
            "--json",
        ]
    )
    assert rc_app == 0
    sa_app = json.loads(capsys.readouterr().out)["stage_a"]
    assert sa_app["skipped_referenced"] == 1
    assert sa_app["skipped_media_verify_failed"] == 1
    assert sa_app["compacted"] == 0
    assert list(media_dir.iterdir()) == []
