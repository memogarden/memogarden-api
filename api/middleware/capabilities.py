"""Restricted API-key capabilities (RFC-013 ingestion register E3).

A key minted with a non-empty capabilities list is a RESTRICTED key: the
auth middleware allows it only on endpoints covered by those
capabilities and 403s everything else. An empty list is unrestricted —
the legacy all-or-nothing behavior every existing key keeps. Issuance
stays operator-gated JWT (RFC-010 invariant); enforcement is read-only
over the key row (auth hot-path invariant).
"""

KNOWN_CAPABILITIES = frozenset({
    "provider_run", "provider_push", "artifact_write",
    "mg_api", "sse", "app_drain",
})

# Endpoint names (flask endpoint = "<blueprint>.<function>") each
# capability may call. A restricted key may call the union of its
# capabilities' route sets; everything else is denied.
CAPABILITY_ROUTES = {
    "provider_run": frozenset({
        "api_v1.providers.run_due_providers",   # POST /providers/run (heartbeat poke)
        "api_v1.providers.run_provider",        # POST /providers/<name>/run
        "api_v1.providers.run_account",         # POST /providers/<name>/accounts/<id>/run
    }),
    # Remote provider nodes (MG Android / Terrarium Android): push events
    # and file uploads into the ingest lane over HTTP.
    "provider_push": frozenset({
        "api_v1.providers.push_events",         # POST /providers/<name>/push
    }),
    "artifact_write": frozenset({
        "api_v1.providers.upload_file",         # POST /providers/<name>/files
    }),
    # Client-app capabilities (client-platform spec §10.2/§10.3): what an
    # enrolled client_app's capability-scoped key may call.
    "mg_api": frozenset({"semantic.semantic_api"}),   # POST /mg (RFC-005 verb dispatcher)
    "sse": frozenset({"events.events_stream"}),       # GET /mg/events (SSE stream)
    # spec §7.3 drain endpoint (phase 3): POST /mg/drain — the /mg path
    # family hosts all three client-app data-plane capabilities
    # (mg_api → POST /mg, sse → GET /mg/events, app_drain → POST /mg/drain).
    "app_drain": frozenset({"semantic.drain"}),
}

CAPABILITY_DESCRIPTIONS = {
    "provider_run": (
        "May request provider runs (POST /providers/.../run). Cannot read "
        "or write facts, entities, keys, or provider config."
    ),
    "provider_push": (
        "May push ingest events to push providers (POST /providers/<name>/push). "
        "Cannot read facts, entities, keys, or provider config."
    ),
    "artifact_write": (
        "May upload file bytes to push providers (POST /providers/<name>/files) — "
        "each upload lands as a File fact in the shared AttachmentStore. Cannot "
        "read facts, entities, keys, or provider config."
    ),
    "mg_api": (
        "May call the /mg semantic verb surface (POST /mg), bounded by the "
        "key's scope grants (RFC-005/RFC-011)."
    ),
    "sse": (
        "May open the SSE event stream (GET /mg/events), bounded by the "
        "key's scope grants."
    ),
    "app_drain": (
        "May drain the app's local store into Core (POST /mg/drain, "
        "client-platform spec §7.3). One-way local→Core batches keyed "
        "on the app's internal uuids; cannot read facts, entities, "
        "keys, or provider config."
    ),
}


def validate_capabilities(caps: list[str] | None) -> list[str]:
    """Validate a capabilities list at mint/update time."""
    caps = list(caps or [])
    unknown = set(caps) - KNOWN_CAPABILITIES
    if unknown:
        raise ValueError(
            "unknown capabilities: %s (known: %s)"
            % (", ".join(sorted(unknown)), ", ".join(sorted(KNOWN_CAPABILITIES)))
        )
    return caps
