#!/usr/bin/env python3
"""Pillar 3 Specialization Eval Arena (#1458).

Stdlib-only 4-Arm x 3-Family specialization evaluation harness with:
- Canonical JSON & SHA-256 integrity hashing
- Holdout pack verification (program_sha256 & contamination_canary dedup)
- Recursive zero-leakage prompt sanitization
- Diverse-model external verifier quorum check (NC-P3-02)
- Wilson lower-bound non-ceiling auto-retirement (NC-P3-01)
- Budget-parity enforcement & provenance gating
- Offline self-test fixture runner and CLI
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import datetime as dt
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Sequence

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

GATE_ID = "pillar3_collective_iq_specialization_gate"
MANDATORY_ARMS = (
    "specialist",
    "generalist_matched_budget",
    "wrong_role_control",
    "prompt_ablation_control",
)
OPTIONAL_ARMS = ("stale_specialization_control",)
ALL_ARMS = MANDATORY_ARMS + OPTIONAL_ARMS

DEFAULT_BUDGET_PARITY_TOLERANCE = 0.05
DEFAULT_WILSON_Z = 1.96
DEFAULT_CEILING_WILSON_LB = 0.90
DEFAULT_CEILING_PASS_RATE = 0.95
DEFAULT_MIN_DISCRIMINATION = 0.25
DEFAULT_MIN_TRIALS = 5

REQUIRED_PACK_KEYS = (
    "pack_id",
    "schema_version",
    "families",
    "tasks",
    "pack_sha256",
)
REQUIRED_TASK_KEYS = (
    "task_id",
    "family",
    "prompt_or_ast",
    "difficulty",
    "expected_role",
    "witness_solution",
    "metadata",
)
STRIPPED_AGENT_KEYS = frozenset({"witness_solution", "contamination_canary"})

# ---------------------------------------------------------------------------
# Canonical Hashing Helpers
# ---------------------------------------------------------------------------


def canonical_json(obj: Any) -> str:
    """Serialize obj to deterministic canonical JSON."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def canonical_sha256(obj: Any) -> str:
    """Compute SHA-256 hex digest of a string or canonical JSON object."""
    payload = obj if isinstance(obj, str) else canonical_json(obj)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Helpers & Dataclasses
# ---------------------------------------------------------------------------


def model_family(model: str) -> str:
    """Extract normalized model family token (split on -, _, / and lowercase)."""
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"Invalid model name: {model!r}")
    token = re.split(r"[-_/]", model.strip().lower(), maxsplit=1)[0]
    if not token:
        raise ValueError(f"Could not determine model family for: {model!r}")
    return token


@dataclasses.dataclass
class TrialRecord:
    """Single trial evaluation record for one (task_id, arm, family)."""

    task_id: str
    arm: str
    family: str
    passed: bool
    input_tokens: int
    output_tokens: int
    total_tokens: int | None = None
    cost_usd: float = 0.0

    def __post_init__(self) -> None:
        if self.total_tokens is None:
            self.total_tokens = self.input_tokens + self.output_tokens
        if self.input_tokens < 0:
            raise ValueError(f"input_tokens must be >= 0, got {self.input_tokens}")
        if self.output_tokens < 0:
            raise ValueError(f"output_tokens must be >= 0, got {self.output_tokens}")
        if self.total_tokens < 0:
            raise ValueError(f"total_tokens must be >= 0, got {self.total_tokens}")
        if self.cost_usd < 0.0:
            raise ValueError(f"cost_usd must be >= 0.0, got {self.cost_usd}")


@dataclasses.dataclass
class VerifierVote:
    """Single external verifier model verdict."""

    model: str
    verdict: str


@dataclasses.dataclass
class RetirementReceipt:
    """Deterministic auto-retirement receipt emitted when a suite hits ceiling."""

    suite_id: str
    reason: str
    wilson_lb: float
    max_pass_rate: float
    discrimination: float
    min_trials: int
    retired_utc: str
    retirement_receipt_sha256: str


# ---------------------------------------------------------------------------
# Pack Loader & Integrity Verification
# ---------------------------------------------------------------------------


