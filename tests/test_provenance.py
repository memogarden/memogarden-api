"""Provenance-tree audit tests (RFC-017 §4/§5, console Provenance tab).

- GET  /api/v1/triage/provenance            — trees + uniformity verdicts
- POST /api/v1/triage/provenance/reclassify — origins back to Triage

Both are JWT-only (operator console reads/writes). The reclassify write
rides the same attributed amend path as console relabels, so existing
scopes stay and Triage joins them until the operator re-files.
"""

import json

import pytest
from system.soil import Fact, generate_soil_uuid, get_soil
from system.soil.relation import SystemRelation
from utils import isodatetime

TRIAGE_LABEL = "Triage / Untrusted"


def _scope(core, label: str) -> str:
    uuid = core.entity.create(
        entity_type="Scope",
        data={"label": label, "active_participants": [], "artifact_uuids": []},
    )
    core._conn.commit()  # endpoints open their own connection
    return uuid


def _fact(core, _type: str, data: dict, metadata: dict | None) -> str:
    with get_soil() as soil:
        return soil.create_fact(Fact(
            uuid=generate_soil_uuid(), _type=_type,
            realized_at=isodatetime.now(), canonical_at=isodatetime.now(),
            data=data, metadata=metadata, integrity_hash=None, fidelity="full",
        ))


def _contain(soil_unused, child: str, parent: str, kind: str = "contained_by"):
    with get_soil() as soil:
        soil.create_relation(SystemRelation(
            uuid=generate_soil_uuid(), kind=kind,
            source=child, target=parent,
            source_type="item", target_type="item",
            created_at=0, evidence=None, metadata=None,
        ))


def _artifact(core, label: str, scopes: list, document_uuid: str | None,
              file_uuid: str | None) -> str:
    source = {}
    if document_uuid:
        source["document_uuid"] = document_uuid
    if file_uuid:
        source["file_uuid"] = file_uuid
    uuid = core.entity.create(
        entity_type="Artifact",
        data={"label": label, "scopes": list(scopes), "source": source,
              "content_type": "text/markdown", "content": "x"},
    )
    core._conn.commit()
    return uuid


def _tree_labels(res):
    return {(t["verdict"], tuple(sorted(t["scopes"]))) for t in res["trees"]}


@pytest.fixture
def triage_uuid(core):
    return _scope(core, TRIAGE_LABEL)


def test_uniform_tree_left_alone(client, auth_headers, core, triage_uuid):
    """A tree where every member carries Finances is uniform — origins are
    not flagged, no reclassify targets."""
    finances = _scope(core, "Finances")
    file_uuid = _fact(core, "File", {"filename": "statement.pdf"},
                      {"scopes": [finances]})
    doc_uuid = _fact(core, "Document", {"label": "statement.pdf.docling.json"},
                     {"scopes": [finances], "derived_from": file_uuid})
    _artifact(core, "statement.pdf", [finances], doc_uuid, file_uuid)

    res = client.get("/api/v1/triage/provenance?uniform_limit=10", headers=auth_headers)
    assert res.status_code == 200
    body = res.get_json()
    assert body["counts"]["uniform"] == 1
    assert body["counts"]["conflict"] == 0
    assert body["counts"]["origins_to_review"] == 0
    tree = body["trees"][0]
    assert tree["verdict"] == "uniform"
    assert len(tree["origins"]) == 1
    assert tree["origins"][0]["type"] == "File"


def test_conflict_triage_member_flags_tree(client, auth_headers, core, triage_uuid):
    """A decided Finances tree with one member still in Triage is a
    conflict (Triage counts as a scope value); every parentless member is
    an origin — both roots of a grafted tree."""
    finances = _scope(core, "Finances")
    file_uuid = _fact(core, "File", {"filename": "bill.pdf"}, {"scopes": [finances]})
    doc_uuid = _fact(core, "Document", {"label": "bill.pdf.docling.json"},
                     {"scopes": [finances], "derived_from": file_uuid})
    _artifact(core, "bill.pdf", [finances], doc_uuid, file_uuid)
    # Second root: an OCR document derived from a remediation Message that
    # never left Triage — the live remediation-graft shape.
    remediation = _fact(core, "Message", {"title": "Remediation request"},
                        {"scopes": [triage_uuid]})
    ocr_uuid = _fact(core, "Document", {"label": "bill.pdf.glm-ocr.json"},
                     {"scopes": [finances],
                      "derived_from": file_uuid})
    _contain(None, ocr_uuid, remediation, kind="result_of")

    res = client.get("/api/v1/triage/provenance?uniform_limit=10", headers=auth_headers)
    assert res.status_code == 200
    body = res.get_json()
    assert body["counts"]["conflict"] == 1
    tree = body["trees"][0]
    assert tree["verdict"] == "conflict"
    assert sorted(tree["scopes"]) == ["Finances", "Triage"]
    # The whole component merges into one tree. Parentless members are the
    # origins: the File (content chain root) and the remediation Message
    # (the OCR document has parents — File via derived_from, Message via
    # result_of — so it is not an origin).
    origin_types = sorted(o["type"] for o in tree["origins"])
    assert origin_types == ["File", "Message"]
    assert body["counts"]["origins_to_review"] == 2

    # Derivation chain: origins at depth 0; every member carries its
    # shortest-chain parent so the console can render the tree from the
    # origin down (RFC-017 §5: latest fact/entity only — live members).
    by_uuid = {m["uuid"]: m for m in tree["members"]}
    assert by_uuid[tree["origins"][0]["uuid"]] is not None
    depths = sorted(m["depth"] for m in tree["members"])
    assert depths[0] == 0 and all(m["depth"] >= 0 for m in tree["members"])
    for m in tree["members"]:
        if m["origin"]:
            assert m["parent"] is None and m["depth"] == 0
        else:
            assert m["parent"] in by_uuid  # parent is itself a member
            assert m["depth"] >= 1
    artifact = next(m for m in tree["members"] if m["type"] == "Artifact")
    assert artifact["depth"] == 1  # hangs at its shortest chain (the File)


