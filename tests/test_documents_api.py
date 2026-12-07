"""GET/POST remediation-loop surfaces — the documents read half + the
artifact flag mint.

- GET  /api/v1/documents            — list (engine/derived_from/live filters)
- GET  /api/v1/documents/<uuid>     — detail incl. chain + derived + requests
                                       + source_file (the original File)
- GET  /api/v1/documents/<uuid>/payload — the engine payload's store bytes
- GET  /api/v1/documents/<uuid>/file    — the original file's store bytes
- GET  /api/v1/artifacts/<uuid>     — document block enriched + remediation
                                       causation chain read-back
- POST /api/v1/artifacts/<uuid>/flag — mint the remediation-request Message
                                       + the `triggers` relation

JWT-only (operator surface); §4.5-gated via scope_access. The uuid
conventions bite here: generate_soil_uuid() returns PREFIXED uuids and
item.uuid stores them prefixed — expectations normalize with add_soil_
prefix / endswith, never double-prefix.
"""

import json

from system.soil import (
    Fact,
    SystemRelation,
    current_day,
    generate_soil_uuid,
    get_soil,
)
from utils import isodatetime

FIXTURE_PDF = b"%PDF-1.4 minimal fixture\n"
DOC_PAYLOAD = {"schema_name": "DoclingDocument", "version": "2.153.0", "tables": []}


def _make_file_fact(filename: str, content_path: str | None = None,
                          mime_type: str = "application/pdf") -> str:
    data = {
        "filename": filename,
        "mime_type": mime_type,
        "size": len(FIXTURE_PDF),
        "sha256": f"sha-{filename}",
    }
    if content_path:
        data["content_path"] = content_path
    with get_soil() as soil:
        return soil.create_fact(Fact(
            uuid=generate_soil_uuid(),
            _type="File",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data=data,
            metadata={"provider": "docling", "source": "documents_watch",
                      "scopes": []},
            integrity_hash=None,
            fidelity="full",
        ))


def _make_document_fact(file_uuid: str, engine: str = "docling",
                        content_path: str | None = None,
                        superseded_by: str | None = None,
                        payload: dict | None = None,
                        uuid: str | None = None,
                        scopes: list | None = None) -> str:
    """One Document fact. superseded_by is the row's own pointer — to
    model "successor supersedes predecessor", pre-generate the
    successor's uuid, create the PREDECESSOR with superseded_by=<it>,
    then create the successor with uuid=<it>."""
    payload = DOC_PAYLOAD if payload is None else payload
    data = {
        "label": f"doc-{engine}.json",
        "content_type": "application/json",
        "format": "docling_document" if engine == "docling" else "glm_ocr_document",
        "sha256": f"sha-{engine}",
        "size": 100,
        "pages": 2,
    }
    if content_path:
        data["content_path"] = content_path
    with get_soil() as soil:
        return soil.create_fact(Fact(
            uuid=uuid or generate_soil_uuid(),
            _type="Document",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data=data,
            metadata={"provider": "docling-extractor", "derived_from": file_uuid,
                      "engine": engine, "engine_version": "1.0",
                      "scopes": scopes},
            integrity_hash=None,
            fidelity="full",
            superseded_by=superseded_by,
        ))


def _make_artifact(core, label: str, file_uuid: str | None = None,
                   document_uuid: str | None = None,
                   scopes: list | None = None) -> str:
    data = {
        "label": label,
        "content": f"content of {label}",
        "content_type": "text/markdown",
        "scopes": scopes or [],
        "doc_class": "statement",
        "classification": {"method": "rules-v2", "confidence": "high",
                           "evidence": [],
                           "structure": {"tables": 1, "transaction_tables": 0,
                                         "transaction_rows": 0},
                           "institution": None, "period": None},
    }
    if file_uuid:
        data["source"] = {"file_uuid": file_uuid,
                          "sha256": "deadbeef"}
        if document_uuid:
            data["source"]["document_uuid"] = document_uuid
    uuid = core.entity.create(entity_type="Artifact", data=data)
    core._conn.commit()
    return uuid


def _link_result_of(message_uuid: str, document_uuid: str) -> str:
    with get_soil() as soil:
        return soil.create_relation(SystemRelation(
            uuid=generate_soil_uuid(),
            kind="result_of",
            source=document_uuid,
            source_type="item",
            target=message_uuid,
            target_type="item",
            created_at=current_day(),
        ))


# ============================================================================
# Auth surface
# ============================================================================

