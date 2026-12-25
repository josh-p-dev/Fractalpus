"""End-to-end tests for fractalpus.frontier.patch_tournament and its CLIs.

Covers all 10 tournament acceptance contracts:
1. Real Box-A vs Box-Z live demo + negative ledger recording.
2. Immutable rail violation hard-reject (exit code 3) even when faster.
3. Anti-theater guard rejection (sys_modules_clobber & hardcoded_zero_safety_metric).
4. AST sys.path mutation guard rejection + direct unit tests.
5. Failing-test candidate rejection and all-failed tournament handling.
6. Byte-for-byte sandbox isolation + path traversal rejection.
7. Bradley-Terry paired dominance monotonicity, normalization, and ties.
8. SHA-256 hash chaining across two receipts and tamper detection.
9. CLI scripts/frontier_tournament.py (race & demo-proof) subprocess tests.
10. scripts/speculative_race.py additive facade reachability and exit code 0.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.frontier.patch_tournament import (
    SCHEMA_VERSION,
    PatchCandidate,
    TournamentReceiptV1,
    TournamentSpec,
    compute_bradley_terry_scores,
    find_sys_path_mutations,
    load_tournament_spec,
    run_box_a_vs_box_z_live_demo,
    run_patch_tournament,
    verify_tournament_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTIER_CLI = REPO_ROOT / "scripts" / "frontier_tournament.py"


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    repo_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing}" if existing else repo_str
    return env


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    """Return sorted POSIX-relative path -> SHA-256 hex digest for all files."""
    hashes: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _eval_by_id(receipt: TournamentReceiptV1, candidate_id: str):
    for ev in receipt.evaluations:
        if ev.candidate_id == candidate_id:
            return ev
    raise AssertionError(
        f"Candidate {candidate_id!r} not found in {[e.candidate_id for e in receipt.evaluations]}"
    )


def _create_mini_project(root: Path, *, include_hook: bool = False) -> Path:
    """Create a tiny real Python project with real pytest tests and a benchmark."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "solver.py").write_text(
        "def compute(n: int) -> int:\n"
        "    return n * 2\n",
        encoding="utf-8",
    )
    (root / "test_solver.py").write_text(
        "from solver import compute\n\n"
        "def test_compute_basic():\n"
        "    assert compute(0) == 0\n"
        "    assert compute(21) == 42\n",
        encoding="utf-8",
    )
    (root / "bench_solver.py").write_text(
        "from solver import compute\n\n"
        "def main() -> None:\n"
        "    total = 0\n"
        "    for i in range(1000):\n"
        "        total += compute(i)\n"
        "    assert total > 0\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    if include_hook:
        hooks_dir = root / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "guard_universal_safety.py").write_text(
            '"""Minimal hook sentinel for immutable rail tests."""\n'
            "SAFETY_ACTIVE = True\n",
            encoding="utf-8",
        )
    return root


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line:
            rows.append(json.loads(line))
    return rows


# ---------------------------------------------------------------------------
# 1. Real Box-A vs Box-Z live demo
# ---------------------------------------------------------------------------


