"""Mathematical & behavioral tests for the Active-Inference VoI Scout Allocator (#2130)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.commands import discover_commands
from fractalpus.voi_planner import (
    ScoutTarget,
    VoIScoutAllocator,
    expected_information_gain,
    scan_repo_targets,
    shannon_entropy,
)


def test_eig_and_voi_prefer_high_uncertainty_high_impact_over_near_certain() -> None:
    """High-uncertainty (p~0.5) high-impact targets strictly outrank near-certain low-impact targets."""
    uncertain_high = ScoutTarget(
        target_id="core/orchestrator.py",
        path_or_topic="core/orchestrator.py",
        prior_risk_prob=0.5,
        impact_weight=5.0,
        estimated_tokens=1000,
        estimated_seconds=5.0,
    )
    certain_low_pos = ScoutTarget(
        target_id="utils/const_true.py",
        path_or_topic="utils/const_true.py",
        prior_risk_prob=0.99,
        impact_weight=0.5,
        estimated_tokens=1000,
        estimated_seconds=5.0,
    )
    certain_low_neg = ScoutTarget(
        target_id="utils/const_false.py",
        path_or_topic="utils/const_false.py",
        prior_risk_prob=0.01,
        impact_weight=0.5,
        estimated_tokens=1000,
        estimated_seconds=5.0,
    )

    assert expected_information_gain(0.5) > expected_information_gain(0.99)
    assert expected_information_gain(0.5) > expected_information_gain(0.01)

    allocator = VoIScoutAllocator(
        [certain_low_pos, uncertain_high, certain_low_neg],
        use_jev=False,
    )
    v_high = allocator.evaluate_target(uncertain_high)
    v_pos = allocator.evaluate_target(certain_low_pos)
    v_neg = allocator.evaluate_target(certain_low_neg)

    assert v_high.eig_bits > v_pos.eig_bits
    assert v_high.eig_bits > v_neg.eig_bits
    assert v_high.expected_voi > v_pos.expected_voi
    assert v_high.expected_voi > v_neg.expected_voi
    assert v_high.voi_per_cost > v_pos.voi_per_cost

    decision = allocator.select_next_batch()
    assert not decision.should_stop
    assert decision.selected[0].target_id == "core/orchestrator.py"


def test_sequential_bayesian_updates_collapse_entropy_and_trigger_optimal_stopping() -> None:
    """Repeated scout findings reduce posterior entropy and stop when marginal VoI < cost."""
    target = ScoutTarget(
        target_id="engine/scheduler.py",
        path_or_topic="engine/scheduler.py",
        prior_risk_prob=0.5,
        impact_weight=2.0,
        estimated_tokens=1000,
        estimated_seconds=5.0,
    )
    allocator = VoIScoutAllocator(
        [target],
        cost_per_1k_tokens=0.05,
        cost_per_second=0.01,
        use_jev=False,
    )

    initial = allocator.select_next_batch()
    assert not initial.should_stop
    assert len(initial.selected) == 1

    prev_entropy = target.entropy_bits
    stopped_decision = None
    for _ in range(10):
        obs = allocator.observe("engine/scheduler.py", finding_signal=0.0, confidence=0.9)
        assert obs.posterior_entropy_bits < prev_entropy
        prev_entropy = obs.posterior_entropy_bits
        dec = allocator.select_next_batch()
        if dec.should_stop:
            stopped_decision = dec
            break

    assert stopped_decision is not None
    assert stopped_decision.should_stop is True
    assert stopped_decision.stop_reason == "marginal_voi_below_cost"
    assert stopped_decision.selected == []
    assert shannon_entropy(target.posterior_risk_prob) < 0.75


def test_correlated_neighbor_propagation_reduces_coupled_neighbor_entropy() -> None:
    """Observing a module propagates damped Bayesian evidence to coupled neighbors."""
    primary = ScoutTarget(
        target_id="pkg/hub.py",
        path_or_topic="pkg/hub.py",
        prior_risk_prob=0.5,
        impact_weight=3.0,
        neighbors=("pkg/spoke.py",),
    )
    neighbor = ScoutTarget(
        target_id="pkg/spoke.py",
        path_or_topic="pkg/spoke.py",
        prior_risk_prob=0.5,
        impact_weight=2.0,
        neighbors=("pkg/hub.py",),
    )
    allocator = VoIScoutAllocator([primary, neighbor], neighbor_coupling=0.35, use_jev=False)
    neighbor_entropy_before = neighbor.entropy_bits

    obs = allocator.observe("pkg/hub.py", finding_signal=0.0, confidence=0.9)

    assert "pkg/spoke.py" in obs.neighbor_updates
    assert obs.neighbor_updates["pkg/spoke.py"] > 0.0
    assert neighbor.entropy_bits < neighbor_entropy_before


def test_scan_repo_targets_ranks_complex_high_fan_in_above_trivial_utility(
    tmp_path: Path,
) -> None:
    """AST-based repo scanner ranks a complex high-fan-in module above a 2-line utility."""
    (tmp_path / "trivial.py").write_text(
        '"""Tiny helper."""\n\ndef add(a, b):\n    return a + b\n',
        encoding="utf-8",
    )
    (tmp_path / "core_hub.py").write_text(
        "\n".join(
            [
                "def route(x, y, mode):",
                "    if mode == 'a':",
                "        for i in range(x):",
                "            if i % 2 == 0 and y > 0:",
                "                try:",
                "                    y -= 1",
                "                except Exception:",
                "                    pass",
                "    elif mode == 'b':",
                "        while x > 0:",
                "            x -= 1",
                "    return x if x > y else y",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "caller_one.py").write_text("import core_hub\n", encoding="utf-8")
    (tmp_path / "caller_two.py").write_text("from core_hub import route\n", encoding="utf-8")

    targets = scan_repo_targets(tmp_path)
    by_id = {t.target_id: t for t in targets}
    assert "core_hub.py" in by_id
    assert "trivial.py" in by_id
    assert by_id["core_hub.py"].fan_in >= 2
    assert by_id["core_hub.py"].ast_complexity > by_id["trivial.py"].ast_complexity

    allocator = VoIScoutAllocator(targets, use_jev=False)
    decision = allocator.select_next_batch()
    assert not decision.should_stop
    ranked_ids = [v.target_id for v in decision.selected]
    assert ranked_ids.index("core_hub.py") < ranked_ids.index("trivial.py")


def test_deterministic_fallback_when_jev_api_key_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allocator falls back cleanly without fabricating call_id when JEV_API_KEY is empty."""
    monkeypatch.setenv("JEV_API_KEY", "")
    allocator = VoIScoutAllocator(
        [ScoutTarget(target_id="mod.py", path_or_topic="mod.py", prior_risk_prob=0.5)],
        use_jev=True,
    )
    decision = allocator.select_next_batch()
    assert decision.calibration_mode == "deterministic_fallback"
    assert decision.jev_call_id is None
    assert decision.jev_cost_usd == 0.0


def test_cli_voi_plan_auto_discovers_and_outputs_valid_json(tmp_path: Path) -> None:
    """voi-plan auto-discovers in fractalpus.commands and emits valid JSON via CLI."""
    registry = discover_commands()
    assert "voi-plan" in registry

    (tmp_path / "sample.py").write_text(
        "def compute(x):\n    if x > 0:\n        return x * 2\n    return 0\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "voi-plan",
            str(tmp_path),
            "--json",
            "--no-jev",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert "selected" in payload
    assert "should_stop" in payload
    assert payload["calibration_mode"] == "deterministic_fallback"
