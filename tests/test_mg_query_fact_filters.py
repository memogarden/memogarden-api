"""/mg query — fact data-field filters (#111).

Fact-side mirror of test_mg_query_entity_filters.py: both the top-level
`type` and the documented {"_type": T} filter resolve as the item._type
filter (#111 — filters._type previously fell through to data-field
equality on fact `data`, which carries no _type, and matched nothing);
every other filter key is a data-field equality match; all filters are
WHERE-level, so filtering happens BEFORE pagination. Also documents the
scope-frame read-visibility split of issue #111 Finding B (behavior of
record — agent-bound keys see frame-filtered facts, sovereign JWTs see
all; no visibility semantics asserted beyond RFC-011 as shipped).
"""

import pytest


def _mg(client, auth_headers, body):
    response = client.post("/mg", json=body, headers=auth_headers)
    return response


def _add(client, auth_headers, ftype, data, metadata=None):
    body = {"op": "add", "type": ftype, "data": data}
    if metadata is not None:
        body["metadata"] = metadata
    response = _mg(client, auth_headers, body)
    assert response.status_code == 200, response.get_json()
    return response.get_json()["result"]


def _query(client, auth_headers, **params):
    response = _mg(client, auth_headers, {"op": "query", "target_type": "fact", **params})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["result"]


class TestFactTypeFilter:
    def test_type_filters_by_fact_type(self, client, auth_headers):
        _add(client, auth_headers, "Note", {"description": "one"})
        _add(client, auth_headers, "Message", {"content": "hi"})
        _add(client, auth_headers, "Note", {"description": "two"})

        result = _query(client, auth_headers, type="Note")
        assert result["total"] == 2
        assert all(r["type"] == "Note" for r in result["results"])

    def test_filters_type_resolves_as_type_filter(self, client, auth_headers):
        """#111: {"filters": {"_type": T}} must resolve as the type filter,
        identically to the top-level `type` shape.

        The Note carries a literal data."_type" — under the old fallthrough
        it was exactly what the data-field equality branch matched."""
        note = _add(client, auth_headers, "Note", {"_type": "SystemEvent"})
        _add(client, auth_headers, "SystemEvent", {"description": "emitted"})

        result = _query(client, auth_headers, filters={"_type": "SystemEvent"})
        assert result["total"] == 1
        assert result["results"][0]["type"] == "SystemEvent"
        assert result["results"][0]["uuid"] != note["uuid"]

    def test_type_and_filters_type_agree(self, client, auth_headers):
        _add(client, auth_headers, "Note", {"description": "one"})
        result = _query(
            client, auth_headers, type="Note", filters={"_type": "Note"}
        )
        assert result["total"] == 1

    def test_conflicting_type_filters_rejected(self, client, auth_headers):
        """Parity with the entity branch: disagreeing type/filters._type -> 400."""
        _add(client, auth_headers, "Note", {"description": "one"})
        response = _mg(
            client,
            auth_headers,
            {
                "op": "query",
                "target_type": "fact",
                "type": "Note",
                "filters": {"_type": "Message"},
            },
        )
        assert response.status_code == 400


class TestFactDataFieldFilters:
    def test_equality_filters_on_data(self, client, auth_headers):
        """Data-field equality keeps working alongside the resolved type
        filter (RFC-010: plain and dotted data fields, `metadata.` prefix
        unchanged — see test_semantic_api's metadata-filter tests)."""
        _add(client, auth_headers, "Message", {"sender": "core_a", "sender_type": "agent"})
        _add(client, auth_headers, "Message", {"sender": "core_b", "sender_type": "agent"})
        _add(client, auth_headers, "Message", {"sender": "core_a", "sender_type": "operator"})

        result = _query(
            client, auth_headers,
            type="Message",
            filters={"sender": "core_a", "sender_type": "agent"},
        )
        assert result["total"] == 1
        assert result["results"][0]["data"]["sender"] == "core_a"

    def test_nested_dotted_path(self, client, auth_headers):
        _add(client, auth_headers, "Event", {"params": {"resource": "inbox"}})
        _add(client, auth_headers, "Event", {"params": {"resource": "calendar"}})

        result = _query(
            client, auth_headers,
            filters={"_type": "Event", "params.resource": "calendar"},
        )
        assert result["total"] == 1
        assert result["results"][0]["data"]["params"]["resource"] == "calendar"

    def test_filter_before_pagination(self, client, auth_headers):
        """6 Notes and 2 Messages; a filters._type query with count=3 must
        return only the filtered page — WHERE-level, not page-then-filter."""
        for i in range(6):
            _add(client, auth_headers, "Note", {"description": f"note {i}"})
        for i in range(2):
            _add(client, auth_headers, "Message", {"content": f"msg {i}"})

        result = _query(
            client, auth_headers,
            filters={"_type": "Message"},
            count=3,
        )
        assert result["total"] == 2
        assert result["count"] == 2
        assert all(r["type"] == "Message" for r in result["results"])


