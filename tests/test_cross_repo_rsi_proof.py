"""End-to-end tests for the clean-room cross-repo RSI transfer proof (#5613)."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.run_cross_repo_rsi_proof import (
    PROOF_SCHEMA_VERSION,
    main,
    run_cross_repo_rsi_proof,
)


def test_clean_room_cross_repo_rsi_proof_end_to_end(tmp_path: Path) -> None:
    receipt = run_cross_repo_rsi_proof(work_dir=tmp_path / "proof")

    assert receipt["ok"] is True
    assert receipt["schema_version"] == PROOF_SCHEMA_VERSION
    assert receipt["honesty_ladder"]["verification_tier"] == "unit_verified"
    assert receipt["honesty_ladder"]["live_verified_claims"] == []

    fed = receipt["federation"]
    assert fed["signed"] is True
    assert fed["verify_ok"] is True
    assert fed["import_ok"] is True
    assert fed["activated_count"] == 1

    tamper = fed["tamper_probe"]
    assert tamper["verify_ok"] is False
    assert tamper["import_ok"] is False
    assert tamper["activated_count"] == 0
    assert tamper["files_created"] == 0

    repo_b = receipt["repo_b"]
    assert repo_b["independent_remaining_defects"] == 0
    assert repo_b["materialized_targets_inside_repo_b"] is True
    assert repo_b["delta"]["tokens_saved"] > 0
    assert repo_b["warm_federated"]["files_scanned"] < repo_b["cold_baseline"]["files_scanned"]

    scorecard = receipt["longitudinal_scorecard"]
    assert scorecard["overall_direction"] == "improving"
    assert scorecard["watchdog"]["status"] == "healthy"
    assert scorecard["watchdog"]["alert_count"] == 0


def test_materialized_pack_has_no_source_repo_or_placeholder_paths(tmp_path: Path) -> None:
    work_dir = tmp_path / "materialize"
    receipt = run_cross_repo_rsi_proof(work_dir=work_dir)
    assert receipt["ok"] is True

    repo_a_resolved = (work_dir / "repo_a").resolve()
    repo_b_resolved = (work_dir / "repo_b").resolve()
    pack_path = repo_b_resolved / ".ops" / "smartscripts" / "bare_except_guard.json"
    pack_data = json.loads(pack_path.read_text(encoding="utf-8"))

    targets = pack_data["example_targets"]
    assert len(targets) == 2
    for target in targets:
        assert "<REPO_ROOT>" not in target
        target_path = Path(target).resolve()
        assert target_path.is_relative_to(repo_b_resolved)
        assert not target_path.is_relative_to(repo_a_resolved)
        assert target_path.is_file()


def test_cli_json_and_output_file(tmp_path: Path, capsys) -> None:
    work_dir = tmp_path / "cli_proof"
    output_json = tmp_path / "receipt" / "proof_receipt.json"

    exit_code = main(
        [
            "--work-dir",
            str(work_dir),
            "--output-json",
            str(output_json),
            "--json",
        ]
    )
    assert exit_code == 0

    captured = capsys.readouterr()
    stdout_payload = json.loads(captured.out)
    file_payload = json.loads(output_json.read_text(encoding="utf-8"))

    assert stdout_payload["schema_version"] == PROOF_SCHEMA_VERSION
    assert file_payload["schema_version"] == PROOF_SCHEMA_VERSION
    assert stdout_payload["ok"] is True
    assert file_payload["ok"] is True
    assert stdout_payload["federation"]["bundle_sha256"] == file_payload["federation"]["bundle_sha256"]


def test_federation_tamper_probe_is_fail_closed(tmp_path: Path) -> None:
    receipt = run_cross_repo_rsi_proof(work_dir=tmp_path / "tamper")
    tamper = receipt["federation"]["tamper_probe"]

    assert tamper["verify_ok"] is False
    assert tamper["import_ok"] is False
    assert tamper["verified"] is False
    assert tamper["activated_count"] == 0
    assert tamper["files_created"] == 0
    assert len(tamper["verify_errors"]) > 0
    assert len(tamper["import_errors"]) > 0


def test_bundle_uses_posix_relative_placeholders(tmp_path: Path) -> None:
    work_dir = tmp_path / "posix_bundle"
    receipt = run_cross_repo_rsi_proof(work_dir=work_dir)
    assert receipt["ok"] is True

    bundle_path = work_dir / "bundles" / "repo_a_federation_bundle.json"
    bundle_data = json.loads(bundle_path.read_text(encoding="utf-8"))
    pack = bundle_data["packs"][0]["pack"]

    assert pack["target_root"] == "<REPO_ROOT>/src/app"
    assert "\\" not in pack["target_root"]
    for glob_pat in pack["target_globs"]:
        assert glob_pat.startswith("<REPO_ROOT>/src/app/")
        assert "\\" not in glob_pat
    for target in pack["example_targets"]:
        assert target.startswith("<REPO_ROOT>/src/app/")
        assert "\\" not in target
