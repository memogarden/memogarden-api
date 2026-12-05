"""Provenance-tree resolution and scope-uniformity audit (RFC-017).

Read-only walk over the live classification universe — Email/Message/File/
Document/Note facts plus Artifact entities — building provenance trees from
the inheritance edges RFC-017 §4.1 ratifies:

- soil ``contained_by`` (email attachments, feed responses, notes)
- soil ``result_of`` (derivation; provider-run processor bookkeeping)
- fact ``metadata.derived_from`` (docling/glm-ocr documents → their file)
- Artifact ``data.source.document_uuid`` / ``file_uuid`` pointers

Trees are connected components; a component's parentless members are its
**origins**. Every edge endpoint is collapsed to its live version first
(system#11: relations may point at superseded versions; system#14 contract:
a cycle drops the pair loudly rather than hanging).

Verdicts follow the operator's audit rule (RFC-017 §4.4): every
scope-bearing member must carry the same effective scope — Triage included,
so a decided tree with a member still in Triage is a conflict. Members with
no scopes at all don't vote but make an otherwise-uniform tree
``incomplete``. Conflicted/incomplete origins go back to Triage for review.
"""

import json
import logging
from collections import defaultdict, deque

from system.soil.coherence import resolve_chain
from utils import uid

logger = logging.getLogger(__name__)

# The classification universe: fact types that carry or anchor decisions.
FACT_TYPES = ("Email", "Message", "File", "Document", "Note")
# result_of is dominated by provider-run bookkeeping — never classification.
NON_CLASSIFICATION_TYPES = ("Action", "ActionResult")
# Triage aliases: the builtin scope uuid is deployment-specific, so callers
# pass it in and uniformity treats it as its own scope value.
TRIAGE_MARK = "Triage"


def _loads(value):
    if isinstance(value, str):
        return json.loads(value)
    return value or {}


def _load_graph(soil_conn, core_conn) -> tuple[dict, defaultdict]:
    """Load the live classification universe + inheritance edges (§4.1).

    Returns (members, parent_of): members keyed by prefixed uuid with
    {kind, type, label, scopes}; parent_of maps child -> set(parent) within
    the universe. Shared by the audit resolver and tree collection.
    """
    # ---- universe: live facts + live Artifacts ---------------------------
    # Labels and scopes extract in SQL — json_extract runs in C, and
    # pulling full `data` here would parse 40k email bodies in Python.
    members: dict[str, dict] = {}
    derived_from: dict[str, str] = {}
    for row in soil_conn.execute(
        f"""SELECT uuid, _type,
                   json_extract(metadata, '$.scopes') AS scopes,
                   json_extract(metadata, '$.derived_from') AS derived_from,
                   json_extract(metadata, '$.pinned') AS pinned,
                   COALESCE(json_extract(data, '$.title'),
                            json_extract(data, '$.filename'),
                            json_extract(data, '$.label'),
                            json_extract(data, '$.subject'),
                            uuid) AS label
            FROM item
            WHERE _type IN (?, ?, ?, ?, ?) AND superseded_by IS NULL""",
        FACT_TYPES,
    ):
        prefixed = uid.add_soil_prefix(uid.strip_prefix(row["uuid"]))
        try:
            scopes = [s for s in (json.loads(row["scopes"] or "[]")) if s]
        except ValueError:
            scopes = []
        members[prefixed] = {
            "kind": "fact",
            "type": row["_type"],
            "label": (row["label"] or row["uuid"])[:70],
            "scopes": scopes,
            "pinned": bool(row["pinned"]),
        }
        if row["derived_from"]:
            derived_from[prefixed] = row["derived_from"]
    artifact_source: dict[str, dict] = {}
    for row in core_conn.execute(
        "SELECT uuid, data FROM entity WHERE type = 'Artifact' "
        "AND superseded_by IS NULL"
    ):
        data = _loads(row["data"])
        members[uid.add_core_prefix(row["uuid"])] = {
            "kind": "entity",
            "type": "Artifact",
            "label": (data.get("label") or row["uuid"])[:70],
            "scopes": [s for s in (data.get("scopes") or []) if s],
            "pinned": bool(data.get("pinned")),
        }
        source = data.get("source")
        if isinstance(source, dict):
            artifact_source[uid.add_core_prefix(row["uuid"])] = source

    # ---- supersedes collapse (system#11) ----------------------------------
    # Built eagerly (narrow scan), but resolve_chain only runs for endpoints
    # that actually sit in a chain — live uuids (the overwhelming majority)
    # skip the walk entirely.
    sup_map = {
        r["uuid"]: r["superseded_by"]
        for r in soil_conn.execute(
            "SELECT uuid, superseded_by FROM item WHERE superseded_by IS NOT NULL"
        )
    }

    def live(prefixed: str) -> str | None:
        if prefixed not in sup_map:
            return prefixed
        resolved, _chain, cycle = resolve_chain(prefixed, sup_map)
        if cycle:
            logger.warning("provenance: supersedes cycle at %s; edge dropped", prefixed)
            return None
        return resolved

    # ---- child -> parent edges within the universe ------------------------
    parent_of: defaultdict[str, set[str]] = defaultdict(set)

    def add_edge(child_prefixed: str, parent_prefixed: str):
        child = live(child_prefixed)
        parent = live(parent_prefixed)
        if not child or not parent or child == parent:
            return
        # Members are the typed universe only; parents outside it (Tasks,
        # Events, Subscriptions — containment context per RFC-017 §4.1)
        # don't join the tree, and the child stays its own origin.
        if child not in members or parent not in members:
            return
        parent_of[child].add(parent)

    for row in soil_conn.execute(
        "SELECT source, target FROM system_relation "
        "WHERE kind IN ('contained_by', 'result_of')"
    ):
        child, parent = row["source"], row["target"]
        child_row = members.get(uid.add_soil_prefix(uid.strip_prefix(child)))
        if child_row is None or child_row["type"] in NON_CLASSIFICATION_TYPES:
            continue
        parent_row = members.get(uid.add_soil_prefix(uid.strip_prefix(parent)))
        if parent_row is not None and parent_row["type"] in NON_CLASSIFICATION_TYPES:
            continue
        add_edge(
            uid.add_soil_prefix(uid.strip_prefix(child)),
            uid.add_soil_prefix(uid.strip_prefix(parent)),
        )

    for child_prefixed, parent in derived_from.items():
        if parent:
            add_edge(child_prefixed, uid.add_soil_prefix(uid.strip_prefix(parent)))

    for artifact_prefixed, source in artifact_source.items():
        for key in ("document_uuid", "file_uuid"):
            pointer = source.get(key)
            if pointer:
                add_edge(
                    artifact_prefixed,
                    uid.add_soil_prefix(uid.strip_prefix(pointer)),
                )

    return members, parent_of


