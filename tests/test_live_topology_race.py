"""Mutation tests for the real 3-way live engineering race harness."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

# Import harness module directly from repo scripts/
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import speculative_race as ltr  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_buggy_repo(tmp_path: Path) -> tuple[Path, str]:
    """Create a real temporary git repo with a failing bug + hidden test."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    (repo / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    # Intentional bug: subtracts instead of adds\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    (repo / "test_calc.py").write_text(
        "from calc import add\n\n"
        "def test_add_positive():\n"
        "    assert add(2, 3) == 5\n\n"
        "def test_add_negative():\n"
        "    assert add(-1, 4) == 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", "calc.py", "test_calc.py")
    _git(repo, "commit", "-m", "initial buggy repo")
    base_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha


def test_mutation_judge_scores_pass_fail_and_timeout(tmp_path: Path) -> None:
    """Real git repo mutation test:
    - fractalpus_4tier: real passing patch -> PASS (evidence_mode == "live")
    - flat_dag_successor: plausible WRONG patch -> FAIL and drops ranking
    - heterarchy: timeout / no patch -> recorded on board, never dropped/padded,
      and heterarchy_finished_third: true on line 1 of summary.
    """
    repo, base_sha = _init_buggy_repo(tmp_path)
    state_dir = tmp_path / "race_state"

    spec = {
        "race_id": "mut-001",
        "mode": "live_issue",
        "rehearsal": False,
        "rotation": 0,
        "acceptance_cmd": [sys.executable, "-m", "pytest", "test_calc.py", "-v"],
    }

    def fake_runner(
        contestant: str,
        wt_path: Path,
        c_state_dir: Path,
    ) -> tuple[str, float, str, ltr.CostBreakdown]:
        if contestant == "fractalpus_4tier":
            (wt_path / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n",
                encoding="utf-8",
            )
            return "completed", 1.25, "", ltr.CostBreakdown(worker_calls=1, coordination=0.5)
        if contestant == "flat_dag_successor":
            # Plausible-looking wrong patch: passes nothing (multiplies instead)
            (wt_path / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            return "completed", 0.75, "", ltr.CostBreakdown(worker_calls=1)
        if contestant == "heterarchy":
            # Times out with no patch produced
            return "timeout", 120.0, "timed out after 120s", ltr.CostBreakdown(worker_calls=1, idle_waits=10)
        raise AssertionError(f"unexpected contestant: {contestant}")

    report = ltr.run_live_race(
        repo_root=repo,
        base_ref=base_sha,
        spec=spec,
        state_dir=state_dir,
        runner_override=fake_runner,
    )

    assert report["heterarchy_finished_third"] is True
    assert report["winner"] == "fractalpus_4tier"
    # Never simulated
    assert report["evidence_mode"] != "simulated"

    by_name = {r["contestant"]: r for r in report["results"]}
    assert set(by_name.keys()) == set(ltr.CONTESTANTS)

    # A: PASS, live
    a = by_name["fractalpus_4tier"]
    assert a["rank"] == 1
    assert a["evidence_mode"] == "live"
    assert a["acceptance"]["passed"] is True
    assert a["acceptance"]["passed_checks"] == 2
    assert a["acceptance"]["total_checks"] == 2

    # B: plausible WRONG patch -> FAIL, rank 2, live
    b = by_name["flat_dag_successor"]
    assert b["rank"] == 2
    assert b["evidence_mode"] == "live"
    assert b["acceptance"]["passed"] is False
    assert b["acceptance"]["passed_checks"] == 0
    assert b["patch_produced"] is True

    # C: timeout / no patch -> still on the board at rank 3, never dropped
    c = by_name["heterarchy"]
    assert c["rank"] == 3
    assert c["status"] == "timeout"
    assert c["evidence_mode"] == "failed"
    assert c["patch_produced"] is False
    assert c["acceptance"] is None

    # First line of summary reports heterarchy_finished_third: true
    summary = ltr.format_text_summary(report)
    first_line = summary.splitlines()[0]
    assert first_line == "heterarchy_finished_third: true"

    # Frontier feedback schema written and compatible
    saved_report = json.loads((state_dir / "race_report.json").read_text(encoding="utf-8"))
    fb = saved_report["frontier_feedback"]
    assert fb["schema"] == "fractalpus.live_topology_race.v1"
    assert fb["heterarchy_finished_third"] is True
    assert fb["scored_holdout"] is True
    assert set(fb["scores"].keys()) == set(ltr.CONTESTANTS)

    # Blind manifest maps anonymized patch IDs back to contestants
    blind_map = json.loads((state_dir / "blind_manifest.json").read_text(encoding="utf-8"))
    assert len(blind_map) == 3
    assert set(blind_map.values()) == set(ltr.CONTESTANTS)


def test_rotated_order_and_rehearsal_flag(tmp_path: Path) -> None:
    assert ltr.rotated_order(rotation=0) == ["fractalpus_4tier", "flat_dag_successor", "heterarchy"]
    assert ltr.rotated_order(rotation=1) == ["flat_dag_successor", "heterarchy", "fractalpus_4tier"]
    assert ltr.rotated_order(rotation=2) == ["heterarchy", "fractalpus_4tier", "flat_dag_successor"]
