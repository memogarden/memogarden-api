#!/usr/bin/env python3
"""Backport live stmt.explain Note ENTITIES to soil Note FACTS (W1).

One-shot migration (W1 spec-A + operator AUQ rulings 2026-12-28): every
edge-backed core Note entity is re-minted as a soil Note fact
(metadata.source 'stmt-explain-backport'), its explained_by edge is
retargeted at the fact (plain fact uuid, source_type 'item'), the fact
is parented contained_by to its statement Artifact (resolved
mechanically from the edge's stmt_row address), and the entity is
retired via the /mg forget mechanism (Tombstone + supersede +
EntityDelta audit fact). The 2 orphan notes (Lazada pair, no
explained_by edge) are superseded WITHOUT backport — their content is
disproved (ruling 2), so they retire only.

INGEST-RECIPE hygiene: read-only pre-checks (abort on any mismatch),
one short txn per step, mint-once, journal+resume
(~/.cache/memogarden-recon/backport/journal.jsonl), in-script
post-verify gates with PASS/FAIL per gate.

Runs DIRECT-DB (system layer, no API auth) under the api venv:

    cd ~/memogarden/memogarden-api
    .venv/bin/python <repo>/scripts/backport_recon_note_facts.py [--apply]

Default is --dry: prints the resolved database paths and the per-note
plan, writes NOTHING. --apply performs the migration against the
resolved databases — check the printed paths before confirming.
"""

import argparse
import json
import re
import sys
from pathlib import Path

from system.core import get_core
from system.host.environment import get_db_path
from system.soil import (
    Fact,
    SystemRelation,
    current_day,
    generate_soil_uuid,
    get_soil,
)
from utils import isodatetime, uid

JOURNAL_PATH = Path.home() / ".cache" / "memogarden-recon" / "backport" / "journal.jsonl"

BACKPORT_SOURCE = "stmt-explain-backport"
EXPLAIN_KIND = "explained_by"
CONTAINED_BY_KIND = "contained_by"

# Pinned live evidence (parent session, 2026-12-28): 149 Note entities,
# all minted by handle_stmt_explain; 147 carry explained_by edges, 2
# orphans (Lazada pair). The pre-checks abort unless the live system
# still matches these counts exactly.
EXPECTED_NOTE_ENTITIES = 149
EXPECTED_ORPHANS = 2
EXPECTED_EDGED = EXPECTED_NOTE_ENTITIES - EXPECTED_ORPHANS

# The stmt_row address grammar — keep in sync with reconcile.py's
# ROW_SOURCE_RE: stmt_row:<plain artifact uuid>#^<table_fp>:<row_key>.
ROW_TARGET_RE = re.compile(r"^stmt_row:([0-9a-f-]{36})#\^([0-9a-z]+):([0-9a-z]+)$")

ACTION_MINT = "mint+retarget+retire"
ACTION_RETIRE_ONLY = "retire-only"


# ---------------------------------------------------------------------------
# Journal (append-only; one line per commit — resume reads it back)
# ---------------------------------------------------------------------------


def load_journal():
    if not JOURNAL_PATH.exists():
        return []
    entries = []
    for line in JOURNAL_PATH.read_text().splitlines():
        if line.strip():
            entries.append(json.loads(line))
    return entries


def append_journal(entry):
    JOURNAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    with JOURNAL_PATH.open("a") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# Read-only loaders + pre-checks (fresh runs AND resumes)
# ---------------------------------------------------------------------------


def _fetch_note_entities(conn):
    """All core Note entities (live + already-superseded): {uuid: row}.

    Superseded rows stay in the table (only their superseded_by flips),
    so the ==149 gate holds on resume too.
    """
    notes = {}
    for row in conn.execute(
        "SELECT uuid, data, created_at, hash, superseded_by FROM entity WHERE type = 'Note'"
    ).fetchall():
        notes[row["uuid"]] = dict(row)
    return notes


