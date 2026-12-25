"""Comprehensive offline pytest suite for W13.2 RSI engine & routing bandit hardening.

Covers:
1. Duplicate (task_id, arm, commit_sha) rejection (explicit ``arm`` and ``procedure`` fallback).
2. Spoofed ``multi_shift_replicated=True`` rejection without >= 2 distinct shift receipts.
3. Genuine >= 2 distinct shift receipts producing ``ACCELERATED`` on a non-ceiling suite.
4. Ceiling preservation in both ``summarize_24_results`` and ``summarize_recursion_results``.
5. Horizon amortization (``n_horizon``) arithmetic and invalid input rejection.
6. ``mine_git_benchmark_tasks`` on a temporary git repo plus ``--mine-git-tasks`` CLI.
7. ``record_dispatch_outcome`` validation, JSONL persistence, and coexistence with legacy rows.
8. ``harvest_ops_outcomes`` extraction, error tolerance, idempotent dedup, promotion gate, and CLI.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import routing_bandit as rb  # noqa: E402
from benchmarks.rsi import rsi_recursion_experiment as exp  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    """Run a git command inside ``repo`` and return stripped stdout."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, (
        f"git {' '.join(args)} failed (rc={proc.returncode}): "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    return proc.stdout.strip()


def _init_temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Duplicate (task_id, arm, commit_sha) rejection
# ---------------------------------------------------------------------------


def test_duplicate_trial_rejected_with_explicit_arm() -> None:
    rows = [
        {
            "task_id": "t1",
            "arm": "arm_c",
            "procedure": "P0",
            "commit_sha": "abc123",
            "passed": True,
            "wall_sec": 100.0,
            "shift_id": "shift-1",
        },
        {
            "task_id": "t1",
            "arm": "arm_c",
            "procedure": "P1",
            "commit_sha": "abc123",
            "passed": True,
            "wall_sec": 50.0,
            "shift_id": "shift-2",
        },
        {
            "task_id": "t2",
            "arm": "arm_a",
            "procedure": "P0",
            "commit_sha": "def456",
            "passed": False,
            "wall_sec": 100.0,
            "shift_id": "shift-1",
        },
        {
            "task_id": "t2",
            "arm": "arm_b",
            "procedure": "P1",
            "commit_sha": "def456",
            "passed": True,
            "wall_sec": 40.0,
            "shift_id": "shift-2",
        },
    ]
    summary = exp.summarize_recursion_results(
        rows,
        p1_dev_cost=10.0,
        multi_shift_replicated=True,
        n_horizon=2,
    )
    assert summary["verdict"] == "INVALID_DUPLICATE_TRIAL"
    assert summary["duplicate_trials"] == [
        {"task_id": "t1", "arm": "arm_c", "commit_sha": "abc123", "count": 2}
    ]
    assert summary["multi_shift_replicated"] is False
    assert summary["multi_shift_verified"] is False


def test_duplicate_trial_rejected_with_procedure_fallback() -> None:
    rows = [
        {
            "task_id": "t1",
            "procedure": "P0",
            "commit_sha": "sha111",
            "passed": False,
            "wall_sec": 100.0,
            "shift_id": "s1",
        },
        {
            "task_id": "t1",
            "procedure": "P0",
            "commit_sha": "sha111",
            "passed": False,
            "wall_sec": 95.0,
            "shift_id": "s2",
        },
        {
            "task_id": "t1",
            "procedure": "P1",
            "commit_sha": "sha111",
            "passed": True,
            "wall_sec": 50.0,
            "shift_id": "s1",
        },
        {
            "task_id": "t2",
            "procedure": "P1",
            "commit_sha": "sha222",
            "passed": True,
            "wall_sec": 45.0,
            "shift_id": "s2",
        },
    ]
    summary = exp.summarize_recursion_results(
        rows,
        p1_dev_cost=0.0,
        multi_shift_replicated=True,
    )
    assert summary["verdict"] == "INVALID_DUPLICATE_TRIAL"
    assert summary["duplicate_trials"] == [
        {"task_id": "t1", "arm": "P0", "commit_sha": "sha111", "count": 2}
    ]
    assert summary["multi_shift_replicated"] is False
    assert summary["multi_shift_verified"] is False


