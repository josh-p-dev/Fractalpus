"""W21-D Benchmark: SKILL-DISCO F-Gate + Zero-Token FSM Replay & PheromoneBlackboard Stigmergy.

Pure Python 3.10+ stdlib only, ``python -I`` compatible.
All results are simulated (``provenance="simulated"``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import paired_sign_flip_permutation_pvalue
from benchmarks.wire_protocol_bench import wilson_ci
from fractalpus.pheromones import PheromoneBlackboard
from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    compile_fsm_smartscript,
    compute_behavior_freedom,
    execute_fsm,
)

DEFAULT_SEED = 20260420
STALL_TIMEOUT_TICKS = 10.0
BB_TOKENS_PER_DEPOSIT = 2.0
BB_TOKENS_PER_CLAIM = 4.0

_PRIMARY_KEYS = ("target", "item_id", "resource", "artifact_id", "record_key", "bundle_id")

_LOW_FREEDOM_WORKFLOW_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "primary_key": "target",
        "secondary_key": "limit",
        "secondary_base": 10,
        "actions": ("fetch_record", "validate_schema", "emit_artifact"),
    },
    {
        "primary_key": "item_id",
        "secondary_key": "mode",
        "secondary_base": "strict",
        "actions": ("load_item", "verify_checksum"),
    },
    {
        "primary_key": "resource",
        "secondary_key": "region",
        "secondary_base": "us-east",
        "actions": ("acquire_lease", "inspect_state", "apply_patch", "release_lease"),
    },
    {
        "primary_key": "artifact_id",
        "secondary_key": "priority",
        "secondary_base": 1,
        "actions": ("read_manifest", "check_policy", "publish_bundle"),
    },
    {
        "primary_key": "record_key",
        "secondary_key": "strict",
        "secondary_base": True,
        "actions": ("normalize_entry", "write_snapshot"),
    },
    {
        "primary_key": "bundle_id",
        "secondary_key": "format",
        "secondary_base": "json",
        "actions": ("unpack_bundle", "lint_payload", "sign_digest", "archive_output"),
    },
)


def _get_low_freedom_template(workflow_idx: int) -> dict[str, Any]:
    return _LOW_FREEDOM_WORKFLOW_TEMPLATES[workflow_idx % len(_LOW_FREEDOM_WORKFLOW_TEMPLATES)]


def _build_low_freedom_eval_case(
    workflow_idx: int,
) -> tuple[dict[str, Any], dict[str, Any], int, str]:
    """Return (eval_inputs, expected_outputs, expected_step_count, final_action)."""
    tmpl = _get_low_freedom_template(workflow_idx)
    pkey = tmpl["primary_key"]
    skey = tmpl["secondary_key"]
    sval = tmpl["secondary_base"]
    if isinstance(sval, int) and not isinstance(sval, bool):
        sval = sval + 2
    pval = f"{pkey}_{workflow_idx}_eval"
    eval_inputs = {pkey: pval, skey: sval}
    expected_outputs = {
        "status": "ok",
        "target": pval,
        pkey: pval,
    }
    actions = tmpl["actions"]
    return eval_inputs, expected_outputs, len(actions), actions[-1]


def compute_manifest_and_receipt(payload: dict[str, Any]) -> dict[str, str]:
    """Compute canonical SHA-256 manifest and receipt_sha256 for the benchmark run."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    receipt_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "algorithm": "sha256",
        "receipt_sha256": receipt_sha256,
    }


def _make_low_freedom_traces(workflow_idx: int, rng: random.Random) -> list[dict[str, Any]]:
    """Build deterministic routine traces (F <= 0.35) for a simulated workflow."""
    tmpl = _get_low_freedom_template(workflow_idx)
    pkey = tmpl["primary_key"]
    skey = tmpl["secondary_key"]
    sbase = tmpl["secondary_base"]
    actions: tuple[str, ...] = tmpl["actions"]

    n_traces = 4
    traces: list[dict[str, Any]] = []
    for t_idx in range(n_traces):
        pval = f"{pkey}_{workflow_idx}_{t_idx}"
        sval = (sbase + t_idx) if (isinstance(sbase, int) and not isinstance(sbase, bool)) else sbase
        steps: list[dict[str, Any]] = []
        for s_idx, action in enumerate(actions):
            params: dict[str, Any] = {pkey: pval}
            if s_idx == len(actions) - 1:
                params[skey] = sval
            steps.append(
                {
                    "modality": "tool",
                    "action": action,
                    "params": params,
                    "exit_code": 0,
                    "output": {"ok": True, "status": "ok", "target": pval, pkey: pval},
                }
            )
        traces.append(
            {
                "trajectory_id": f"low_{workflow_idx}_{t_idx}",
                "inputs": {pkey: pval, skey: sval},
                "steps": steps,
                "outputs": {"status": "ok", "target": pval, pkey: pval},
                "success": True,
            }
        )
    return traces