def _fetch_explain_edges(conn):
    """All explained_by edges: [{uuid, source, target, metadata}]."""
    rows = conn.execute(
        "SELECT uuid, source, target, metadata FROM system_relation WHERE kind = ?",
        (EXPLAIN_KIND,),
    ).fetchall()
    edges = []
    for row in rows:
        meta = json.loads(row["metadata"]) if row["metadata"] else {}
        edges.append(
            {
                "uuid": row["uuid"],
                "source": uid.strip_prefix(row["source"]),
                "target": row["target"],
                "metadata": meta,
            }
        )
    return edges


def _fact_sourced_sources(conn, sources):
    """Which of these plain uuids are soil items (facts) — an edge whose
    source is NOT here is entity-sourced (the pre-W1 shape)."""
    plain = sorted({uid.strip_prefix(s) for s in sources})
    if not plain:
        return set()
    ph = ", ".join("?" for _ in plain)
    rows = conn.execute(
        f"SELECT uuid FROM item WHERE uuid IN ({ph})",
        [uid.add_soil_prefix(p) for p in plain],
    ).fetchall()
    return {uid.strip_prefix(r["uuid"]) for r in rows}


def _fetch_backport_facts(conn):
    """All soil Note facts minted by this backport (parsed metadata)."""
    rows = conn.execute(
        "SELECT uuid, superseded_by, data, metadata FROM item WHERE _type = 'Note'"
    ).fetchall()
    facts = []
    for row in rows:
        meta = json.loads(row["metadata"]) if row["metadata"] else {}
        if meta.get("source") != BACKPORT_SOURCE:
            continue
        facts.append(
            {
                "uuid": uid.strip_prefix(row["uuid"]),
                "superseded_by": row["superseded_by"],
                "data": json.loads(row["data"]) if row["data"] else {},
                "metadata": meta,
            }
        )
    return facts


def _fetch_artifacts(conn, artifact_uuids):
    """{uuid: {data, scopes}} for the referenced artifacts (type +
    scopes checks ride the pre-checks)."""
    artifacts = {}
    for artifact_uuid in sorted(artifact_uuids):
        row = conn.execute(
            "SELECT data FROM entity WHERE uuid = ? AND type = 'Artifact'",
            (artifact_uuid,),
        ).fetchone()
        if row is None:
            continue
        data = json.loads(row["data"]) if row["data"] else {}
        artifacts[artifact_uuid] = {"data": data, "scopes": data.get("scopes")}
    return artifacts