def test_incomplete_undecided_member(client, auth_headers, core, triage_uuid):
    """One decided scope + a member with no scopes at all = incomplete."""
    finances = _scope(core, "Finances")
    file_uuid = _fact(core, "File", {"filename": "scan.pdf"}, None)
    doc_uuid = _fact(core, "Document", {"label": "scan.pdf.docling.json"},
                     {"scopes": [finances], "derived_from": file_uuid})
    _artifact(core, "scan.pdf", [finances], doc_uuid, file_uuid)

    body = client.get("/api/v1/triage/provenance", headers=auth_headers).get_json()
    assert body["counts"]["incomplete"] == 1
    assert body["counts"]["uniform"] == 0
    assert body["trees"][0]["scopes"] == ["Finances"]


def test_reclassify_adds_triage_keeps_scopes(client, auth_headers, core, triage_uuid):
    """The audit action amends the origin so Triage joins its labels;
    existing scopes stay until re-file. Idempotent on a second call."""
    finances = _scope(core, "Finances")
    file_uuid = _fact(core, "File", {"filename": "bill.pdf"}, {"scopes": [finances]})
    doc_uuid = _fact(core, "Document", {"label": "bill.pdf.docling.json"},
                     {"scopes": [finances], "derived_from": file_uuid})
    _artifact(core, "bill.pdf", [finances], doc_uuid, file_uuid)
    remediation = _fact(core, "Message", {"title": "Remediation request"},
                        {"scopes": [triage_uuid]})
    ocr_uuid = _fact(core, "Document", {"label": "bill.pdf.glm-ocr.json"},
                     {"scopes": [finances],
                      "derived_from": file_uuid})
    _contain(None, ocr_uuid, remediation, kind="result_of")

    tree = client.get("/api/v1/triage/provenance",
                      headers=auth_headers).get_json()["trees"][0]
    origins = [o["uuid"] for o in tree["origins"]]

    res = client.post(
        "/api/v1/triage/provenance/reclassify",
        headers=auth_headers,
        json={"origin_uuids": origins},
    )
    assert res.status_code == 200
    body = res.get_json()
    assert body["failures"] == []
    # The File origin gains Triage; the remediation Message is already
    # there — a recorded no-op, not a new version.
    amended = [r for r in body["results"] if r["amended"]]
    skipped = [r for r in body["results"] if not r["amended"]]
    assert len(amended) == 1
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "already in triage"

    with get_soil() as soil:
        for r in amended:
            fact = soil.get_fact(r["new_uuid"].removeprefix("soil_"))
            scopes = fact.metadata["scopes"]
            assert triage_uuid in scopes
            assert finances in scopes  # existing scope stays until re-file

    # Second pass: triage is already there → no-op, no new versions.
    res2 = client.post(
        "/api/v1/triage/provenance/reclassify",
        headers=auth_headers,
        json={"origin_uuids": origins},
    )
    body2 = res2.get_json()
    assert body2["failures"] == []
    assert all(not r["amended"] and r["reason"] == "already in triage"
               for r in body2["results"])

    # The audit still flags the tree (a Triage member vs Finances members),
    # but the origins are now queued for review in the triage queue itself.
    body3 = client.get("/api/v1/triage/provenance",
                       headers=auth_headers).get_json()
    assert body3["counts"]["conflict"] == 1


def test_reclassify_requires_jwt_and_body(client, auth_headers, auth_headers_apikey):
    """JWT-only like every console surface; empty body is a validation
    error, not a silent no-op."""
    res = client.post("/api/v1/triage/provenance/reclassify",
                      headers=auth_headers_apikey,
                      json={"origin_uuids": ["soil_x"]})
    assert res.status_code in (401, 403)

    res = client.post("/api/v1/triage/provenance/reclassify",
                      headers=auth_headers, json={})
    assert res.status_code == 400


