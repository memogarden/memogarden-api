"""Restricted API-key capabilities (RFC-013 ingestion register E3).

A key minted with a non-empty capabilities list is a RESTRICTED key: the
auth middleware allows it only on endpoints covered by those
capabilities and 403s everything else. An empty list is unrestricted —
the legacy all-or-nothing behavior every existing key keeps. Issuance
stays operator-gated JWT (RFC-010 invariant); enforcement is read-only
over the key row (auth hot-path invariant).
"""

KNOWN_CAPABILITIES = frozenset(
    {
        "provider_run",
        "provider_push",
        "artifact_write",
        "mg_api",
        "sse",
        "app_drain",
    }
)

# Endpoint names (flask endpoint = "<blueprint>.<function>") each
# capability may call. A restricted key may call the union of its
# capabilities' route sets; everything else is denied.
CAPABILITY_ROUTES = {
    "provider_run": frozenset(
        {
            "api_v1.providers.run_due_providers",  # POST /providers/run (heartbeat poke)
            "api_v1.providers.run_provider",  # POST /providers/<name>/run
            "api_v1.providers.run_account",  # POST /providers/<name>/accounts/<id>/run
        }
    ),
    # Remote provider nodes (MG Android / Terrarium Android): push events
    # and file uploads into the ingest lane over HTTP.
    "provider_push": frozenset(
        {
            "api_v1.providers.push_events",  # POST /providers/<name>/push
        }
    ),
    "artifact_write": frozenset(
        {
            "api_v1.providers.upload_file",  # POST /providers/<name>/files
        }
    ),
    # Client-app capabilities (client-platform spec §10.2/§10.3): what an
    # enrolled client_app's capability-scoped key may call.
    "mg_api": frozenset({"semantic.semantic_api"}),  # POST /mg (RFC-005 verb dispatcher)
    "sse": frozenset({"events.events_stream"}),  # GET /mg/events (SSE stream)
    # spec §7.3 drain endpoint (phase 3): POST /mg/drain — the /mg path
    # family hosts all three client-app data-plane capabilities
    # (mg_api → POST /mg, sse → GET /mg/events, app_drain → POST /mg/drain).
    "app_drain": frozenset({"semantic.drain"}),
}

# Slice A N2 (unified notification layer, memo §8): the verb family
# joins the mg_api route set for APP participation — enrolled client_app
# keys carry mg_api/sse/app_drain ONLY (no entity-write capability), so
# an app that owns triggers/notifications reaches the verbs through the
# mg_api capability it already holds. Scope of record (memo §11 ruling
# 4: "apps create/configure triggers and NEVER manage notifications"):
# apps get trigger verbs + DIRECT-MINT create + creator-scoped update —
# the TERMINAL verbs (withdraw/retire) stay OFF the capability set;
# retirement rides operator sessions and the control lane's
# unrestricted agent-bound key (first-party platform service — RFC-010
# attribution intact). Creator binding is enforced per lane inside the
# verbs (api/notification_lanes.py) — the capability grants ROUTE
# reach, never a wider creator.
_MG_API_NOTIFY_ROUTES = frozenset(
    {
        "api_v1.notifications.create_notification",  # POST /notifications
        "api_v1.notifications.update_notification",  # PATCH /notifications/<uuid>
        "api_v1.triggers.create_trigger",  # POST /triggers
        "api_v1.triggers.update_trigger",  # PATCH /triggers/<uuid>
        "api_v1.triggers.cancel_trigger",  # POST /triggers/<uuid>/cancel
    }
)
CAPABILITY_ROUTES["mg_api"] = CAPABILITY_ROUTES["mg_api"] | _MG_API_NOTIFY_ROUTES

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
    "sse": ("May open the SSE event stream (GET /mg/events), bounded by the key's scope grants."),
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
