"""GET /api/v1/artifacts — the artifact access interface (register v2 D9).

- GET /api/v1/artifacts           — list (doc_class/scope filters, paging)
- GET /api/v1/artifacts/search    — recent → keyword_fallback → lexical ladder
- GET /api/v1/artifacts/<uuid>    — detail incl. content + source-fact summary
- GET /api/v1/artifacts/<uuid>/file — the stored source document's bytes

JWT-only (operator surface); §4.5-gated via scope_access (advisory while
MEMOGARDEN_SCOPE_ENFORCEMENT is off, enforced when on). The lexical mode
runs on entity_fts — the runtime-ensured internal index; tests ensure it
explicitly because the api conftest replaces _create_connection.
"""

import json
import sqlite3

import pytest

from system.core.fts import ensure_entity_fts
from system.soil import Fact, generate_soil_uuid, get_soil
from utils import isodatetime

FIXTURE_PDF = b"%PDF-1.4 minimal fixture\n"


def _make_file_fact(filename: str, sha256: str, content_path: str | None,
                          mime_type: str = "application/pdf",
                          size: int = len(FIXTURE_PDF)) -> str:
    data = {
        "filename": filename,
        "mime_type": mime_type,
        "size": size,
        "sha256": sha256,
    }
    if content_path:
        data["content_path"] = content_path
    with get_soil() as soil:
        uuid = soil.create_fact(Fact(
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
    return uuid  # plain uuid (no soil_ prefix in storage)


def _make_artifact(core, label: str, content: str, scopes: list | None = None,
                   doc_class: str = "unknown", file_uuid: str | None = None,
                   sha256: str | None = None,
                   transaction_rows: int = 5) -> str:
    data = {
        "label": label,
        "content": content,
        "content_type": "text/markdown",
        "scopes": scopes or [],
        "doc_class": doc_class,
        "classification": {"method": "rules-v2", "confidence": "high",
                           "evidence": ["test fixture"],
                           "structure": {"tables": 2, "transaction_tables": 1,
                                         "transaction_rows": transaction_rows},
                           "institution": "DBS POSB", "period": "2026-11"},
        "extraction": {"engine": "docling", "version": "2.153.0",
                       "pages": 2, "seconds": 40.0, "truncated": False},
    }
    if file_uuid:
        data["source"] = {"file_uuid": file_uuid,
                          "sha256": sha256 or "deadbeef",
                          "origin_path": "~/Documents/x.pdf"}
    uuid = core.entity.create(entity_type="Artifact", data=data)
    core._conn.commit()
    return uuid


def _make_artifact_with_fact(core, label: str, content: str,
                             scopes: list | None = None,
                             filename: str = "bill.pdf",
                             content_path: str | None = None,
                             mime_type: str = "application/pdf") -> tuple[str, str]:
    sha = f"sha-{label.replace(' ', '')}"
    fact_uuid = _make_file_fact(filename, sha, content_path, mime_type)
    artifact_uuid = _make_artifact(core, label, content, scopes=scopes,
                                   file_uuid=fact_uuid, sha256=sha)
    return artifact_uuid, fact_uuid


@pytest.fixture
def fts_enabled(core):
    """The api conftest replaces _create_connection, so the runtime ensure
    never fires in tests — the lexical-mode tests arm it explicitly."""
    ensure_entity_fts(core._conn)
    return core


# ============================================================================
# Auth surface
# ============================================================================

def test_artifact_endpoints_are_jwt_only(client, core, auth_headers_apikey):
    _make_artifact(core, "x", "hello")
    for path in ("/api/v1/artifacts", "/api/v1/artifacts/search"):
        r = client.get(path, headers=auth_headers_apikey)
        assert r.status_code == 401


# ============================================================================
# List
# ============================================================================

def test_list_returns_rows_without_content(client, core, auth_headers):
    _make_artifact(core, "SP Services Bill", "electricity charges table")
    _make_artifact(core, "Course notes", "kinetic theory lecture")

    r = client.get("/api/v1/artifacts", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == 2
    labels = {a["label"] for a in body["artifacts"]}
    assert labels == {"SP Services Bill", "Course notes"}
    for a in body["artifacts"]:
        assert "content" not in a
        assert a["doc_class"] == "unknown"
        assert a["uuid"].startswith("core_")


def test_list_doc_class_and_scope_filters(client, core, auth_headers):
    scope_a = core.entity.create(
        entity_type="Scope",
        data={"label": "Household", "visibility": "private",
              "active_participants": [], "artifact_uuids": []},
    )
    core._conn.commit()
    _make_artifact(core, "Bill A", "charges", doc_class="unknown")
    _make_artifact(core, "Bill B", "charges", doc_class="bill",
                   scopes=[scope_a])

    by_doc_class = client.get(
        "/api/v1/artifacts?doc_class=bill", headers=auth_headers).get_json()
    assert [a["label"] for a in by_doc_class["artifacts"]] == ["Bill B"]

    by_scope = client.get(
        f"/api/v1/artifacts?scope={scope_a}", headers=auth_headers).get_json()
    assert [a["label"] for a in by_scope["artifacts"]] == ["Bill B"]

    by_builtin = client.get(
        "/api/v1/artifacts?scope=Household", headers=auth_headers).get_json()
    assert [a["label"] for a in by_builtin["artifacts"]] == ["Bill B"]


def test_list_type_filters_structure_institution_period(client, core, auth_headers):
    """C1 (register, amends A2): the classification object's
    structure/institution/period tags are queryable item metadata; the
    retired `category`/`mixed` keys are gone from the projection."""
    _make_artifact(core, "Tabled statement", "rows of charges",
                   doc_class="statement")                    # fixture: 5 rows
    _make_artifact(core, "Quiet statement", "empty sections",
                   doc_class="statement", transaction_rows=0)

    with_tx = client.get(
        "/api/v1/artifacts?has_transactions=true",
        headers=auth_headers).get_json()
    assert [a["label"] for a in with_tx["artifacts"]] == ["Tabled statement"]

    without_tx = client.get(
        "/api/v1/artifacts?has_transactions=false",
        headers=auth_headers).get_json()
    assert [a["label"] for a in without_tx["artifacts"]] == ["Quiet statement"]

    by_inst = client.get(
        "/api/v1/artifacts?institution=DBS%20POSB",
        headers=auth_headers).get_json()
    assert {a["label"] for a in by_inst["artifacts"]} == {
        "Tabled statement", "Quiet statement"}

    by_period = client.get(
        "/api/v1/artifacts?period=2026-11", headers=auth_headers).get_json()
    assert len(by_period["artifacts"]) == 2
    row = next(a for a in by_period["artifacts"]
               if a["label"] == "Tabled statement")
    assert row["structure"]["transaction_rows"] == 5
    assert row["institution"] == "DBS POSB"
    assert row["period"] == "2026-11"
    assert "mixed" not in row and "category" not in row


def test_list_rejects_bad_has_transactions(client, core, auth_headers):
    _make_artifact(core, "x", "hello")
    r = client.get("/api/v1/artifacts?has_transactions=maybe",
                   headers=auth_headers)
    assert r.status_code == 400


def test_search_type_filters_and_structure_less_rows(client, core, auth_headers):
    """The ladder re-checks enforce the same predicates on the FTS/keyword
    paths, and a row with NO structure block at all (a pre-migration
    rules-v1 stamp) matches has_transactions=false — the COALESCE→0 edge."""
    _make_artifact(core, "Tabled statement", "bank rows table",
                   doc_class="statement")
    legacy_uuid = _make_artifact(core, "Legacy v1 row", "bank rows legacy",
                                 doc_class="statement")
    # simulate the pre-migration stamp: no structure/institution/period
    row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (legacy_uuid,)).fetchone()
    data = json.loads(row["data"])
    data["classification"].pop("structure", None)
    data["classification"].pop("institution", None)
    data["classification"].pop("period", None)
    core.entity.update_data(legacy_uuid, data)
    core._conn.commit()

    with_tx = client.get(
        "/api/v1/artifacts/search?q=rows&has_transactions=true",
        headers=auth_headers).get_json()
    assert [a["label"] for a in with_tx["results"]] == ["Tabled statement"]

    without_tx = client.get(
        "/api/v1/artifacts/search?q=rows&has_transactions=false",
        headers=auth_headers).get_json()
    assert [a["label"] for a in without_tx["results"]] == ["Legacy v1 row"]

    by_inst = client.get(
        "/api/v1/artifacts/search?q=rows&institution=DBS%20POSB",
        headers=auth_headers).get_json()
    assert [a["label"] for a in by_inst["results"]] == ["Tabled statement"]


# ============================================================================
# Detail + source fact
# ============================================================================

def test_detail_includes_content_and_source_fact(client, core, auth_headers):
    uuid, _fact = _make_artifact_with_fact(
        core, "Nov bill", "service charges table", filename="nov.pdf",
        content_path="ab/cd/nov.pdf")

    r = client.get(f"/api/v1/artifacts/core_{uuid}", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["artifact"]["label"] == "Nov bill"
    assert "charges table" in body["artifact"]["content"]
    assert body["artifact"]["source"]["sha256"] == "sha-Novbill"
    assert body["source_fact"]["filename"] == "nov.pdf"
    assert body["source_fact"]["mime_type"] == "application/pdf"
    assert body["source_fact"]["uuid"].startswith("soil_")


def test_detail_404s_unknown_uuid(client, core, auth_headers):
    _make_artifact(core, "x", "hello")
    r = client.get("/api/v1/artifacts/core_does-not-exist", headers=auth_headers)
    assert r.status_code == 404
    r = client.get("/api/v1/artifacts/search-nonsense", headers=auth_headers)
    assert r.status_code == 404  # the static /search rule wins; this hits <uuid>


# ============================================================================
# Source file access
# ============================================================================

def test_file_serves_the_stored_pdf(client, core, auth_headers, tmp_path,
                                    monkeypatch):
    store = tmp_path / "attachments"
    rel = "ab/cd/doc.pdf"
    (store / "ab" / "cd").mkdir(parents=True)
    (store / rel).write_bytes(FIXTURE_PDF)
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(store))

    uuid, _fact = _make_artifact_with_fact(
        core, "Doc", "text", content_path=rel)
    r = client.get(f"/api/v1/artifacts/{uuid}/file", headers=auth_headers)
    assert r.status_code == 200
    assert r.data == FIXTURE_PDF
    assert r.content_type.startswith("application/pdf")


def test_file_rejects_paths_leaving_the_store(client, core, auth_headers,
                                              tmp_path, monkeypatch):
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(tmp_path))
    uuid, _fact = _make_artifact_with_fact(
        core, "Evil", "text", content_path="../../etc/passwd")
    r = client.get(f"/api/v1/artifacts/{uuid}/file", headers=auth_headers)
    assert r.status_code == 403


def test_file_404s_when_content_missing(client, core, auth_headers, tmp_path,
                                        monkeypatch):
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(tmp_path))
    uuid, _fact = _make_artifact_with_fact(
        core, "Ghost", "text", content_path="ab/missing.pdf")
    r = client.get(f"/api/v1/artifacts/{uuid}/file", headers=auth_headers)
    assert r.status_code == 404


