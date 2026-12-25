"""Behavioral and statistical tests for Speculative Multi-Branch ToT Coding Race (#2131)."""

from __future__ import annotations

import json
from pathlib import Path
import random
import subprocess
import sys

from fractalpus.commands import discover_commands
from fractalpus.speculative_tot import (
    BettingMartingaleEProcess,
    BranchCandidate,
    MultiMetricEProcess,
    SpeculativeToTRacer,
    VerificationProbe,
    merge_e_values,
)


def test_ville_null_calibration_respects_alpha() -> None:
    """Under 600 equal-quality null races with sequential peeking at every step,
    empirical false-pruning rate must respect alpha (<= 0.08 at alpha=0.05)."""
    rng = random.Random(20261225)
    alpha = 0.05
    n_trials = 600
    n_steps = 30
    false_prunes = 0

    for _ in range(n_trials):
        proc = BettingMartingaleEProcess(mu0=0.0, alpha=alpha, min_steps=2)
        for _step in range(n_steps):
            # Equal-quality null: X_A and X_B i.i.d. Uniform(0, 1), so E[d_t] = 0.
            diff = rng.random() - rng.random()
            proc.update(diff)
            if proc.is_rejected:
                false_prunes += 1
                break

    empirical_rate = false_prunes / n_trials
    assert empirical_rate <= 0.08, (
        f"Ville Type-I error violated: empirical false-prune rate={empirical_rate:.4f} "
        f"({false_prunes}/{n_trials}) exceeded 0.08 at alpha={alpha}"
    )


def test_early_pruning_power_and_compute_savings() -> None:
    """Strong Box-Z branch vs clearly inferior Box-A branch across 20 stages:
    Box-A must be pruned early, its remaining probes must NEVER execute,
    compute_saved_fraction > 0.3, and Box-Z must win."""
    executed_counts: dict[str, int] = {"box_z": 0, "box_a": 0}

    def _make_probe(branch_key: str, score: float, idx: int) -> VerificationProbe:
        def _run(_cand: BranchCandidate, _step: int) -> float:
            executed_counts[branch_key] += 1
            return score

        return VerificationProbe(name=f"stage_{idx}", kind="callable", fn=_run)

    box_z = BranchCandidate(
        branch_id="box_z",
        label="Box-Z Cellular",
        probes=[_make_probe("box_z", 0.95, i) for i in range(20)],
    )
    box_a = BranchCandidate(
        branch_id="box_a",
        label="Box-A Minimal",
        probes=[_make_probe("box_a", 0.15, i) for i in range(20)],
    )

    racer = SpeculativeToTRacer(alpha=0.05, min_steps=2, use_jev=False)
    result = racer.race([box_z, box_a])

    assert result.winner_id == "box_z"
    assert "box_z" in result.surviving_branches
    assert "box_a" not in result.surviving_branches
    assert len(result.pruned_branches) == 1

    pruned = result.pruned_branches[0]
    assert pruned.branch_id == "box_a"
    assert pruned.dominated_by == "box_z"
    assert pruned.pruned_at_step < 15
    assert pruned.e_value >= 20.0
    assert pruned.probes_saved > 0
    assert executed_counts["box_a"] == pruned.probes_executed
    assert executed_counts["box_a"] < 20
    assert result.compute_saved_fraction > 0.3


