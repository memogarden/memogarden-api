"""Tests for Semantic API Core bundle and Soil bundle verbs.

Per RFC-005 v7, the Semantic API is a message-passing interface with:
- Request: {"op": "verb", ...}
- Response: {"ok": true, "actor": "...", "timestamp": "...", "result": {...}}

Session 1 tests Core bundle verbs:
- create: Create entity (baseline types)
- get: Get entity by UUID
- edit: Edit entity (set/unset semantics)
- forget: Soft delete entity
- query: Query entities with filters

Session 2 tests Soil bundle verbs:
- add: Add fact (bring external data into MemoGarden)
- amend: Amend fact (create superseding fact)
- get: Get fact by UUID (routes based on UUID prefix)
- query: Query facts with filters
"""



class TestSemanticAPIResponseEnvelope:
    """Test response envelope format."""

    def test_response_envelope_success(self, client, auth_headers):
        """Test successful response has required fields."""
        response = client.post(
            "/mg",
            json={"op": "query"},
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()

        # Required response envelope fields (RFC-005 v7)
        assert "ok" in data
        assert "actor" in data
        assert "timestamp" in data
        assert "result" in data

        # Success response
        assert data["ok"] is True
        assert data["actor"] == "testuser"

    def test_response_envelope_error(self, client, auth_headers):
        """Test error response has required fields."""
        response = client.post(
            "/mg",
            json={"op": "invalid"},
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()

        # Required error envelope fields
        assert "ok" in data
        assert "actor" in data
        assert "timestamp" in data
        assert "error" in data

        # Error response
        assert data["ok"] is False
        assert "type" in data["error"]
        assert "message" in data["error"]


class TestSemanticAPIAuthentication:
    """Test Semantic API requires authentication."""

    def test_unauthenticated_request_rejected(self, client):
        """Test unauthenticated requests are rejected."""
        response = client.post(
            "/mg",
            json={"op": "query"}
        )

        assert response.status_code == 401


class TestCreateVerb:
    """Tests for create verb."""

    def test_create_entity(self, client, auth_headers):
        """Test creating an entity via Semantic API."""
        response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "Entity",
                "data": {"name": "Test Entity", "value": 42}
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert "result" in data

        # Verify entity structure
        result = data["result"]
        assert "uuid" in result
        assert result["type"] == "Entity"
        assert result["data"]["name"] == "Test Entity"
        assert result["data"]["value"] == 42
        assert "hash" in result
        assert "version" in result
        assert "created_at" in result

    def test_create_transaction_type(self, client, auth_headers):
        """Test creating a Transaction entity (baseline type)."""
        response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "Transaction",
                "data": {
                    "amount": -15.50,
                    "account": "Personal",
                    "category": "Food"
                }
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data["result"]["type"] == "Transaction"

    def test_create_unsupported_type_fails(self, client, auth_headers):
        """Test creating unsupported entity type fails."""
        response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "CustomType",
                "data": {}
            },
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()
        assert data["ok"] is False
        assert "not supported" in data["error"]["message"]


class TestGetVerb:
    """Tests for get verb."""

    def test_get_entity(self, client, auth_headers):
        """Test getting an entity by UUID."""
        # First create an entity
        create_response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "Entity",
                "data": {"name": "Test"}
            },
            headers=auth_headers
        )
        entity_uuid = create_response.get_json()["result"]["uuid"]

        # Get the entity
        response = client.post(
            "/mg",
            json={
                "op": "get",
                "target": entity_uuid
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data["result"]["uuid"] == entity_uuid

    def test_get_entity_with_uuid_prefix(self, client, auth_headers):
        """Test getting entity accepts prefixed UUID."""
        # Create entity
        create_response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "Entity",
                "data": {}
            },
            headers=auth_headers
        )
        entity_uuid = create_response.get_json()["result"]["uuid"]

        # Get with prefix
        response = client.post(
            "/mg",
            json={
                "op": "get",
                "target": entity_uuid  # Already has core_ prefix
            },
            headers=auth_headers
        )

        assert response.status_code == 200

    def test_get_entity_not_found(self, client, auth_headers):
        """Test getting non-existent entity returns 404."""
        response = client.post(
            "/mg",
            json={
                "op": "get",
                "target": "core_00000000-0000-0000-0000-000000000000"
            },
            headers=auth_headers
        )

        assert response.status_code == 404
        data = response.get_json()
        assert data["ok"] is False
        assert "not found" in data["error"]["message"].lower()