# ---------------------------------------------------------------------------
# 2. Spoofed multi_shift_replicated=True rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("shift_values", "require_shift_evidence"),
    [
        (["shift-only", "shift-only", "shift-only", "shift-only"], False),
        (["", None, "  ", None], False),
        (None, True),
    ],
    ids=["single_shift_id", "empty_or_none_shift_id", "require_evidence_missing_fields"],
)
def test_spoofed_multi_shift_replicated_rejected(
    shift_values: list[str | None] | None,
    require_shift_evidence: bool,
) -> None:
    rows = [
        {"procedure": "P0", "passed": False, "wall_sec": 100.0},
        {"procedure": "P1", "passed": True, "wall_sec": 60.0},
        {"procedure": "P0", "passed": True, "wall_sec": 100.0},
        {"procedure": "P1", "passed": True, "wall_sec": 60.0},
    ]
    if shift_values is not None:
        for row, sval in zip(rows, shift_values):
            row["shift_id"] = sval

    summary = exp.summarize_recursion_results(
        rows,
        p1_dev_cost=10.0,
        multi_shift_replicated=True,
        n_horizon=2,
        require_shift_evidence=require_shift_evidence,
    )
    assert summary["verdict"] == "CANDIDATE_NET_POSITIVE_NEEDS_REPLICATION"
    assert summary["verdict"] != "ACCELERATED"
    assert summary["multi_shift_replicated"] is False
    assert summary["multi_shift_verified"] is False
    assert summary["multi_shift_spoof_rejected"] is True


# ---------------------------------------------------------------------------
# 3. Genuine >= 2 distinct shift receipts on non-ceiling suite
# ---------------------------------------------------------------------------


def test_genuine_multi_shift_receipts_accelerated() -> None:
    rows = [
        {
            "task_id": "task-1",
            "procedure": "P0",
            "commit_sha": "c1",
            "passed": False,
            "wall_sec": 120.0,
            "wrong_effects": 0,
            "shift_id": "shift-alpha",
        },
        {
            "task_id": "task-1",
            "procedure": "P1",
            "commit_sha": "c1",
            "passed": True,
            "wall_sec": 60.0,
            "wrong_effects": 0,
            "shift_id": "shift-alpha",
        },
        {
            "task_id": "task-2",
            "procedure": "P0",
            "commit_sha": "c2",
            "passed": True,
            "wall_sec": 100.0,
            "wrong_effects": 0,
            "shift_id": "shift-beta",
        },
        {
            "task_id": "task-2",
            "procedure": "P1",
            "commit_sha": "c2",
            "passed": False,
            "wall_sec": 50.0,
            "wrong_effects": 0,
            "shift_id": "shift-beta",
        },
        {
            "task_id": "task-3",
            "procedure": "P0",
            "commit_sha": "c3",
            "passed": True,
            "wall_sec": 110.0,
            "wrong_effects": 0,
            "shift_receipt_hash": "hash-gamma",
        },
        {
            "task_id": "task-3",
            "procedure": "P1",
            "commit_sha": "c3",
            "passed": True,
            "wall_sec": 55.0,
            "wrong_effects": 0,
            "shift_receipt_hash": "hash-gamma",
        },
        {
            "task_id": "task-4",
            "procedure": "P0",
            "commit_sha": "c4",
            "passed": False,
            "wall_sec": 90.0,
            "wrong_effects": 0,
            "shift_id": "shift-beta",
        },
        {
            "task_id": "task-4",
            "procedure": "P1",
            "commit_sha": "c4",
            "passed": True,
            "wall_sec": 45.0,
            "wrong_effects": 0,
            "shift_id": "shift-beta",
        },
    ]
    summary = exp.summarize_recursion_results(
        rows,
        p1_dev_cost=100.0,
        multi_shift_replicated=True,
        n_horizon=4,
    )
    assert summary["p0_hidden_accuracy"] == pytest.approx(0.5)
    assert summary["p1_hidden_accuracy"] == pytest.approx(0.75)
    assert summary["p1_wrong_effects"] == 0
    assert summary["raw_savings_per_run"] == pytest.approx(52.5)
    assert summary["net_savings_after_amortizing_dev_cost"] == pytest.approx(110.0)
    assert summary["verdict"] == "ACCELERATED"
    assert summary["multi_shift_replicated"] is True
    assert summary["multi_shift_verified"] is True
    assert summary["multi_shift_spoof_rejected"] is False
    assert summary["ceiling_saturated"] is False
    assert summary["superiority_claim_allowed"] is True


