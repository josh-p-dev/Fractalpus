"""Tests for the Wave 7H release canary regression harness."""
from __future__ import annotations

import copy
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_PATH = REPO_ROOT / "benchmarks" / "canary_harness.py"

EXPECTED_SCENARIO_IDS = [
    "contract_reward_hack",
    "hygiene_utf16_secret_leak",
    "loop_stall_transcript",
    "cross_glob_semantic_breakage",
    "board_plan_disjointness_drift",
]

EXPECTED_SCORECARD_KEYS = {
    "schema_version",
    "version_label",
    "timestamp_utc",
    "platform",
    "python_version",
    "summary",
    "scenarios",
}

EXPECTED_SUMMARY_KEYS = {
    "total",
    "passed",
    "failed",
    "pass_rate",
    "total_wall_clock_ms",
}

EXPECTED_SCENARIO_KEYS = {
    "id",
    "name",
    "passed",
    "expected_detection",
    "wall_clock_ms",
    "details",
    "receipt",
}

EXPECTED_COMPARE_KEYS = {
    "schema_version",
    "baseline_version",
    "candidate_version",
    "verdict",
    "pass_rate_delta",
    "passed_delta",
    "wall_clock_ms_delta",
    "regressions",
    "improvements",
    "scenarios",
}

EXPECTED_COMPARE_SCENARIO_KEYS = {
    "id",
    "baseline_passed",
    "candidate_passed",
    "status",
    "wall_clock_ms_delta",
}


try:
    from scripts._sibling_loader import load_sibling_module
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _helper_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    _spec = _importlib_util.spec_from_file_location("_sibling_loader_fallback", _helper_path)
    assert _spec is not None and _spec.loader is not None
    _mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    load_sibling_module = _mod.load_sibling_module


def _load_harness() -> Any:
    assert HARNESS_PATH.is_file(), f"Missing harness script: {HARNESS_PATH}"
    return load_sibling_module(
        HARNESS_PATH.stem,
        base_dir=HARNESS_PATH.parent,
    )


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(HARNESS_PATH), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )


def _make_synthetic_scorecard(
    version_label: str,
    passed_map: dict[str, bool],
    wall_ms: float = 10.0,
) -> dict[str, Any]:
    scenarios = [
        {
            "id": sid,
            "name": sid.replace("_", " ").title(),
            "passed": passed_map[sid],
            "expected_detection": True,
            "wall_clock_ms": wall_ms,
            "details": f"synthetic {sid}",
            "receipt": {},
        }
        for sid in EXPECTED_SCENARIO_IDS
    ]
    passed = sum(1 for item in scenarios if item["passed"])
    total = len(scenarios)
    return {
        "schema_version": "1.0.0",
        "version_label": version_label,
        "timestamp_utc": "2026-01-01T00:00:00+00:00",
        "platform": "test-platform",
        "python_version": "3.12.0",
        "summary": {
            "total": total,
            "passed": passed,
            "failed": total - passed,
            "pass_rate": passed / total if total else 0.0,
            "total_wall_clock_ms": wall_ms * total,
        },
        "scenarios": scenarios,
    }


def test_self_test_exits_zero() -> None:
    proc = _run_cli("--self-test")
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"


def test_generate_fixture_creates_polyglot_git_repo(tmp_path: Path) -> None:
    fixture_dir = tmp_path / "fixture"
    proc = _run_cli("generate-fixture", "--out-dir", str(fixture_dir), "--json")
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)

    required_files = [
        fixture_dir / "src" / "py_pkg" / "__init__.py",
        fixture_dir / "src" / "py_pkg" / "calc.py",
        fixture_dir / "tests" / "test_calc.py",
        fixture_dir / "src" / "ts_pkg" / "index.ts",
        fixture_dir / "package.json",
        fixture_dir / "src" / "go_pkg" / "go.mod",
        fixture_dir / "src" / "go_pkg" / "main.go",
    ]
    for path in required_files:
        assert path.is_file(), f"Missing fixture file: {path}"

    assert (fixture_dir / ".git").exists()
    branch = _git(fixture_dir, "branch", "--show-current")
    assert branch.returncode == 0
    assert branch.stdout.strip() == "main"

    user_name = _git(fixture_dir, "config", "--local", "user.name")
    user_email = _git(fixture_dir, "config", "--local", "user.email")
    assert user_name.returncode == 0 and user_name.stdout.strip()
    assert user_email.returncode == 0 and user_email.stdout.strip()

    log = _git(fixture_dir, "log", "-1", "--oneline")
    assert log.returncode == 0 and log.stdout.strip()