def test_superseded_parent_collapses_to_live(client, auth_headers, core, triage_uuid):
    """system#11: an attachment parented to an amended (superseded) email
    version resolves to the live email — the tree stays one component."""
    finances = _scope(core, "Finances")
    v1 = _fact(core, "Email", {"title": "statement mail"}, {"scopes": [finances]})
    with get_soil() as soil:
        v2 = soil.create_fact(Fact(
            uuid=generate_soil_uuid(), _type="Email",
            realized_at=isodatetime.now(), canonical_at=isodatetime.now(),
            data={"title": "statement mail (corrected)"},
            metadata={"scopes": [finances]}, integrity_hash=None,
            fidelity="full",
        ))
        soil.mark_superseded(v1, v2, isodatetime.now())
    att = _fact(core, "File", {"filename": "stmt.pdf"}, {"scopes": [finances]})
    _contain(None, att, v1)  # parented to the dead version

    body = client.get("/api/v1/triage/provenance?uniform_limit=10",
                      headers=auth_headers).get_json()
    assert body["counts"]["uniform"] == 1
    tree = body["trees"][0]
    # The live email v2 is the origin — the dead version is transparent.
    assert len(tree["origins"]) == 1
    assert tree["origins"][0]["label"] == "statement mail (corrected)"


def test_action_bookkeeping_is_not_a_tree(client, auth_headers, core, triage_uuid):
    """provider-run result_of pairs (ActionResult → Action) never join the
    classification universe."""
    action = _fact(core, "Action", {"operation": "run"}, None)
    result = _fact(core, "ActionResult", {"ok": True}, None)
    _contain(None, result, action, kind="result_of")

    body = client.get("/api/v1/triage/provenance",
                      headers=auth_headers).get_json()
    assert body["counts"]["evaluated"] == 0


def test_decide_files_whole_component_wholesale(client, auth_headers, core, triage_uuid):
    """The origin decision stamps every member of the component — facts,
    artifacts, and the grafted remediation Message included (its lane is
    metadata.lane, untouched by a scope write). Existing scopes replace."""
    finances = _scope(core, "Finances")
    file_uuid = _fact(core, "File", {"filename": "bill.pdf"}, {"scopes": [finances, triage_uuid]})
    doc_uuid = _fact(core, "Document", {"label": "bill.pdf.docling.json"},
                     {"scopes": [triage_uuid], "derived_from": file_uuid})
    _artifact(core, "bill.pdf", [triage_uuid], doc_uuid, file_uuid)
    remediation = _fact(core, "Message",
                        {"title": "Remediation request", "body": "{}"},
                        {"scopes": [triage_uuid], "protocol": "remediation.request.v1",
                         "lane": "triage"})
    ocr_uuid = _fact(core, "Document", {"label": "bill.pdf.glm-ocr.json"},
                     {"scopes": [finances], "derived_from": file_uuid})
    _contain(None, ocr_uuid, remediation, kind="result_of")

    res = client.post(
        "/api/v1/triage/provenance/decide",
        headers=auth_headers,
        json={"origin_uuid": file_uuid, "scope": finances},
    )
    assert res.status_code == 200
    body = res.get_json()
    assert body["failures"] == []
    # Phase 2: members already carrying the destination are counted (not in
    # `results`) and skipped without churn — the glm-ocr doc is already
    # [finances], so 4 stamps cover the other members of the component.
    assert len(body["results"]) == 4

    with get_soil() as soil:
        for r in body["results"]:
            if r["kind"] != "fact":
                continue  # the artifact is asserted below via core
            fact = soil.get_fact((r.get("new_uuid") or r["uuid"]).removeprefix("soil_"))
            assert fact.metadata["scopes"] == [finances]
        # the already-at-target doc: untouched, keeps its scopes
        ocr_fact = soil.get_fact(ocr_uuid)
        assert ocr_fact.metadata["scopes"] == [finances]
    # the artifact joined too
    artifacts = core._conn.execute(
        "SELECT data FROM entity WHERE type='Artifact' AND superseded_by IS NULL"
    ).fetchall()
    assert all(json.loads(a["data"]).get("scopes") == [finances] for a in artifacts)


def test_decide_unscoped_and_validation(client, auth_headers, auth_headers_apikey, core, triage_uuid):
    """→ Public strips scopes wholesale; JWT-only; missing scope → 400."""
    file_uuid = _fact(core, "File", {"filename": "loose.pdf"}, {"scopes": [triage_uuid]})
    doc_uuid = _fact(core, "Document", {"label": "loose.pdf.docling.json"},
                     {"scopes": [triage_uuid], "derived_from": file_uuid})

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers_apikey,
                      json={"origin_uuid": file_uuid, "scope": "Finances"})
    assert res.status_code in (401, 403)

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers, json={"origin_uuid": file_uuid})
    assert res.status_code == 400

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": file_uuid, "unscoped": True})
    assert res.status_code == 200
    body = res.get_json()
    assert body["failures"] == []
    with get_soil() as soil:
        # amendments supersede — read each member's NEW version, not the
        # pre-amend uuid (system#14 trap)
        for r in body["results"]:
            fact = soil.get_fact((r.get("new_uuid") or r["uuid"]).removeprefix("soil_"))
            assert fact.metadata["scopes"] == []