# ---------------------------------------------------------------------------
# 4. Ceiling preservation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("arm_a_passes", [7, 8])
def test_summarize_24_results_ceiling_preservation(arm_a_passes: int) -> None:
    rows: list[dict[str, object]] = []
    for i in range(8):
        rows.append({"arm": "arm_a", "passed": i < arm_a_passes, "wrong_effects": 0})
        rows.append({"arm": "arm_b", "passed": True, "wrong_effects": 0})
        rows.append({"arm": "arm_c", "passed": True, "wrong_effects": 0})
    summary = exp.summarize_24_results(rows)
    assert summary["ceiling_saturated"] is True
    assert summary["verdict"] == "CONTROL_CEILING_NO_SUPERIORITY_CLAIM"


def test_summarize_recursion_results_ceiling_preservation() -> None:
    rows = [
        {"procedure": "P0", "passed": True, "wall_sec": 100.0, "shift_id": "s1"},
        {"procedure": "P1", "passed": True, "wall_sec": 50.0, "shift_id": "s1"},
        {"procedure": "P0", "passed": True, "wall_sec": 100.0, "shift_id": "s2"},
        {"procedure": "P1", "passed": True, "wall_sec": 50.0, "shift_id": "s2"},
    ]
    unguarded = exp.summarize_recursion_results(
        rows,
        p1_dev_cost=10.0,
        multi_shift_replicated=True,
        enforce_ceiling_guard=False,
    )
    assert unguarded["ceiling_saturated"] is True
    assert unguarded["accuracy_verdict"] == "CONTROL_CEILING_NO_SUPERIORITY_CLAIM"
    assert unguarded["superiority_claim_allowed"] is False

    guarded = exp.summarize_recursion_results(
        rows,
        p1_dev_cost=10.0,
        multi_shift_replicated=True,
        enforce_ceiling_guard=True,
    )
    assert guarded["ceiling_saturated"] is True
    assert guarded["accuracy_verdict"] == "CONTROL_CEILING_NO_SUPERIORITY_CLAIM"
    assert guarded["superiority_claim_allowed"] is False
    assert guarded["verdict"] == "CONTROL_CEILING_NO_SUPERIORITY_CLAIM"


# ---------------------------------------------------------------------------
# 5. Horizon amortization (n_horizon) arithmetic and validation
# ---------------------------------------------------------------------------


def test_horizon_amortization_arithmetic() -> None:
    rows = [
        {"procedure": "P0", "passed": False, "wall_sec": 100.0, "shift_id": "s1"},
        {"procedure": "P1", "passed": True, "wall_sec": 60.0, "shift_id": "s1"},
        {"procedure": "P0", "passed": True, "wall_sec": 100.0, "shift_id": "s2"},
        {"procedure": "P1", "passed": True, "wall_sec": 60.0, "shift_id": "s2"},
    ]
    # Break-even: raw_savings = 40, n_horizon = 3 -> 120 - 120 = 0
    breakeven = exp.summarize_recursion_results(
        rows,
        p1_dev_cost=120.0,
        multi_shift_replicated=True,
        n_horizon=3,
    )
    assert breakeven["raw_savings_per_run"] == pytest.approx(40.0)
    assert breakeven["n_horizon"] == 3
    assert breakeven["net_savings_after_amortizing_dev_cost"] == pytest.approx(0.0)
    assert breakeven["net_savings_effective"] == pytest.approx(0.0)
    assert breakeven["break_even_runs"] == pytest.approx(3.0)
    assert breakeven["verdict"] == "NOT_NET_ACCELERATED"

    # Positive with p1_dev_cost, negative with higher full_dev_cost
    full_cost_neg = exp.summarize_recursion_results(
        rows,
        p1_dev_cost=120.0,
        full_dev_cost=250.0,
        multi_shift_replicated=True,
        n_horizon=5,
    )
    assert full_cost_neg["net_savings_after_amortizing_dev_cost"] == pytest.approx(80.0)
    assert full_cost_neg["net_savings_effective"] == pytest.approx(-50.0)
    assert full_cost_neg["verdict"] == "NOT_NET_ACCELERATED"

    # Positive with both p1_dev_cost and full_dev_cost
    positive = exp.summarize_recursion_results(
        rows,
        p1_dev_cost=120.0,
        full_dev_cost=150.0,
        multi_shift_replicated=True,
        n_horizon=5,
    )
    assert positive["net_savings_after_amortizing_dev_cost"] == pytest.approx(80.0)
    assert positive["net_savings_effective"] == pytest.approx(50.0)
    assert positive["verdict"] == "ACCELERATED"