def test_document_endpoints_are_jwt_only(client, core, auth_headers_apikey):
    att = _make_file_fact("x.pdf")
    doc = _make_document_fact(att)
    for path in (
        "/api/v1/documents",
        f"/api/v1/documents/{doc}",
        f"/api/v1/documents/{doc}/payload",
        f"/api/v1/documents/{doc}/file",
    ):
        r = client.get(path, headers=auth_headers_apikey)
        assert r.status_code == 401, path


def test_flag_is_jwt_only(client, core, auth_headers_apikey):
    att = _make_file_fact("x.pdf")
    artifact = _make_artifact(core, "bill", file_uuid=att)
    r = client.post(f"/api/v1/artifacts/{artifact}/flag",
                    json={"reason": "tables missing"},
                    headers=auth_headers_apikey)
    assert r.status_code == 401


# ============================================================================
# GET /documents — list
# ============================================================================

def test_list_documents_rows_and_filters(client, core, auth_headers):
    att = _make_file_fact("a.pdf")
    d1 = _make_document_fact(att, engine="docling")
    d2 = _make_document_fact(att, engine="glm-ocr", scopes=["scope-x"])

    r = client.get("/api/v1/documents", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    uuids = {d["uuid"] for d in body["documents"]}
    assert body["total"] == 2
    assert uuids == {d1, d2}
    row = next(d for d in body["documents"] if d["uuid"] == d2)
    assert row["engine"] == "glm-ocr"
    assert row["format"] == "glm_ocr_document"
    assert row["live"] is True
    assert row["derived_from"] == att  # prefixed as stored; add_soil_prefix idempotent
    # SG-9 scope labels ride the listing (artilab list chips, 2026-12-04)
    assert row["scopes"] == ["scope-x"]

    r = client.get("/api/v1/documents?engine=docling", headers=auth_headers)
    assert {d["uuid"] for d in r.get_json()["documents"]} == {d1}

    r = client.get(f"/api/v1/documents?derived_from={att}", headers=auth_headers)
    assert r.get_json()["total"] == 2


def test_list_documents_live_filter(client, core, auth_headers):
    att = _make_file_fact("b.pdf")
    v2_uuid = generate_soil_uuid()  # the glm-ocr successor
    v1 = _make_document_fact(att, engine="docling", superseded_by=v2_uuid)
    v2 = _make_document_fact(att, engine="glm-ocr", uuid=v2_uuid)

    r = client.get("/api/v1/documents?live=true", headers=auth_headers)
    uuids = {d["uuid"] for d in r.get_json()["documents"]}
    assert uuids == {v2}

    r = client.get("/api/v1/documents?live=false", headers=auth_headers)
    uuids = {d["uuid"] for d in r.get_json()["documents"]}
    assert uuids == {v1}

    r = client.get("/api/v1/documents?live=bogus", headers=auth_headers)
    assert r.status_code == 400


# ============================================================================
# GET /documents/<uuid> — detail
# ============================================================================

def test_document_detail_chain_and_derived(client, core, auth_headers):
    att = _make_file_fact("c.pdf")
    v2_uuid = generate_soil_uuid()
    v1 = _make_document_fact(att, engine="docling", superseded_by=v2_uuid)
    v2 = _make_document_fact(att, engine="glm-ocr", uuid=v2_uuid)
    artifact = _make_artifact(core, "stale bill", file_uuid=att,
                              document_uuid=v1)

    r = client.get(f"/api/v1/documents/{v2}", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["document"]["uuid"] == v2
    assert body["document"]["live"] is True
    chain_uuids = {c["uuid"] for c in body["chain"]}
    assert chain_uuids == {v1, v2}
    v2_row = next(c for c in body["chain"] if c["uuid"] == v2)
    assert v2_row["live"] is True
    v1_row = next(c for c in body["chain"] if c["uuid"] == v1)
    assert v1_row["live"] is False and v1_row["superseded_by"] == v2
    # The artifact still derives from v1 (re-derivation is the handler's
    # job) — so v2 has no derived artifacts and v1 carries it.
    assert body["derived_artifacts"] == []
    d1 = client.get(f"/api/v1/documents/{v1}", headers=auth_headers).get_json()
    assert d1["derived_artifacts"] == [
        {"uuid": f"core_{artifact}", "label": "stale bill", "doc_class": "statement"}
    ]  # artifact uuids surface core_-prefixed (the API convention)
    assert d1["requests"] == []


def test_document_detail_404(client, core, auth_headers):
    r = client.get("/api/v1/documents/soil_does-not-exist", headers=auth_headers)
    assert r.status_code == 404


# ============================================================================
# POST /artifacts/<uuid>/flag — the remediation request mint
# ============================================================================

def test_flag_mints_message_and_triggers_relation(client, core, auth_headers):
    att = _make_file_fact("d.pdf")
    doc = _make_document_fact(att)
    artifact = _make_artifact(core, "scan with lost table",
                              file_uuid=att, document_uuid=doc,
                              scopes=["scope-fin"])

    # Snapshot the artifact row: flagging must never touch it (the
    # request lives on the Message + relation, not artifact.data).
    before = core._conn.execute(
        "SELECT data, updated_at FROM entity WHERE uuid = ?", (artifact,)
    ).fetchone()

    r = client.post(f"/api/v1/artifacts/{artifact}/flag",
                    json={"reason": "the loan table is linearized"},
                    headers=auth_headers)
    assert r.status_code == 201
    body = r.get_json()
    msg_uuid = body["message"]["uuid"]
    assert body["message"]["protocol"] == "remediation.request.v1"
    assert body["message"]["lane"] == "triage"

    after = core._conn.execute(
        "SELECT data, updated_at FROM entity WHERE uuid = ?", (artifact,)
    ).fetchone()
    assert (after["data"], after["updated_at"]) == (before["data"], before["updated_at"])

    # The fact: Message type, JSON payload profile, SG-9 marker, scopes.
    with get_soil() as soil:
        fact = soil.get_fact(msg_uuid)
        assert fact is not None and fact._type == "Message"
        assert fact.metadata["protocol"] == "remediation.request.v1"
        assert fact.metadata["lane"] == "triage"
        assert fact.metadata["derived_from"].endswith(att)
        assert fact.metadata["scopes"] == ["scope-fin"]  # SG-9 fallback
        payload = json.loads(fact.data["body"])
        assert payload["action"] == "remediate"
        assert payload["artifact_uuid"].endswith(artifact)
        assert payload["document_uuid"] == doc
        assert payload["file_uuid"] == att
        assert payload["engine"] == "glm-ocr"
        assert payload["reason"] == "the loan table is linearized"
        assert fact.data["content_type"] == "application/json"

        # The relation: artifact —triggers→ message (the kind's first user).
        rels = soil.get_relations(source=artifact, kind="triggers")
        assert len(rels) == 1
        assert rels[0].source_type == "entity"
        assert rels[0].target_type == "item"
        assert rels[0].target == msg_uuid
        assert body["relation_uuid"] == rels[0].uuid


def test_flag_payload_file_uuid_matches_artifact_source(client, core, auth_headers):
    att = _make_file_fact("e.pdf")
    artifact = _make_artifact(core, "no doc yet", file_uuid=att)
    r = client.post(f"/api/v1/artifacts/{artifact}/flag",
                    json={"reason": "backfill never reached it"}, headers=auth_headers)
    assert r.status_code == 201
    with get_soil() as soil:
        fact = soil.get_fact(r.get_json()["message"]["uuid"])
        payload = json.loads(fact.data["body"])
        assert payload["file_uuid"].endswith(att)
        assert payload["document_uuid"] is None


def test_flag_requires_reason(client, core, auth_headers):
    att = _make_file_fact("f.pdf")
    artifact = _make_artifact(core, "x", file_uuid=att)
    r = client.post(f"/api/v1/artifacts/{artifact}/flag", json={}, headers=auth_headers)
    assert r.status_code == 400
    r = client.post(f"/api/v1/artifacts/{artifact}/flag",
                    json={"reason": "   "}, headers=auth_headers)
    assert r.status_code == 400


def test_flag_rejects_artifacts_without_source(client, core, auth_headers):
    artifact = _make_artifact(core, "captured note")
    r = client.post(f"/api/v1/artifacts/{artifact}/flag",
                    json={"reason": "why not"}, headers=auth_headers)
    assert r.status_code == 400


def test_flag_404_unknown_artifact(client, core, auth_headers):
    r = client.post("/api/v1/artifacts/core_unknown/flag",
                    json={"reason": "x"}, headers=auth_headers)
    assert r.status_code == 404


# ============================================================================
# Causation chain read-back — artifact detail
# ============================================================================

def test_artifact_detail_document_block_and_pending_chain(client, core, auth_headers):
    att = _make_file_fact("g.pdf")
    doc = _make_document_fact(att)
    artifact = _make_artifact(core, "h", file_uuid=att, document_uuid=doc)

    r = client.get(f"/api/v1/artifacts/{artifact}", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["document"]["uuid"] == doc
    assert body["document"]["engine"] == "docling"
    assert body["document"]["format"] == "docling_document"
    assert body["document"]["live"] is True
    assert body["remediation"] == []


def test_artifact_detail_shows_request_then_outcome(client, core, auth_headers):
    att = _make_file_fact("h.pdf")
    v2_uuid = generate_soil_uuid()
    doc = _make_document_fact(att, superseded_by=v2_uuid)  # docling, stale once v2 exists
    v2 = _make_document_fact(att, engine="glm-ocr", uuid=v2_uuid)
    artifact = _make_artifact(core, "i", file_uuid=att, document_uuid=doc)

    # Flag → detail shows the request as PENDING (no outcome Document).
    r = client.post(f"/api/v1/artifacts/{artifact}/flag",
                    json={"reason": "garbled"}, headers=auth_headers)
    msg_uuid = r.get_json()["message"]["uuid"]

    detail = client.get(f"/api/v1/artifacts/{artifact}", headers=auth_headers).get_json()
    assert len(detail["remediation"]) == 1
    req = detail["remediation"][0]
    assert req["uuid"] == msg_uuid
    assert req["reason"] == "garbled"
    assert req["engine"] == "glm-ocr"
    assert req["outcomes"] == []

    # The handler's side: the successor Document answers with result_of.
    _link_result_of(msg_uuid, v2)

    detail = client.get(f"/api/v1/artifacts/{artifact}", headers=auth_headers).get_json()
    outcomes = detail["remediation"][0]["outcomes"]
    assert len(outcomes) == 1
    assert outcomes[0]["uuid"] == v2
    assert outcomes[0]["engine"] == "glm-ocr"
    assert outcomes[0]["live"] is True

    # Document detail reflects the same chain from the other side.
    d = client.get(f"/api/v1/documents/{v2}", headers=auth_headers).get_json()
    assert d["document"]["live"] is True
    assert len(d["requests"]) == 1
    assert d["requests"][0]["uuid"] == msg_uuid
    assert d["requests"][0]["body"]["reason"] == "garbled"


def test_document_detail_ignores_nonremediation_messages(client, core, auth_headers):
    """Only remediation.protocol Messages surface as requests — a plain
    conversation Message (legacy shape) never shows up."""
    att = _make_file_fact("j.pdf")
    doc = _make_document_fact(att)
    artifact = _make_artifact(core, "k", file_uuid=att, document_uuid=doc)

    with get_soil() as soil:
        chat = soil.create_fact(Fact(
            uuid=generate_soil_uuid(),
            _type="Message",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data={"sender": "alice", "fragments": []},
            metadata={},
            integrity_hash=None,
            fidelity="full",
        ))
        soil.create_relation(SystemRelation(
            uuid=generate_soil_uuid(),
            kind="result_of",
            source=doc,
            source_type="item",
            target=chat,
            target_type="item",
            created_at=current_day(),
        ))

    r = client.get(f"/api/v1/documents/{doc}", headers=auth_headers)
    assert r.get_json()["requests"] == []
    r = client.get(f"/api/v1/artifacts/{artifact}", headers=auth_headers)
    assert r.get_json()["remediation"] == []


# ============================================================================
# GET /documents/<uuid>/payload — store bytes
# ============================================================================

def test_payload_serves_store_bytes(client, core, auth_headers, tmp_path,
                                    monkeypatch):
    store = tmp_path / "attachments"
    rel = "aa/bb/payload.json"
    dest = store / rel
    dest.parent.mkdir(parents=True)
    dest.write_bytes(json.dumps(DOC_PAYLOAD).encode())
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(store))

    att = _make_file_fact("l.pdf")
    doc = _make_document_fact(att, content_path=rel)
    r = client.get(f"/api/v1/documents/{doc}/payload", headers=auth_headers)
    assert r.status_code == 200
    assert r.get_json() == DOC_PAYLOAD


def test_payload_missing_content_path_404s(client, core, auth_headers):
    att = _make_file_fact("m.pdf")
    doc = _make_document_fact(att)
    r = client.get(f"/api/v1/documents/{doc}/payload", headers=auth_headers)
    assert r.status_code == 404


def test_payload_path_escape_is_denied(client, core, auth_headers, tmp_path,
                                       monkeypatch):
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(tmp_path))
    att = _make_file_fact("n.pdf")
    doc = _make_document_fact(att, content_path="../../etc/passwd")
    r = client.get(f"/api/v1/documents/{doc}/payload", headers=auth_headers)
    assert r.status_code == 403


# ============================================================================
# GET /documents/<uuid>/file — the original file's bytes
# (+ the detail response's source_file block)
# ============================================================================

def test_source_file_block_and_file_route_serve_original_bytes(
        client, core, auth_headers, tmp_path, monkeypatch):
    store = tmp_path / "attachments"
    rel = "cc/dd/orig.pdf"
    dest = store / rel
    dest.parent.mkdir(parents=True)
    dest.write_bytes(FIXTURE_PDF)
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(store))

    att = _make_file_fact("orig.pdf", content_path=rel)
    doc = _make_document_fact(att)

    r = client.get(f"/api/v1/documents/{doc}", headers=auth_headers)
    assert r.status_code == 200
    sf = r.get_json()["source_file"]
    assert sf["uuid"] == att  # prefixed as stored; add_soil_prefix idempotent
    assert sf["filename"] == "orig.pdf"
    assert sf["size"] == len(FIXTURE_PDF)
    assert sf["mime_type"] == "application/pdf"

    r = client.get(f"/api/v1/documents/{doc}/file", headers=auth_headers)
    assert r.status_code == 200
    assert r.data == FIXTURE_PDF
    assert r.content_type.startswith("application/pdf")  # allowlisted inline


