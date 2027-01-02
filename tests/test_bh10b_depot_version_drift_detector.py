"""Tests for BH-10B (#9532): live smartscript-depot version-drift detector & upgrade hint."""

from __future__ import annotations

import importlib.metadata
import json
import urllib.error
from io import BytesIO
from unittest.mock import patch

import pytest

from fractalpus.depot.depot_registry import (
    DEFAULT_DEPOT_GITHUB_REPO,
    DEFAULT_DEPOT_PACKAGE_NAME,
    _compare_depot_semver,
    _parse_depot_semver,
    detect_depot_version_drift,
)
from fractalpus.upgrade_cells import downstream_auto_upgrade as dau

EXPECTED_KEYS = {
    "ok",
    "package",
    "status",
    "installed_version",
    "latest_version",
    "drifted",
    "upgrade_hint",
    "checked_at_utc",
    "github_repo",
    "error",
}


def test_numeric_semver_ordering() -> None:
    v08 = _parse_depot_semver("0.8.0")
    v09 = _parse_depot_semver("0.9.0")
    v29 = _parse_depot_semver("0.29.0")
    assert v08 is not None and v09 is not None and v29 is not None
    assert _compare_depot_semver(v08, v09) == -1
    assert _compare_depot_semver(v09, v29) == -1
    assert _compare_depot_semver(v29, v09) == 1

    res = detect_depot_version_drift(installed_version="0.9.0", latest_version="0.29.0")
    assert set(res.keys()) == EXPECTED_KEYS
    assert res["ok"] is True
    assert res["status"] == "outdated"
    assert res["drifted"] is True
    assert res["installed_version"] == "0.9.0"
    assert res["latest_version"] == "0.29.0"


def test_prerelease_semver_ordering() -> None:
    pre = _parse_depot_semver("0.29.0-rc.1")
    rel = _parse_depot_semver("0.29.0")
    assert pre is not None and rel is not None
    assert _compare_depot_semver(pre, rel) == -1
    assert _compare_depot_semver(rel, pre) == 1

    res = detect_depot_version_drift(installed_version="0.29.0-rc.1", latest_version="0.29.0")
    assert res["status"] == "outdated"
    assert res["drifted"] is True


def test_leading_v_stripping() -> None:
    outdated = detect_depot_version_drift(installed_version="0.8.0", latest_version="v0.29.0")
    assert outdated["status"] == "outdated"
    assert outdated["drifted"] is True
    assert outdated["latest_version"] == "0.29.0"

    equal = detect_depot_version_drift(installed_version="0.29.0", latest_version="V0.29.0")
    assert equal["status"] == "up_to_date"
    assert equal["drifted"] is False
    assert equal["upgrade_hint"] == ""


def test_outdated_upgrade_hint_contains_version_and_repo() -> None:
    res = detect_depot_version_drift(installed_version="0.8.0", latest_version="0.29.0")
    assert res["status"] == "outdated"
    assert res["drifted"] is True
    hint = res["upgrade_hint"]
    assert "0.29.0" in hint
    assert DEFAULT_DEPOT_GITHUB_REPO in hint
    assert "pip install --upgrade" in hint

    custom = detect_depot_version_drift(
        installed_version="0.8.0",
        latest_version="0.29.0",
        upgrade_command="pipx upgrade smartscript-depot",
    )
    assert custom["upgrade_hint"] == "pipx upgrade smartscript-depot"


@pytest.mark.parametrize("inst,latest", [("0.29.0", "0.29.0"), ("0.30.0", "0.29.0"), ("1.0.0", "0.29.0")])
def test_up_to_date_equal_and_ahead(inst: str, latest: str) -> None:
    res = detect_depot_version_drift(installed_version=inst, latest_version=latest)
    assert set(res.keys()) == EXPECTED_KEYS
    assert res["ok"] is True
    assert res["status"] == "up_to_date"
    assert res["drifted"] is False
    assert res["upgrade_hint"] == ""
    assert res["error"] == ""


def test_missing_package_returns_install_guidance() -> None:
    with patch(
        "fractalpus.depot.depot_registry.importlib.metadata.version",
        side_effect=importlib.metadata.PackageNotFoundError(DEFAULT_DEPOT_PACKAGE_NAME),
    ):
        res = detect_depot_version_drift(latest_version="0.29.0")
    assert set(res.keys()) == EXPECTED_KEYS
    assert res["ok"] is True
    assert res["status"] == "missing"
    assert res["drifted"] is False
    assert res["installed_version"] is None
    assert DEFAULT_DEPOT_GITHUB_REPO in res["upgrade_hint"]
    assert "pip install --upgrade" in res["upgrade_hint"]


