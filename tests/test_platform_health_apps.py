"""Slice 5.1c C4 — the [apps.<slug>] write_lane flip flag: config parsing
and its GET /-/health advertisement (client-platform spec §7.2 Core-era
flip + §8.2; rulings 2026-12-14).

Contract under test:
- Config: ``[apps.<slug>] write_lane = true`` parses into
  ``settings.apps``; absent section / absent key / non-bool → False; an
  invalid slug or non-table fails fast at settings load.
- Health: the payload gains ``apps: {<slug>: {"write_lane": true}}`` ONLY
  when at least one app is flipped; un-flipped (or write_lane False)
  apps are omitted, and the whole ``apps`` key is omitted when none is —
  the pre-C4 advertisement shape is byte-identical in that case
  (additive, never breaking existing consumers).
- Both lanes carry the same payload (the route is registered app-wide).

House rules: no mocks — real Flask test client. Config parsing is
exercised against real TOML through APISettings with an isolated config
file; the health route reads the settings singleton, which the tests
monkeypatch per case (the singleton's TOML load is shared process state).
"""

import textwrap

import pytest

from api.config import APISettings, settings


# ============================================================================
# Config parsing ([apps.<slug>] write_lane)
# ============================================================================


def _settings_with_toml(tmp_path, toml_body):
    """APISettings against an isolated config.toml + in-memory database."""
    config_file = tmp_path / "config.toml"
    config_file.write_text(textwrap.dedent(toml_body), encoding="utf-8")
    return APISettings(database_path=":memory:", config_path=config_file, verb="run")


def test_apps_section_absent_defaults_empty(tmp_path):
    s = _settings_with_toml(tmp_path, "")
    assert s.apps == {}


def test_write_lane_true_parses(tmp_path):
    s = _settings_with_toml(
        tmp_path,
        """
        [apps.tada]
        write_lane = true
        """,
    )
    assert s.apps == {"tada": {"write_lane": True}}


def test_write_lane_absent_defaults_false(tmp_path):
    s = _settings_with_toml(
        tmp_path,
        """
        [apps.tada]
        # the flag itself not set yet — a configured-but-unflipped app
        """,
    )
    assert s.apps == {"tada": {"write_lane": False}}


def test_write_lane_false_stays_false(tmp_path):
    s = _settings_with_toml(
        tmp_path,
        """
        [apps.tada]
        write_lane = false
        """,
    )
    assert s.apps == {"tada": {"write_lane": False}}


def test_multiple_apps_parse_independently(tmp_path):
    s = _settings_with_toml(
        tmp_path,
        """
        [apps.tada]
        write_lane = true

        [apps.billy]
        write_lane = false

        [apps.readly]
        """,
    )
    assert s.apps == {
        "tada": {"write_lane": True},
        "billy": {"write_lane": False},
        "readly": {"write_lane": False},
    }


def test_invalid_slug_fails_fast(tmp_path):
    with pytest.raises(ValueError, match="Invalid app slug"):
        _settings_with_toml(
            tmp_path,
            """
            [apps.BadSlug]
            write_lane = true
            """,
        )


def test_slug_leading_digit_fails_fast(tmp_path):
    with pytest.raises(ValueError, match="Invalid app slug"):
        _settings_with_toml(
            tmp_path,
            """
            [apps."0tada"]
            write_lane = true
            """,
        )


def test_non_boolean_write_lane_fails_fast(tmp_path):
    with pytest.raises(ValueError, match="write_lane must be a boolean"):
        _settings_with_toml(
            tmp_path,
            """
            [apps.tada]
            write_lane = "yes"
            """,
        )


def test_non_table_app_section_fails_fast(tmp_path):
    with pytest.raises(ValueError, match="must be a table"):
        _settings_with_toml(
            tmp_path,
            """
            apps = "tada"
            """,
        )


# ============================================================================
# /-/health advertisement
# ============================================================================


def test_health_omits_apps_key_when_none_flipped(flask_app, monkeypatch):
    """Pre-C4 payload is byte-identical: no [apps] flips → no ``apps`` key
    at all (the flag's absence must keep the 5.1b consumer contract)."""
    monkeypatch.setattr(settings, "apps", {"tada": {"write_lane": False}})
    flask_app.config["PLATFORM_SURFACE"] = True
    body = flask_app.test_client().get("/-/health").get_json()
    assert "apps" not in body
    assert set(body.keys()) == {
        "status", "instance_id", "identity_mode", "api_version", "instance_name",
        "binds", "mode",
    }


def test_health_advertises_flipped_app(flask_app, monkeypatch):
    monkeypatch.setattr(settings, "apps", {"tada": {"write_lane": True}})
    flask_app.config["PLATFORM_SURFACE"] = True
    body = flask_app.test_client().get("/-/health").get_json()
    assert body["apps"] == {"tada": {"write_lane": True}}
    # additive: the base five keys are all still present
    for key in ("status", "instance_id", "identity_mode", "api_version", "instance_name"):
        assert key in body


def test_health_advertises_only_flipped_apps(flask_app, monkeypatch):
    monkeypatch.setattr(
        settings,
        "apps",
        {"tada": {"write_lane": True}, "billy": {"write_lane": False}},
    )
    flask_app.config["PLATFORM_SURFACE"] = True
    body = flask_app.test_client().get("/-/health").get_json()
    assert body["apps"] == {"tada": {"write_lane": True}}


def test_health_apps_payload_same_on_legacy_lane(flask_app, monkeypatch):
    """The advertisement is public plumbing on BOTH surfaces — the legacy
    listener answers with the same payload (route registered app-wide)."""
    monkeypatch.setattr(settings, "apps", {"tada": {"write_lane": True}})
    flask_app.config["PLATFORM_SURFACE"] = False
    body = flask_app.test_client().get("/-/health").get_json()
    assert body["apps"] == {"tada": {"write_lane": True}}