class TestEditVerb:
    """Tests for edit verb with set/unset semantics."""

    def test_edit_entity_set(self, client, auth_headers):
        """Test editing entity with set operation."""
        # Create entity
        create_response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "Entity",
                "data": {"name": "Original", "value": 1}
            },
            headers=auth_headers
        )
        entity_uuid = create_response.get_json()["result"]["uuid"]

        # Edit with set
        response = client.post(
            "/mg",
            json={
                "op": "edit",
                "target": entity_uuid,
                "set": {"name": "Updated", "new_field": "added"}
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data["result"]["data"]["name"] == "Updated"
        assert data["result"]["data"]["new_field"] == "added"
        assert data["result"]["data"]["value"] == 1  # Original value preserved

    def test_edit_entity_unset(self, client, auth_headers):
        """Test editing entity with unset operation."""
        # Create entity
        create_response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "Entity",
                "data": {"name": "Test", "temp": "remove_me"}
            },
            headers=auth_headers
        )
        entity_uuid = create_response.get_json()["result"]["uuid"]

        # Edit with unset
        response = client.post(
            "/mg",
            json={
                "op": "edit",
                "target": entity_uuid,
                "unset": ["temp"]
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert "temp" not in data["result"]["data"]
        assert data["result"]["data"]["name"] == "Test"

    def test_edit_entity_set_and_unset(self, client, auth_headers):
        """Test editing entity with both set and unset."""
        # Create entity
        create_response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "Entity",
                "data": {"old": "value", "keep": "this"}
            },
            headers=auth_headers
        )
        entity_uuid = create_response.get_json()["result"]["uuid"]

        # Edit with set and unset
        response = client.post(
            "/mg",
            json={
                "op": "edit",
                "target": entity_uuid,
                "set": {"new": "value"},
                "unset": ["old"]
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert "old" not in data["result"]["data"]
        assert data["result"]["data"]["new"] == "value"
        assert data["result"]["data"]["keep"] == "this"


class TestForgetVerb:
    """Tests for forget verb (soft delete)."""

    def test_forget_entity(self, client, auth_headers):
        """Test forgetting an entity (soft delete)."""
        # Create entity
        create_response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "Entity",
                "data": {"name": "To Forget"}
            },
            headers=auth_headers
        )
        entity_uuid = create_response.get_json()["result"]["uuid"]

        # Forget entity
        response = client.post(
            "/mg",
            json={
                "op": "forget",
                "target": entity_uuid
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data["result"]["superseded_by"] is not None
        assert data["result"]["superseded_at"] is not None

    def test_forget_entity_not_found(self, client, auth_headers):
        """Test forgetting non-existent entity returns 404."""
        response = client.post(
            "/mg",
            json={
                "op": "forget",
                "target": "core_00000000-0000-0000-0000-000000000000"
            },
            headers=auth_headers
        )

        assert response.status_code == 404


class TestQueryVerb:
    """Tests for query verb."""

    def test_query_all_entities(self, client, auth_headers):
        """Test querying all entities."""
        response = client.post(
            "/mg",
            json={
                "op": "query"
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert "results" in data["result"]
        assert "total" in data["result"]
        assert "start_index" in data["result"]
        assert "count" in data["result"]

    def test_query_by_type(self, client, auth_headers):
        """Test querying entities filtered by type."""
        # Create entities of different types
        client.post(
            "/mg",
            json={"op": "create", "type": "Entity", "data": {}},
            headers=auth_headers
        )
        client.post(
            "/mg",
            json={"op": "create", "type": "Transaction", "data": {}},
            headers=auth_headers
        )

        # Query for Entity type only
        response = client.post(
            "/mg",
            json={
                "op": "query",
                "type": "Entity"
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        # All results should be Entity type
        for result in data["result"]["results"]:
            assert result["type"] == "Entity"

    def test_query_pagination(self, client, auth_headers):
        """Test query with pagination."""
        # Create multiple entities
        for _ in range(5):
            client.post(
                "/mg",
                json={"op": "create", "type": "Entity", "data": {}},
                headers=auth_headers
            )

        # Query with limit
        response = client.post(
            "/mg",
            json={
                "op": "query",
                "count": 2
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert len(data["result"]["results"]) <= 2
        assert data["result"]["count"] <= 2


class TestSemanticAPIValidation:
    """Test request validation."""

    def test_missing_op_field(self, client, auth_headers):
        """Test request without op field fails."""
        response = client.post(
            "/mg",
            json={},
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()
        assert data["ok"] is False
        assert "op" in data["error"]["message"].lower()

    def test_invalid_operation(self, client, auth_headers):
        """Test invalid operation name fails."""
        response = client.post(
            "/mg",
            json={"op": "not_a_real_verb"},
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()
        assert data["ok"] is False
        assert "unsupported" in data["error"]["message"].lower()

    def test_missing_required_fields(self, client, auth_headers):
        """Test missing required fields fails."""
        response = client.post(
            "/mg",
            json={"op": "create"},  # Missing required 'type' field
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()
        assert data["ok"] is False

    def test_empty_unset_list_fails(self, client, auth_headers):
        """Test empty unset list fails validation."""
        response = client.post(
            "/mg",
            json={
                "op": "edit",
                "target": "core_abc",
                "unset": []  # Empty list not allowed
            },
            headers=auth_headers
        )

        assert response.status_code == 400


class TestSemanticAPINullSemantics:
    """Test null value semantics (RFC-005 v7)."""

    def test_null_in_data(self, client, auth_headers):
        """Test null values in data field are preserved."""
        response = client.post(
            "/mg",
            json={
                "op": "create",
                "type": "Entity",
                "data": {"field": None}
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data["result"]["data"]["field"] is None


class TestAddVerb:
    """Tests for add verb (Soil bundle)."""

    def test_add_note_fact(self, client, auth_headers):
        """Test adding a Note fact via Semantic API."""
        response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Note",
                "data": {
                    "title": "Test Note",
                    "description": "This is a test note"
                }
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert "result" in data

        # Verify fact structure
        result = data["result"]
        assert "uuid" in result
        assert result["type"] == "Note"
        assert result["data"]["title"] == "Test Note"
        assert result["data"]["description"] == "This is a test note"
        assert result["uuid"].startswith("soil_")
        assert "integrity_hash" in result
        assert "realized_at" in result
        assert "canonical_at" in result
        assert result["fidelity"] == "full"

    def test_add_message_fact(self, client, auth_headers):
        """Test adding a Message fact (baseline type)."""
        response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Message",
                "data": {
                    "from": "alice@example.com",
                    "to": ["bob@example.com"],
                    "content": "Hello Bob"
                }
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data["result"]["type"] == "Message"

    def test_add_subscription_fact(self, client, auth_headers):
        """Subscription (RSS/Atom feed) is operator-authored via
        `memogarden import opml` — schemas/subscription.yaml. Entry facts
        themselves enter through the provider runtime, not this verb."""
        response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Subscription",
                "data": {
                    "xml_url": "https://rachelbythebay.com/w/atom.xml",
                    "title": "Rachel by the Bay",
                    "categories": ["Tech Blogs"],
                },
                "metadata": {"source": "opml"},
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        result = data["result"]
        assert result["type"] == "Subscription"
        assert result["data"]["xml_url"] == "https://rachelbythebay.com/w/atom.xml"

        # and it is queryable by type + xml_url (the import verb's dedup probe)
        query = client.post(
            "/mg",
            json={
                "op": "query",
                "target_type": "fact",
                "type": "Subscription",
                "filters": {"xml_url": "https://rachelbythebay.com/w/atom.xml"},
            },
            headers=auth_headers,
        )
        assert query.status_code == 200
        qdata = query.get_json()
        assert qdata["ok"] is True
        assert qdata["result"]["total"] >= 1

    def test_query_facts_metadata_filters(self, client, auth_headers):
        """The reserved `metadata.` prefix filters the metadata column
        (#65): Event facts carry verdict and provenance there, so without
        it 'all completed tada events' is inexpressible. Bare `metadata`
        is rejected as ambiguous; data filters keep working alongside."""
        tada_done = {
            "op": "add", "type": "Event",
            "data": {"source_id": "mg-meta-1", "title": "Tada done"},
            "metadata": {"source": "tada", "status": "completed",
                         "resolved_at": "2026-11-19T08:00:00+00:00"},
        }
        gcal_event = {
            "op": "add", "type": "Event",
            "data": {"source_id": "mg-meta-2", "title": "Gcal occurred"},
            "metadata": {"source": "google_calendar", "status": "occurred"},
        }
        for payload in (tada_done, gcal_event):
            r = client.post("/mg", json=payload, headers=auth_headers)
            assert r.status_code == 200

        def query(filters):
            return client.post("/mg", json={
                "op": "query", "target_type": "fact", "type": "Event",
                "filters": filters,
            }, headers=auth_headers).get_json()["result"]

        done = query({"metadata.source": "tada",
                      "metadata.status": "completed"})
        ids = [f["data"]["source_id"] for f in done["results"]]
        assert "mg-meta-1" in ids and "mg-meta-2" not in ids

        occurred = query({"metadata.source": "google_calendar"})
        assert "mg-meta-2" in [f["data"]["source_id"]
                               for f in occurred["results"]]
        assert "mg-meta-1" not in [f["data"]["source_id"]
                                   for f in occurred["results"]]

        # data filter still routes to data, metadata filter to metadata
        both = query({"source_id": "mg-meta-1",
                      "metadata.status": "completed"})
        assert both["total"] == 1

        # bare 'metadata' rejected as ambiguous
        r = client.post("/mg", json={
            "op": "query", "target_type": "fact", "type": "Event",
            "filters": {"metadata": "tada"},
        }, headers=auth_headers)
        assert r.status_code == 400
        assert "metadata" in r.get_json()["error"]["message"]

    def test_query_facts_nested_metadata_filters(self, client, auth_headers):
        """Nested dotted metadata paths address sub-objects — slice 5.1b's
        remap re-derivation (decision 13) re-derives the drained-fact
        mapping from `metadata.refs.<app_id>`:
        metadata.refs.tada → json_extract(metadata, '$.refs.tada'). The
        path builder passes dotted segments straight through, and the
        app_id charset ([a-z0-9_-]) is JSON-path-safe as-is, dashes
        included — no quoting needed."""
        r = client.post("/mg", json={
            "op": "add", "type": "Event",
            "data": {"source_id": "mg-nested-1", "title": "Drained"},
            "metadata": {"source": "tada", "refs": {"tada": "uid::2026-12-13"}},
        }, headers=auth_headers)
        assert r.status_code == 200

        def query(filters):
            return client.post("/mg", json={
                "op": "query", "target_type": "fact", "type": "Event",
                "filters": filters,
            }, headers=auth_headers).get_json()["result"]

        hit = query({"metadata.refs.tada": "uid::2026-12-13"})
        ids = [f["data"]["source_id"] for f in hit["results"]]
        assert "mg-nested-1" in ids

        miss = query({"metadata.refs.tada": "other-uid"})
        assert "mg-nested-1" not in [
            f["data"]["source_id"] for f in miss["results"]
        ]

        # dash-bearing app_id segment (the app_id grammar allows dashes)
        r2 = client.post("/mg", json={
            "op": "add", "type": "Event",
            "data": {"source_id": "mg-nested-2", "title": "Dashed"},
            "metadata": {"source": "tada", "refs": {"my-tada-app": "u2"}},
        }, headers=auth_headers)
        assert r2.status_code == 200
        dashed = query({"metadata.refs.my-tada-app": "u2"})
        assert "mg-nested-2" in [
            f["data"]["source_id"] for f in dashed["results"]
        ]

    def test_add_unsupported_type_fails(self, client, auth_headers):
        """Test adding unsupported fact type fails."""
        response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "CustomFact",
                "data": {}
            },
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()
        assert data["ok"] is False
        assert "not supported" in data["error"]["message"]

    def test_add_fact_with_metadata(self, client, auth_headers):
        """Test adding a fact with metadata."""
        response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Note",
                "data": {"description": "Test"},
                "metadata": {"source": "test", "priority": 1}
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data["result"]["metadata"]["source"] == "test"
        assert data["result"]["metadata"]["priority"] == 1


class TestAmendVerb:
    """Tests for amend verb (Soil bundle)."""

    def test_amend_fact(self, client, auth_headers):
        """Test amending a fact creates superseding fact."""
        # Create original fact
        add_response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Note",
                "data": {
                    "title": "Original",
                    "description": "Original content"
                }
            },
            headers=auth_headers
        )
        fact_uuid = add_response.get_json()["result"]["uuid"]

        # Amend the fact
        response = client.post(
            "/mg",
            json={
                "op": "amend",
                "target": fact_uuid,
                "data": {
                    "title": "Corrected",
                    "description": "Corrected content"
                }
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True

        # Verify amended fact
        result = data["result"]
        assert result["type"] == "Note"
        assert result["data"]["title"] == "Corrected"
        assert result["data"]["description"] == "Corrected content"
        assert result["uuid"].startswith("soil_")
        # New UUID for amended fact
        assert result["uuid"] != fact_uuid

        # Verify original is superseded
        original_response = client.post(
            "/mg",
            json={"op": "get", "target": fact_uuid},
            headers=auth_headers
        )
        original = original_response.get_json()["result"]
        assert original["superseded_by"] is not None
        assert original["superseded_at"] is not None

    def test_amend_fact_preserves_metadata(self, client, auth_headers):
        """Test amending a fact preserves original metadata."""
        # Create fact with metadata
        add_response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Note",
                "data": {"description": "Test"},
                "metadata": {"original": "value"}
            },
            headers=auth_headers
        )
        fact_uuid = add_response.get_json()["result"]["uuid"]

        # Amend with additional metadata
        response = client.post(
            "/mg",
            json={
                "op": "amend",
                "target": fact_uuid,
                "data": {"description": "Amended"},
                "metadata": {"new": "field"}
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        # Metadata should be merged
        assert data["result"]["metadata"]["original"] == "value"
        assert data["result"]["metadata"]["new"] == "field"

    def test_amend_nonexistent_fact_fails(self, client, auth_headers):
        """Test amending non-existent fact returns 404."""
        response = client.post(
            "/mg",
            json={
                "op": "amend",
                "target": "soil_00000000-0000-0000-0000-000000000000",
                "data": {"description": "Amended"}
            },
            headers=auth_headers
        )

        assert response.status_code == 404

    def test_amend_superseded_fact_fails(self, client, auth_headers):
        """Test amending a fact that is already superseded fails."""
        # Create and amend a fact
        add_response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Note",
                "data": {"description": "Original"}
            },
            headers=auth_headers
        )
        fact_uuid = add_response.get_json()["result"]["uuid"]

        client.post(
            "/mg",
            json={
                "op": "amend",
                "target": fact_uuid,
                "data": {"description": "First amendment"}
            },
            headers=auth_headers
        )

        # Try to amend again (should fail because original is superseded)
        response = client.post(
            "/mg",
            json={
                "op": "amend",
                "target": fact_uuid,
                "data": {"description": "Second amendment"}
            },
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()
        assert data["ok"] is False
        assert "superseded" in data["error"]["message"].lower()

    def test_amend_superseded_error_is_actionable(self, client, auth_headers):
        """The superseded 400 carries details.superseded_by — system#14's
        resolve-and-retry contract: retarget to the live uuid and retry
        (the mg_client amend sugar does this automatically)."""
        add_response = client.post(
            "/mg",
            json={"op": "add", "type": "Note", "data": {"description": "Original"}},
            headers=auth_headers
        )
        fact_uuid = add_response.get_json()["result"]["uuid"]
        amend_response = client.post(
            "/mg",
            json={"op": "amend", "target": fact_uuid,
                  "data": {"description": "First amendment"}},
            headers=auth_headers
        )
        live_uuid = amend_response.get_json()["result"]["uuid"]

        response = client.post(
            "/mg",
            json={"op": "amend", "target": fact_uuid,
                  "data": {"description": "Second amendment"}},
            headers=auth_headers
        )
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["superseded_by"] == live_uuid
        assert details["fact_uuid"] == fact_uuid


class TestGetFactVerb:
    """Tests for get verb with facts (Soil bundle)."""

    def test_get_fact_by_uuid(self, client, auth_headers):
        """Test getting a fact by UUID."""
        # Create a fact
        add_response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Note",
                "data": {"description": "Test note"}
            },
            headers=auth_headers
        )
        fact_uuid = add_response.get_json()["result"]["uuid"]

        # Get the fact
        response = client.post(
            "/mg",
            json={
                "op": "get",
                "target": fact_uuid
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data["result"]["uuid"] == fact_uuid

    def test_get_fact_routes_on_prefix(self, client, auth_headers):
        """Test get verb routes correctly based on UUID prefix."""
        # Create a fact (soil_ prefix)
        add_response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Note",
                "data": {"description": "Test"}
            },
            headers=auth_headers
        )
        fact_uuid = add_response.get_json()["result"]["uuid"]

        # Get with soil_ prefix
        response = client.post(
            "/mg",
            json={
                "op": "get",
                "target": fact_uuid
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        # Should return fact, not entity
        assert "integrity_hash" in data["result"]
        assert "realized_at" in data["result"]

    def test_get_fact_not_found(self, client, auth_headers):
        """Test getting non-existent fact returns 404."""
        response = client.post(
            "/mg",
            json={
                "op": "get",
                "target": "soil_00000000-0000-0000-0000-000000000000"
            },
            headers=auth_headers
        )

        assert response.status_code == 404
        data = response.get_json()
        assert data["ok"] is False
        assert "not found" in data["error"]["message"].lower()


class TestQueryFactsVerb:
    """Tests for query verb with facts (Soil bundle)."""

    def test_query_all_facts(self, client, auth_headers):
        """Test querying all facts via target_type=fact."""
        # Create a few facts
        client.post(
            "/mg",
            json={"op": "add", "type": "Note", "data": {"description": "Note 1"}},
            headers=auth_headers
        )
        client.post(
            "/mg",
            json={"op": "add", "type": "Message", "data": {"content": "Message 1"}},
            headers=auth_headers
        )

        # Query for facts
        response = client.post(
            "/mg",
            json={
                "op": "query",
                "target_type": "fact"
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert "results" in data["result"]
        assert "total" in data["result"]

    def test_query_facts_by_type(self, client, auth_headers):
        """Test querying facts filtered by type."""
        # Create facts of different types
        client.post(
            "/mg",
            json={"op": "add", "type": "Note", "data": {"description": "Note 1"}},
            headers=auth_headers
        )
        client.post(
            "/mg",
            json={"op": "add", "type": "Message", "data": {"content": "Message 1"}},
            headers=auth_headers
        )
        client.post(
            "/mg",
            json={"op": "add", "type": "Note", "data": {"description": "Note 2"}},
            headers=auth_headers
        )

        # Query for Note type only
        response = client.post(
            "/mg",
            json={
                "op": "query",
                "target_type": "fact",
                "type": "Note"
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        # All results should be Note type
        for result in data["result"]["results"]:
            assert result["type"] == "Note"

    def test_query_facts_excludes_superseded(self, client, auth_headers):
        """Test query excludes superseded facts by default."""
        # Create and supersede a fact
        add_response = client.post(
            "/mg",
            json={
                "op": "add",
                "type": "Note",
                "data": {"description": "Original"}
            },
            headers=auth_headers
        )
        fact_uuid = add_response.get_json()["result"]["uuid"]

        client.post(
            "/mg",
            json={
                "op": "amend",
                "target": fact_uuid,
                "data": {"description": "Amended"}
            },
            headers=auth_headers
        )

        # Query facts - should not include superseded
        response = client.post(
            "/mg",
            json={
                "op": "query",
                "target_type": "fact",
                "type": "Note"
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        # All results should not be superseded
        for result in data["result"]["results"]:
            assert result["superseded_by"] is None

    def test_query_facts_pagination(self, client, auth_headers):
        """Test query facts with pagination."""
        # Create multiple facts
        for i in range(5):
            client.post(
                "/mg",
                json={
                    "op": "add",
                    "type": "Note",
                    "data": {"description": f"Note {i}"}
                },
                headers=auth_headers
            )

        # Query with limit
        response = client.post(
            "/mg",
            json={
                "op": "query",
                "target_type": "fact",
                "count": 2
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert len(data["result"]["results"]) <= 2
        assert data["result"]["count"] <= 2


class TestLinkVerb:
    """Tests for link verb (Relations bundle - RFC-002)."""

    def test_link_entities(self, client, auth_headers):
        """Test creating a user relation between two entities."""
        # Create two entities
        source_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {"name": "Source"}},
            headers=auth_headers
        )
        source_uuid = source_response.get_json()["result"]["uuid"]

        target_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {"name": "Target"}},
            headers=auth_headers
        )
        target_uuid = target_response.get_json()["result"]["uuid"]

        # Create link
        response = client.post(
            "/mg",
            json={
                "op": "link",
                "kind": "explicit_link",
                "source": source_uuid,
                "source_type": "entity",
                "target": target_uuid,
                "target_type": "entity",
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True

        # Verify relation structure
        result = data["result"]
        assert "uuid" in result
        assert result["uuid"].startswith("core_")
        assert result["kind"] == "explicit_link"
        assert result["source"] == source_uuid
        assert result["target"] == target_uuid
        assert result["source_type"] == "entity"
        assert result["target_type"] == "entity"
        assert "time_horizon" in result
        assert "last_access_at" in result
        assert "created_at" in result

    def test_link_with_custom_horizon(self, client, auth_headers):
        """Test creating a link with custom initial time horizon."""
        # Create entities
        source_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {}},
            headers=auth_headers
        )
        source_uuid = source_response.get_json()["result"]["uuid"]

        target_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {}},
            headers=auth_headers
        )
        target_uuid = target_response.get_json()["result"]["uuid"]

        # Create link with 30-day horizon
        response = client.post(
            "/mg",
            json={
                "op": "link",
                "source": source_uuid,
                "source_type": "entity",
                "target": target_uuid,
                "target_type": "entity",
                "initial_horizon_days": 30,
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True

        # Verify time_horizon is ~30 days from now
        from utils.time import current_day
        expected_horizon = current_day() + 30
        assert data["result"]["time_horizon"] == expected_horizon

    def test_link_accepts_uuids_without_prefix(self, client, auth_headers):
        """Test link works with UUIDs without prefix."""
        # Create entities
        source_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {}},
            headers=auth_headers
        )
        source_uuid = source_response.get_json()["result"]["uuid"]

        target_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {}},
            headers=auth_headers
        )
        target_uuid = target_response.get_json()["result"]["uuid"]

        # Strip prefixes
        from utils import uid
        source_stripped = uid.strip_prefix(source_uuid)
        target_stripped = uid.strip_prefix(target_uuid)

        # Create link with stripped UUIDs
        response = client.post(
            "/mg",
            json={
                "op": "link",
                "source": source_stripped,
                "source_type": "entity",
                "target": target_stripped,
                "target_type": "entity",
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        # Response should have prefixes
        assert data["result"]["source"] == source_uuid
        assert data["result"]["target"] == target_uuid

    def test_link_with_metadata(self, client, auth_headers):
        """Test creating a link with metadata."""
        # Create entities
        source_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {}},
            headers=auth_headers
        )
        source_uuid = source_response.get_json()["result"]["uuid"]

        target_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {}},
            headers=auth_headers
        )
        target_uuid = target_response.get_json()["result"]["uuid"]

        # Create link with metadata
        response = client.post(
            "/mg",
            json={
                "op": "link",
                "source": source_uuid,
                "source_type": "entity",
                "target": target_uuid,
                "target_type": "entity",
                "metadata": {"strength": 0.8, "context": "testing"},
            },
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True

    def test_link_invalid_initial_horizon_fails(self, client, auth_headers):
        """Test creating a link with invalid initial_horizon_days fails."""
        # Create entities
        source_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {}},
            headers=auth_headers
        )
        source_uuid = source_response.get_json()["result"]["uuid"]

        target_response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {}},
            headers=auth_headers
        )
        target_uuid = target_response.get_json()["result"]["uuid"]

        # Try with negative horizon (should fail validation)
        response = client.post(
            "/mg",
            json={
                "op": "link",
                "source": source_uuid,
                "source_type": "entity",
                "target": target_uuid,
                "target_type": "entity",
                "initial_horizon_days": -1,
            },
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()
        assert data["ok"] is False

    def test_link_requires_source_and_target(self, client, auth_headers):
        """Test creating a link requires both source and target."""
        response = client.post(
            "/mg",
            json={
                "op": "link",
                "source_type": "entity",
                "target_type": "entity",
            },
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()
        assert data["ok"] is False


class TestSemanticAPIContextVerbs:
    """Test Semantic API context verbs (RFC-003 v5 / RFC-011).

    These run under JWT operator sessions (SG-11 sovereignty), so the
    grant gate is bypassed here; grant gating is covered in
    test_rfc011_api.py.
    """

    def _create_scope(self, client, auth_headers, name):
        response = client.post(
            "/mg",
            json={"op": "create", "type": "Artifact", "data": {"name": name}},
            headers=auth_headers
        )
        return response.get_json()["result"]["uuid"]

    def test_enter_sets_active_scope(self, client, auth_headers):
        """Enter adopts the scope; response carries active_scope."""
        scope_uuid = self._create_scope(client, auth_headers, "Project A")

        response = client.post(
            "/mg",
            json={"op": "enter", "scope": scope_uuid},
            headers=auth_headers
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True

        result = data["result"]
        assert result["scope"] == scope_uuid
        assert result["active_scope"] == scope_uuid
        assert result["previous_scope"] is None

    def test_enter_is_exclusive_switch(self, client, auth_headers):
        """INV-11a: no co-activation — second enter replaces the first,
        with previous_scope reporting the switch."""
        scope1_uuid = self._create_scope(client, auth_headers, "Project A")
        scope2_uuid = self._create_scope(client, auth_headers, "Project B")

        client.post("/mg", json={"op": "enter", "scope": scope1_uuid}, headers=auth_headers)

        response = client.post(
            "/mg",
            json={"op": "enter", "scope": scope2_uuid},
            headers=auth_headers
        )

        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["active_scope"] == scope2_uuid
        assert result["previous_scope"] == scope1_uuid

    def test_enter_reenter_is_idempotent(self, client, auth_headers):
        """RFC-011 §4.4: entering the already-active scope is a no-op."""
        scope_uuid = self._create_scope(client, auth_headers, "Project A")

        client.post("/mg", json={"op": "enter", "scope": scope_uuid}, headers=auth_headers)

        response = client.post(
            "/mg",
            json={"op": "enter", "scope": scope_uuid},
            headers=auth_headers
        )

        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["active_scope"] == scope_uuid

    def test_leave_clears_active_scope(self, client, auth_headers):
        """Leave releases the active scope (unscoped operation)."""
        scope_uuid = self._create_scope(client, auth_headers, "Project A")

        client.post("/mg", json={"op": "enter", "scope": scope_uuid}, headers=auth_headers)

        response = client.post(
            "/mg",
            json={"op": "leave", "scope": scope_uuid},
            headers=auth_headers
        )

        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["scope"] == scope_uuid
        assert result["active_scope"] is None

    def test_leave_scope_not_active_fails(self, client, auth_headers):
        """Leaving a scope that is not active fails (400)."""
        scope_uuid = self._create_scope(client, auth_headers, "Project A")

        response = client.post(
            "/mg",
            json={"op": "leave", "scope": scope_uuid},
            headers=auth_headers
        )

        assert response.status_code == 400
        data = response.get_json()
        assert data["ok"] is False
        error_msg = data["error"]["message"].lower()
        assert "no active context frame" in error_msg or "is not the active scope" in error_msg

    def test_focus_is_noop_alias(self, client, auth_headers):
        """Focus is retired: responds with current active scope, no change."""
        scope1_uuid = self._create_scope(client, auth_headers, "Project A")
        scope2_uuid = self._create_scope(client, auth_headers, "Project B")

        client.post("/mg", json={"op": "enter", "scope": scope1_uuid}, headers=auth_headers)

        response = client.post(
            "/mg",
            json={"op": "focus", "scope": scope2_uuid},
            headers=auth_headers
        )

        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["active_scope"] == scope1_uuid  # unchanged

    def test_focus_with_no_frame_reports_unscoped(self, client, auth_headers):
        """Focus without a ContextFrame reports active_scope None (no error)."""
        scope_uuid = self._create_scope(client, auth_headers, "Project A")

        response = client.post(
            "/mg",
            json={"op": "focus", "scope": scope_uuid},
            headers=auth_headers
        )

        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["active_scope"] is None

    def test_context_verbs_require_authentication(self, client):
        """Test context verbs require authentication."""
        # Try to enter a scope without auth
        response = client.post(
            "/mg",
            json={"op": "enter", "scope": "some_scope_uuid"}
        )

        assert response.status_code == 401


class TestQueryPaginationCaps:
    """Slice 7 (agent-surface lane #2): the /mg query window contract.

    Canonical keys count/start_index; aliases limit/offset accepted
    (canonical wins when both given). Cap raised 100 -> 500 (batch walks).
    Pydantic violations surface as the api's standard ValidationError
    envelope — HTTP 400, error.type "ValidationError" (this api maps
    pydantic errors to 400, not 422).
    """

    def _create(self, client, auth_headers, n, prefix="cap"):
        uuids = []
        for i in range(n):
            r = client.post(
                "/mg",
                json={"op": "create", "type": "Entity", "data": {"label": f"{prefix}-{i}"}},
                headers=auth_headers,
            )
            assert r.status_code == 200, r.get_json()
            uuids.append(r.get_json()["result"]["uuid"])
        return uuids

    def _query(self, client, auth_headers, **params):
        return client.post("/mg", json={"op": "query", **params}, headers=auth_headers)

    def test_count_500_accepted(self, client, auth_headers):
        """count=500 validates (cap raised 100 -> 500); the window is a
        LIMIT, so fewer matching rows is fine — the page carries what
        exists and the envelope echoes the canonical keys."""
        self._create(client, auth_headers, 3)
        r = self._query(client, auth_headers, type="Entity", count=500)
        assert r.status_code == 200, r.get_json()
        result = r.get_json()["result"]
        assert result["total"] == 3
        assert result["count"] == 3
        assert result["start_index"] == 0

    def test_count_501_rejected(self, client, auth_headers):
        """count=501 exceeds the raised cap -> the api's ValidationError
        envelope (HTTP 400 — this api maps pydantic errors to 400)."""
        r = self._query(client, auth_headers, count=501)
        assert r.status_code == 400
        error = r.get_json()["error"]
        assert error["type"] == "ValidationError"
        assert any("count" in str(e.get("loc")) for e in error["details"]["errors"])

    def test_limit_alias_cap_500_ok_501_rejected(self, client, auth_headers):
        """The alias carries the same raised cap: limit=500 validates,
        limit=501 is a ValidationError."""
        ok = self._query(client, auth_headers, limit=500)
        assert ok.status_code == 200, ok.get_json()

        bad = self._query(client, auth_headers, limit=501)
        assert bad.status_code == 400
        assert bad.get_json()["error"]["type"] == "ValidationError"

    def test_alias_bounds_enforced(self, client, auth_headers):
        """Alias field bounds: limit ge=1, offset ge=0 — violations reject
        instead of the old silent drop."""
        for params in ({"limit": 0}, {"limit": -3}, {"offset": -1}):
            r = self._query(client, auth_headers, **params)
            assert r.status_code == 400, params
            assert r.get_json()["error"]["type"] == "ValidationError"

    def test_limit_offset_accepted_not_dropped(self, client, auth_headers):
        """The foxhole this slice closes: limit/offset previously fell to
        pydantic's unknown-key drop, so 'limit ignored / offset no-op'
        misbehaved silently. Now the alias alone drives the window."""
        uuids = self._create(client, auth_headers, 5)
        r = self._query(client, auth_headers, type="Entity", limit=2)
        assert r.status_code == 200
        result = r.get_json()["result"]
        assert result["count"] == 2  # was: default 20 (alias dropped)

        r = self._query(client, auth_headers, type="Entity", limit=2, offset=1)
        result = r.get_json()["result"]
        assert result["count"] == 2
        assert result["start_index"] == 1
        expected = list(reversed(uuids))  # created_at DESC = newest first
        assert [row["uuid"] for row in result["results"]] == expected[1:3]

    def test_canonical_wins_when_both_given(self, client, auth_headers):
        """count beats limit and start_index beats offset when both forms
        are present — one window, no ambiguity."""
        uuids = self._create(client, auth_headers, 6)

        r = self._query(client, auth_headers, type="Entity", count=1, limit=3)
        result = r.get_json()["result"]
        assert result["count"] == 1  # count wins
        assert result["results"][0]["uuid"] == uuids[-1]  # newest first

        r = self._query(client, auth_headers, type="Entity", start_index=2, offset=0)
        result = r.get_json()["result"]
        assert result["start_index"] == 2  # start_index wins
        assert result["results"][0]["uuid"] == uuids[-3]  # 3rd newest
