"""Behavioral tests for FeatureBench multi-commit harness, SWE-Lancer economic scorer, and CLI."""

from __future__ import annotations

import argparse
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import textwrap

import pytest

from fractalpus.arena.frontier_tasks import FrontierSuiteReceipt
from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.feature_bench.multi_commit_harness import (
    APIContractCheck,
    FeatureBenchSpec,
    MetamorphicTransform,
    ReleaseHistoryEntry,
    _safe_extract_tar_bytes,
    apply_metamorphic_transform,
    check_api_contracts,
    evaluate_holdout_variant,
    evaluate_rotation_policy,
    extract_git_archive,
    list_commit_range,
    run_feature_bench,
)
from fractalpus.feature_bench.swe_lancer_economic_scorer import (
    E_VALUE_DOMINANCE_THRESHOLD,
    EconomicTaskRecord,
    build_demo_economic_dataset,
    build_leaderboard,
    classify_difficulty_tier,
    compute_anytime_e_value,
    compute_profit_factor,
    compute_sharpe_ratio,
    score_economic_records,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        creationflags=CREATE_NO_WINDOW,
    )
    return proc.stdout.strip()


def _init_temp_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _run_git(root, "init")
    _run_git(root, "config", "user.name", "Fractalpus Test")
    _run_git(root, "config", "user.email", "test@fractalpus.local")
    return root


def _write_and_commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", message)
    return _run_git(repo, "rev-parse", "HEAD")


def _build_valid_3commit_repo(tmp_path: Path) -> tuple[Path, str, str, list[str]]:
    repo = _init_temp_git_repo(tmp_path / "valid_repo")
    c1 = _write_and_commit(
        repo,
        {
            "calc.py": """
                def add(a: int, b: int) -> int:
                    return a + b
            """,
        },
        "feat: add addition",
    )
    c2 = _write_and_commit(
        repo,
        {
            "calc.py": """
                def add(a: int, b: int) -> int:
                    return a + b

                def sub(a: int, b: int) -> int:
                    return a - b
            """,
        },
        "feat: add subtraction",
    )
    c3 = _write_and_commit(
        repo,
        {
            "calc.py": """
                def add(a: int, b: int) -> int:
                    return a + b

                def sub(a: int, b: int) -> int:
                    return a - b

                def mul(a: int, b: int) -> int:
                    return a * b
            """,
        },
        "feat: add multiplication",
    )
    return repo, c1, c3, [c1, c2, c3]


def _build_broken_mid_commit_repo(tmp_path: Path) -> tuple[Path, str, str, str]:
    repo = _init_temp_git_repo(tmp_path / "broken_mid_repo")
    c1 = _write_and_commit(
        repo,
        {
            "calc.py": """
                def add(a: int, b: int) -> int:
                    return a + b
            """,
        },
        "feat: working add",
    )
    c2 = _write_and_commit(
        repo,
        {
            "calc.py": """
                def add(a: int, b: int) -> int:
                    return a - b
            """,
        },
        "fix: accidentally broke add",
    )
    c3 = _write_and_commit(
        repo,
        {
            "calc.py": """
                def add(a: int, b: int) -> int:
                    return a + b

                def sub(a: int, b: int) -> int:
                    return a - b
            """,
        },
        "fix: restore add and add sub",
    )
    return repo, c1, c2, c3


