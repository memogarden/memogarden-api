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

The unified queue (RFC-017 Phase 2): decision-ready origins that are still
undecided — uniform-Triage trees plus Triage-stamped singles — join
entity origins (ConversationLog/Calendar/Task/Recurrence, no derivation,
§4.5 decision-ready at ingest) and tada task-Events (Event facts with
``data.kind='task'``, memogarden#13's shape — §4.2 Task origins,
deliberately outside FACT_TYPES so gcal Events stay calendar-governed).
Undecided ≡ the Triage stamp (operator ruling: ``[]`` is a decision whose
content is nothing; scopeless is pre-policy legacy). The §4.5 gate blocks
queue entry while a non-parked Document lacks its Artifact successor
(derivation in flight).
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

# Kind chips for the unified queue (RFC-017 Phase 2): view-only grouping of
# origins. Chats/calendars/tasks are core-entity origins (no derivation —
# decision-ready at ingest, §4.5); Notes and authored Artifacts are the
# authored surfaces. Tada tasks land as Event facts with data.kind='task'
# (memogarden#13's shape) — they are §4.2 Task origins, so they join the
# queue as task-kind cards rather than staying Facts-tab-only.
ORIGIN_KINDS = {
    "Email": "emails",
    "File": "files",
    "Document": "files",
    "Message": "chats",
    "Note": "authored",
    "Artifact": "authored",
    "ConversationLog": "chats",
    "Calendar": "calendars",
    "Task": "tasks",
    "Event": "tasks",
    "Recurrence": "tasks",
}
# Core entity types that act as origins in the unified queue. Recurrence =
# a tada task's recurrence rule entity — stamps entity-only like the others.
ENTITY_ORIGIN_TYPES = ("ConversationLog", "Calendar", "Task", "Recurrence")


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
        f"""SELECT uuid, _type, canonical_at, realized_at,
                   json_extract(metadata, '$.scopes') AS scopes,
                   json_extract(metadata, '$.derived_from') AS derived_from,
                   json_extract(metadata, '$.pinned') AS pinned,
                   json_extract(metadata, '$.engine') AS engine,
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
            # §4.5 gate: engine=manual marks a parked derivation (ready);
            # any other engine on an unfinished chain is derivation in flight.
            "engine": row["engine"],
            "canonical_at": row["canonical_at"] or row["realized_at"],
        }
        if row["derived_from"]:
            derived_from[prefixed] = row["derived_from"]
    artifact_source: dict[str, dict] = {}
    for row in core_conn.execute(
        "SELECT uuid, created_at, data FROM entity WHERE type = 'Artifact' "
        "AND superseded_by IS NULL"
    ):
        data = _loads(row["data"])
        members[uid.add_core_prefix(row["uuid"])] = {
            "kind": "entity",
            "type": "Artifact",
            "label": (data.get("label") or row["uuid"])[:70],
            "scopes": [s for s in (data.get("scopes") or []) if s],
            "pinned": bool(data.get("pinned")),
            "engine": None,
            "canonical_at": row["created_at"],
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
        {"counts": {...}, "trees": [...], "queue": [...], "entity_queue":
        [...]} — trees sorted conflict → incomplete → uniform (undecided
        uniform trees are routed to the queue instead), each as
        {verdict, scopes, origins, members, member_count, kind, undecided,
        deriving} with per-member
        {uuid, kind, type, label, scope, scopes, origin, parent, depth}.
        The queue holds decision-ready undecided origins: 1-member singles,
        uniform-Triage trees (newest first), and tada task-Event cards
        (member_count 0 — Events are not graph members; a decide stamps
        the single fact); entity_queue holds Triage-stamped
        ConversationLog/Calendar/Task/Recurrence cards.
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
    queue_trees: list[dict] = []
    counts = {
        "components": len(components),
        "evaluated": 0,
        "uniform": 0,
        "conflict": 0,
        "incomplete": 0,
        "not_evaluable": 0,
        "origins_to_review": 0,
        "queue": 0,
        "deriving": 0,
        "queue_by_kind": defaultdict(int),
    }

    def is_deriving(component: set | list) -> bool:
        """§4.5 decision-ready gate: derivation settled?

        A non-parked Document fact without a live Artifact successor is
        derivation in flight — its tree may still grow, so it is not
        decision-ready yet. engine=manual is the parked state (the manual
        review stage routes INTO the queue, §4.5); succeeded chains have
        their Artifact. Spans don't gate (not scope-bearing, not members).
        """
        for c in component:
            m = members[c]
            if m["type"] != "Document" or m.get("engine") == "manual":
                continue
            if not any(members[x]["type"] == "Artifact"
                       for x in children_of.get(c, ())):
                return True
        return False

    def queue_by_kind(origin_type: str, n: int = 1):
        kind = ORIGIN_KINDS.get(origin_type, "other")
        counts["queue_by_kind"][kind] += n
        return kind

    # member_view closes over these; singles route before the BFS fills them.
    depth_of: dict[str, int] = {}
    best_parent: dict[str, str | None] = {}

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
        depth_of = {}
        best_parent = {}
        bfs = deque((o, None, 0) for o in origins)
        while bfs:
            node, par, hops = bfs.popleft()
            if node in depth_of and depth_of[node] <= hops:
                continue
            depth_of[node] = hops
            best_parent[node] = par
            for child in children_of.get(node, ()):
                bfs.append((child, node, hops + 1))

        tree = {
            "verdict": verdict,
            "scopes": sorted(distinct),
            "origins": [member_view(o) for o in origins],
            "members": sorted(
                (member_view(c) for c in component),
                key=lambda m: (not m["origin"], m["type"], m["label"]),
            ),
            "member_count": len(component),
            "kind": ORIGIN_KINDS.get(members[origins[0]]["type"], "other")
            if origins else "other",
            # queue ordering: newest member activity first (singles carry
            # their own; component trees would otherwise tie at "" and
            # fall into arbitrary union-find order)
            "canonical_at": max(
                (members[c].get("canonical_at") or "" for c in component),
                default="",
            ),
        }
        # Undecided = no member carries a real (non-Triage) scope anywhere.
        # A pinned member holding a real scope counts — the pin IS its own
        # ruling. Only uniform trees can be undecided (conflicts have ≥2
        # distinct scopes by construction; incompletes have unstamped
        # members the decide verb would settle wholesale anyway — they stay
        # in the review list).
        undecided = not any(
            s != triage_uuid
            for c in component
            for s in members[c]["scopes"]
        )
        tree["undecided"] = undecided
        tree["deriving"] = is_deriving(component) if undecided else False
        if undecided and verdict == "uniform":
            if tree["deriving"]:
                # §4.5 gate: derivation unsettled — counted, not queued.
                counts["deriving"] += 1
            else:
                counts["queue"] += 1
                counts["queue_by_kind"][tree["kind"]] += 1
                queue_trees.append(tree)
            continue
        trees.append(tree)

    # ---- singles pass: zero-edge members never form components ------------
    # A fact with no inheritance edges is its own tree of one. Triage-
    # stamped singles (undecided ≡ the Triage stamp: operator ruling —
    # `[]` is a decision, scopeless is pre-policy legacy) route into the
    # unified queue as 1-member cards; everything else stays uncounted, as
    # before the queue existed. (Components are built over EDGED nodes, so
    # this pass is where the old Facts-tab queue becomes tree-shaped.)
    for uuid_, m in members.items():
        if uuid_ in nodes:
            continue
        if effective_scope(uuid_) != TRIAGE_MARK:
            continue
        if is_deriving([uuid_]):
            counts["deriving"] += 1
            continue
        kind = queue_by_kind(m["type"])
        counts["queue"] += 1
        queue_trees.append({
            "verdict": "not_evaluable",
            "kind": kind,
            "scopes": [],
            "origins": [member_view(uuid_)],
            "members": [member_view(uuid_)],
            "member_count": 1,
            "undecided": True,
            "deriving": False,
            "canonical_at": m.get("canonical_at"),
        })

    # ---- tada task-Events (§4.2 Task origins, memogarden#13's shape) -----
    # Tada tasks land as Event facts with data.kind='task', decision-ready
    # at ingest. Event is deliberately NOT in FACT_TYPES (gcal Events must
    # stay governed by the calendars tab and the RFC-014 ladder/backfill
    # dialog, not the queue), so these facts are neither universe members
    # nor singles-pass candidates — the singles pass only walks `members`.
    # There is no zero-edge check to make here: an Event cannot edge into
    # the graph at all (both edge endpoints must be members), so every hit
    # is trivially its own tree of one. The members/nodes exclusions below
    # are pure belt-and-braces for that same reason. The json_each +
    # NOT EXISTS idiom mirrors the entity pass: an Event that ALSO carries
    # a non-Triage scope is decided, not undecided. Card fields mirror the
    # singles pass exactly (what the console's generic queue renderer
    # reads); member_count is 0 because the Event is not a graph member —
    # a decide on the origin stamps the single fact (decide-verb amend
    # path in api/v1/operator.py).
    for row in soil_conn.execute(
        """SELECT uuid, canonical_at, realized_at, data, metadata FROM item
           WHERE superseded_by IS NULL AND _type = 'Event'
           AND json_extract(data, '$.kind') = 'task'
           AND EXISTS (SELECT 1 FROM json_each(metadata, '$.scopes') je
                       WHERE je.value = ?)
           AND NOT EXISTS (SELECT 1 FROM json_each(metadata, '$.scopes') je2
                           WHERE je2.value <> ?)""",
        (triage_uuid, triage_uuid),
    ):
        prefixed = uid.add_soil_prefix(uid.strip_prefix(row["uuid"]))
        # Belt-and-braces (see pass comment): Events can be neither.
        if prefixed in members or prefixed in nodes:
            continue
        data = _loads(row["data"])
        meta = _loads(row["metadata"])
        label = (data.get("title") or data.get("name") or row["uuid"])[:70]
        kind = queue_by_kind("Event")
        counts["queue"] += 1
        origin_view = {
            "uuid": prefixed,
            "kind": "fact",
            "type": "Event",
            "label": label,
            "scope": TRIAGE_MARK,
            "scopes": [triage_uuid],
            "pinned": bool(meta.get("pinned")),
            "origin": True,
            "parent": None,
            "depth": 0,
        }
        queue_trees.append({
            "verdict": "not_evaluable",
            "kind": kind,
            "scopes": [],
            "origins": [origin_view],
            "members": [origin_view],
            "member_count": 0,
            "undecided": True,
            "deriving": False,
            "canonical_at": row["canonical_at"] or row["realized_at"],
        })

    # ---- entity origins (chats/calendars/tasks, RFC-017 Phase 2) ---------
    # Not part of the fact universe (no derivation — decision-ready at
    # ingest, §4.5); undecided ≡ the Triage stamp, same predicate as the
    # facts tab. Chats report their member count via the v1 name-as-jid
    # link (metadata.wa_chat_jid) so the decide confirm can size the
    # chat-level cascade.
    entity_queue: list[dict] = []
    for row in core_conn.execute(
        f"""SELECT uuid, type, created_at, data FROM entity
            WHERE superseded_by IS NULL
            AND type IN ({",".join("?" * len(ENTITY_ORIGIN_TYPES))})
            AND EXISTS (SELECT 1 FROM json_each(data, '$.scopes') je
                        WHERE je.value = ?)
            AND NOT EXISTS (SELECT 1 FROM json_each(data, '$.scopes') je2
                            WHERE je2.value <> ?)""",
        (*ENTITY_ORIGIN_TYPES, triage_uuid, triage_uuid),
    ):
        data = _loads(row["data"])
        label = (data.get("title") or data.get("name") or row["uuid"])[:70]
        member_count = 0
        if row["type"] == "ConversationLog":
            chat_key = data.get("chat") or data.get("title")
            if chat_key:
                member_count = soil_conn.execute(
                    """SELECT COUNT(*) AS n FROM item
                       WHERE superseded_by IS NULL AND _type IN (?, ?)
                       AND json_extract(metadata, '$.wa_chat_jid') = ?""",
                    ("Message", "File", chat_key),
                ).fetchone()["n"]
        kind = queue_by_kind(row["type"])
        counts["queue"] += 1
        entity_queue.append({
            "entity": True,
            "verdict": "undecided",
            "kind": kind,
            "uuid": uid.add_core_prefix(row["uuid"]),
            "type": row["type"],
            "label": label,
            "scopes": [TRIAGE_MARK],
            "member_count": member_count,
            "undecided": True,
            "deriving": False,
            "canonical_at": row["created_at"],
            "origins": [],
            "members": [],
        })

    order = {"conflict": 0, "incomplete": 1, "uniform": 2}
    trees.sort(key=lambda t: (
        order[t["verdict"]],
        (t["origins"] or [{"label": ""}])[0]["label"],
    ))
    # Queue: entities first (largest blast radius), then tree cards newest
    # first — fresh arrivals on top, matching the triage queue idiom.
    entity_queue.sort(key=lambda e: (e["kind"], -(e.get("member_count") or 0)))
    queue_trees.sort(
        key=lambda t: t.get("canonical_at") or "", reverse=True)
    counts["queue_by_kind"] = dict(counts["queue_by_kind"])
    counts["trees"] = len(trees)
    return {
        "counts": counts,
        "trees": trees,
        "queue": queue_trees,
        "entity_queue": entity_queue,
    }


def collect_tree(soil_conn, core_conn, origin_ref: str) -> list[dict]:
    """Collect the whole provenance component containing one origin (§4.3).

    The decide verb files the tree the card shows — and multi-origin
    components (remediation grafts) have several roots — so the walk runs
    BOTH directions from the origin over the inheritance edges and returns
    every live member of the component. The remediation dispatcher matches
    process artifacts on metadata.lane, not scopes, so lane messages stamp
    like any other member without leaving the lane. ~2s: shares the
    full-corpus graph load with the audit (rung-1 caching is the later
    optimization). Batch callers: use collect_trees instead.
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


def collect_trees(soil_conn, core_conn, refs: list[str]) -> dict[str, list[dict] | None]:
    """Collect whole components for many origins in ONE graph load.

    The decide verb's plan phase must not call collect_tree per origin —
    each is a ~2s full-corpus walk, so a 100-origin bulk blew the 30s
    worker timeout (code-review P0, 2026-12-07). One _load_graph, then a
    per-ref component walk over the shared edges; a ref outside the
    universe maps to None (the caller reports the failure) instead of
    raising, so one stale ref can't kill the batch.
    """
    members, parent_of = _load_graph(soil_conn, core_conn)
    neighbors: defaultdict[str, set[str]] = defaultdict(set)
    for child, parents in parent_of.items():
        for par in parents:
            neighbors[child].add(par)
            neighbors[par].add(child)

    out: dict[str, list[dict] | None] = {}
    for ref in refs:
        origin = uid.add_soil_prefix(uid.strip_prefix(ref))
        if origin not in members:
            out[ref] = None
            continue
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
        out[ref] = found
    return out