# ============================================================================
# Search ladder
# ============================================================================

def test_recent_mode_lists_without_query(client, core, auth_headers):
    _make_artifact(core, "A", "alpha")
    r = client.get("/api/v1/artifacts/search", headers=auth_headers)
    body = r.get_json()
    assert body["mode"] == "recent"
    assert len(body["results"]) == 1
    assert body["has_more"] is False


def test_lexical_mode_finds_document_content(fts_enabled, client, auth_headers):
    core = fts_enabled
    hit, _ = _make_artifact_with_fact(core, "SP bill", "sp services monthly charges")
    _make_artifact(core, "Other", "completely unrelated words here")

    r = client.get("/api/v1/artifacts/search?q=sp+services+charges",
                   headers=auth_headers)
    body = r.get_json()
    assert body["mode"] == "lexical"
    assert [x["uuid"] for x in body["results"]] == [f"core_{hit}"]
    assert body["results"][0]["score"] >= 0  # rank negated to a similarity-ish score


def test_search_degrades_to_keyword_when_fts_is_unavailable(
        client, core, auth_headers, monkeypatch):
    _make_artifact(core, "Named bill", "unmatchable body text")

    def _boom(self, *args, **kwargs):
        raise sqlite3.OperationalError("no such table: entity_fts")

    from system.core import Core
    monkeypatch.setattr(Core, "search_entity_fts", _boom)
    r = client.get("/api/v1/artifacts/search?q=named", headers=auth_headers)
    body = r.get_json()
    assert body["mode"] == "keyword_fallback"
    assert [x["label"] for x in body["results"]] == ["Named bill"]


