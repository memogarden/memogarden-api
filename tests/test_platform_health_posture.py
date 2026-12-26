"""Offline-first Phase-1 ride-along — the /-/health posture fields
(``binds`` + ``mode``): RFC-007 §3.2 health, amendment A8 (of09 stance
delta sweep), mode vocabulary per rulings-of-record §R2 (offline is the
default stance; online is an enhancement; degraded = local impairment,
temporary operation only).

Contract under test:
- binds: api.config.get_configured_binds() mirrors gunicorn.conf.py's
  bind parsing EXACTLY (MEMOGARDEN_BINDS comma-split, whitespace
  stripped, empties dropped → MEMOGARDEN_BIND → default 127.0.0.1:5000),
  and the endpoint advertises the parsed list.
- mode: "degraded" when the data-health impairment seam is active
  (outranks connectivity); otherwise "online" / "offline" from the
  cached internet probe (TCP 1.1.1.1:443 → retry 9.9.9.9:443, 2 s per
  attempt, 60 s TTL module-level cache). The probe NEVER raises and a
  probe failure never affects the rest of the response.
- Hermeticity: the conftest autouse fixture stubs the probe's TCP
  connect seam (api/middleware/platform.create_connection — succeeds
  instantly) and resets the cache around every test, so the probe,
  cache, and mode logic stay REAL; the offline/socket-level cases here
  install their own connect fakes in-body, so no test touches the
  real network.

House rules: no mocks — real Flask test client. Monkeypatching module
functions/env follows the same posture as the settings-apps tests
(test_platform_health_apps.py); the degraded arm is exercised through
the documented _impairment_active seam because NO in-process accessor
for the real flag exists yet (finding recorded on the seam itself).
"""

import pytest

from api.config import get_configured_binds
from api.middleware import platform as platform_module


# ============================================================================
# binds — env parsing (gunicorn mirror)
# ============================================================================


def test_binds_multi_from_binds_env(monkeypatch):
    monkeypatch.setenv("MEMOGARDEN_BINDS", "127.0.0.1:5000, 0.0.0.0:8600")
    assert get_configured_binds() == ["127.0.0.1:5000", "0.0.0.0:8600"]


def test_binds_strips_whitespace_and_drops_empty_segments(monkeypatch):
    monkeypatch.setenv("MEMOGARDEN_BINDS", "  a:1 , ,  b:2 , ")
    assert get_configured_binds() == ["a:1", "b:2"]


def test_binds_set_but_empty_mirrors_gunicorn(monkeypatch):
    """Literal gunicorn mirror: MEMOGARDEN_BINDS="" parses to [] —
    exactly what gunicorn.conf.py's bind list comprehension yields
    (an unbootable server, but /-/health must not silently invent a
    bind that does not exist)."""
    monkeypatch.setenv("MEMOGARDEN_BINDS", "")
    assert get_configured_binds() == []


def test_binds_single_fallback_to_bind_env(monkeypatch):
    monkeypatch.delenv("MEMOGARDEN_BINDS", raising=False)
    monkeypatch.setenv("MEMOGARDEN_BIND", "0.0.0.0:8600")
    assert get_configured_binds() == ["0.0.0.0:8600"]


def test_binds_default_when_neither_env_set(monkeypatch):
    monkeypatch.delenv("MEMOGARDEN_BINDS", raising=False)
    monkeypatch.delenv("MEMOGARDEN_BIND", raising=False)
    assert get_configured_binds() == ["127.0.0.1:5000"]


def test_health_advertises_configured_binds(flask_app, monkeypatch):
    """The endpoint echoes the live env parsing (same env the gunicorn
    worker inherits → same binds gunicorn actually bound)."""
    monkeypatch.setenv("MEMOGARDEN_BINDS", "127.0.0.1:7400,192.168.1.10:8600")
    flask_app.config["PLATFORM_SURFACE"] = True
    body = flask_app.test_client().get("/-/health").get_json()
    assert body["binds"] == ["127.0.0.1:7400", "192.168.1.10:8600"]
    assert isinstance(body["binds"], list)


# ============================================================================
# mode — online / offline / degraded (R2 vocabulary)
# ============================================================================


def test_health_mode_online(flask_app):
    """Probe succeeds (conftest autouse stub) → "online"."""
    flask_app.config["PLATFORM_SURFACE"] = True
    body = flask_app.test_client().get("/-/health").get_json()
    assert body["mode"] == "online"