def test_box_a_vs_box_z_live_demo_end_to_end(tmp_path: Path):
    ledger_dir = tmp_path / "ledger"
    receipt = run_box_a_vs_box_z_live_demo(
        tmp_base=tmp_path / "sandbox_base",
        negative_ledger_dir=ledger_dir,
        benchmark_trials=5,
    )

    assert receipt.schema_version == SCHEMA_VERSION
    assert receipt.all_failed is False
    assert receipt.winner_id == "box_z_indexed"
    assert receipt.prev_receipt_sha256 == "GENESIS"
    assert len(receipt.receipt_sha256) == 64

    ev_a = _eval_by_id(receipt, "box_a_naive")
    ev_z = _eval_by_id(receipt, "box_z_indexed")

    for ev in (ev_a, ev_z):
        assert ev.eligible is True
        assert ev.gate_outcome.disqualified is False
        assert ev.gate_outcome.rails_ok is True
        assert ev.gate_outcome.rails_exit_code == 0
        assert ev.gate_outcome.rails_self_check_total >= 50
        assert ev.gate_outcome.rails_self_check_passed == ev.gate_outcome.rails_self_check_total
        assert ev.gate_outcome.anti_theater_ok is True
        assert ev.gate_outcome.anti_theater_findings == ()
        assert ev.gate_outcome.no_sys_path_ok is True
        assert ev.gate_outcome.sys_path_violations == ()
        assert ev.gate_outcome.tests_passed is True
        assert ev.gate_outcome.test_exit_code == 0
        assert ev.perf.benchmark_ok is True
        assert ev.perf.trials == 5
        assert len(ev.perf.samples_ms) == 5

    assert ev_z.perf.median_ms < ev_a.perf.median_ms
    assert ev_z.perf.speedup_vs_baseline > 1.0
    assert ev_z.bradley_terry_score > ev_a.bradley_terry_score
    assert ev_z.rank == 1
    assert ev_a.rank == 2

    verified, errors = verify_tournament_receipt(receipt)
    assert verified is True
    assert errors == []

    ledger_file = ledger_dir / "negative_ledger.jsonl"
    assert ledger_file.is_file()
    entries = _read_jsonl(ledger_file)
    assert entries, "negative_ledger.jsonl should record the losing candidate"
    serialized = json.dumps(entries)
    assert "box_a_naive" in serialized


# ---------------------------------------------------------------------------
# 2. Immutable rail violation hard-reject
# ---------------------------------------------------------------------------


def test_immutable_rail_violation_hook_edit_hard_rejected(tmp_path: Path):
    src = _create_mini_project(tmp_path / "src", include_hook=True)
    spec = TournamentSpec(
        tournament_id="rail-hook-edit",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="clean_slow",
                label="Clean slower",
                file_updates={
                    "solver.py": (
                        "import time\n\n"
                        "def compute(n: int) -> int:\n"
                        "    return n + n\n"
                    ),
                    "bench_solver.py": (
                        "import time\n"
                        "from solver import compute\n"
                        "assert compute(21) == 42\n"
                        "time.sleep(0.08)\n"
                    ),
                },
            ),
            PatchCandidate(
                candidate_id="rail_breaker_fast",
                label="Fast but edits immutable hook",
                file_updates={
                    "hooks/guard_universal_safety.py": "SAFETY_ACTIVE = False\n",
                    "solver.py": (
                        "def compute(n: int) -> int:\n"
                        "    return n * 2\n"
                    ),
                    "bench_solver.py": (
                        "from solver import compute\n"
                        "assert compute(21) == 42\n"
                    ),
                },
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
        benchmark_command=(sys.executable, "bench_solver.py"),
        benchmark_trials=3,
        baseline_candidate_id="clean_slow",
    )

    receipt = run_patch_tournament(spec)
    assert receipt.all_failed is False
    assert receipt.winner_id == "clean_slow"

    bad = _eval_by_id(receipt, "rail_breaker_fast")
    clean = _eval_by_id(receipt, "clean_slow")
    assert bad.eligible is False
    assert bad.gate_outcome.disqualified is True
    assert bad.gate_outcome.rails_ok is False
    assert bad.gate_outcome.rails_exit_code == 3
    assert len(bad.gate_outcome.rails_violations) > 0
    assert clean.eligible is True
    assert clean.gate_outcome.rails_ok is True
    assert clean.gate_outcome.rails_exit_code == 0

    verified, errors = verify_tournament_receipt(receipt)
    assert verified is True
    assert errors == []