def resolve_provenance_trees(soil_conn, core_conn, triage_uuid: str) -> dict:
    """Build provenance trees and verdict each one for scope uniformity.

    Args:
        soil_conn: raw sqlite connection to Soil (read-only use).
        core_conn: raw sqlite connection to Core (read-only use).
        triage_uuid: plain uuid of the builtin Triage scope.

    Returns:
        {"counts": {...}, "trees": [...]} — trees sorted
        conflict → incomplete → uniform, each as
        {verdict, scopes, origins, members, member_count} with per-member
        {uuid, kind, type, label, scope, scopes, origin, parent, depth}.
    """
    scope_labels = {}
    for row in core_conn.execute(
        "SELECT uuid, data FROM entity WHERE type = 'Scope' "
        "AND superseded_by IS NULL"
    ):
        scope_labels[row["uuid"]] = _loads(row["data"]).get("label") or row["uuid"]

    members, parent_of = _load_graph(soil_conn, core_conn)

    # ---- union-find over the edge graph ------------------------------------
    nodes = set(parent_of)
    for parents in parent_of.values():
        nodes.update(parents)
    uf = {n: n for n in nodes}

    def find(x):
        while uf[x] != x:
            uf[x] = uf[uf[x]]
            x = uf[x]
        return x

    for child, parents in parent_of.items():
        for parent in parents:
            root_child, root_parent = find(child), find(parent)
            if root_child != root_parent:
                uf[root_parent] = root_child

    components = defaultdict(list)
    for node in nodes:
        components[find(node)].append(node)

    # children index built ONCE — per-component rebuilds made the resolve
    # quadratic (7.7k components x 102k edges = minutes, live-only found).
    children_of = defaultdict(list)
    for child, parents in parent_of.items():
        for par in parents:
            children_of[par].append(child)

    # ---- verdicts -----------------------------------------------------------
    def effective_scope(member_uuid: str):
        scopes = members[member_uuid]["scopes"]
        if not scopes:
            return None
        non_triage = [s for s in scopes if s != triage_uuid]
        if not non_triage:
            return TRIAGE_MARK
        return scope_labels.get(non_triage[0], non_triage[0])

    def member_view(uuid_: str) -> dict:
        member = members[uuid_]
        scopes = member["scopes"]
        return {
            "uuid": uuid_,
            "kind": member["kind"],
            "type": member["type"],
            "label": member["label"],
            "scope": effective_scope(uuid_),
            "scopes": scopes,
            "pinned": member.get("pinned", False),
            "origin": uuid_ not in parent_of,
            "parent": best_parent.get(uuid_),
            "depth": depth_of.get(uuid_, 0),
        }

    trees = []
    counts = {
        "components": len(components),
        "evaluated": 0,
        "uniform": 0,
        "conflict": 0,
        "incomplete": 0,
        "not_evaluable": 0,
        "origins_to_review": 0,
    }
    for component in components.values():
        if len(component) < 2:
            counts["not_evaluable"] += 1
            continue
        # §4.4: pinned members hold their own scope by explicit ruling —
        # they don't VOTE in the conflict check, but a pin IS a resolution,
        # so they count toward completeness (a pinned tree is not forever
        # incomplete).
        pinned = {c for c in component if members[c].get("pinned")}
        voted = {c: effective_scope(c) for c in component
                 if c not in pinned}
        voted = {c: s for c, s in voted.items() if s is not None}
        distinct = set(voted.values())
        resolved = set(voted) | pinned
        if not resolved:
            counts["not_evaluable"] += 1
            continue
        counts["evaluated"] += 1
        origins = [c for c in component if c not in parent_of]
        if len(distinct) >= 2:
            verdict = "conflict"
            counts["conflict"] += 1
            counts["origins_to_review"] += len(origins)
        elif len(resolved) == len(component):
            verdict = "uniform"
            counts["uniform"] += 1
        else:
            verdict = "incomplete"
            counts["incomplete"] += 1
            counts["origins_to_review"] += len(origins)

        # Derivation chain: min hops from any origin, BFS downward from the
        # parentless members; best_parent records the parent that yields the
        # minimal depth (multi-parent members hang at their shortest chain).
        depth_of: dict[str, int] = {}
        best_parent: dict[str, str | None] = {}
        bfs = deque((o, None, 0) for o in origins)
        while bfs:
            node, par, hops = bfs.popleft()
            if node in depth_of and depth_of[node] <= hops:
                continue
            depth_of[node] = hops
            best_parent[node] = par
            for child in children_of.get(node, ()):
                bfs.append((child, node, hops + 1))

        trees.append({
            "verdict": verdict,
            "scopes": sorted(distinct),
            "origins": [member_view(o) for o in origins],
            "members": sorted(
                (member_view(c) for c in component),
                key=lambda m: (not m["origin"], m["type"], m["label"]),
            ),
            "member_count": len(component),
        })

    order = {"conflict": 0, "incomplete": 1, "uniform": 2}
    trees.sort(key=lambda t: (
        order[t["verdict"]],
        (t["origins"] or [{"label": ""}])[0]["label"],
    ))
    counts["trees"] = len(trees)
    return {"counts": counts, "trees": trees}