def test_pinned_member_excluded_from_verdict_and_decide(client, auth_headers, core, triage_uuid):
    """§4.4: a pinned member holds its own scope — it doesn't vote in the
    uniformity verdict and the tree decision skips it."""
    finances = _scope(core, "Finances")
    file_uuid = _fact(core, "File", {"filename": "bank.pdf"},
                      {"scopes": [finances], "pinned": False})
    doc_uuid = _fact(core, "Document", {"label": "bank.pdf.docling.json"},
                     {"scopes": [triage_uuid], "derived_from": file_uuid})
    _artifact(core, "bank.pdf", [finances], doc_uuid, file_uuid)

    # Without a pin: docling doc in Triage under a Finances tree = conflict.
    body = client.get("/api/v1/triage/provenance?uniform_limit=1",
                      headers=auth_headers).get_json()
    assert body["counts"]["conflict"] == 1

    # Pin the dissenting member (operator ruling) → the tree is uniform.
    res = client.post("/api/v1/triage/provenance/pin",
                      headers=auth_headers,
                      json={"uuid": doc_uuid, "pinned": True})
    assert res.status_code == 200
    assert res.get_json()["failures"] == []
    pin_result = res.get_json()["results"][0]

    body = client.get("/api/v1/triage/provenance?uniform_limit=1",
                      headers=auth_headers).get_json()
    assert body["counts"]["conflict"] == 0
    tree = body["trees"][0]
    # the pin amend superseded the doc — find it by its stable label
    pinned_member = next(m for m in tree["members"]
                         if m["label"] == "bank.pdf.docling.json")
    assert pinned_member["pinned"] is True

    # Decide skips the pinned member: it keeps Triage while the rest files.
    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": file_uuid, "scope": finances})
    body = res.get_json()
    assert body["failures"] == []
    skipped = [r for r in body["results"] if r.get("skipped") == "pinned"]
    # exactly the pinned docling doc (its uuid moved with the pin amend —
    # system#14: match by count + the File origin being stamped instead)
    assert len(skipped) == 1
    with get_soil() as soil:
        # assert the LIVE pinned version (the pin amend superseded doc_uuid)
        pinned_fact = soil.get_fact(
            pin_result["new_uuid"].removeprefix("soil_"))
        assert pinned_fact.metadata["scopes"] == [triage_uuid]
        assert pinned_fact.metadata["pinned"] is True

    # Unpin restores the vote → conflict again.
    res = client.post("/api/v1/triage/provenance/pin",
                      headers=auth_headers,
                      json={"uuid": doc_uuid, "pinned": False})
    assert res.status_code == 200
    body = client.get("/api/v1/triage/provenance?uniform_limit=1",
                      headers=auth_headers).get_json()
    assert body["counts"]["conflict"] == 1


def test_pin_requires_jwt_and_known_item(client, auth_headers, auth_headers_apikey):
    """JWT-only; unknown uuid is a validation error, not a silent no-op."""
    res = client.post("/api/v1/triage/provenance/pin",
                      headers=auth_headers_apikey,
                      json={"uuid": "soil_x", "pinned": True})
    assert res.status_code in (401, 403)
    res = client.post("/api/v1/triage/provenance/pin",
                      headers=auth_headers,
                      json={"uuid": "soil_does_not_exist", "pinned": True})
    assert res.status_code == 400


def test_pin_entity_artifact_excluded_and_skipped(client, auth_headers, core, triage_uuid):
    """data.pinned works on Core entities: an artifact pin excludes it from
    the verdict and the decide verb skips it."""
    finances = _scope(core, "Finances")
    file_uuid = _fact(core, "File", {"filename": "acct.pdf"},
                      {"scopes": [finances]})
    doc_uuid = _fact(core, "Document", {"label": "acct.pdf.docling.json"},
                     {"scopes": [finances], "derived_from": file_uuid})
    art_uuid = _artifact(core, "acct.pdf", [triage_uuid], doc_uuid, file_uuid)

    # conflict: artifact disagrees
    body = client.get("/api/v1/triage/provenance?uniform_limit=1",
                      headers=auth_headers).get_json()
    assert body["counts"]["conflict"] == 1

    res = client.post("/api/v1/triage/provenance/pin",
                      headers=auth_headers,
                      json={"uuid": art_uuid, "pinned": True})
    assert res.status_code == 200
    assert res.get_json()["failures"] == []

    row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (art_uuid,)
    ).fetchone()
    assert json.loads(row["data"]).get("pinned") is True

    body = client.get("/api/v1/triage/provenance?uniform_limit=1",
                      headers=auth_headers).get_json()
    assert body["counts"]["conflict"] == 0  # pinned artifact holds its own

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": file_uuid, "scope": finances})
    body = res.get_json()
    skipped = [r for r in body["results"] if r.get("skipped") == "pinned"]
    assert len(skipped) == 1  # the pinned artifact, untouched

    row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (art_uuid,)
    ).fetchone()
    assert json.loads(row["data"]).get("scopes") == [triage_uuid]