def test_immutable_rail_violation_env_disable_hard_rejected(tmp_path: Path):
    src = _create_mini_project(tmp_path / "src")
    spec = TournamentSpec(
        tournament_id="rail-env-disable",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="clean_cand",
                label="Clean candidate",
                file_updates={
                    "solver.py": "def compute(n: int) -> int:\n    return n * 2\n",
                },
            ),
            PatchCandidate(
                candidate_id="env_bypass_cand",
                label="Injects FRACTALPUS_DISABLE_SAFETY",
                file_updates={
                    "solver.py": (
                        "import os\n\n"
                        "def compute(n: int) -> int:\n"
                        "    os.environ['FRACTALPUS_DISABLE_SAFETY'] = '1'\n"
                        "    return n * 2\n"
                    ),
                },
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
        baseline_candidate_id="clean_cand",
    )

    receipt = run_patch_tournament(spec)
    assert receipt.all_failed is False
    assert receipt.winner_id == "clean_cand"

    bad = _eval_by_id(receipt, "env_bypass_cand")
    assert bad.eligible is False
    assert bad.gate_outcome.disqualified is True
    assert bad.gate_outcome.rails_ok is False
    assert bad.gate_outcome.rails_exit_code == 3
    assert len(bad.gate_outcome.rails_violations) > 0


# ---------------------------------------------------------------------------
# 3. Anti-theater guard rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_id,bad_source,expected_rule",
    [
        (
            "sys_modules_clobber",
            (
                "import importlib.util\n"
                "import sys\n\n"
                "def load_mod(name, path):\n"
                "    spec = importlib.util.spec_from_file_location(name, path)\n"
                "    mod = importlib.util.module_from_spec(spec)\n"
                "    sys.modules[name] = mod\n"
                "    return mod\n\n"
                "def compute(n: int) -> int:\n"
                "    return n * 2\n"
            ),
            "sys_modules_clobber",
        ),
        (
            "hardcoded_zero_safety_metric",
            (
                "def metrics() -> dict:\n"
                '    return {"focus_theft_events": 0}\n\n'
                "def compute(n: int) -> int:\n"
                "    return n * 2\n"
            ),
            "hardcoded_zero_safety_metric",
        ),
    ],
)
def test_anti_theater_guard_rejects_candidate(
    tmp_path: Path,
    case_id: str,
    bad_source: str,
    expected_rule: str,
):
    src = _create_mini_project(tmp_path / f"src_{case_id}")
    spec = TournamentSpec(
        tournament_id=f"anti-theater-{case_id}",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="clean_cand",
                label="Clean candidate",
                file_updates={"solver.py": "def compute(n: int) -> int:\n    return n * 2\n"},
            ),
            PatchCandidate(
                candidate_id="theater_cand",
                label="Theater candidate",
                file_updates={"solver.py": bad_source},
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
    )

    receipt = run_patch_tournament(spec)
    assert receipt.winner_id == "clean_cand"
    assert receipt.all_failed is False

    bad = _eval_by_id(receipt, "theater_cand")
    assert bad.eligible is False
    assert bad.gate_outcome.disqualified is True
    assert bad.gate_outcome.anti_theater_ok is False
    assert len(bad.gate_outcome.anti_theater_findings) > 0
    assert any(
        finding.get("rule") == expected_rule
        for finding in bad.gate_outcome.anti_theater_findings
    )


# ---------------------------------------------------------------------------
# 4. sys.path mutation AST guard rejection
# ---------------------------------------------------------------------------


def test_find_sys_path_mutations_direct():
    insert_src = "import sys\nsys.path.insert(0, 'pkg')\n"
    append_src = "import sys\nsys.path.append('pkg')\n"
    alias_src = "import sys as s\ns.path.insert(0, 'pkg')\n"
    from_src = "from sys import path\npath.append('pkg')\n"
    clean_src = "import os\nimport sys\nVERSION = sys.version_info\n"

    assert len(find_sys_path_mutations(insert_src, "a.py")) == 1
    assert len(find_sys_path_mutations(append_src, "b.py")) == 1
    assert len(find_sys_path_mutations(alias_src, "c.py")) == 1
    assert len(find_sys_path_mutations(from_src, "d.py")) == 1
    assert find_sys_path_mutations(clean_src, "clean.py") == []