def test_real_subprocess_worktree_verification_race(tmp_path: Path) -> None:
    """Execute real Python verification probe commands in isolated directories
    and verify early pruning skips remaining commands on the dominated branch."""
    dir_good = tmp_path / "wt_box_z"
    dir_bad = tmp_path / "wt_box_a"
    dir_good.mkdir()
    dir_bad.mkdir()

    def _cmd_probe(idx: int, exit_code: int) -> VerificationProbe:
        # Each probe writes a marker file when executed so we can prove skipped probes never ran.
        script = (
            f"from pathlib import Path; "
            f"Path('ran_{idx}.txt').write_text('ok', encoding='utf-8'); "
            f"raise SystemExit({exit_code})"
        )
        return VerificationProbe(
            name=f"cmd_{idx}",
            kind="command",
            command=[sys.executable, "-c", script],
            timeout_s=15.0,
        )

    cand_good = BranchCandidate(
        branch_id="wt_good",
        label="Good Worktree",
        worktree_path=dir_good,
        probes=[_cmd_probe(i, 0) for i in range(16)],
    )
    cand_bad = BranchCandidate(
        branch_id="wt_bad",
        label="Failing Worktree",
        worktree_path=dir_bad,
        probes=[_cmd_probe(i, 1) for i in range(16)],
    )

    racer = SpeculativeToTRacer(alpha=0.05, min_steps=2, use_jev=False)
    result = racer.race([cand_good, cand_bad])

    assert result.winner_id == "wt_good"
    assert len(result.pruned_branches) == 1
    assert result.pruned_branches[0].branch_id == "wt_bad"

    ran_good = list(dir_good.glob("ran_*.txt"))
    ran_bad = list(dir_bad.glob("ran_*.txt"))
    assert len(ran_good) == 16
    assert len(ran_bad) == result.pruned_branches[0].probes_executed
    assert len(ran_bad) < 16


def test_multi_metric_e_merging_correlated_signals() -> None:
    """Arithmetic-mean e-merging validly combines correlated pass_rate and latency signals."""
    merged_manual = merge_e_values([10.0, 30.0], [0.5, 0.5])
    assert merged_manual == 20.0

    mm = MultiMetricEProcess(
        metric_weights={"pass_rate": 0.6, "latency": 0.4},
        alpha=0.05,
        min_steps=2,
    )
    for _ in range(15):
        mm.update({"pass_rate": 0.85, "latency": 0.75})
        if mm.is_rejected:
            break

    assert mm.is_rejected
    assert mm.e_value >= 20.0
    assert "pass_rate" in mm.metric_e_values
    assert "latency" in mm.metric_e_values


def test_clean_deterministic_fallback_without_jev_key(monkeypatch: object) -> None:
    """When JEV_API_KEY is unset/empty, racer cleanly falls back to deterministic scoring."""
    monkeypatch.setenv("JEV_API_KEY", "")  # type: ignore[attr-defined]
    c1 = BranchCandidate(
        branch_id="b1",
        label="Branch 1",
        probes=[
            VerificationProbe(name="p1", fn=lambda _c, _s: 0.8),
            VerificationProbe(name="p2", fn=lambda _c, _s: 0.8),
        ],
    )
    c2 = BranchCandidate(
        branch_id="b2",
        label="Branch 2",
        probes=[
            VerificationProbe(name="p1", fn=lambda _c, _s: 0.75),
            VerificationProbe(name="p2", fn=lambda _c, _s: 0.75),
        ],
    )
    racer = SpeculativeToTRacer(alpha=0.05, min_steps=2, use_jev=True)
    result = racer.race([c1, c2])
    assert result.scoring_mode == "deterministic_fallback"
    assert result.winner_id == "b1"


def test_cli_autodiscovery_and_demo_execution(tmp_path: Path) -> None:
    """tot-race is auto-discovered by the cellular command registry and runs cleanly."""
    registry = discover_commands()
    assert "tot-race" in registry

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "tot-race", "--demo", "--json", "--no-jev"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["winner_id"] == "box_z_cellular"
    assert any(p["branch_id"] == "box_a_minimal" for p in payload["pruned_branches"])

    # Also test --spec file execution
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(
        json.dumps(
            {
                "candidates": [
                    {"branch_id": "alpha", "label": "Alpha", "scores": [0.95] * 12},
                    {"branch_id": "beta", "label": "Beta", "scores": [0.10] * 12},
                ]
            }
        ),
        encoding="utf-8",
    )
    proc_spec = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "tot-race",
            "--spec",
            str(spec_file),
            "--json",
            "--no-jev",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_spec.returncode == 0, proc_spec.stderr
    spec_payload = json.loads(proc_spec.stdout)
    assert spec_payload["winner_id"] == "alpha"
    assert spec_payload["compute_saved_fraction"] > 0.0