def build_plan(core_conn, soil_conn, journal):
    """Read-only: collect the work plan and run every pre-check.

    Returns (entries, checks, resume_mode). entries: per LIVE note —
    mint+retarget+retire (edge-backed) or retire-only (orphan, or a
    resume leftover whose mint already landed). checks: [(name, ok,
    detail)] — abort when any is False.
    """
    resume_mode = bool(journal)
    checks = []

    notes = _fetch_note_entities(core_conn)
    checks.append(
        (
            f"note-entity count == {EXPECTED_NOTE_ENTITIES}",
            len(notes) == EXPECTED_NOTE_ENTITIES,
            f"found {len(notes)}",
        )
    )

    edges = _fetch_explain_edges(soil_conn)
    fact_sourced = _fact_sourced_sources(soil_conn, [e["source"] for e in edges])
    entity_edges = {}
    for edge in edges:
        if edge["source"] not in fact_sourced:
            entity_edges.setdefault(edge["source"], []).append(edge)

    # Mint-once: journal facts + crash-window facts (committed but not
    # yet journalled) both map entity → fact via metadata.note_entity.
    backport_facts = _fetch_backport_facts(soil_conn)
    journalled = {e["entity"] for e in journal}
    minted_by_entity = {
        e["entity"]: e["fact"] for e in journal if e.get("step") == "mint+retarget"
    }
    unmapped = []
    for fact in backport_facts:
        entity_uuid = fact["metadata"].get("note_entity")
        if entity_uuid is None or entity_uuid not in notes:
            unmapped.append(fact["uuid"])
        else:
            minted_by_entity.setdefault(entity_uuid, fact["uuid"])
    if resume_mode:
        checks.append(
            (
                "every backport fact maps to a known note entity (mint-once)",
                not unmapped,
                f"unmapped: {unmapped}" if unmapped else f"{len(backport_facts)} facts, all mapped",
            )
        )
    else:
        checks.append(
            (
                "no stmt-explain-backport facts exist yet (mint-once)",
                not backport_facts,
                f"found {len(backport_facts)}",
            )
        )

    live = {u: r for u, r in notes.items() if not r["superseded_by"]}
    orphan_uuids = [u for u in live if u not in entity_edges and u not in minted_by_entity]
    if resume_mode:
        # On resume the edge-less live set is leftover work (orphan
        # retire-only + notes whose mint landed mid-crash) — report
        # instead of asserting the fresh-run ==2.
        checks.append(
            (
                "edge-less live notes (resume: leftover work)",
                True,
                f"{len(orphan_uuids)} live notes without entity-sourced edges",
            )
        )
    else:
        checks.append(
            (
                f"exactly {EXPECTED_ORPHANS} notes without explained_by edges",
                len(orphan_uuids) == EXPECTED_ORPHANS,
                f"found {len(orphan_uuids)}",
            )
        )

    # Every entity-sourced edge target must parse + its artifact must
    # exist (type Artifact) with a list data.scopes; the entity itself
    # must carry text (str) + scopes (list).
    artifact_uuids = set()
    parse_failures = []
    for note_uuid, note_edges in entity_edges.items():
        if note_uuid not in live:
            continue  # already retired on a previous run
        for edge in note_edges:
            m = ROW_TARGET_RE.match(edge["target"])
            if m is None:
                parse_failures.append(f"{note_uuid} → {edge['target']}")
                continue
            artifact_uuids.add(m.group(1))
    checks.append(
        (
            "every edge target parses as stmt_row:<artifact>#^<tfp>:<rk>",
            not parse_failures,
            f"{len(parse_failures)} unparseable" if parse_failures else "all parse",
        )
    )

    artifacts = _fetch_artifacts(core_conn, artifact_uuids)
    bad_artifacts = [u for u in artifact_uuids if u not in artifacts]
    bad_scopes = [
        f"{u} (scopes={artifacts[u]['scopes']!r})"
        for u in artifact_uuids
        if u in artifacts and not isinstance(artifacts[u]["scopes"], list)
    ]
    checks.append(
        (
            "every referenced artifact exists (type Artifact)",
            not bad_artifacts,
            f"missing: {bad_artifacts}" if bad_artifacts else "all present",
        )
    )
    checks.append(
        (
            "every artifact carries data.scopes as a list",
            not bad_scopes,
            f"bad: {bad_scopes}" if bad_scopes else "all lists",
        )
    )

    bad_note_data = []
    for note_uuid, row in live.items():
        try:
            data = json.loads(row["data"]) if row["data"] else {}
        except (TypeError, ValueError):
            bad_note_data.append(f"{note_uuid} (unparseable data)")
            continue
        if not isinstance(data.get("text"), str):
            bad_note_data.append(f"{note_uuid} (text={data.get('text')!r})")
        if not isinstance(data.get("scopes", []), list):
            bad_note_data.append(f"{note_uuid} (scopes not a list)")
    checks.append(
        (
            "every live note carries text (str) + scopes (list)",
            not bad_note_data,
            f"bad: {bad_note_data}" if bad_note_data else "all well-formed",
        )
    )

    # The plan, one entry per live note.
    entries = []
    for note_uuid, row in sorted(live.items()):
        data = json.loads(row["data"]) if row["data"] else {}
        if note_uuid in entity_edges and note_uuid not in minted_by_entity:
            edge = entity_edges[note_uuid][0]
            m = ROW_TARGET_RE.match(edge["target"])
            entries.append(
                {
                    "action": ACTION_MINT,
                    "entity": note_uuid,
                    "text": data["text"],
                    "created_at": row["created_at"],
                    "scopes": data.get("scopes") or [],
                    "edge_uuid": edge["uuid"],
                    "target": edge["target"],
                    "edge_metadata": edge["metadata"] or {"actor": "backport"},
                    "artifact": m.group(1),
                }
            )
        else:
            # Orphan (no edge) or resume leftover (mint already landed —
            # edge already retargeted): retire only, never re-mint.
            entries.append(
                {
                    "action": ACTION_RETIRE_ONLY,
                    "entity": note_uuid,
                    "text": data.get("text", ""),
                    "created_at": row["created_at"],
                    "artifact": None,
                    "target": None,
                }
            )

    return entries, checks, resume_mode