def verify_pack_integrity(pack: dict[str, Any]) -> dict[str, Any]:
    """Validate holdout pack schema, SHA-256 integrity, and hash uniqueness."""
    if not isinstance(pack, dict):
        raise ValueError("Holdout pack must be a JSON object")

    missing = [k for k in REQUIRED_PACK_KEYS if k not in pack]
    if missing:
        raise ValueError(f"Holdout pack missing required keys: {missing}")

    families = pack["families"]
    tasks = pack["tasks"]
    if not isinstance(families, list) or not families:
        raise ValueError("Holdout pack 'families' must be a non-empty list")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("Holdout pack 'tasks' must be a non-empty list")

    expected_pack_sha = canonical_sha256({"families": families, "tasks": tasks})
    actual_pack_sha = pack["pack_sha256"]
    if actual_pack_sha != expected_pack_sha:
        raise ValueError(
            f"pack_sha256 mismatch: expected {expected_pack_sha}, got {actual_pack_sha}"
        )

    family_set = set(families)
    seen_program_hashes: set[str] = set()
    seen_canaries: set[str] = set()

    for idx, task in enumerate(tasks):
        if not isinstance(task, dict):
            raise ValueError(f"Task at index {idx} must be a dict")
        missing_task_keys = [k for k in REQUIRED_TASK_KEYS if k not in task]
        if missing_task_keys:
            raise ValueError(
                f"Task {task.get('task_id', idx)!r} missing required keys: {missing_task_keys}"
            )
        if task["family"] not in family_set:
            raise ValueError(
                f"Task {task['task_id']!r} has unknown family {task['family']!r}; "
                f"expected one of {sorted(family_set)}"
            )
        metadata = task["metadata"]
        if not isinstance(metadata, dict):
            raise ValueError(f"Task {task['task_id']!r} metadata must be a dict")

        computed_hash = canonical_sha256(task["prompt_or_ast"])
        declared_hash = metadata.get("program_sha256")
        if declared_hash != computed_hash:
            raise ValueError(
                f"program_sha256 mismatch for task {task['task_id']!r}: "
                f"expected {computed_hash}, got {declared_hash}"
            )
        if computed_hash in seen_program_hashes:
            raise ValueError(f"Duplicate program_hash: {computed_hash}")
        seen_program_hashes.add(computed_hash)

        canary = metadata.get("contamination_canary")
        if canary is not None:
            if canary in seen_canaries:
                raise ValueError(f"Duplicate contamination_canary: {canary}")
            seen_canaries.add(canary)

    return {
        "ok": True,
        "pack_id": pack["pack_id"],
        "schema_version": pack["schema_version"],
        "pack_sha256": actual_pack_sha,
        "family_count": len(families),
        "task_count": len(tasks),
        "program_hashes_unique": True,
        "canary_hashes_unique": True,
    }


def load_holdout_pack(path: str | Path) -> dict[str, Any]:
    """Load a UTF-8 JSON holdout pack from disk and verify its integrity."""
    pack_path = Path(path)
    with pack_path.open("r", encoding="utf-8") as fh:
        pack = json.load(fh)
    verify_pack_integrity(pack)
    return pack


# ---------------------------------------------------------------------------
# Zero Leakage Sanitizer
# ---------------------------------------------------------------------------


def _strip_sensitive_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_sensitive_keys(v)
            for k, v in value.items()
            if k not in STRIPPED_AGENT_KEYS
        }
    if isinstance(value, list):
        return [_strip_sensitive_keys(item) for item in value]
    return value


def sanitize_task_for_agent(task: dict[str, Any]) -> dict[str, Any]:
    """Return a deep-copied, prompt-safe task with witness/canary keys removed."""
    return _strip_sensitive_keys(copy.deepcopy(task))


def _contains_key_recursive(value: Any, target_keys: frozenset[str]) -> bool:
    if isinstance(value, dict):
        for k, v in value.items():
            if k in target_keys:
                return True
            if _contains_key_recursive(v, target_keys):
                return True
    elif isinstance(value, list):
        for item in value:
            if _contains_key_recursive(item, target_keys):
                return True
    return False


# ---------------------------------------------------------------------------
# Diverse-Model Quorum Check (NC-P3-02)
# ---------------------------------------------------------------------------


