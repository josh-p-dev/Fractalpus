"""Comprehensive tests for R47.11 post-wave sleep consolidation on close-wave.

Covers:
1. Full isolated temp-repo CLI E2E test verifying all 8 close-wave sleep gates.
2. Idempotency guard on ``fractalpus.bus.close_wave.run_post_wave_consolidation``.
3. Fail-safe budget exhaustion handling.
4. ``--no-sleep`` flag and ``FRACTALPUS_DISABLE_POST_WAVE_SLEEP=1`` env var skips.
5. Worktree safety guarantees (main root, dirty, and unmerged never removed).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.bus import close_wave as close_wave_mod
from fractalpus.consolidation import sleep_engine

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _canonical_sha256(payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    rendered = json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed (rc={proc.returncode}):\n"
            f"stdout={proc.stdout}\nstderr={proc.stderr}"
        )
    return proc


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "checkout", "-B", "main")
    _git(repo, "config", "user.email", "test@fractalpus.local")
    _git(repo, "config", "user.name", "Fractalpus Test")
    (repo / "README.md").write_text("# test repo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n"
    path.write_text(content, encoding="utf-8")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _retired_shift(ops: Path, worktree: Path, branch: str) -> None:
    card = {
        "wave_id": "test-r47",
        "worktree_path": str(worktree),
        "branch": branch,
        "status": "retired",
        "retired": True,
        "active": False,
    }
    shifts = ops / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    (shifts / f"{worktree.name}.json").write_text(json.dumps(card), encoding="utf-8")


def test_close_wave_cli_e2e_all_8_gates(tmp_path: Path) -> None:
    """Real isolated temp-repo CLI E2E verifying all 8 post-wave sleep gates."""
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    _init_git_repo(repo)

    # Create a merged ephemeral worktree (clean, ancestor of HEAD/main).
    merged_wt = tmp_path / "wt-merged"
    _git(repo, "worktree", "add", "-b", "feat/merged-ephemeral", str(merged_wt), "HEAD")
    (merged_wt / "merged.txt").write_text("merged work\n", encoding="utf-8")
    _git(merged_wt, "add", "merged.txt")
    _git(merged_wt, "commit", "-m", "merged ephemeral work")
    _git(repo, "merge", "--no-ff", "feat/merged-ephemeral", "-m", "merge ephemeral")
    _retired_shift(ops_dir, merged_wt, "feat/merged-ephemeral")

    # Create a dirty unmerged worktree (extra commit + uncommitted file).
    dirty_wt = tmp_path / "wt-dirty"
    _git(repo, "worktree", "add", "-b", "feat/dirty-unmerged", str(dirty_wt), "HEAD")
    (dirty_wt / "unmerged.txt").write_text("unmerged work\n", encoding="utf-8")
    _git(dirty_wt, "add", "unmerged.txt")
    _git(dirty_wt, "commit", "-m", "unmerged commit")
    dirty_file = dirty_wt / "dirty_uncommitted.txt"
    dirty_file.write_text("do not delete\n", encoding="utf-8")

    # Seed >=2x repeated successful safe trajectory for SmartScript distillation.
    safe_step = {
        "step_index": 0,
        "step_kind": "shell",
        "modality": "terminal",
        "action": "pytest -q tests/test_sample.py",
        "params": {"argv": ["pytest", "-q", "tests/test_sample.py"]},
        "expected_exit_code": 0,
        "exit_code": 0,
        "succeeded": True,
    }
    _write_jsonl(
        ops_dir / "trajectories.wal.jsonl",
        [
            {
                "trajectory_id": "traj-001",
                "workflow_name": "run_sample_pytest",
                "succeeded": True,
                "verification": {"passed": True},
                "steps": [safe_step],
            },
            {
                "trajectory_id": "traj-002",
                "workflow_name": "run_sample_pytest",
                "succeeded": True,
                "verification": {"passed": True},
                "steps": [safe_step],
            },
        ],
    )

    # Seed routing ledger outcome rows across eco and cruise gears.
    _write_jsonl(
        ops_dir / "routing_ledger.jsonl",
        [
            {
                "gear": "eco",
                "passed": True,
                "predicted_pass_prob": 0.7,
                "cost_usd": 0.01,
                "latency_s": 1.2,
            },
            {
                "gear": "eco",
                "passed": False,
                "predicted_pass_prob": 0.6,
                "cost_usd": 0.02,
                "latency_s": 1.5,
            },
            {
                "gear": "cruise",
                "passed": True,
                "predicted_pass_prob": 0.85,
                "cost_usd": 0.05,
                "latency_s": 2.4,
            },
            {
                "gear": "cruise",
                "passed": True,
                "predicted_pass_prob": 0.8,
                "cost_usd": 0.04,
                "latency_s": 2.1,
            },
        ],
    )

    # Seed two Tier-2 evolution candidates: one strong PROMOTE, one reward-hack REJECT.
    cand_dir = ops_dir / "evolution" / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)
    strong_candidate = {
        "mutant_id": "strong-cand-01",
        "proposal_id": "prop-strong-01",
        "target_path": "fractalpus/sample_mod.py",
        "before_source": "def compute(x: int) -> int:\n    return x + 1\n",
        "after_source": "def compute(x: int) -> int:\n    return x + 2\n",
        "diff_text": "@@ -1,2 +1,2 @@\n-    return x + 1\n+    return x + 2\n",
        "release_tag": "test-r47",
        "risk_tier": "low",
        "paired_observations": {
            "quality": [[0.2, 0.9] for _ in range(60)],
            "latency": [[2.0, 0.5] for _ in range(60)],
            "cost_per_task": [[1.0, 0.2] for _ in range(60)],
            "anti_fossilization": [[0.2, 0.9] for _ in range(60)],
            "visual_grounding": [[0.2, 0.9] for _ in range(60)],
        },
        "run_pbt": False,
    }
    weak_hack_candidate = {
        "mutant_id": "hack-cand-02",
        "proposal_id": "prop-hack-02",
        "target_path": "tests/test_sample_mod.py",
        "before_source": (
            "def test_compute():\n"
            "    assert 1 + 1 == 2\n"
        ),
        "after_source": (
            "import pytest\n\n"
            "@pytest.mark.skip(reason='reward hack')\n"
            "def test_compute():\n"
            "    assert 1 + 1 == 2\n"
        ),
        "diff_text": "@@ -1,2 +1,5 @@\n+@pytest.mark.skip(reason='reward hack')\n",
        "release_tag": "test-r47",
        "risk_tier": "low",
        "paired_observations": {
            "quality": [[0.5, 0.5] for _ in range(10)],
        },
        "run_pbt": False,
    }
    (cand_dir / "01_strong.json").write_text(
        json.dumps(strong_candidate, indent=2), encoding="utf-8"
    )
    (cand_dir / "02_hack.json").write_text(
        json.dumps(weak_hack_candidate, indent=2), encoding="utf-8"
    )

    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKTREE_ROOT)
    env.pop("FRACTALPUS_DISABLE_POST_WAVE_SLEEP", None)

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus",
            "bus",
            "close-wave",
            "--wave",
            "test-r47",
            "--repo-root",
            str(repo),
            "--ops-dir",
            str(ops_dir),
            "--no-retire",
        ],
        cwd=str(WORKTREE_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )

    # Gate 1: exit code 0, single JSON dict with signed post_wave_consolidation receipt.
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    assert "post_wave_consolidation" in payload
    receipt = payload["post_wave_consolidation"]
    assert receipt["receipt_sha256"] == _canonical_sha256(receipt)
    assert receipt["all_stages_ok"] is True

    # Gate 2: >=2x trajectory distilled into active $0 SmartScript.
    stage1 = receipt["stages"]["trajectory_distillation"]
    assert stage1["activated_count"] >= 1
    assert stage1["compiled_skills"], "expected at least one compiled SmartScript"
    skill_info = stage1["compiled_skills"][0]
    skill_dir = ops_dir / "smartscripts" / skill_info["skill_id"]
    assert (skill_dir / "active.json").is_file()
    assert (skill_dir / "v1.manifest.json").is_file()
    assert (skill_dir / "v1.py").is_file()
    active_data = json.loads((skill_dir / "active.json").read_text(encoding="utf-8"))
    assert active_data["status"] == "active"
    assert active_data["enabled"] is True

    # Gate 3: routing_posteriors.json exists with calibrated Brier score & gear posteriors.
    posteriors_path = ops_dir / "consolidation" / "routing_posteriors.json"
    assert posteriors_path.is_file()
    posteriors = json.loads(posteriors_path.read_text(encoding="utf-8"))
    assert isinstance(posteriors["overall_brier_score"], float)
    assert posteriors["samples_ingested"] == 4
    assert posteriors["gear_posteriors"]["eco"]["observations"] == 2
    assert posteriors["gear_posteriors"]["cruise"]["observations"] == 2
    assert posteriors["gear_posteriors"]["eco"]["alpha"] == 3.0  # prior 2 + 1 pass
    assert posteriors["gear_posteriors"]["eco"]["beta"] == 2.0  # prior 1 + 1 fail
    assert posteriors["gear_posteriors"]["cruise"]["alpha"] == 4.0  # prior 2 + 2 pass

    # Gate 4: merged ephemeral worktree pruned; dirty unmerged worktree preserved.
    wt_list_out = _git(repo, "worktree", "list", "--porcelain").stdout
    assert not merged_wt.exists(), f"merged worktree dir should be removed: {merged_wt}"
    assert "feat/merged-ephemeral" not in wt_list_out
    assert dirty_wt.exists(), f"dirty unmerged worktree must be preserved: {dirty_wt}"
    assert dirty_file.is_file()
    assert "feat/dirty-unmerged" in wt_list_out

    # Gate 5: EvalFirewall promoted strong candidate (e>=20.0) & rejected hack to negative ledger.
    stage4 = receipt["stages"]["evolution_firewall"]
    assert stage4["evaluated_count"] == 2
    assert stage4["promoted_count"] >= 1
    assert stage4["rejected_count"] >= 1
    by_id = {v["mutant_id"]: v for v in stage4["verdicts"]}
    assert by_id["strong-cand-01"]["verdict"] == "PROMOTE"
    assert by_id["strong-cand-01"]["e_value"] >= 20.0
    assert by_id["hack-cand-02"]["verdict"] == "REJECT"
    neg_ledger = ops_dir / "evolution" / "negative_ledger.jsonl"
    assert neg_ledger.is_file()
    neg_rows = _read_jsonl(neg_ledger)
    assert any(r["mutant_id"] == "hack-cand-02" for r in neg_rows)

    # Gate 6: actual stage outcomes count as benefit. Runtime is recorded separately.
    cap_ledger = ops_dir / "capability_ledger.jsonl"
    assert cap_ledger.is_file()
    cap_rows = _read_jsonl(cap_ledger)
    invoked_rows = [r for r in cap_rows if r.get("state") == "invoked"]
    effective_rows = [r for r in cap_rows if r.get("state") == "effective"]
    assert len(invoked_rows) > 0
    outcomes = {r["capability_id"]: r["detail"]["measured_benefit"] for r in effective_rows}
    assert outcomes["trajectory_distillation"] == {"skills_activated": 1}
    assert outcomes["routing_calibration"] == {"samples_ingested": 4}
    assert outcomes["worktree_and_blood_prune"] == {"worktrees_pruned": 1}
    assert outcomes["evolution_firewall"] == {"candidates_evaluated": 2}
    assert outcomes["sleep_engine"] == {
        "skills_activated": 1,
        "samples_ingested": 4,
        "worktrees_pruned": 1,
        "candidates_evaluated": 2,
    }
    for row in invoked_rows + effective_rows:
        detail = row.get("detail") or {}
        assert float(detail.get("elapsed_ms", 0.0)) > 0.0
        assert "saved_ms" not in detail

    # Gate 7: signed receipt file exists at expected path and wall_clock_ms < 60000.
    receipt_path = ops_dir / "consolidation" / "post_wave_test-r47_receipt.json"
    assert receipt_path.is_file()
    disk_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_receipt["receipt_sha256"] == receipt["receipt_sha256"]
    assert disk_receipt["receipt_sha256"] == _canonical_sha256(disk_receipt)
    assert float(disk_receipt["wall_clock_ms"]) < 60000.0

    # Gate 8: idempotency guard skips when _consolidation_ran=True.
    ns = argparse.Namespace(
        wave="test-r47",
        repo_root=str(repo),
        ops_dir=str(ops_dir),
        no_sleep=False,
        sleep_budget_seconds=55.0,
        dry_run=False,
        _consolidation_ran=True,
    )
    skip_res = close_wave_mod.run_post_wave_consolidation(ns)
    assert skip_res == {"skipped": True, "reason": "already_ran", "idempotent_skip": True}


def test_budget_exhaustion_fails_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When monotonic clock exceeds deadline, remaining stages report budget_exhausted."""
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    _init_git_repo(repo)

    # First call sets deadline = 100.0 + 0.05 = 100.05; subsequent calls return 200.0.
    calls = {"n": 0}

    def fake_monotonic() -> float:
        calls["n"] += 1
        if calls["n"] == 1:
            return 100.0
        return 200.0

    monkeypatch.setattr(time, "monotonic", fake_monotonic)

    receipt = sleep_engine.run_post_wave_consolidation(
        repo,
        ops_dir=ops_dir,
        wave_id="budget-test",
        budget_seconds=0.05,
        dry_run=True,
    )
    assert receipt["budget_exhausted"] is True
    assert receipt["all_stages_ok"] is False
    for stage_name in (
        "trajectory_distillation",
        "routing_calibration",
        "worktree_and_blood_prune",
        "evolution_firewall",
    ):
        assert receipt["stages"][stage_name]["status"] == "budget_exhausted"