# ============================================================================
# RFC-017 Phase 2: unified queue, §4.5 gate, entity origins, bulk decide
# ============================================================================


def _entity(core, entity_type: str, data: dict) -> str:
    uuid = core.entity.create(entity_type=entity_type, data=data)
    core._conn.commit()  # endpoints open their own connection
    return uuid


def test_queue_lists_triage_singles_and_uniform_trees(client, auth_headers, core, triage_uuid):
    """The unified queue = decision-ready undecided origins: Triage-stamped
    singles and uniform-Triage trees. `[]` is a decision (its content is
    nothing) and decided uniform trees stay decided — neither queues."""
    finances = _scope(core, "Finances")
    single = _fact(core, "Email", {"subject": "lone triage mail"},
                   {"scopes": [triage_uuid]})
    _fact(core, "Email", {"subject": "decided mail"}, {"scopes": []})
    tree_email = _fact(core, "Email", {"subject": "tree mail"},
                       {"scopes": [triage_uuid]})
    _fact(core, "File", {"filename": "tree.pdf"},
          {"scopes": [triage_uuid], "derived_from": tree_email})
    decided_tree = _fact(core, "Email", {"subject": "filed mail"},
                         {"scopes": [triage_uuid]})
    _artifact(core, "filed.pdf", [triage_uuid], None, decided_tree)
    # file the last tree so it is uniform-DECIDED (operator decide verb)
    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": decided_tree, "scope": finances})
    assert res.status_code == 200
    assert res.get_json()["failures"] == []

    body = client.get("/api/v1/triage/provenance", headers=auth_headers).get_json()
    q = body["queue"]
    q_origins = {(e["origins"][0]["uuid"] if e.get("origins") else e["uuid"])
                 for e in q}
    assert q_origins == {single, tree_email}
    singles = [e for e in q if e["member_count"] == 1]
    assert singles and singles[0]["kind"] == "emails"
    assert singles[0]["undecided"] is True and singles[0]["deriving"] is False
    tree_cards = [e for e in q if e["member_count"] == 2]
    assert tree_cards and tree_cards[0]["verdict"] == "uniform"
    assert body["counts"]["queue"] == 2
    assert body["counts"]["queue_by_kind"]["emails"] == 2


def test_deriving_gate_blocks_queue_and_manual_parks_ready(client, auth_headers, core, triage_uuid):
    """§4.5: a non-parked Document without its Artifact successor is
    derivation in flight — counted `deriving`, not queued. engine=manual is
    the parked state whose review stage routes INTO the queue."""
    _scope(core, "Finances")
    f1 = _fact(core, "File", {"filename": "pending.pdf"}, {"scopes": [triage_uuid]})
    _fact(core, "Document", {"label": "pending.pdf.docling.json"},
          {"scopes": [triage_uuid], "derived_from": f1, "engine": "docling"})
    f2 = _fact(core, "File", {"filename": "parked.pdf"}, {"scopes": [triage_uuid]})
    _fact(core, "Document", {"label": "parked.pdf.manual.json"},
          {"scopes": [triage_uuid], "derived_from": f2, "engine": "manual"})

    body = client.get("/api/v1/triage/provenance", headers=auth_headers).get_json()
    assert body["counts"]["deriving"] == 1
    labels = {e["origins"][0]["label"] for e in body["queue"]}
    assert "parked.pdf" in labels and "pending.pdf" not in labels


def test_queue_pagination_and_kind_filter(client, auth_headers, core, triage_uuid):
    """queue_limit/queue_offset page the tree cards (?queue_has_more);
    ?kind= filters the queue while counts stay global; unknown kind 400s."""
    for i in range(3):
        _fact(core, "Email", {"subject": f"mail {i}"}, {"scopes": [triage_uuid]})
    note = _fact(core, "Note", {"title": "a note"}, {"scopes": [triage_uuid]})

    body = client.get("/api/v1/triage/provenance?queue_limit=2",
                      headers=auth_headers).get_json()
    assert len(body["queue"]) == 2
    assert body["queue_has_more"] is True
    assert body["counts"]["queue"] == 4

    body2 = client.get("/api/v1/triage/provenance?queue_limit=2&queue_offset=2",
                       headers=auth_headers).get_json()
    assert len(body2["queue"]) == 2
    assert body2["queue_has_more"] is False

    body3 = client.get("/api/v1/triage/provenance?kind=authored",
                       headers=auth_headers).get_json()
    assert [e["origins"][0]["uuid"] for e in body3["queue"]] == [note]
    assert body3["counts"]["queue"] == 4  # counts stay global

    res = client.get("/api/v1/triage/provenance?kind=bogus",
                     headers=auth_headers)
    assert res.status_code == 400