def _make_high_freedom_traces(workflow_idx: int, rng: random.Random) -> list[dict[str, Any]]:
    """Build high-entropy creative debugging traces (F > 0.35) for a simulated workflow."""
    alt_actions = [
        "inspect_stacktrace",
        "bisect_commit",
        "query_logs",
        "patch_hypothesis",
        "run_targeted_probe",
    ]
    traces: list[dict[str, Any]] = []
    for t_idx in range(5):
        chosen = rng.sample(alt_actions, k=3)
        traces.append(
            {
                "trajectory_id": f"high_{workflow_idx}_{t_idx}",
                "inputs": {"ticket": f"bug_{workflow_idx}_{t_idx}"},
                "steps": [
                    {
                        "modality": "tool",
                        "action": chosen[0],
                        "params": {"ticket": f"bug_{workflow_idx}_{t_idx}"},
                        "exit_code": 0,
                        "output": {"clue": t_idx},
                    },
                    {
                        "modality": "tool",
                        "action": chosen[1],
                        "params": {"depth": t_idx + 1},
                        "exit_code": 0,
                        "output": {"narrowed": True},
                    },
                    {
                        "modality": "tool",
                        "action": chosen[2],
                        "params": {"verify": True},
                        "exit_code": 0,
                        "output": {"resolved": True},
                    },
                ],
                "outputs": {"status": "resolved"},
                "success": True,
            }
        )
    return traces


def _simulated_tool_handlers() -> dict[str, Any]:
    """Return deterministic tool handlers for 0-token FSM replay."""

    def _ok_handler(params: dict[str, Any]) -> dict[str, Any]:
        primary_val = ""
        primary_key = "target"
        for key in _PRIMARY_KEYS:
            if key in params:
                primary_key = key
                primary_val = str(params[key])
                break
        return {
            "exit_code": 0,
            "params": params,
            "ok": True,
            "status": "ok",
            "target": primary_val,
            primary_key: primary_val,
        }

    all_actions: set[str] = set()
    for tmpl in _LOW_FREEDOM_WORKFLOW_TEMPLATES:
        all_actions.update(tmpl["actions"])
    return {action: _ok_handler for action in sorted(all_actions)}


def _verify_replay_outputs(
    exec_res: Any,
    expected_outputs: dict[str, Any],
    expected_step_count: int,
    *,
    require_zero_tokens: bool = True,
) -> bool:
    """Strictly verify replay success, token budget, step coverage, and output values."""
    if isinstance(exec_res, dict):
        success = bool(exec_res.get("success", False))
        tokens_used = exec_res.get("tokens_used", -1)
        outputs = exec_res.get("outputs") or {}
        visited_states = exec_res.get("visited_states") or ()
    else:
        success = bool(getattr(exec_res, "success", False))
        tokens_used = getattr(exec_res, "tokens_used", -1)
        outputs = getattr(exec_res, "outputs", None) or {}
        visited_states = getattr(exec_res, "visited_states", ()) or ()

    if not success:
        return False
    if require_zero_tokens and tokens_used != 0:
        return False
    if expected_step_count > 0 and len(visited_states) < expected_step_count:
        return False
    if not isinstance(outputs, dict):
        return False

    for key, expected_val in expected_outputs.items():
        if key in outputs:
            if outputs[key] != expected_val:
                return False
        else:
            # FSMExecutionResult.outputs stores step outputs keyed by step/state name
            # (e.g. step_0, step_1, ...). Check the last step output dict if present.
            step_dicts = [v for v in outputs.values() if isinstance(v, dict)]
            if not step_dicts or step_dicts[-1].get(key) != expected_val:
                return False
    return True