class TestFactScopeFrameVisibility:
    """#111 Finding B, behavior of record: fact query visibility is scope-
    frame gated (RFC-011 §4.9, SG-10/SG-11). An agent-bound key outside
    the frame does not see the scoped fact; a sovereign JWT sees all —
    the exact split the on_event evaluator-lane design must resolve
    deliberately. Sibling coverage:
    test_rfc011_api.TestEnforcement.test_scoped_item_hidden_from_outside_principal
    (agent-bound exclusion; inside-frame visibility; unscoped global).
    No visibility semantics are changed or asserted beyond RFC-011."""


    @pytest.fixture
    def scope_uuid(self, client, auth_headers):
        response = client.post(
            "/mg",
            json={"op": "create", "type": "Scope", "data": {"label": "FactFilterFrame"}},
            headers=auth_headers,
        )
        assert response.status_code == 200
        return response.get_json()["result"]["uuid"]

    @pytest.fixture
    def agent_key(self, client, auth_headers):
        agent_response = client.post(
            "/agents", json={"label": "fact-filter-agent"}, headers=auth_headers
        )
        assert agent_response.status_code == 201
        agent_id = agent_response.get_json()["agent_id"]

        key_response = client.post(
            "/api-keys/",
            json={"name": "fact-filter-key", "agent_id": agent_id},
            headers=auth_headers,
        )
        key = key_response.get_json()
        return {"X-API-Key": key["key"], "Content-Type": "application/json"}

    def test_agent_bound_key_frame_filtered_sovereign_sees_all(
        self, client, auth_headers, agent_key, scope_uuid
    ):
        assert client.post(
            "/mg", json={"op": "enter", "scope": scope_uuid}, headers=auth_headers
        ).status_code == 200
        add = _add(client, auth_headers, "Note", {"description": "scoped secret"})
        # Operator leaves the frame: the sovereign assertion below shows
        # visibility does not depend on being inside it (SG-11).
        assert client.post(
            "/mg", json={"op": "leave", "scope": scope_uuid}, headers=auth_headers
        ).status_code == 200

        # Sovereign JWT: sees the scoped fact regardless of frame.
        sovereign = _query(client, auth_headers, filters={"_type": "Note"})
        assert any(r["uuid"] == add["uuid"] for r in sovereign["results"])

        # Agent-bound key outside the frame: the same query excludes it.
        agent_query = client.post(
            "/mg",
            json={"op": "query", "target_type": "fact", "filters": {"_type": "Note"}},
            headers=agent_key,
        )
        assert agent_query.status_code == 200, agent_query.get_json()
        agent_result = agent_query.get_json()["result"]
        assert all(r["uuid"] != add["uuid"] for r in agent_result["results"])


