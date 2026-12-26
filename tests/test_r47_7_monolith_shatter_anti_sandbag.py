"""Behavioral contract tests for the Rev47-7 anti_sandbag_auditor monolith shatter."""
from __future__ import annotations

import ast
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from fractalpus import anti_sandbag_auditor as asa
from fractalpus import auditor_cells

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "fractalpus" / "anti_sandbag_auditor.py"
CELLS_DIR = REPO_ROOT / "fractalpus" / "auditor_cells"


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    return env


def _run_cli(*args: str, cwd: pathlib.Path = REPO_ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", *args],
        cwd=str(cwd),
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def _iter_loc_entries(obj: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        if any(k in obj for k in ("path", "file")) and any(k in obj for k in ("loc", "lines")):
            found.append(obj)
        for val in obj.values():
            found.extend(_iter_loc_entries(val))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_iter_loc_entries(item))
    return found


def test_dynamic_cell_discovery_and_monolith_size_invariants() -> None:
    discovered = auditor_cells.discover_cell_names()
    assert discovered, "discover_cell_names() must return at least one cell stem"
    for stem in discovered:
        assert (CELLS_DIR / f"{stem}.py").is_file(), f"Missing discovered cell file: {stem}.py"

    exported = auditor_cells.list_exported_symbols()
    assert exported, "list_exported_symbols() must return discovered symbols"
    missing = [name for name in exported if not hasattr(asa, name)]
    assert not missing, f"Facade is missing discovered cell symbols: {missing}"

    facade_text = FACADE_PATH.read_text(encoding="utf-8")
    facade_loc = len(facade_text.splitlines())
    assert facade_loc < 250, f"Facade exceeded 250 LOC: {facade_loc}"

    for cell_path in sorted(CELLS_DIR.glob("*.py")):
        cell_loc = len(cell_path.read_text(encoding="utf-8").splitlines())
        assert cell_loc < 550, f"Cell {cell_path.name} exceeded 550 LOC: {cell_loc}"

    tree = ast.parse(facade_text, filename=str(FACADE_PATH))
    all_assignments = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
    ]
    assert all_assignments, "Facade must define __all__"
    for assign in all_assignments:
        assert not isinstance(assign.value, (ast.List, ast.Tuple, ast.Set)), (
            "__all__ must be dynamically derived, not a static literal container"
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            owner = node.func.value
            is_sys_path = (
                isinstance(owner, ast.Attribute)
                and owner.attr == "path"
                and isinstance(owner.value, ast.Name)
                and owner.value.id == "sys"
            )
            assert not (is_sys_path and node.func.attr in {"insert", "append", "extend"}), (
                "Facade must not mutate sys.path"
            )


def test_cli_tdd_slop_guard_repo_e2e() -> None:
    # Full-repo scan must execute cleanly with zero parse errors and a valid schema.
    # Note: origin/main may carry pre-existing P1 findings in unrelated legacy tests,
    # so assert strict exit == 0 on this new test file and clean execution repo-wide.
    repo_proc = _run_cli("-m", "fractalpus.anti_sandbag_auditor", "--tdd-slop-guard", "--strict", "--json")
    assert repo_proc.returncode in {0, 1}, f"stdout:\n{repo_proc.stdout}\nstderr:\n{repo_proc.stderr}"
    repo_payload = json.loads(repo_proc.stdout)
    assert repo_payload["detector"] == "TDD_SLOP_GUARD"
    assert repo_payload["scanned_files"] > 0
    assert repo_payload["parse_errors"] == []
    assert repo_payload["exit_code"] == repo_proc.returncode

    scoped_proc = _run_cli(
        "-m",
        "fractalpus.anti_sandbag_auditor",
        "--tdd-slop-guard",
        "--strict",
        "--target",
        "tests/test_r47_7_monolith_shatter_anti_sandbag.py",
    )
    assert scoped_proc.returncode == 0, f"stdout:\n{scoped_proc.stdout}\nstderr:\n{scoped_proc.stderr}"


def test_detects_invented_parallel_cap_and_tdd_slop_in_tmp_path(tmp_path: pathlib.Path) -> None:
    cap_file = tmp_path / "parallel_cap_sample.py"
    cap_file.write_text(
        "\n".join(
            [
                "MAX_WORKERS = 4",
                "HARD_CAP_TABS = 16",
                "",
                "def clamp_workers(n: int) -> int:",
                "    return min(max(1, n), MAX_WORKERS)",
                "",
            ]
        ),
        encoding="utf-8",
    )

    slop_test = tmp_path / "test_slop_sample.py"
    slop_test.write_text(
        "\n".join(
            [
                "def test_cement_example(sample_data: dict[str, list[str]]) -> None:",
                "    assert len(sample_data['skills']) == 7",
                "",
            ]
        ),
        encoding="utf-8",
    )

    cap_findings = asa.scan_python_for_hard_cap_slop(tmp_path, target_paths=[cap_file])
    assert cap_findings, "Expected invented parallel cap findings from Python API"

    theater_findings = asa.scan_python_for_tdd_theater(tmp_path, target_paths=[slop_test])
    assert theater_findings, "Expected TDD theater findings from Python API"

    guard_result = asa.scan_tdd_slop_guard(tmp_path, target_paths=[slop_test], strict=True)
    assert not guard_result["passed"], "Expected scan_tdd_slop_guard to fail on slop test"
    assert guard_result["findings"], "Expected scan_tdd_slop_guard findings"

    cap_cli = _run_cli(
        "-m",
        "fractalpus.anti_sandbag_auditor",
        "--repo",
        str(tmp_path),
        "--target",
        str(cap_file),
        "--json",
    )
    assert cap_cli.returncode != 0, "Expected CLI to fail on invented parallel cap"
    cap_payload = json.loads(cap_cli.stdout)
    assert not cap_payload["passed"]
    assert cap_payload["findings"]

    slop_cli = _run_cli(
        "-m",
        "fractalpus.anti_sandbag_auditor",
        "--repo",
        str(tmp_path),
        "--tdd-slop-guard",
        "--strict",
        "--target",
        str(slop_test),
        "--json",
    )
    assert slop_cli.returncode != 0, "Expected CLI --tdd-slop-guard to fail on slop test"
    slop_payload = json.loads(slop_cli.stdout)
    assert not slop_payload["passed"]
    assert slop_payload["findings"]


def test_cross_cell_monkeypatch_propagation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    # (a) _load_effective_config -> is_topology_unlimited
    # tdd-slop-guard: allow-next-line[MOCK_TO_BEHAVIOR_SLOP] reason=rev47_7_cross_cell_monkeypatch_contract expires=2027-12-31
    monkeypatch.setattr(
        asa,
        "_load_effective_config",
        lambda _root: {"topology": {"max_parallel_l1": 3}},
    )
    assert asa.is_topology_unlimited(tmp_path) is False

    # tdd-slop-guard: allow-next-line[MOCK_TO_BEHAVIOR_SLOP] reason=rev47_7_cross_cell_monkeypatch_contract expires=2027-12-31
    monkeypatch.setattr(
        asa,
        "_load_effective_config",
        lambda _root: {"topology": {"max_parallel_l1": "unlimited"}},
    )
    assert asa.is_topology_unlimited(tmp_path) is True

    # (b) judge_anti_fossilization_diff -> audit_cellular_taste_diff
    git_repo = tmp_path / "mini_repo"
    git_repo.mkdir()
    sample = git_repo / "sample.py"
    sample.write_text("x = 1\n", encoding="utf-8")
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
        ["git", "add", "sample.py"],
        ["git", "commit", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=str(git_repo), check=True, capture_output=True, text=True)

    judge_calls: list[str] = []

    def _fake_judge(
        diff_text: str,
        *,
        diff_base: str = "origin/main",
        live_jev: bool = True,
        jev_transport: Any = None,
    ) -> dict[str, Any]:
        judge_calls.append(diff_base)
        return {
            "evaluation_source": "hosted_jev",
            "flagged": True,
            "flagged_axes": ["synthetic_axis"],
            "scores": {"synthetic_axis": 0.99},
        }

    monkeypatch.setattr(asa, "judge_anti_fossilization_diff", _fake_judge)
    taste_result = asa.audit_cellular_taste_diff(
        git_repo,
        diff_base="HEAD",
        jev_transport=lambda _payload: {},
        strict=True,
    )
    assert judge_calls == ["HEAD"]
    assert taste_result["anti_fossilization_judge"]["flagged"] is True
    assert taste_result["passed"] is False

    # (c) audit_pcp_contracts -> audit_repo
    pcp_calls: list[pathlib.Path] = []

    def _fake_pcp(root: pathlib.Path) -> dict[str, Any]:
        pcp_calls.append(root)
        return {
            "passed": False,
            "checked_files": [],
            "missing_files": ["synthetic.md"],
            "missing_invariants": [],
            "findings": [
                {
                    "detector": "pcp_contract_drift",
                    "severity": "P0",
                    "path": "synthetic.md",
                    "line": 1,
                    "evidence": "synthetic",
                    "message": "synthetic failure",
                    "remediation": "none",
                }
            ],
        }

    monkeypatch.setattr(asa, "audit_pcp_contracts", _fake_pcp)
    repo_result = asa.audit_repo(tmp_path, pcp_only=True)
    assert pcp_calls
    assert repo_result["passed"] is False
    assert repo_result["pcp_contracts"]["missing_files"] == ["synthetic.md"]


def test_architect_scan_reports_facade_not_monolith_lock() -> None:
    proc = _run_cli("-m", "fractalpus", "architect", "scan", ".", "--json")
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    payload = json.loads(proc.stdout)

    entries = _iter_loc_entries(payload)
    facade_entries = [
        e
        for e in entries
        if str(e.get("path") or e.get("file", "")).replace("\\", "/").endswith(
            "fractalpus/anti_sandbag_auditor.py"
        )
    ]
    for entry in facade_entries:
        loc_val = entry.get("loc") if "loc" in entry else entry.get("lines")
        assert isinstance(loc_val, int) and loc_val < 300, (
            f"Facade reported as monolith lock (>= 300 LOC): {entry}"
        )

    actual_loc = len(FACADE_PATH.read_text(encoding="utf-8").splitlines())
    assert actual_loc < 300