@pytest.mark.parametrize("bad_horizon", [0, -1, True, 1.5])
def test_horizon_validation_rejects_invalid_values(bad_horizon: object) -> None:
    rows = [
        {"procedure": "P0", "passed": True, "wall_sec": 100.0},
        {"procedure": "P1", "passed": True, "wall_sec": 50.0},
    ]
    with pytest.raises(ValueError, match="n_horizon"):
        exp.summarize_recursion_results(rows, n_horizon=bad_horizon)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 6. mine_git_benchmark_tasks + CLI --mine-git-tasks
# ---------------------------------------------------------------------------


def test_mine_git_benchmark_tasks_and_cli(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)

    # 1. Initial commit (no parent -> must be skipped)
    _commit_files(
        repo,
        {
            "src/app.py": "def add(a, b):\n    return a + b\n",
            "tests/test_app.py": "def test_add():\n    assert True\n",
            "README.md": "# Init\n",
        },
        "initial commit",
    )

    # 2. Commit with < min_files changed files (must be skipped)
    _commit_files(
        repo,
        {
            "src/app.py": "def add(a, b):\n    return a + b + 0\n",
            "tests/test_app.py": "def test_add():\n    assert 1 == 1\n",
        },
        "fix: small two file change",
    )

    # 3. Docs-only commit with >= min_files markdown files (must be skipped)
    _commit_files(
        repo,
        {
            "docs/a.md": "# A\n",
            "docs/b.md": "# B\n",
            "docs/c.md": "# C\n",
        },
        "docs: update three markdown files",
    )

    # 4. Bugfix commit (impl .py + test_*.py + doc -> included, sorted first)
    fix_sha = _commit_files(
        repo,
        {
            "src/app.py": "def add(a, b):\n    return int(a) + int(b)\n",
            "tests/test_app.py": "def test_add_int():\n    assert True\n",
            "docs/changelog.md": "- fixed add\n",
        },
        "fix: coerce add operands to int",
    )

    # 5. Non-bugfix feature commit (impl .py + test_*.py + doc -> included, sorted after bugfix)
    feat_sha = _commit_files(
        repo,
        {
            "src/sub.py": "def sub(a, b):\n    return a - b\n",
            "tests/test_sub.py": "def test_sub():\n    assert True\n",
            "docs/features.md": "- added sub\n",
        },
        "feat: add subtraction helper",
    )

    tasks = exp.mine_git_benchmark_tasks(repo, max_commits=20, min_files=3)
    assert {t["fix_sha"] for t in tasks} == {fix_sha, feat_sha}

    bugfix_task, feat_task = tasks
    expected_keys = {
        "task_id",
        "parent_sha",
        "fix_sha",
        "subject",
        "changed_files",
        "test_files",
        "is_bugfix_subject",
    }
    assert expected_keys.issubset(bugfix_task.keys())
    assert expected_keys.issubset(feat_task.keys())

    assert bugfix_task["fix_sha"] == fix_sha
    assert bugfix_task["task_id"] == f"git_{fix_sha[:10]}"
    assert bugfix_task["is_bugfix_subject"] is True
    assert bugfix_task["changed_files"] == ["docs/changelog.md", "src/app.py", "tests/test_app.py"]
    assert bugfix_task["test_files"] == ["tests/test_app.py"]

    assert feat_task["fix_sha"] == feat_sha
    assert feat_task["task_id"] == f"git_{feat_sha[:10]}"
    assert feat_task["is_bugfix_subject"] is False
    assert feat_task["changed_files"] == ["docs/features.md", "src/sub.py", "tests/test_sub.py"]
    assert feat_task["test_files"] == ["tests/test_sub.py"]

    # Verify all paths use POSIX slashes and are sorted
    for t in tasks:
        assert t["changed_files"] == sorted(t["changed_files"])
        assert t["test_files"] == sorted(t["test_files"])
        assert all("\\" not in p for p in t["changed_files"])

    # CLI check
    out_json = tmp_path / "mined.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "benchmarks" / "rsi" / "rsi_recursion_experiment.py"),
            "--mine-git-tasks",
            "--repo-root",
            str(repo),
            "--max-commits",
            "20",
            "--min-files",
            "3",
            "--out",
            str(out_json),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed: {proc.stderr}"
    assert out_json.exists()
    written = json.loads(out_json.read_text(encoding="utf-8"))
    printed = json.loads(proc.stdout)
    assert written["task_count"] == 2
    assert written["tasks"] == tasks
    assert printed["tasks"] == tasks


