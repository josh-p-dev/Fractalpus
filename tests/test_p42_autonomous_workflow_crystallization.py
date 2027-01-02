"""Tests for autonomous live trajectory -> SmartScript v2 workflow crystallization."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.smartscripts import graduation_pipeline as gp
from fractalpus.smartscripts import trajectory_cerebellum as tc

_PY_BIN = Path(sys.executable).name


def _make_fake_secret() -> str:
    parts = ("s", "k", "-", "test", "9876543210abcdef9876543210")
    return "".join(parts)


def _make_fake_win_home_path() -> str:
    parts = ("C", ":", "\\", "Us", "ers", "\\", "tester", "\\", "proj", "\\", "cfg.json")
    return "".join(parts)


def _make_fake_posix_home_path() -> str:
    return "/".join(["", "ho" + "me", "tester", "workspace", "input.txt"])


def _make_fake_mac_home_path() -> str:
    return "/".join(["", "Us" + "ers", "tester", "workspace", "notes.txt"])


def test_recurring_trajectory_crystallizes_replays_and_is_idempotent(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    ledger_path = tmp_path / "ledger.jsonl"

    steps = (
        f'{_PY_BIN} -c "print(101)"',
        f'{_PY_BIN} -c "print(202)"',
    )
    trajectories = [
        gp.LiveTrajectory(
            trajectory_id="traj-1",
            session_id="sess-a",
            steps=steps,
            verified=True,
            exit_codes=(0, 0),
        ),
        gp.LiveTrajectory(
            trajectory_id="traj-2",
            session_id="sess-b",
            steps=steps,
            verified=True,
            exit_codes=(0, 0),
        ),
        # Single-occurrence noise trajectory should not crystallize.
        gp.LiveTrajectory(
            trajectory_id="traj-noise",
            session_id="sess-c",
            steps=(f'{_PY_BIN} -c "print(999)"', f'{_PY_BIN} -c "print(888)"'),
            verified=True,
            exit_codes=(0, 0),
        ),
        # Unverified trajectory should be ignored.
        gp.LiveTrajectory(
            trajectory_id="traj-unverified",
            session_id="sess-d",
            steps=steps,
            verified=False,
            exit_codes=(0, 0),
        ),
    ]

    report = gp.crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
    )

    assert report.graduated_count == 1
    assert report.already_graduated_count == 0
    assert report.rejected_count == 0
    assert report.recurring_candidates == 1
    assert len(report.receipts) == 1

    receipt = report.receipts[0]
    assert receipt.status == "graduated"
    assert receipt.compiler_abi == "smartscripts.v2"
    assert receipt.cost_usd == 0.0
    assert receipt.shadow_passed is True
    assert receipt.determinism_verified is True
    assert receipt.occurrences == 2
    assert receipt.distinct_sessions == 2
    assert len(receipt.trajectory_sha256) == 64
    assert len(receipt.pack_sha256) == 64
    assert len(receipt.script_sha256) == 64
    assert receipt.scrub_report is not None
    assert receipt.scrub_report.clean is True
    assert receipt.scrub_report.leaks_remaining == 0

    script_path = Path(receipt.script_path)
    manifest_path = Path(receipt.manifest_path)
    assert script_path.is_file()
    assert manifest_path.is_file()

    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest_data.get("compiler_abi") == "smartscripts.v2"
    assert manifest_data.get("trajectory_sha256") == receipt.trajectory_sha256
    assert manifest_data.get("pack_sha256") == receipt.pack_sha256

    receipt_dict = receipt.to_dict()
    assert {
        "skill_id",
        "trajectory_sha256",
        "pack_sha256",
        "script_sha256",
        "status",
        "cost_usd",
        "shadow_passed",
        "determinism_verified",
        "scrub_report",
    }.issubset(receipt_dict.keys())
    assert receipt_dict["cost_usd"] == 0.0

    report_dict = report.to_dict()
    assert {
        "store_dir",
        "trajectories_analyzed",
        "recurring_candidates",
        "graduated_count",
        "already_graduated_count",
        "rejected_count",
        "receipts",
    }.issubset(report_dict.keys())

    # Live $0 replay of the graduated skill.
    replay = gp.replay_graduated_skill(
        receipt.skill_id,
        store_dir=store_dir,
        repo_root=repo_root,
        cwd=tmp_path,
        ledger_path=ledger_path,
    )
    assert replay.ok is True
    assert replay.exit_code == 0
    assert replay.cost_usd == 0.0

    # Idempotent re-crystallization returns already_graduated with the same pack_sha256.
    report_again = gp.crystallize_live_trajectories(
        trajectories[:2],
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
    )
    assert report_again.graduated_count == 0
    assert report_again.already_graduated_count == 1
    assert report_again.rejected_count == 0
    assert len(report_again.receipts) == 1
    receipt_again = report_again.receipts[0]
    assert receipt_again.status == "already_graduated"
    assert receipt_again.pack_sha256 == receipt.pack_sha256
    assert receipt_again.script_sha256 == receipt.script_sha256
    assert receipt_again.cost_usd == 0.0


def test_shadow_verification_rejects_failing_command(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)

    failing_steps = (
        f'{_PY_BIN} -c "print(1)"',
        f'{_PY_BIN} -c "import sys; sys.exit(3)"',
    )
    trajectories = [
        gp.LiveTrajectory("fail-1", "s1", failing_steps, verified=True, exit_codes=(0, 0)),
        gp.LiveTrajectory("fail-2", "s2", failing_steps, verified=True, exit_codes=(0, 0)),
    ]

    report = gp.crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
    )

    assert report.graduated_count == 0
    assert report.rejected_count == 1
    assert len(report.receipts) == 1
    receipt = report.receipts[0]
    assert receipt.status == "rejected_shadow_verify"
    assert receipt.shadow_passed is False
    assert not (store_dir / receipt.skill_id).exists()


def test_shadow_verification_rejects_nondeterministic_verifier(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)

    steps = (
        f'{_PY_BIN} -c "print(10)"',
        f'{_PY_BIN} -c "print(20)"',
    )
    trajectories = [
        gp.LiveTrajectory("nd-1", "s1", steps, verified=True, exit_codes=(0, 0)),
        gp.LiveTrajectory("nd-2", "s2", steps, verified=True, exit_codes=(0, 0)),
    ]

    def _failing_shadow_verifier(
        skill_id: str,
        *,
        store_dir: Path | str,
        expected_commands: Any,
        cwd: Path | str,
        timeout_sec: float = 30.0,
    ) -> gp.ShadowVerifyResult:
        return gp.ShadowVerifyResult(
            passed=False,
            skill_id=skill_id,
            version=1,
            script_sha256="0" * 64,
            live_exit_codes=[0, 0],
            shadow_exit_codes=[1],
            mismatches=["non-deterministic shadow run"],
            error="non-deterministic shadow run",
        )

    report = gp.crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
        shadow_verifier=_failing_shadow_verifier,
    )

    assert report.graduated_count == 0
    assert report.rejected_count == 1
    assert len(report.receipts) == 1
    receipt = report.receipts[0]
    assert receipt.status == "rejected_shadow_verify"
    assert receipt.shadow_passed is False
    assert not (store_dir / receipt.skill_id).exists()


def test_secret_and_machine_path_scrubbing_zero_leaks(tmp_path: Path) -> None:
    fake_secret = _make_fake_secret()
    fake_win = _make_fake_win_home_path()
    fake_posix = _make_fake_posix_home_path()
    fake_mac = _make_fake_mac_home_path()

    raw_text = f"token={fake_secret} win={fake_win} posix={fake_posix} mac={fake_mac}"
    scrubbed, direct_report = gp.scrub_trajectory_text(raw_text)
    assert direct_report.secrets_scrubbed >= 1
    assert direct_report.paths_scrubbed >= 3
    assert direct_report.leaks_remaining == 0
    assert direct_report.clean is True
    assert gp.verify_zero_leaks(scrubbed) == 0
    assert fake_secret not in scrubbed
    assert fake_win not in scrubbed
    assert fake_posix not in scrubbed
    assert fake_mac not in scrubbed

    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)

    # Commands pass sensitive values as inert argv arguments so scrubbed commands still run live.
    steps = (
        f'{_PY_BIN} -c "import sys; print(len(sys.argv))" {fake_secret} {fake_posix}',
        f'{_PY_BIN} -c "import sys; print(len(sys.argv))" {fake_win}',
    )
    trajectories = [
        gp.LiveTrajectory("scrub-1", "s1", steps, verified=True, exit_codes=(0, 0)),
        gp.LiveTrajectory("scrub-2", "s2", steps, verified=True, exit_codes=(0, 0)),
    ]

    report = gp.crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
    )

    assert report.graduated_count == 1
    receipt = report.receipts[0]
    assert receipt.status == "graduated"
    assert receipt.scrub_report is not None
    assert receipt.scrub_report.secrets_scrubbed >= 1
    assert receipt.scrub_report.paths_scrubbed >= 1
    assert receipt.scrub_report.leaks_remaining == 0
    assert receipt.scrub_report.clean is True

    script_text = Path(receipt.script_path).read_text(encoding="utf-8")
    manifest_text = Path(receipt.manifest_path).read_text(encoding="utf-8")
    assert gp.verify_zero_leaks(script_text) == 0
    assert gp.verify_zero_leaks(manifest_text) == 0
    for sensitive in (fake_secret, fake_win, fake_posix):
        assert sensitive not in script_text
        assert sensitive not in manifest_text


def test_trajectory_cerebellum_facade_crystallize_workflows(tmp_path: Path) -> None:
    expected_exports = {
        "CrystallizationReceipt",
        "CrystallizationReport",
        "LiveTrajectory",
        "ScrubReport",
        "compute_trajectory_sha256",
        "crystallize_cerebellum_workflows",
        "crystallize_live_trajectories",
        "normalize_trajectory_steps",
        "scrub_trajectory_steps",
        "scrub_trajectory_text",
        "verify_zero_leaks",
    }
    assert expected_exports.issubset(set(tc.__all__))

    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    ledger_path = tmp_path / "ledger.jsonl"

    steps = (
        f'{_PY_BIN} -c "print(42)"',
        f'{_PY_BIN} -c "print(84)"',
    )
    trajectories = [
        {
            "trajectory_id": "c-1",
            "session_id": "s1",
            "steps": list(steps),
            "verified": True,
            "exit_codes": [0, 0],
        },
        {
            "trajectory_id": "c-2",
            "session_id": "s2",
            "steps": list(steps),
            "verified": True,
            "exit_codes": [0, 0],
        },
    ]

    report = tc.crystallize_cerebellum_workflows(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
    )

    assert report.graduated_count == 1
    assert len(report.receipts) == 1
    receipt = report.receipts[0]
    assert receipt.status == "graduated"
    assert receipt.cost_usd == 0.0
    assert receipt.shadow_passed is True
    assert receipt.determinism_verified is True

    normalized_steps, _ = tc.normalize_trajectory_steps(steps, repo_root=repo_root)
    assert receipt.trajectory_sha256 == tc.compute_trajectory_sha256(normalized_steps)