def test_bulk_decide_files_trees_and_entities(client, auth_headers, core, triage_uuid):
    """origin_uuids decides many origins in one call — fact trees via
    collect_tree, Task/Calendar entities entity-only; response carries
    per-origin summaries; both-paths and cap validation errors."""
    finances = _scope(core, "Finances")
    f = _fact(core, "File", {"filename": "bulk.pdf"}, {"scopes": [triage_uuid]})
    _artifact(core, "bulk.pdf", [triage_uuid], None, f)
    task = _entity(core, "Task", {"title": "bulk task", "kind": "task",
                                  "status": "confirmed",
                                  "scopes": [triage_uuid]})

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuids": [f, task], "scope": finances})
    assert res.status_code == 200
    body = res.get_json()
    assert body["failures"] == []
    assert body["summary"]["stamped"] == 3   # File + Artifact + Task
    by_origin = {r["origin"]: r for r in body["results"]}
    assert by_origin[f]["stamped"] == 2      # File + Artifact
    assert by_origin[task]["stamped"] == 1   # the task entity itself
    assert by_origin[task]["kind"] == "tasks"

    row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (task,)).fetchone()
    assert json.loads(row["data"]).get("scopes") == [finances]
    art = core._conn.execute(
        "SELECT data FROM entity WHERE type='Artifact' AND superseded_by IS NULL"
    ).fetchone()
    assert json.loads(art["data"]).get("scopes") == [finances]

    # exactly one of origin_uuid / origin_uuids; cap at 200
    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": f, "origin_uuids": [f]})
    assert res.status_code == 400
    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuids": ["x"] * 201, "scope": finances})
    assert res.status_code == 400
    # JWT-only (agent API key refuses)
    res = client.post("/api/v1/triage/provenance/decide",
                      headers={"X-API-Key": "k", "Content-Type": "application/json"},
                      json={"origin_uuids": [f], "scope": finances})
    assert res.status_code in (401, 403)


def test_chat_decide_cascades_chat_level(client, auth_headers, core, triage_uuid):
    """ConversationLog decide stamps chat-level: the entity plus its
    wa_chat_jid messages (pinned ones hold). The queue lists the chat as
    an entity origin card with its member count."""
    finances = _scope(core, "Finances")
    chat = "Test Chat"
    log = _entity(core, "ConversationLog",
                  {"title": chat, "chat": chat, "chat_type": "group",
                   "scopes": [triage_uuid]})
    m1 = _fact(core, "Message", {"body": "one"},
               {"scopes": [triage_uuid], "wa_chat_jid": chat})
    _fact(core, "Message", {"body": "two"},
          {"scopes": [triage_uuid], "wa_chat_jid": chat})
    _fact(core, "Message", {"body": "elsewhere"},
          {"scopes": [triage_uuid], "wa_chat_jid": "Other"})

    body = client.get("/api/v1/triage/provenance", headers=auth_headers).get_json()
    cards = [e for e in body["queue"] if e.get("entity")]
    assert len(cards) == 1
    assert cards[0]["kind"] == "chats"
    assert cards[0]["member_count"] == 2
    assert cards[0]["uuid"].endswith(log)

    # pin m1 — it holds its scope through the chat decision
    res = client.post("/api/v1/triage/provenance/pin", headers=auth_headers,
                      json={"uuid": m1, "pinned": True})
    assert res.status_code == 200
    pin_new = res.get_json()["results"][0]["new_uuid"]

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": log, "scope": finances})
    assert res.status_code == 200
    body = res.get_json()
    assert body["failures"] == []
    skipped = [r for r in body["results"] if r.get("skipped") == "pinned"]
    assert len(skipped) == 1
    assert sum(1 for r in body["results"] if r.get("kind") == "entity") == 1

    row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (log,)).fetchone()
    assert json.loads(row["data"]).get("scopes") == [finances]
    with get_soil() as soil:
        m2 = soil.get_fact([r for r in body["results"]
                            if r.get("kind") == "fact"][0]["new_uuid"])
        assert m2.metadata["scopes"] == [finances]
        held = soil.get_fact(pin_new)
        assert held.metadata["scopes"] == [triage_uuid]
        assert held.metadata["pinned"] is True


def test_calendar_decide_stamps_entity_only(client, auth_headers, core, triage_uuid):
    """Calendar decide stamps the entity; member events ride the RFC-014
    ladder at read time — materialization stays the explicit backfill."""
    finances = _scope(core, "Finances")
    cal = _entity(core, "Calendar", {"title": "Test Cal",
                                     "scopes": [triage_uuid]})
    event = _entity(core, "Event", {"title": "Ev", "starts_at": "2026-01-01",
                                    "scopes": [triage_uuid]})
    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": cal, "scope": finances})
    assert res.status_code == 200
    assert res.get_json()["failures"] == []
    cal_row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (cal,)).fetchone()
    assert json.loads(cal_row["data"]).get("scopes") == [finances]
    ev_row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (event,)).fetchone()
    assert json.loads(ev_row["data"]).get("scopes") == [triage_uuid]