# ---------------------------------------------------------------------------
# 7. record_dispatch_outcome validation & JSONL persistence
# ---------------------------------------------------------------------------


def test_record_dispatch_outcome_persistence_and_coexistence(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"

    legacy = rb.record_outcome(
        ledger,
        task_features={"domain": "scripts", "complexity": "small", "file_count": 2, "diff_lines": 40},
        model_tier="worker",
        pass_first_try=True,
        steps=12,
        token_estimate=5000,
        issue=101,
        wave="w13",
    )
    assert legacy["model_tier"] == "worker"

    dispatch = rb.record_dispatch_outcome(
        ledger,
        slot="lane_alpha",
        level="l3",
        model="test-model-a",
        files_count=2,
        wall_sec=42.125,
        steps=15,
        status="done",
        ci_bounces=0,
        run_id="run_01",
        conversation_id="conv_01",
        owned_files=["tests\\test_b.py", "docs/a.md", "docs/a.md"],
        risk_score=0.25,
        mode="shadow",
        source_path="run_01/lane_alpha/DONE.json",
    )
    assert dispatch["record_type"] == "dispatch_outcome"
    assert dispatch["mode"] == "shadow"
    assert dispatch["owned_files"] == ["docs/a.md", "tests/test_b.py"]

    # Legacy reader ignores dispatch_outcome cleanly with zero skipped_lines
    legacy_rows, legacy_skipped, legacy_exists = rb.read_ledger(ledger)
    assert legacy_exists is True
    assert legacy_skipped == 0
    assert len(legacy_rows) == 1
    assert legacy_rows[0]["issue"] == 101

    summary = rb.summarize_ledger(ledger)
    assert summary["skipped_lines"] == 0
    assert summary["total_records"] == 1

    # Dispatch reader ignores legacy rows cleanly with zero skipped_lines
    dispatch_rows, dispatch_skipped, dispatch_exists = rb.read_dispatch_outcomes(ledger)
    assert dispatch_exists is True
    assert dispatch_skipped == 0
    assert len(dispatch_rows) == 1
    assert dispatch_rows[0]["slot"] == "lane_alpha"
    assert dispatch_rows[0]["owned_files"] == ["docs/a.md", "tests/test_b.py"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"slot": ""},
        {"slot": "   "},
        {"files_count": True},
        {"files_count": -1},
        {"wall_sec": True},
        {"wall_sec": -0.1},
        {"wall_sec": math.nan},
        {"wall_sec": math.inf},
        {"steps": False},
        {"steps": -2},
        {"ci_bounces": True},
        {"ci_bounces": -1},
        {"risk_score": True},
        {"risk_score": -0.05},
        {"risk_score": 1.01},
        {"risk_score": math.nan},
        {"risk_score": math.inf},
        {"owned_files": "docs/single_string.md"},
    ],
)
def test_record_dispatch_outcome_rejects_invalid_inputs(tmp_path: Path, kwargs: dict[str, object]) -> None:
    ledger = tmp_path / "invalid.jsonl"
    base: dict[str, object] = {
        "slot": "valid_slot",
        "level": "l3",
        "model": "test-model-a",
        "files_count": 2,
        "wall_sec": 30.0,
        "steps": 10,
        "status": "done",
        "ci_bounces": 0,
        "risk_score": 0.2,
        "owned_files": ["docs/a.md"],
    }
    base.update(kwargs)
    with pytest.raises(ValueError):
        rb.record_dispatch_outcome(ledger, **base)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 8. harvest_ops_outcomes + promotion gate + CLI --harvest-runs
# ---------------------------------------------------------------------------