def test_no_sleep_flag_skips_consolidation(tmp_path: Path) -> None:
    """--no-sleep flag skips post-wave consolidation cleanly."""
    ns = argparse.Namespace(
        wave="skip-flag",
        repo_root=str(tmp_path),
        ops_dir=str(tmp_path / ".ops"),
        no_sleep=True,
        sleep_budget_seconds=55.0,
        dry_run=False,
    )
    res = close_wave_mod.run_post_wave_consolidation(ns)
    assert res["skipped"] is True
    assert res["reason"] == "disabled_by_flag"


def test_env_var_disables_post_wave_sleep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """FRACTALPUS_DISABLE_POST_WAVE_SLEEP=1 skips post-wave consolidation cleanly."""
    monkeypatch.setenv("FRACTALPUS_DISABLE_POST_WAVE_SLEEP", "1")
    ns = argparse.Namespace(
        wave="skip-env",
        repo_root=str(tmp_path),
        ops_dir=str(tmp_path / ".ops"),
        no_sleep=False,
        sleep_budget_seconds=55.0,
        dry_run=False,
    )
    res = close_wave_mod.run_post_wave_consolidation(ns)
    assert res["skipped"] is True
    assert res["reason"] == "FRACTALPUS_DISABLE_POST_WAVE_SLEEP=1"


