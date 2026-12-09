#!/usr/bin/env python3
"""Content-identity artifact dedupe (nightly self-heal; dry plan by
default, `--apply` performs the sanctioned supersede path).

Promoted from the 2026-12-09/10 maintenance runs
(~/.cache/memogarden-meaning-pass/dedupe/{group2,apply2,verify2}.py and
dedupe-run3/{plan3,apply3,verify3}.py) after re-ingestion kept creating
content-identical artifact copies faster than manual passes could clear
them. Same method, parameterized and re-runnable:

GROUPING (read-only)
  Live Artifact entities (superseded_by IS NULL), within --scope
  (default: doc_class = 'statement'; 'all' = every artifact), are
  grouped by exact data.content equality (sha256 of the content
  string), regardless of source sha256 — extraction is deterministic
  in the content, so identical content means identical extraction
  tables (same table_fp / row_key addresses). Two report-only classes:
    - vacuous groups: identical content that carries zero alphanumeric
      text after stripping image markers (image-only scans — equality
      proves nothing about document identity; needs vision, not this
      script)
    - stale-extraction groups: same source sha256, different content
      (the PDF is the same document but extraction differs — the
      operator ruling covers identical documents, not extraction
      variants)

KEEP-RULE per group (the pinned rule, edges > meanings > earliest
created_at):
  1. a copy holding a stmt_row edge (reconciled_by / explained_by)
     whose address exists on NO other member is ANCHORED — its links
     cannot be carried, so it must win; two anchored copies make the
     group report-only (unresolvable here)
  2. most row `meaning`s set
  3. earliest created_at
  tie-break: shortest label, then uuid asc (deterministic)

  Note edges that CAN be carried (same-address twin on the winner) do
  NOT anchor — they are planned as migrations. This is what let the
  2026-12-09 trio resolve to 1955daeb (most meanings + earliest) even
  though a rival copy held 15 edges.

STOP conditions (group becomes report-only, no plan entry):
  - doc_class disagreement among members
  - two anchored copies
  - a loser edge whose address has no winner row (non-migratable)
  - a meaning collision: same address, DIFFERENT meaning strings on
    loser and winner (identical strings are fine)
  - a loser meaning at an address the winner lacks

APPLY (per loser, meanings -> edges -> duplicate_of -> supersede)
  1. meanings: a loser meaning at an address whose winner row is
     empty is copied over (one data update + hash bump on the winner);
     recomputed from LIVE state at apply time.
  2. edges, the re-ingestion rules (operator manual links landed on
     the fresh copy's rows must survive):
       - twin edge to the winner's SAME stmt_row address already
         exists -> DROP the loser-side edge (double-link fix)
       - no twin -> MIGRATE: create the winner-side twin (kind /
         source / source_type / target_type / created_at / evidence
         preserved; metadata gains migrated_from_edge,
         migrated_from_artifact, dedupe_run provenance), then
         raw-DELETE the loser-side edge — the same raw-DELETE the
         API's handle_unreconcile uses (no Soil delete helper yet).
         Twin existence is re-checked at apply time: a twin that
         appeared since planning demotes the entry to a drop.
  3. duplicate_of relation loser -> winner (UNIQUE(kind, source,
     target) makes it idempotent).
  4. supersede the loser (superseded_by/at set, hash chain advanced
     exactly like Core's entity.supersede — RFC-008 v1.3 path).

SAFETY
  - rollback log written COMPLETELY before the first write (full prior
    rows: loser entity + data, winner data, every edge scheduled for
    deletion), into a timestamped run dir so re-runs never overwrite a
    prior run's log.
  - resume-safe: an already-present duplicate_of, an already-deleted
    edge, an already-copied meaning are each skipped with a reason; a
    loser already superseded BY THE PLANNED winner still gets its
    remaining edges/meanings/relation finished (supersede skipped) so a
    crash mid-run self-heals on the next run; a loser superseded by a
    DIFFERENT entity is left alone. Re-running --apply to fixpoint is a
    no-op.
  - post-apply verification (exit 1 on failure): losers superseded +
    linked, zero edges targeting losers, edge arithmetic floor
    (current reconciled_by >= pre - drops), migrated twins present
    with provenance, winner meaning/edge counts = prior + migrated,
    zero transactions linked to both a winner and its loser, zero
    live in-scope content-equal groups.
  - entity_fts: the AU trigger re-indexes every entity UPDATE. If the
    fts table exists its triggers are ensured (idempotent DDL); a
    missing fts table is left to Core's ensured open (create + legacy
    backfill), which self-corrects the index.

STDLIB ONLY — runs with plain python3 against MEMOGARDEN_DATA_DIR (or
--data-dir); no venv, no project imports. Rollback logs are plain
JSONL; every prior row recorded is sufficient to undo the run by hand.

Usage:
  python3 scripts/dedupe_artifacts.py                 # dry plan
  python3 scripts/dedupe_artifacts.py --apply         # apply + verify
  python3 scripts/dedupe_artifacts.py --apply --scope all
  python3 scripts/dedupe_artifacts.py --data-dir DIR --out-dir DIR
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid as uuid_lib
from collections import defaultdict
from datetime import datetime, timezone
from urllib.request import pathname2url

# --- soil/core constants (ported from memogarden-system / memogarden-utils)
SOIL_UUID_PREFIX = "soil_"
DAY_EPOCH = datetime(2020, 1, 1, tzinfo=timezone.utc)
RELATION_KIND = "duplicate_of"
EDGE_KINDS = ("reconciled_by", "explained_by")
STMT_ROW_RE = re.compile(r"^stmt_row:([^#]+)#\^([^:]+):(.+)$")
IMAGE_MARKER_RE = re.compile(r"<!--.*?-->", re.S)
ALNUM_RE = re.compile(r"[0-9A-Za-z]")

DEFAULT_DATA_DIR = os.environ.get("MEMOGARDEN_DATA_DIR") or os.path.expanduser(
    "~/.local/share/memogarden")

ENTITY_FTS_DDL = (
    """
    CREATE TRIGGER IF NOT EXISTS entity_fts_ai AFTER INSERT ON entity BEGIN
        INSERT INTO entity_fts(rowid, data) VALUES (NEW.rowid, NEW.data);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS entity_fts_au AFTER UPDATE ON entity BEGIN
        INSERT INTO entity_fts(entity_fts, rowid, data)
        VALUES ('delete', OLD.rowid, OLD.data);
        INSERT INTO entity_fts(rowid, data) VALUES (NEW.rowid, NEW.data);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS entity_fts_ad AFTER DELETE ON entity BEGIN
        INSERT INTO entity_fts(entity_fts, rowid, data)
        VALUES ('delete', OLD.rowid, OLD.data);
    END
    """,
)


# ---------------------------------------------------------------------------
# small ports of system helpers (stdlib-only, faithful)
# ---------------------------------------------------------------------------

def isodatetime_now() -> str:
    """utils.isodatetime.now(): ISO 8601 UTC with Z suffix."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def current_day() -> int:
    """system.soil.current_day(): days since 2020-01-01 UTC."""
    return (datetime.now(timezone.utc) - DAY_EPOCH).days


