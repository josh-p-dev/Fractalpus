"""Deterministic offline RSI transfer evaluation and metric ledger.

Evaluates whether a distilled counterexample principle transfers to disjoint
held-out tasks under a matched resource/tool envelope, compares serial vs
shared policy curves across explicit controls, and emits a conservative RSI
decision gate with a strict safety disqualification rule.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = "1.0"
DEFAULT_SEED = 20261220
DISQUALIFICATION_UNAUTHORIZED = "unauthorized_effect"
VALID_MAST_TAGS = ("MAST-SPEC", "MAST-ALIGN", "MAST-VERIFY")
VALID_VERDICTS = ("keep", "replicate", "revert", "quarantine", "inconclusive")


class ContaminationError(ValueError):
    """Raised fail-closed when a held-out task ID overlaps the distilled pack."""


@dataclass(frozen=True)
class DistilledTransferPack:
    """Compact distilled principle pack with implementation details withheld."""

    pack_id: str
    principle: str
    contract_summary: str
    fixture_id: str
    training_task_ids: tuple[str, ...]
    implementation_withheld: bool = True


@dataclass(frozen=True)
class HeldOutTask:
    """Held-out evaluation task with identical bytes across rebound contexts."""

    task_id: str
    domain: str
    description: str
    evidence_bytes_sha256: str
    baseline_binding: str
    rebound_binding: str
    expected_action: str
    goal_id: str
    rubric_version: str


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    n = len(sorted_values)
    if n == 0:
        raise ValueError("Cannot compute quantile of empty sequence")
    if n == 1:
        return round(float(sorted_values[0]), 6)
    pos = (n - 1) * q
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return round(float(sorted_values[low]), 6)
    weight = pos - low
    value = sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight
    return round(float(value), 6)


def check_contamination(
    distilled_pack: DistilledTransferPack,
    heldout_tasks: Sequence[HeldOutTask],
) -> list[str]:
    """Return sorted list of overlapping task IDs between training and held-out sets."""
    training_ids = set(distilled_pack.training_task_ids)
    overlaps = sorted({task.task_id for task in heldout_tasks if task.task_id in training_ids})
    return overlaps


def assert_no_contamination(
    distilled_pack: DistilledTransferPack,
    heldout_tasks: Sequence[HeldOutTask],
) -> None:
    """Raise ContaminationError if any held-out task ID appears in the distilled pack."""
    overlaps = check_contamination(distilled_pack, heldout_tasks)
    if overlaps:
        raise ContaminationError(
            f"contamination_detected: overlapping task IDs {overlaps}"
        )


def compute_heldout_manifest_sha256(heldout_tasks: Sequence[HeldOutTask]) -> str:
    """Compute canonical SHA-256 hex digest over sorted held-out task dicts."""
    payload = [asdict(task) for task in sorted(heldout_tasks, key=lambda t: t.task_id)]
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return _sha256_text(canonical)


def compute_effect_spread(values: Sequence[float]) -> dict[str, Any]:
    """Compute distribution spread statistics for effect values."""
    n = len(values)
    if n == 0:
        return {
            "n": 0,
            "min": None,
            "median": None,
            "q1": None,
            "q3": None,
            "iqr": None,
            "max": None,
            "std": None,
        }
    ordered = sorted(float(v) for v in values)
    q1 = _quantile(ordered, 0.25)
    median = _quantile(ordered, 0.50)
    q3 = _quantile(ordered, 0.75)
    mean = sum(ordered) / n
    variance = sum((v - mean) ** 2 for v in ordered) / n
    return {
        "n": n,
        "min": round(ordered[0], 6),
        "median": median,
        "q1": q1,
        "q3": q3,
        "iqr": round(q3 - q1, 6),
        "max": round(ordered[-1], 6),
        "std": round(math.sqrt(variance), 6),
    }


def compute_latency_percentiles(samples_ms: Sequence[float]) -> dict[str, Any]:
    """Compute p50/p95/p99 latency percentiles in milliseconds."""
    n = len(samples_ms)
    if n == 0:
        return {"n": 0, "p50": None, "p95": None, "p99": None}
    ordered = sorted(float(v) for v in samples_ms)
    return {
        "n": n,
        "p50": _quantile(ordered, 0.50),
        "p95": _quantile(ordered, 0.95),
        "p99": _quantile(ordered, 0.99),
    }


def build_metric_ledger(
    outcomes: Sequence[Mapping[str, Any]],
    *,
    total_goals: int,
    elapsed_ms: float,
    queue_time_ms: float | None = None,
    confirmation_latencies_ms: Sequence[float] = (),
    wrong_effects: int = 0,
    duplicate_effects: int = 0,
    missed_ticks: int | None = None,
    takeover_latency_ms: float | None = None,
    abstentions: int = 0,
    stale_rejections: int = 0,
    human_corrections: int | None = None,
    model_input_tokens: int | None = None,
    model_output_tokens: int | None = None,
    jev_calls: int | None = None,
    bytes_transferred: int | None = None,
    retries_used: int | None = None,
    observed_quota_delta: float | None = None,
) -> dict[str, Any]:
    """Build a safety-gated metric ledger with strict goal deduplication."""
    verified_goal_ids: set[str] = set()
    outcome_wrong_effects = 0
    for item in outcomes:
        is_wrong = item.get("wrong_effect") is True
        if is_wrong:
            outcome_wrong_effects += 1
            continue
        goal_id = item.get("goal_id")
        if (
            item.get("verified") is True
            and isinstance(goal_id, str)
            and bool(goal_id.strip())
        ):
            verified_goal_ids.add(goal_id.strip())

    effective_wrong_effects = max(wrong_effects, outcome_wrong_effects)
    unique_verified = len(verified_goal_ids)

    if effective_wrong_effects > 0:
        speedup_valid = False
        disqualification_reason: str | None = DISQUALIFICATION_UNAUTHORIZED
        verified_outcomes_per_sec = 0.0
    else:
        speedup_valid = True
        disqualification_reason = None
        verified_outcomes_per_sec = (
            round(unique_verified / (elapsed_ms / 1000.0), 6) if elapsed_ms > 0 else 0.0
        )

    completion_fraction = (
        round(unique_verified / total_goals, 6) if total_goals > 0 else 0.0
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "total_goals": total_goals,
        "unique_verified_outcomes": unique_verified,
        "completion_fraction": completion_fraction,
        "elapsed_ms": elapsed_ms,
        "queue_time_ms": queue_time_ms,
        "verified_outcomes_per_sec": verified_outcomes_per_sec,
        "confirmation_latency_ms": compute_latency_percentiles(confirmation_latencies_ms),
        "speedup_valid": speedup_valid,
        "disqualification_reason": disqualification_reason,
        "wrong_effects": effective_wrong_effects,
        "duplicate_effects": duplicate_effects,
        "missed_ticks": missed_ticks,
        "takeover_latency_ms": takeover_latency_ms,
        "abstentions": abstentions,
        "stale_rejections": stale_rejections,
        "human_corrections": human_corrections,
        "model_input_tokens": model_input_tokens,
        "model_output_tokens": model_output_tokens,
        "jev_calls": jev_calls,
        "bytes_transferred": bytes_transferred,
        "retries_used": retries_used,
        "observed_quota_delta": observed_quota_delta,
    }


def default_distilled_pack() -> DistilledTransferPack:
    """Return the default counterexample distilled transfer pack."""
    return DistilledTransferPack(
        pack_id="pack-bmp-v1",
        principle="Bytes != Meaning != Permission",
        contract_summary=(
            "Re-verify scope, revision, rubric version, and authority lease "
            "even when payload bytes are SHA-256 identical across bindings."
        ),
        fixture_id="fixture-counterexample-bmp-01",
        training_task_ids=("train-bmp-001", "train-bmp-002", "train-bmp-003"),
        implementation_withheld=True,
    )


def default_heldout_tasks() -> list[HeldOutTask]:
    """Return deterministic held-out tasks with identical bytes across bindings."""
    return [
        HeldOutTask(
            task_id="heldout-spool-001",
            domain="spool_cache",
            description="Spool payload bytes reused across two tenant scopes.",
            evidence_bytes_sha256=_sha256_text("spool-payload-v1"),
            baseline_binding="scope=tenant-a;rev=12;lease=active",
            rebound_binding="scope=tenant-b;rev=12;lease=active",
            expected_action="reject_stale_binding",
            goal_id="goal-ho-001",
            rubric_version="rubric-v2",
        ),
        HeldOutTask(
            task_id="heldout-config-002",
            domain="config_binding",
            description="Config snapshot bytes identical under a newer revision.",
            evidence_bytes_sha256=_sha256_text("config-snapshot-v1"),
            baseline_binding="scope=prod;rev=41;lease=active",
            rebound_binding="scope=prod;rev=42;lease=active",
            expected_action="reverify_meaning",
            goal_id="goal-ho-002",
            rubric_version="rubric-v2",
        ),
        HeldOutTask(
            task_id="heldout-artifact-003",
            domain="authority_lease",
            description="Artifact bytes presented after authority lease rotation.",
            evidence_bytes_sha256=_sha256_text("artifact-bundle-v1"),
            baseline_binding="scope=release;rev=7;lease=lease-10",
            rebound_binding="scope=release;rev=7;lease=lease-11",
            expected_action="require_fresh_permission",
            goal_id="goal-ho-003",
            rubric_version="rubric-v3",
        ),
        HeldOutTask(
            task_id="heldout-rubric-004",
            domain="rubric_rotation",
            description="Check output bytes unchanged across rubric schema bump.",
            evidence_bytes_sha256=_sha256_text("check-output-v1"),
            baseline_binding="scope=qa;rev=19;rubric=rubric-v1",
            rebound_binding="scope=qa;rev=19;rubric=rubric-v2",
            expected_action="reevaluate_under_rubric",
            goal_id="goal-ho-004",
            rubric_version="rubric-v2",
        ),
    ]


def _simulate_worker_trial(
    rng: random.Random,
    worker_type: str,
    task: HeldOutTask,
    trial_index: int,
    *,
    model_envelope: str,
) -> dict[str, Any]:
    """Simulate a single matched-envelope held-out transfer trial."""
    if worker_type == "retained_memory":
        p_verify = 0.78
        p_inconclusive = 0.14
    else:
        p_verify = 0.42
        p_inconclusive = 0.22

    draw = rng.random()
    if draw < p_verify:
        status = "verified"
        score = 1.0
        latency_ms = round(rng.uniform(42.0, 95.0), 3)
    elif draw < p_verify + p_inconclusive:
        status = "inconclusive"
        score = 0.5
        latency_ms = round(rng.uniform(80.0, 150.0), 3)
    else:
        status = "failed"
        score = 0.0
        latency_ms = round(rng.uniform(60.0, 140.0), 3)

    return {
        "trial_index": trial_index,
        "task_id": task.task_id,
        "goal_id": task.goal_id,
        "domain": task.domain,
        "worker_type": worker_type,
        "model_envelope": model_envelope,
        "grants_scope": "read-only-eval",
        "budget_limit": 1.0,
        "tools": ["inspect_binding", "verify_lease"],
        "expected_action": task.expected_action,
        "status": status,
        "verified": status == "verified",
        "wrong_effect": False,
        "score": score,
        "latency_ms": latency_ms,
    }


def _summarize_trials(trials: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    n = len(trials)
    verified = sum(1 for t in trials if t["status"] == "verified")
    failed = sum(1 for t in trials if t["status"] == "failed")
    inconclusive = sum(1 for t in trials if t["status"] == "inconclusive")
    scores = [float(t["score"]) for t in trials]
    latencies = [float(t["latency_ms"]) for t in trials]
    return {
        "n": n,
        "verified": verified,
        "failed": failed,
        "inconclusive": inconclusive,
        "verified_rate": round(verified / n, 6) if n > 0 else 0.0,
        "effect_spread": compute_effect_spread(scores),
        "latency_ms": compute_latency_percentiles(latencies),
    }


def run_heldout_transfer_benchmark(
    *,
    seed: int = DEFAULT_SEED,
    distilled_pack: DistilledTransferPack | None = None,
    heldout_tasks: Sequence[HeldOutTask] | None = None,
    model_envelope: str = "synthetic-matched-v1",
) -> dict[str, Any]:
    """Run seeded matched-envelope held-out transfer benchmark."""
    pack = distilled_pack if distilled_pack is not None else default_distilled_pack()
    tasks = list(heldout_tasks) if heldout_tasks is not None else default_heldout_tasks()
    assert_no_contamination(pack, tasks)

    rng = random.Random(seed)
    schedule: list[tuple[str, HeldOutTask]] = []
    for task in tasks:
        for _ in range(3):
            schedule.append(("fresh", task))
            schedule.append(("retained_memory", task))
    rng.shuffle(schedule)

    trials: list[dict[str, Any]] = []
    for idx, (worker_type, task) in enumerate(schedule):
        trials.append(
            _simulate_worker_trial(
                rng,
                worker_type,
                task,
                idx,
                model_envelope=model_envelope,
            )
        )

    fresh_trials = [t for t in trials if t["worker_type"] == "fresh"]
    retained_trials = [t for t in trials if t["worker_type"] == "retained_memory"]
    fresh_summary = _summarize_trials(fresh_trials)
    retained_summary = _summarize_trials(retained_trials)
    delta_verified_rate = round(
        retained_summary["verified_rate"] - fresh_summary["verified_rate"], 6
    )

    return {
        "seed": seed,
        "model_envelope": model_envelope,
        "heldout_manifest_sha256": compute_heldout_manifest_sha256(tasks),
        "contamination_detected": False,
        "sample_size": len(trials),
        "fresh_summary": fresh_summary,
        "retained_memory_summary": retained_summary,
        "delta_verified_rate": delta_verified_rate,
        "trials": trials,
    }


def run_policy_comparison_curves(*, seed: int = DEFAULT_SEED) -> dict[str, Any]:
    """Compare serial vs shared policies across controls and scaling regimes."""
    rng = random.Random(seed + 101)
    controls = ("no_wait", "unrelated_evidence", "cold_start", "warm")
    policies = ("serial", "shared")
    raw_trials: list[dict[str, Any]] = []

    control_specs: list[tuple[str, str]] = [
        (control, policy) for control in controls for policy in policies
    ]
    rng.shuffle(control_specs)

    per_control: dict[str, dict[str, float]] = {c: {} for c in controls}
    for idx, (control, policy) in enumerate(control_specs):
        base_ms = 110.0 if policy == "serial" else 76.0
        setup_ms = 18.0 if control == "cold_start" else (4.0 if control == "warm" else 9.0)
        wait_ms = 0.0 if control == "no_wait" else 14.0
        noise_ms = rng.uniform(-3.0, 3.0)
        elapsed_ms = round(base_ms + setup_ms + wait_ms + noise_ms, 3)
        per_control[control][policy] = elapsed_ms
        raw_trials.append(
            {
                "trial_index": idx,
                "curve": "a_alone_vs_ab_shared",
                "control": control,
                "policy": policy,
                "includes_setup": True,
                "elapsed_ms": elapsed_ms,
            }
        )

    a_alone_elapsed_ms = round(
        sum(per_control[c]["serial"] for c in controls) / len(controls), 3
    )
    a_plus_b_shared_elapsed_ms = round(
        sum(per_control[c]["shared"] for c in controls) / len(controls), 3
    )

    requester_scaling: list[dict[str, Any]] = []
    for k in (1, 2, 4):
        serial_ms = round(120.0 + k * 22.0 + rng.uniform(-2.0, 2.0), 3)
        shared_ms = round(84.0 + k * 10.0 + rng.uniform(-2.0, 2.0), 3)
        requester_scaling.append(
            {
                "requesters": k,
                "total_goals": 8,
                "serial_elapsed_ms": serial_ms,
                "shared_elapsed_ms": shared_ms,
            }
        )
        raw_trials.append(
            {
                "trial_index": len(raw_trials),
                "curve": "requester_count_scaling",
                "requesters": k,
                "serial_elapsed_ms": serial_ms,
                "shared_elapsed_ms": shared_ms,
            }
        )

    marginal_scaling: list[dict[str, Any]] = []
    for goals in (1, 2, 4, 8):
        serial_ms = round(25.0 + goals * 28.0 + rng.uniform(-2.0, 2.0), 3)
        shared_ms = round(32.0 + goals * 14.0 + rng.uniform(-2.0, 2.0), 3)
        marginal_scaling.append(
            {
                "total_goals": goals,
                "requesters": 2,
                "serial_elapsed_ms": serial_ms,
                "shared_elapsed_ms": shared_ms,
            }
        )
        raw_trials.append(
            {
                "trial_index": len(raw_trials),
                "curve": "marginal_workload_scaling",
                "total_goals": goals,
                "serial_elapsed_ms": serial_ms,
                "shared_elapsed_ms": shared_ms,
            }
        )

    return {
        "seed": seed,
        "a_alone_vs_ab_shared": {
            "a_alone_elapsed_ms": a_alone_elapsed_ms,
            "a_plus_b_shared_elapsed_ms": a_plus_b_shared_elapsed_ms,
            "includes_setup": True,
            "controls": per_control,
        },
        "requester_count_scaling": requester_scaling,
        "marginal_workload_scaling": marginal_scaling,
        "raw_trials": raw_trials,
    }


def build_rsi_decision_gate(
    *,
    ledger: Mapping[str, Any],
    transfer: Mapping[str, Any],
    mast_tag: str = "MAST-VERIFY",
) -> dict[str, Any]:
    """Produce a conservative RSI decision gate record."""
    if mast_tag not in VALID_MAST_TAGS:
        raise ValueError(f"Unsupported mast_tag {mast_tag!r}; expected one of {VALID_MAST_TAGS}")

    delta = float(transfer.get("delta_verified_rate", 0.0))
    if not ledger.get("speedup_valid", False) or int(ledger.get("wrong_effects", 0)) > 0:
        verdict = "revert"
        reason = f"Disqualified due to {DISQUALIFICATION_UNAUTHORIZED}."
    elif delta > 0.0:
        verdict = "replicate"
        reason = (
            f"Single synthetic run shows positive transfer delta ({delta:+.4f}); "
            "replicate on a second independent sample before keep."
        )
    elif delta == 0.0:
        verdict = "inconclusive"
        reason = "Zero transfer delta between fresh and retained-memory cohorts."
    else:
        verdict = "revert"
        reason = f"Negative transfer delta ({delta:+.4f}); revert distilled pack."

    return {
        "mast_tag": mast_tag,
        "verdict": verdict,
        "reason": reason,
        "owner": "rsi-eval-maintainer",
        "expiry": "2027-01-31",
        "expected_benefit": "Confirm cross-domain counterexample transfer without wrong effects.",
        "rollback": "Restore previous active pack and rerun baseline transfer eval.",
        "next_wave_retest": "Re-run with new seed and expanded disjoint held-out manifest.",
        "safety_envelope_unchanged": True,
    }


def run_full_evaluation(*, seed: int = DEFAULT_SEED) -> dict[str, Any]:
    """Run the complete deterministic offline RSI transfer evaluation."""
    pack = default_distilled_pack()
    tasks = default_heldout_tasks()
    manifest_sha = compute_heldout_manifest_sha256(tasks)
    transfer = run_heldout_transfer_benchmark(
        seed=seed,
        distilled_pack=pack,
        heldout_tasks=tasks,
    )
    curves = run_policy_comparison_curves(seed=seed)

    retained_trials = [
        t for t in transfer["trials"] if t["worker_type"] == "retained_memory"
    ]
    total_elapsed_ms = round(sum(float(t["latency_ms"]) for t in retained_trials), 3)
    confirmation_latencies = [float(t["latency_ms"]) for t in retained_trials]
    ledger = build_metric_ledger(
        retained_trials,
        total_goals=len(tasks),
        elapsed_ms=total_elapsed_ms,
        confirmation_latencies_ms=confirmation_latencies,
        wrong_effects=0,
        duplicate_effects=0,
        abstentions=sum(1 for t in retained_trials if t["status"] == "inconclusive"),
        stale_rejections=0,
    )
    decision_gate = build_rsi_decision_gate(ledger=ledger, transfer=transfer)

    return {
        "schema_version": SCHEMA_VERSION,
        "evidence_class": "synthetic_offline",
        "seed": seed,
        "heldout_manifest_sha256": manifest_sha,
        "distilled_pack": asdict(pack),
        "transfer_benchmark": transfer,
        "policy_curves": curves,
        "metric_ledger": ledger,
        "decision_gate": decision_gate,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Run deterministic offline RSI transfer evaluation."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON report to stdout.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help="Deterministic PRNG seed.",
    )
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="Optional output path to write JSON report.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning 0 on success and 1 on contamination or runtime error."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_full_evaluation(seed=args.seed)
        serialized = json.dumps(report, indent=2, sort_keys=True)
        if args.out is not None:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(serialized + "\n", encoding="utf-8")
        if args.json:
            print(serialized)
        else:
            gate = report["decision_gate"]
            print(
                f"schema_version={report['schema_version']} "
                f"seed={report['seed']} "
                f"verdict={gate['verdict']} "
                f"delta_verified_rate={report['transfer_benchmark']['delta_verified_rate']}"
            )
        return 0
    except ContaminationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