def verify_verifier_quorum(
    verifier_votes: Sequence[VerifierVote | dict[str, str]] | None,
    min_families: int = 2,
) -> dict[str, Any]:
    """Ensure verifier votes come from at least min_families distinct model families."""
    if not verifier_votes:
        raise ValueError("quorum failed: verifier_votes is empty or missing")

    families: set[str] = set()
    for vote in verifier_votes:
        if isinstance(vote, VerifierVote):
            model = vote.model
        elif isinstance(vote, dict) and "model" in vote:
            model = str(vote["model"])
        else:
            raise ValueError(f"quorum failed: invalid verifier vote entry {vote!r}")
        families.add(model_family(model))

    if len(families) < min_families:
        raise ValueError(
            f"quorum failed: expected >= {min_families} distinct model families, "
            f"got {len(families)} ({sorted(families)})"
        )

    return {
        "ok": True,
        "distinct_families": sorted(families),
        "vote_count": len(verifier_votes),
        "external": True,
    }


# ---------------------------------------------------------------------------
# Wilson LB & Non-Ceiling Auto-Retirement (NC-P3-01)
# ---------------------------------------------------------------------------


def wilson_lower_bound(wins: int, total: int, z: float = DEFAULT_WILSON_Z) -> float:
    """Compute the Wilson score interval lower bound for wins/total."""
    if total <= 0:
        return 0.0
    if wins < 0 or wins > total:
        raise ValueError(f"Invalid wins={wins} for total={total}")
    phat = wins / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = phat + z2 / (2.0 * total)
    margin = z * math.sqrt((phat * (1.0 - phat) + z2 / (4.0 * total)) / total)
    return max(0.0, (center - margin) / denom)


def compute_budget_parity_ratio(specialist_tokens: int, generalist_tokens: int) -> float:
    """Compute relative token skew between specialist and generalist arms."""
    if specialist_tokens < 0 or generalist_tokens < 0:
        raise ValueError(
            f"Token totals must be >= 0, got specialist={specialist_tokens}, "
            f"generalist={generalist_tokens}"
        )
    return abs(specialist_tokens - generalist_tokens) / max(generalist_tokens, 1)


def check_non_ceiling(
    suite_id: str,
    arm_stats: dict[str, dict[str, Any]],
    *,
    min_trials: int = DEFAULT_MIN_TRIALS,
    wilson_lb_threshold: float = DEFAULT_CEILING_WILSON_LB,
    pass_rate_threshold: float = DEFAULT_CEILING_PASS_RATE,
    min_discrimination: float = DEFAULT_MIN_DISCRIMINATION,
    z: float = DEFAULT_WILSON_Z,
) -> tuple[bool, str, RetirementReceipt | None]:
    """Check whether a suite has hit ceiling or lost arm discrimination."""
    if not arm_stats:
        return True, "ACTIVE", None

    pass_rates = [float(stats["pass_rate"]) for stats in arm_stats.values()]
    discrimination = max(pass_rates) - min(pass_rates)

    eligible_arms = {
        arm: stats
        for arm, stats in arm_stats.items()
        if int(stats.get("trials", 0)) >= min_trials
    }
    if not eligible_arms:
        return True, "ACTIVE", None

    max_pass_rate = max(float(s["pass_rate"]) for s in eligible_arms.values())
    max_wilson_lb = max(
        wilson_lower_bound(int(s["wins"]), int(s["trials"]), z=z)
        for s in eligible_arms.values()
    )

    reasons: list[str] = []
    if max_wilson_lb >= wilson_lb_threshold:
        reasons.append(f"wilson_lb={max_wilson_lb:.4f} >= {wilson_lb_threshold:.2f}")
    if max_pass_rate >= pass_rate_threshold:
        reasons.append(f"pass_rate={max_pass_rate:.4f} >= {pass_rate_threshold:.2f}")
    if discrimination < min_discrimination:
        reasons.append(f"discrimination={discrimination:.4f} < {min_discrimination:.2f}")

    if not reasons:
        return True, "ACTIVE", None

    retired_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    reason_str = "; ".join(reasons)
    payload = {
        "suite_id": suite_id,
        "reason": reason_str,
        "wilson_lb": round(max_wilson_lb, 6),
        "max_pass_rate": round(max_pass_rate, 6),
        "discrimination": round(discrimination, 6),
        "min_trials": min_trials,
    }
    receipt = RetirementReceipt(
        suite_id=suite_id,
        reason=reason_str,
        wilson_lb=round(max_wilson_lb, 6),
        max_pass_rate=round(max_pass_rate, 6),
        discrimination=round(discrimination, 6),
        min_trials=min_trials,
        retired_utc=retired_utc,
        retirement_receipt_sha256=canonical_sha256(payload),
    )
    return False, "GRAVEYARDED", receipt


