"""Behavioral tests for the 4-ecosystem polyglot holdout crucible harness (#2114)."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.polyglot_crucibles.fixtures import (  # noqa: E402
    ECOSYSTEM_NAMES,
    materialize_all_sandboxes,
    materialize_python_sandbox,
)
from benchmarks.polyglot_crucibles.harness import (  # noqa: E402
    EVIDENCE_LIVE_CLI_VERIFIED,
    EVIDENCE_TOOLCHAIN_UNAVAILABLE,
    PolyglotCrucibleHarness,
    verify_receipt_chain,
)


def test_materialize_all_four_ecosystems_and_seed_determinism(tmp_path: Path) -> None:
    run_a = materialize_all_sandboxes(tmp_path / "a", seed=1337, init_git=False)
    run_b = materialize_all_sandboxes(tmp_path / "b", seed=1337, init_git=False)
    run_c = materialize_all_sandboxes(tmp_path / "c", seed=9001, init_git=False)

    assert set(ECOSYSTEM_NAMES).issubset(run_a)
    for eco in ECOSYSTEM_NAMES:
        sb_a = run_a[eco]
        sb_b = run_b[eco]
        assert sb_a.root_dir.is_dir()
        assert (sb_a.root_dir / sb_a.slop_file).is_file()
        for rel in sb_a.buggy_files:
            file_a = (sb_a.root_dir / rel).read_text(encoding="utf-8")
            file_b = (sb_b.root_dir / rel).read_text(encoding="utf-8")
            assert file_a == file_b, f"seed determinism failed for {eco}/{rel}"

    # Different seeds should vary generated content across at least one ecosystem.
    diffs = [
        (run_a[eco].root_dir / run_a[eco].slop_file).read_text(encoding="utf-8")
        != (run_c[eco].root_dir / run_c[eco].slop_file).read_text(encoding="utf-8")
        for eco in ECOSYSTEM_NAMES
    ]
    assert any(diffs)


def test_python_crucible_live_cli_and_bugfix_lifecycle(tmp_path: Path) -> None:
    harness = PolyglotCrucibleHarness(extra_env={"JEV_API_KEY": ""})
    report = harness.run(
        ecosystems=("python",),
        seed=42,
        work_dir=tmp_path,
        concurrency=1,
    )

    assert report.jev_configured is False
    assert len(report.summaries) == 1
    summary = report.summaries[0]

    assert summary.ecosystem == "python"
    assert summary.cli_tasks_passed == 4
    assert summary.cli_tasks_total == 4
    assert summary.bugfix_verified is True
    assert summary.evidence_class == EVIDENCE_LIVE_CLI_VERIFIED
    assert summary.toolchain_status == "available"
    assert verify_receipt_chain(summary.receipts, summary.chain_sha256) is True

    by_task = {r.task_name: r for r in summary.receipts}
    assert by_task["init"].passed is True
    assert by_task["exorcise"].passed is True
    assert by_task["architect"].passed is True
    assert by_task["status"].passed is True
    # Pre-fix test must have failed (exit_code != 0) to prove the bug was real.
    assert by_task["bugfix_preflight"].exit_code != 0
    assert by_task["bugfix_preflight"].passed is True
    assert by_task["bugfix_patch"].passed is True
    assert by_task["bugfix_postflight"].exit_code == 0
    assert by_task["bugfix_postflight"].passed is True


def test_all_four_ecosystems_real_cli_execution_and_honest_toolchain_status(
    tmp_path: Path,
) -> None:
    harness = PolyglotCrucibleHarness(extra_env={"JEV_API_KEY": ""})
    report = harness.run(
        ecosystems=ECOSYSTEM_NAMES,
        seed=7,
        work_dir=tmp_path,
        concurrency=4,
    )

    assert report.ecosystems == ECOSYSTEM_NAMES
    assert len(report.summaries) == 4
    for summary in report.summaries:
        assert summary.cli_tasks_passed == 4
        assert summary.cli_tasks_total == 4
        assert verify_receipt_chain(summary.receipts, summary.chain_sha256) is True
        if summary.toolchain_status == "available":
            assert summary.bugfix_verified is True
            assert summary.evidence_class == EVIDENCE_LIVE_CLI_VERIFIED
        else:
            assert summary.toolchain_status == "toolchain_unavailable"
            assert summary.bugfix_verified is False
            assert summary.evidence_class == EVIDENCE_TOOLCHAIN_UNAVAILABLE


def test_receipt_chain_detects_tampering(tmp_path: Path) -> None:
    harness = PolyglotCrucibleHarness(extra_env={"JEV_API_KEY": ""})
    sandbox = materialize_python_sandbox(tmp_path, seed=11)
    summary = harness.run_ecosystem(sandbox, run_bugfix=False)
    assert verify_receipt_chain(summary.receipts, summary.chain_sha256) is True

    tampered = list(summary.receipts)
    tampered[0] = replace(tampered[0], exit_code=99)
    assert verify_receipt_chain(tampered, summary.chain_sha256) is False


def test_missing_toolchain_binary_reports_toolchain_unavailable_never_fake_pass(
    tmp_path: Path,
) -> None:
    harness = PolyglotCrucibleHarness(extra_env={"JEV_API_KEY": ""})
    sandbox = materialize_python_sandbox(tmp_path, seed=19)
    missing_binary_sandbox = replace(
        sandbox,
        required_binary="nonexistent_toolchain_binary_xyz_9999",
        test_command=("nonexistent_toolchain_binary_xyz_9999", "--test"),
    )
    summary = harness.run_ecosystem(missing_binary_sandbox, run_bugfix=True)

    assert summary.cli_tasks_passed == 4
    assert summary.toolchain_status == "toolchain_unavailable"
    assert summary.bugfix_verified is False
    assert summary.evidence_class == EVIDENCE_TOOLCHAIN_UNAVAILABLE
    assert verify_receipt_chain(summary.receipts, summary.chain_sha256) is True


def test_cli_module_entrypoint_writes_valid_json_report(tmp_path: Path) -> None:
    out_file = tmp_path / "crucible_report.json"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.polyglot_crucibles.harness",
            "--ecosystems",
            "python",
            "--seed",
            "42",
            "--output",
            str(out_file),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["schema_version"] == "1.0"
    assert data["seed"] == 42
    assert data["ecosystems"] == ["python"]
    assert data["summaries"][0]["bugfix_verified"] is True
