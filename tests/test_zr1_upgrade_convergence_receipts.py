"""Behavioral tests for ZR-1 #7855 multi-repo atomic upgrade convergence receipts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.upgrade_cells.convergence_receipt_ledger import (
    DEFAULT_LEDGER_RELPATH,
    SCHEMA_VERSION,
    append_convergence_receipt,
    atomic_write_json,
    build_convergence_receipt,
    check_convergence_receipt_health,
    detect_split_brain,
    load_convergence_ledger,
)
from fractalpus.upgrade_cells.fleet_upgrade_convergence import (
    verify_fleet_convergence,
)


def _make_repo(tmp_path: Path, name: str, wheel_ver: str, plugin_ver: str) -> Path:
    repo = tmp_path / name
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    (repo / ".fractalpus").mkdir(parents=True, exist_ok=True)
    (repo / ".ops" / "auto_upgrade_state.json").write_text(
        json.dumps({"installed_version": wheel_ver}),
        encoding="utf-8",
    )
    (repo / ".fractalpus" / "plugin.json").write_text(
        json.dumps({"version": plugin_ver}),
        encoding="utf-8",
    )
    return repo


def test_atomic_write_json_and_ledger_append(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "state.json"
    atomic_write_json(target, {"hello": "world"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"hello": "world"}
    assert [p for p in target.parent.iterdir() if p.suffix == ".tmp"] == []

    # Temp cleanup on serialization error.
    bad_target = tmp_path / "nested" / "bad.json"
    with pytest.raises(TypeError):
        atomic_write_json(bad_target, {"bad": object()})
    assert not bad_target.exists()
    assert [p for p in bad_target.parent.iterdir() if p.suffix == ".tmp"] == []

    ledger_path = tmp_path / DEFAULT_LEDGER_RELPATH
    r1 = build_convergence_receipt(
        "v1.2.3",
        [
            {
                "repo": "repo-a",
                "wheel_version": "1.2.3",
                "plugin_version": "1.2.3",
                "converged": True,
            }
        ],
        receipt_id="r1",
    )
    r2 = build_convergence_receipt(
        "1.2.3",
        [
            {
                "repo": "repo-a",
                "wheel_version": "1.2.3",
                "plugin_version": "1.2.3",
                "converged": True,
            }
        ],
        receipt_id="r2",
    )
    append_convergence_receipt(ledger_path, r1)
    ledger = append_convergence_receipt(ledger_path, r2)
    assert ledger["schema_version"] == SCHEMA_VERSION
    assert ledger["latest"]["receipt_id"] == "r2"
    assert [item["receipt_id"] for item in ledger["history"]] == ["r1", "r2"]

    loaded = load_convergence_ledger(ledger_path)
    assert loaded["ok"] is True
    assert loaded["exists"] is True
    assert len(loaded["history"]) == 2
    assert [p for p in ledger_path.parent.iterdir() if p.suffix == ".tmp"] == []


def test_converged_multi_repo_receipt_passes() -> None:
    receipt = build_convergence_receipt(
        "v2.0.0",
        [
            {
                "repo": "repo-a",
                "wheel_version": "v2.0.0",
                "plugin_version": "2.0.0",
                "converged": True,
            },
            {
                "repo": "repo-b",
                "wheel_version": "2.0.0",
                "plugin_version": "v2.0.0",
                "converged": True,
            },
        ],
        native_binary_version="2.0.0",
        native_binary_sha256="abc123",
        require_native_binary=True,
    )
    assert receipt["ok"] is True
    assert receipt["split_brain_detected"] is False
    assert receipt["partial_upgrade"] is False
    assert receipt["fleet_size"] == 2
    assert receipt["converged_count"] == 2
    assert receipt["drifted_count"] == 0


def test_split_brain_and_partial_upgrade_detection() -> None:
    # Mixed wheel versions + partial upgrade.
    mixed_wheel = build_convergence_receipt(
        "2.0.0",
        [
            {"repo": "a", "wheel_version": "2.0.0", "plugin_version": "2.0.0", "converged": True},
            {"repo": "b", "wheel_version": "1.9.0", "plugin_version": "2.0.0", "converged": False},
        ],
    )
    assert mixed_wheel["split_brain_detected"] is True
    assert mixed_wheel["partial_upgrade"] is True
    assert mixed_wheel["ok"] is False

    # Mixed plugin versions.
    mixed_plugin = build_convergence_receipt(
        "2.0.0",
        [
            {"repo": "a", "wheel_version": "2.0.0", "plugin_version": "2.0.0", "converged": True},
            {"repo": "b", "wheel_version": "2.0.0", "plugin_version": "1.9.0", "converged": False},
        ],
    )
    assert mixed_plugin["split_brain_detected"] is True
    assert mixed_plugin["partial_upgrade"] is True

    # Mixed native binary versions & shas.
    mixed_native = build_convergence_receipt(
        "2.0.0",
        [
            {
                "repo": "a",
                "wheel_version": "2.0.0",
                "plugin_version": "2.0.0",
                "native_binary_version": "2.0.0",
                "native_binary_sha256": "sha1",
                "converged": True,
            },
            {
                "repo": "b",
                "wheel_version": "2.0.0",
                "plugin_version": "2.0.0",
                "native_binary_version": "1.9.9",
                "native_binary_sha256": "sha2",
                "converged": True,
            },
        ],
        require_native_binary=True,
    )
    sb = detect_split_brain(mixed_native, require_native_binary=True)
    assert sb["split_brain"] is True
    assert len(sb["distinct_native_versions"]) == 2
    assert len(sb["distinct_native_shas"]) == 2

    # Missing native binary when required.
    missing_native = build_convergence_receipt(
        "2.0.0",
        [{"repo": "a", "wheel_version": "2.0.0", "plugin_version": "2.0.0", "converged": True}],
        require_native_binary=True,
    )
    assert missing_native["split_brain_detected"] is True
    assert missing_native["ok"] is False


def test_malformed_ledger_fails_closed(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text("{not valid json", encoding="utf-8")

    health = check_convergence_receipt_health(ledger_path, expected_version="2.0.0")
    assert health["ok"] is False
    assert health["stale_or_missing"] is True
    assert health["reasons"]

    with pytest.raises(ValueError):
        append_convergence_receipt(
            ledger_path,
            build_convergence_receipt(
                "2.0.0",
                [{"repo": "a", "wheel_version": "2.0.0", "plugin_version": "2.0.0", "converged": True}],
            ),
        )


def test_verify_fleet_convergence_ledger_integration(tmp_path: Path) -> None:
    repo_a = _make_repo(tmp_path, "repo-a", "3.0.0", "3.0.0")
    repo_b = _make_repo(tmp_path, "repo-b", "3.0.0", "3.0.0")
    ledger_path = tmp_path / ".ops" / "upgrade_convergence_ledger.json"

    ok_res = verify_fleet_convergence(
        repos=[repo_a, repo_b],
        target_version="3.0.0",
        skip_cli_probe=True,
        ledger_path=ledger_path,
        native_binary_version="3.0.0",
        native_binary_sha256="deadbeef",
        require_native_binary=True,
    )
    assert ok_res["ok"] is True
    assert ok_res["convergence_receipt"]["split_brain"] is False
    assert ok_res["convergence_receipt"]["ledger_written"] is True

    health = check_convergence_receipt_health(
        ledger_path, expected_version="3.0.0", require_native_binary=True
    )
    assert health["ok"] is True
    assert health["latest_receipt_id"] == ok_res["convergence_receipt"]["receipt_id"]

    # Backwards compatibility without ledger_path.
    compat_res = verify_fleet_convergence(
        repos=[repo_a],
        target_version="3.0.0",
        skip_cli_probe=True,
    )
    assert compat_res["ok"] is True
    assert compat_res["convergence_receipt"]["ledger_written"] is False
    assert compat_res["convergence_receipt"]["ledger_path"] is None

    # Drifted / split-brain run.
    repo_c = _make_repo(tmp_path, "repo-c", "2.9.0", "3.0.0")
    drift_res = verify_fleet_convergence(
        repos=[repo_a, repo_c],
        target_version="3.0.0",
        skip_cli_probe=True,
        ledger_path=ledger_path,
    )
    assert drift_res["ok"] is False
    assert drift_res["convergence_receipt"]["split_brain"] is True
    assert drift_res["convergence_receipt"]["partial_upgrade"] is True
    assert drift_res["convergence_receipt"]["ledger_written"] is True
