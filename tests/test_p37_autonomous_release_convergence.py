"""Tests for P37-4 autonomous release-train convergence verifier (#5208)."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.release_train.autonomous_convergence_proof import (
    EXIT_AIRLOCK_VIOLATION,
    EXIT_FAIL,
    EXIT_PASS,
    REQUIRED_PLATFORMS,
    STAGE_ORDER,
    ConvergenceProofReport,
    RollbackReceipt,
    canonical_json,
    compute_proof_sha256,
    seal_proof_bundle,
    verify_3os_build_parity,
    verify_autonomous_convergence,
    verify_downstream_sync_convergence,
    verify_host_self_upgrade,
    verify_live_telemetry_non_regression,
    verify_micro_release_trigger,
    verify_proof_bundle,
    verify_public_private_airlock,
)
from fractalpus.train_autopilot import AutopilotEngine
from fractalpus.train_autopilot import main as autopilot_main


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _valid_spec(repo_count: int = 64) -> dict[str, Any]:
    target_version = "2.4.0"
    return {
        "release_version": target_version,
        "rollback_target_version": "2.3.9",
        "micro_release_trigger": {
            "commit_count": 3,
            "min_commits": 2,
            "age_minutes": 15.0,
            "max_age_minutes": 60.0,
            "main_ci_green": True,
        },
        "build_parity_3os": {
            "require_native_asset": True,
            "platforms": {
                plat: {
                    "wheel_sha256": _sha256(f"{plat}-wheel-{target_version}"),
                    "native_asset_sha256": _sha256(f"{plat}-native-{target_version}"),
                    "version": target_version,
                }
                for plat in REQUIRED_PLATFORMS
            },
        },
        "host_self_upgrade": {
            "expected_version": target_version,
            "installed_version": target_version,
            "import_canary_passed": True,
            "import_canary_error": "",
        },
        "downstream_sync_convergence": {
            "target_version": target_version,
            "repos": [
                {
                    "repo": f"org/downstream-service-{i:03d}",
                    "version": target_version,
                    "synced": True,
                }
                for i in range(repo_count)
            ],
        },
        "live_telemetry_non_regression": {
            "baseline": {"latency_p95_ms": 120.0, "error_rate": 0.002},
            "candidate": {
                "latency_p95_ms": 124.0,
                "error_rate": 0.003,
                "health_score": 0.99,
            },
            "max_latency_regression_pct": 10.0,
            "max_error_rate_delta": 0.01,
            "min_health_score": 0.95,
        },
        "public_private_airlock": {
            "private_repos": ["acme/internal-vault"],
            "public_artifacts": {
                "release_notes": "Autonomous release train converged cleanly.",
                "artifact_url": "https://example.invalid/releases/2.4.0",
            },
        },
    }


class TestStage1MicroReleaseTrigger:
    def test_pass_on_commit_threshold(self) -> None:
        receipt = verify_micro_release_trigger(
            {
                "commit_count": 3,
                "min_commits": 3,
                "age_minutes": 5.0,
                "max_age_minutes": 60.0,
                "main_ci_green": True,
            }
        )
        assert receipt.passed is True
        assert receipt.stage == "micro_release_trigger"
        assert receipt.failure_reasons == []

    def test_pass_on_age_threshold(self) -> None:
        receipt = verify_micro_release_trigger(
            {
                "commit_count": 0,
                "min_commits": 5,
                "age_minutes": 60.0,
                "max_age_minutes": 60.0,
                "main_ci_green": True,
            }
        )
        assert receipt.passed is True

    def test_fail_on_low_commits_and_age(self) -> None:
        receipt = verify_micro_release_trigger(
            {
                "commit_count": 1,
                "min_commits": 3,
                "age_minutes": 10.0,
                "max_age_minutes": 60.0,
                "main_ci_green": True,
            }
        )
        assert receipt.passed is False
        assert any("threshold" in r for r in receipt.failure_reasons)

    def test_fail_on_red_ci(self) -> None:
        receipt = verify_micro_release_trigger(
            {
                "commit_count": 5,
                "min_commits": 1,
                "age_minutes": 10.0,
                "max_age_minutes": 60.0,
                "main_ci_green": False,
            }
        )
        assert receipt.passed is False
        assert any("CI" in r for r in receipt.failure_reasons)


class TestStage2BuildParity3OS:
    def test_pass_all_platforms(self) -> None:
        spec = _valid_spec()["build_parity_3os"]
        receipt = verify_3os_build_parity(spec)
        assert receipt.passed is True
        assert receipt.stage == "build_parity_3os"

    def test_fail_missing_platform(self) -> None:
        spec = copy.deepcopy(_valid_spec()["build_parity_3os"])
        del spec["platforms"]["macos"]
        receipt = verify_3os_build_parity(spec)
        assert receipt.passed is False
        assert any("macos" in r for r in receipt.failure_reasons)

    def test_fail_invalid_checksum(self) -> None:
        spec = copy.deepcopy(_valid_spec()["build_parity_3os"])
        spec["platforms"]["linux"]["wheel_sha256"] = "not-a-valid-sha256"
        receipt = verify_3os_build_parity(spec)
        assert receipt.passed is False
        assert any("wheel_sha256" in r for r in receipt.failure_reasons)

    def test_fail_version_mismatch(self) -> None:
        spec = copy.deepcopy(_valid_spec()["build_parity_3os"])
        spec["platforms"]["windows"]["version"] = "2.3.9"
        receipt = verify_3os_build_parity(spec)
        assert receipt.passed is False
        assert any("mismatch" in r for r in receipt.failure_reasons)


class TestStage3HostSelfUpgrade:
    def test_pass(self) -> None:
        receipt = verify_host_self_upgrade(_valid_spec()["host_self_upgrade"])
        assert receipt.passed is True
        assert receipt.stage == "host_self_upgrade"

    def test_fail_version_mismatch(self) -> None:
        spec = copy.deepcopy(_valid_spec()["host_self_upgrade"])
        spec["installed_version"] = "2.3.8"
        receipt = verify_host_self_upgrade(spec)
        assert receipt.passed is False
        assert any("mismatch" in r for r in receipt.failure_reasons)

    def test_fail_canary_failure(self) -> None:
        spec = copy.deepcopy(_valid_spec()["host_self_upgrade"])
        spec["import_canary_passed"] = False
        spec["import_canary_error"] = "ImportError: missing symbol"
        receipt = verify_host_self_upgrade(spec)
        assert receipt.passed is False
        assert any("canary" in r for r in receipt.failure_reasons)


class TestStage4DownstreamSyncConvergence:
    def test_pass_with_64_repos_no_invented_cap(self) -> None:
        spec = _valid_spec(repo_count=64)["downstream_sync_convergence"]
        receipt = verify_downstream_sync_convergence(spec)
        assert receipt.passed is True
        assert receipt.details["total_repos"] == 64
        assert receipt.details["synced_count"] == 64
        assert receipt.details["drifted_repos"] == []

    def test_fail_when_any_repo_drifts(self) -> None:
        spec = copy.deepcopy(_valid_spec(repo_count=64)["downstream_sync_convergence"])
        spec["repos"][50]["synced"] = False
        spec["repos"][50]["version"] = "2.3.9"
        receipt = verify_downstream_sync_convergence(spec)
        assert receipt.passed is False
        assert receipt.details["total_repos"] == 64
        assert receipt.details["synced_count"] == 63
        assert len(receipt.details["drifted_repos"]) == 1

    def test_fail_when_empty(self) -> None:
        receipt = verify_downstream_sync_convergence({"target_version": "2.4.0", "repos": []})
        assert receipt.passed is False
        assert any("no downstream repositories" in r for r in receipt.failure_reasons)


class TestStage5LiveTelemetryNonRegression:
    def test_pass(self) -> None:
        receipt = verify_live_telemetry_non_regression(
            _valid_spec()["live_telemetry_non_regression"]
        )
        assert receipt.passed is True
        assert receipt.stage == "live_telemetry_non_regression"

    def test_fail_latency_regression(self) -> None:
        spec = copy.deepcopy(_valid_spec()["live_telemetry_non_regression"])
        spec["candidate"]["latency_p95_ms"] = 200.0
        receipt = verify_live_telemetry_non_regression(spec)
        assert receipt.passed is False
        assert any("latency" in r for r in receipt.failure_reasons)

    def test_fail_error_rate_regression(self) -> None:
        spec = copy.deepcopy(_valid_spec()["live_telemetry_non_regression"])
        spec["candidate"]["error_rate"] = 0.05
        receipt = verify_live_telemetry_non_regression(spec)
        assert receipt.passed is False
        assert any("error rate" in r for r in receipt.failure_reasons)

    def test_fail_health_score_regression(self) -> None:
        spec = copy.deepcopy(_valid_spec()["live_telemetry_non_regression"])
        spec["candidate"]["health_score"] = 0.80
        receipt = verify_live_telemetry_non_regression(spec)
        assert receipt.passed is False
        assert any("health score" in r for r in receipt.failure_reasons)


class TestStage6PublicPrivateAirlock:
    def test_pass_clean_artifacts(self) -> None:
        receipt = verify_public_private_airlock(_valid_spec()["public_private_airlock"])
        assert receipt.passed is True
        assert receipt.airlock_violation is False

    def test_fail_on_posix_user_path(self) -> None:
        leaked_path = "/ho" + "me/" + "synthetic_user/secret.txt"
        spec = {
            "private_repos": [],
            "public_artifacts": {"log": f"read from {leaked_path}"},
        }
        receipt = verify_public_private_airlock(spec)
        assert receipt.passed is False
        assert receipt.airlock_violation is True
        assert any("posix_user_path" in r for r in receipt.failure_reasons)

    def test_fail_on_horcrux_leak(self) -> None:
        horcrux_ref = ".op" + "s/" + "hor" + "crux/state.json"
        spec = {
            "private_repos": [],
            "public_artifacts": {"trace": horcrux_ref},
        }
        receipt = verify_public_private_airlock(spec)
        assert receipt.passed is False
        assert receipt.airlock_violation is True
        assert any("horcrux_path" in r for r in receipt.failure_reasons)

    def test_fail_on_api_key_pattern(self) -> None:
        synthetic_key = "sk" + "-" + "A" * 24
        spec = {
            "private_repos": [],
            "public_artifacts": {"env": f"TOKEN={synthetic_key}"},
        }
        receipt = verify_public_private_airlock(spec)
        assert receipt.passed is False
        assert receipt.airlock_violation is True
        assert any("api_key_sk" in r for r in receipt.failure_reasons)

    def test_fail_on_private_repo_leak(self) -> None:
        spec = {
            "private_repos": ["acme/internal-vault"],
            "public_artifacts": {"note": "synced with acme/internal-vault"},
        }
        receipt = verify_public_private_airlock(spec)
        assert receipt.passed is False
        assert receipt.airlock_violation is True
        assert any("private_repo:acme/internal-vault" in r for r in receipt.failure_reasons)


class TestProofSealingAndRollback:
    def test_deterministic_seal_and_tamper_detection(self) -> None:
        report = verify_autonomous_convergence(_valid_spec())
        assert report.passed is True
        assert report.rollback_required is False
        assert report.airlock_violated is False
        assert [r.stage for r in report.stage_receipts] == list(STAGE_ORDER)
        assert verify_proof_bundle(report) is True

        bundle = seal_proof_bundle(report)
        assert verify_proof_bundle(bundle) is True
        assert bundle["proof_sha256"] == compute_proof_sha256(bundle)

        # Canonical JSON stability
        assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})

        # Tampering with any field invalidates verification
        tampered = copy.deepcopy(bundle)
        tampered["release_version"] = "9.9.9"
        assert verify_proof_bundle(tampered) is False

        # Invalid digest format fails closed
        bad_digest = copy.deepcopy(bundle)
        bad_digest["proof_sha256"] = "deadbeef"
        assert verify_proof_bundle(bad_digest) is False

        # Round-trip serialization preserves validity
        restored = ConvergenceProofReport.from_dict(bundle)
        assert verify_proof_bundle(restored) is True

    def test_rollback_receipt_on_stage_failure(self) -> None:
        spec = _valid_spec()
        spec["host_self_upgrade"]["import_canary_passed"] = False
        report = verify_autonomous_convergence(spec)
        assert report.passed is False
        assert report.rollback_required is True
        assert report.airlock_violated is False
        assert isinstance(report.rollback_receipt, RollbackReceipt)
        assert report.rollback_receipt.required is True
        assert report.rollback_receipt.target_version == "2.3.9"
        assert report.rollback_receipt.recommended_action == "rollback_to_previous_version"
        assert "host_self_upgrade" in report.rollback_receipt.failed_stages
        assert verify_proof_bundle(report) is True


class TestLiveEntrypoints:
    def test_autopilot_engine_run_convergence_proof(self) -> None:
        engine = AutopilotEngine(dry_run=True)
        report = engine.run_convergence_proof(_valid_spec(repo_count=64))
        assert report["passed"] is True
        assert verify_proof_bundle(report) is True

    def test_cli_main_pass(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        spec_file = tmp_path / "spec.json"
        out_file = tmp_path / "proof.json"
        spec_file.write_text(json.dumps(_valid_spec(repo_count=64)), encoding="utf-8")

        rc = autopilot_main(
            [
                "convergence-proof",
                "--spec",
                str(spec_file),
                "--output",
                str(out_file),
                "--pretty",
            ]
        )
        assert rc == EXIT_PASS
        captured = json.loads(capsys.readouterr().out)
        assert captured["passed"] is True
        assert verify_proof_bundle(captured) is True
        written = json.loads(out_file.read_text(encoding="utf-8"))
        assert verify_proof_bundle(written) is True

    def test_cli_main_fail(self, capsys: pytest.CaptureFixture[str]) -> None:
        spec = _valid_spec()
        spec["micro_release_trigger"]["main_ci_green"] = False
        rc = autopilot_main(["convergence-proof", "--spec-json", json.dumps(spec)])
        assert rc == EXIT_FAIL
        captured = json.loads(capsys.readouterr().out)
        assert captured["passed"] is False
        assert captured["rollback_required"] is True
        assert verify_proof_bundle(captured) is True

    def test_cli_main_airlock_violation_exit_code_2(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        spec = _valid_spec()
        synthetic_key = "sk" + "-" + "B" * 24
        spec["public_private_airlock"]["public_artifacts"]["leaked"] = synthetic_key
        rc = autopilot_main(["convergence-proof", "--spec-json", json.dumps(spec)])
        assert rc == EXIT_AIRLOCK_VIOLATION
        captured = json.loads(capsys.readouterr().out)
        assert captured["passed"] is False
        assert captured["airlock_violated"] is True
        assert captured["rollback_receipt"]["recommended_action"] == "halt_publish_and_quarantine"
        assert verify_proof_bundle(captured) is True