def test_search_scope_and_doc_class_filters(fts_enabled, client, auth_headers):
    core = fts_enabled
    scope = core.entity.create(
        entity_type="Scope",
        data={"label": "Finances", "visibility": "private",
              "active_participants": [], "artifact_uuids": []},
    )
    core._conn.commit()
    _make_artifact(core, "Statement", "bank statement october", scopes=[scope],
                   doc_class="statement")
    _make_artifact(core, "Lecture", "bank of slides on banks", doc_class="document")

    r = client.get("/api/v1/artifacts/search?q=bank&scope=Finances&doc_class=statement",
                   headers=auth_headers)
    body = r.get_json()
    assert [x["label"] for x in body["results"]] == ["Statement"]


# ============================================================================
# Pagination
# ============================================================================

def test_list_pagination_pages_without_overlap(client, core, auth_headers):
    for i in range(3):
        _make_artifact(core, f"Doc {i}", f"body {i}")
    page1 = client.get("/api/v1/artifacts?limit=2", headers=auth_headers).get_json()
    assert page1["total"] == 3
    assert len(page1["artifacts"]) == 2
    page2 = client.get("/api/v1/artifacts?limit=2&offset=2",
                       headers=auth_headers).get_json()
    assert len(page2["artifacts"]) == 1
    both = {a["uuid"] for a in page1["artifacts"]} | {
        a["uuid"] for a in page2["artifacts"]}
    assert len(both) == 3