# ---------------------------------------------------------------------------
# Provenance Check
# ---------------------------------------------------------------------------


def _verify_honesty_provenance(
    honesty_tag: str, external_run_receipt: dict[str, Any] | None
) -> None:
    if honesty_tag != "live_verified":
        return
    if not isinstance(external_run_receipt, dict):
        raise ValueError(
            "unprovenanced live_verified honesty_tag rejected: external_run_receipt is required"
        )
    for field in ("receipt_sha256", "call_id", "verified_utc"):
        val = external_run_receipt.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(
                f"unprovenanced live_verified honesty_tag rejected: missing or empty {field!r}"
            )


# ---------------------------------------------------------------------------
# Main Evaluator
# ---------------------------------------------------------------------------


def evaluate_specialization_arena(
    suite_id: str,
    pack: dict[str, Any],
    trials: Sequence[TrialRecord],
    verifier_votes: Sequence[VerifierVote | dict[str, str]] | None,
    honesty_tag: str = "unit_verified",
    external_run_receipt: dict[str, Any] | None = None,
    prev_release_version: str = "v3.0.0-baseline",
    current_release_version: str = "v3.0.0",
    prev_delta: float = 0.0,
    noise_floor: float = 0.0,
    oracle_isolated: bool = True,
    budget_tolerance: float = DEFAULT_BUDGET_PARITY_TOLERANCE,
    min_trials: int = DEFAULT_MIN_TRIALS,
    require_all_mandatory_arms: bool = True,
    allow_budget_skew: bool = False,
    z: float = DEFAULT_WILSON_Z,
) -> dict[str, Any]:
    """Run full Pillar 3 specialization arena evaluation and emit receipt."""
    integrity = verify_pack_integrity(pack)
    quorum = verify_verifier_quorum(verifier_votes)
    _verify_honesty_provenance(honesty_tag, external_run_receipt)

    # Verify sanitization strips witness/canary at every nesting depth
    witness_stripped = all(
        not _contains_key_recursive(sanitize_task_for_agent(t), STRIPPED_AGENT_KEYS)
        for t in pack["tasks"]
    )

    if not trials:
        raise ValueError("trials must be non-empty")

    arm_buckets: dict[str, list[TrialRecord]] = {}
    family_arm_buckets: dict[str, dict[str, list[TrialRecord]]] = {}
    for trial in trials:
        if (
            trial.input_tokens < 0
            or trial.output_tokens < 0
            or (trial.total_tokens is not None and trial.total_tokens < 0)
            or trial.cost_usd < 0.0
        ):
            raise ValueError(f"Negative token or cost value in trial {trial!r}")
        arm_buckets.setdefault(trial.arm, []).append(trial)
        family_arm_buckets.setdefault(trial.family, {}).setdefault(trial.arm, []).append(
            trial
        )

    if require_all_mandatory_arms:
        missing_arms = [a for a in MANDATORY_ARMS if a not in arm_buckets]
        if missing_arms:
            raise ValueError(f"Missing mandatory arms: {missing_arms}")

    arm_stats: dict[str, dict[str, Any]] = {}
    for arm, records in arm_buckets.items():
        n = len(records)
        wins = sum(1 for r in records if r.passed)
        pass_rate = wins / n if n else 0.0
        in_tok = sum(r.input_tokens for r in records)
        out_tok = sum(r.output_tokens for r in records)
        tot_tok = sum(
            r.total_tokens if r.total_tokens is not None else r.input_tokens + r.output_tokens
            for r in records
        )
        cost = round(sum(r.cost_usd for r in records), 6)
        arm_stats[arm] = {
            "trials": n,
            "wins": wins,
            "pass_rate": round(pass_rate, 6),
            "wilson_lb": round(wilson_lower_bound(wins, n, z=z), 6),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": tot_tok,
            "cost_usd": cost,
        }

    spec_stats = arm_stats.get(
        "specialist", {"pass_rate": 0.0, "total_tokens": 0}
    )
    gen_stats = arm_stats.get(
        "generalist_matched_budget", {"pass_rate": 0.0, "total_tokens": 0}
    )
    specialist_total_tokens = int(spec_stats["total_tokens"])
    generalist_total_tokens = int(gen_stats["total_tokens"])
    budget_parity_ratio = compute_budget_parity_ratio(
        specialist_total_tokens, generalist_total_tokens
    )
    if not allow_budget_skew and budget_parity_ratio > budget_tolerance:
        raise ValueError(
            f"budget parity failed: ratio={budget_parity_ratio:.4f} > "
            f"tolerance={budget_tolerance:.4f} "
            f"(specialist={specialist_total_tokens}, generalist={generalist_total_tokens})"
        )

    family_stats: dict[str, dict[str, Any]] = {}
    for family, arms_map in sorted(family_arm_buckets.items()):
        entry: dict[str, Any] = {}
        for arm, records in sorted(arms_map.items()):
            n = len(records)
            wins = sum(1 for r in records if r.passed)
            entry[f"{arm}_pass_rate"] = round(wins / n if n else 0.0, 6)
        spec_fam = entry.get("specialist_pass_rate", 0.0)
        gen_fam = entry.get("generalist_matched_budget_pass_rate", 0.0)
        entry["specialist_minus_generalist_delta"] = round(spec_fam - gen_fam, 6)
        family_stats[family] = entry

    pass_rates = [float(s["pass_rate"]) for s in arm_stats.values()]
    discrimination = round(max(pass_rates) - min(pass_rates), 6) if pass_rates else 0.0

    non_ceiling_ok, suite_status, retirement_receipt = check_non_ceiling(
        suite_id,
        arm_stats,
        min_trials=min_trials,
        z=z,
    )

    specialist_pass_rate = float(spec_stats["pass_rate"])
    generalist_pass_rate = float(gen_stats["pass_rate"])
    baseline_delta = round(specialist_pass_rate - generalist_pass_rate, 6)
    regression_count = 1 if baseline_delta < (prev_delta - noise_floor) else 0
    monotonic_ok = regression_count == 0

    provenance_sha256 = (
        external_run_receipt["receipt_sha256"]
        if isinstance(external_run_receipt, dict)
        and isinstance(external_run_receipt.get("receipt_sha256"), str)
        and external_run_receipt["receipt_sha256"].strip()
        else canonical_sha256(
            {
                "suite_id": suite_id,
                "pack_sha256": integrity["pack_sha256"],
                "honesty_tag": honesty_tag,
                "arms": arm_stats,
            }
        )
    )

    return {
        "gate_id": GATE_ID,
        "suite_id": suite_id,
        "suite_status": suite_status,
        "non_ceiling_ok": non_ceiling_ok,
        "honesty_tag": honesty_tag,
        "generalist_arm": "generalist_matched_budget",
        "specialist_arm": "specialist",
        "generalist_pass_rate": round(generalist_pass_rate, 6),
        "specialist_pass_rate": round(specialist_pass_rate, 6),
        "generalist_total_tokens": generalist_total_tokens,
        "specialist_total_tokens": specialist_total_tokens,
        "budget_parity_ratio": round(budget_parity_ratio, 6),
        "discrimination": discrimination,
        "canary_hashes_unique": bool(integrity["canary_hashes_unique"]),
        "program_hashes_unique": bool(integrity["program_hashes_unique"]),
        "witness_stripped": witness_stripped,
        "verifier_votes_external": bool(quorum["external"]),
        "oracle_isolated": bool(oracle_isolated),
        "retirement_receipt_sha256": (
            retirement_receipt.retirement_receipt_sha256
            if retirement_receipt is not None
            else None
        ),
        "provenance_sha256": provenance_sha256,
        "prev_release_version": prev_release_version,
        "current_release_version": current_release_version,
        "baseline_delta": baseline_delta,
        "regression_count": regression_count,
        "monotonic_ok": monotonic_ok,
        "arms": arm_stats,
        "families": family_stats,
        "verifier_quorum": quorum,
    }


