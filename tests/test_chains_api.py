"""GET /api/v1/chains/<uuid> — the D8 derived-chain read surface.

Covers resolution from every member plane (File fact / Document fact /
Artifact entity), superseded-member flagging, uniform-scope projection
over live members only, the no-source-link 404, and the auth surface
(JWT-only like the documents read half).
"""

from system.core import get_core
from system.soil import (
    Fact,
    generate_soil_uuid,
    get_soil,
)
from utils import isodatetime

FIN = "11111111-1111-4111-8111-111111111111"
TRI = "22222222-2222-4222-8222-222222222222"


def _make_file_fact(filename="x.pdf", scopes=None):
    data = {"filename": filename, "mime_type": "application/pdf",
            "size": 10, "sha256": f"sha-{filename}"}
    with get_soil() as soil:
        return soil.create_fact(Fact(
            uuid=generate_soil_uuid(),
            _type="File",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data=data,
            metadata={"provider": "docling", "source": "documents_watch",
                      "origin_path": f"Statements/{filename}",
                      "scopes": scopes or []},
            integrity_hash=None,
            fidelity="full",
        ))


def _make_document_fact(file_uuid, scopes=None, superseded_by=None,
                        uuid=None, engine="docling"):
    data = {"label": "doc.json", "content_type": "application/json",
            "format": "docling_document", "sha256": "sha-doc",
            "size": 100, "pages": 2}
    with get_soil() as soil:
        return soil.create_fact(Fact(
            uuid=uuid or generate_soil_uuid(),
            _type="Document",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data=data,
            metadata={"provider": "docling-extractor",
                      "derived_from": file_uuid,
                      "engine": engine, "engine_version": "1.0",
                      "scopes": scopes or []},
            integrity_hash=None,
            fidelity="full",
            superseded_by=superseded_by,
        ))


def _make_artifact(core, label, file_uuid=None, document_uuid=None,
                   scopes=None):
    data = {"label": label, "content": f"content of {label}",
            "content_type": "text/markdown", "scopes": scopes or [],
            "doc_class": "statement"}
    if file_uuid:
        data["source"] = {"file_uuid": file_uuid, "sha256": "deadbeef"}
        if document_uuid:
            data["source"]["document_uuid"] = document_uuid
    uuid = core.entity.create(entity_type="Artifact", data=data)
    core._conn.commit()
    return uuid


def _full_chain(core, file_scopes=None, doc_scopes=None, art_scopes=None):
    """file -> live document -> artifact, returning all three uuids."""
    f = _make_file_fact("statement.pdf", scopes=file_scopes)
    d = _make_document_fact(f, scopes=doc_scopes)
    a = _make_artifact(core, "statement.md", file_uuid=f, document_uuid=d,
                       scopes=art_scopes)
    return f, d, a


# ============================================================================
# Auth surface
# ============================================================================

def test_chain_endpoint_is_jwt_only(client, core, auth_headers_apikey):
    f, d, a = _full_chain(core)
    r = client.get(f"/api/v1/chains/{d}", headers=auth_headers_apikey)
    assert r.status_code == 401


# ============================================================================
# Resolution from every member plane
# ============================================================================

def test_chain_resolves_from_document_entry(client, core, auth_headers):
    f, d, a = _full_chain(core, [FIN], [FIN], [FIN])
    r = client.get(f"/api/v1/chains/{d}", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["entry"]["role"] == "document"
    assert body["entry"]["plane"] == "fact"
    assert body["file"]["uuid"].endswith(f)
    assert body["file"]["origin_path"] == "Statements/statement.pdf"
    assert [doc["uuid"] for doc in body["documents"]] and \
        body["documents"][0]["uuid"].endswith(d)
    assert body["artifacts"][0]["uuid"].endswith(a)
    assert body["artifacts"][0]["type"] == "Artifact"
    assert body["uniform_scopes"] is True
    assert body["live_scopes"] == [FIN]
    assert body["hidden_members"] == 0


def test_chain_resolves_from_file_entry(client, core, auth_headers):
    f, d, a = _full_chain(core, [FIN], [FIN], [FIN])
    r = client.get(f"/api/v1/chains/{f}", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["entry"]["role"] == "file"
    assert body["file"]["uuid"].endswith(f)
    assert len(body["documents"]) == 1
    assert len(body["artifacts"]) == 1


def test_chain_resolves_from_artifact_entry(client, core, auth_headers):
    f, d, a = _full_chain(core, [FIN], [FIN], [FIN])
    r = client.get(f"/api/v1/chains/{a}", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["entry"]["role"] == "artifact"
    assert body["entry"]["plane"] == "entity"
    assert body["file"]["uuid"].endswith(f)


# ============================================================================
# Scope projection
# ============================================================================

def test_chain_mixed_scopes_not_uniform(client, core, auth_headers):
    f, d, a = _full_chain(core, [FIN], [TRI], [TRI])
    r = client.get(f"/api/v1/chains/{f}", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["uniform_scopes"] is False
    assert body["live_scopes"] == sorted({FIN, TRI})


def test_chain_uniform_ignores_superseded_members(client, core, auth_headers):
    """The live members are file + successor doc + artifact; a superseded
    predecessor document carries its historical scopes but must not break
    uniformity (it is history, not a relabel target)."""
    f = _make_file_fact("statement.pdf", scopes=[FIN])
    successor = generate_soil_uuid()
    _make_document_fact(f, scopes=[TRI], superseded_by=successor)
    _make_document_fact(f, scopes=[FIN], uuid=successor)
    a = _make_artifact(core, "statement.md", file_uuid=f,
                       document_uuid=successor, scopes=[FIN])

    r = client.get(f"/api/v1/chains/{f}", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert len(body["documents"]) == 2
    lives = [doc for doc in body["documents"] if doc["live"]]
    assert len(lives) == 1 and lives[0]["uuid"].endswith(successor)
    assert body["uniform_scopes"] is True
    assert body["live_scopes"] == [FIN]


# ============================================================================
# Edges
# ============================================================================

def test_chain_artifact_without_file_link_is_404(client, core, auth_headers):
    a = _make_artifact(core, "smoke capture")
    r = client.get(f"/api/v1/chains/{a}", headers=auth_headers)
    assert r.status_code == 404


def test_chain_unknown_uuid_is_404(client, core, auth_headers):
    r = client.get("/api/v1/chains/does-not-exist", headers=auth_headers)
    assert r.status_code == 404