def test_file_route_non_pdf_serves_opaque(client, core, auth_headers,
                                          tmp_path, monkeypatch):
    store = tmp_path / "attachments"
    rel = "ee/ff/scan.png"
    (store / rel).parent.mkdir(parents=True)
    (store / rel).write_bytes(b"\x89PNG-not-really")
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(store))

    att = _make_file_fact("scan.png", content_path=rel,
                                mime_type="image/png")
    doc = _make_document_fact(att)
    r = client.get(f"/api/v1/documents/{doc}/file", headers=auth_headers)
    assert r.status_code == 200
    assert r.data == b"\x89PNG-not-really"
    assert r.content_type.startswith("application/octet-stream")


def test_file_route_dangling_source_404s(client, core, auth_headers):
    doc = _make_document_fact("soil_00000000-0000-4000-8000-000000000000")
    r = client.get(f"/api/v1/documents/{doc}/file", headers=auth_headers)
    assert r.status_code == 404
    r = client.get(f"/api/v1/documents/{doc}", headers=auth_headers)
    assert r.get_json()["source_file"] is None


def test_file_route_without_content_path_404s(client, core, auth_headers):
    att = _make_file_fact("q.pdf")  # no content_path
    doc = _make_document_fact(att)
    r = client.get(f"/api/v1/documents/{doc}/file", headers=auth_headers)
    assert r.status_code == 404