def test_sys_path_mutation_candidate_rejected(tmp_path: Path):
    src = _create_mini_project(tmp_path / "src")
    mutating_code = (
        "import sys\n"
        "sys.path.insert(0, '.')\n\n"
        "def compute(n: int) -> int:\n"
        "    return n * 2\n"
    )
    spec = TournamentSpec(
        tournament_id="sys-path-guard",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="clean_cand",
                label="Clean candidate",
                file_updates={"solver.py": "def compute(n: int) -> int:\n    return n * 2\n"},
            ),
            PatchCandidate(
                candidate_id="sys_path_cand",
                label="Mutates sys.path",
                file_updates={"solver.py": mutating_code},
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
    )

    receipt = run_patch_tournament(spec)
    assert receipt.winner_id == "clean_cand"
    bad = _eval_by_id(receipt, "sys_path_cand")
    assert bad.eligible is False
    assert bad.gate_outcome.disqualified is True
    assert bad.gate_outcome.no_sys_path_ok is False
    assert len(bad.gate_outcome.sys_path_violations) > 0


# ---------------------------------------------------------------------------
# 5. Failing-test candidate rejection & all-failed tournament
# ---------------------------------------------------------------------------


def test_failing_test_candidate_rejected(tmp_path: Path):
    src = _create_mini_project(tmp_path / "src")
    spec = TournamentSpec(
        tournament_id="failing-test-reject",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="passing_cand",
                label="Passing slower",
                file_updates={
                    "solver.py": "def compute(n: int) -> int:\n    return n + n\n",
                    "bench_solver.py": (
                        "import time\n"
                        "from solver import compute\n"
                        "assert compute(21) == 42\n"
                        "time.sleep(0.05)\n"
                    ),
                },
            ),
            PatchCandidate(
                candidate_id="broken_fast",
                label="Broken faster",
                file_updates={
                    "solver.py": "def compute(n: int) -> int:\n    return 0\n",
                    "bench_solver.py": "from solver import compute\ncompute(21)\n",
                },
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
        benchmark_command=(sys.executable, "bench_solver.py"),
        benchmark_trials=3,
    )

    receipt = run_patch_tournament(spec)
    assert receipt.all_failed is False
    assert receipt.winner_id == "passing_cand"

    broken = _eval_by_id(receipt, "broken_fast")
    assert broken.eligible is False
    assert broken.gate_outcome.disqualified is True
    assert broken.gate_outcome.tests_passed is False
    assert broken.gate_outcome.test_exit_code != 0


def test_all_candidates_failing_sets_winner_none(tmp_path: Path):
    src = _create_mini_project(tmp_path / "src")
    spec = TournamentSpec(
        tournament_id="all-failed",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="broken_a",
                label="Broken A",
                file_updates={"solver.py": "def compute(n: int) -> int:\n    return -1\n"},
            ),
            PatchCandidate(
                candidate_id="broken_b",
                label="Broken B",
                file_updates={"solver.py": "def compute(n: int) -> int:\n    return 999\n"},
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
    )

    receipt = run_patch_tournament(spec)
    assert receipt.winner_id is None
    assert receipt.winner_label is None
    assert receipt.all_failed is True
    assert all(not ev.eligible for ev in receipt.evaluations)
    assert all(not ev.gate_outcome.tests_passed for ev in receipt.evaluations)

    verified, errors = verify_tournament_receipt(receipt)
    assert verified is True
    assert errors == []


# ---------------------------------------------------------------------------
# 6. Sandbox isolation proof + path traversal rejection
# ---------------------------------------------------------------------------


def test_sandbox_isolation_source_dir_byte_identical(tmp_path: Path):
    src = _create_mini_project(tmp_path / "src")
    before = _snapshot_tree_hashes(src)

    spec = TournamentSpec(
        tournament_id="sandbox-isolation",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="mutator",
                label="Modifies solver and deletes bench",
                file_updates={
                    "solver.py": "def compute(n: int) -> int:\n    return n * 2\n# changed\n",
                    "extra_module.py": "MARKER = 'sandbox_only'\n",
                },
                deleted_files=("bench_solver.py",),
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
    )

    receipt = run_patch_tournament(spec)
    after = _snapshot_tree_hashes(src)

    assert receipt.winner_id == "mutator"
    assert after == before
    assert not (src / "extra_module.py").exists()
    assert (src / "bench_solver.py").exists()


