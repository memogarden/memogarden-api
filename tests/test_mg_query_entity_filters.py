"""/mg query — entity data-field filters (#27).

Covers the accepted contract: the documented {"_type": T} filter resolves
as the type filter (previously silently ignored — api.md's own example
returned everything); every other filter key is a data-field equality
match with find_by_data's path rule; all filters are WHERE-level, so
filtering happens BEFORE pagination.
"""

import uuid

import pytest


def _mg(client, auth_headers, body):
    response = client.post("/mg", json=body, headers=auth_headers)
    return response


def _create(client, auth_headers, etype, data):
    response = _mg(
        client,
        auth_headers,
        {"op": "create", "type": etype, "data": data},
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()["result"]


def _query(client, auth_headers, **params):
    response = _mg(client, auth_headers, {"op": "query", **params})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["result"]


class TestEntityTypeFilter:
    def test_documented_type_filter_resolves(self, client, auth_headers):
        """api.md's own example — {"filters": {"_type": "Transaction"}} —
        previously ignored the filter and returned everything."""
        _create(client, auth_headers, "Transaction", {"amount": 1})
        _create(client, auth_headers, "Transaction", {"amount": 2})
        _create(client, auth_headers, "Recurrence", {"label": "rent"})

        result = _query(client, auth_headers, filters={"_type": "Transaction"})
        assert result["total"] == 2
        assert all(r["type"] == "Transaction" for r in result["results"])

    def test_type_and_filters_type_agree(self, client, auth_headers):
        _create(client, auth_headers, "Transaction", {"amount": 1})
        result = _query(
            client, auth_headers, type="Transaction", filters={"_type": "Transaction"}
        )
        assert result["total"] == 1

    def test_conflicting_type_filters_rejected(self, client, auth_headers):
        _create(client, auth_headers, "Transaction", {"amount": 1})
        response = _mg(
            client,
            auth_headers,
            {"op": "query", "type": "Transaction", "filters": {"_type": "Scope"}},
        )
        assert response.status_code == 400


class TestDataFieldFilters:
    def test_equality_filters(self, client, auth_headers):
        _create(
            client, auth_headers, "Transaction",
            {"source": "tada", "source_id": "t1", "title": "one"},
        )
        _create(
            client, auth_headers, "Transaction",
            {"source": "tada", "source_id": "t2", "title": "two"},
        )
        _create(
            client, auth_headers, "Transaction",
            {"source": "ticktick", "source_id": "k1", "title": "imported"},
        )

        result = _query(
            client, auth_headers,
            filters={"_type": "Transaction", "source": "tada"},
        )
        assert result["total"] == 2
        assert {r["data"]["source_id"] for r in result["results"]} == {"t1", "t2"}

    def test_nested_dotted_path(self, client, auth_headers):
        _create(
            client, auth_headers, "Recurrence",
            {"label": "rent", "meta": {"zone": "Asia/Singapore"}},
        )
        _create(
            client, auth_headers, "Recurrence",
            {"label": "gym", "meta": {"zone": "UTC"}},
        )

        result = _query(
            client, auth_headers,
            filters={"_type": "Recurrence", "meta.zone": "Asia/Singapore"},
        )
        assert result["total"] == 1
        assert result["results"][0]["data"]["label"] == "rent"

    def test_superseded_entities_excluded(self, client, auth_headers):
        created = _create(
            client, auth_headers, "Transaction", {"source": "tada", "source_id": "t1"}
        )
        _create(
            client, auth_headers, "Transaction", {"source": "tada", "source_id": "t2"}
        )
        response = _mg(
            client, auth_headers, {"op": "forget", "target": created["uuid"]}
        )
        assert response.status_code == 200

        result = _query(client, auth_headers, filters={"_type": "Transaction"})
        assert result["total"] == 1
        assert result["results"][0]["data"]["source_id"] == "t2"

    def test_filter_before_pagination(self, client, auth_headers):
        """30 tada Tasks, 3 others; a filtered query with count=5 must
        return the 3 — filtering at WHERE level, not page-then-filter."""
        for i in range(30):
            _create(
                client, auth_headers, "Transaction",
                {"source": "tada", "source_id": f"t{i}"},
            )
        for i in range(3):
            _create(
                client, auth_headers, "Transaction",
                {"source": "ticktick", "source_id": f"k{i}"},
            )

        result = _query(
            client, auth_headers,
            filters={"_type": "Transaction", "source": "ticktick"},
            count=5,
        )
        assert result["total"] == 3
        assert result["count"] == 3
        assert {r["data"]["source_id"] for r in result["results"]} == {"k0", "k1", "k2"}


class TestFilterValidation:
    def test_invalid_field_path_rejected(self, client, auth_headers):
        response = _mg(
            client, auth_headers,
            {"op": "query", "filters": {"bad field!": "x"}},
        )
        assert response.status_code == 400

    def test_nonscalar_filter_value_rejected(self, client, auth_headers):
        response = _mg(
            client, auth_headers,
            {"op": "query", "filters": {"tags": ["buy", "errand"]}},
        )
        assert response.status_code == 400


class TestEntityPaginationAliases:
    """Slice 7 (agent-surface lane #2): limit/offset aliases on the entity
    lane — window semantics identical to count/start_index, canonical wins
    when both forms are given."""

    def test_limit_equals_count_window(self, client, auth_headers):
        _create(client, auth_headers, "Transaction", {"amount": 1})
        _create(client, auth_headers, "Transaction", {"amount": 2})
        _create(client, auth_headers, "Transaction", {"amount": 3})

        result = _query(client, auth_headers, type="Transaction", limit=2)
        assert result["total"] == 3
        assert result["count"] == 2  # alias promoted to count
        assert result["start_index"] == 0

    def test_offset_equals_start_index_window(self, client, auth_headers):
        created = [
            _create(client, auth_headers, "Transaction", {"amount": i})["uuid"]
            for i in range(4)
        ]
        # Query order is created_at DESC = newest first
        expected = list(reversed(created))
        full = _query(client, auth_headers, type="Transaction")
        assert [r["uuid"] for r in full["results"]] == expected

        result = _query(client, auth_headers, type="Transaction", offset=1, count=2)
        assert result["start_index"] == 1
        assert [r["uuid"] for r in result["results"]] == expected[1:3]

    def test_canonical_wins_when_both_given(self, client, auth_headers):
        created = [
            _create(client, auth_headers, "Transaction", {"amount": i})["uuid"]
            for i in range(5)
        ]
        expected = list(reversed(created))  # created_at DESC
        result = _query(
            client, auth_headers,
            type="Transaction", start_index=1, count=2, limit=4, offset=0,
        )
        assert result["start_index"] == 1  # start_index beats offset
        assert result["count"] == 2  # count beats limit
        assert [r["uuid"] for r in result["results"]] == expected[1:3]

    def test_alias_only_window_is_exact(self, client, auth_headers):
        """limit=1 offset=i walked across the set reassembles the full
        order — the alias window is exact, not approximate."""
        created = [
            _create(client, auth_headers, "Transaction", {"amount": i})["uuid"]
            for i in range(4)
        ]
        expected = list(reversed(created))  # created_at DESC
        walked = []
        for i in range(4):
            result = _query(client, auth_headers, type="Transaction", limit=1, offset=i)
            assert result["count"] == 1
            walked.append(result["results"][0]["uuid"])
        assert walked == expected


class TestEntityTieStability:
    """Slice 7: ORDER BY created_at DESC + uuid DESC is a total order.

    All rows below share one created_at (the clock is pinned), so ordering
    is decided by the uuid tiebreaker alone; every page size walks the same
    deterministic gap-free sequence. Without the tiebreak, equal-created_at
    rows had unspecified relative order and paged walks could repeat or
    skip rows.
    """

    N = 6

    @pytest.fixture(autouse=True)
    def pinned_clock_tied_entities(self, monkeypatch, client, auth_headers):
        """Pin isodatetime.now so every entity created in this test shares
        one created_at (the real timestamp string, frozen)."""
        import utils.isodatetime as isodatetime

        self.fixed_now = isodatetime.now()
        monkeypatch.setattr(isodatetime, "now", lambda: self.fixed_now)
        self.uuids = [
            _create(client, auth_headers, "Entity", {"seq": i})["uuid"]
            for i in range(self.N)
        ]

    def _walk(self, client, auth_headers, count):
        """Walk with the documented recipe: advance start_index by the
        requested count until a page comes back empty."""
        seen, start = [], 0
        while True:
            result = _query(
                client, auth_headers, type="Entity", start_index=start, count=count
            )
            seen.extend(r["uuid"] for r in result["results"])
            if not result["results"]:
                break
            start += count
            if start > result["total"]:
                break
        return seen

    def test_walk_is_gap_free_and_deterministic(self, client, auth_headers):
        full = _query(client, auth_headers, type="Entity")
        assert full["total"] == self.N

        reference = self._walk(client, auth_headers, 1)
        assert sorted(reference) == sorted(self.uuids)  # gap-free, no dupes
        assert len(reference) == self.N

        # Every page size yields the identical sequence
        for count in range(1, self.N + 1):
            assert self._walk(client, auth_headers, count) == reference

        # Identical across two walks (determinism, not luck)
        assert self._walk(client, auth_headers, 2) == reference