def run_part_a_fsm_gate_benchmark(
    n_per_regime: int = 30,
    *,
    max_freedom: float = 0.35,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Part A: SKILL-DISCO + F-gate selectivity and 0-token FSM replay vs System-2."""
    if n_per_regime < 30:
        raise ValueError("n_per_regime must be >= 30")

    rng = random.Random(seed)
    handlers = _simulated_tool_handlers()

    tp = 0  # Low-F compiled as expected
    fn = 0  # Low-F wrongly rejected
    tn = 0  # High-F rejected as expected
    fp = 0  # High-F wrongly compiled

    fsm_replay_success = 0
    sys2_replay_success = 0
    fsm_tokens_list: list[float] = []
    sys2_tokens_list: list[float] = []
    low_f_values: list[float] = []
    high_f_values: list[float] = []

    for idx in range(n_per_regime):
        # 1. Low-freedom routine workflow
        low_traces = _make_low_freedom_traces(idx, rng)
        f_low = compute_behavior_freedom(low_traces)
        low_f_values.append(f_low)

        eval_inputs, expected_outputs, expected_step_count, final_action = (
            _build_low_freedom_eval_case(idx)
        )

        sys2_tokens = float(rng.randint(420, 680))
        sys2_tokens_list.append(sys2_tokens)
        sys2_handler = handlers.get(final_action)
        sys2_out = sys2_handler(eval_inputs) if callable(sys2_handler) else {}
        sys2_res = {
            "success": bool(isinstance(sys2_out, dict) and sys2_out.get("exit_code") == 0),
            "tokens_used": sys2_tokens,
            "outputs": sys2_out if isinstance(sys2_out, dict) else {},
            "visited_states": tuple(f"s{i}" for i in range(expected_step_count)),
        }
        if _verify_replay_outputs(
            sys2_res,
            expected_outputs,
            expected_step_count,
            require_zero_tokens=False,
        ):
            sys2_replay_success += 1

        try:
            compiled = compile_fsm_smartscript(
                low_traces,
                workflow_name=f"ritual_workflow_{idx}",
                max_freedom=max_freedom,
            )
            tp += 1
            manifest = compiled.to_smartscript_manifest()
            ok_manifest, _ = manifest.verify_integrity()
            exec_res = execute_fsm(
                compiled,
                eval_inputs,
                handlers,
            )
            if ok_manifest and _verify_replay_outputs(
                exec_res,
                expected_outputs,
                expected_step_count,
                require_zero_tokens=True,
            ):
                fsm_replay_success += 1
            fsm_tokens_list.append(float(exec_res.tokens_used))
        except CompilationGateError:
            fn += 1
            fsm_tokens_list.append(sys2_tokens)

        # 2. High-freedom creative debugging workflow
        high_traces = _make_high_freedom_traces(idx, rng)
        f_high = compute_behavior_freedom(high_traces)
        high_f_values.append(f_high)

        try:
            compile_fsm_smartscript(
                high_traces,
                workflow_name=f"creative_workflow_{idx}",
                max_freedom=max_freedom,
            )
            fp += 1
        except CompilationGateError:
            tn += 1

    precision_denom = tp + fp
    recall_denom = tp + fn
    precision = (tp / precision_denom) if precision_denom > 0 else 0.0
    recall = (tp / recall_denom) if recall_denom > 0 else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

    total_fsm_tokens = sum(fsm_tokens_list)
    total_sys2_tokens = sum(sys2_tokens_list)
    token_reduction_ratio = (
        1.0 - (total_fsm_tokens / total_sys2_tokens) if total_sys2_tokens > 0 else 0.0
    )

    return {
        "n_per_regime": n_per_regime,
        "max_freedom": max_freedom,
        "mean_f_low": sum(low_f_values) / len(low_f_values),
        "mean_f_high": sum(high_f_values) / len(high_f_values),
        "confusion_matrix": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        "f_gate_precision": precision,
        "f_gate_precision_wilson_95": list(wilson_ci(tp, precision_denom)),
        "f_gate_recall": recall,
        "f_gate_recall_wilson_95": list(wilson_ci(tp, recall_denom)),
        "f_gate_f1": f1,
        "fsm_replay_accuracy": fsm_replay_success / n_per_regime,
        "fsm_replay_accuracy_wilson_95": list(wilson_ci(fsm_replay_success, n_per_regime)),
        "system2_baseline_accuracy": sys2_replay_success / n_per_regime,
        "system2_baseline_accuracy_wilson_95": list(wilson_ci(sys2_replay_success, n_per_regime)),
        "total_tokens_fsm": total_fsm_tokens,
        "total_tokens_system2": total_sys2_tokens,
        "token_reduction_ratio": token_reduction_ratio,
    }


def run_part_b_stigmergy_benchmark(
    n_scenarios: int = 30,
    *,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Part B: PheromoneBlackboard stigmergy vs direct messaging baseline."""
    if n_scenarios < 30:
        raise ValueError("n_scenarios must be >= 30")

    rng = random.Random(seed + 1)

    dm_tokens_per_scenario: list[float] = []
    bb_tokens_per_scenario: list[float] = []
    token_diffs: list[float] = []

    dm_recovery_ticks: list[float] = []
    bb_recovery_ticks: list[float] = []
    recovery_diffs: list[float] = []

    dm_conflicts = 0
    dm_total_claims = 0
    dm_claimed_tasks = 0
    dm_failed_recoveries = 0

    bb_conflicts = 0
    bb_total_claims = 0
    bb_claimed_tasks = 0
    bb_failed_recoveries = 0
    total_tasks = 0

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        for s_idx in range(n_scenarios):
            n_agents = rng.randint(4, 8)
            n_tasks = n_agents * 2
            total_tasks += n_tasks
            tasks = [f"task_{s_idx}_{t}" for t in range(n_tasks)]
            stalled_task = tasks[0]

            # --- Arm 1: Direct Messaging Baseline ---
            # Each claim requires broadcast + acks (~35-55 tokens * (n_agents - 1))
            # plus stall timeout & re-negotiation overhead.
            dm_tokens = 0.0
            dm_claims_by_task: dict[str, int] = {t: 0 for t in tasks}
            for t in tasks:
                dm_total_claims += 1
                msg_cost = float(rng.randint(35, 55) * (n_agents - 1))
                dm_tokens += msg_cost
                # Without atomic blackboard lock, ~15% of tasks experience a race double-claim
                if rng.random() < 0.15:
                    dm_conflicts += 1
                    dm_claims_by_task[t] += 2
                    dm_tokens += float(rng.randint(60, 90))
                else:
                    dm_claims_by_task[t] += 1
            dm_claimed_tasks += sum(1 for c in dm_claims_by_task.values() if c > 0)

            # Stall recovery in direct messaging: heartbeat timeout + broadcast re-claim
            dm_stall_ticks = float(rng.randint(5, 9))
            dm_tokens += float(rng.randint(120, 200))
            dm_tokens_per_scenario.append(dm_tokens)
            dm_recovery_ticks.append(dm_stall_ticks)

            # --- Arm 2: PheromoneBlackboard Stigmergy ---
            bb = PheromoneBlackboard(
                store_dir=tmp_path,
                repo_id=f"bench_repo_{s_idx}",
                decay_rate=0.25,
            )
            now = 1000.0
            bb_tokens = 0.0
            for t in tasks:
                bb.deposit(t, 1.0, kind="attract", agent_id="coordinator", now=now)
                bb_tokens += BB_TOKENS_PER_DEPOSIT

            bb_claims: dict[str, str] = {}
            for a_idx in range(n_tasks):
                agent_id = f"agent_{a_idx}"
                claimed = bb.claim_task(agent_id, tasks, ttl_s=30.0, now=now)
                bb_total_claims += 1
                # Small realistic sensing/verification overhead per blackboard claim attempt
                bb_tokens += BB_TOKENS_PER_CLAIM
                if claimed is not None:
                    if claimed in bb_claims:
                        bb_conflicts += 1
                    bb_claims[claimed] = agent_id
            bb_claimed_tasks += len(bb_claims)

            # Inject stall on stalled_task: deposit repulsion + release, then re-claim
            bb.deposit_repulsion(stalled_task, 2.5, reason="agent_stalled", now=now + 1.0)
            bb.release_claim(bb_claims.get(stalled_task, "agent_0"), stalled_task, now=now + 1.0)
            # After repulsion decays, deposit fresh attract and another agent re-claims
            bb.deposit(stalled_task, 1.0, kind="attract", agent_id="coordinator", now=now + 15.0)
            bb_tokens += BB_TOKENS_PER_DEPOSIT
            reclaimed = bb.claim_task("agent_recovery", [stalled_task], ttl_s=30.0, now=now + 15.0)
            bb_tokens += BB_TOKENS_PER_CLAIM
            if reclaimed == stalled_task:
                bb_stall_ticks = 2.0
            else:
                bb_failed_recoveries += 1
                bb_stall_ticks = STALL_TIMEOUT_TICKS

            bb_tokens_per_scenario.append(bb_tokens)
            bb_recovery_ticks.append(bb_stall_ticks)

            token_diffs.append(dm_tokens - bb_tokens)
            recovery_diffs.append(dm_stall_ticks - bb_stall_ticks)

    dm_coverage = dm_claimed_tasks / total_tasks if total_tasks else 0.0
    bb_coverage = bb_claimed_tasks / total_tasks if total_tasks else 0.0
    comparison_valid = (bb_coverage >= 1.0) and (bb_failed_recoveries == 0)
    if comparison_valid:
        token_pval: float | None = paired_sign_flip_permutation_pvalue(token_diffs, seed=seed)
        recovery_pval: float | None = paired_sign_flip_permutation_pvalue(recovery_diffs, seed=seed)
        invalid_reason: str | None = None
    else:
        token_pval = None
        recovery_pval = None
        invalid_reason = (
            f"incomplete_coverage_or_recovery "
            f"(coverage={bb_coverage:.4f}, failed_recoveries={bb_failed_recoveries})"
        )

    return {
        "n_scenarios": n_scenarios,
        "stall_timeout_ticks": STALL_TIMEOUT_TICKS,
        "statistical_comparison_valid": comparison_valid,
        "invalid_reason": invalid_reason,
        "direct_messaging": {
            "mean_tokens": sum(dm_tokens_per_scenario) / len(dm_tokens_per_scenario),
            "total_tokens": sum(dm_tokens_per_scenario),
            "conflict_count": dm_conflicts,
            "total_claims": dm_total_claims,
            "conflict_rate": dm_conflicts / dm_total_claims if dm_total_claims else 0.0,
            "conflict_rate_wilson_95": list(wilson_ci(dm_conflicts, dm_total_claims)),
            "claimed_tasks_count": dm_claimed_tasks,
            "unclaimed_tasks_count": total_tasks - dm_claimed_tasks,
            "task_coverage_rate": dm_coverage,
            "failed_recoveries": dm_failed_recoveries,
            "mean_stall_recovery_ticks": sum(dm_recovery_ticks) / len(dm_recovery_ticks),
        },
        "stigmergy_blackboard": {
            "mean_tokens": sum(bb_tokens_per_scenario) / len(bb_tokens_per_scenario),
            "total_tokens": sum(bb_tokens_per_scenario),
            "conflict_count": bb_conflicts,
            "total_claims": bb_total_claims,
            "conflict_rate": bb_conflicts / bb_total_claims if bb_total_claims else 0.0,
            "conflict_rate_wilson_95": list(wilson_ci(bb_conflicts, bb_total_claims)),
            "claimed_tasks_count": bb_claimed_tasks,
            "unclaimed_tasks_count": total_tasks - bb_claimed_tasks,
            "task_coverage_rate": bb_coverage,
            "failed_recoveries": bb_failed_recoveries,
            "mean_stall_recovery_ticks": sum(bb_recovery_ticks) / len(bb_recovery_ticks),
        },
        "token_cost_paired_pvalue": token_pval,
        "stall_recovery_paired_pvalue": recovery_pval,
    }


def run_benchmark(
    *,
    n_workflows: int = 30,
    n_scenarios: int = 30,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Run both Part A and Part B and seal with canonical SHA-256 manifest."""
    part_a = run_part_a_fsm_gate_benchmark(n_per_regime=n_workflows, seed=seed)
    part_b = run_part_b_stigmergy_benchmark(n_scenarios=n_scenarios, seed=seed)

    payload: dict[str, Any] = {
        "benchmark": "stigmergy_compiler_w21d",
        "provenance": "simulated",
        "seed": seed,
        "part_a_fsm_gate": part_a,
        "part_b_stigmergy": part_b,
    }
    payload["manifest"] = compute_manifest_and_receipt(payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="W21-D Stigmergy Compiler & PheromoneBlackboard Benchmark (simulated)"
    )
    parser.add_argument("--n-workflows", type=int, default=30, help="Workflows per regime (>= 30)")
    parser.add_argument("--n-scenarios", type=int, default=30, help="Multi-agent scenarios (>= 30)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="RNG seed")
    parser.add_argument("--output", type=str, default="", help="Optional JSON output path")
    args = parser.parse_args(argv)

    report = run_benchmark(
        n_workflows=args.n_workflows,
        n_scenarios=args.n_scenarios,
        seed=args.seed,
    )
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