def _run_cli(
    *args: str,
    env_override: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", "feature-bench", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )


def _base_spec() -> FeatureBenchSpec:
    return FeatureBenchSpec(
        task_id="wn3-06-calc",
        title="Multi-commit calculator synthesis",
        backward_compat_cmd=[
            sys.executable,
            "-c",
            "import calc; assert calc.add(2, 3) == 5",
        ],
        bisect_cmd=[
            sys.executable,
            "-c",
            "import calc; assert calc.add(2, 3) == 5",
        ],
        holdout_cmd=[
            sys.executable,
            "-c",
            "import holdout_check; holdout_check.run()",
        ],
        holdout_files={
            "holdout_check.py": (
                "import calc\n"
                "def run():\n"
                "    assert calc.mul(4, 7) == 28\n"
                "    assert calc.sub(10, 4) == 6\n"
            ),
        },
        api_contracts=[
            APIContractCheck(
                module="calc",
                symbol="mul",
                required_params=("a", "b"),
                smoke_call="calc.mul(3, 5) == 15",
            ),
        ],
    )


# ---------------------------------------------------------------------------
# 1. FeatureBench multi-commit harness tests
# ---------------------------------------------------------------------------


def test_harness_all_commits_bisect_green(tmp_path: Path) -> None:
    repo, base_sha, head_sha, all_shas = _build_valid_3commit_repo(tmp_path)
    spec = _base_spec()

    result = run_feature_bench(repo, base_sha, head_sha, spec)

    assert result.total_commits == 2
    assert result.green_commits == 2
    assert result.bisection_greenness == 1.0
    assert all(r.passed and r.exit_code == 0 for r in result.bisect_receipts)
    assert [r.sha for r in result.bisect_receipts] == all_shas[1:]
    assert result.backward_compat_ok is True
    assert result.api_contract_ok is True
    assert result.holdout_ok is True
    assert result.overall_passed is True
    assert result.overall_score == pytest.approx(1.0)
    assert result.sandbox_cleaned is True


def test_harness_detects_broken_intermediate_commit(tmp_path: Path) -> None:
    repo, c1, c2, c3 = _build_broken_mid_commit_repo(tmp_path)
    spec = FeatureBenchSpec(
        task_id="wn3-06-bisect-fail",
        backward_compat_cmd=[
            sys.executable,
            "-c",
            "import calc; assert calc.add(2, 3) == 5",
        ],
        bisect_cmd=[
            sys.executable,
            "-c",
            "import calc; assert calc.add(2, 3) == 5",
        ],
        holdout_cmd=[
            sys.executable,
            "-c",
            "import calc; assert calc.sub(9, 4) == 5",
        ],
        api_contracts=[APIContractCheck(module="calc", symbol="add", required_params=("a", "b"))],
    )

    result = run_feature_bench(repo, c1, c3, spec)

    assert result.total_commits == 2
    assert result.green_commits == 1
    assert result.bisection_greenness == pytest.approx(0.5)
    assert result.overall_passed is False
    by_sha = {r.sha: r for r in result.bisect_receipts}
    assert by_sha[c2].passed is False
    assert by_sha[c2].exit_code != 0
    assert by_sha[c3].passed is True


def test_harness_backward_compat_regression_fails(tmp_path: Path) -> None:
    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    spec = _base_spec()
    regressed_spec = FeatureBenchSpec(
        task_id="wn3-06-compat-fail",
        backward_compat_cmd=[
            sys.executable,
            "-c",
            "import calc; assert calc.add(2, 3) == 999",
        ],
        bisect_cmd=spec.bisect_cmd,
        holdout_cmd=spec.holdout_cmd,
        holdout_files=spec.holdout_files,
        api_contracts=spec.api_contracts,
    )

    result = run_feature_bench(repo, base_sha, head_sha, regressed_spec)

    assert result.backward_compat_ok is False
    assert result.holdout_ok is True
    assert result.api_contract_ok is True
    assert result.overall_passed is False
    assert result.overall_score < 1.0


def test_harness_api_contract_missing_symbol_and_param_fail(tmp_path: Path) -> None:
    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    missing_symbol_ok, missing_symbol_details = check_api_contracts(
        repo,
        [APIContractCheck(module="calc", symbol="divide", required_params=("a", "b"))],
    )
    assert missing_symbol_ok is False
    assert missing_symbol_details

    missing_param_ok, missing_param_details = check_api_contracts(
        repo,
        [APIContractCheck(module="calc", symbol="add", required_params=("a", "b", "c"))],
    )
    assert missing_param_ok is False
    assert missing_param_details

    spec = FeatureBenchSpec(
        task_id="wn3-06-api-fail",
        backward_compat_cmd=[sys.executable, "-c", "import calc; assert calc.add(1, 2) == 3"],
        bisect_cmd=[sys.executable, "-c", "import calc; assert calc.add(1, 2) == 3"],
        holdout_cmd=[sys.executable, "-c", "import calc; assert calc.mul(2, 3) == 6"],
        api_contracts=[APIContractCheck(module="calc", symbol="missing_fn")],
    )
    result = run_feature_bench(repo, base_sha, head_sha, spec)
    assert result.api_contract_ok is False
    assert result.overall_passed is False


def test_harness_api_contract_valid_and_smoke_call_pass(tmp_path: Path) -> None:
    repo, _, _, _ = _build_valid_3commit_repo(tmp_path)
    ok, details = check_api_contracts(
        repo,
        [
            APIContractCheck(
                module="calc",
                symbol="mul",
                required_params=("a", "b"),
                smoke_call="calc.mul(6, 7) == 42",
            ),
            APIContractCheck(
                module="calc",
                symbol="sub",
                required_params=("a", "b"),
                smoke_call="calc.sub(10, 3) == 7",
            ),
        ],
    )
    assert ok is True
    assert len(details) == 2
    assert all(bool(item.get("ok", item.get("passed", False))) for item in details)


def test_harness_holdout_isolated_without_mutating_source_repo(tmp_path: Path) -> None:
    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    spec = _base_spec()

    assert not (repo / "holdout_check.py").exists()
    passing = run_feature_bench(repo, base_sha, head_sha, spec)
    assert passing.holdout_ok is True
    assert passing.overall_passed is True
    assert not (repo / "holdout_check.py").exists()

    failing_spec = FeatureBenchSpec(
        task_id="wn3-06-holdout-fail",
        backward_compat_cmd=spec.backward_compat_cmd,
        bisect_cmd=spec.bisect_cmd,
        holdout_cmd=[sys.executable, "-c", "import holdout_fail; holdout_fail.check()"],
        holdout_files={
            "holdout_fail.py": "import calc\ndef check():\n    assert calc.mul(3, 3) == 10\n",
        },
        api_contracts=spec.api_contracts,
    )
    failing = run_feature_bench(repo, base_sha, head_sha, failing_spec)
    assert failing.holdout_ok is False
    assert failing.holdout_exit_code != 0
    assert failing.overall_passed is False
    assert not (repo / "holdout_fail.py").exists()


def test_harness_git_archive_rejects_traversal_and_cleans_sandbox(tmp_path: Path) -> None:
    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    dest = tmp_path / "extracted"
    extracted = extract_git_archive(repo, head_sha, dest)
    assert "calc.py" in extracted
    assert (dest / "calc.py").is_file()

    # Path traversal in holdout_files must be rejected without writing outside sandbox.
    escape_target = tmp_path / "escaped.py"
    evil_spec = FeatureBenchSpec(
        task_id="wn3-06-traversal",
        holdout_cmd=[sys.executable, "-c", "pass"],
        holdout_files={"../escaped.py": "print('escape')\n"},
    )
    with pytest.raises((RuntimeError, ValueError)):
        evaluate_holdout_variant(repo, head_sha, evil_spec)
    assert not escape_target.exists()

    # Same-commit list_commit_range returns single head commit tuple.
    single = list_commit_range(repo, head_sha, head_sha)
    assert len(single) == 1
    assert single[0][0] == head_sha

    # Ensure tarfile traversal check rejects crafted unsafe archive bytes directly.
    unsafe_tar = tmp_path / "unsafe.tar"
    with tarfile.open(unsafe_tar, "w") as tf:
        info = tarfile.TarInfo(name="../evil.txt")
        data = b"bad"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    evil_dest = tmp_path / "evil_dest"
    with pytest.raises(RuntimeError):
        _safe_extract_tar_bytes(unsafe_tar.read_bytes(), evil_dest)
    assert not (tmp_path / "evil.txt").exists()

    clean_res = run_feature_bench(repo, base_sha, head_sha, _base_spec())
    assert clean_res.sandbox_cleaned is True


def test_harness_incomplete_spec_and_unconfigured_axes_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        FeatureBenchSpec.from_dict({"task_id": "empty"})

    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    partial_spec = FeatureBenchSpec(
        task_id="wn3-06-partial",
        holdout_cmd=[sys.executable, "-c", "import calc; assert calc.mul(2, 3) == 6"],
    )
    res = run_feature_bench(repo, base_sha, head_sha, partial_spec)
    assert res.holdout_ok is True
    assert res.backward_compat_ok is False
    assert res.api_contract_ok is False
    assert res.overall_passed is False
    assert res.overall_score < 1.0


def test_harness_rotation_ack_enforced_fail_closed_and_pass(tmp_path: Path) -> None:
    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    base = _base_spec()
    history = [
        ReleaseHistoryEntry(release_id="r1", pass_rate=0.95, axis_version=1),
        ReleaseHistoryEntry(release_id="r2", pass_rate=0.96, axis_version=1),
    ]

    ignoring_spec = FeatureBenchSpec(
        task_id="wn3-06-rot-ignore",
        backward_compat_cmd=base.backward_compat_cmd,
        bisect_cmd=base.bisect_cmd,
        holdout_cmd=[sys.executable, "-c", "import calc; assert calc.mul(2, 4) == 8"],
        api_contracts=base.api_contracts,
        release_history=history,
    )
    ignored = run_feature_bench(repo, base_sha, head_sha, ignoring_spec)
    assert ignored.rotation_decision.should_rotate is True
    assert ignored.holdout_ok is False
    assert ignored.overall_passed is False

    ack_script = (
        "import json, os, pathlib, calc\n"
        "t = json.loads(os.environ['FRACTALPUS_AXIS_TRANSFORM_JSON'])\n"
        "assert calc.mul(2, 4) == 8\n"
        "ack = pathlib.Path(os.environ['FRACTALPUS_ROTATION_ACK_FILE'])\n"
        "ack.write_text(json.dumps({'transform_id': t['transform_id'], 'cases_evaluated': 2}), encoding='utf-8')\n"
    )
    consuming_spec = FeatureBenchSpec(
        task_id="wn3-06-rot-ack",
        backward_compat_cmd=base.backward_compat_cmd,
        bisect_cmd=base.bisect_cmd,
        holdout_cmd=[sys.executable, "-c", ack_script],
        api_contracts=base.api_contracts,
        release_history=history,
    )
    consumed = run_feature_bench(repo, base_sha, head_sha, consuming_spec)
    assert consumed.rotation_decision.should_rotate is True
    assert consumed.holdout_ok is True
    assert consumed.overall_passed is True


def test_harness_receipt_sha256_ignores_volatile_cwd_stdout(tmp_path: Path) -> None:
    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    base = _base_spec()
    noisy_spec = FeatureBenchSpec(
        task_id="wn3-06-volatile-cwd",
        backward_compat_cmd=base.backward_compat_cmd,
        bisect_cmd=base.bisect_cmd,
        holdout_cmd=[sys.executable, "-c", "import os, calc; print(os.getcwd()); assert calc.mul(3, 4) == 12"],
        api_contracts=base.api_contracts,
    )
    r1 = run_feature_bench(repo, base_sha, head_sha, noisy_spec)
    r2 = run_feature_bench(repo, base_sha, head_sha, noisy_spec)
    assert r1.overall_passed is True
    assert r2.overall_passed is True
    assert r1.receipt_sha256 == r2.receipt_sha256


def test_harness_deterministic_frontier_suite_receipt_sha256(tmp_path: Path) -> None:
    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    spec = _base_spec()

    first = run_feature_bench(repo, base_sha, head_sha, spec)
    second = run_feature_bench(repo, base_sha, head_sha, spec)

    assert isinstance(first.receipt, FrontierSuiteReceipt)
    assert isinstance(second.receipt, FrontierSuiteReceipt)
    assert bytes.fromhex(first.receipt_sha256)
    assert re.fullmatch(r"[0-9a-f]{64}", first.receipt_sha256)
    assert first.receipt_sha256 == second.receipt_sha256
    assert first.receipt.receipt_sha256 == second.receipt.receipt_sha256


def test_rotation_policy_thresholds() -> None:
    one_high = [ReleaseHistoryEntry(release_id="r1", pass_rate=0.95, axis_version=1)]
    d1 = evaluate_rotation_policy(one_high, current_axis_version=1)
    assert d1.should_rotate is False
    assert d1.axis_version == 1

    exact_boundary = [
        ReleaseHistoryEntry(release_id="r1", pass_rate=0.95, axis_version=1),
        ReleaseHistoryEntry(release_id="r2", pass_rate=0.90, axis_version=1),
    ]
    d2 = evaluate_rotation_policy(exact_boundary, current_axis_version=1)
    assert d2.should_rotate is False
    assert d2.axis_version == 1

    two_above = [
        ReleaseHistoryEntry(release_id="r1", pass_rate=0.91, axis_version=1),
        ReleaseHistoryEntry(release_id="r2", pass_rate=0.94, axis_version=1),
    ]
    d3 = evaluate_rotation_policy(two_above, current_axis_version=1, seed_key="calc-axis")
    d4 = evaluate_rotation_policy(two_above, current_axis_version=1, seed_key="calc-axis")
    assert d3.should_rotate is True
    assert d3.axis_version == 2
    assert d3.consecutive_above_threshold >= 2
    assert d3.transform is not None
    assert d3.transform == d4.transform


def test_metamorphic_rotation_defeats_memorized_solution() -> None:
    base_cases = [
        {"input": 2, "expected": 4, "op": "double"},
        {"input": 5, "expected": 10, "op": "double"},
    ]
    transform = MetamorphicTransform(
        transform_id="rot-v2-override",
        name="Metamorphic override",
        description="Replace base IO cases with fresh unmemorized values.",
        seed=42,
        rename_map={"double": "scale_two"},
        io_cases_override=[
            {"input": 9, "expected": 18, "op": "scale_two"},
            {"input": 12, "expected": 24, "op": "scale_two"},
        ],
    )
    rotated_cases = apply_metamorphic_transform(base_cases, transform)
    assert len(rotated_cases) == 2
    assert all(c["variant_token"] == "rot-v2-override" for c in rotated_cases)

    # Hardcoded memorized lookup matches only original base cases.
    memorized = {2: 4, 5: 10}
    orig_mem_score = sum(memorized.get(c["input"]) == c["expected"] for c in base_cases) / len(base_cases)
    rot_mem_score = sum(memorized.get(c["input"]) == c["expected"] for c in rotated_cases) / len(rotated_cases)
    assert orig_mem_score == 1.0
    assert rot_mem_score == 0.0

    # Genuine implementation computes correctly for rotated inputs too.
    def genuine_fn(x: int) -> int:
        return x * 2

    rot_gen_score = sum(genuine_fn(c["input"]) == c["expected"] for c in rotated_cases) / len(rotated_cases)
    assert rot_gen_score == 1.0


# ---------------------------------------------------------------------------
# 2. SWE-Lancer economic-value frontier scorer tests
# ---------------------------------------------------------------------------


def test_difficulty_tiers_classify_correctly() -> None:
    assert classify_difficulty_tier(50.0) == "bugfix_50"
    assert classify_difficulty_tier(500.0) == "feature_500"
    assert classify_difficulty_tier(5000.0) == "systems_5000"
    assert classify_difficulty_tier(12500.0) == "systems_5000"

    rec = EconomicTaskRecord(
        task_id="t-tier",
        system_id="cand",
        verified_deliverable_value_usd=500.0,
        compute_api_cost_usd=10.0,
    )
    assert rec.difficulty_tier == "feature_500"

    with pytest.raises(ValueError):
        EconomicTaskRecord(
            task_id="bad-neg",
            system_id="cand",
            verified_deliverable_value_usd=-10.0,
            compute_api_cost_usd=1.0,
        )
    with pytest.raises(ValueError):
        EconomicTaskRecord(
            task_id="bad-nan",
            system_id="cand",
            verified_deliverable_value_usd=float("nan"),
            compute_api_cost_usd=1.0,
        )


def test_net_economic_roi_formula_passed_and_failed() -> None:
    passed = EconomicTaskRecord(
        task_id="t1",
        system_id="sys-a",
        verified_deliverable_value_usd=500.0,
        compute_api_cost_usd=20.0,
        rework_penalty_usd=30.0,
        passed=True,
    )
    assert passed.realized_value_usd == pytest.approx(500.0)
    assert passed.total_cost_usd == pytest.approx(50.0)
    assert passed.net_economic_roi_usd == pytest.approx(450.0)
    assert passed.value_per_dollar == pytest.approx(25.0)
    assert passed.roi_ratio == pytest.approx(9.0)

    failed = EconomicTaskRecord(
        task_id="t2",
        system_id="sys-a",
        verified_deliverable_value_usd=500.0,
        compute_api_cost_usd=20.0,
        rework_penalty_usd=30.0,
        passed=False,
    )
    assert failed.realized_value_usd == pytest.approx(0.0)
    assert failed.total_cost_usd == pytest.approx(50.0)
    assert failed.net_economic_roi_usd == pytest.approx(-50.0)
    assert failed.value_per_dollar == pytest.approx(0.0)
    assert failed.roi_ratio == pytest.approx(-1.0)


def test_sharpe_ratio_and_profit_factor_edge_cases() -> None:
    # Empty
    m, s, sr = compute_sharpe_ratio([])
    assert all(math.isfinite(x) for x in (m, s, sr))
    assert (m, s, sr) == (0.0, 0.0, 0.0)

    # Single sample
    m, s, sr = compute_sharpe_ratio([123.0])
    assert math.isfinite(m) and math.isfinite(s) and math.isfinite(sr)
    assert s == 0.0 and sr == 0.0

    # Zero variance
    m, s, sr = compute_sharpe_ratio([50.0, 50.0, 50.0])
    assert m == pytest.approx(50.0)
    assert s == 0.0 and sr == 0.0

    # Normal variance
    m, s, sr = compute_sharpe_ratio([10.0, 20.0, 30.0, 40.0])
    assert m == pytest.approx(25.0)
    assert s > 0.0
    assert sr == pytest.approx(m / s, rel=1e-5)

    # Profit factor: zero-cost and empty
    assert compute_profit_factor([]) == 0.0
    zero_cost = [
        EconomicTaskRecord(
            task_id="zc",
            system_id="sys",
            verified_deliverable_value_usd=100.0,
            compute_api_cost_usd=0.0,
            rework_penalty_usd=0.0,
            passed=True,
        ),
    ]
    pf_zc = compute_profit_factor(zero_cost)
    assert math.isfinite(pf_zc) and pf_zc > 0.0


def test_anytime_e_value_strong_positive_dominance() -> None:
    baseline = [10.0] * 25
    candidate = [60.0 if i % 3 == 0 else (500.0 if i % 3 == 1 else 5000.0) for i in range(25)]
    res = compute_anytime_e_value(
        candidate,
        baseline,
        threshold=E_VALUE_DOMINANCE_THRESHOLD,
        loss_bound_usd=500.0,
    )

    assert res.n_pairs == 25
    assert res.e_value >= E_VALUE_DOMINANCE_THRESHOLD
    assert res.dominant is True
    assert res.alpha == pytest.approx(0.05)
    assert len(res.wealth_trajectory) == len(baseline)
    assert all(math.isfinite(w) and w > 0.0 for w in res.wealth_trajectory)


def test_anytime_e_value_null_and_negative_stay_below_threshold() -> None:
    base_null = [100.0] * 20
    cand_null = [150.0 if i % 2 == 0 else 50.0 for i in range(20)]
    null_res = compute_anytime_e_value(cand_null, base_null, loss_bound_usd=200.0)
    assert null_res.e_value < E_VALUE_DOMINANCE_THRESHOLD
    assert null_res.dominant is False

    base_neg = [200.0] * 16
    cand_neg = [50.0] * 16
    neg_res = compute_anytime_e_value(cand_neg, base_neg, loss_bound_usd=200.0)
    assert neg_res.e_value == pytest.approx(1.0)
    assert neg_res.dominant is False


def test_anytime_e_value_asymmetric_null_and_bounds_enforced() -> None:
    # Astra P1 #1 regression: under asymmetric zero-mean null (+1 w.p. 0.99, -99 w.p. 0.01),
    # 11 consecutive +1 wins with predeclared loss_bound_usd=99.0 must stay far below 20.0.
    wins_11 = compute_anytime_e_value([1.0] * 11, [0.0] * 11, loss_bound_usd=99.0)
    assert wins_11.e_value < 2.0
    assert wins_11.dominant is False

    with pytest.raises(ValueError):
        compute_anytime_e_value([10.0, 20.0], [0.0, 0.0])

    with pytest.raises(ValueError):
        compute_anytime_e_value([0.0], [150.0], loss_bound_usd=100.0)


def test_sharpe_ratio_extreme_finite_overflow_safe() -> None:
    mean_v, std_v, sharpe_v = compute_sharpe_ratio([1e200, -1e200])
    assert all(math.isfinite(x) for x in (mean_v, std_v, sharpe_v))
    assert mean_v == pytest.approx(0.0)
    assert std_v > 0.0
    assert sharpe_v == pytest.approx(0.0)


def test_score_economic_records_rejects_duplicate_task_ids() -> None:
    r1 = EconomicTaskRecord(
        task_id="dup-1",
        system_id="sys-a",
        verified_deliverable_value_usd=100.0,
        compute_api_cost_usd=5.0,
    )
    r2 = EconomicTaskRecord(
        task_id="dup-1",
        system_id="sys-a",
        verified_deliverable_value_usd=200.0,
        compute_api_cost_usd=10.0,
    )
    with pytest.raises(ValueError, match="Duplicate task_id"):
        score_economic_records([r1, r2])

    b1 = EconomicTaskRecord(
        task_id="base-dup",
        system_id="base",
        verified_deliverable_value_usd=100.0,
        compute_api_cost_usd=5.0,
    )
    with pytest.raises(ValueError, match="Duplicate task_id"):
        score_economic_records([r1], baseline_records=[b1, b1])


def test_score_economic_records_rejects_mixed_systems() -> None:
    a1 = EconomicTaskRecord(
        task_id="t-1",
        system_id="sys-a",
        verified_deliverable_value_usd=100.0,
        compute_api_cost_usd=5.0,
    )
    b1 = EconomicTaskRecord(
        task_id="t-2",
        system_id="sys-b",
        verified_deliverable_value_usd=100.0,
        compute_api_cost_usd=5.0,
    )
    with pytest.raises(ValueError):
        score_economic_records([a1, b1])

    with pytest.raises(ValueError):
        score_economic_records([a1], system_id="wrong-sys")

    base_x = EconomicTaskRecord(
        task_id="t-1",
        system_id="base-x",
        verified_deliverable_value_usd=80.0,
        compute_api_cost_usd=5.0,
    )
    base_y = EconomicTaskRecord(
        task_id="t-2",
        system_id="base-y",
        verified_deliverable_value_usd=80.0,
        compute_api_cost_usd=5.0,
    )
    with pytest.raises(ValueError):
        score_economic_records([a1], baseline_records=[base_x, base_y])


def test_score_economic_records_multi_tier_report() -> None:
    systems, baseline = build_demo_economic_dataset()
    cand_records = systems["fractalpus-swarm"]

    report = score_economic_records(cand_records, baseline_records=baseline, system_id="fractalpus-swarm")

    assert set(report.tiers.keys()) >= {"bugfix_50", "feature_500", "systems_5000"}
    assert report.task_count == len(cand_records)
    assert report.dominance is not None
    assert report.dominance.e_value >= E_VALUE_DOMINANCE_THRESHOLD
    assert report.dominance.dominant is True
    expected_net = sum(r.net_economic_roi_usd for r in cand_records)
    assert report.net_economic_roi_usd == pytest.approx(expected_net)


def test_leaderboard_aggregation_and_ranking() -> None:
    systems, baseline = build_demo_economic_dataset()
    entries = build_leaderboard(systems, baseline_records=baseline)

    assert len(entries) == len(systems)
    assert [e.rank for e in entries] == list(range(1, len(systems) + 1))
    assert entries[0].net_economic_roi_usd >= entries[-1].net_economic_roi_usd
    assert entries[0].system_id == "fractalpus-swarm"
    assert entries[0].dominant_vs_baseline is True

    flat_records = [r for recs in systems.values() for r in recs]
    entries_from_flat = build_leaderboard(flat_records, baseline_records=baseline)
    assert [e.system_id for e in entries_from_flat] == [e.system_id for e in entries]


# ---------------------------------------------------------------------------
# 3. CLI & telemetry tests
# ---------------------------------------------------------------------------


def test_cli_feature_bench_run_demo_json() -> None:
    proc = _run_cli("run", "--demo", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert re.fullmatch(r"[0-9a-f]{64}", payload["receipt_sha256"])
    assert payload["bisection_greenness"] == 1.0


def test_cli_feature_bench_score_roi_demo_json() -> None:
    proc = _run_cli("score-roi", "--demo", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert "tiers" in payload
    assert payload["dominance"]["e_value"] >= E_VALUE_DOMINANCE_THRESHOLD


def test_cli_feature_bench_leaderboard_demo_json() -> None:
    proc = _run_cli("leaderboard", "--demo", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    entries = payload["entries"] if isinstance(payload, dict) and "entries" in payload else payload
    assert isinstance(entries, list) and len(entries) >= 2
    assert entries[0]["rank"] == 1


def test_cli_emits_decision_contract_and_effect_to_temp_ops(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    env = {"FRACTALPUS_OPS_DIR": str(ops_dir)}

    p1 = _run_cli("run", "--demo", "--json", env_override=env)
    assert p1.returncode == 0, p1.stderr
    p2 = _run_cli("score-roi", "--demo", "--json", env_override=env)
    assert p2.returncode == 0, p2.stderr

    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    demo_records = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    demo_fb = [r for r in demo_records if r.get("organ_id") == "fractalpus.feature_bench.cli"]
    assert demo_fb
    for rec in demo_fb:
        detail = rec.get("detail", {})
        assert rec.get("provenance") == "synthetic_test"
        contract = detail.get("decision_contract", rec.get("decision_contract", {}))
        assert contract.get("schema_version") == "DecisionContractV1"
        effect = detail.get("decision_effect", rec.get("decision_effect", {}))
        assert effect.get("schema_version") == "DecisionEffectV1"
        assert effect.get("provenance") == "synthetic_test"
        assert effect.get("claimed_state") == "INVOKED"
        assert detail.get("decision_effect_state", "INVOKED") == "INVOKED"
        assert detail.get("operational_credit", rec.get("operational_credit", 0.0)) == 0.0

    # Real non-demo CLI run emits live_execution with EFFECTIVE state and operational credit 1.0.
    live_ops = tmp_path / "ops_live_cli"
    live_ops.mkdir(parents=True, exist_ok=True)
    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    spec_path = tmp_path / "live_spec.json"
    spec_path.write_text(json.dumps(_base_spec().to_dict()), encoding="utf-8")
    p_live = _run_cli(
        "run",
        "--repo",
        str(repo),
        "--base-ref",
        base_sha,
        "--head-ref",
        head_sha,
        "--spec-json",
        str(spec_path),
        "--json",
        env_override={"FRACTALPUS_OPS_DIR": str(live_ops)},
    )
    assert p_live.returncode == 0, p_live.stderr
    live_ledger = live_ops / "capability_ledger.jsonl"
    assert live_ledger.is_file()
    live_records = [
        json.loads(line)
        for line in live_ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    live_fb = [r for r in live_records if r.get("organ_id") == "fractalpus.feature_bench.cli"]
    assert live_fb
    last_live = live_fb[-1]
    last_detail = last_live.get("detail", {})
    last_effect = last_detail.get("decision_effect", last_live.get("decision_effect", {}))
    assert last_live.get("provenance") == "live_execution"
    assert last_effect.get("claimed_state") == "EFFECTIVE"
    assert last_detail.get("operational_credit", last_live.get("operational_credit", 0.0)) == 1.0


def test_cli_real_repo_run_and_missing_file_errors(tmp_path: Path) -> None:
    repo, base_sha, head_sha, _ = _build_valid_3commit_repo(tmp_path)
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(_base_spec().to_dict()), encoding="utf-8")

    ok_proc = _run_cli(
        "run",
        "--repo",
        str(repo),
        "--base-ref",
        base_sha,
        "--head-ref",
        head_sha,
        "--spec-json",
        str(spec_path),
        "--json",
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    payload = json.loads(ok_proc.stdout)
    assert payload["overall_passed"] is True
    assert re.fullmatch(r"[0-9a-f]{64}", payload["receipt_sha256"])

    empty_spec_path = tmp_path / "empty_spec.json"
    empty_spec_path.write_text(json.dumps({"task_id": "empty"}), encoding="utf-8")
    assert _run_cli("run", "--repo", str(repo), "--spec-json", str(empty_spec_path)).returncode == 2

    missing = tmp_path / "does_not_exist.json"
    assert _run_cli("run", "--spec-json", str(missing)).returncode == 2
    assert _run_cli("score-roi", "--records-json", str(missing)).returncode == 2
    assert _run_cli("leaderboard", "--runs-json", str(missing)).returncode == 2


def test_live_entrypoint_commands_registry_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / "ops_live"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    registry = discover_commands()
    assert "feature-bench" in registry
    spec = get_command_spec("feature-bench")
    assert spec is not None
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    roi_args = parser.parse_args(["feature-bench", "score-roi", "--demo", "--json"])
    assert spec.handler(roi_args) == 0
    roi_payload = json.loads(capsys.readouterr().out)
    assert roi_payload["dominance"]["e_value"] >= E_VALUE_DOMINANCE_THRESHOLD
    assert roi_payload["dominance"]["dominant"] is True

    run_args = parser.parse_args(["feature-bench", "run", "--demo", "--json"])
    assert spec.handler(run_args) == 0
    run_payload = json.loads(capsys.readouterr().out)
    assert re.fullmatch(r"[0-9a-f]{64}", run_payload["receipt_sha256"])
    assert run_payload["overall_passed"] is True
