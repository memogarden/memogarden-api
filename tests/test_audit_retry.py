"""system#15 part 2 — audit writes retry on SQLITE_BUSY.

A lost audit write 500s a user request whose actual operation was fine
(observed live on flip day: two /mg probes 500ed because the @with_audit
denial-audit write lost the WAL write-lock race during the catch-up
burst). The helper: 3 attempts, linear backoff, re-raises on non-locked
errors; on final exhaustion it raises ServiceUnavailable (api#109) so
the API surfaces transient contention as 503 + Retry-After instead of a
deterministic 500.
"""

import sqlite3

import pytest

from api.handlers.decorators import _write_audit_with_retry
from system.exceptions import ServiceUnavailable


class TestAuditRetry:
    def test_retries_through_a_locked_attempt(self):
        calls = {"n": 0}

        def write(soil):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")

        _write_audit_with_retry(write)
        assert calls["n"] == 2  # first attempt lost the race, second landed

    def test_retries_are_bounded_then_re_raise(self, monkeypatch):
        monkeypatch.setattr("api.handlers.decorators.time.sleep", lambda s: None)
        calls = {"n": 0}
        locked = sqlite3.OperationalError("database is locked")

        def write(soil):
            calls["n"] += 1
            raise locked

        with pytest.raises(ServiceUnavailable) as exc:
            _write_audit_with_retry(write, phase="action")
        assert calls["n"] == 3
        # `raise ServiceUnavailable(msg) from last`: the OperationalError
        # that exhausted the retries is chained as __cause__
        assert exc.value.__cause__ is locked
        assert "NOT executed" in exc.value.message  # action-phase honesty

    def test_action_result_phase_reports_committed(self, monkeypatch):
        monkeypatch.setattr("api.handlers.decorators.time.sleep", lambda s: None)
        calls = {"n": 0}

        def write(soil):
            calls["n"] += 1
            raise sqlite3.OperationalError("database is locked")

        with pytest.raises(ServiceUnavailable, match="committed"):
            _write_audit_with_retry(write, phase="action_result")
        assert calls["n"] == 3

    def test_bare_call_gets_generic_message(self, monkeypatch):
        # No phase passed — backward-compatible with the pre-api#109
        # call sites (write_verb_audit, error-path audit), generic msg.
        monkeypatch.setattr("api.handlers.decorators.time.sleep", lambda s: None)
        calls = {"n": 0}

        def write(soil):
            calls["n"] += 1
            raise sqlite3.OperationalError("database is locked")

        with pytest.raises(ServiceUnavailable, match="retry the request"):
            _write_audit_with_retry(write)
        assert calls["n"] == 3

    def test_non_locked_errors_raise_immediately(self):
        calls = {"n": 0}

        def write(soil):
            calls["n"] += 1
            raise sqlite3.OperationalError("no such table: item")

        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            _write_audit_with_retry(write)
        assert calls["n"] == 1  # not a contention error — no retry


class TestServiceUnavailableErrorhandler:
    def test_maps_to_503_with_retry_after(self, flask_app):
        """api#109: the registered errorhandler maps ServiceUnavailable
        to 503 with Retry-After and the standard error envelope."""
        client = flask_app.test_client()

        @flask_app.route("/_audit_busy_boom")
        def _boom():
            raise ServiceUnavailable(
                "soil audit write contended; retry the request")

        resp = client.get("/_audit_busy_boom")
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "2"
        assert resp.get_json()["error"]["type"] == "ServiceUnavailable"