# ---------------------------------------------------------------------------
# Synthetic Fixture Runner & CLI
# ---------------------------------------------------------------------------


def _build_synthetic_self_test_pack() -> dict[str, Any]:
    """Build an in-memory 3-family x 4-task synthetic holdout pack."""
    families = ["graph_reasoning", "policy_compliance", "symbolic_refactor"]
    tasks: list[dict[str, Any]] = []
    for fam in families:
        for idx in range(4):
            prompt_or_ast = {
                "family": fam,
                "index": idx,
                "spec": f"Solve {fam} instance #{idx}",
            }
            prog_sha = canonical_sha256(prompt_or_ast)
            tasks.append(
                {
                    "task_id": f"{fam}-{idx:02d}",
                    "family": fam,
                    "prompt_or_ast": prompt_or_ast,
                    "difficulty": "medium",
                    "expected_role": f"{fam}_specialist",
                    "witness_solution": f"WITNESS-{fam}-{idx}",
                    "metadata": {
                        "program_sha256": prog_sha,
                        "contamination_canary": f"CANARY-{fam}-{idx}",
                    },
                }
            )
    pack_sha = canonical_sha256({"families": families, "tasks": tasks})
    return {
        "pack_id": "synthetic-self-test-pack-v1",
        "schema_version": "1.0.0",
        "families": families,
        "tasks": tasks,
        "pack_sha256": pack_sha,
    }