def test_keyword_fallback_pages_without_overlap(client, core, auth_headers,
                                                monkeypatch):
    for i in range(5):
        _make_artifact(core, f"Receipt {i}", f"receipt total {i}")

    def _boom(self, *args, **kwargs):
        raise sqlite3.DatabaseError("database disk image is malformed")

    from system.core import Core
    monkeypatch.setattr(Core, "search_entity_fts", _boom)
    page1 = client.get("/api/v1/artifacts/search?q=receipt&limit=2",
                       headers=auth_headers).get_json()
    page2 = client.get("/api/v1/artifacts/search?q=receipt&limit=2&offset=2",
                       headers=auth_headers).get_json()
    assert page1["mode"] == "keyword_fallback"
    assert page2["mode"] == "keyword_fallback"
    uuids1 = {a["uuid"] for a in page1["results"]}
    uuids2 = {a["uuid"] for a in page2["results"]}
    assert len(page1["results"]) == 2 and len(page2["results"]) == 2
    assert uuids1.isdisjoint(uuids2)                 # the offset-fix assertion


def test_lexical_walk_does_not_shorten_pages_on_stale_hits(
        fts_enabled, client, auth_headers, monkeypatch):
    """A candidate the live re-check drops (a uuid gone from entity since
    the index caught up) must not shorten the page — the console reads a
    short page as the end of results (the api#91 rule)."""
    core = fts_enabled
    real = [_make_artifact(core, f"Inv {i}", f"invoice body {i}")
            for i in range(5)]
    stale = "stale-uuid-not-in-entity"

    pages = {
        0: [{"uuid": stale, "rank": -9.0}]
           + [{"uuid": u, "rank": -5.0 - i} for i, u in enumerate(real[:4])],
        5: [{"uuid": real[4], "rank": -4.0}],
    }

    def fake(self, q, limit=20, offset=0, **kwargs):
        return pages.get(offset, [])

    from system.core import Core
    monkeypatch.setattr(Core, "search_entity_fts", fake)
    r = client.get("/api/v1/artifacts/search?q=invoice&limit=5",
                   headers=auth_headers)
    body = r.get_json()
    assert body["mode"] == "lexical"
    # The stale candidate dropped, the page still holds its full five —
    # and the offsets are candidate-list positions, not returned-row counts.
    assert [x["uuid"] for x in body["results"]] == [f"core_{u}" for u in real]
    assert body["has_more"] is True and body["next_offset"] == 6


