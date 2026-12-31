"""Behavioral hardening tests for release_train behavioral delta gate & packaging parity auditor."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from pathlib import Path

from fractalpus.release_train.behavioral_delta_gate import (
    evaluate_behavioral_regression,
    run_behavioral_delta_gate,
)
from fractalpus.release_train.packaging_parity_auditor import (
    audit_lockfile_surface,
    audit_native_manifest_surface,
    verify_packaging_parity_s0,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_behavioral_delta_gate_fails_closed_on_empty_json_exit_zero(tmp_path: Path) -> None:
    def runner(cmd: Sequence[str], _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        if "capabilities" in cmd:
            return 0, "", ""
        if "arch-map" in cmd:
            return 0, json.dumps({"ok": True}), ""
        return 0, json.dumps({"total_cost_usd": 0.01}), ""

    result = run_behavioral_delta_gate(
        tmp_path,
        version="v1.0.0",
        runner=runner,
        write_receipt_file=False,
    )
    assert result.ok is False
    assert result.capabilities["ok"] is False
    assert any("empty or invalid JSON payload" in r for r in result.failure_reasons)


def test_behavioral_delta_gate_fails_closed_on_arch_map_invalid_json(tmp_path: Path) -> None:
    def runner(cmd: Sequence[str], _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        if "capabilities" in cmd:
            return 0, json.dumps({"ok": True, "summary": {"passed": 10}}), ""
        if "arch-map" in cmd:
            return 0, "not-valid-json", ""
        return 0, json.dumps({"total_cost_usd": 0.01}), ""

    result = run_behavioral_delta_gate(
        tmp_path,
        version="v1.0.0",
        runner=runner,
        write_receipt_file=False,
    )
    assert result.ok is False
    assert result.arch_map["ok"] is False
    assert any("arch-map --check failed" in r for r in result.failure_reasons)


def test_behavioral_delta_gate_enforces_regression_threshold_against_baseline(
    tmp_path: Path,
) -> None:
    baseline = {
        "timestamp": "2026-12-01T00:00:00+00:00",
        "capabilities": {"ok": True, "payload": {"summary": {"total": 20, "passed": 20}}},
        "arch_map": {"ok": True, "payload": {"ok": True}},
    }

    def runner(cmd: Sequence[str], _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        if "capabilities" in cmd:
            return 0, json.dumps({"ok": True, "summary": {"total": 20, "passed": 10}}), ""
        if "arch-map" in cmd:
            return 0, json.dumps({"ok": True}), ""
        return 0, json.dumps({"total_cost_usd": 0.05}), ""

    result = run_behavioral_delta_gate(
        tmp_path,
        version="v1.2.0",
        baseline_receipt=baseline,
        runner=runner,
        write_receipt_file=False,
    )
    assert result.ok is False
    reg = result.organ_delta["behavioral_regression"]
    assert reg["regression_exceeded"] is True
    assert any("behavioral regression exceeded threshold" in r for r in result.failure_reasons)


def test_evaluate_behavioral_regression_rejects_nan_and_missing_current() -> None:
    nan_cfg = evaluate_behavioral_regression(
        {"passed": 10},
        {"passed": 10},
        max_regression_ratio=math.nan,
    )
    assert nan_cfg["ok"] is False
    assert nan_cfg["regression_exceeded"] is True

    nan_cur = evaluate_behavioral_regression(
        {"passed": math.nan},
        {"passed": 10},
    )
    assert nan_cur["ok"] is False
    assert nan_cur["regression_exceeded"] is True

    missing_cur = evaluate_behavioral_regression(
        {},
        {"passed": 10},
    )
    assert missing_cur["ok"] is False
    assert missing_cur["regression_exceeded"] is True


def test_native_manifest_fails_closed_on_missing_sha256(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n', encoding="utf-8")

    native_dir = tmp_path / "native"
    native_dir.mkdir()
    (native_dir / "tool.exe").write_bytes(b"binary-bytes")
    manifest = native_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "artifacts": {
                    "tool": {"path": "tool.exe"},
                },
            }
        ),
        encoding="utf-8",
    )

    res = audit_native_manifest_surface(repo, manifest, expected_version="1.0.0")
    assert res.ok is False
    assert "sha256_missing:tool" in res.drift_details


def test_lockfile_fails_closed_on_missing_sha256(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n', encoding="utf-8")
    (repo / "plugin.json").write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")

    lockfile = repo / ".ops" / "fractalpus.lock.json"
    lockfile.parent.mkdir(parents=True)
    lockfile.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "files": {
                    "plugin.json": "",
                },
            }
        ),
        encoding="utf-8",
    )

    res = audit_lockfile_surface(repo, lockfile, expected_version="1.0.0")
    assert res.ok is False
    assert "sha256_missing:plugin.json" in res.drift_details


def test_lockfile_passes_with_valid_sha256(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n', encoding="utf-8")
    payload = json.dumps({"version": "1.0.0"}).encode("utf-8")
    (repo / "plugin.json").write_bytes(payload)

    lockfile = repo / ".ops" / "fractalpus.lock.json"
    lockfile.parent.mkdir(parents=True)
    lockfile.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "files": {
                    "plugin.json": _sha256_bytes(payload),
                },
            }
        ),
        encoding="utf-8",
    )

    res = audit_lockfile_surface(repo, lockfile, expected_version="1.0.0")
    assert res.ok is True
    assert not res.drift_details


def test_verify_packaging_parity_s0_python_fallback_detects_drift() -> None:
    res = verify_packaging_parity_s0(
        "wheel",
        "1.0.0",
        "1.0.0",
        [{"path": "fractalpus/a.py", "sha256": "aaa"}],
        [{"path": "fractalpus/a.py", "sha256": "bbb"}],
        force_python_fallback=True,
    )
    assert res["ok"] is False
    assert any("sha256_mismatch:fractalpus/a.py" in d for d in res["drift_details"])