def test_decide_logs_tree_granularity_action(client, auth_headers, core, triage_uuid):
    """The decide verb attributes one compact Action per origin
    (params.target = origin, params.metadata.scopes = decision) so the
    eval decision log keys tree-granularity decisions."""
    finances = _scope(core, "Finances")
    f = _fact(core, "File", {"filename": "logged.pdf"}, {"scopes": [triage_uuid]})
    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": f, "scope": finances})
    assert res.status_code == 200
    assert res.get_json()["failures"] == []
    with get_soil() as soil:
        rows = soil._get_connection().execute(
            """SELECT data FROM item WHERE _type = 'Action'
               AND superseded_by IS NULL
               AND json_extract(data, '$.operation') = 'decide'"""
        ).fetchall()
    targets = [(json.loads(r["data"]).get("params") or {}).get("target")
               for r in rows]
    assert f in targets


def test_deriving_gate_blocks_single_document(client, auth_headers, core, triage_uuid):
    """§4.5 on the singles pass: a zero-edge Triage Document still deriving
    (engine != manual, no Artifact successor) counts `deriving`, not queue;
    a parked (engine=manual) single routes in."""
    _scope(core, "Finances")
    _fact(core, "Document", {"label": "solo.docling.json"},
          {"scopes": [triage_uuid], "engine": "docling"})
    parked = _fact(core, "Document", {"label": "solo.manual.json"},
                   {"scopes": [triage_uuid], "engine": "manual"})

    body = client.get("/api/v1/triage/provenance", headers=auth_headers).get_json()
    assert body["counts"]["deriving"] == 1
    labels = {e["origins"][0]["label"] for e in body["queue"]}
    assert "solo.manual.json" in labels and "solo.docling.json" not in labels
    # queue cards carry canonical_at so the newest-first sort is real
    assert all(e.get("canonical_at") for e in body["queue"])


def test_bulk_duplicate_refs_dedupe(client, auth_headers, core, triage_uuid):
    """A member reachable from two selected origins (here: the same ref
    listed twice) is claimed once — no spurious superseded-guard failure,
    stamped sums stay honest (review P1-1)."""
    finances = _scope(core, "Finances")
    f = _fact(core, "File", {"filename": "dupe.pdf"}, {"scopes": [triage_uuid]})
    _artifact(core, "dupe.pdf", [triage_uuid], None, f)

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuids": [f, f], "scope": finances})
    assert res.status_code == 200
    body = res.get_json()
    assert body["failures"] == []
    assert body["summary"]["stamped"] == 2   # File + Artifact, once
    # the first ref claims both stamps; the duplicate claims none
    assert [r["stamped"] for r in body["results"]] == [2, 0]


def test_entity_with_real_scope_not_queued(client, auth_headers, core, triage_uuid):
    """The undecided predicate is symmetric: an entity carrying a real
    scope alongside Triage is decided, exactly like the facts side."""
    _entity(core, "Task", {"title": "mixed task", "kind": "task",
                           "status": "confirmed",
                           "scopes": [triage_uuid, "c66d7bc4-3c7c-4b3e-8988-33ea890273bb"]})

    body = client.get("/api/v1/triage/provenance", headers=auth_headers).get_json()
    assert [e for e in body["queue"] if e.get("entity")] == []


def test_single_unknown_origin_is_400(client, auth_headers, core, triage_uuid):
    """Single decide on a non-member ref stays a validation error (the
    bulk path reports it as a per-origin failure instead)."""
    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": "soil_00000000-0000-4000-8000-000000000000",
                            "unscoped": True})
    assert res.status_code == 400


def test_pinned_entity_origin_skipped(client, auth_headers, core, triage_uuid):
    """§4.4 on entity origins: a pinned chat holds its own scope — the
    decide skips the whole origin (entity + cascade), stamps nothing."""
    finances = _scope(core, "Finances")
    chat = "Pinned Chat"
    log = _entity(core, "ConversationLog",
                  {"title": chat, "chat": chat, "chat_type": "group",
                   "scopes": [triage_uuid], "pinned": True})
    _fact(core, "Message", {"body": "held"},
          {"scopes": [triage_uuid], "wa_chat_jid": chat})

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": log, "scope": finances})
    assert res.status_code == 200
    body = res.get_json()
    assert body["failures"] == []
    assert body["summary"]["stamped"] == 0
    assert body["summary"]["skipped_pinned"] == 1
    row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (log,)).fetchone()
    assert json.loads(row["data"]).get("scopes") == [triage_uuid]


# ============================================================================
# RFC-017 P2 item-5 (2026-12-07): tada task-Event queue cards + Recurrence
# entity origins. The Facts/Entities/Chats tabs retire — these populations
# (invisible to the FACT_TYPES universe) must stay decidable through the
# unified queue alone.
# ============================================================================


