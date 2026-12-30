"""P63-3 behavioral tests for FeatureBench multi-commit harness and SWE-Lancer economic scorer."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from fractalpus.feature_bench.multi_commit_harness import (
    APIContractCheck,
    FeatureBenchSpec,
    build_demo_result,
    extract_git_archive,
    list_commit_range,
    run_feature_bench,
)
from fractalpus.feature_bench.swe_lancer_economic_scorer import (
    EconomicTaskRecord,
    build_leaderboard,
    classify_difficulty_tier,
    score_economic_records,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init")
    _git(root, "config", "user.name", "P63 Test")
    _git(root, "config", "user.email", "p63@example.invalid")
    return root


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _make_trajectory_repo(tmp_path: Path) -> tuple[Path, str, str, list[str]]:
    repo = _init_repo(tmp_path / "traj_repo")
    c1 = _commit(
        repo,
        {
            "mathlib.py": """
                def add(a: int, b: int) -> int:
                    return a + b
            """,
        },
        "feat: add",
    )
    c2 = _commit(
        repo,
        {
            "mathlib.py": """
                def add(a: int, b: int) -> int:
                    return a + b

                def sub(a: int, b: int) -> int:
                    return a - b
            """,
        },
        "feat: sub",
    )
    c3 = _commit(
        repo,
        {
            "mathlib.py": """
                def add(a: int, b: int) -> int:
                    return a + b

                def sub(a: int, b: int) -> int:
                    return a - b

                def mul(a: int, b: int) -> int:
                    return a * b
            """,
        },
        "feat: mul",
    )
    return repo, c1, c3, [c1, c2, c3]


def _trajectory_spec() -> FeatureBenchSpec:
    return FeatureBenchSpec(
        task_id="p63-traj-mathlib",
        title="P63 multi-commit trajectory replay",
        backward_compat_cmd=[
            sys.executable,
            "-B",
            "-c",
            "import mathlib; assert mathlib.add(2, 3) == 5",
        ],
        bisect_cmd=[
            sys.executable,
            "-B",
            "-c",
            "import mathlib; assert mathlib.add(2, 3) == 5",
        ],
        holdout_cmd=[
            sys.executable,
            "-B",
            "-c",
            "import holdout; holdout.verify()",
        ],
        holdout_files={
            "holdout.py": (
                "import mathlib\n"
                "def verify():\n"
                "    assert mathlib.sub(9, 4) == 5\n"
                "    assert mathlib.mul(3, 6) == 18\n"
            ),
        },
        api_contracts=[
            APIContractCheck(
                module="mathlib",
                symbol="mul",
                required_params=("a", "b"),
                smoke_call="mathlib.mul(4, 5) == 20",
            ),
        ],
    )


def test_multi_commit_trajectory_replay_and_deterministic_receipt(tmp_path: Path) -> None:
    repo, base_sha, head_sha, all_shas = _make_trajectory_repo(tmp_path)

    commits = list_commit_range(repo, base_sha, head_sha)
    assert [sha for sha, _ in commits] == all_shas[1:]

    extracted_dir = tmp_path / "archive_out"
    extracted_files = extract_git_archive(repo, head_sha, extracted_dir)
    assert "mathlib.py" in extracted_files
    assert (extracted_dir / "mathlib.py").is_file()

    spec = _trajectory_spec()
    first = run_feature_bench(repo, base_sha, head_sha, spec)
    second = run_feature_bench(repo, base_sha, head_sha, spec)

    assert first.overall_passed is True
    assert first.overall_score == pytest.approx(1.0)
    assert first.bisection_greenness == pytest.approx(1.0)
    assert first.total_commits == 2
    assert first.green_commits == 2
    assert first.backward_compat_ok is True
    assert first.api_contract_ok is True
    assert first.holdout_ok is True
    assert first.sandbox_cleaned is True
    assert first.duration_ms > 0.0
    assert first.receipt.proof_capsule["measured_wall_ms"] > 0.0
    assert re.fullmatch(r"[0-9a-f]{64}", first.receipt_sha256)
    assert first.receipt_sha256 == second.receipt_sha256
    assert first.receipt.receipt_sha256 == second.receipt.receipt_sha256


def test_regression_detection_intermediate_bisect_and_head_compat(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "reg_repo")
    c1 = _commit(
        repo,
        {
            "mathlib.py": """
                def add(a: int, b: int) -> int:
                    return a + b
            """,
        },
        "feat: base add",
    )
    c2 = _commit(
        repo,
        {
            "mathlib.py": """
                def add(a: int, b: int) -> int:
                    return a - b
            """,
        },
        "bug: break add in intermediate commit",
    )
    c3 = _commit(
        repo,
        {
            "mathlib.py": """
                def add(a: int, b: int) -> int:
                    return a + b

                def sub(a: int, b: int) -> int:
                    return a - b
            """,
        },
        "fix: restore add",
    )

    spec = FeatureBenchSpec(
        task_id="p63-mid-regression",
        backward_compat_cmd=[
            sys.executable,
            "-B",
            "-c",
            "import mathlib; assert mathlib.add(2, 3) == 5",
        ],
        bisect_cmd=[
            sys.executable,
            "-B",
            "-c",
            "import mathlib; assert mathlib.add(2, 3) == 5",
        ],
        holdout_cmd=[
            sys.executable,
            "-B",
            "-c",
            "import mathlib; assert mathlib.sub(8, 3) == 5",
        ],
        api_contracts=[
            APIContractCheck(module="mathlib", symbol="add", required_params=("a", "b")),
        ],
    )
    mid_res = run_feature_bench(repo, c1, c3, spec)
    assert mid_res.overall_passed is False
    assert mid_res.backward_compat_ok is True
    assert mid_res.bisection_greenness == pytest.approx(0.5)
    by_sha = {r.sha: r for r in mid_res.bisect_receipts}
    assert by_sha[c2].passed is False
    assert by_sha[c2].exit_code != 0
    assert by_sha[c3].passed is True

    # Head regression on backward_compat
    c4 = _commit(
        repo,
        {
            "mathlib.py": """
                def add(a: int, b: int) -> int:
                    return a * b

                def sub(a: int, b: int) -> int:
                    return a - b
            """,
        },
        "bug: break add at head",
    )
    head_res = run_feature_bench(repo, c3, c4, spec)
    assert head_res.overall_passed is False
    assert head_res.backward_compat_ok is False
    assert head_res.bisection_greenness == pytest.approx(0.0)


def test_economic_scorer_roi_regression_penalty_and_wall_clock() -> None:
    rec_clean = EconomicTaskRecord(
        task_id="t1",
        system_id="clean-sys",
        verified_deliverable_value_usd=500.0,
        compute_api_cost_usd=20.0,
        rework_penalty_usd=10.0,
        regression_penalty_usd=0.0,
        wall_clock_seconds=1800.0,
        passed=True,
    )
    assert rec_clean.total_cost_usd == pytest.approx(30.0)
    assert rec_clean.net_economic_roi_usd == pytest.approx(470.0)
    assert rec_clean.net_roi_per_hour_usd == pytest.approx(940.0)

    rec_reg = EconomicTaskRecord(
        task_id="t2",
        system_id="clean-sys",
        verified_deliverable_value_usd=500.0,
        compute_api_cost_usd=20.0,
        rework_penalty_usd=10.0,
        regression_penalty_usd=70.0,
        wall_clock_seconds=1800.0,
        passed=True,
    )
    assert rec_reg.total_cost_usd == pytest.approx(100.0)
    assert rec_reg.net_economic_roi_usd == pytest.approx(400.0)
    assert rec_reg.net_roi_per_hour_usd == pytest.approx(800.0)

    report_clean = score_economic_records([rec_clean, rec_reg], system_id="clean-sys")
    assert report_clean.total_compute_cost_usd == pytest.approx(40.0)
    assert report_clean.total_rework_penalty_usd == pytest.approx(20.0)
    assert report_clean.total_regression_penalty_usd == pytest.approx(70.0)
    assert report_clean.total_wall_clock_seconds == pytest.approx(3600.0)
    assert report_clean.net_economic_roi_usd == pytest.approx(870.0)
    assert report_clean.net_roi_per_shipped_capability_usd == pytest.approx(435.0)
    assert report_clean.net_roi_per_hour_usd == pytest.approx(870.0)

    # Zero wall clock yields 0.0 net_roi_per_hour_usd safely
    rec_zero_time = EconomicTaskRecord(
        task_id="t0",
        system_id="zero-time",
        verified_deliverable_value_usd=100.0,
        compute_api_cost_usd=5.0,
        wall_clock_seconds=0.0,
        passed=True,
    )
    assert rec_zero_time.net_roi_per_hour_usd == 0.0

    # Regression penalty changes leaderboard ranking when deliverable value is equal
    regressed_sys = [
        EconomicTaskRecord(
            task_id="t1",
            system_id="regressed-sys",
            verified_deliverable_value_usd=500.0,
            compute_api_cost_usd=20.0,
            regression_penalty_usd=300.0,
            wall_clock_seconds=1800.0,
            passed=True,
        ),
    ]
    disciplined_sys = [
        EconomicTaskRecord(
            task_id="t1",
            system_id="disciplined-sys",
            verified_deliverable_value_usd=500.0,
            compute_api_cost_usd=20.0,
            regression_penalty_usd=0.0,
            wall_clock_seconds=1800.0,
            passed=True,
        ),
    ]
    board = build_leaderboard(
        {"regressed-sys": regressed_sys, "disciplined-sys": disciplined_sys},
        baseline_system_id="regressed-sys",
    )
    assert board[0].system_id == "disciplined-sys"
    assert board[1].system_id == "regressed-sys"
    assert board[0].net_economic_roi_usd > board[1].net_economic_roi_usd


@pytest.mark.parametrize(
    "bad_field",
    [
        "verified_deliverable_value_usd",
        "compute_api_cost_usd",
        "rework_penalty_usd",
        "regression_penalty_usd",
        "wall_clock_seconds",
    ],
)
def test_economic_scorer_rejects_bool_inputs(bad_field: str) -> None:
    kwargs: dict[str, object] = {
        "task_id": "t-bool",
        "system_id": "sys",
        "verified_deliverable_value_usd": 100.0,
        "compute_api_cost_usd": 10.0,
        "rework_penalty_usd": 0.0,
        "regression_penalty_usd": 0.0,
        "wall_clock_seconds": 60.0,
    }
    kwargs[bad_field] = True
    with pytest.raises(TypeError, match="not bool"):
        EconomicTaskRecord(**kwargs)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="not bool"):
        classify_difficulty_tier(True)  # type: ignore[arg-type]


def test_build_demo_result_and_live_cli_dispatch() -> None:
    demo = build_demo_result()
    assert demo.overall_passed is True
    assert demo.overall_score == pytest.approx(1.0)
    assert demo.sandbox_cleaned is True
    assert re.fullmatch(r"[0-9a-f]{64}", demo.receipt_sha256)

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "feature-bench", "run", "--demo", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["overall_passed"] is True
    assert payload["task_id"] == demo.task_id
    assert re.fullmatch(r"[0-9a-f]{64}", payload["receipt_sha256"])