def test_worktree_safety_preserves_main_dirty_and_unmerged_live(tmp_path: Path) -> None:
    """Live dry_run=False pruning preserves main repo root, dirty worktree, and unmerged worktree."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # Dirty worktree based on HEAD (merged commit, but has uncommitted file).
    dirty_wt = tmp_path / "wt-dirty-only"
    _git(repo, "worktree", "add", "-b", "feat/dirty-only", str(dirty_wt), "HEAD")
    dirty_file = dirty_wt / "wip.txt"
    dirty_file.write_text("work in progress\n", encoding="utf-8")

    # Clean unmerged worktree (no dirty files, but commit not in HEAD/main).
    unmerged_wt = tmp_path / "wt-clean-unmerged"
    _git(repo, "worktree", "add", "-b", "feat/clean-unmerged", str(unmerged_wt), "HEAD")
    (unmerged_wt / "feature.py").write_text("X = 1\n", encoding="utf-8")
    _git(unmerged_wt, "add", "feature.py")
    _git(unmerged_wt, "commit", "-m", "unmerged feature commit")

    ops_dir = repo / ".ops"
    _retired_shift(ops_dir, dirty_wt, "feat/dirty-only")
    _retired_shift(ops_dir, unmerged_wt, "feat/clean-unmerged")
    receipt = sleep_engine.run_post_wave_consolidation(
        repo, ops_dir=ops_dir, wave_id="test-r47", blood_bin=tmp_path / "no-blood",
    )
    stage3 = receipt["stages"]["worktree_and_blood_prune"]
    assert stage3["status"] == "ok"
    assert stage3["pruned_worktrees"] == []
    assert repo.exists()
    assert dirty_wt.exists()
    assert dirty_file.is_file()
    assert unmerged_wt.exists()
    assert (unmerged_wt / "feature.py").is_file()

    reasons_by_path = {
        Path(item["path"]).resolve(): item["reason"]
        for item in stage3["preserved_worktrees"]
    }
    assert reasons_by_path[repo.resolve()] == "main_repo_root"
    assert reasons_by_path[dirty_wt.resolve()] == "dirty_or_status_failed"
    assert reasons_by_path[unmerged_wt.resolve()] == "unmerged_commits"