def _populate_synthetic_lane(
    runs_root: Path,
    run_id: str,
    slot: str,
    cid: str,
    *,
    owned_files: list[str],
    wall_sec: float,
    steps: int = 10,
    status: str = "done",
) -> None:
    lane_dir = runs_root / run_id / slot
    _write_json(
        lane_dir / "pcp_card.json",
        {
            "slot": slot,
            "conversation_id": cid,
            "level": "L3",
            "model": "test-model-a",
            "owned_files": owned_files,
        },
    )
    _write_json(
        lane_dir / "DONE.json",
        {
            "slot": slot,
            "conversation_id": cid,
            "status": status,
            "wall_sec": wall_sec,
            "steps": steps,
            "files_count": len(owned_files),
            "owned_files": owned_files,
        },
    )


def test_harvest_ops_outcomes_merges_skips_bad_json_and_deduplicates(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    ledger = tmp_path / "shadow.jsonl"

    _populate_synthetic_lane(
        runs_root,
        "wave_13",
        "lane_one",
        "cid-001",
        owned_files=["docs/a.md", "docs/b.md"],
        wall_sec=180.0,
        steps=14,
        status="done",
    )
    # Overlapping manifest_telemetry entry with higher step count to verify merge
    _write_json(
        runs_root / "wave_13" / "manifest_telemetry_w13.json",
        {
            "conversations": [
                {
                    "conversation_id": "cid-001",
                    "slot": "lane_one",
                    "steps": 22,
                }
            ]
        },
    )
    # Malformed JSON file must not crash harvesting
    bad_done = runs_root / "wave_13" / "lane_bad" / "DONE.json"
    bad_done.parent.mkdir(parents=True, exist_ok=True)
    bad_done.write_text("{not valid json", encoding="utf-8")

    report1 = rb.harvest_ops_outcomes(runs_root, ledger)
    assert report1["mode"] == "shadow"
    assert report1["files_scanned"]["skipped_errors"] >= 1
    assert report1["total_harvested_rows"] == 1
    assert report1["verified_rows"] == 1
    assert report1["sniper_eligible_rows"] == 1
    assert report1["counterfactual_beats_static"] is True
    assert report1["autonomous_promotion_eligible"] is False

    rows1, skipped1, exists1 = rb.read_dispatch_outcomes(ledger)
    assert exists1 is True
    assert skipped1 == 0
    assert len(rows1) == 1
    assert rows1[0]["model"] == "test-model-a"
    assert rows1[0]["level"] == "l3"
    assert rows1[0]["steps"] == 22
    assert rows1[0]["wall_sec"] == pytest.approx(180.0)
    assert rows1[0]["source_path"].endswith("DONE.json")

    # Re-run must deduplicate idempotently
    report2 = rb.harvest_ops_outcomes(runs_root, ledger)
    rows2, skipped2, _ = rb.read_dispatch_outcomes(ledger)
    assert skipped2 == 0
    assert report2["total_harvested_rows"] == 1
    assert len(rows2) == 1


def test_harvest_ops_outcomes_promotion_gate_at_30_rows_and_cli(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs_30"
    ledger = tmp_path / "ledger_30.jsonl"
    out_report = tmp_path / "report_30.json"

    for i in range(30):
        _populate_synthetic_lane(
            runs_root,
            "wave_13",
            f"lane_{i:02d}",
            f"cid-{i:03d}",
            owned_files=["docs/a.md", "docs/b.md"],
            wall_sec=150.0,
            steps=10,
            status="done",
        )

    report = rb.harvest_ops_outcomes(runs_root, ledger)
    assert report["mode"] == "shadow"
    assert report["verified_rows"] == 30
    assert report["sniper_eligible_rows"] == 30
    assert report["counterfactual_beats_static"] is True
    assert report["autonomous_promotion_eligible"] is True

    # CLI check
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPTS_DIR / "routing_bandit.py"),
            "--harvest-runs",
            str(runs_root),
            "--ledger",
            str(ledger),
            "--out",
            str(out_report),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed: {proc.stderr}"
    assert out_report.exists()
    assert ledger.exists()
    cli_report = json.loads(proc.stdout)
    file_report = json.loads(out_report.read_text(encoding="utf-8"))
    assert cli_report["mode"] == "shadow"
    assert cli_report["verified_rows"] == 30
    assert cli_report["autonomous_promotion_eligible"] is True
    assert file_report["verified_rows"] == 30
    assert file_report["autonomous_promotion_eligible"] is True
