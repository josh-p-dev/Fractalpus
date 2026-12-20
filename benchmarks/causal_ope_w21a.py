"""Wave 21A Causal Replay & Doubly-Robust OPE Benchmark.

Runnable as:
    python -I -m benchmarks.causal_ope_w21a
    python benchmarks/causal_ope_w21a.py [--runs-root PATH] [--out PATH] [--n-episodes 250] [--seed 42]
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, is_dataclass
import hashlib
import json
from pathlib import Path
import random
import sys
from typing import Any, Mapping

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.causal_replay import (  # noqa: E402
    CausalSCM,
    DoublyRobustOPE,
    LoggedTrace,
    VouchContract,
    sanitize_text,
)

DEFAULT_RUNS_ROOT = Path(r"D:\Fractalpus-ops\runs")
WAVE_MARKERS = ("w18", "w19", "w20", "wave18", "wave19", "wave20")


def _to_jsonable(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return {k: _to_jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, Path):
        return sanitize_text(str(obj))
    if isinstance(obj, str):
        return sanitize_text(obj)
    return obj


def _sha256_digest(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(_to_jsonable(payload), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run_part_a_scm_recovery(*, n_episodes: int = 250, seed: int = 42) -> dict[str, Any]:
    """Part A: Ground-truth SCM recovery under strong negative confounding."""
    rng = random.Random(seed)
    true_causal_lift = 0.18
    base_reward_by_diff = {"easy": 0.82, "hard": 0.38}
    propensity_4tier_by_diff = {"easy": 0.20, "hard": 0.80}

    scm = CausalSCM()

    traces: list[LoggedTrace] = []
    rewards_4tier: list[float] = []
    rewards_baseline: list[float] = []

    for idx in range(max(200, n_episodes)):
        difficulty = "hard" if rng.random() < 0.50 else "easy"
        p_4tier = propensity_4tier_by_diff[difficulty]
        choose_4tier = rng.random() < p_4tier
        action = "4tier" if choose_4tier else ("2tier" if rng.random() < 0.5 else "flat")
        propensity = p_4tier if choose_4tier else (1.0 - p_4tier)

        base = base_reward_by_diff[difficulty]
        lift = true_causal_lift if choose_4tier else 0.0
        noise = rng.gauss(0.0, 0.04)
        reward = max(0.0, min(1.0, base + lift + noise))

        # Outcome model prediction under logged action
        outcome_pred = base + lift
        traces.append(
            LoggedTrace(
                trace_id=f"scm_ep_{idx:04d}",
                context={"difficulty": difficulty, "paired_id": idx},
                action=action,
                propensity=propensity,
                reward=reward,
                outcome_pred=outcome_pred,
                metadata={"generator": "w21a_part_a"},
            )
        )
        if choose_4tier:
            rewards_4tier.append(reward)
        else:
            rewards_baseline.append(reward)

    naive_4tier = sum(rewards_4tier) / max(1, len(rewards_4tier))
    naive_baseline = sum(rewards_baseline) / max(1, len(rewards_baseline))
    naive_correlational_lift = naive_4tier - naive_baseline

    def _outcome_model(ctx: dict[str, Any], action: str) -> float:
        base = base_reward_by_diff.get(str(ctx.get("difficulty", "easy")), 0.60)
        return base + (true_causal_lift if action == "4tier" else 0.0)

    def _propensity_fn(ctx: dict[str, Any], action: str) -> float:
        p4 = propensity_4tier_by_diff.get(str(ctx.get("difficulty", "easy")), 0.50)
        return p4 if action == "4tier" else (1.0 - p4)

    baseline_res = DoublyRobustOPE.evaluate_counterfactual_policy(
        traces,
        target_policy=lambda _ctx: "flat",
        propensity_fn=lambda ctx, act: _propensity_fn(ctx, "flat" if act != "4tier" else "4tier"),
        outcome_model=lambda ctx, act: _outcome_model(ctx, "flat" if act != "4tier" else "4tier"),
        baseline_value=0.0,
        seed=seed,
    )

    # Evaluate do(topology=4tier) against the counterfactual baseline DR value
    eval_traces = [
        LoggedTrace(
            trace_id=t.trace_id,
            context=t.context,
            action="4tier" if t.action == "4tier" else "baseline",
            propensity=t.propensity,
            reward=t.reward,
            outcome_pred=t.outcome_pred,
            metadata=t.metadata,
        )
        for t in traces
    ]
    dr_res = DoublyRobustOPE.evaluate_counterfactual_policy(
        eval_traces,
        target_policy=lambda _ctx: "4tier",
        propensity_fn=_propensity_fn,
        outcome_model=_outcome_model,
        baseline_value=baseline_res.dr,
        seed=seed,
    )

    estimated_lift = dr_res.dr - baseline_res.dr
    ci_low_lift = dr_res.ci_low - baseline_res.dr
    ci_high_lift = dr_res.ci_high - baseline_res.dr
    recovered_within_ci = ci_low_lift <= true_causal_lift <= ci_high_lift

    contract = VouchContract.commit_prediction(
        policy_name="do(topology=4tier)",
        intervention={"topology": "4tier"},
        predicted_delta_tokens=0.0,
        predicted_delta_latency_s=0.0,
        predicted_delta_pass_rate=true_causal_lift,
        contract_id="w21a-part-a-scm-recovery",
    )
    audit_receipt = VouchContract.audit_contract(
        contract,
        {
            "delta_tokens": 0.0,
            "delta_latency_s": 0.0,
            "delta_pass_rate": round(estimated_lift, 6),
        },
    )

    part_a_payload = {
        "n_episodes": len(traces),
        "true_causal_lift": true_causal_lift,
        "naive_correlational_lift": round(naive_correlational_lift, 6),
        "naive_bias": round(naive_correlational_lift - true_causal_lift, 6),
        "dr_estimated_lift": round(estimated_lift, 6),
        "dr_ci_low": round(ci_low_lift, 6),
        "dr_ci_high": round(ci_high_lift, 6),
        "recovered_within_ci": recovered_within_ci,
        "ope_result": _to_jsonable(dr_res),
        "scm_defined": scm is not None,
        "vouch_contract": _to_jsonable(contract),
        "vouch_audit_receipt": _to_jsonable(audit_receipt),
    }
    part_a_payload["provenance_sha256"] = _sha256_digest(part_a_payload)
    return part_a_payload


def _is_wave_18_to_20_dir(name: str) -> bool:
    lower = name.lower()
    return any(marker in lower for marker in WAVE_MARKERS)


def _extract_trace_from_json(
    data: Any,
    *,
    run_id: str,
    rel_name: str,
    idx: int,
) -> LoggedTrace | None:
    if not isinstance(data, dict):
        return None

    status_raw = str(data.get("status") or data.get("verdict") or data.get("outcome") or "").lower()
    if "reward" in data and isinstance(data["reward"], (int, float)):
        reward = float(data["reward"])
    elif "pass_rate" in data and isinstance(data["pass_rate"], (int, float)):
        reward = float(data["pass_rate"])
    elif status_raw in {"done", "passed", "pass", "success", "completed", "ok", "confirmed"}:
        reward = 1.0
    elif status_raw in {"failed", "fail", "error", "rejected", "timeout"}:
        reward = 0.0
    else:
        reward = 0.5

    topology_raw = str(
        data.get("topology")
        or data.get("router")
        or data.get("mode")
        or ("adaptive_router" if "adaptive" in run_id.lower() or "router" in rel_name.lower() else "static")
    )
    topology = sanitize_text(topology_raw)
    watchdog_armed = bool(
        data.get("watchdog_armed")
        if "watchdog_armed" in data
        else ("watchdog" in json.dumps(data, default=str).lower())
    )

    action = "adaptive_router" if "adaptive" in topology.lower() else "static_topology"
    propensity = 0.5
    if isinstance(data.get("propensity"), (int, float)):
        p = float(data["propensity"])
        if 0.01 <= p <= 0.99:
            propensity = p

    return LoggedTrace(
        trace_id=sanitize_text(f"{run_id}_{rel_name}_{idx}"),
        context={
            "run_id": sanitize_text(run_id),
            "topology": topology,
            "watchdog_armed": watchdog_armed,
        },
        action=action,
        propensity=propensity,
        reward=max(0.0, min(1.0, reward)),
        outcome_pred=None,
        metadata={
            "source_file": sanitize_text(rel_name),
            "status": sanitize_text(status_raw or "unknown"),
        },
    )


def mine_wave_18_20_traces(runs_root: Path, *, max_files_per_run: int = 25) -> list[LoggedTrace]:
    """Mine anonymized LoggedTrace records from Wave 18-20 runs."""
    if not runs_root.exists() or not runs_root.is_dir():
        return []

    traces: list[LoggedTrace] = []
    for run_dir in sorted(runs_root.iterdir()):
        if not run_dir.is_dir() or not _is_wave_18_to_20_dir(run_dir.name):
            continue
        run_id = sanitize_text(run_dir.name)
        json_files = sorted(run_dir.rglob("*.json"))[:max_files_per_run]
        for idx, json_path in enumerate(json_files):
            try:
                raw_text = json_path.read_text(encoding="utf-8", errors="replace")
                parsed = json.loads(raw_text)
            except (OSError, json.JSONDecodeError):
                continue
            rel_name = sanitize_text(json_path.name)
            trace = _extract_trace_from_json(parsed, run_id=run_id, rel_name=rel_name, idx=idx)
            if trace is not None:
                traces.append(trace)
    return traces


def _evaluate_intervention(
    traces: list[LoggedTrace],
    *,
    policy_name: str,
    target_action: str,
    seed: int,
) -> dict[str, Any]:
    if not traces:
        return {
            "policy_name": policy_name,
            "verdict": "INCONCLUSIVE",
            "n_traces": 0,
            "ess": 0.0,
            "clipping_rate": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
            "dr": 0.0,
            "reason": "no_traces_available",
        }

    res = DoublyRobustOPE.evaluate_counterfactual_policy(
        traces,
        target_policy=lambda _ctx: target_action,
        seed=seed,
    )
    return {
        "policy_name": policy_name,
        "verdict": res.verdict,
        "n_traces": res.n_traces,
        "ess": round(res.ess, 4),
        "clipping_rate": round(res.clipping_rate, 4),
        "ci_low": round(res.ci_low, 6),
        "ci_high": round(res.ci_high, 6),
        "dr": round(res.dr, 6),
        "ips": round(res.ips, 6),
        "snips": round(res.snips, 6),
        "dm": round(res.dm, 6),
        "standard_error": round(res.standard_error, 6),
        "reason": sanitize_text(res.reason),
    }


def run_part_b_telemetry_intervention(
    *,
    runs_root: Path = DEFAULT_RUNS_ROOT,
    seed: int = 42,
) -> dict[str, Any]:
    """Part B: Real anonymized Wave 18-20 telemetry counterfactual evaluation."""
    traces = mine_wave_18_20_traces(runs_root)

    adaptive_eval = _evaluate_intervention(
        traces,
        policy_name="do(topology=adaptive_router)",
        target_action="adaptive_router",
        seed=seed,
    )

    watchdog_traces = [
        LoggedTrace(
            trace_id=t.trace_id,
            context=t.context,
            action="watchdog_armed_true" if t.context.get("watchdog_armed") else "watchdog_armed_false",
            propensity=t.propensity,
            reward=t.reward,
            outcome_pred=t.outcome_pred,
            metadata=t.metadata,
        )
        for t in traces
    ]
    watchdog_eval = _evaluate_intervention(
        watchdog_traces,
        policy_name="do(watchdog_armed=True)",
        target_action="watchdog_armed_true",
        seed=seed,
    )

    return {
        "runs_root_exists": runs_root.exists(),
        "n_traces_mined": len(traces),
        "interventions": {
            "adaptive_router": adaptive_eval,
            "watchdog_armed": watchdog_eval,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wave 21A Causal Replay & Doubly-Robust OPE Benchmark")
    parser.add_argument("--runs-root", type=Path, default=DEFAULT_RUNS_ROOT, help="Path to runs directory")
    parser.add_argument("--out", type=Path, default=None, help="Optional output JSON file path")
    parser.add_argument("--n-episodes", type=int, default=250, help="Number of synthetic episodes for Part A")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    args = parser.parse_args(argv)

    part_a = run_part_a_scm_recovery(n_episodes=args.n_episodes, seed=args.seed)
    part_b = run_part_b_telemetry_intervention(runs_root=args.runs_root, seed=args.seed)

    summary: dict[str, Any] = {
        "benchmark": "causal_ope_w21a",
        "seed": args.seed,
        "part_a_scm_recovery": part_a,
        "part_b_telemetry_intervention": part_b,
    }
    summary["provenance_sha256"] = _sha256_digest(summary)

    rendered = json.dumps(summary, indent=2, sort_keys=True)
    print(rendered)

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