# ============================================================================
# Scope gates (§4.5) — enforcement on
# ============================================================================

def test_enforcement_on_keeps_the_operator_sovereign(
        client, core, auth_headers, monkeypatch):
    """SG-11: these are JWT-only operator routes — enforcement never hides
    rows from the sovereign operator, whatever the labels say. The §4.5
    predicate still runs (its result gates /mg access for keyed
    principals); over HTTP on this surface it is always visible."""
    monkeypatch.setenv("MEMOGARDEN_SCOPE_ENFORCEMENT", "1")
    private = _make_scope(core, "NS", visibility="private")
    public = _make_scope(core, "Household", visibility="public")
    _make_artifact(core, "Secret", "unit material", scopes=[private])
    _make_artifact(core, "Shared", "poster", scopes=[public])
    _make_artifact(core, "Open", "unlabelled note")

    r = client.get("/api/v1/artifacts", headers=auth_headers)
    labels = {a["label"] for a in r.get_json()["artifacts"]}
    assert labels == {"Secret", "Shared", "Open"}

    uuid = next(a["uuid"] for a in r.get_json()["artifacts"]
                if a["label"] == "Secret")
    r = client.get(f"/api/v1/artifacts/{uuid}", headers=auth_headers)
    assert r.status_code == 200


def _make_scope(core, label: str, visibility: str | None = None) -> str:
    data = {"label": label, "active_participants": [], "artifact_uuids": []}
    if visibility is not None:
        data["visibility"] = visibility
    uuid = core.entity.create(entity_type="Scope", data=data)
    core._conn.commit()
    return uuid


def test_json_is_json(client, auth_headers):
    """Trivial smoke: the list endpoint answers with a JSON body."""
    r = client.get("/api/v1/artifacts", headers=auth_headers)
    assert r.is_json
    assert json.loads(r.get_data(as_text=True))["artifacts"] == []


# ============================================================================
# Document staleness — linked Document fact superseded → artifact stale
# ============================================================================

def _make_document_fact(file_uuid: str,
                        superseded_by: str | None = None) -> str:
    with get_soil() as soil:
        uuid = soil.create_fact(Fact(
            uuid=generate_soil_uuid(),
            _type="Document",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data={"content_type": "application/json",
                  "format": "docling_document",
                  "sha256": "d" * 64, "content_path": "aa/bb/doc.json",
                  "size": 1234, "pages": 2},
            metadata={"derived_from": file_uuid,
                      "engine": "docling", "engine_version": "2.153.0",
                      "scopes": []},
            integrity_hash=None,
            fidelity="full",
        ))
        if superseded_by:
            soil._get_connection().execute(
                "UPDATE item SET superseded_by = ? WHERE uuid = ?",
                (superseded_by, uuid),
            )
            soil._get_connection().commit()
    return uuid


def _link_document(core, artifact_uuid: str, doc_uuid: str) -> None:
    entity = core.entity.get_by_id(artifact_uuid)
    data = entity["data"]
    data.setdefault("source", {})["document_uuid"] = doc_uuid
    core.entity.update_data(artifact_uuid, data)
    core._conn.commit()


