"""Shared EntityDelta + Action fact writer for the notification/trigger
verb family (Slice A N2).

The delta shape is the provider_runtime upsert machinery's generic
field-diff (ops.changed = {field: {from, to}}) — verbs mirror it (the
12-12 precedent). Since W2 (2026-12-30), handle_edit and handle_fold
also emit EntityDelta in the same state transaction (direct
soil.create_fact writers, NOT record_verb_write — their with_audit
Action facts must not double up), metadata source "semantic_api"
(lane "entity_edit" / "conversation_fold"). metadata.source carries
the lane stamp the recursion guards read (memo §7 step 5):
"notifications_api" for creator lanes, "memogarden-control" for the
evaluation lane; metadata.lane names the lane. Every verb write lands
an Action fact alongside (RFC-010 attribution — the events.py/withdraw
precedent).
"""

from system.soil import Fact, generate_soil_uuid
from utils import isodatetime, uid


def record_verb_write(
    soil,
    *,
    entity_id: str,
    entity_type: str,
    previous_hash: str,
    new_hash: str,
    changed: dict,
    source: str,
    lane: str,
    operation: str,
    params: dict,
    actor,
    actor_type,
) -> str:
    """Write the EntityDelta + Action fact pair inside the CALLER's soil
    write transaction. Returns the delta uuid. `changed` maps field →
    {"from", "to"}; empty changed (idempotent no-op) is the CALLER's
    early return — this helper is only called when something changed.
    """
    now = isodatetime.now()
    delta_uuid = generate_soil_uuid()
    soil.create_fact(
        Fact(
            uuid=delta_uuid,
            _type="EntityDelta",
            realized_at=now,
            canonical_at=now,
            data={
                # entity_uuid per the entitydelta schema (core_-prefixed);
                # entity_id mirrors it plain because the RFC-008 orphan
                # checker reads data.entity_id.
                "entity_uuid": uid.add_core_prefix(entity_id),
                "entity_id": entity_id,
                "entity_type": entity_type,
                "commit": new_hash,
                "parent": previous_hash,
                "ops": {"changed": changed},
            },
            metadata={"source": source, "lane": lane},
            integrity_hash=None,  # computed by create_fact
            fidelity="full",
        )
    )
    soil.create_fact(
        Fact(
            uuid=generate_soil_uuid(),
            _type="Action",
            realized_at=now,
            canonical_at=now,
            data={
                "actor": actor,
                "actor_type": actor_type,
                "operation": operation,
                "params": params,
                "context": (f"{entity_type} verb-family write ({operation}) via the {lane} lane"),
            },
            integrity_hash=None,
            fidelity="full",
        )
    )
    return delta_uuid


def synthesize_etag(*parts) -> str:
    """The synthesized content etag driving the upsert no-op rule (the
    contract's SYNTHESIZED etag; Android provides none, verbs synthesize
    over the rendered state). Canonical JSON over the given parts —
    dict parts serialize with sorted keys so field order never churns
    the hash."""
    import hashlib
    import json

    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