# ---------------------------------------------------------------------------
# Apply (one short txn per step; one journal line per commit)
# ---------------------------------------------------------------------------


def _mint_and_retarget(entry):
    """Steps 1 + 1b + 2 in ONE soil txn: mint the Note fact, parent it
    contained_by to the artifact, swap the explained_by edge (delete the
    entity-sourced edge, create the fact-sourced one — same target,
    actor metadata preserved)."""
    fact_uuid = generate_soil_uuid()
    with get_soil() as soil:
        soil.create_fact(
            Fact(
                uuid=fact_uuid,
                _type="Note",
                realized_at=isodatetime.now(),
                # The authoring moment rides the entity's created_at.
                canonical_at=entry["created_at"],
                fidelity="full",
                data={"description": entry["text"]},
                metadata={
                    "scopes": list(entry["scopes"]),
                    "source": BACKPORT_SOURCE,
                    # Provenance back to the retiring entity — the
                    # mint-once/resume mapping and the audit trail.
                    "note_entity": entry["entity"],
                },
                integrity_hash=None,  # computed by create_fact
            )
        )
        soil.create_relation(
            SystemRelation(
                uuid=generate_soil_uuid(),
                kind=CONTAINED_BY_KIND,
                source=uid.add_soil_prefix(fact_uuid),
                source_type="item",
                target=entry["artifact"],
                target_type="entity",
                created_at=current_day(),
                metadata={"actor": "backport"},
            )
        )
        soil._get_connection().execute(
            "DELETE FROM system_relation WHERE uuid = ?", (entry["edge_uuid"],)
        )
        soil.create_relation(
            SystemRelation(
                uuid=generate_soil_uuid(),
                kind=EXPLAIN_KIND,
                source=uid.strip_prefix(fact_uuid),
                source_type="item",
                target=entry["target"],
                target_type="stmt_row",
                created_at=current_day(),
                metadata=entry["edge_metadata"],
            )
        )
    append_journal(
        {
            "step": "mint+retarget",
            "entity": entry["entity"],
            "fact": fact_uuid,
            "artifact": entry["artifact"],
            "target": entry["target"],
        }
    )
    return fact_uuid


def _retire_entity(entity_uuid):
    """Step 3: the /mg forget mechanism (provider_runtime._retire_entity
    mirror) — Tombstone + supersede in one core txn, then the EntityDelta
    audit fact in one soil txn, attribution 'backport'."""
    with get_core() as core:
        stored = core.entity.get_by_id(entity_uuid)
        old_hash = stored["hash"]
        tombstone_id = core.entity.create(entity_type="Tombstone")
        core.entity.supersede(entity_uuid, tombstone_id)
        new_hash = core.entity.get_current_hash(entity_uuid)

    with get_soil() as soil:
        soil.create_fact(
            Fact(
                uuid=generate_soil_uuid(),
                _type="EntityDelta",
                realized_at=isodatetime.now(),
                canonical_at=isodatetime.now(),
                data={
                    # entity_uuid per the entitydelta schema
                    # (core_-prefixed); entity_id mirrors it plain because
                    # the RFC-008 orphan checker reads data.entity_id.
                    "entity_uuid": uid.add_core_prefix(entity_uuid),
                    "entity_id": entity_uuid,
                    "entity_type": "Note",
                    "commit": new_hash,
                    "parent": old_hash,
                    "ops": {
                        "retired": {
                            "actor": "backport",
                            "reason": "stmt.explain note-facts backport (W1): "
                            "explanation re-minted as a soil Note fact",
                        }
                    },
                    "tombstone": uid.add_core_prefix(tombstone_id),
                },
                metadata={"provider": "backport", "source": BACKPORT_SOURCE},
                integrity_hash=None,  # computed by create_fact
                fidelity="full",
            )
        )
    append_journal({"step": "retire", "entity": entity_uuid, "tombstone": tombstone_id})