def test_live_document_surfaced(client, core, auth_headers):
    att = _make_file_fact("doc.pdf", "a" * 64, "aa/bb/doc.pdf")
    art = _make_artifact(core, "Doc", "content", file_uuid=att)
    doc = _make_document_fact(att)
    _link_document(core, art, doc)

    r = client.get("/api/v1/artifacts", headers=auth_headers).get_json()
    row = next(a for a in r["artifacts"] if a["uuid"] == f"core_{art}")
    assert row["document"]["uuid"].endswith(doc)
    assert row["document"]["live"] is True
    assert row["document_stale"] is False

    d = client.get(f"/api/v1/artifacts/{art}", headers=auth_headers).get_json()
    assert d["document"]["live"] is True


def test_superseded_document_marks_artifact_stale(client, core, auth_headers):
    att = _make_file_fact("doc2.pdf", "b" * 64, "aa/bb/doc2.pdf")
    art = _make_artifact(core, "Doc2", "content", file_uuid=att)
    doc = _make_document_fact(att, superseded_by="soil_successor-uuid")
    _link_document(core, art, doc)

    r = client.get("/api/v1/artifacts?document_stale=true",
                   headers=auth_headers).get_json()
    assert [a["uuid"] for a in r["artifacts"]] == [f"core_{art}"]

    all_rows = client.get("/api/v1/artifacts?document_stale=false",
                          headers=auth_headers).get_json()
    assert all_rows["artifacts"] == []

    d = client.get(f"/api/v1/artifacts/{art}", headers=auth_headers).get_json()
    assert d["document"]["live"] is False
    assert d["document"]["superseded_by"] == "soil_successor-uuid"


def test_document_stale_bad_value_400(client, auth_headers):
    r = client.get("/api/v1/artifacts/search?document_stale=maybe",
                   headers=auth_headers)
    assert r.status_code == 400


def test_artifact_without_document_link_has_no_staleness(client, core,
                                                         auth_headers):
    _make_artifact(core, "Plain", "content")
    r = client.get("/api/v1/artifacts", headers=auth_headers).get_json()
    row = r["artifacts"][0]
    assert row["document"] is None
    assert row["document_stale"] is False


# ============================================================================
# Review verdicts — ok / remediate clear the pending queue + eval log
# ============================================================================