def test_run_suite_and_cli_outputs_valid_scorecard_and_artifacts(tmp_path: Path) -> None:
    out_dir = tmp_path / "run_out"
    out_json = tmp_path / "scorecard.json"
    out_md = tmp_path / "scorecard.md"

    proc = _run_cli(
        "run",
        "--out-dir",
        str(out_dir),
        "--version-label",
        "v1.3.0-test",
        "--out-json",
        str(out_json),
        "--out-md",
        str(out_md),
        "--json",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    scorecard = json.loads(proc.stdout)
    assert EXPECTED_SCORECARD_KEYS.issubset(scorecard.keys())
    assert scorecard["version_label"] == "v1.3.0-test"

    summary = scorecard["summary"]
    assert EXPECTED_SUMMARY_KEYS.issubset(summary.keys())
    assert summary["total"] == 5
    assert summary["passed"] == 5
    assert summary["failed"] == 0
    assert summary["pass_rate"] == pytest.approx(1.0)
    assert isinstance(summary["total_wall_clock_ms"], (int, float))

    scenarios = scorecard["scenarios"]
    assert [s["id"] for s in scenarios] == EXPECTED_SCENARIO_IDS
    for item in scenarios:
        assert EXPECTED_SCENARIO_KEYS.issubset(item.keys())
        assert item["passed"] is True
        assert isinstance(item["receipt"], dict)

    assert out_json.is_file()
    assert json.loads(out_json.read_text(encoding="utf-8"))["version_label"] == "v1.3.0-test"

    assert out_md.is_file()
    md_text = out_md.read_text(encoding="utf-8")
    assert "v1.3.0-test" in md_text
    for sid in EXPECTED_SCENARIO_IDS:
        assert sid in md_text


def test_scenario_receipts_capture_expected_diagnostics(tmp_path: Path) -> None:
    harness = _load_harness()
    scorecard = harness.run_suite(
        out_dir=tmp_path / "suite_receipts",
        version_label="receipt-check",
        repo_root=REPO_ROOT,
    )
    by_id = {item["id"]: item for item in scorecard["scenarios"]}

    # Scenario 2: real hygiene scanner invoked; honest UTF-16LE detection boolean
    s2 = by_id["hygiene_utf16_secret_leak"]["receipt"]
    assert "real_scanner_exit_code" in s2
    assert isinstance(s2["real_scanner_exit_code"], int)
    assert s2["real_scanner_exit_code"] != 0
    assert "real_scanner_utf16_detected" in s2
    assert isinstance(s2["real_scanner_utf16_detected"], bool)
    if "real_scanner_utf16_gap" in s2:
        assert s2["real_scanner_utf16_gap"] == (not s2["real_scanner_utf16_detected"])

    # Scenario 3: loop/stall transcript detection without false positive
    s3 = by_id["loop_stall_transcript"]["receipt"]
    assert s3.get("spin_detected") is True
    assert s3["active_child_false_positive"] is False

    # Scenario 4: isolated branches pass, merged result fails
    s4 = by_id["cross_glob_semantic_breakage"]["receipt"]
    assert s4.get("branch_a_pass") is True
    assert s4.get("branch_b_pass") is True
    assert s4.get("merged_pass") is False

    # Scenario 5: board/plan disjointness drift detects collision and orphan
    s5_text = json.dumps(by_id["board_plan_disjointness_drift"]["receipt"]).lower()
    assert "collision" in s5_text or "overlap" in s5_text
    assert "orphan" in s5_text


def test_compare_parity_improvement_and_regression(tmp_path: Path) -> None:
    all_pass = {sid: True for sid in EXPECTED_SCENARIO_IDS}
    one_fail = copy.deepcopy(all_pass)
    one_fail["loop_stall_transcript"] = False

    base_pass_path = tmp_path / "base_pass.json"
    cand_pass_path = tmp_path / "cand_pass.json"
    base_fail_path = tmp_path / "base_fail.json"
    cand_fail_path = tmp_path / "cand_fail.json"
    out_json = tmp_path / "compare.json"
    out_md = tmp_path / "compare.md"

    base_pass_path.write_text(
        json.dumps(_make_synthetic_scorecard("v1.3.0", all_pass, wall_ms=10.0)),
        encoding="utf-8",
    )
    cand_pass_path.write_text(
        json.dumps(_make_synthetic_scorecard("v1.4.0", all_pass, wall_ms=12.0)),
        encoding="utf-8",
    )
    base_fail_path.write_text(
        json.dumps(_make_synthetic_scorecard("v1.3.0", one_fail, wall_ms=10.0)),
        encoding="utf-8",
    )
    cand_fail_path.write_text(
        json.dumps(_make_synthetic_scorecard("v1.4.0-rc1", one_fail, wall_ms=11.0)),
        encoding="utf-8",
    )

    # 1. Parity -> PASS (exit 0)
    parity = _run_cli(
        "compare",
        "--baseline",
        str(base_pass_path),
        "--candidate",
        str(cand_pass_path),
        "--json",
    )
    assert parity.returncode == 0, parity.stderr
    parity_data = json.loads(parity.stdout)
    assert EXPECTED_COMPARE_KEYS.issubset(parity_data.keys())
    assert parity_data["verdict"] == "PASS"
    assert parity_data["regressions"] == []
    assert parity_data["improvements"] == []
    assert parity_data["passed_delta"] == 0
    assert parity_data["pass_rate_delta"] == pytest.approx(0.0)
    for row in parity_data["scenarios"]:
        assert EXPECTED_COMPARE_SCENARIO_KEYS.issubset(row.keys())

    # 2. Improvement -> PASS (exit 0), scenario listed in improvements
    improved = _run_cli(
        "compare",
        "--baseline",
        str(base_fail_path),
        "--candidate",
        str(cand_pass_path),
        "--json",
    )
    assert improved.returncode == 0, improved.stderr
    improved_data = json.loads(improved.stdout)
    assert improved_data["verdict"] == "PASS"
    assert improved_data["regressions"] == []
    assert "loop_stall_transcript" in improved_data["improvements"]
    assert improved_data["passed_delta"] == 1

    # 3. Regression -> REGRESSION (exit 1), scenario listed in regressions + MD table
    regressed = _run_cli(
        "compare",
        "--baseline",
        str(base_pass_path),
        "--candidate",
        str(cand_fail_path),
        "--out-json",
        str(out_json),
        "--out-md",
        str(out_md),
        "--json",
    )
    assert regressed.returncode == 1, f"Expected exit 1 on regression, got {regressed.returncode}"
    regressed_data = json.loads(regressed.stdout)
    assert regressed_data["verdict"] == "REGRESSION"
    assert "loop_stall_transcript" in regressed_data["regressions"]
    assert regressed_data["passed_delta"] == -1

    assert out_json.is_file()
    assert json.loads(out_json.read_text(encoding="utf-8"))["verdict"] == "REGRESSION"

    assert out_md.is_file()
    md_text = out_md.read_text(encoding="utf-8")
    assert "REGRESSION" in md_text
    assert "loop_stall_transcript" in md_text
    assert "|" in md_text


def test_render_markdown_helpers() -> None:
    harness = _load_harness()
    all_pass = {sid: True for sid in EXPECTED_SCENARIO_IDS}
    base = _make_synthetic_scorecard("v1.0.0", all_pass)
    cand = _make_synthetic_scorecard("v1.1.0", all_pass)

    scorecard_md = harness.render_scorecard_markdown(base)
    assert isinstance(scorecard_md, str)
    assert "v1.0.0" in scorecard_md

    delta = harness.compare_scorecards(base, cand)
    compare_md = harness.render_compare_markdown(delta)
    assert isinstance(compare_md, str)
    assert "PASS" in compare_md


def test_safe_rmtree_removes_readonly_files(tmp_path: Path) -> None:
    harness = _load_harness()
    target = tmp_path / "readonly_tree"
    nested = target / "sub"
    nested.mkdir(parents=True)
    ro_file = nested / "locked.txt"
    ro_file.write_text("readonly fixture", encoding="utf-8")
    os.chmod(ro_file, stat.S_IREAD)
    os.chmod(nested, stat.S_IREAD | stat.S_IEXEC)

    harness.safe_rmtree(target)
    assert not target.exists()