def test_health_mode_offline(flask_app, monkeypatch):
    """Probe fails → "offline" (the default stance, still fully served).
    Stubbed at the connect seam so probe + cache + handler all run real."""
    def refused(address, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(platform_module, "create_connection", refused)
    platform_module.reset_probe_cache()
    flask_app.config["PLATFORM_SURFACE"] = True
    body = flask_app.test_client().get("/-/health").get_json()
    assert body["mode"] == "offline"


def test_health_mode_degraded_outranks_online(flask_app, monkeypatch):
    """Data-health impairment active → "degraded" even with internet up
    (R2: degraded is the local-impairment axis; it outranks the
    connectivity axis). Exercised via the _impairment_active seam —
    the real flag has no in-process accessor yet (finding on the seam)."""
    monkeypatch.setattr(platform_module, "_impairment_active", lambda: True)
    flask_app.config["PLATFORM_SURFACE"] = True
    body = flask_app.test_client().get("/-/health").get_json()
    assert body["mode"] == "degraded"


def test_health_mode_degraded_outranks_offline(flask_app, monkeypatch):
    monkeypatch.setattr(platform_module, "_impairment_active", lambda: True)
    monkeypatch.setattr(platform_module, "internet_online", lambda: False)
    platform_module.reset_probe_cache()
    flask_app.config["PLATFORM_SURFACE"] = True
    body = flask_app.test_client().get("/-/health").get_json()
    assert body["mode"] == "degraded"


def test_probe_failure_never_breaks_health(flask_app, monkeypatch):
    """A probe that EXPLODES must not affect the rest of the response:
    still 200, still the full advertisement, mode falls to "offline"
    (the default stance) — never a 500."""
    def exploding_probe():
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(platform_module, "internet_online", exploding_probe)
    platform_module.reset_probe_cache()
    flask_app.config["PLATFORM_SURFACE"] = True
    resp = flask_app.test_client().get("/-/health")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["mode"] == "offline"
    for key in ("status", "instance_id", "identity_mode", "api_version",
                "instance_name", "binds", "mode"):
        assert key in body


# ============================================================================
# probe cache — 60 s TTL, module-level
# ============================================================================


def test_probe_cached_within_ttl(monkeypatch):
    """Two resolver calls within the TTL hit the probe exactly once;
    past the TTL it re-probes."""
    calls = []

    def counting_probe():
        calls.append(1)
        return True

    monkeypatch.setattr(platform_module, "internet_online", counting_probe)
    platform_module.reset_probe_cache()
    assert platform_module._cached_online() is True
    assert platform_module._cached_online() is True
    assert len(calls) == 1
    # age the cache past the TTL
    platform_module._PROBE_CACHE["ts"] -= platform_module._PROBE_CACHE_TTL_S + 1
    assert platform_module._cached_online() is True
    assert len(calls) == 2


def test_probe_cached_across_health_requests(flask_app, monkeypatch):
    """Two GET /-/health calls within the TTL → one probe (per-process
    global cache; single gthread worker, gunicorn.conf.py workers=1)."""
    calls = []

    def counting_probe():
        calls.append(1)
        return False

    monkeypatch.setattr(platform_module, "internet_online", counting_probe)
    platform_module.reset_probe_cache()
    flask_app.config["PLATFORM_SURFACE"] = True
    client = flask_app.test_client()
    assert client.get("/-/health").get_json()["mode"] == "offline"
    assert client.get("/-/health").get_json()["mode"] == "offline"
    assert len(calls) == 1


# ============================================================================
# probe mechanics — socket-level, hermetic (stubbed create_connection)
# ============================================================================


class _FakeConn:
    def close(self):
        pass


def test_internet_online_first_target_reachable(monkeypatch):
    attempted = []

    def fake_create_connection(address, timeout=None):
        attempted.append((address, timeout))
        return _FakeConn()

    monkeypatch.setattr(platform_module, "create_connection",
                        fake_create_connection)
    assert platform_module.internet_online() is True
    assert attempted == [(("1.1.1.1", 443), platform_module._PROBE_TIMEOUT_S)]


def test_internet_online_falls_back_to_second_target(monkeypatch):
    attempted = []

    def fake_create_connection(address, timeout=None):
        attempted.append(address)
        if address == ("1.1.1.1", 443):
            raise OSError("unreachable")
        return _FakeConn()

    monkeypatch.setattr(platform_module, "create_connection",
                        fake_create_connection)
    assert platform_module.internet_online() is True
    assert attempted == [("1.1.1.1", 443), ("9.9.9.9", 443)]


def test_internet_online_false_when_all_targets_fail(monkeypatch):
    attempted = []

    def fake_create_connection(address, timeout=None):
        attempted.append(address)
        raise OSError("no route to host")

    monkeypatch.setattr(platform_module, "create_connection",
                        fake_create_connection)
    assert platform_module.internet_online() is False
    assert attempted == [("1.1.1.1", 443), ("9.9.9.9", 443)]
