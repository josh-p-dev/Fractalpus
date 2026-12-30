"""Behavioral tests for P60 fleet coordinator, cross-project handoff airlock, and post-release convergence verifier."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.fleet.cross_project_handoff import (
    BucketAAirlockError,
    CrossProjectHandoffRelay,
    HandoffIntegrityError,
    HandoffPackage,
    package_handoff,
    verify_handoff_package,
)
from fractalpus.fleet.fleet_coordinator import (
    plan,
    propagate_micro_release,
    status,
)
from fractalpus.fleet.fleet_manifest import FleetManifest, FleetRepo
from fractalpus.fleet.release_post_verifier import (
    FleetConvergenceReceipt,
    ReleasePostVerifier,
    RepoConvergenceResult,
    verify_fleet_convergence,
)


def _join(*parts: str) -> str:
    return "".join(parts)


def _synth_ghp_token() -> str:
    return _join("ghp", "_", "A1b2C3d4E5", "f6G7h8I9j0", "K1l2")


def _synth_sk_token() -> str:
    return _join("sk", "-", "proj", "9876", "5432", "10ab", "cdef")


def _synth_win_user_path() -> str:
    return _join("C:", "\\", "Use", "rs", "\\", "alice", "\\", "secret.txt")


def _synth_posix_home_path() -> str:
    return _join("/", "ho", "me", "/", "alice", "/", "notes.md")


def _synth_env_filename() -> str:
    return _join(".", "en", "v", ".", "prod", "uction")


def _synth_ops_dir() -> str:
    return _join(".", "op", "s", "/", "state.json")


def _synth_ops_capture() -> str:
    return _join(".", "op", "s", "/", "captures", "/", "frame01.png")


def _synth_cul_capture_png() -> str:
    return _join("screen", ".", "cul", "-", "capture", ".", "png")


def _synth_cul_capture_mp4() -> str:
    return _join("clip", ".", "cul", "-", "capture", ".", "mp4")


def _synth_internal_only() -> str:
    return _join("artifacts", "/", "internal", "-", "only", "-", "report.md")


def _make_manifest(*repos: FleetRepo, name: str = "p60-fleet") -> FleetManifest:
    return FleetManifest(name=name, repos=tuple(repos))


class TestCrossProjectHandoffIntegrityAndAirlock:
    """Tests for HandoffPackage integrity, tamper detection, and Bucket-A airlock."""

    def test_package_handoff_round_trip_memory_and_file(self, tmp_path: Path) -> None:
        out_file = tmp_path / "handoff" / "pkg.json"
        pkg = package_handoff(
            source_repo="fractalpus-core",
            target_repo="downstream-app",
            release_tag="v1.4.2",
            expected_version="1.4.2",
            source_visibility="public",
            target_visibility="public",
            artifacts=["dist/release.whl", "docs/changelog.md"],
            context_payload={"notes": "clean public release"},
            package_id="pkg-clean-001",
            envelope_id="env-001",
            correlation_id="corr-001",
            output_path=out_file,
        )

        assert isinstance(pkg, HandoffPackage)
        assert out_file.is_file()
        assert len(pkg.content_sha256) == 64

        verified_obj = verify_handoff_package(
            pkg,
            expected_version="1.4.2",
            expected_release_tag="v1.4.2",
        )
        assert verified_obj.package_id == "pkg-clean-001"
        assert verified_obj.content_sha256 == pkg.content_sha256

        verified_file = verify_handoff_package(
            out_file,
            expected_version="1.4.2",
            expected_release_tag="v1.4.2",
        )
        assert verified_file.expected_version == "1.4.2"
        assert verified_file.release_tag == "v1.4.2"
        assert verified_file.artifacts == ["dist/release.whl", "docs/changelog.md"]

        parsed_json = HandoffPackage.from_json(pkg.to_json())
        assert verify_handoff_package(parsed_json).content_sha256 == pkg.content_sha256

    def test_relay_package_and_verify_round_trip(self, tmp_path: Path) -> None:
        relay = CrossProjectHandoffRelay()
        out_file = tmp_path / "relay_pkg.json"
        pkg = relay.package_handoff(
            source_repo="core-priv",
            target_repo="worker-priv",
            release_tag="v2.0.1",
            expected_version="2.0.1",
            source_visibility="private",
            target_visibility="private",
            context_payload={"stage": "canary"},
            output_path=out_file,
        )
        verified = relay.verify_handoff_package(
            out_file,
            expected_version="2.0.1",
            expected_release_tag="v2.0.1",
        )
        assert verified.package_id == pkg.package_id
        assert verified.context_payload == {"stage": "canary"}

    def test_tamper_detection_raises_integrity_error(self, tmp_path: Path) -> None:
        out_file = tmp_path / "tampered.json"
        pkg = package_handoff(
            source_repo="src",
            target_repo="dst",
            release_tag="v1.0.0",
            expected_version="1.0.0",
            source_visibility="public",
            target_visibility="public",
            output_path=out_file,
        )

        # Mutate payload field without updating digest.
        tampered_dict = pkg.to_dict()
        tampered_dict["expected_version"] = "9.9.9"
        with pytest.raises(HandoffIntegrityError) as exc_info:
            verify_handoff_package(tampered_dict)
        assert any(v.rule_id == "DIGEST_MISMATCH" for v in exc_info.value.violations)

        # Mutate digest on disk.
        tampered_on_disk = json.loads(out_file.read_text(encoding="utf-8"))
        tampered_on_disk["content_sha256"] = "0" * 64
        out_file.write_text(json.dumps(tampered_on_disk), encoding="utf-8")
        with pytest.raises(HandoffIntegrityError) as exc_info:
            verify_handoff_package(out_file)
        assert any(v.rule_id == "DIGEST_MISMATCH" for v in exc_info.value.violations)

        # Wrong schema version.
        bad_schema = pkg.to_dict()
        bad_schema["schema_version"] = "99.0"
        with pytest.raises(HandoffIntegrityError) as exc_info:
            verify_handoff_package(bad_schema)
        assert any(v.rule_id == "SCHEMA_VERSION_MISMATCH" for v in exc_info.value.violations)

        # Version and release tag mismatch against caller expectations.
        with pytest.raises(HandoffIntegrityError) as exc_info:
            verify_handoff_package(pkg, expected_version="1.0.1")
        assert any(v.rule_id == "VERSION_MISMATCH" for v in exc_info.value.violations)

        with pytest.raises(HandoffIntegrityError) as exc_info:
            verify_handoff_package(pkg, expected_release_tag="v1.0.1")
        assert any(v.rule_id == "RELEASE_TAG_MISMATCH" for v in exc_info.value.violations)

        # Malformed JSON file.
        corrupt_file = tmp_path / "corrupt.json"
        corrupt_file.write_text("{not-valid-json", encoding="utf-8")
        with pytest.raises(HandoffIntegrityError) as exc_info:
            verify_handoff_package(corrupt_file)
        assert any(v.rule_id == "INVALID_JSON" for v in exc_info.value.violations)

    @pytest.mark.parametrize(
        ("artifact_factory", "expected_rule"),
        [
            (_synth_ops_dir, "PUBLIC_AIRGAP_OPS_PATH"),
            (_synth_ops_capture, "AIRGAP_OPS_CAPTURES"),
            (_synth_cul_capture_png, "AIRGAP_CUL_CAPTURE"),
            (_synth_cul_capture_mp4, "AIRGAP_CUL_CAPTURE"),
            (_synth_internal_only, "PUBLIC_AIRGAP_INTERNAL_ONLY"),
        ],
    )
    def test_public_target_blocks_internal_and_capture_artifacts(
        self,
        tmp_path: Path,
        artifact_factory: Any,
        expected_rule: str,
    ) -> None:
        out_file = tmp_path / "blocked.json"
        artifact = artifact_factory()
        with pytest.raises(BucketAAirlockError) as exc_info:
            package_handoff(
                source_repo="public-src",
                target_repo="public-dst",
                release_tag="v1.2.3",
                expected_version="1.2.3",
                source_visibility="public",
                target_visibility="public",
                artifacts=[artifact],
                output_path=out_file,
            )
        assert any(v.rule_id == expected_rule for v in exc_info.value.violations)
        assert not out_file.exists()

    def test_private_to_public_visibility_crossing_blocked(self, tmp_path: Path) -> None:
        out_file = tmp_path / "cross.json"
        with pytest.raises(BucketAAirlockError) as exc_info:
            package_handoff(
                source_repo="private-core",
                target_repo="public-mirror",
                release_tag="v1.2.3",
                expected_version="1.2.3",
                source_visibility="private",
                target_visibility="public",
                output_path=out_file,
            )
        assert any(v.rule_id == "AIRGAP_PRIVATE_TO_PUBLIC" for v in exc_info.value.violations)
        assert not out_file.exists()

    @pytest.mark.parametrize("visibility", ["private", "public"])
    @pytest.mark.parametrize(
        ("value_factory", "expected_rule"),
        [
            (_synth_ghp_token, "SECRET_GHP"),
            (_synth_sk_token, "SECRET_SK"),
            (_synth_win_user_path, "LOCAL_PATH_WINDOWS_USERS"),
            (_synth_posix_home_path, "LOCAL_PATH_POSIX_USERS"),
            (_synth_env_filename, "AIRGAP_ENV_FILE"),
            (_synth_ops_capture, "AIRGAP_OPS_CAPTURES"),
            (_synth_cul_capture_png, "AIRGAP_CUL_CAPTURE"),
        ],
    )
    def test_synthetic_secrets_and_local_paths_blocked_across_visibilities(
        self,
        tmp_path: Path,
        visibility: str,
        value_factory: Any,
        expected_rule: str,
    ) -> None:
        out_file = tmp_path / f"blocked_{visibility}_{expected_rule}.json"
        bad_value = value_factory()
        with pytest.raises(BucketAAirlockError) as exc_info:
            package_handoff(
                source_repo="src-repo",
                target_repo="dst-repo",
                release_tag="v3.0.0",
                expected_version="3.0.0",
                source_visibility=visibility,
                target_visibility=visibility,
                context_payload={"note": bad_value},
                output_path=out_file,
            )
        assert any(v.rule_id == expected_rule for v in exc_info.value.violations)
        assert bad_value not in str(exc_info.value)
        assert not out_file.exists()


class TestPostReleaseConvergenceVerifier:
    """Tests for ReleasePostVerifier.verify_fleet_convergence and receipts."""

    def test_convergence_receipt_when_all_repos_match(self) -> None:
        repos = [
            FleetRepo(name="alpha", visibility="private"),
            FleetRepo(name="beta", visibility="private"),
        ]
        rollback_calls: list[tuple[str, str]] = []

        def probe(repo: FleetRepo) -> dict[str, Any]:
            return {"version": "1.5.0", "parity_ok": True}

        def rollback(repo: FleetRepo, reason: str) -> bool:
            rollback_calls.append((repo.name, reason))
            return True

        verifier = ReleasePostVerifier()
        receipt = verifier.verify_fleet_convergence(
            repos,
            expected_version="1.5.0",
            release_tag="v1.5.0",
            probe_fn=probe,
            rollback_fn=rollback,
        )

        assert isinstance(receipt, FleetConvergenceReceipt)
        assert receipt.converged is True
        assert receipt.rollback_triggered is False
        assert receipt.mismatched_repos == []
        assert rollback_calls == []
        assert all(isinstance(r, RepoConvergenceResult) and r.converged for r in receipt.repo_results)

        as_dict = receipt.to_dict()
        assert as_dict["converged"] is True
        assert as_dict["rollback_triggered"] is False
        assert as_dict["mismatched_repos"] == []
        assert as_dict["release_tag"] == "v1.5.0"
        assert as_dict["expected_version"] == "1.5.0"

        parsed = json.loads(receipt.to_json())
        assert parsed["converged"] is True
        assert parsed["rollback_triggered"] is False
        assert parsed["mismatched_repos"] == []
        assert [r["repo_name"] for r in parsed["repo_results"]] == ["alpha", "beta"]

    def test_mismatch_and_parity_failure_trigger_rollback_only_for_bad_repos(self) -> None:
        repos = [
            {"name": "good-repo"},
            {"name": "stale-repo"},
            {"name": "parity-fail-repo"},
            {"name": "exploding-repo"},
        ]
        rollback_calls: list[tuple[str, str]] = []

        def probe(repo: dict[str, Any]) -> dict[str, Any] | str:
            name = repo["name"]
            if name == "good-repo":
                return "2.1.0"
            if name == "stale-repo":
                return {"version": "2.0.9", "parity_ok": True}
            if name == "parity-fail-repo":
                return {"actual_version": "2.1.0", "parity_ok": False, "error": "schema drift"}
            raise RuntimeError("endpoint unreachable")

        def rollback(repo: dict[str, Any], reason: str) -> dict[str, Any]:
            rollback_calls.append((repo["name"], reason))
            if repo["name"] == "parity-fail-repo":
                raise RuntimeError("rollback hook failed")
            return {"ok": True}

        receipt = verify_fleet_convergence(
            repos,
            expected_version="2.1.0",
            release_tag="v2.1.0",
            probe_fn=probe,
            rollback_fn=rollback,
        )

        assert receipt.converged is False
        assert receipt.rollback_triggered is True
        assert receipt.mismatched_repos == ["stale-repo", "parity-fail-repo", "exploding-repo"]
        assert [name for name, _ in rollback_calls] == [
            "stale-repo",
            "parity-fail-repo",
            "exploding-repo",
        ]

        by_name = {r.repo_name: r for r in receipt.repo_results}
        assert by_name["good-repo"].converged is True
        assert by_name["good-repo"].rollback_triggered is False
        assert by_name["good-repo"].rollback_ok is None

        assert by_name["stale-repo"].version_matched is False
        assert by_name["stale-repo"].rollback_triggered is True
        assert by_name["stale-repo"].rollback_ok is True

        assert by_name["parity-fail-repo"].version_matched is True
        assert by_name["parity-fail-repo"].parity_ok is False
        assert by_name["parity-fail-repo"].rollback_triggered is True
        assert by_name["parity-fail-repo"].rollback_ok is False

        assert by_name["exploding-repo"].converged is False
        assert by_name["exploding-repo"].rollback_triggered is True
        assert by_name["exploding-repo"].rollback_ok is True


class TestPropagateMicroRelease:
    """End-to-end tests for propagate_micro_release."""

    def test_propagate_micro_release_converged(self, tmp_path: Path) -> None:
        manifest = _make_manifest(
            FleetRepo(name="core", visibility="private"),
            FleetRepo(name="edge", visibility="private", depends_on=("core",)),
        )
        state_file = tmp_path / "state.json"
        propagated_order: list[str] = []

        result = propagate_micro_release(
            manifest,
            release_tag="v1.8.0",
            expected_version="1.8.0",
            source_repo="hub",
            source_visibility="private",
            lane_runner=lambda repo, _tokens: (propagated_order.append(repo.name) or {"ok": True}),
            probe_fn=lambda repo: {"version": "1.8.0", "parity_ok": True},
            rollback_fn=lambda repo, reason: pytest.fail(f"unexpected rollback for {repo.name}: {reason}"),
            state_path=state_file,
        )

        assert result["ok"] is True
        assert result["converged"] is True
        assert result["rollback_triggered"] is False
        assert result["mismatched_repos"] == []
        assert propagated_order == ["core", "edge"]
        assert result["convergence_receipt"]["converged"] is True
        assert len(result["handoffs"]) == 2
        assert state_file.is_file()
        persisted = json.loads(state_file.read_text(encoding="utf-8"))
        assert persisted["converged"] is True
        assert persisted["rollback_triggered"] is False

    def test_propagate_micro_release_triggers_rollback_on_mismatch(self, tmp_path: Path) -> None:
        manifest = _make_manifest(
            FleetRepo(name="core", visibility="private"),
            FleetRepo(name="edge", visibility="private", depends_on=("core",)),
        )
        state_file = tmp_path / "mismatch_state.json"
        rolled_back: list[tuple[str, str]] = []

        def probe(repo: FleetRepo) -> dict[str, Any]:
            if repo.name == "edge":
                return {"version": "1.7.9", "parity_ok": True}
            return {"version": "1.8.0", "parity_ok": True}

        def rollback(repo: FleetRepo, reason: str) -> bool:
            rolled_back.append((repo.name, reason))
            return True

        result = propagate_micro_release(
            manifest,
            release_tag="v1.8.0",
            expected_version="1.8.0",
            source_repo="hub",
            source_visibility="private",
            lane_runner=lambda _repo, _tokens: {"ok": True},
            probe_fn=probe,
            rollback_fn=rollback,
            state_path=state_file,
        )

        assert result["ok"] is False
        assert result["converged"] is False
        assert result["rollback_triggered"] is True
        assert result["mismatched_repos"] == ["edge"]
        assert [name for name, _ in rolled_back] == ["edge"]
        assert "1.7.9" in rolled_back[0][1]
        assert result["convergence_receipt"]["rollback_triggered"] is True
        assert result["convergence_receipt"]["mismatched_repos"] == ["edge"]
        assert state_file.is_file()

    def test_propagate_micro_release_fails_closed_on_airlock_violation(self) -> None:
        manifest = _make_manifest(FleetRepo(name="svc", visibility="private"))
        lane_called = False
        probe_called = False

        def lane_runner(_repo: FleetRepo, _tokens: dict[str, int]) -> bool:
            nonlocal lane_called
            lane_called = True
            return True

        def probe_fn(_repo: FleetRepo) -> str:
            nonlocal probe_called
            probe_called = True
            return "1.0.0"

        with pytest.raises(BucketAAirlockError):
            propagate_micro_release(
                manifest,
                release_tag="v1.0.0",
                expected_version="1.0.0",
                source_repo="hub",
                source_visibility="private",
                context_payload={"leaked": _synth_ghp_token()},
                lane_runner=lane_runner,
                probe_fn=probe_fn,
            )

        assert lane_called is False
        assert probe_called is False

    def test_propagate_micro_release_invokes_rollback_wave_without_rollback_fn(
        self,
        tmp_path: Path,
    ) -> None:
        marker = tmp_path / "rb_invoked.txt"
        rb_cmd = (
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('ok', encoding='utf-8')",
        )
        manifest = _make_manifest(
            FleetRepo(name="svc", visibility="private", rollback_command=rb_cmd),
        )
        state_file = tmp_path / "wave_rb_state.json"

        result = propagate_micro_release(
            manifest,
            release_tag="v1.9.0",
            expected_version="1.9.0",
            source_repo="hub",
            source_visibility="private",
            probe_fn=lambda _repo: {"version": "1.8.0", "parity_ok": True},
            state_path=state_file,
        )

        assert result["ok"] is False
        assert result["converged"] is False
        assert result["rollback_triggered"] is True
        assert result["mismatched_repos"] == ["svc"]
        assert "rollback_wave" in result
        assert result["rollback_wave"]["ok"] is True
        assert marker.read_text(encoding="utf-8") == "ok"


class TestFleetCLIAndCoordinatorDispatch:
    """Live CLI entrypoint dispatch tests for fractalpus fleet."""

    def test_cli_fleet_plan_status_and_verify_json(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        manifest_path = tmp_path / "fleet.json"
        manifest_data = {
            "name": "cli-test-fleet",
            "repos": [
                {"name": "core", "visibility": "private", "status": "merged"},
                {"name": "worker", "visibility": "private", "depends_on": ["core"], "status": "pending"},
            ],
        }
        manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

        exit_plan = cli_main(["fleet", "plan", "--manifest", str(manifest_path), "--json"])
        assert exit_plan == 0
        plan_payload = json.loads(capsys.readouterr().out)
        assert plan_payload["ok"] is True
        assert plan_payload["name"] == "cli-test-fleet"
        assert plan_payload["repo_count"] == 2
        assert plan_payload["wave_count"] == 2
        assert plan_payload["waves"] == [["core"], ["worker"]]

        exit_status = cli_main(["fleet", "status", "--manifest", str(manifest_path), "--json"])
        assert exit_status == 0
        status_payload = json.loads(capsys.readouterr().out)
        assert status_payload["ok"] is True
        assert status_payload["repos"]["core"]["state"] == "merged"
        assert status_payload["repos"]["worker"]["state"] == "ready"

        exit_verify = cli_main(["fleet", "verify", "--manifest", str(manifest_path), "--json"])
        assert exit_verify == 0
        verify_payload = json.loads(capsys.readouterr().out)
        assert verify_payload["ok"] is True
        assert verify_payload["airgap_violations"] == []

        # Cross-check direct coordinator APIs agree with CLI output.
        manifest_obj = _make_manifest(
            FleetRepo(name="core", visibility="private", status="merged"),
            FleetRepo(name="worker", visibility="private", depends_on=("core",), status="pending"),
            name="cli-test-fleet",
        )
        assert plan(manifest_obj)["waves"] == plan_payload["waves"]
        assert status(manifest_obj)["repos"]["worker"]["state"] == "ready"

    def test_cli_fleet_plan_blocks_airgap_violation_json(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        manifest_path = tmp_path / "airgap_fleet.json"
        manifest_data = {
            "name": "bad-fleet",
            "repos": [
                {"name": "secret-core", "visibility": "private"},
                {"name": "pub-app", "visibility": "public", "depends_on": ["secret-core"]},
            ],
        }
        manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

        exit_code = cli_main(["fleet", "plan", "--manifest", str(manifest_path), "--json"])
        assert exit_code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert len(payload["airgap_violations"]) >= 1
