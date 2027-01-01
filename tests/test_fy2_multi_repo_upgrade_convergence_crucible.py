"""Behavioral tests for FY-2 #9054 multi-repo upgrade convergence crucible."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.crucibles.multi_repo_upgrade_convergence_crucible import (
    LOCKFILE_REL_PATH,
    UTF8_BOM,
    build_release_artifact,
    default_five_repo_fleet,
    run_multi_repo_upgrade_crucible,
    verify_artifact_sha384,
    verify_lockfile_bom_free,
)
from fractalpus.upgrade_cells.ring_convergence_reporter import (
    RingConvergenceReport,
    report_from_multi_repo_crucible,
    run_and_report_multi_repo_crucible,
)

FIXED_TS = "2027-01-01T00:00:00Z"


def test_healthy_five_repo_convergence_across_three_os(tmp_path: Path) -> None:
    result = run_multi_repo_upgrade_crucible(
        workspace_root=tmp_path,
        previous_version="1.0.0",
        target_version="2.0.0",
        generated_utc=FIXED_TS,
    )
    assert result.total_repos == 5
    assert result.converged_count == 5
    assert result.failed_count == 0
    assert result.rolled_back_count == 0
    assert result.ring2_halted is False
    assert result.rollback_ok is True
    assert result.all_bom_free is True
    assert result.all_sha384_verified is True
    assert result.platforms_covered == ("darwin", "linux", "win32")

    for outcome in result.outcomes:
        lockfile = Path(outcome.lockfile_path)
        assert lockfile.exists()
        assert lockfile.as_posix().endswith(LOCKFILE_REL_PATH)
        bom_free, raw = verify_lockfile_bom_free(lockfile)
        assert bom_free is True
        assert not raw.startswith(UTF8_BOM)
        data = json.loads(raw.decode("utf-8"))
        assert data["version"] == "2.0.0"


def test_ring1_canary_fault_halts_ring2_and_rolls_back_atomically(tmp_path: Path) -> None:
    result = run_multi_repo_upgrade_crucible(
        workspace_root=tmp_path,
        previous_version="1.0.0",
        target_version="2.0.0",
        inject_ring1_failure_repo="repo-alpha",
        generated_utc=FIXED_TS,
    )
    assert result.ring2_halted is True
    assert result.rollback_ok is True
    assert result.rolled_back_count == 2
    assert result.converged_count == 0
    assert result.all_bom_free is True

    by_ring = {ring: [o for o in result.outcomes if o.ring == ring] for ring in ("canary", "early", "general")}
    for outcome in by_ring["canary"]:
        assert outcome.state == "rolled_back"
        assert outcome.rolled_back is True
        assert outcome.rollback_ok is True
        assert outcome.resulting_version == "1.0.0"
        data = json.loads(Path(outcome.lockfile_path).read_text(encoding="utf-8"))
        assert data["version"] == "1.0.0"

    for outcome in by_ring["early"]:
        assert outcome.state == "pending"
        assert outcome.resulting_version == "1.0.0"


def test_sha384_mismatch_fails_closed_and_rolls_back(tmp_path: Path) -> None:
    artifact = build_release_artifact("2.0.0")
    assert verify_artifact_sha384(artifact, artifact.sha384_hex) is True
    assert verify_artifact_sha384(artifact, "0" * 96) is False

    result = run_multi_repo_upgrade_crucible(
        workspace_root=tmp_path,
        previous_version="1.0.0",
        target_version="2.0.0",
        artifact=artifact,
        expected_sha384="0" * 96,
        generated_utc=FIXED_TS,
    )
    assert result.all_sha384_verified is False
    assert result.ring2_halted is True
    assert result.rollback_ok is True
    assert result.converged_count == 0
    assert any("sha384" in r.lower() for r in result.blocking_reasons)


def test_utf8_bom_contamination_detected_and_rolled_back(tmp_path: Path) -> None:
    result = run_multi_repo_upgrade_crucible(
        workspace_root=tmp_path,
        previous_version="1.0.0",
        target_version="2.0.0",
        inject_bom_repo="repo-beta",
        generated_utc=FIXED_TS,
    )
    assert result.ring2_halted is True
    assert result.rollback_ok is True
    assert result.all_bom_free is True
    assert any("BOM" in r for r in result.blocking_reasons)

    for outcome in result.outcomes:
        if outcome.ring == "canary":
            raw = Path(outcome.lockfile_path).read_bytes()
            assert not raw.startswith(UTF8_BOM)
            assert json.loads(raw.decode("utf-8"))["version"] == "1.0.0"


def test_reporter_integration_healthy_and_fault_paths(tmp_path: Path) -> None:
    _result, report = run_and_report_multi_repo_crucible(
        workspace_root=tmp_path / "healthy",
        previous_version="1.0.0",
        target_version="2.0.0",
        active_ring="canary",
        generated_utc=FIXED_TS,
    )
    assert isinstance(report, RingConvergenceReport)
    assert report.ready_for_next_ring is True
    assert report.converged_count == 5
    assert report.convergence_ratio == 1.0

    fault_result = run_multi_repo_upgrade_crucible(
        workspace_root=tmp_path / "fault",
        fleet=default_five_repo_fleet(previous_version="1.0.0", target_version="2.0.0"),
        inject_ring1_failure_repo="repo-alpha",
        generated_utc=FIXED_TS,
    )
    fault_report = report_from_multi_repo_crucible(
        fault_result,
        active_ring="canary",
        generated_utc=FIXED_TS,
    )
    assert fault_report.ready_for_next_ring is False
    assert fault_report.rolled_back_count == 2
    assert set(fault_report.rolled_back_node_ids) == {"repo-alpha-win32", "repo-beta-darwin"}


def test_serialized_output_has_no_eta_fields() -> None:
    result = run_multi_repo_upgrade_crucible(generated_utc=FIXED_TS)
    payload = result.to_dict()
    keys: set[str] = {k.lower() for k in payload}
    for outcome in payload["outcomes"]:
        keys.update(k.lower() for k in outcome)
    for forbidden in ("eta", "estimated_time", "remaining_seconds"):
        assert all(forbidden not in key for key in keys)
