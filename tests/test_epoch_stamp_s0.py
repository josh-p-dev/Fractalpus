"""Behavioral & parity tests for epoch_stamp_s0 Blood S0 crate and Python bridge."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus.upgrade_cells import native_epoch_stamp_bridge as bridge

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CRATE_DIR = _REPO_ROOT / "fractalpus-native" / "epoch_stamp_s0"


def test_blood_crate_structure_and_entrypoint() -> None:
    pkg = (_CRATE_DIR / "package.blood").read_text(encoding="utf-8")
    src = (_CRATE_DIR / "src" / "main.blood").read_text(encoding="utf-8")
    assert 'name: "epoch_stamp_s0"' in pkg
    assert 'entry: "epoch_stamp_s0.main"' in pkg
    assert 'test "test_cli_live_entrypoint"' in src
    assert "check_parity" in src
    assert "check_downgrade" in src


def test_parse_and_compare_semver() -> None:
    assert bridge.parse_semver("1.2.3") == (1, 2, 3)
    assert bridge.parse_semver("v5.21.0") == (5, 21, 0)
    assert bridge.parse_semver("V0.1.9") == (0, 1, 9)
    assert bridge.parse_semver("  v2.3.4  ") == (2, 3, 4)
    assert bridge.parse_semver("1.2") is None
    assert bridge.parse_semver("v1.2.x") is None
    assert bridge.parse_semver("") is None

    assert bridge.compare_semver((1, 0, 0), (2, 0, 0)) == -1
    assert bridge.compare_semver((2, 1, 0), (2, 1, 0)) == 0
    assert bridge.compare_semver((2, 1, 1), (2, 1, 0)) == 1


def test_check_downgrade_fallback() -> None:
    missing_bin = _REPO_ROOT / "nonexistent_epoch_stamp_s0_bin"
    ok_res = bridge.check_downgrade("v2.1.0", "2.0.9", binary_path=missing_bin)
    assert ok_res["ok"] is True
    assert ok_res["valid"] is True
    assert ok_res["is_downgrade"] is False
    assert ok_res["backend"] == "python_fallback"

    down_res = bridge.check_downgrade("1.9.0", "2.0.0", binary_path=missing_bin)
    assert down_res["valid"] is False
    assert down_res["is_downgrade"] is True
    assert any("downgrade_detected" in e for e in down_res["errors"])

    bad_res = bridge.check_downgrade("bad", "2.0.0", binary_path=missing_bin)
    assert bad_res["valid"] is False
    assert any("malformed_version:candidate" in e for e in bad_res["errors"])


def test_check_epoch_parity_matrix_fallback() -> None:
    missing_bin = _REPO_ROOT / "nonexistent_epoch_stamp_s0_bin"
    ok_res = bridge.check_epoch_parity(
        expected_epoch=4,
        expected_version="5.21.0",
        targets=[
            {"target": "plugin", "epoch": 4, "version": "v5.21.0"},
            {"target": "cli", "epoch": 4, "version": "5.21.0"},
        ],
        binary_path=missing_bin,
    )
    assert ok_res["valid"] is True
    assert ok_res["is_downgrade"] is False
    assert ok_res["errors"] == []

    bad_res = bridge.check_epoch_parity(
        expected_epoch=4,
        expected_version="5.21.0",
        targets=[
            {"target": "plugin", "epoch": 3, "version": "5.20.0"},
            {"target": "cli", "epoch": 4, "version": "5.22.0"},
        ],
        binary_path=missing_bin,
    )
    assert bad_res["valid"] is False
    assert bad_res["is_downgrade"] is True
    assert "epoch_mismatch:plugin" in bad_res["errors"]
    assert "version_downgrade:plugin" in bad_res["errors"]
    assert "version_drift:cli" in bad_res["errors"]


def test_self_test_and_native_bridge_invocation(tmp_path: Path) -> None:
    fake_bin = tmp_path / "epoch_stamp_s0"
    fake_bin.write_text("", encoding="utf-8")
    native_reply = {
        "ok": True,
        "backend": "native_blood_s0",
        "engine": "epoch_stamp_s0",
        "version": "0.1.0",
    }
    completed = subprocess.CompletedProcess(
        args=[str(fake_bin)],
        returncode=0,
        stdout=json.dumps(native_reply),
        stderr="",
    )
    with patch("subprocess.run", return_value=completed) as mock_run:
        res = bridge.self_test(binary_path=fake_bin)
    assert res == native_reply
    assert mock_run.called

    # Non-zero exit falls back cleanly
    failed = subprocess.CompletedProcess(
        args=[str(fake_bin)], returncode=1, stdout="", stderr="boom"
    )
    with patch("subprocess.run", return_value=failed):
        fallback = bridge.self_test(binary_path=fake_bin)
    assert fallback["backend"] == "python_fallback"
    assert fallback["ok"] is True