def test_review_ok_stamps_and_clears_pending(client, core, auth_headers):
    att = _make_file_fact("ok.pdf", "c" * 64, "aa/bb/ok.pdf")
    _make_artifact(core, "Keeper", "content", file_uuid=att)
    art = _make_artifact(core, "Pending", "content", file_uuid=att)

    pending = client.get("/api/v1/artifacts?review=pending",
                         headers=auth_headers).get_json()
    assert any(a["uuid"] == f"core_{art}" for a in pending["artifacts"])

    r = client.post(f"/api/v1/artifacts/{art}/review",
                    json={"verdict": "ok"}, headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["review"]["verdict"] == "ok"
    assert body["review"]["by"]

    pending2 = client.get("/api/v1/artifacts?review=pending",
                          headers=auth_headers).get_json()
    assert not any(a["uuid"] == f"core_{art}" for a in pending2["artifacts"])

    d = client.get(f"/api/v1/artifacts/{art}", headers=auth_headers).get_json()
    assert d["artifact"]["classification"]["review"]["verdict"] == "ok"


def test_review_remediate_stamps_and_mints_the_message(client, core,
                                                       auth_headers):
    att = _make_file_fact("bad.pdf", "e" * 64, "aa/bb/bad.pdf")
    art = _make_artifact(core, "Bad", "content", file_uuid=att)

    r = client.post(f"/api/v1/artifacts/{art}/review",
                    json={"verdict": "remediate", "reason": "table flattened"},
                    headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["review"]["verdict"] == "remediate"
    assert body["remediation"]["message_uuid"].startswith("soil_")

    d = client.get(f"/api/v1/artifacts/{art}", headers=auth_headers).get_json()
    reqs = d["remediation"]
    assert len(reqs) == 1
    assert reqs[0]["reason"] == "table flattened"
    assert reqs[0]["outcomes"] == []          # nothing executed yet

    pending = client.get("/api/v1/artifacts?review=pending",
                         headers=auth_headers).get_json()
    assert not any(a["uuid"] == f"core_{art}" for a in pending["artifacts"])


def test_review_remediate_requires_reason(client, core, auth_headers):
    att = _make_file_fact("x.pdf", "f" * 64, "aa/bb/x.pdf")
    art = _make_artifact(core, "X", "content", file_uuid=att)
    r = client.post(f"/api/v1/artifacts/{art}/review",
                    json={"verdict": "remediate"}, headers=auth_headers)
    assert r.status_code == 400


def test_review_bad_verdict_400(client, auth_headers):
    r = client.post("/api/v1/artifacts/abc/review",
                    json={"verdict": "maybe"}, headers=auth_headers)
    assert r.status_code == 400


def test_review_pending_param_validation(client, auth_headers):
    r = client.get("/api/v1/artifacts?review=soon", headers=auth_headers)
    assert r.status_code == 400


# ============================================================================
# Superseded-visibility ruling (operator, 2026-11-30): lists never surface
# superseded artifacts; explicit-UUID display (detail / file / spans) does.
# ============================================================================

def _supersede(core, uuid: str, successor: str) -> None:
    """Point one artifact row at its successor — the column sits outside
    the content hash (the dispatch lane's supersede_old_document rule)."""
    core._conn.execute(
        "UPDATE entity SET superseded_by = ? WHERE uuid = ?",
        (successor, uuid),
    )
    core._conn.commit()


def test_lists_exclude_superseded_artifacts(client, core, auth_headers):
    keep = _make_artifact(core, "Keep", "charges table one")
    dup = _make_artifact(core, "Dup", "charges table one")
    _supersede(core, dup, keep)

    listed = client.get("/api/v1/artifacts", headers=auth_headers).get_json()
    assert [a["uuid"] for a in listed["artifacts"]] == [f"core_{keep}"]

    pending = client.get("/api/v1/artifacts?review=pending",
                         headers=auth_headers).get_json()
    assert [a["uuid"] for a in pending["artifacts"]] == [f"core_{keep}"]

    kw = client.get("/api/v1/artifacts/search?q=charges",
                    headers=auth_headers).get_json()
    assert [a["uuid"] for a in kw["results"]] == [f"core_{keep}"]


def test_detail_serves_superseded_with_marker(client, core, auth_headers):
    keep = _make_artifact(core, "Keep", "one")
    dup = _make_artifact(core, "Dup", "one")
    _supersede(core, dup, keep)

    r = client.get(f"/api/v1/artifacts/core_{dup}", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()["artifact"]
    assert body["superseded"] is True
    assert body["superseded_by"] == f"core_{keep}"

    live = client.get(f"/api/v1/artifacts/core_{keep}",
                      headers=auth_headers).get_json()["artifact"]
    assert live["superseded"] is False
    assert live["superseded_by"] is None


def test_file_serves_superseded_source(client, core, auth_headers, tmp_path,
                                       monkeypatch):
    store = tmp_path / "attachments"
    rel = "ab/cd/dup.pdf"
    (store / "ab" / "cd").mkdir(parents=True)
    (store / rel).write_bytes(FIXTURE_PDF)
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(store))

    keep, _ = _make_artifact_with_fact(core, "Keep", "one", content_path=rel)
    dup, _ = _make_artifact_with_fact(core, "Dup", "one", content_path=rel)
    _supersede(core, dup, keep)

    r = client.get(f"/api/v1/artifacts/{dup}/file", headers=auth_headers)
    assert r.status_code == 200
    assert r.data == FIXTURE_PDF