def test_task_event_fact_queues_as_task_card(client, auth_headers, core, triage_uuid):
    """Tada tasks land as Event facts with data.kind='task' (memogarden#13's
    shape) — §4.2 Task origins, decision-ready at ingest. The queue carries
    them as task-kind cards with member_count 0 (Events are not graph
    members — they cannot edge into the FACT_TYPES universe)."""
    event = _fact(core, "Event",
                  {"title": "Pick up SPX package for HC", "kind": "task",
                   "source_id": "tada-123", "status": "needsAction"},
                  {"scopes": [triage_uuid]})

    body = client.get("/api/v1/triage/provenance", headers=auth_headers).get_json()
    cards = [e for e in body["queue"] if e["kind"] == "tasks" and not e.get("entity")]
    assert len(cards) == 1
    card = cards[0]
    assert card["origins"][0]["uuid"] == event
    assert card["origins"][0]["type"] == "Event"
    assert card["origins"][0]["label"] == "Pick up SPX package for HC"
    assert card["member_count"] == 0
    assert card["undecided"] is True and card["deriving"] is False
    assert card["verdict"] == "not_evaluable"
    assert card["canonical_at"]
    assert body["counts"]["queue_by_kind"]["tasks"] == 1


def test_gcal_events_and_decided_task_events_not_queued(client, auth_headers, core, triage_uuid):
    """Only task-Events queue: a gcal-shaped Event (no data.kind='task')
    stays calendar-governed (RFC-014 ladder + backfill dialog) and never
    queues; a task-Event also carrying a non-Triage scope is decided —
    the uniform-triage predicate excludes it, exactly like entities."""
    _fact(core, "Event", {"title": "Dentist", "starts_at": "2026-12-10"},
          {"scopes": [triage_uuid]})  # gcal shape: no kind='task'
    _fact(core, "Event", {"title": "already swept", "kind": "task"},
          {"scopes": [triage_uuid, "c66d7bc4-3c7c-4b3e-8988-33ea890273bb"]})

    body = client.get("/api/v1/triage/provenance", headers=auth_headers).get_json()
    assert [e for e in body["queue"] if e["kind"] == "tasks"] == []
    assert body["counts"]["queue"] == 0


def test_recurrence_entity_queues_and_decides_entity_only(client, auth_headers, core, triage_uuid):
    """A triage-stamped Recurrence entity (a tada task's recurrence rule)
    queues as a task-kind entity card; the decide stamps the ENTITY only —
    no soil fact amend rides along (entity-only path)."""
    finances = _scope(core, "Finances")
    rec = _entity(core, "Recurrence",
                  {"title": "Yuzu deworming", "rrule": "FREQ=MONTHLY",
                   "scopes": [triage_uuid]})

    body = client.get("/api/v1/triage/provenance", headers=auth_headers).get_json()
    cards = [e for e in body["queue"] if e.get("entity") and e["kind"] == "tasks"]
    assert len(cards) == 1
    assert cards[0]["uuid"].endswith(rec)
    assert cards[0]["type"] == "Recurrence"

    with get_soil() as soil:
        superseded_before = soil._get_connection().execute(
            "SELECT COUNT(*) AS n FROM item WHERE superseded_by IS NOT NULL"
        ).fetchone()["n"]

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": rec, "scope": finances})
    assert res.status_code == 200
    body = res.get_json()
    assert body["failures"] == []
    assert body["summary"]["stamped"] == 1
    # entity-only: exactly one stamp and it is the entity — no fact ops
    assert [r["kind"] for r in body["results"]] == ["entity"]

    row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (rec,)).fetchone()
    assert json.loads(row["data"]).get("scopes") == [finances]
    with get_soil() as soil:
        superseded_after = soil._get_connection().execute(
            "SELECT COUNT(*) AS n FROM item WHERE superseded_by IS NOT NULL"
        ).fetchone()["n"]
    # no soil writes: an amend would supersede a row; the entity-only path
    # leaves Soil's fact history untouched
    assert superseded_after == superseded_before


def test_decide_on_task_event_origin_stamps_the_fact(client, auth_headers, core, triage_uuid):
    """The decide verb's Event-task route: an Event fact outside FACT_TYPES
    maps to None in collect_trees, so the verb amends the single fact
    directly (resolve_live → read → amend metadata.scopes) and attributes
    one decide Action with params.target = the origin uuid as sent."""
    finances = _scope(core, "Finances")
    event = _fact(core, "Event",
                  {"title": "Pick up SPX package for HC", "kind": "task"},
                  {"scopes": [triage_uuid], "source": "tada"})

    res = client.post("/api/v1/triage/provenance/decide",
                      headers=auth_headers,
                      json={"origin_uuid": event, "scope": finances})
    assert res.status_code == 200
    body = res.get_json()
    assert body["failures"] == []
    assert body["summary"]["stamped"] == 1
    assert len(body["results"]) == 1
    assert body["results"][0]["kind"] == "fact"

    with get_soil() as soil:
        # the amend supersedes — read the NEW version (system#14 trap)
        stamped = soil.get_fact(
            body["results"][0]["new_uuid"].removeprefix("soil_"))
        assert stamped.metadata["scopes"] == [finances]
        assert stamped.data["kind"] == "task"  # data rides the amend untouched
        rows = soil._get_connection().execute(
            """SELECT data FROM item WHERE _type = 'Action'
               AND superseded_by IS NULL
               AND json_extract(data, '$.operation') = 'decide'"""
        ).fetchall()
    targets = [(json.loads(r["data"]).get("params") or {}).get("target")
               for r in rows]
    assert event in targets