def test_offline_mode_makes_no_network_call() -> None:
    with patch("fractalpus.depot.depot_registry.urllib.request.urlopen") as mock_urlopen:
        res = detect_depot_version_drift(installed_version="0.8.0", offline=True)
    mock_urlopen.assert_not_called()
    assert set(res.keys()) == EXPECTED_KEYS
    assert res["ok"] is True
    assert res["status"] == "offline"
    assert res["drifted"] is False
    assert res["upgrade_hint"] == ""
    assert res["error"] == "offline"


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("dns lookup failed"),
        TimeoutError("timed out"),
    ],
)
def test_network_failure_degrades_gracefully(exc: Exception) -> None:
    with patch("fractalpus.depot.depot_registry.urllib.request.urlopen", side_effect=exc):
        res = detect_depot_version_drift(installed_version="0.8.0")
    assert res["ok"] is True
    assert res["status"] == "offline"
    assert res["drifted"] is False
    assert res["upgrade_hint"] == ""
    assert res["error"] != ""


def test_github_api_json_resolves_tag_and_detects_drift() -> None:
    body = json.dumps({"tag_name": "v0.29.0"}).encode("utf-8")
    with patch(
        "fractalpus.depot.depot_registry.urllib.request.urlopen",
        return_value=BytesIO(body),
    ):
        res = detect_depot_version_drift(installed_version="0.8.0")
    assert res["ok"] is True
    assert res["status"] == "outdated"
    assert res["drifted"] is True
    assert res["latest_version"] == "0.29.0"
    assert "v0.29.0" in res["upgrade_hint"]


def test_github_api_missing_tag_degrades_to_offline() -> None:
    body = json.dumps({}).encode("utf-8")
    with patch(
        "fractalpus.depot.depot_registry.urllib.request.urlopen",
        return_value=BytesIO(body),
    ):
        res = detect_depot_version_drift(installed_version="0.8.0")
    assert res["ok"] is True
    assert res["status"] == "offline"
    assert res["drifted"] is False
    assert res["error"] == "missing_tag_name"


@pytest.mark.parametrize("inst,latest", [("not-a-semver", "0.29.0"), ("0.8.0", "bogus"), ("bad", "worse")])
def test_invalid_semver_returns_invalid_version(inst: str, latest: str) -> None:
    res = detect_depot_version_drift(installed_version=inst, latest_version=latest)
    assert set(res.keys()) == EXPECTED_KEYS
    assert res["ok"] is False
    assert res["status"] == "invalid_version"
    assert res["drifted"] is False
    assert res["upgrade_hint"] == ""


def test_format_status_line_and_depot_drift_hint() -> None:
    state = {"installed_version": "1.2.3", "latest_version": "1.2.3", "next_check_utc": "2027-01-01T00:00:00Z"}
    cfg = {"enabled": False, "channel": "latest", "check_interval_minutes": 15, "allow_major": False}

    base = dau.format_status_line(state, cfg)
    assert dau.format_status_line(state, cfg, depot_drift=None) == base

    up_to_date = detect_depot_version_drift(installed_version="0.29.0", latest_version="0.29.0")
    assert dau.format_depot_drift_hint(up_to_date) == ""
    assert dau.format_status_line(state, cfg, depot_drift=up_to_date) == base

    outdated = detect_depot_version_drift(installed_version="0.8.0", latest_version="0.29.0")
    line = dau.format_status_line(state, cfg, depot_drift=outdated)
    assert line.startswith(base + " ")
    assert "0.8.0" in line
    assert "0.29.0" in line
    assert outdated["upgrade_hint"] in line

    missing = {"status": "missing", "upgrade_hint": "python -m pip install --upgrade smartscript-depot"}
    missing_hint = dau.format_depot_drift_hint(missing)
    assert "missing" in missing_hint
    assert missing["upgrade_hint"] in missing_hint

    offline_hint = dau.format_depot_drift_hint({"status": "offline"})
    assert offline_hint == "[depot-drift] status=offline"


def test_downstream_check_depot_version_drift_delegates_cleanly() -> None:
    res = dau.check_depot_version_drift(installed_version="0.9.0", latest_version="0.29.0")
    assert set(res.keys()) == EXPECTED_KEYS
    assert res["status"] == "outdated"
    assert res["drifted"] is True
    assert res["package"] == DEFAULT_DEPOT_PACKAGE_NAME
    assert res["checked_at_utc"].endswith("Z")