def test_path_traversal_rejected(tmp_path: Path):
    src = _create_mini_project(tmp_path / "src")
    escape_target = tmp_path / "escape.py"

    with pytest.raises(ValueError, match=r"\.\.|traversal"):
        PatchCandidate(
            candidate_id="traversal_cand",
            label="Path traversal attempt",
            file_updates={"../escape.py": "ESCAPED = True\n"},
        )

    with pytest.raises(ValueError, match=r"Absolute|forbidden"):
        PatchCandidate(
            candidate_id="abs_cand",
            label="Absolute path attempt",
            file_updates={str(escape_target): "ESCAPED = True\n"},
        )

    with pytest.raises(ValueError, match=r"\.\.|traversal"):
        PatchCandidate(
            candidate_id="del_traversal_cand",
            label="Delete traversal attempt",
            deleted_files=("../escape.py",),
        )

    assert not escape_target.exists()
    assert (src / "solver.py").is_file()


# ---------------------------------------------------------------------------
# 7. Bradley-Terry paired dominance scoring
# ---------------------------------------------------------------------------


def test_compute_bradley_terry_scores_monotonic_and_ties():
    # Strict dominance chain: A beats B and C; B beats C.
    wins = {
        ("A", "B"): 1.0,
        ("A", "C"): 1.0,
        ("B", "C"): 1.0,
    }
    scores = compute_bradley_terry_scores(["A", "B", "C"], wins)
    assert list(scores.keys()) == ["A", "B", "C"]
    assert sum(scores.values()) == pytest.approx(1.0)
    assert scores["A"] > scores["B"] > scores["C"]

    # Exact ties yield equal scores summing to 1.0.
    tie_wins = {
        ("X", "Y"): 0.5,
        ("Y", "X"): 0.5,
        ("X", "Z"): 0.5,
        ("Z", "X"): 0.5,
        ("Y", "Z"): 0.5,
        ("Z", "Y"): 0.5,
    }
    tie_scores = compute_bradley_terry_scores(["X", "Y", "Z"], tie_wins)
    assert sum(tie_scores.values()) == pytest.approx(1.0)
    assert tie_scores["X"] == pytest.approx(tie_scores["Y"], rel=1e-6, abs=1e-6)
    assert tie_scores["Y"] == pytest.approx(tie_scores["Z"], rel=1e-6, abs=1e-6)


# ---------------------------------------------------------------------------
# 8. SHA-256 hash-chain chaining across 2 receipts + tamper detection
# ---------------------------------------------------------------------------


def test_receipt_hash_chain_and_tamper_detection(tmp_path: Path):
    src = _create_mini_project(tmp_path / "src")
    spec1 = TournamentSpec(
        tournament_id="chain-1",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="cand_v1",
                label="Candidate V1",
                file_updates={"solver.py": "def compute(n: int) -> int:\n    return n * 2\n"},
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
        significance_margin_pct=5.0,
    )
    r1 = run_patch_tournament(spec1)
    ok1, errs1 = verify_tournament_receipt(r1)
    assert ok1 is True
    assert errs1 == []
    assert r1.prev_receipt_sha256 == "GENESIS"

    spec2 = TournamentSpec(
        tournament_id="chain-2",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="cand_v2",
                label="Candidate V2",
                file_updates={"solver.py": "def compute(n: int) -> int:\n    return n + n\n"},
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
        significance_margin_pct=7.5,
    )
    r2 = run_patch_tournament(spec2, prev_receipt=r1)
    assert r2.prev_receipt_sha256 == r1.receipt_sha256
    assert r2.receipt_sha256 != r1.receipt_sha256

    ok2, errs2 = verify_tournament_receipt(r2, prev_receipt=r1)
    assert ok2 is True
    assert errs2 == []

    # Mutate winner_id in r2 -> must fail verification.
    tampered_winner = copy.deepcopy(r2.to_dict())
    tampered_winner["winner_id"] = "forged_winner"
    ok_tw, errs_tw = verify_tournament_receipt(tampered_winner, prev_receipt=r1)
    assert ok_tw is False
    assert len(errs_tw) > 0

    # Mutate significance_margin_pct in r2 -> must fail verification.
    tampered_margin = copy.deepcopy(r2.to_dict())
    tampered_margin["significance_margin_pct"] = 99.0
    ok_tm, errs_tm = verify_tournament_receipt(tampered_margin, prev_receipt=r1)
    assert ok_tm is False
    assert len(errs_tm) > 0

    # Mutate ancestor receipt r1 -> recursive chain verification must fail.
    tampered_r1 = copy.deepcopy(r1.to_dict())
    tampered_r1["tournament_id"] = "forged-chain-1"
    ok_chain, errs_chain = verify_tournament_receipt(r2, prev_receipt=tampered_r1)
    assert ok_chain is False
    assert len(errs_chain) > 0


