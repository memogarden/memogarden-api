"""tests for scripts/dedupe_artifacts.py — content-identity artifact
dedupe (nightly self-heal).

Fixture DBs carry the real core.entity / soil.system_relation DDL
(subset — no FTS; the script must tolerate its absence). The script is
exercised as a black box via subprocess with -I, exactly as the nightly
automation will run it.

Scenarios:
  - content-equal group dedupe: winner selection, link preservation
    (drop double-links), link migration (unique links, provenance),
    meaning migration onto empty winner rows, supersede + duplicate_of
  - keep-rule: anchored edges > meanings > earliest created_at
  - non-interference: distinct-content artifacts untouched
  - stop conditions: meaning collisions make a group report-only
  - vacuous (image-only) groups excluded
  - scope: statements default filters non-statements
  - dry writes nothing; apply is idempotent on re-run
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / \
    "dedupe_artifacts.py"

_spec = importlib.util.spec_from_file_location("dedupe_artifacts", SCRIPT)
da = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(da)

CORE_DDL = """
CREATE TABLE IF NOT EXISTS entity (
    uuid TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    hash TEXT NOT NULL,
    previous_hash TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    group_id TEXT,
    superseded_by TEXT,
    superseded_at TEXT,
    derived_from TEXT,
    data JSON NOT NULL,
    FOREIGN KEY (group_id) REFERENCES entity(uuid),
    FOREIGN KEY (superseded_by) REFERENCES entity(uuid),
    FOREIGN KEY (derived_from) REFERENCES entity(uuid)
);
"""

SOIL_DDL = """
CREATE TABLE IF NOT EXISTS system_relation (
    uuid TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    source_type TEXT NOT NULL,
    target TEXT NOT NULL,
    target_type TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    evidence JSON,
    metadata JSON,
    UNIQUE(kind, source, target)
);
"""


def make_dbs(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    core = sqlite3.connect(data / "core.db")
    core.executescript(CORE_DDL)
    core.commit()
    core.close()
    soil = sqlite3.connect(data / "soil.db")
    soil.executescript(SOIL_DDL)
    soil.commit()
    soil.close()
    return data


def add_entity(core_path: Path, uuid_: str, type_: str, data: dict,
               created_at: str, hash_: str | None = None) -> None:
    now = created_at
    if hash_ is None:
        hash_ = da.compute_entity_hash(type_, created_at, now)
    conn = sqlite3.connect(core_path)
    conn.execute(
        "INSERT INTO entity (uuid, type, hash, previous_hash, version,"
        " created_at, updated_at, data) VALUES (?, ?, ?, NULL, 1, ?, ?, ?)",
        (uuid_, type_, hash_, created_at, now, json.dumps(data)))
    conn.commit()
    conn.close()


def add_artifact(core_path: Path, uuid_: str, content: str, doc_class,
                 created_at: str, meanings: dict | None = None,
                 label: str = "artifact.pdf", source_sha: str | None = None,
                 tables: list | None = None) -> dict:
    """tables: list of {fp, row_keys}; meanings: {(fp, rk): meaning}."""
    meanings = meanings or {}
    if tables is None:
        tables = [{"fp": "t1", "row_keys": ["r1", "r2", "r3"]}]
    tdata = []
    for t in tables:
        rows = []
        for rk in t["row_keys"]:
            rows.append({"row_key": rk,
                         "meaning": meanings.get((t["fp"], rk), "")})
        tdata.append({"table_fp": t["fp"], "rows": rows})
    data = {
        "label": label, "doc_class": doc_class, "content": content,
        "source": {"sha256": source_sha
                   or hashlib.sha256(content.encode()).hexdigest()},
        "tables": tdata,
    }
    add_entity(core_path, uuid_, "Artifact", data, created_at)
    return data


def add_tx(core_path: Path, uuid_: str, created_at: str) -> None:
    add_entity(core_path, uuid_, "Transaction",
               {"description": "tx", "amount": 1.0}, created_at)


def add_edge(soil_path: Path, kind: str, source: str, target: str,
             metadata: dict | None = None, created_at: int = 2500) -> str:
    uuid_ = f"soil_{source[:8]}-{abs(hash(target)) % 10**8:08d}"
    conn = sqlite3.connect(soil_path)
    conn.execute(
        "INSERT INTO system_relation (uuid, kind, source, source_type,"
        " target, target_type, created_at, evidence, metadata)"
        " VALUES (?, ?, ?, 'entity', ?, 'stmt_row', ?, NULL, ?)",
        (uuid_, kind, source, target, created_at,
         json.dumps(metadata) if metadata else None))
    conn.commit()
    conn.close()
    return uuid_


def add_rel(soil_path: Path, kind: str, source: str, target: str) -> None:
    conn = sqlite3.connect(soil_path)
    conn.execute(
        "INSERT INTO system_relation (uuid, kind, source, source_type,"
        " target, target_type, created_at) VALUES (?, ?, ?, 'entity', ?,"
        " 'entity', 2500)",
        (f"soil_{kind}-{source[:8]}", kind, source, target))
    conn.commit()
    conn.close()


def run_script(data: Path, out: Path, *extra: str):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--data-dir", str(data),
         "--out-dir", str(out), *extra],
        capture_output=True, text=True, timeout=120)


def load_plan(out: Path) -> list:
    run_dirs = sorted(p for p in out.iterdir() if p.is_dir())
    plan_file = run_dirs[-1] / "plan.jsonl"
    entries = []
    with open(plan_file, encoding="utf-8") as fh:
        for line in fh:
            e = json.loads(line)
            if "loser" in e:
                entries.append(e)
    return entries


def query(db_path: Path, sql: str, args: tuple = ()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return rows


WIN = "winner-0000-0000-0000-000000000001"
LOSE = "loser-00000-0000-0000-000000000002"
OTHER = "other-0000-0000-0000-000000000003"
TX1 = "tx1-0000-0000-0000-000000000001"
TX2 = "tx2-0000-0000-0000-000000000002"

CONTENT = "STATEMENT alpha=11393 rows are content-addressed "
CONTENT_B = "A completely different document body for the other artifact"


def seed_pair(data: Path):
    """Winner: earlier, 2 meanings. Loser: later, cloned content, 1
    meaning on a row the winner leaves empty; a unique edge (migrate)
    and a double-link edge (drop) from live txs."""
    core, soil = data / "core.db", data / "soil.db"
    add_artifact(core, WIN, CONTENT, "statement", "2026-11-27T04:00:00Z",
                 meanings={("t1", "r1"): "groceries",
                           ("t1", "r2"): "transport"},
                 label="stmt_202611.pdf")
    add_artifact(core, LOSE, CONTENT, "statement", "2026-12-09T16:04:19Z",
                 meanings={("t1", "r3"): "parking"},
                 label="stmt_nov.pdf",
                 source_sha="0" * 64)  # different file bytes
    add_artifact(core, OTHER, CONTENT_B, "statement",
                 "2026-11-28T00:00:00Z", label="other.pdf")
    for tx in (TX1, TX2):
        add_tx(core, tx, "2026-12-01T00:00:00Z")
    # TX1 already links the winner at r1; its manual link to the LOSE
    # twin is the DOUBLE-LINK case (drop).
    add_edge(soil, "reconciled_by", TX1,
             f"stmt_row:{WIN}#^t1:r1", {"match_method": "manual"})
    add_edge(soil, "reconciled_by", TX1,
             f"stmt_row:{LOSE}#^t1:r1", {"match_method": "manual"})
    # TX2 links the LOSE at r2 where the winner has NO edge (MIGRATE).
    add_edge(soil, "reconciled_by", TX2,
             f"stmt_row:{LOSE}#^t1:r2", {"match_method": "manual"})


def test_content_equal_group_dedupe(tmp_path):
    data = make_dbs(tmp_path)
    seed_pair(data)
    core, soil = data / "core.db", data / "soil.db"
    out = tmp_path / "out"

    result = run_script(data, out, "--apply", "--scope", "all")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ALL CHECKS PASSED" in result.stdout

    # winner selection: most meanings (2 vs 1) -> WIN wins despite being
    # earlier AND holding links
    loser_row = query(core, "SELECT * FROM entity WHERE uuid = ?", (LOSE,))
    assert loser_row[0]["superseded_by"] == WIN
    assert loser_row[0]["superseded_at"] is not None
    win_row = query(core, "SELECT * FROM entity WHERE uuid = ?", (WIN,))
    assert win_row[0]["superseded_by"] is None
    assert win_row[0]["version"] >= 2  # data update + supersede bumps

    # duplicate_of relation exists, id-unique
    rels = query(soil, "SELECT * FROM system_relation WHERE kind = "
                       "'duplicate_of' AND source = ?", (LOSE,))
    assert len(rels) == 1 and rels[0]["target"] == WIN

    # meaning migration: loser's r3 meaning copied onto the winner row
    wdata = json.loads(query(core, "SELECT data FROM entity WHERE uuid = ?",
                            (WIN,))[0]["data"])
    wmean = {(t["table_fp"], r["row_key"]): (r["meaning"] or "").strip()
             for t in wdata["tables"] for r in t["rows"]}
    assert wmean[("t1", "r1")] == "groceries"
    assert wmean[("t1", "r2")] == "transport"
    assert wmean[("t1", "r3")] == "parking"

    # double-link dropped: TX1 has exactly ONE reconciled_by (winner r1)
    tx1 = query(soil, "SELECT target, metadata FROM system_relation "
                      "WHERE kind = 'reconciled_by' AND source = ?", (TX1,))
    assert len(tx1) == 1
    assert tx1[0]["target"] == f"stmt_row:{WIN}#^t1:r1"

    # unique link migrated: TX2 now targets winner r2 with provenance
    tx2 = query(soil, "SELECT target, metadata FROM system_relation "
                      "WHERE kind = 'reconciled_by' AND source = ?", (TX2,))
    assert len(tx2) == 1
    assert tx2[0]["target"] == f"stmt_row:{WIN}#^t1:r2"
    meta = json.loads(tx2[0]["metadata"])
    assert meta["match_method"] == "manual"  # preserved
    assert meta["migrated_from_artifact"] == LOSE
    assert meta["migrated_from_edge"]

    # zero edges target the loser
    stale = query(soil, "SELECT COUNT(*) c FROM system_relation WHERE "
                        "target LIKE ?", (f"stmt_row:{LOSE}#%",))
    assert stale[0]["c"] == 0

    # rollback log written completely
    run_dirs = sorted(p for p in out.iterdir() if p.is_dir())
    rb = (run_dirs[-1] / "rollback-log.jsonl").read_text()
    assert LOSE in rb and TX2 in rb


def test_keep_rule_anchor_beats_meanings(tmp_path):
    data = make_dbs(tmp_path)
    core, soil = data / "core.db", data / "soil.db"
    out = tmp_path / "out"
    # anchor: fewer meanings, but holds an edge at an address (r4) that
    # NO other member has — that edge cannot be carried, so the copy
    # must win despite losing on meanings
    add_artifact(core, WIN, CONTENT, "statement", "2026-11-27T00:00:00Z",
                 meanings={("t1", "r1"): "a"},
                 tables=[{"fp": "t1", "row_keys": ["r1", "r2", "r4"]}],
                 label="w.pdf")
    add_artifact(core, LOSE, CONTENT, "statement", "2026-11-28T00:00:00Z",
                 meanings={("t1", "r1"): "a", ("t1", "r2"): "b"},
                 tables=[{"fp": "t1", "row_keys": ["r1", "r2"]}],
                 label="l.pdf")
    add_tx(core, TX1, "2026-12-01T00:00:00Z")
    add_edge(soil, "reconciled_by", TX1, f"stmt_row:{WIN}#^t1:r4")
    result = run_script(data, out, "--scope", "all")
    assert result.returncode == 0, result.stdout + result.stderr
    entries = load_plan(out)
    # WIN is anchored (r4 on nobody else) and must WIN
    assert len(entries) == 1
    assert entries[0]["loser"] == LOSE and entries[0]["winner"] == WIN


def test_keep_rule_meanings_then_created_at(tmp_path):
    data = make_dbs(tmp_path)
    core = data / "core.db"
    out = tmp_path / "out"
    # no edges anywhere: meanings decide; tie -> earliest created_at
    add_artifact(core, LOSE, CONTENT, "statement", "2026-11-27T00:00:00Z",
                 meanings={("t1", "r1"): "a"}, label="l.pdf")
    add_artifact(core, WIN, CONTENT, "statement", "2026-12-09T00:00:00Z",
                 meanings={("t1", "r1"): "a", ("t1", "r2"): "b"},
                 label="w.pdf")
    result = run_script(data, out, "--scope", "all")
    assert result.returncode == 0, result.stdout + result.stderr
    entries = load_plan(out)
    assert len(entries) == 1
    assert entries[0]["loser"] == LOSE
    assert entries[0]["winner"] == WIN
    assert entries[0]["reason"] == "most meanings"


def test_non_interference(tmp_path):
    data = make_dbs(tmp_path)
    seed_pair(data)
    core, soil = data / "core.db", data / "soil.db"
    out = tmp_path / "out"
    result = run_script(data, out, "--apply", "--scope", "all")
    assert result.returncode == 0, result.stdout + result.stderr
    # distinct-content artifact untouched
    other = query(core, "SELECT superseded_by, data FROM entity "
                        "WHERE uuid = ?", (OTHER,))
    assert other[0]["superseded_by"] is None
    assert json.loads(other[0]["data"])["label"] == "other.pdf"
    other_edges = query(soil, "SELECT COUNT(*) c FROM system_relation "
                              "WHERE target LIKE ?", (f"stmt_row:{OTHER}"
                                                     "#%",))
    assert other_edges[0]["c"] == 0


def test_meaning_collision_group_report_only(tmp_path):
    data = make_dbs(tmp_path)
    core = data / "core.db"
    out = tmp_path / "out"
    add_artifact(core, WIN, CONTENT, "statement", "2026-11-27T00:00:00Z",
                 meanings={("t1", "r1"): "winner-says-coffee"},
                 label="w.pdf")
    add_artifact(core, LOSE, CONTENT, "statement", "2026-12-09T00:00:00Z",
                 meanings={("t1", "r1"): "loser-says-taxi"}, label="l.pdf")
    result = run_script(data, out, "--scope", "all")
    assert result.returncode == 0, result.stdout + result.stderr
    assert load_plan(out) == []
    assert "meaning collision" in result.stdout
    # both copies stay live
    live = query(core, "SELECT COUNT(*) c FROM entity WHERE "
                       "superseded_by IS NULL")
    assert live[0]["c"] == 2


def test_vacuous_group_excluded(tmp_path):
    data = make_dbs(tmp_path)
    core = data / "core.db"
    out = tmp_path / "out"
    image_only = "<!-- image -->"
    add_artifact(core, WIN, image_only, "statement",
                 "2026-11-27T00:00:00Z", label="w.pdf")
    add_artifact(core, LOSE, image_only, "statement",
                 "2026-12-09T00:00:00Z", label="l.pdf")
    result = run_script(data, out, "--scope", "all")
    assert result.returncode == 0, result.stdout + result.stderr
    assert load_plan(out) == []
    assert "vacuous" in result.stdout


def test_scope_statements_filters_non_statements(tmp_path):
    data = make_dbs(tmp_path)
    core = data / "core.db"
    out = tmp_path / "out"
    add_artifact(core, WIN, CONTENT, "invoice", "2026-11-27T00:00:00Z",
                 meanings={("t1", "r1"): "a"}, label="w.pdf")
    add_artifact(core, LOSE, CONTENT, "invoice", "2026-12-09T00:00:00Z",
                 label="l.pdf")
    # statements scope (default): not planned
    result = run_script(data, out)
    assert result.returncode == 0, result.stdout + result.stderr
    assert load_plan(out) == []
    # all scope: planned
    result = run_script(data, out, "--scope", "all")
    assert result.returncode == 0, result.stdout + result.stderr
    entries = load_plan(out)
    assert len(entries) == 1 and entries[0]["loser"] == LOSE


def test_dry_writes_nothing(tmp_path):
    data = make_dbs(tmp_path)
    seed_pair(data)
    core, soil = data / "core.db", data / "soil.db"
    out = tmp_path / "out"
    before_core = core.read_bytes()
    before_soil = soil.read_bytes()
    result = run_script(data, out)
    assert result.returncode == 0, result.stdout + result.stderr
    assert core.read_bytes() == before_core
    assert soil.read_bytes() == before_soil
    # plan was still produced
    entries = load_plan(out)
    assert len(entries) == 1 and entries[0]["loser"] == LOSE
    # nothing superseded, no links touched
    superseded = query(core, "SELECT COUNT(*) c FROM entity WHERE "
                             "superseded_by IS NOT NULL")
    assert superseded[0]["c"] == 0
    edges = query(soil, "SELECT COUNT(*) c FROM system_relation")
    assert edges[0]["c"] == 3


def test_apply_is_idempotent(tmp_path):
    data = make_dbs(tmp_path)
    seed_pair(data)
    core, soil = data / "core.db", data / "soil.db"
    out = tmp_path / "out"
    first = run_script(data, out, "--apply", "--scope", "all")
    assert first.returncode == 0, first.stdout + first.stderr
    snap_edges = query(soil, "SELECT uuid, kind, source, target "
                             "FROM system_relation ORDER BY uuid")
    snap_entities = query(core, "SELECT uuid, superseded_by, hash, "
                                "version FROM entity ORDER BY uuid")
    second = run_script(data, out, "--apply", "--scope", "all")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "nothing to do" in second.stdout
    assert "ALL CHECKS PASSED" in second.stdout
    assert query(soil, "SELECT uuid, kind, source, target FROM "
                       "system_relation ORDER BY uuid") == snap_edges
    assert query(core, "SELECT uuid, superseded_by, hash, version FROM "
                       "entity ORDER BY uuid") == snap_entities


def test_resume_safe_midrun_state(tmp_path):
    """Artifacts already superseded before planning are out of scope
    (grouping only sees live artifacts); their edges are left for the
    owner of the supersession. The live pair still dedupes cleanly, and
    pre-existing duplicate_of relations are not duplicated."""
    data = make_dbs(tmp_path)
    seed_pair(data)
    core, soil = data / "core.db", data / "soil.db"
    out = tmp_path / "out"
    # a THIRD copy of the content was already superseded by WIN (e.g. by
    # an interrupted earlier run), and its unique edge is still on it
    stale_copy = "stale000-0000-0000-0000-000000000009"
    add_artifact(core, stale_copy, CONTENT, "statement",
                 "2026-12-08T00:00:00Z", label="stale.pdf")
    add_rel(soil, "duplicate_of", stale_copy, WIN)
    conn = sqlite3.connect(core)
    conn.execute("UPDATE entity SET superseded_by = ?, version = 2 "
                 "WHERE uuid = ?", (WIN, stale_copy))
    conn.commit()
    conn.close()
    add_tx(core, "tx3-0000-0000-0000-000000000003",
           "2026-12-02T00:00:00Z")
    add_edge(soil, "reconciled_by", "tx3-0000-0000-0000-000000000003",
             f"stmt_row:{stale_copy}#^t1:r2")
    # live pair pre-linked relation on the loser (race window): not
    # duplicated
    add_rel(soil, "duplicate_of", LOSE, WIN)
    result = run_script(data, out, "--apply", "--scope", "all")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ALL CHECKS PASSED" in result.stdout
    # stale copy untouched (still superseded, edge still on it, single
    # duplicate_of)
    stale = query(core, "SELECT superseded_by FROM entity WHERE "
                        "uuid = ?", (stale_copy,))
    assert stale[0]["superseded_by"] == WIN
    stale_edges = query(soil, "SELECT COUNT(*) c FROM system_relation "
                              "WHERE target LIKE ?",
                        (f"stmt_row:{stale_copy}#%",))
    assert stale_edges[0]["c"] == 1
    stale_rels = query(soil, "SELECT COUNT(*) c FROM system_relation "
                             "WHERE kind = 'duplicate_of' AND source = ?",
                       (stale_copy,))
    assert stale_rels[0]["c"] == 1
    # live pair: loser superseded, TX2 migrated, loser rel not duplicated
    loser = query(core, "SELECT superseded_by FROM entity WHERE "
                        "uuid = ?", (LOSE,))
    assert loser[0]["superseded_by"] == WIN
    tx2 = query(soil, "SELECT target FROM system_relation WHERE "
                      "source = ?", (TX2,))
    assert len(tx2) == 1
    assert tx2[0]["target"] == f"stmt_row:{WIN}#^t1:r2"
    rels = query(soil, "SELECT COUNT(*) c FROM system_relation WHERE "
                       "kind = 'duplicate_of' AND source = ?", (LOSE,))
    assert rels[0]["c"] == 1