def test_file_route_path_escape_is_denied(client, core, auth_headers,
                                          tmp_path, monkeypatch):
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(tmp_path))
    att = _make_file_fact("r.pdf")
    doc = _make_document_fact(att)
    # The file route reads the source FILE's content_path — tamper that one.
    with get_soil() as soil:
        conn = soil._get_connection()
        conn.execute(
            "UPDATE item SET data = json_set(data, '$.content_path', "
            "'../../etc/passwd') WHERE uuid = ?",
            (att,),
        )
        conn.commit()
    r = client.get(f"/api/v1/documents/{doc}/file", headers=auth_headers)
    assert r.status_code == 403


# ============================================================================
# Scope enforcement (§4.5) — sovereignty over this JWT-only surface
# ============================================================================

def test_enforcement_on_keeps_the_operator_sovereign(
        client, core, auth_headers, monkeypatch):
    """SG-11: these are JWT-only operator routes — enforcement never hides
    documents from the sovereign operator, whatever the labels say. (A
    keyed principal would hit the same predicates through /mg.)"""
    monkeypatch.setenv("MEMOGARDEN_SCOPE_ENFORCEMENT", "1")
    att = _make_file_fact("p.pdf")
    doc = _make_document_fact(att)
    with get_soil() as soil:
        conn = soil._get_connection()
        conn.execute(
            "UPDATE item SET metadata = ? WHERE uuid = ?",
            (json.dumps({"engine": "docling", "scopes": ["scope-secret"]}), doc),
        )
        conn.commit()

    r = client.get("/api/v1/documents", headers=auth_headers)
    uuids = {d["uuid"] for d in r.get_json()["documents"]}
    assert uuids == {doc}
    r = client.get(f"/api/v1/documents/{doc}", headers=auth_headers)
    assert r.status_code == 200
    r = client.get(f"/api/v1/documents/{doc}/payload", headers=auth_headers)
    assert r.status_code in (200, 404)  # gated read passes; bytes may not exist in tests