def apply_plan(entries):
    """Run the plan; abort on the first failure (journal enables resume)."""
    minted = retargeted = retired = orphans_retired = 0
    failures = []
    for entry in entries:
        try:
            if entry["action"] == ACTION_MINT:
                _mint_and_retarget(entry)
                minted += 1
                retargeted += 1
            _retire_entity(entry["entity"])
            retired += 1
            if entry["action"] == ACTION_RETIRE_ONLY:
                orphans_retired += 1
            print(f"  ok [{entry['action']}] {entry['entity']}")
        except Exception as exc:  # noqa: BLE001 — abort + report, resume via journal
            failures.append((entry["entity"], entry["action"], repr(exc)))
            print(f"  FAILED [{entry['action']}] {entry['entity']}: {exc!r}")
            break
    return minted, retargeted, retired, orphans_retired, failures


# ---------------------------------------------------------------------------
# Post-verify gates (after --apply only)
# ---------------------------------------------------------------------------


def post_verify(journal):
    """In-script gates; returns True iff every gate PASSES."""
    gates = []

    with get_core() as core:
        row = core._conn.execute(
            "SELECT COUNT(*) AS n FROM entity WHERE type = 'Note' AND superseded_by IS NOT NULL"
        ).fetchone()
        gates.append(
            (
                f"all {EXPECTED_NOTE_ENTITIES} note entities superseded",
                row["n"] == EXPECTED_NOTE_ENTITIES,
                f"{row['n']}/{EXPECTED_NOTE_ENTITIES}",
            )
        )

    with get_soil() as soil:
        conn = soil._get_connection()
        facts = _fetch_backport_facts(conn)
        live_facts = [f for f in facts if not f["superseded_by"]]
        gates.append(
            (
                f"{EXPECTED_EDGED} live backport facts",
                len(live_facts) == EXPECTED_EDGED,
                f"{len(live_facts)}/{EXPECTED_EDGED}",
            )
        )

        edges = _fetch_explain_edges(conn)
        fact_sourced = _fact_sourced_sources(conn, [e["source"] for e in edges])
        entity_sourced = [e for e in edges if e["source"] not in fact_sourced]
        gates.append(
            (
                "zero entity-sourced explained_by edges remain",
                not entity_sourced,
                f"{len(entity_sourced)} left" if entity_sourced else "none",
            )
        )

        fact_uuids = {f["uuid"] for f in facts}
        cb_rows = conn.execute(
            "SELECT source, target FROM system_relation "
            "WHERE kind = ? AND target_type = 'entity'",
            (CONTAINED_BY_KIND,),
        ).fetchall()
        n_parented = sum(
            1 for r in cb_rows if uid.strip_prefix(r["source"]) in fact_uuids
        )
        gates.append(
            (
                f"{EXPECTED_EDGED} contained_by edges fact→artifact",
                n_parented == EXPECTED_EDGED,
                f"{n_parented}/{EXPECTED_EDGED}",
            )
        )

    # Spot-reads (3): description preserved, scopes carried over, the
    # retargeted edge points at the original row address.
    mint_lines = [e for e in journal if e.get("step") == "mint+retarget"]
    picks = (
        [mint_lines[0], mint_lines[len(mint_lines) // 2], mint_lines[-1]]
        if len(mint_lines) >= 3
        else mint_lines
    )
    with get_core() as core, get_soil() as soil:
        artifacts = _fetch_artifacts(
            core._conn, {p["artifact"] for p in picks if p.get("artifact")}
        )
        conn = soil._get_connection()
        for pick in picks:
            fact_row = conn.execute(
                "SELECT data, metadata FROM item WHERE uuid = ?",
                (uid.add_soil_prefix(pick["fact"]),),
            ).fetchone()
            entity_row = core._conn.execute(
                "SELECT data FROM entity WHERE uuid = ?", (pick["entity"],)
            ).fetchone()
            artifact = artifacts.get(pick.get("artifact"), {})
            if fact_row is None or entity_row is None:
                gates.append((f"spot-read {pick['entity']}", False, "row missing"))
                continue
            fact_data = json.loads(fact_row["data"]) if fact_row["data"] else {}
            fact_meta = json.loads(fact_row["metadata"]) if fact_row["metadata"] else {}
            entity_data = json.loads(entity_row["data"]) if entity_row["data"] else {}
            ok_desc = fact_data.get("description") == entity_data.get("text")
            ok_scopes = fact_meta.get("scopes") == artifact.get("scopes")
            edge_row = conn.execute(
                "SELECT target FROM system_relation WHERE kind = ? AND source = ?",
                # The edge source is the PLAIN fact uuid (the
                # explained_by grammar); the journal stores prefixed.
                (EXPLAIN_KIND, uid.strip_prefix(pick["fact"])),
            ).fetchone()
            ok_edge = edge_row is not None and edge_row["target"] == pick["target"]
            gates.append(
                (
                    f"spot-read {pick['entity'][:8]}…",
                    ok_desc and ok_scopes and ok_edge,
                    f"description={ok_desc} scopes={ok_scopes} edge_target={ok_edge}",
                )
            )

    ok = True
    for name, passed, detail in gates:
        print(f"  [{'PASS' if passed else 'FAIL'}] {name} — {detail}")
        ok = ok and passed
    return ok


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="perform the migration (default: dry plan only)",
    )
    args = parser.parse_args()

    print("resolved databases:")
    print(f"  core: {get_db_path('core')}")
    print(f"  soil: {get_db_path('soil')}")

    journal = load_journal()
    mode = "RESUME" if journal else "FRESH"
    print(f"journal: {JOURNAL_PATH} ({len(journal)} lines) — mode {mode}")

    with get_core() as core, get_soil() as soil:
        entries, checks, resume_mode = build_plan(core._conn, soil._get_connection(), journal)

    print("\npre-checks:")
    ok = True
    for name, passed, detail in checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {name} — {detail}")
        ok = ok and passed
    if not ok:
        print("\nABORT: pre-checks failed — nothing written.")
        return 1

    mint_n = sum(1 for e in entries if e["action"] == ACTION_MINT)
    retire_only_n = sum(1 for e in entries if e["action"] == ACTION_RETIRE_ONLY)
    print(f"\nplan ({mode}): {mint_n} {ACTION_MINT}, {retire_only_n} {ACTION_RETIRE_ONLY}")
    for entry in entries:
        snippet = entry["text"][:48] + ("…" if len(entry["text"]) > 48 else "")
        if entry["action"] == ACTION_MINT:
            print(
                f"  {entry['action']}  {entry['entity']}  \"{snippet}\"\n"
                f"      → artifact {entry['artifact']}  {entry['target']}"
            )
        else:
            print(f"  {entry['action']}   {entry['entity']}  \"{snippet}\"  (orphan — no backport)")

    if not args.apply:
        print("\nDRY — nothing written. Re-run with --apply to migrate.")
        return 0

    print("\nAPPLY — migrating…")
    minted, retargeted, retired, orphans_retired, failures = apply_plan(entries)
    print(
        f"\ntotals: minted={minted} retargeted={retargeted} retired={retired} "
        f"orphans-retired={orphans_retired} failures={len(failures)}"
    )
    if failures:
        for entity, action, exc in failures:
            print(f"  FAILED [{action}] {entity}: {exc}")
        print("ABORT: failures above — journal enables resume (re-run with --apply).")
        return 1

    print("\npost-verify:")
    if not post_verify(load_journal()):
        print("VERIFY FAILED — inspect the gates above before any further action.")
        return 1
    print("all gates passed — backport complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
