"""Behavioral and parity tests for bus_envelope_lint_s0 and its Python bridge."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.bus_cells import native_envelope_lint_bridge as bridge
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_VALID_ENVELOPE = {
    "id": "msg-001",
    "sender": "l2-coord",
    "recipient": "l3-worker",
    "kind": "directive",
    "priority": "high",
    "timestamp": "2026-12-31T02:00:00Z",
    "body": "execute slice",
    "raw_line_bytes": 128,
}

_VALID_CARD = {
    "slot": "pb5-1",
    "cid": "cid-abc-123",
    "level": "L3",
    "role": "blood_worker",
    "updated_utc": "2026-12-31T02:00:00Z",
    "status": "active",
}


def test_python_fallback_valid_envelope() -> None:
    res = bridge.lint_envelope(_VALID_ENVELOPE, prefer_native=False)
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["errors"] == []
    assert res["backend"] == "python_fallback"


def test_python_fallback_invalid_envelope_fields() -> None:
    bad = {
        "id": "",
        "sender": "bad sender",
        "recipient": "",
        "kind": "bogus",
        "priority": "extreme",
        "timestamp": "not-a-timestamp",
        "body": "",
        "raw_line_bytes": 0,
    }
    res = bridge.lint_envelope(bad, prefer_native=False)
    assert res["ok"] is True
    assert res["valid"] is False
    assert set(res["errors"]) == {
        "missing_field:id",
        "malformed_id:sender",
        "missing_field:recipient",
        "invalid_kind:bogus",
        "invalid_priority:extreme",
        "invalid_timestamp:not-a-timestamp",
    }


def test_python_fallback_valid_card() -> None:
    res = bridge.lint_directory_card(_VALID_CARD, prefer_native=False)
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["errors"] == []
    assert res["backend"] == "python_fallback"


def test_python_fallback_invalid_card_fields() -> None:
    bad = {
        "slot": "",
        "cid": "cid with spaces",
        "level": "L9",
        "role": "",
        "updated_utc": "2026",
        "status": "",
    }
    res = bridge.lint_directory_card(bad, prefer_native=False)
    assert res["ok"] is True
    assert res["valid"] is False
    assert set(res["errors"]) == {
        "missing_field:slot",
        "malformed_id:cid",
        "invalid_level:L9",
        "missing_field:role",
        "invalid_timestamp:2026",
    }


def test_bridge_self_test_fallback() -> None:
    res = bridge.self_test(prefer_native=False)
    assert res["ok"] is True
    assert res["engine"] == "bus_envelope_lint_s0"
    assert res["backend"] == "python_fallback"


def test_bridge_env_disable_forces_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_BUS_ENVELOPE_LINT_S0_DISABLE", "1")
    res = bridge.lint_envelope(_VALID_ENVELOPE, prefer_native=True)
    assert res["backend"] == "python_fallback"


def test_native_vs_python_parity_if_available() -> None:
    binary = bridge.resolve_bus_envelope_lint_s0_binary()
    if binary is None:
        pytest.skip("bus_envelope_lint_s0 native binary not built in this checkout")

    py_env = bridge.lint_envelope(_VALID_ENVELOPE, prefer_native=False)
    nat_env = bridge.lint_envelope(_VALID_ENVELOPE, binary_path=binary, prefer_native=True)
    assert nat_env["backend"] == "native_blood_s0"
    assert nat_env["valid"] == py_env["valid"]
    assert nat_env["errors"] == py_env["errors"]

    py_card = bridge.lint_directory_card(_VALID_CARD, prefer_native=False)
    nat_card = bridge.lint_directory_card(_VALID_CARD, binary_path=binary, prefer_native=True)
    assert nat_card["backend"] == "native_blood_s0"
    assert nat_card["valid"] == py_card["valid"]
    assert nat_card["errors"] == py_card["errors"]


def test_blood_cli_available_sanity() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    locator = repo_root / "fractalpus-native" / "toolchain" / "blood_locator.py"
    if not locator.is_file():
        pytest.skip("blood_locator.py missing")
    proc = subprocess.run(
        [sys.executable, "-B", str(locator), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if (proc.returncode != 0 or not proc.stdout.strip()) and shutil.which("blood") is None:
        pytest.skip("blood CLI not installed")
    assert proc.stdout.strip() or shutil.which("blood") is not None
