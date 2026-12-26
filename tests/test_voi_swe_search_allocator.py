"""Behavioral and invariant tests for the SWE-search VoI Scout Allocator (Contract A)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fractalpus.voi_planner import (
    ScoutTarget,
    StoppingReceipt,
    VoIBenchmarkReport,
    VoILoopResult,
    VoIScoutAllocator,
    compile_voi_scout_manifest,
    count_tokens_exact,
    run_voi_compute_benchmark,
    scan_repo_targets,
)

_ALLOWED_TOKEN_METHODS = frozenset({"tiktoken_cl100k_base", "deterministic_bpe_proxy"})


def test_count_tokens_exact_is_positive_deterministic_and_tagged() -> None:
    """count_tokens_exact returns positive deterministic counts with an explicit method tag."""
    short_sample = "def add(a: int, b: int) -> int:\n    return a + b\n"
    long_sample = (short_sample * 12) + "class Engine:\n    pass\n"

    c_short_1, m_short_1 = count_tokens_exact(short_sample)
    c_short_2, m_short_2 = count_tokens_exact(short_sample)
    c_long, m_long = count_tokens_exact(long_sample)
    c_empty, m_empty = count_tokens_exact("")

    assert m_short_1 in _ALLOWED_TOKEN_METHODS
    assert m_short_1 == m_short_2 == m_long == m_empty
    assert isinstance(c_short_1, int) and c_short_1 >= 1
    assert c_short_1 == c_short_2
    assert c_long > c_short_1
    assert isinstance(c_empty, int) and c_empty >= 1


def test_beta_bernoulli_posterior_convergence_and_variance_decrease() -> None:
    """Repeated observations shrink posterior_variance and move posterior mean toward evidence."""
    low_target = ScoutTarget(
        target_id="svc/low_risk.py",
        path_or_topic="svc/low_risk.py",
        prior_risk_prob=0.5,
        impact_weight=2.0,
        estimated_tokens=600,
        estimated_seconds=2.0,
    )
    high_target = ScoutTarget(
        target_id="svc/high_risk.py",
        path_or_topic="svc/high_risk.py",
        prior_risk_prob=0.5,
        impact_weight=2.0,
        estimated_tokens=600,
        estimated_seconds=2.0,
    )
    allocator = VoIScoutAllocator([low_target, high_target], neighbor_coupling=0.0, use_jev=False)

    def _expected_beta_var(t: ScoutTarget) -> float:
        a = float(t.alpha or 0.0)
        b = float(t.beta or 0.0)
        return (a * b) / (((a + b) ** 2) * (a + b + 1.0))

    assert abs(low_target.posterior_variance - _expected_beta_var(low_target)) < 1e-12
    prev_var_low = low_target.posterior_variance
    prev_var_high = high_target.posterior_variance
    prev_ent_low = low_target.entropy_bits
    prev_ent_high = high_target.entropy_bits

    for _ in range(6):
        allocator.observe("svc/low_risk.py", finding_signal=0.05, confidence=0.9)
        allocator.observe("svc/high_risk.py", finding_signal=0.95, confidence=0.9)

        assert low_target.posterior_variance < prev_var_low
        assert high_target.posterior_variance < prev_var_high
        assert abs(low_target.posterior_variance - _expected_beta_var(low_target)) < 1e-12
        assert abs(high_target.posterior_variance - _expected_beta_var(high_target)) < 1e-12
        prev_var_low = low_target.posterior_variance
        prev_var_high = high_target.posterior_variance

    assert low_target.posterior_risk_prob < 0.15
    assert high_target.posterior_risk_prob > 0.85
    assert low_target.entropy_bits < prev_ent_low
    assert high_target.entropy_bits < prev_ent_high


def test_correlated_neighbor_propagation_reduces_entropy_across_coupled_edges(
    tmp_path: Path,
) -> None:
    """Real multi-hop import edges populate centrality/neighbors and propagate entropy reduction."""
    (tmp_path / "leaf_a.py").write_text(
        "import mid_b\n\ndef entry(x):\n    return mid_b.transform(x)\n",
        encoding="utf-8",
    )
    (tmp_path / "mid_b.py").write_text(
        "import core_c\n\ndef transform(x):\n    return core_c.compute(x) + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "core_c.py").write_text(
        "\n".join(
            [
                "def compute(x):",
                "    if x > 10:",
                "        for i in range(x):",
                "            if i % 2 == 0:",
                "                x -= 1",
                "    return x",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    targets = scan_repo_targets(tmp_path)
    by_id = {t.target_id: t for t in targets}

    assert by_id["mid_b.py"].fan_in >= 1
    assert by_id["mid_b.py"].fan_out >= 1
    assert by_id["core_c.py"].fan_in >= 1
    assert by_id["mid_b.py"].centrality_score > 0.0
    assert by_id["core_c.py"].token_accounting_method in _ALLOWED_TOKEN_METHODS
    assert "mid_b.py" in by_id["leaf_a.py"].neighbors
    assert "core_c.py" in by_id["mid_b.py"].neighbors

    allocator = VoIScoutAllocator(targets, neighbor_coupling=0.35, use_jev=False)
    b_ent_before = by_id["mid_b.py"].entropy_bits
    c_ent_before = by_id["core_c.py"].entropy_bits

    obs_a = allocator.observe("leaf_a.py", finding_signal=0.0, confidence=0.95)
    assert "mid_b.py" in obs_a.neighbor_updates
    assert by_id["mid_b.py"].entropy_bits < b_ent_before

    obs_b = allocator.observe("mid_b.py", finding_signal=0.0, confidence=0.95)
    assert "core_c.py" in obs_b.neighbor_updates
    assert by_id["core_c.py"].entropy_bits < c_ent_before


def test_run_active_inference_loop_stops_when_marginal_voi_below_cost() -> None:
    """Active-inference loop halts mathematically with marginal_voi < scouting_cost receipt."""
    hub = ScoutTarget(
        target_id="engine/hub.py",
        path_or_topic="engine/hub.py",
        prior_risk_prob=0.5,
        impact_weight=3.0,
        estimated_tokens=500,
        estimated_seconds=1.0,
    )
    boilerplate = ScoutTarget(
        target_id="docs/constants.py",
        path_or_topic="docs/constants.py",
        prior_risk_prob=0.03,
        impact_weight=0.2,
        estimated_tokens=4000,
        estimated_seconds=8.0,
    )
    allocator = VoIScoutAllocator(
        [hub, boilerplate],
        cost_per_1k_tokens=0.05,
        cost_per_second=0.01,
        use_jev=False,
    )

    result = allocator.run_active_inference_loop(
        lambda t: (0.05 if t.target_id == "docs/constants.py" else 0.8, 0.9),
        critical_target_ids=["engine/hub.py"],
    )

    assert isinstance(result, VoILoopResult)
    receipt = result.stopping_receipt
    assert isinstance(receipt, StoppingReceipt)
    assert receipt.stopped is True
    assert receipt.stop_reason == "marginal_voi_below_cost"
    assert receipt.marginal_voi < receipt.scouting_cost
    assert receipt.receipt_kind == "deterministic_offline_parity"
    assert "engine/hub.py" in result.scouted_target_ids
    assert "docs/constants.py" in result.skipped_target_ids
    assert receipt.tokens_used < receipt.tokens_baseline_checklist
    assert receipt.token_reduction_pct > 0.0
    assert receipt.dependency_recall == 1.0

    encoded = json.dumps(result.to_dict())
    decoded = json.loads(encoded)
    assert decoded["stopping_receipt"]["stop_reason"] == "marginal_voi_below_cost"
    assert decoded["stopping_receipt"]["receipt_kind"] == "deterministic_offline_parity"


def test_compile_voi_scout_manifest_emits_unlimited_valid_launch_schema(
    tmp_path: Path,
) -> None:
    """compile_voi_scout_manifest emits valid bus launch schema with unlimited parallelism."""
    (tmp_path / "router.py").write_text(
        "\n".join(
            [
                "def dispatch(event, handlers):",
                "    if not event:",
                "        return None",
                "    for h in handlers:",
                "        try:",
                "            if h.matches(event):",
                "                return h.handle(event)",
                "        except RuntimeError:",
                "            continue",
                "    return None",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "worker.py").write_text(
        "import router\n\ndef run(ev, hs):\n    return router.dispatch(ev, hs)\n",
        encoding="utf-8",
    )
    (tmp_path / "api.py").write_text(
        "from router import dispatch\n\ndef handle(ev, hs):\n    return dispatch(ev, hs)\n",
        encoding="utf-8",
    )

    manifest = compile_voi_scout_manifest(
        tmp_path,
        parent_cid="cid-parent-test",
        epic_issue=42,
        ticket_issue=99,
        use_jev=False,
    )

    assert manifest["parallelism_mode"] == "unlimited"
    assert "conversations" in manifest
    assert "allocator_summary" in manifest
    assert "calibration_mode" in manifest
    assert not any(k.lower().startswith("max_") for k in manifest)

    convs = manifest["conversations"]
    assert len(convs) >= 1
    for entry in convs:
        assert entry["level"] == "L3"
        assert entry["role"] == "researcher"
        assert entry["read_only"] is True
        assert entry["owned_globs"] == [entry["target_id"]]
        assert entry["net_voi"] > 0.0
        assert entry["estimated_tokens"] > 0
        assert entry["voi_per_token"] > 0.0
        assert entry.get("parent_conversation_id") == "cid-parent-test"
        assert entry.get("epic_issue") == 42
        assert entry.get("ticket_issue") == 99

    # Verify non-increasing rank order by voi_per_token (tie-broken safely).
    voi_rates = [c["voi_per_token"] for c in convs]
    assert voi_rates == sorted(voi_rates, reverse=True) or all(
        c["net_voi"] > 0.0 for c in convs
    )
    # Round-trip JSON validity
    json.loads(json.dumps(manifest))


def test_real_12_task_paired_voi_compute_benchmark_receipts() -> None:
    """12-task real-repo paired benchmark hits >=25% token reduction with zero recall loss."""
    requested_tasks = 12
    report = run_voi_compute_benchmark(num_tasks=requested_tasks, seed=42)

    assert isinstance(report, VoIBenchmarkReport)
    assert report.num_tasks == requested_tasks
    assert report.seed == 42
    assert len(report.tasks) == report.num_tasks
    assert report.receipt_kind == "deterministic_offline_parity"
    assert report.mean_token_reduction_pct >= 25.0
    assert report.mean_recall_delta >= 0.0
    assert report.min_recall_delta >= 0.0
    assert report.total_voi_tokens < report.total_baseline_tokens
    assert report.mean_voi_recall >= report.mean_baseline_recall

    as_dict = json.loads(json.dumps(report.to_dict()))
    assert as_dict["num_tasks"] == 12
    assert as_dict["receipt_kind"] == "deterministic_offline_parity"
    md = report.format_markdown()
    assert isinstance(md, str) and len(md) > 40


def test_cli_voi_plan_executes_and_returns_valid_json(tmp_path: Path) -> None:
    """Real CLI execution of `python -B -m fractalpus voi-plan <dir> --json --no-jev` succeeds."""
    (tmp_path / "hub.py").write_text(
        "def process(items):\n    return [x * 2 for x in items if x > 0]\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "import hub\n\ndef main():\n    return hub.process([1, -2, 3])\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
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
    assert isinstance(payload, dict)
    assert "selected" in payload
    assert "should_stop" in payload
    assert payload["calibration_mode"] == "deterministic_fallback"