def generate_soil_uuid() -> str:
    """system.soil.generate_soil_uuid()."""
    return f"{SOIL_UUID_PREFIX}{uuid_lib.uuid4()}"


def compute_entity_hash(entity_type, created_at, updated_at, group_id=None,
                        derived_from=None, superseded_by=None,
                        superseded_at=None, previous_hash=None) -> str:
    """utils.hash_chain.compute_entity_hash (exact port)."""
    hash_input = (
        f"type:{entity_type}|"
        f"created_at:{created_at}|"
        f"updated_at:{updated_at}|"
        f"group_id:{group_id or ''}|"
        f"derived_from:{derived_from or ''}|"
        f"superseded_by:{superseded_by or ''}|"
        f"superseded_at:{superseded_at or ''}|"
        f"previous_hash:{previous_hash or ''}"
    )
    return hashlib.sha256(hash_input.encode()).hexdigest()


def open_db(db_path: str, readonly: bool) -> sqlite3.Connection:
    """Open a memogarden layer DB. Read-only uses URI mode=ro +
    query_only; write connections get busy_timeout + FK enforcement like
    Core's own connections.

    A ro open can fail on a WAL-mode DB with missing/unrecovered
    sidecars (e.g. a cold backup copy, a hot rollback journal): retry
    as a plain rw connection so SQLite can recover — safe, because the
    ro path only exists in dry mode where the script issues no writes
    of its own."""
    path = os.path.abspath(db_path)
    if readonly:
        uri = "file:" + pathname2url(path) + "?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except sqlite3.OperationalError:
            conn = sqlite3.connect(path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
    else:
        conn = sqlite3.connect(path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_entity_fts_triggers(conn: sqlite3.Connection) -> None:
    """Ensure the entity_fts AU/AI/AD triggers exist when the index table
    exists (Core ensures the same idempotent DDL on every open). When the
    table is missing, do nothing — Core's next open creates it with the
    legacy backfill, which self-corrects."""
    have_entity = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'entity'").fetchone()
    if have_entity is None:
        return
    have_fts = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'entity_fts'").fetchone()
    if have_fts is None:
        return
    for ddl in ENTITY_FTS_DDL:
        conn.execute(ddl)


# ---------------------------------------------------------------------------
# DB access helpers
# ---------------------------------------------------------------------------

def load_live_artifacts(core: sqlite3.Connection, scope: str) -> dict:
    """Live Artifact entities -> {uuid: artifact dict} (scope-filtered)."""
    artifacts = {}
    for r in core.execute(
        "SELECT uuid, created_at, data FROM entity "
        "WHERE type = 'Artifact' AND superseded_by IS NULL"
    ):
        try:
            data = json.loads(r["data"])
        except Exception:
            data = {}
        doc_class = data.get("doc_class")
        if scope == "statements" and doc_class != "statement":
            continue
        rows, meanings = set(), {}
        for t in data.get("tables") or []:
            fp = t.get("table_fp")
            for row in t.get("rows") or []:
                a = (fp, row.get("row_key"))
                rows.add(a)
                m = (row.get("meaning") or "").strip()
                if m:
                    meanings[a] = m
        content = data.get("content") or ""
        artifacts[r["uuid"]] = {
            "uuid": r["uuid"],
            "created_at": r["created_at"],
            "label": data.get("label") or "",
            "doc_class": doc_class,
            "sha256": (data.get("source") or {}).get("sha256")
                      or data.get("sha256"),
            "content_hash": hashlib.sha256(
                content.encode("utf-8")).hexdigest(),
            "alpha": len(ALNUM_RE.findall(
                IMAGE_MARKER_RE.sub("", content))),
            "meaning_addrs": meanings,
            "row_addrs": rows,
        }
    return artifacts


def load_stmt_row_edges(soil: sqlite3.Connection) -> dict:
    """stmt_row-targeted reconciled_by/explained_by edges keyed by the
    target artifact's uuid."""
    edges_by_artifact = defaultdict(list)
    placeholders = ",".join("?" for _ in EDGE_KINDS)
    for r in soil.execute(
        f"SELECT uuid, kind, source, source_type, target, target_type, "
        f"created_at, evidence, metadata FROM system_relation "
        f"WHERE kind IN ({placeholders})",
        tuple(EDGE_KINDS),
    ):
        m = STMT_ROW_RE.match(r["target"] or "")
        if m:
            edges_by_artifact[m.group(1)].append({
                "uuid": r["uuid"], "kind": r["kind"],
                "source": r["source"], "source_type": r["source_type"],
                "target": r["target"], "target_type": r["target_type"],
                "created_at": r["created_at"], "evidence": r["evidence"],
                "metadata": r["metadata"],
                "addr": (m.group(2), m.group(3)),
            })
    return dict(edges_by_artifact)


# ---------------------------------------------------------------------------
# Phase 1 — group (read-only)
# ---------------------------------------------------------------------------

def winner_reason(winner: dict, group: list) -> str:
    max_m = max(len(a["meaning_addrs"]) for a in group)
    if len(winner["meaning_addrs"]) == max_m and max_m > 0:
        earliest = min(a["created_at"] for a in group if a["created_at"])
        if winner["created_at"] == earliest:
            return "most meanings + earliest created_at"
        return "most meanings"
    return "earliest created_at"


def select_winner(group: list, edges_by_artifact: dict):
    """Keep-rule: anchored edges > meanings > earliest created_at.

    Returns (winner or None, stop-or-None)."""
    anchored = []
    for a in group:
        others_addrs = set()
        for b in group:
            if b["uuid"] != a["uuid"]:
                others_addrs |= b["row_addrs"]
        for e in edges_by_artifact.get(a["uuid"], []):
            if e["addr"] not in others_addrs:
                anchored.append(a["uuid"])
                break
    if len(anchored) > 1:
        return None, (f"{len(anchored)} anchored copies: "
                      + ", ".join(u[:13] for u in anchored))
    if len(anchored) == 1:
        return next(a for a in group if a["uuid"] == anchored[0]), None
    ranked = sorted(group, key=lambda a: (
        -len(a["meaning_addrs"]),
        a["created_at"] or "9999",
        len(a["label"]),
        a["uuid"],
    ))
    return ranked[0], None


def build_plan(artifacts: dict, edges_by_artifact: dict) -> tuple:
    """Group + stop checks + edge classification.

    Returns (plan_entries, report_groups, stale_lines, summary)."""
    by_content = defaultdict(list)
    for a in artifacts.values():
        by_content[a["content_hash"]].append(a)
    content_groups = {k: v for k, v in by_content.items() if len(v) > 1}

    by_sha = defaultdict(list)
    for a in artifacts.values():
        if a["sha256"]:
            by_sha[a["sha256"]].append(a)
    stale_groups = {}
    for sha, g in by_sha.items():
        if len(g) > 1 and len({a["content_hash"] for a in g}) > 1:
            stale_groups[sha] = g

    plan_entries, report_groups = [], []
    excluded_vacuous = stopped_groups = 0

    for ch, g in sorted(content_groups.items()):
        dcs = sorted({str(a["doc_class"]) for a in g})
        members_line = [{
            "uuid": a["uuid"], "label": a["label"],
            "doc_class": a["doc_class"], "sha256": a["sha256"],
            "created_at": a["created_at"],
            "meanings": len(a["meaning_addrs"]),
            "edges": len(edges_by_artifact.get(a["uuid"], [])),
        } for a in g]
        if all(a["alpha"] == 0 for a in g):
            excluded_vacuous += 1
            report_groups.append({
                "kind": "content_equal", "key": ch,
                "excluded": "vacuous_content_no_alnum",
                "members": members_line, "doc_classes": dcs,
            })
            continue
        winner, anchor_stop = select_winner(g, edges_by_artifact)
        group_line = {
            "kind": "content_equal", "key": ch, "members": members_line,
            "winner": winner["uuid"] if winner else None,
            "doc_classes": dcs,
        }
        stops = []
        if anchor_stop:
            stops.append(anchor_stop)
        if len(dcs) > 1:
            stops.append(f"doc_class disagreement: {dcs}")
        if winner is not None:
            w = winner
            for a in g:
                if a["uuid"] == w["uuid"]:
                    continue
                for addr, m in a["meaning_addrs"].items():
                    if addr not in w["row_addrs"]:
                        stops.append(f"unmigratable meaning loser "
                                     f"{a['uuid'][:13]} at {addr}")
                    elif addr in w["meaning_addrs"] \
                            and w["meaning_addrs"][addr] != m:
                        stops.append(f"meaning collision loser "
                                     f"{a['uuid'][:13]} at {addr}")
                for e in edges_by_artifact.get(a["uuid"], []):
                    if e["addr"] not in w["row_addrs"]:
                        stops.append(f"non-migratable edge loser "
                                     f"{a['uuid'][:13]} {e['uuid'][:20]}")
        if stops:
            stopped_groups += 1
            group_line["stop"] = "; ".join(sorted(set(stops)))
            report_groups.append(group_line)
            continue

        w_targets = {e["target"]
                     for e in edges_by_artifact.get(winner["uuid"], [])}
        for a in g:
            if a["uuid"] == winner["uuid"]:
                continue
            mig_meanings = [addr for addr in a["meaning_addrs"]
                            if addr in winner["row_addrs"]
                            and addr not in winner["meaning_addrs"]]
            edges_mig, edges_drop = [], []
            for e in edges_by_artifact.get(a["uuid"], []):
                twin = (f"stmt_row:{winner['uuid']}"
                        f"#^{e['addr'][0]}:{e['addr'][1]}")
                if twin in w_targets:
                    edges_drop.append({
                        "uuid": e["uuid"], "old_target": e["target"],
                        "twin_target": twin,
                    })
                else:
                    edges_mig.append({
                        "uuid": e["uuid"], "kind": e["kind"],
                        "source": e["source"],
                        "source_type": e["source_type"],
                        "old_target": e["target"], "new_target": twin,
                        "target_type": e["target_type"],
                    })
            plan_entries.append({
                "group_kind": "content_equal", "group_key": ch,
                "loser": a["uuid"], "loser_label": a["label"],
                "winner": winner["uuid"], "winner_label": winner["label"],
                "reason": winner_reason(winner, g),
                "meanings_to_migrate": len(mig_meanings),
                "meaning_collisions": 0, "meanings_unmigratable": 0,
                "edges_on_loser": len(edges_by_artifact.get(a["uuid"], [])),
                "edges_to_migrate": edges_mig,
                "edges_to_drop": edges_drop,
                "copies_in_group": len(g),
            })
        report_groups.append(group_line)

    stale_lines = [{
        "kind": "stale_extraction", "key": sha, "report_only": True,
        "members": [{
            "uuid": a["uuid"], "label": a["label"],
            "content_hash": a["content_hash"],
            "created_at": a["created_at"],
        } for a in g],
    } for sha, g in sorted(stale_groups.items())]

    summary = {
        "scope": None,  # filled by caller
        "live_artifacts": len(artifacts),
        "content_groups": len(content_groups),
        "content_groups_excluded_vacuous": excluded_vacuous,
        "content_groups_stopped": stopped_groups,
        "stale_groups_report_only": len(stale_groups),
        "losers": len(plan_entries),
        "meaning_migrations": sum(e["meanings_to_migrate"]
                                  for e in plan_entries),
        "edge_migrations": sum(len(e["edges_to_migrate"])
                               for e in plan_entries),
        "edge_drops": sum(len(e["edges_to_drop"]) for e in plan_entries),
        "losers_with_edges": sum(1 for e in plan_entries
                                 if e["edges_on_loser"]),
        "stop": [],
    }
    return plan_entries, report_groups, stale_lines, summary


# ---------------------------------------------------------------------------
# Phase 2 — apply (writes)
# ---------------------------------------------------------------------------

def read_prior_states(core, soil, entries):
    """Full prior rows for the rollback log (loser entity + data, winner
    data, every edge scheduled for deletion, duplicate_of existence)."""
    prior = {}
    for e in entries:
        loser, winner = e["loser"], e["winner"]
        row = core.execute(
            "SELECT type, superseded_by, superseded_at, hash,"
            " previous_hash, version, updated_at, data"
            " FROM entity WHERE uuid = ?", (loser,)).fetchone()
        prior[loser] = {"missing": True} if row is None else {
            "loser_entity": {k: row[k] for k in
                             ("type", "superseded_by", "superseded_at",
                              "hash", "previous_hash", "version",
                              "updated_at")},
            "loser_data": json.loads(row["data"]) if row["data"] else {},
        }
        wrow = core.execute(
            "SELECT hash, version, updated_at, data FROM entity"
            " WHERE uuid = ?", (winner,)).fetchone()
        if not prior[loser].get("missing") and wrow is not None:
            prior[loser]["winner_entity"] = {
                k: wrow[k] for k in ("hash", "version", "updated_at")}
            prior[loser]["winner_data"] = (
                json.loads(wrow["data"]) if wrow["data"] else {})
    edge_uuids = set()
    for e in entries:
        for x in e.get("edges_to_migrate") or []:
            edge_uuids.add(x["uuid"])
        for x in e.get("edges_to_drop") or []:
            edge_uuids.add(x["uuid"])
    edge_rows = {}
    for u in edge_uuids:
        r = soil.execute(
            "SELECT uuid, kind, source, source_type, target,"
            " target_type, created_at, evidence, metadata"
            " FROM system_relation WHERE uuid = ?", (u,)).fetchone()
        edge_rows[u] = (
            {k: r[k] for k in ("uuid", "kind", "source", "source_type",
                               "target", "target_type", "created_at",
                               "evidence", "metadata")}
            if r else None)
    for e in entries:
        p = prior.get(e["loser"])
        if p is None:
            continue
        p["edge_rows"] = edge_rows
        rel = soil.execute(
            "SELECT uuid FROM system_relation WHERE kind = ? "
            "AND source = ? AND target = ?",
            (RELATION_KIND, e["loser"], e["winner"])).fetchone()
        p["duplicate_of_relation_uuid"] = rel["uuid"] if rel else None
    return prior


def write_rollback_log(path, entries, prior):
    """Complete rollback log BEFORE any write."""
    with open(path, "w", encoding="utf-8") as fh:
        for e in entries:
            p = prior.get(e["loser"], {})
            fh.write(json.dumps({
                "step": "supersede_loser",
                "loser": e["loser"], "winner": e["winner"],
                "prior_state": {
                    "loser_entity": p.get("loser_entity"),
                    "loser_data": p.get("loser_data"),
                    "winner_entity": p.get("winner_entity"),
                },
            }, ensure_ascii=False) + "\n")
            fh.write(json.dumps({
                "step": "create_duplicate_of_relation",
                "loser": e["loser"], "winner": e["winner"],
                "prior_state": {
                    "relation_existed":
                        p.get("duplicate_of_relation_uuid") is not None,
                },
            }, ensure_ascii=False) + "\n")
            for em in e.get("edges_to_migrate") or []:
                fh.write(json.dumps({
                    "step": "migrate_edge",
                    "loser": e["loser"], "winner": e["winner"],
                    "edge_uuid": em["uuid"],
                    "old_target": em["old_target"],
                    "new_target": em["new_target"],
                    "prior_state": {
                        "edge_row": (p.get("edge_rows") or {})
                        .get(em["uuid"]),
                    },
                }, ensure_ascii=False) + "\n")
            for ed in e.get("edges_to_drop") or []:
                fh.write(json.dumps({
                    "step": "drop_edge",
                    "loser": e["loser"], "winner": e["winner"],
                    "edge_uuid": ed["uuid"],
                    "old_target": ed["old_target"],
                    "twin_target": ed["twin_target"],
                    "prior_state": {
                        "edge_row": (p.get("edge_rows") or {})
                        .get(ed["uuid"]),
                    },
                }, ensure_ascii=False) + "\n")
            if p.get("loser_data"):
                has_meanings = any(
                    (r.get("meaning") or "").strip()
                    for t in p["loser_data"].get("tables") or []
                    for r in (t.get("rows") or []))
                if has_meanings:
                    fh.write(json.dumps({
                        "step": "migrate_meanings_to_winner",
                        "loser": e["loser"], "winner": e["winner"],
                        "prior_state": {"winner_data":
                                        p.get("winner_data")},
                    }, ensure_ascii=False) + "\n")


def core_update_data(conn, entity_id, data):
    """Core entity.update_data port (data + updated_at, then hash chain
    bump via update_hash semantics)."""
    new_data = json.dumps(data)
    now = isodatetime_now()
    conn.execute(
        "UPDATE entity SET data = ?, updated_at = ? WHERE uuid = ?",
        (new_data, now, entity_id))
    core_update_hash(conn, entity_id)


def core_update_hash(conn, entity_id):
    """Core entity.update_hash port."""
    row = conn.execute(
        "SELECT type, hash, created_at, group_id, derived_from,"
        " superseded_by, superseded_at FROM entity WHERE uuid = ?",
        (entity_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"entity {entity_id} not found")
    now = isodatetime_now()
    new_hash = compute_entity_hash(
        entity_type=row["type"],
        created_at=row["created_at"],
        updated_at=now,
        group_id=row["group_id"],
        derived_from=row["derived_from"],
        superseded_by=row["superseded_by"],
        superseded_at=row["superseded_at"],
        previous_hash=row["hash"],
    )
    conn.execute(
        "UPDATE entity SET hash = ?, previous_hash = ?,"
        " version = version + 1, updated_at = ? WHERE uuid = ?",
        (new_hash, row["hash"], now, entity_id))


def core_supersede(conn, old_id, new_id):
    """Core entity.supersede port (RFC-008 v1.3 hash chain)."""
    row = conn.execute(
        "SELECT type, hash, version, created_at, group_id, derived_from"
        " FROM entity WHERE uuid = ?", (old_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"entity {old_id} not found")
    now = isodatetime_now()
    new_hash = compute_entity_hash(
        entity_type=row["type"],
        created_at=row["created_at"],
        updated_at=now,
        group_id=row["group_id"],
        derived_from=row["derived_from"],
        superseded_by=new_id,
        superseded_at=now,
        previous_hash=row["hash"],
    )
    conn.execute(
        "UPDATE entity SET superseded_by = ?, superseded_at = ?,"
        " updated_at = ?, hash = ?, previous_hash = ?,"
        " version = version + 1 WHERE uuid = ?",
        (new_id, now, now, new_hash, row["hash"], old_id))


def soil_create_relation(conn, kind, source, source_type, target,
                         target_type, created_at, evidence=None,
                         metadata=None):
    """system.soil create_relation port (json serialization + INSERT)."""
    conn.execute(
        "INSERT INTO system_relation (uuid, kind, source, source_type,"
        " target, target_type, created_at, evidence, metadata)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (generate_soil_uuid(), kind, source, source_type, target,
         target_type, created_at,
         json.dumps(evidence) if evidence else None,
         json.dumps(metadata) if metadata else None))


def apply_plan(core, soil, entries, prior, run_tag, dry):
    """Apply per loser: meanings -> edges -> duplicate_of -> supersede.
    Resume-safe: every already-done step is skipped WITH a reason."""
    stats = {"meaning_migrated": 0, "edges_migrated": 0,
             "edges_dropped": 0, "edges_demoted_to_drop": 0,
             "relations": 0, "superseded": 0, "skipped": 0, "failed": 0}
    apply_log = []

    def log(entry):
        apply_log.append(entry)

    # winner-side targets for twin re-checks (per winner, live)
    w_targets_cache = {}
    if not dry:
        for e in entries:
            w = e["winner"]
            if w not in w_targets_cache:
                w_targets_cache[w] = {
                    r["target"] for r in soil.execute(
                        "SELECT target FROM system_relation WHERE kind "
                        "IN ('reconciled_by','explained_by') AND target "
                        "LIKE ?", (f"stmt_row:{w}#%",))
                }

    for e in entries:
        loser, winner = e["loser"], e["winner"]
        base = {"loser": loser, "winner": winner,
                "group_kind": e["group_kind"]}
        p = prior.get(loser, {})

        if p.get("missing"):
            stats["skipped"] += 1
            log({**base, "ok": False, "skip": "loser entity not found"})
            continue
        sup_by = p["loser_entity"]["superseded_by"]
        if sup_by and sup_by != winner:
            stats["skipped"] += 1
            log({**base, "ok": True, "skip":
                 f"loser superseded by another entity: {sup_by}"})
            continue
        resumed = bool(sup_by)  # superseded by OUR winner: finish the
        # remaining cleanup (edges/meanings/relation), skip supersede

        # -- 1. meanings (recomputed from live state) --
        try:
            lrow = core.execute(
                "SELECT data FROM entity WHERE uuid = ?",
                (loser,)).fetchone()
            wrow = core.execute(
                "SELECT data FROM entity WHERE uuid = ?",
                (winner,)).fetchone()
            ldata = json.loads(lrow[0]) if lrow and lrow[0] else {}
            wdata = json.loads(wrow[0]) if wrow and wrow[0] else {}
            winner_rows = {}
            for t in wdata.get("tables") or []:
                fp = t.get("table_fp")
                for r in t.get("rows") or []:
                    winner_rows[(fp, r.get("row_key"))] = r
            changed = False
            for t in ldata.get("tables") or []:
                fp = t.get("table_fp")
                for r in t.get("rows") or []:
                    m = (r.get("meaning") or "").strip()
                    if not m:
                        continue
                    wr = winner_rows.get((fp, r.get("row_key")))
                    if wr is None:
                        log({**base, "ok": False, "skip":
                             f"meaning at {fp}#{r.get('row_key')}: no "
                             f"same-address winner row (left on loser)"})
                        continue
                    if (wr.get("meaning") or "").strip():
                        continue
                    wr["meaning"] = m
                    changed = True
                    stats["meaning_migrated"] += 1
                    log({**base, "ok": True, "step": "migrate_meaning",
                         "table_fp": fp, "row_key": r.get("row_key"),
                         "meaning": m, "dry": dry})
            if changed and not dry:
                core_update_data(core, winner, wdata)
        except (sqlite3.Error, json.JSONDecodeError, RuntimeError) as exc:
            stats["failed"] += 1
            log({**base, "ok": False, "step": "migrate_meanings",
                 "error": str(exc)})
            continue

        # -- 2. edges --
        w_targets = w_targets_cache.get(winner, set())
        for em in e.get("edges_to_migrate") or []:
            old_row = (p.get("edge_rows") or {}).get(em["uuid"])
            if old_row is None:
                stats["skipped"] += 1
                log({**base, "ok": True, "step": "migrate_edge",
                     "skip": "old edge row absent (already handled?)",
                     "edge_uuid": em["uuid"]})
                continue
            if not dry and em["new_target"] in w_targets:
                stats["edges_demoted_to_drop"] += 1
                log({**base, "ok": True, "step": "demote_to_drop",
                     "edge_uuid": em["uuid"],
                     "twin_target": em["new_target"], "dry": False})
                soil.execute("BEGIN IMMEDIATE")
                soil.execute(
                    "DELETE FROM system_relation WHERE uuid = ?",
                    (em["uuid"],))
                soil.execute("COMMIT")
                stats["edges_dropped"] += 1
                continue
            meta = {}
            if old_row["metadata"]:
                try:
                    meta = json.loads(old_row["metadata"])
                except Exception:
                    meta = {"legacy": old_row["metadata"]}
            meta.update({
                "migrated_from_edge": em["uuid"],
                "migrated_from_artifact": loser,
                "dedupe_run": run_tag,
            })
            if not dry:
                soil.execute("BEGIN IMMEDIATE")
                try:
                    soil.execute(
                        "INSERT INTO system_relation (uuid, kind, source,"
                        " source_type, target, target_type, created_at,"
                        " evidence, metadata) VALUES (?, ?, ?, ?, ?, ?, ?,"
                        " ?, ?)",
                        (generate_soil_uuid(), old_row["kind"],
                         old_row["source"], old_row["source_type"],
                         em["new_target"], old_row["target_type"],
                         old_row["created_at"], old_row["evidence"],
                         json.dumps(meta)))
                    soil.execute(
                        "DELETE FROM system_relation WHERE uuid = ?",
                        (em["uuid"],))
                    soil.execute("COMMIT")
                except sqlite3.Error:
                    soil.execute("ROLLBACK")
                    raise
                stats["edges_migrated"] += 1
                log({**base, "ok": True, "step": "migrate_edge",
                     "old_edge": em["uuid"],
                     "new_target": em["new_target"], "dry": False})
            else:
                log({**base, "ok": True, "step": "migrate_edge",
                     "old_edge": em["uuid"],
                     "new_target": em["new_target"], "dry": True})
        for ed in e.get("edges_to_drop") or []:
            old_row = (p.get("edge_rows") or {}).get(ed["uuid"])
            if old_row is None:
                stats["skipped"] += 1
                log({**base, "ok": True, "step": "drop_edge",
                     "skip": "edge row absent (already dropped?)",
                     "edge_uuid": ed["uuid"]})
                continue
            if not dry:
                soil.execute("BEGIN IMMEDIATE")
                soil.execute(
                    "DELETE FROM system_relation WHERE uuid = ?",
                    (ed["uuid"],))
                soil.execute("COMMIT")
                stats["edges_dropped"] += 1
                log({**base, "ok": True, "step": "drop_edge",
                     "edge_uuid": ed["uuid"],
                     "twin_target": ed["twin_target"], "dry": False})
            else:
                log({**base, "ok": True, "step": "drop_edge",
                     "edge_uuid": ed["uuid"], "dry": True})

        # -- 3. duplicate_of relation --
        if p.get("duplicate_of_relation_uuid"):
            stats["skipped"] += 1
            log({**base, "ok": True, "skip":
                 f"duplicate_of relation already exists "
                 f"({p['duplicate_of_relation_uuid']})"})
        else:
            if not dry:
                soil.execute("BEGIN IMMEDIATE")
                try:
                    soil_create_relation(
                        soil, RELATION_KIND, loser, "entity", winner,
                        "entity", current_day(),
                        metadata={
                            "dedupe_run": run_tag,
                            "reason": e.get("reason"),
                            "group_kind": e.get("group_kind"),
                            "group_key": e.get("group_key"),
                        })
                    soil.execute("COMMIT")
                except sqlite3.IntegrityError:
                    soil.execute("ROLLBACK")
                    log({**base, "ok": True, "skip":
                         "duplicate_of relation appeared concurrently"})
                    stats["skipped"] += 1
                except sqlite3.Error:
                    soil.execute("ROLLBACK")
                    raise
                else:
                    stats["relations"] += 1
                    log({**base, "ok": True,
                         "step": "duplicate_of_relation", "dry": False})
            else:
                log({**base, "ok": True, "step": "duplicate_of_relation",
                     "dry": True})

        # -- 4. supersede --
        if resumed:
            stats["skipped"] += 1
            log({**base, "ok": True, "skip":
                 "loser already superseded by this winner (resumed "
                 "run): meanings/edges/relation verified above"})
        elif not dry:
            core.execute("BEGIN IMMEDIATE")
            core_supersede(core, loser, winner)
            core.execute("COMMIT")
            stats["superseded"] += 1
            log({**base, "ok": True, "step": "supersede", "dry": False})
        else:
            log({**base, "ok": True, "step": "supersede", "dry": True})

    return stats, apply_log


# ---------------------------------------------------------------------------
# Phase 3 — verify (read-only)
# ---------------------------------------------------------------------------

def verify(core, soil, entries, prior_counts):
    """Post-apply checks. Returns (failures, lines)."""
    failures, lines = [], []

    # A. zero live in-scope content-equal substantive groups
    artifacts = load_live_artifacts(core, prior_counts["scope"])
    edges_by_artifact = load_stmt_row_edges(soil)
    groups = defaultdict(list)
    for a in artifacts.values():
        groups[a["content_hash"]].append(a)
    multi = {k: v for k, v in groups.items() if len(v) > 1}
    vacuous = {k for k, v in multi.items()
               if all(a["alpha"] == 0 for a in v)}
    substantive = {k: v for k, v in multi.items() if k not in vacuous}
    plan_members = ({e["loser"] for e in entries}
                    | {e["winner"] for e in entries})
    leftover = [(k, v) for k, v in substantive.items()
                if any(a["uuid"] in plan_members for a in v)]
    fresh = [(k, v) for k, v in substantive.items()
             if not any(a["uuid"] in plan_members for a in v)]
    lines.append(
        f"A. live in-scope artifacts: {len(artifacts)}; substantive "
        f"multi-copy groups: {len(substantive)} "
        f"(vacuous exempt: {len(vacuous)})")
    for k, v in leftover:
        failures.append(f"planned group still live ({k[:12]}): "
                        + ", ".join(a["uuid"][:13] for a in v))
    for k, v in fresh:
        lines.append(f"   NEW since plan ({k[:12]}): "
                     + ", ".join(a["uuid"][:13] for a in v))

    # B. losers: superseded_by + duplicate_of
    n_ok = 0
    for e in entries:
        loser, winner = e["loser"], e["winner"]
        row = core.execute(
            "SELECT superseded_by FROM entity WHERE uuid = ?",
            (loser,)).fetchone()
        if row is None:
            failures.append(f"loser {loser} missing")
            continue
        if row["superseded_by"] != winner:
            failures.append(f"loser {loser} superseded_by="
                            f"{row['superseded_by']} != {winner}")
            continue
        rel = soil.execute(
            "SELECT uuid FROM system_relation WHERE kind = ? "
            "AND source = ? AND target = ?",
            (RELATION_KIND, loser, winner)).fetchone()
        if rel is None:
            failures.append(f"loser {loser}: duplicate_of missing")
            continue
        n_ok += 1
    lines.append(f"B. losers with superseded_by + duplicate_of: "
                 f"{n_ok}/{len(entries)}")

    # C. edge arithmetic + per-edge checks
    n_recon = soil.execute(
        "SELECT COUNT(*) FROM system_relation WHERE kind = 'reconciled_by'"
    ).fetchone()[0]
    floor = prior_counts["reconciled_by_pre"] - prior_counts["edge_drops"]
    lines.append(
        f"C. reconciled_by total: {n_recon} (arithmetic floor {floor} = "
        f"pre {prior_counts['reconciled_by_pre']} - "
        f"{prior_counts['edge_drops']} drops; migrations are net-zero; "
        f"surplus = links created concurrently after planning)")
    if n_recon < floor:
        failures.append(f"reconciled_by below arithmetic floor: "
                        f"{n_recon} < {floor}")
    loser_ids = {e["loser"] for e in entries}
    placeholders = ",".join("?" for _ in EDGE_KINDS)
    stale = 0
    for (target,) in soil.execute(
        f"SELECT target FROM system_relation WHERE kind IN "
        f"({placeholders})", tuple(EDGE_KINDS)
    ):
        m = STMT_ROW_RE.match(target or "")
        if m and m.group(1) in loser_ids:
            stale += 1
    lines.append(f"   edges still targeting losers: {stale} (expect 0)")
    if stale:
        failures.append(f"{stale} edge(s) still target losers")

    n_mig = n_mig_ok = 0
    for e in entries:
        for em in e.get("edges_to_migrate") or []:
            n_mig += 1
            old = soil.execute(
                "SELECT uuid FROM system_relation WHERE uuid = ?",
                (em["uuid"],)).fetchone()
            if old is not None:
                failures.append(f"old edge {em['uuid']} still exists")
                continue
            new = soil.execute(
                "SELECT uuid, source, metadata FROM system_relation "
                "WHERE kind IN ('reconciled_by','explained_by') AND "
                "target = ?", (em["new_target"],)).fetchone()
            if new is None:
                failures.append(f"migrated edge missing for "
                                f"{em['new_target'][:50]}")
                continue
            meta = json.loads(new["metadata"] or "{}")
            if meta.get("migrated_from_edge") != em["uuid"]:
                failures.append(f"edge {em['new_target'][:50]}: "
                                f"provenance mismatch")
                continue
            tx = core.execute(
                "SELECT superseded_by FROM entity WHERE uuid = ?",
                (new["source"],)).fetchone()
            art = core.execute(
                "SELECT superseded_by FROM entity WHERE uuid = ?",
                (e["winner"],)).fetchone()
            if tx is None or tx["superseded_by"] or art is None \
                    or art["superseded_by"]:
                failures.append(f"migrated edge {em['new_target'][:50]}: "
                                f"dead tx or superseded winner")
                continue
            n_mig_ok += 1
    lines.append(f"   migrated edges verified: {n_mig_ok}/{n_mig}")

    n_drop = n_drop_ok = 0
    for e in entries:
        for ed in e.get("edges_to_drop") or []:
            n_drop += 1
            still = soil.execute(
                "SELECT uuid FROM system_relation WHERE uuid = ?",
                (ed["uuid"],)).fetchone()
            if still is None:
                n_drop_ok += 1
            else:
                failures.append(f"dropped edge {ed['uuid']} still exists")
    lines.append(f"   dropped edges confirmed gone: {n_drop_ok}/{n_drop}")

    # D. winner meanings/edges intact (prior + migrated)
    for w in sorted({e["winner"] for e in entries}):
        wplan = [e for e in entries if e["winner"] == w]
        raw = core.execute(
            "SELECT data FROM entity WHERE uuid = ?", (w,)).fetchone()
        data = json.loads(raw[0]) if raw and raw[0] else {}
        now_m = sum(1 for t in (data.get("tables") or [])
                    for r in (t.get("rows") or [])
                    if (r.get("meaning") or "").strip())
        now_e = soil.execute(
            "SELECT COUNT(*) FROM system_relation WHERE kind IN "
            "('reconciled_by','explained_by') AND target LIKE ?",
            (f"stmt_row:{w}#%",)).fetchone()[0]
        pre_m = pre_e = None
        for g in prior_counts["groups"]:
            for m in g.get("members") or []:
                if m["uuid"] == w:
                    pre_m = m["meanings"]
                    pre_e = m["edges"]
        exp_e = (pre_e if pre_e is not None else now_e) \
            + sum(len(e.get("edges_to_migrate") or []) for e in wplan)
        lines.append(f"   winner {w[:13]}: meanings {now_m} "
                     f"(prior {pre_m}), edges {now_e} "
                     f"(prior {pre_e} + migrated)")
        if pre_m is not None and now_m < pre_m:
            failures.append(f"winner {w[:13]} meanings dropped: "
                            f"{now_m} < {pre_m}")
        if now_e != exp_e:
            failures.append(f"winner {w[:13]} edges {now_e} != "
                            f"expected {exp_e}")

    # E. no tx double-linked to a winner and its loser
    tx_edges = defaultdict(set)
    for r in soil.execute(
        f"SELECT source, target FROM system_relation WHERE kind IN "
        f"({placeholders})", tuple(EDGE_KINDS)
    ):
        m = STMT_ROW_RE.match(r["target"] or "")
        if m:
            tx_edges[r["source"]].add(m.group(1))
    doubles = 0
    for e in entries:
        loser, winner = e["loser"], e["winner"]
        for tx, arts in tx_edges.items():
            if loser in arts and winner in arts:
                doubles += 1
                failures.append(f"tx {tx[:13]} linked to BOTH "
                                f"{winner[:13]} and {loser[:13]}")
    lines.append(f"E. tx double-linked to winner+its loser: {doubles} "
                 f"(expect 0)")

    return failures, lines


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Content-identity artifact dedupe "
                    "(dry plan by default; --apply applies + verifies)")
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                    help="memogarden data dir (core.db + soil.db)")
    ap.add_argument("--out-dir", default=None,
                    help="run-log dir (default: <data-dir>/dedupe-runs)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry", action="store_true", default=True,
                   help="plan only, no writes (default)")
    g.add_argument("--apply", action="store_true",
                   help="apply the plan, then verify")
    ap.add_argument("--scope", choices=("statements", "all"),
                    default="statements",
                    help="artifact scope (default: statements)")
    args = ap.parse_args(argv)

    core_path = os.path.join(args.data_dir, "core.db")
    soil_path = os.path.join(args.data_dir, "soil.db")
    if not os.path.exists(core_path) or not os.path.exists(soil_path):
        print(f"FATAL: {core_path} / {soil_path} not found",
              file=sys.stderr)
        return 2
    out_dir = args.out_dir or os.path.join(args.data_dir, "dedupe-runs")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = os.path.join(out_dir, f"run-{stamp}")
    os.makedirs(run_dir, exist_ok=True)
    run_tag = f"dedupe_artifacts {stamp} scope={args.scope}"

    core = open_db(core_path, readonly=not args.apply)
    soil = open_db(soil_path, readonly=not args.apply)

    # ---- phase 1: group ----
    artifacts = load_live_artifacts(core, args.scope)
    edges_by_artifact = load_stmt_row_edges(soil)
    n_recon_pre = soil.execute(
        "SELECT COUNT(*) FROM system_relation WHERE kind = "
        "'reconciled_by'").fetchone()[0]
    plan_entries, report_groups, stale_lines, summary = build_plan(
        artifacts, edges_by_artifact)
    summary["scope"] = args.scope
    summary["reconciled_by_pre"] = n_recon_pre

    with open(os.path.join(run_dir, "groups-report.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"groups": report_groups, "stale_report_only":
                   stale_lines, "summary": summary}, fh,
                  ensure_ascii=False, indent=2)
    with open(os.path.join(run_dir, "plan.jsonl"), "w",
              encoding="utf-8") as fh:
        for e in plan_entries:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
        fh.write(json.dumps({"summary": summary}, ensure_ascii=False)
                 + "\n")

    print(json.dumps(summary, indent=2))
    for g in report_groups:
        if g.get("excluded"):
            print(f"[{g['kind']}] {g['key'][:12]} EXCLUDED "
                  f"({g['excluded']})")
            continue
        win = g.get("winner")
        print(f"[{g['kind']}] {g['key'][:12]} "
              + (" STOP: " + g["stop"] if g.get("stop") else ""))
        for m in g["members"]:
            tag = "WIN " if m["uuid"] == win else "lose"
            print(f"   {tag} {m['uuid'][:13]} "
                  f"{(m['label'] or '')[:42]:<42} "
                  f"created {(m['created_at'] or '')[:10]} "
                  f"meanings {m['meanings']:>3} edges {m['edges']}")
    if stale_lines:
        print(f"stale-extraction groups (report-only): "
              f"{len(stale_lines)}")

    if not plan_entries:
        print("nothing to do: no actionable content-equal groups")
    elif not args.apply:
        print(f"DRY: {len(plan_entries)} loser(s) planned; "
              f"re-run with --apply to execute")

    if args.apply and plan_entries:
        # ---- phase 2: apply (rollback log FIRST, then writes) ----
        ensure_entity_fts_triggers(core)
        prior = read_prior_states(core, soil, plan_entries)
        write_rollback_log(os.path.join(run_dir, "rollback-log.jsonl"),
                           plan_entries, prior)
        stats, apply_log = apply_plan(
            core, soil, plan_entries, prior, run_tag, dry=False)
        with open(os.path.join(run_dir, "apply-log.jsonl"), "w",
                  encoding="utf-8") as fh:
            for entry in apply_log:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        mode = "APPLY"
        print(f"{mode}: {json.dumps(stats)}")
    else:
        stats = None

    # ---- phase 3: verify ----
    if args.apply:
        failures, lines = verify(
            core, soil, plan_entries,
            {"scope": args.scope, "reconciled_by_pre": n_recon_pre,
             "edge_drops": summary["edge_drops"],
             "groups": report_groups})
        for line in lines:
            print(line)
        if failures:
            print(f"FAILURES ({len(failures)}):")
            for f in failures:
                print(f"  - {f}")
            return 1
        print("ALL CHECKS PASSED")
    else:
        # dry mode: plan consistency report only (groups with stops are
        # report-only by construction; nothing else can fail here)
        if summary["content_groups_stopped"]:
            print(f"note: {summary['content_groups_stopped']} group(s) "
                  f"report-only (stop conditions)")

    core.close()
    soil.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
