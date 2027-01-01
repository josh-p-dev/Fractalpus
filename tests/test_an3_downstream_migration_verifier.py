"""Behavioral tests for downstream migration verifier."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.upgrade_cells import downstream_migration_verifier as dmv
from fractalpus.upgrade_cells.downstream_migration_verifier import (
    TARGET_ROTATE_PCT,
    TARGET_WARN_PCT,
    verify_downstream_fleet_migration,
    verify_downstream_repo_migration,
)


def _seed_repo(
    root: Path,
    *,
    config: dict | None = None,
    lockfile: dict | str | None = None,
) -> Path:
    ops = root / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    if config is not None:
        (ops / "fractalpus.json").write_text(json.dumps(config), encoding="utf-8")
    if isinstance(lockfile, dict):
        (ops / "fractalpus.lock.json").write_text(json.dumps(lockfile), encoding="utf-8")
    elif isinstance(lockfile, str):
        (ops / "fractalpus.lock.json").write_text(lockfile, encoding="utf-8")
    return root


def test_stale_thresholds_fail_closed_then_auto_migrate(tmp_path: Path) -> None:
    repo = _seed_repo(
        tmp_path / "repo",
        config={"shift_budgets": {"warn_pct": 60, "rotate_pct": 70}},
        lockfile={"installed_version": "1.2.3"},
    )
    res_verify = verify_downstream_repo_migration(
        repo,
        expected_version="v1.2.3",
        apply_migration=False,
        candidate_binaries=[],
    )
    assert res_verify["ok"] is False
    assert res_verify["checks"]["thresholds"]["ok"] is False
    assert res_verify["checks"]["thresholds"]["reason"] == "stale_thresholds"

    res_apply = verify_downstream_repo_migration(
        repo,
        expected_version="1.2.3",
        apply_migration=True,
        candidate_binaries=[],
    )
    assert res_apply["ok"] is True
    assert res_apply["checks"]["thresholds"]["ok"] is True
    assert res_apply["checks"]["thresholds"]["migrated"] is True
    updated = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert updated["shift_budgets"]["warn_pct"] == TARGET_WARN_PCT
    assert updated["shift_budgets"]["rotate_pct"] == TARGET_ROTATE_PCT


def test_fractional_thresholds_accepted(tmp_path: Path) -> None:
    repo = _seed_repo(
        tmp_path / "repo",
        config={"context_compaction": {"soft_threshold": 0.75, "hard_threshold": 0.85}},
        lockfile={"version": "2.0.0"},
    )
    res = verify_downstream_repo_migration(
        repo,
        expected_version="2.0.0",
        candidate_binaries=[],
    )
    assert res["ok"] is True
    assert res["checks"]["thresholds"]["ok"] is True


def test_rollback_restores_original_config_on_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_cfg = {"shift_budgets": {"warn_pct": 50, "rotate_pct": 60}}
    repo = _seed_repo(
        tmp_path / "repo",
        config=original_cfg,
        lockfile={"installed_version": "1.0.0"},
    )
    cfg_path = repo / ".ops" / "fractalpus.json"
    original_bytes = cfg_path.read_bytes()

    def _boom(path: Path, data: dict, **kwargs: object) -> None:
        Path(path).write_text("CORRUPTED", encoding="utf-8")
        raise OSError("simulated write failure")

    monkeypatch.setattr(dmv, "atomic_write_json", _boom)

    res = verify_downstream_repo_migration(
        repo,
        expected_version="1.0.0",
        apply_migration=True,
        candidate_binaries=[],
    )
    assert res["ok"] is False
    th = res["checks"]["thresholds"]
    assert th["ok"] is False
    assert th["rolled_back"] is True
    assert cfg_path.read_bytes() == original_bytes


def test_lockfile_parity_pass_mismatch_malformed_missing(tmp_path: Path) -> None:
    cfg = {"shift_budgets": {"warn_pct": 75, "rotate_pct": 85}}

    repo_ok = _seed_repo(
        tmp_path / "ok",
        config=cfg,
        lockfile={"installed_version": "1.5.0", "plugin_version": "v1.5.0"},
    )
    assert verify_downstream_repo_migration(
        repo_ok, expected_version="1.5.0", candidate_binaries=[]
    )["checks"]["lockfile"]["ok"] is True

    repo_mismatch = _seed_repo(
        tmp_path / "mismatch",
        config=cfg,
        lockfile={"installed_version": "1.4.0"},
    )
    res_mm = verify_downstream_repo_migration(
        repo_mismatch, expected_version="1.5.0", candidate_binaries=[]
    )
    assert res_mm["checks"]["lockfile"]["ok"] is False
    assert res_mm["checks"]["lockfile"]["reason"] == "version_mismatch"

    repo_bad = _seed_repo(tmp_path / "bad", config=cfg, lockfile="{not-json")
    assert verify_downstream_repo_migration(
        repo_bad, expected_version="1.5.0", candidate_binaries=[]
    )["checks"]["lockfile"]["ok"] is False

    repo_missing = _seed_repo(tmp_path / "missing", config=cfg, lockfile=None)
    assert verify_downstream_repo_migration(
        repo_missing, expected_version="1.5.0", candidate_binaries=[]
    )["checks"]["lockfile"]["ok"] is False


def test_shadow_binaries_detection(tmp_path: Path) -> None:
    repo = _seed_repo(
        tmp_path / "repo",
        config={"shift_budgets": {"warn_pct": 75, "rotate_pct": 85}},
        lockfile={"installed_version": "1.0.0"},
    )
    bin_a = tmp_path / "bin_a" / "fractalpus"
    bin_b = tmp_path / "bin_b" / "fractalpus"
    bin_a.parent.mkdir(parents=True)
    bin_b.parent.mkdir(parents=True)
    bin_a.write_text("", encoding="utf-8")
    bin_b.write_text("", encoding="utf-8")

    res_none = verify_downstream_repo_migration(repo, candidate_binaries=[])
    assert res_none["checks"]["shadow_binaries"]["ok"] is True

    res_one = verify_downstream_repo_migration(
        repo,
        candidate_binaries=[bin_a],
        canonical_binary=bin_a,
    )
    assert res_one["checks"]["shadow_binaries"]["ok"] is True

    res_shadow = verify_downstream_repo_migration(
        repo,
        candidate_binaries=[bin_a, bin_b],
        canonical_binary=bin_a,
    )
    assert res_shadow["ok"] is False
    assert res_shadow["checks"]["shadow_binaries"]["ok"] is False


def test_doctor_parity_pass_and_fail(tmp_path: Path) -> None:
    repo = _seed_repo(
        tmp_path / "repo",
        config={"shift_budgets": {"warn_pct": 75, "rotate_pct": 85}},
        lockfile={"installed_version": "1.0.0"},
    )
    res_skip = verify_downstream_repo_migration(repo, candidate_binaries=[])
    assert res_skip["checks"]["doctor_parity"]["ok"] is True
    assert res_skip["checks"]["doctor_parity"]["skipped"] is True

    res_pass = verify_downstream_repo_migration(
        repo,
        candidate_binaries=[],
        doctor_runner=lambda _root: 0,
    )
    assert res_pass["checks"]["doctor_parity"]["ok"] is True
    assert res_pass["checks"]["doctor_parity"]["exit_code"] == 0

    res_fail = verify_downstream_repo_migration(
        repo,
        candidate_binaries=[],
        doctor_runner=lambda _root: 2,
    )
    assert res_fail["ok"] is False
    assert res_fail["checks"]["doctor_parity"]["ok"] is False
    assert res_fail["checks"]["doctor_parity"]["exit_code"] == 2


def test_fleet_verification_aggregates_and_writes_receipt(tmp_path: Path) -> None:
    repo_ok = _seed_repo(
        tmp_path / "repo_ok",
        config={"shift_budgets": {"warn_pct": 75, "rotate_pct": 85}},
        lockfile={"installed_version": "1.0.0"},
    )
    repo_fail = _seed_repo(
        tmp_path / "repo_fail",
        config={"shift_budgets": {"warn_pct": 50, "rotate_pct": 60}},
        lockfile={"installed_version": "1.0.0"},
    )
    receipt_path = tmp_path / "fleet_receipt.json"
    fleet = verify_downstream_fleet_migration(
        [repo_ok, repo_fail],
        expected_version="1.0.0",
        candidate_binaries=[],
        receipt_path=receipt_path,
    )
    assert fleet["ok"] is False
    assert fleet["total"] == 2
    assert fleet["passed"] == 1
    assert fleet["failed"] == 1
    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["total"] == 2
    assert persisted["failed"] == 1


def test_run_downstream_auto_upgrade_populates_migration_verification(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from fractalpus.upgrade_cells.downstream_auto_upgrade import (
        run_downstream_auto_upgrade,
    )

    repo = tmp_path / "downstream_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "auto_upgrade": {"enabled": True, "verify_canary": True},
                "shift_budgets": {"warn_pct": 75, "rotate_pct": 85},
            }
        ),
        encoding="utf-8",
    )
    (ops / "fractalpus.lock.json").write_text(
        json.dumps(
            {
                "installed_version": "5.21.45",
                "version": "5.21.45",
                "plugin_version": "5.21.45",
            }
        ),
        encoding="utf-8",
    )

    receipt = run_downstream_auto_upgrade(
        repo,
        installed_version="5.21.45",
        fetch_fn=lambda **_: {
            "ok": True,
            "not_modified": False,
            "tag": "v5.21.46",
            "version": "5.21.46",
            "etag": '"etag-an3"',
            "wheel_sha256_verified": True,
            "wheel_sha256": "a" * 64,
        },
        upgrade_runner=lambda target_ref, repo_root=None: {
            "ok": True,
            "changed": True,
            "installed_version": "5.21.46",
            "canary_ok": True,
            "canary_checks": ["import_ok"],
            "wheel_sha256_verified": True,
            "wheel_sha256": "a" * 64,
        },
        force=True,
        now=datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
    )

    assert receipt["status"] == "upgraded"
    assert "migration_verification" in receipt
    mv = receipt["migration_verification"]
    assert mv["verification_level"] == "unit_verified"
    assert "checks" in mv
    assert mv["checks"]["thresholds"]["ok"] is True
    assert mv["checks"]["lockfile"]["ok"] is True