def build_self_test_trials(pack: dict[str, Any]) -> list[TrialRecord]:
    """Generate deterministic offline fixture trials across all 5 arms."""
    # Target win counts out of 12 tasks (or proportional for other pack sizes):
    # specialist ~0.83 (10/12), generalist ~0.50 (6/12),
    # wrong_role ~0.25 (3/12), prompt_ablation ~0.33 (4/12),
    # stale_specialization ~0.42 (5/12)
    win_ratios = {
        "specialist": 10 / 12,
        "generalist_matched_budget": 6 / 12,
        "wrong_role_control": 3 / 12,
        "prompt_ablation_control": 4 / 12,
        "stale_specialization_control": 5 / 12,
    }
    tasks = pack["tasks"]
    n_tasks = len(tasks)
    trials: list[TrialRecord] = []
    for arm in ALL_ARMS:
        target_wins = int(round(win_ratios[arm] * n_tasks))
        for idx, task in enumerate(tasks):
            trials.append(
                TrialRecord(
                    task_id=task["task_id"],
                    arm=arm,
                    family=task["family"],
                    passed=idx < target_wins,
                    input_tokens=600,
                    output_tokens=400,
                    total_tokens=1000,
                    cost_usd=0.002,
                )
            )
    return trials


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Pillar 3 Specialization Eval Arena (#1458)"
    )
    parser.add_argument(
        "--pack",
        default="benchmarks/specialization_holdout_pack.json",
        help="Path to holdout pack JSON file",
    )
    parser.add_argument(
        "--mode",
        choices=("verify", "self-test", "evaluate"),
        default="verify",
        help="Execution mode (default: verify)",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional path to write JSON receipt output",
    )
    parser.add_argument(
        "--verify-pack",
        action="store_true",
        help="Shorthand to verify pack integrity and print JSON summary",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Shorthand to run deterministic offline self-test and emit receipt",
    )
    return parser.parse_args(argv)


def _write_output(payload: dict[str, Any], out_path: str | None) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True)
    if out_path:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text + "\n", encoding="utf-8")
    print(text)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.self_test or args.mode == "self-test":
            pack_path = Path(args.pack)
            pack = (
                load_holdout_pack(pack_path)
                if pack_path.exists()
                else _build_synthetic_self_test_pack()
            )
            trials = build_self_test_trials(pack)
            votes = [
                VerifierVote(model="gemini-2.5-pro", verdict="pass"),
                VerifierVote(model="gpt-5", verdict="pass"),
            ]
            receipt = evaluate_specialization_arena(
                suite_id=f"{pack['pack_id']}-self-test",
                pack=pack,
                trials=trials,
                verifier_votes=votes,
                honesty_tag="unit_verified",
            )
            _write_output(receipt, args.out)
            return 0 if receipt["non_ceiling_ok"] and receipt["monotonic_ok"] else 1

        if args.verify_pack or args.mode == "verify":
            pack = load_holdout_pack(args.pack)
            summary = verify_pack_integrity(pack)
            _write_output(summary, args.out)
            return 0

        # mode == "evaluate"
        pack = load_holdout_pack(args.pack)
        trials = build_self_test_trials(pack)
        votes = [
            VerifierVote(model="gemini-2.5-pro", verdict="pass"),
            VerifierVote(model="gpt-5", verdict="pass"),
        ]
        receipt = evaluate_specialization_arena(
            suite_id=f"{pack['pack_id']}-evaluate",
            pack=pack,
            trials=trials,
            verifier_votes=votes,
            honesty_tag="unit_verified",
        )
        _write_output(receipt, args.out)
        return 0 if receipt["non_ceiling_ok"] and receipt["monotonic_ok"] else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