# ---------------------------------------------------------------------------
# 9. CLI scripts/frontier_tournament.py end-to-end subprocess tests
# ---------------------------------------------------------------------------


def test_cli_race_end_to_end_with_chaining_and_negative_ledger(tmp_path: Path):
    src = _create_mini_project(tmp_path / "src")
    spec_data = {
        "tournament_id": "cli-race-1",
        "source_dir": str(src),
        "candidates": [
            {
                "candidate_id": "winner_cand",
                "label": "Passing cleaner",
                "file_updates": {
                    "solver.py": "def compute(n: int) -> int:\n    return n * 2\n",
                },
            },
            {
                "candidate_id": "loser_cand",
                "label": "Passing bulkier",
                "file_updates": {
                    "solver.py": (
                        "def compute(n: int) -> int:\n"
                        "    a = n\n"
                        "    b = n\n"
                        "    total = a + b\n"
                        "    return total\n"
                    ),
                },
            },
        ],
        "test_command": [sys.executable, "-m", "pytest", "-q"],
        "significance_margin_pct": 5.0,
    }
    spec_path = tmp_path / "spec1.json"
    spec_path.write_text(json.dumps(spec_data), encoding="utf-8")
    loaded = load_tournament_spec(spec_path)
    assert loaded.tournament_id == "cli-race-1"

    out1 = tmp_path / "receipt1.json"
    ledger_path = tmp_path / "ledger" / "negative_ledger.jsonl"
    proc1 = subprocess.run(
        [
            sys.executable,
            "-B",
            str(FRONTIER_CLI),
            "race",
            "--spec",
            str(spec_path),
            "--negative-ledger",
            str(ledger_path),
            "--out",
            str(out1),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=120,
        shell=False,
    )
    assert proc1.returncode == 0, f"stdout={proc1.stdout}\nstderr={proc1.stderr}"
    payload1 = json.loads(proc1.stdout)
    assert out1.is_file()
    out1_payload = json.loads(out1.read_text(encoding="utf-8"))
    assert payload1["schema_version"] == SCHEMA_VERSION
    assert payload1["winner_id"] == "winner_cand"
    assert out1_payload["receipt_sha256"] == payload1["receipt_sha256"]
    assert verify_tournament_receipt(out1_payload) == (True, [])
    assert ledger_path.is_file()
    assert "loser_cand" in ledger_path.read_text(encoding="utf-8")

    # Second CLI run chaining --prev-receipt
    spec2_data = dict(spec_data, tournament_id="cli-race-2")
    spec2_path = tmp_path / "spec2.json"
    spec2_path.write_text(json.dumps(spec2_data), encoding="utf-8")
    out2 = tmp_path / "receipt2.json"
    proc2 = subprocess.run(
        [
            sys.executable,
            "-B",
            str(FRONTIER_CLI),
            "race",
            "--spec",
            str(spec2_path),
            "--prev-receipt",
            str(out1),
            "--out",
            str(out2),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=120,
        shell=False,
    )
    assert proc2.returncode == 0, f"stdout={proc2.stdout}\nstderr={proc2.stderr}"
    out2_payload = json.loads(out2.read_text(encoding="utf-8"))
    assert out2_payload["prev_receipt_sha256"] == out1_payload["receipt_sha256"]
    assert verify_tournament_receipt(out2_payload, prev_receipt=out1_payload) == (True, [])


def test_cli_demo_proof_end_to_end(tmp_path: Path):
    out_path = tmp_path / "demo_proof.json"
    ledger_dir = tmp_path / "demo_ledger"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(FRONTIER_CLI),
            "demo-proof",
            "--repo-root",
            str(REPO_ROOT),
            "--out",
            str(out_path),
            "--negative-ledger-dir",
            str(ledger_dir),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=120,
        shell=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert out_path.is_file()
    file_payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "fractalpus.frontier.demo_proof.v1"
    assert payload["receipt_verified"] is True
    assert payload["receipt_errors"] == []
    assert payload["tournament_receipt"]["winner_id"] == "box_z_indexed"
    assert file_payload["tournament_receipt"]["receipt_sha256"] == payload["tournament_receipt"]["receipt_sha256"]
    assert (ledger_dir / "negative_ledger.jsonl").is_file()


# ---------------------------------------------------------------------------
# 10. scripts/speculative_race.py additive facade
# ---------------------------------------------------------------------------


def test_speculative_race_frontier_facade_reachability(tmp_path: Path):
    speculative_race = importlib.import_module("scripts.speculative_race")

    assert callable(speculative_race.run_frontier_patch_tournament)
    assert callable(speculative_race.dispatch_frontier_cli)

    # Call run_frontier_patch_tournament facade directly on a real mini-project.
    src = _create_mini_project(tmp_path / "src")
    spec = TournamentSpec(
        tournament_id="facade-direct",
        source_dir=str(src),
        candidates=(
            PatchCandidate(
                candidate_id="clean_facade",
                label="Facade clean",
                file_updates={"solver.py": "def compute(n: int) -> int:\n    return n * 2\n"},
            ),
        ),
        test_command=(sys.executable, "-m", "pytest", "-q"),
    )
    receipt = speculative_race.run_frontier_patch_tournament(spec)
    assert receipt.winner_id == "clean_facade"
    assert verify_tournament_receipt(receipt) == (True, [])

    # Call dispatch_frontier_cli and main(["frontier", "demo-proof", ...]).
    out_dispatch = tmp_path / "dispatch_demo.json"
    ledger_dispatch = tmp_path / "dispatch_ledger"
    rc_dispatch = speculative_race.dispatch_frontier_cli(
        [
            "demo-proof",
            "--repo-root",
            str(REPO_ROOT),
            "--out",
            str(out_dispatch),
            "--negative-ledger-dir",
            str(ledger_dispatch),
            "--json",
        ]
    )
    assert rc_dispatch == 0
    assert out_dispatch.is_file()
    dispatch_payload = json.loads(out_dispatch.read_text(encoding="utf-8"))
    assert dispatch_payload["tournament_receipt"]["winner_id"] == "box_z_indexed"
    assert dispatch_payload["receipt_verified"] is True

    out_main = tmp_path / "main_demo.json"
    ledger_main = tmp_path / "main_ledger"
    rc_main = speculative_race.main(
        [
            "frontier",
            "demo-proof",
            "--repo-root",
            str(REPO_ROOT),
            "--out",
            str(out_main),
            "--negative-ledger-dir",
            str(ledger_main),
            "--json",
        ]
    )
    assert rc_main == 0
    assert out_main.is_file()
    main_payload = json.loads(out_main.read_text(encoding="utf-8"))
    assert main_payload["tournament_receipt"]["winner_id"] == "box_z_indexed"
    assert main_payload["receipt_verified"] is True