class TestFactQueryPlannerIndexes:
    """P5 (2026-12-16): the fact query inlines the VALIDATED filter path as
    a SQL literal so the metadata expression indexes can engage.

    SQLite matches an expression index only when the query's expression is
    byte-identical to the index DDL's literal — a bound path parameter can
    never match, so the pre-P5 param-path form degenerated to a scan over
    every item row (the tada companion walk cost 2-2.9 s/page on prod).
    The indexes live in schemas/sql/soil.sql; the fixture creates the same
    DDL locally because the suite resolves soil.sql through the main
    system checkout, whose submodule pin may predate this slice (spec §5).

    Planner-semantic, not perf: correctness is pinned separately as
    index-independence — the indexes are accepted optimizations and
    consumers stay correct without them (docs/database-indexes.md).
    """

    # Byte-exact with schemas/sql/soil.sql — the api's inlined literal
    # (api/handlers/soil.py `path_literal`) must match these bytes for the
    # index to engage.
    INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_item_metadata_source
        ON item(json_extract(metadata, '$."source"'))
        WHERE superseded_by IS NULL;
    CREATE INDEX IF NOT EXISTS idx_item_metadata_day
        ON item(json_extract(metadata, '$."day"'))
        WHERE superseded_by IS NULL;
    """

    def _create_indexes(self):
        from system.soil import get_soil

        with get_soil() as soil:
            soil._get_connection().executescript(self.INDEX_DDL)

    def _drop_indexes(self):
        from system.soil import get_soil

        with get_soil() as soil:
            soil._get_connection().executescript(
                "DROP INDEX IF EXISTS idx_item_metadata_source;"
                "DROP INDEX IF EXISTS idx_item_metadata_day;"
            )

    def _fixture_index_names(self):
        from system.soil import get_soil

        with get_soil() as soil:
            rows = soil._get_connection().execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'item'"
            ).fetchall()
        return {row["name"] for row in rows}

    def _explain(self, sql):
        from system.soil import get_soil

        with get_soil() as soil:
            rows = soil._get_connection().execute(
                "EXPLAIN QUERY PLAN " + sql, ["x"] * sql.count("?")
            ).fetchall()
        return "\n".join(row["detail"] for row in rows)

    def _query_capturing_sql(self, monkeypatch, client, auth_headers, **params):
        """Run the query verb and capture the SQL the handler actually
        executes (trace callback on every Soil connection the request
        opens — get_soil() hands out a fresh connection per context)."""
        from system.soil.database import Soil

        statements: list[str] = []
        original_get_connection = Soil._get_connection

        def _traced(soil):
            conn = original_get_connection(soil)
            conn.set_trace_callback(statements.append)
            return conn

        monkeypatch.setattr(Soil, "_get_connection", _traced)
        result = _query(client, auth_headers, **params)
        return result, statements

    def _fact_selects(self, statements):
        # The trace expands bound values and preserves the handler's
        # multiline SQL, so match on the stable prefix, not the WHERE line.
        selects = [s for s in statements if "SELECT * FROM item" in s]
        assert selects, f"no fact SELECT captured in: {statements}"
        return selects

    def test_source_literal_engages_expression_index(
        self, client, auth_headers, monkeypatch
    ):
        """The load-bearing P5 regression: the tada companion walk's query
        (filters={'metadata.source': 'tada'}) must compile to a plan that
        SEARCHes idx_item_metadata_source — impossible while the path was
        a bound parameter, and it regresses to a full scan if the inlined
        literal ever drifts from the soil.sql DDL bytes."""
        tada = _add(client, auth_headers, "Event", {"summary": "tada one"},
                    {"source": "tada", "day": "2026-12-15"})
        _add(client, auth_headers, "Event", {"summary": "gmail one"},
             {"source": "gmail"})
        self._create_indexes()

        result, statements = self._query_capturing_sql(
            monkeypatch, client, auth_headers,
            filters={"metadata.source": "tada"},
        )
        assert result["total"] == 1
        assert result["results"][0]["uuid"] == tada["uuid"]

        # The handler's own SQL carries the byte-exact literal.
        for select in self._fact_selects(statements):
            assert "json_extract(metadata, '$.\"source\"')" in select

        # ... and the plan SEARCHes the partial expression index.
        plan = self._explain(self._fact_selects(statements)[0])
        assert "idx_item_metadata_source" in plan

        # The documented negative: the same query shape with the path as a
        # bound parameter can never SEARCH the expression index
        # (byte-exactness) — the pre-P5 plan that cost 2-2.9 s/page.
        param_sql = (
            "SELECT * FROM item WHERE json_extract(metadata, ?) = ? "
            "AND superseded_by IS NULL ORDER BY realized_at DESC LIMIT ? OFFSET ?"
        )
        param_plan = self._explain(param_sql)
        assert "SEARCH item USING INDEX idx_item_metadata_source" not in param_plan

    def test_day_literal_engages_expression_index(
        self, client, auth_headers, monkeypatch
    ):
        """The P4-stopgap day narrow (filters={'metadata.day': D} — the
        equality shape the /mg query verb carries; the verb has no range
        operators) must SEARCH idx_item_metadata_day: same inlining rule,
        second index."""
        hit = _add(client, auth_headers, "Event", {"summary": "that day"},
                   {"source": "tada", "day": "2026-12-15"})
        _add(client, auth_headers, "Event", {"summary": "other day"},
             {"source": "tada", "day": "2026-12-14"})
        self._create_indexes()

        result, statements = self._query_capturing_sql(
            monkeypatch, client, auth_headers,
            filters={"metadata.day": "2026-12-15"},
        )
        assert result["total"] == 1
        assert result["results"][0]["uuid"] == hit["uuid"]

        for select in self._fact_selects(statements):
            assert "json_extract(metadata, '$.\"day\"')" in select
        plan = self._explain(self._fact_selects(statements)[0])
        assert "idx_item_metadata_day" in plan

    def test_results_identical_without_indexes(self, client, auth_headers):
        """Correctness never depends on the index: with both indexes
        dropped, the same queries return the same facts. DROP first — the
        suite resolves soil.sql through the main system checkout, so the
        fixture schema will carry these indexes once the submodule pin
        lands (spec §5)."""
        first = _add(client, auth_headers, "Event", {"summary": "tada a"},
                     {"source": "tada"})
        second = _add(client, auth_headers, "Event", {"summary": "tada b"},
                      {"source": "tada", "day": "2026-12-15"})
        _add(client, auth_headers, "Event", {"summary": "gmail c"},
             {"source": "gmail"})

        self._drop_indexes()
        names = self._fixture_index_names()
        assert "idx_item_metadata_source" not in names
        assert "idx_item_metadata_day" not in names

        source_result = _query(
            client, auth_headers, filters={"metadata.source": "tada"}
        )
        assert source_result["total"] == 2
        assert {r["uuid"] for r in source_result["results"]} == {
            first["uuid"], second["uuid"],
        }

        day_result = _query(
            client, auth_headers, filters={"metadata.day": "2026-12-15"}
        )
        assert day_result["total"] == 1
        assert day_result["results"][0]["uuid"] == second["uuid"]


class TestFactPaginationAliases:
    """Slice 7 (agent-surface lane #2): limit/offset aliases on the fact
    lane — one QueryRequest serves both lanes, so the alias resolution
    (canonical wins when both given) applies here identically."""

    def test_limit_equals_count_window(self, client, auth_headers):
        for i in range(3):
            _add(client, auth_headers, "Note", {"description": f"f{i}"})

        result = _query(client, auth_headers, type="Note", limit=2)
        assert result["total"] == 3
        assert result["count"] == 2  # alias promoted to count
        assert result["start_index"] == 0

    def test_offset_equals_start_index_window(self, client, auth_headers):
        added = [
            _add(client, auth_headers, "Note", {"description": f"f{i}"})["uuid"]
            for i in range(4)
        ]
        expected = list(reversed(added))  # realized_at DESC = newest first
        full = _query(client, auth_headers, type="Note")
        assert [r["uuid"] for r in full["results"]] == expected

        result = _query(client, auth_headers, type="Note", offset=1, count=2)
        assert result["start_index"] == 1
        assert [r["uuid"] for r in result["results"]] == expected[1:3]

    def test_canonical_wins_when_both_given(self, client, auth_headers):
        added = [
            _add(client, auth_headers, "Note", {"description": f"f{i}"})["uuid"]
            for i in range(5)
        ]
        expected = list(reversed(added))  # realized_at DESC
        result = _query(
            client, auth_headers,
            type="Note", start_index=1, count=2, limit=4, offset=0,
        )
        assert result["start_index"] == 1  # start_index beats offset
        assert result["count"] == 2  # count beats limit
        assert [r["uuid"] for r in result["results"]] == expected[1:3]


class TestFactTieStability:
    """Slice 7: ORDER BY realized_at DESC + uuid DESC is a total order on
    the item table. All facts below share one realized_at (clock pinned),
    so the uuid tiebreaker alone decides order; every page size walks the
    same deterministic gap-free sequence, identical across two walks."""

    N = 6

    @pytest.fixture(autouse=True)
    def pinned_clock_tied_facts(self, monkeypatch, client, auth_headers):
        """Pin isodatetime.now so every fact added in this test shares one
        realized_at (the real timestamp string, frozen)."""
        import utils.isodatetime as isodatetime

        self.fixed_now = isodatetime.now()
        monkeypatch.setattr(isodatetime, "now", lambda: self.fixed_now)
        self.uuids = [
            _add(client, auth_headers, "Note", {"seq": i})["uuid"]
            for i in range(self.N)
        ]

    def _walk(self, client, auth_headers, count):
        """Walk with the documented recipe: advance start_index by the
        requested count until a page comes back empty."""
        seen, start = [], 0
        while True:
            result = _query(
                client, auth_headers, type="Note", start_index=start, count=count
            )
            seen.extend(r["uuid"] for r in result["results"])
            if not result["results"]:
                break
            start += count
            if start > result["total"]:
                break
        return seen

    def test_walk_is_gap_free_and_deterministic(self, client, auth_headers):
        full = _query(client, auth_headers, type="Note")
        assert full["total"] == self.N

        reference = self._walk(client, auth_headers, 1)
        assert sorted(reference) == sorted(self.uuids)  # gap-free, no dupes
        assert len(reference) == self.N

        # Every page size yields the identical sequence
        for count in range(1, self.N + 1):
            assert self._walk(client, auth_headers, count) == reference

        # Identical across two walks (determinism, not luck)
        assert self._walk(client, auth_headers, 2) == reference