def collect_tree(soil_conn, core_conn, origin_ref: str) -> list[dict]:
    """Collect the whole provenance component containing one origin (§4.3).

    The decide verb files the tree the card shows — and multi-origin
    components (remediation grafts) have several roots — so the walk runs
    BOTH directions from the origin over the inheritance edges and returns
    every live member of the component. The remediation dispatcher matches
    process artifacts on metadata.lane, not scopes, so lane messages stamp
    like any other member without leaving its lane. ~2s: shares the
    full-corpus graph load with the audit (rung-1 caching is the later
    optimization).
    """
    members, parent_of = _load_graph(soil_conn, core_conn)

    origin = uid.add_soil_prefix(uid.strip_prefix(origin_ref))
    if origin not in members:
        raise KeyError(origin)

    neighbors: defaultdict[str, set[str]] = defaultdict(set)
    for child, parents in parent_of.items():
        for par in parents:
            neighbors[child].add(par)
            neighbors[par].add(child)

    found: list[dict] = []
    seen: set[str] = set()
    stack = [origin]
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        m = members[node]
        found.append({
            "uuid": node,
            "kind": m["kind"],
            "type": m["type"],
            "label": m["label"],
            "pinned": m.get("pinned", False),
        })
        stack.extend(neighbors.get(node, ()))
    return found
