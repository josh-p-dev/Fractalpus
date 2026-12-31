"""Behavioral tests for fail-closed fleet coordinator and release post-verifier hardening."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.fleet import fleet_coordinator
from fractalpus.fleet.fleet_manifest import FleetManifest, FleetManifestError, FleetRepo
from fractalpus.fleet.release_post_verifier import (
    ChecksumVerificationError,
    ReleasePostVerifier,
    _default_probe_repo,
    compute_sha256,
    resolve_expected_sha256,
    verify_fleet_convergence,
)


def _make_manifest(repos: tuple[FleetRepo, ...], name: str = "test-fleet") -> FleetManifest:
    return FleetManifest(name=name, repos=repos)


class TestFleetCoordinatorFailClosed:
    def test_status_rejects_malformed_json_state_file(self, tmp_path: Path) -> None:
        manifest = _make_manifest((FleetRepo(name="alpha", visibility="private", status="pending"),))
        state_file = tmp_path / "fleet_state.json"
        state_file.write_text("{not valid json", encoding="utf-8")

        with pytest.raises(FleetManifestError, match="Malformed fleet state file"):
            fleet_coordinator.status(manifest, state_path=state_file)

    def test_status_rejects_non_object_json_state_file(self, tmp_path: Path) -> None:
        manifest = _make_manifest((FleetRepo(name="alpha", visibility="private", status="pending"),))
        state_file = tmp_path / "fleet_state.json"
        state_file.write_text(json.dumps(["unexpected", "list"]), encoding="utf-8")

        with pytest.raises(FleetManifestError, match="expected JSON object"):
            fleet_coordinator.status(manifest, state_path=state_file)

    def test_status_handles_missing_state_file_cleanly(self, tmp_path: Path) -> None:
        manifest = _make_manifest((FleetRepo(name="alpha", visibility="private", status="pending"),))
        result = fleet_coordinator.status(manifest, state_path=tmp_path / "does_not_exist.json")
        assert result["ok"] is True
        assert result["repo_count"] == 1
        assert result["repos"]["alpha"]["state"] == "ready"

    def test_verify_detects_upstream_ordering_violation(self) -> None:
        manifest = _make_manifest(
            (
                FleetRepo(name="upstream", visibility="private", status="pending"),
                FleetRepo(
                    name="downstream",
                    visibility="private",
                    status="merged",
                    depends_on=("upstream",),
                ),
            )
        )
        receipt = fleet_coordinator.verify(manifest)
        assert receipt["ok"] is False
        assert len(receipt["ordering_violations"]) == 1
        assert receipt["ordering_violations"][0]["repo"] == "downstream"
        assert receipt["ordering_violations"][0]["dependency"] == "upstream"

    def test_plan_produces_deterministic_waves(self) -> None:
        manifest = _make_manifest(
            (
                FleetRepo(name="core", visibility="private", status="merged"),
                FleetRepo(
                    name="cli",
                    visibility="private",
                    status="pending",
                    depends_on=("core",),
                ),
            )
        )
        result = fleet_coordinator.plan(manifest, strict=True)
        assert result["ok"] is True
        assert result["waves"] == [["core"], ["cli"]]

    def test_run_supervised_subprocess_executes_command(self) -> None:
        rc, out, err, fenced = fleet_coordinator._run_supervised_subprocess(
            [sys.executable, "-c", "print('fleet-ok')"],
            cwd=None,
        )
        assert rc == 0
        assert out.strip() == "fleet-ok"
        assert err == ""
        assert fenced is False


class TestReleasePostVerifierFailClosed:
    def test_resolve_expected_sha256_fails_without_source(self) -> None:
        with pytest.raises(ChecksumVerificationError, match="No checksum source"):
            resolve_expected_sha256("pkg-1.0.0.whl")

    def test_verify_local_release_fails_closed_on_sha256_mismatch(self, tmp_path: Path) -> None:
        asset = tmp_path / "pkg-1.0.0.whl"
        asset.write_bytes(b"wheel-content")
        actual = compute_sha256(asset)
        wrong = "0" * 64 if actual != "0" * 64 else "1" * 64

        receipt = ReleasePostVerifier().verify_local_release(
            asset,
            release_tag="v1.0.0",
            expected_sha256=wrong,
        )
        assert receipt.checksum_verified is False
        assert receipt.venv_install_ok is False
        assert receipt.canary_ok is False
        assert receipt.overall_ok is False
        assert "SHA-256 mismatch" in receipt.error

    def test_verify_fleet_convergence_clean_pass(self) -> None:
        repos = [{"name": "alpha"}, {"name": "beta"}]
        receipt = verify_fleet_convergence(
            repos,
            expected_version="2.0.0",
            release_tag="v2.0.0",
            probe_fn=lambda _r: {"version": "2.0.0", "parity_ok": True, "exit_code": 0},
        )
        assert receipt.converged is True
        assert receipt.rollback_triggered is False
        assert receipt.mismatched_repos == []
        assert all(r.converged for r in receipt.repo_results)

    def test_verify_fleet_convergence_fails_on_empty_expected_version(self) -> None:
        receipt = verify_fleet_convergence(
            [{"name": "alpha"}],
            expected_version="   ",
            release_tag="v0",
            probe_fn=lambda _r: {"version": "", "parity_ok": True},
        )
        assert receipt.converged is False
        assert receipt.rollback_triggered is True
        assert receipt.mismatched_repos == ["alpha"]

    def test_verify_fleet_convergence_fails_on_nonzero_exit_code_even_with_parity_true(self) -> None:
        rolled_back: list[tuple[str, str]] = []

        def _rollback(repo: Any, reason: str) -> bool:
            rolled_back.append((repo["name"], reason))
            return True

        receipt = verify_fleet_convergence(
            [{"name": "alpha"}],
            expected_version="2.0.0",
            release_tag="v2.0.0",
            probe_fn=lambda _r: {"version": "2.0.0", "parity_ok": True, "exit_code": 2},
            rollback_fn=_rollback,
        )
        assert receipt.converged is False
        assert receipt.rollback_triggered is True
        assert receipt.mismatched_repos == ["alpha"]
        assert receipt.repo_results[0].parity_ok is False
        assert receipt.repo_results[0].rollback_ok is True
        assert len(rolled_back) == 1
        assert rolled_back[0][0] == "alpha"

    def test_verify_fleet_convergence_fails_on_version_mismatch(self) -> None:
        receipt = verify_fleet_convergence(
            [{"name": "alpha"}],
            expected_version="2.0.0",
            release_tag="v2.0.0",
            probe_fn=lambda _r: {"version": "1.9.9", "parity_ok": True},
        )
        assert receipt.converged is False
        assert receipt.rollback_triggered is True
        assert receipt.mismatched_repos == ["alpha"]
        assert receipt.repo_results[0].version_matched is False

    def test_default_probe_repo_fails_closed_on_nonzero_exit_with_json_parity_true(self) -> None:
        repo = {
            "name": "alpha",
            "probe_command": [
                sys.executable,
                "-c",
                "import json, sys; print(json.dumps({'version': '2.0.0', 'parity_ok': True})); sys.exit(1)",
            ],
        }
        result = _default_probe_repo(repo)
        assert result["exit_code"] == 1
        assert result["parity_ok"] is False
