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
import importlib.util
import json
import math
import re
import sys
from pathlib import Path
from types import ModuleType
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
    "stale_specialization_control",
)
OPTIONAL_ARMS: tuple[str, ...] = ()
ALL_ARMS = MANDATORY_ARMS + OPTIONAL_ARMS
APPROVING_VERDICTS = frozenset({"pass", "approve"})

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


_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_CALL_ID_RE = re.compile(r"[A-Za-z0-9._:/-]{8,}")
_PLACEHOLDER_CALL_IDS = frozenset(
    {
        "fake",
        "stub",
        "mock",
        "test",
        "todo",
        "none",
        "null",
        "n/a",
        "na",
        "placeholder",
        "example",
        "tbd",
        "dummy",
        "sample",
        "synthetic",
    }
)
_SYNTHETIC_MARKERS = (
    "synthetic",
    "self_test",
    "self-test",
    "offline_contract_only",
    "offline_fixture",
    "offline_synthetic",
    "fixture",
    "stub",
    "mock",
)
_REQUIRED_TRIAL_KEYS = (
    "task_id",
    "arm",
    "family",
    "passed",
    "input_tokens",
    "output_tokens",
)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _canonical_family_fallback(stripped: str) -> str:
    if stripped.startswith("gemini"):
        return "gemini"
    if stripped.startswith("gpt"):
        return "gpt"
    if stripped.startswith("claude") or stripped.startswith("anthropic"):
        return "claude"
    if stripped.startswith("llama"):
        return "llama"
    if stripped.startswith("mistral"):
        return "mistral"
    if stripped.startswith("qwen"):
        return "qwen"
    if stripped.startswith("deepseek"):
        return "deepseek"
    return re.split(r"[-_:/\s]", stripped, maxsplit=1)[0]


def _canonical_model_family_helper(stripped: str) -> str:
    try:
        from fractalpus.quorum_policy import _canonical_model_family

        return _canonical_model_family(stripped)
    except ImportError:
        return _canonical_family_fallback(stripped)


def model_family(model: str) -> str:
    """Extract normalized canonical model family token."""
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"Invalid model name: {model!r}")
    stripped = model.strip().lower().rsplit("/", 1)[-1].strip()
    if not stripped:
        raise ValueError(f"Could not determine model family for: {model!r}")
    token = _canonical_model_family_helper(stripped)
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
        for field_name in ("task_id", "arm", "family"):
            val = getattr(self, field_name)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(
                    f"{field_name} must be a non-empty string, got {val!r}"
                )
        if not isinstance(self.passed, bool):
            raise ValueError(f"passed must be a bool, got {self.passed!r}")
        if not _is_strict_int(self.input_tokens) or self.input_tokens < 0:
            raise ValueError(
                f"input_tokens must be a non-negative int, got {self.input_tokens!r}"
            )
        if not _is_strict_int(self.output_tokens) or self.output_tokens < 0:
            raise ValueError(
                f"output_tokens must be a non-negative int, got {self.output_tokens!r}"
            )
        expected_total = self.input_tokens + self.output_tokens
        if self.total_tokens is None:
            self.total_tokens = expected_total
        else:
            if not _is_strict_int(self.total_tokens) or self.total_tokens < 0:
                raise ValueError(
                    f"total_tokens must be a non-negative int, got {self.total_tokens!r}"
                )
            if self.total_tokens != expected_total:
                raise ValueError(
                    f"total_tokens ({self.total_tokens}) must equal "
                    f"input_tokens + output_tokens ({expected_total})"
                )
        if (
            isinstance(self.cost_usd, bool)
            or not isinstance(self.cost_usd, (int, float))
            or not math.isfinite(self.cost_usd)
            or self.cost_usd < 0.0
        ):
            raise ValueError(
                f"cost_usd must be a finite float >= 0.0, got {self.cost_usd!r}"
            )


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
    external: bool = False,
) -> dict[str, Any]:
    """Ensure approving verifier votes come from at least min_families distinct families."""
    if not _is_strict_int(min_families) or min_families < 1:
        raise ValueError(f"min_families must be an int >= 1, got {min_families!r}")
    if not isinstance(external, bool):
        raise ValueError(f"external must be a bool, got {external!r}")

    if not verifier_votes or isinstance(verifier_votes, (str, bytes)):
        return {
            "ok": False,
            "reason": "quorum failed: verifier_votes is empty or missing",
            "distinct_families": [],
            "approving_families": [],
            "vote_count": 0,
            "approving_vote_count": 0,
            "rejected_or_invalid_count": 0,
            "external": external,
        }

    all_valid_families: set[str] = set()
    approving_families: set[str] = set()
    approving_vote_count = 0
    rejected_or_invalid_count = 0

    for vote in verifier_votes:
        if isinstance(vote, VerifierVote):
            raw_model = vote.model
            raw_verdict = vote.verdict
        elif isinstance(vote, dict):
            raw_model = vote.get("model")
            raw_verdict = vote.get("verdict")
        else:
            rejected_or_invalid_count += 1
            continue

        try:
            fam = model_family(raw_model)  # type: ignore[arg-type]
        except ValueError:
            rejected_or_invalid_count += 1
            continue

        all_valid_families.add(fam)
        if (
            isinstance(raw_verdict, str)
            and raw_verdict.strip().lower() in APPROVING_VERDICTS
        ):
            approving_families.add(fam)
            approving_vote_count += 1
        else:
            rejected_or_invalid_count += 1

    if len(approving_families) < min_families:
        return {
            "ok": False,
            "reason": (
                f"quorum failed: expected >= {min_families} distinct approving model "
                f"families, got {len(approving_families)} ({sorted(approving_families)})"
            ),
            "distinct_families": sorted(all_valid_families),
            "approving_families": sorted(approving_families),
            "vote_count": len(verifier_votes),
            "approving_vote_count": approving_vote_count,
            "rejected_or_invalid_count": rejected_or_invalid_count,
            "external": external,
        }

    return {
        "ok": True,
        "reason": "ok",
        "distinct_families": sorted(approving_families),
        "approving_families": sorted(approving_families),
        "vote_count": len(verifier_votes),
        "approving_vote_count": approving_vote_count,
        "rejected_or_invalid_count": rejected_or_invalid_count,
        "external": external,
    }


# ---------------------------------------------------------------------------
# Wilson LB, Newcombe-Wilson Diff CI & Leaderboard Helpers (NC-P3-01)
# ---------------------------------------------------------------------------


def wilson_score_interval(
    wins: int, total: int, z: float = DEFAULT_WILSON_Z
) -> tuple[float, float]:
    """Compute the Wilson score confidence interval (lower, upper) for wins/total."""
    if total <= 0:
        return (0.0, 0.0)
    if wins < 0 or wins > total:
        raise ValueError(f"Invalid wins={wins} for total={total}")
    phat = wins / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = phat + z2 / (2.0 * total)
    margin = z * math.sqrt((phat * (1.0 - phat) + z2 / (4.0 * total)) / total)
    return (max(0.0, (center - margin) / denom), min(1.0, (center + margin) / denom))


def wilson_lower_bound(wins: int, total: int, z: float = DEFAULT_WILSON_Z) -> float:
    """Compute the Wilson score interval lower bound for wins/total."""
    return wilson_score_interval(wins, total, z=z)[0]


def newcombe_wilson_diff_ci(
    wins_a: int,
    total_a: int,
    wins_b: int,
    total_b: int,
    z: float = DEFAULT_WILSON_Z,
) -> tuple[float, float]:
    """Compute Newcombe-Wilson Method 10 CI for proportion difference p_a - p_b."""
    if total_a <= 0 or total_b <= 0:
        return (-1.0, 1.0)
    l1, u1 = wilson_score_interval(wins_a, total_a, z=z)
    l2, u2 = wilson_score_interval(wins_b, total_b, z=z)
    p1 = wins_a / total_a
    p2 = wins_b / total_b
    diff = p1 - p2
    lo = max(-1.0, diff - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2))
    hi = min(1.0, diff + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2))
    return (lo, hi)


def filter_leaderboard_suites(
    suites: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Filter out GRAVEYARDED suites from leaderboard candidates."""
    filtered: list[dict[str, Any]] = []
    for entry in suites:
        if not isinstance(entry, dict):
            raise ValueError(f"Leaderboard suite entry must be a dict, got {entry!r}")
        if str(entry.get("suite_status", "")).strip().upper() == "GRAVEYARDED":
            continue
        filtered.append(entry)
    return filtered


def build_leaderboard(
    suites: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Filter GRAVEYARDED suites and sort remaining suites descending."""
    active = filter_leaderboard_suites(suites)
    return sorted(
        active,
        key=lambda s: (
            float(s.get("diff_ci_lower", float("-inf"))),
            float(s.get("baseline_delta", float("-inf"))),
            str(s.get("suite_id", "")),
        ),
        reverse=True,
    )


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


def _validate_sha256_hex(val: Any, label: str) -> None:
    if not isinstance(val, str) or not _SHA256_HEX_RE.fullmatch(val):
        raise ValueError(
            f"{label} must be a 64-character lowercase hex SHA-256 string, got {val!r}"
        )


def _validate_call_id(val: Any) -> None:
    if (
        not isinstance(val, str)
        or len(val) < 8
        or any(ch.isspace() for ch in val)
        or not _CALL_ID_RE.fullmatch(val)
        or val.lower() in _PLACEHOLDER_CALL_IDS
        or len(set(val)) < 3
    ):
        raise ValueError(
            f"unprovenanced live_verified honesty_tag rejected: invalid call_id {val!r}"
        )


def _validate_verified_utc(val: Any) -> None:
    if not isinstance(val, str) or val != val.strip() or not val:
        raise ValueError(
            f"unprovenanced live_verified honesty_tag rejected: invalid verified_utc {val!r}"
        )
    iso_text = val[:-1] + "+00:00" if val.endswith("Z") else val
    try:
        parsed = dt.datetime.fromisoformat(iso_text)
    except ValueError as exc:
        raise ValueError(
            f"unprovenanced live_verified honesty_tag rejected: malformed verified_utc {val!r}"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() != dt.timedelta(0):
        raise ValueError(
            f"unprovenanced live_verified honesty_tag rejected: verified_utc must be UTC, got {val!r}"
        )


def _verify_honesty_provenance(
    honesty_tag: str, external_run_receipt: dict[str, Any] | None
) -> None:
    if honesty_tag != "live_verified":
        if (
            isinstance(external_run_receipt, dict)
            and "receipt_sha256" in external_run_receipt
            and external_run_receipt["receipt_sha256"] is not None
        ):
            _validate_sha256_hex(
                external_run_receipt["receipt_sha256"], "receipt_sha256"
            )
        return
    if not isinstance(external_run_receipt, dict):
        raise ValueError(
            "unprovenanced live_verified honesty_tag rejected: external_run_receipt is required"
        )
    _validate_sha256_hex(external_run_receipt.get("receipt_sha256"), "receipt_sha256")
    _validate_call_id(external_run_receipt.get("call_id"))
    _validate_verified_utc(external_run_receipt.get("verified_utc"))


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
    oracle_isolated: bool = False,
    budget_tolerance: float = DEFAULT_BUDGET_PARITY_TOLERANCE,
    min_trials: int = DEFAULT_MIN_TRIALS,
    require_all_mandatory_arms: bool = True,
    allow_budget_skew: bool = False,
    z: float = DEFAULT_WILSON_Z,
    *,
    verifier_votes_external: bool = False,
    honesty_tier: str | None = None,
) -> dict[str, Any]:
    """Run full Pillar 3 specialization arena evaluation and emit receipt."""
    integrity = verify_pack_integrity(pack)
    quorum = verify_verifier_quorum(verifier_votes, external=verifier_votes_external)
    if not quorum["ok"]:
        raise ValueError(quorum["reason"])
    _verify_honesty_provenance(honesty_tag, external_run_receipt)

    # Verify sanitization strips witness/canary at every nesting depth
    witness_stripped = all(
        not _contains_key_recursive(sanitize_task_for_agent(t), STRIPPED_AGENT_KEYS)
        for t in pack["tasks"]
    )

    if not trials:
        raise ValueError("trials must be non-empty")

    valid_tasks: dict[str, str] = {
        t["task_id"]: t["family"] for t in pack["tasks"]
    }
    seen_arm_tasks: set[tuple[str, str]] = set()

    arm_buckets: dict[str, list[TrialRecord]] = {}
    family_arm_buckets: dict[str, dict[str, list[TrialRecord]]] = {}
    for trial in trials:
        if trial.task_id not in valid_tasks:
            raise ValueError(f"Unknown task_id in trial: {trial.task_id!r}")
        if trial.family != valid_tasks[trial.task_id]:
            raise ValueError(
                f"Trial family mismatch for task {trial.task_id!r}: "
                f"expected {valid_tasks[trial.task_id]!r}, got {trial.family!r}"
            )
        arm_task_key = (trial.arm, trial.task_id)
        if arm_task_key in seen_arm_tasks:
            raise ValueError(
                f"Duplicate trial record for (arm={trial.arm!r}, task_id={trial.task_id!r})"
            )
        seen_arm_tasks.add(arm_task_key)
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
        "specialist", {"pass_rate": 0.0, "total_tokens": 0, "wins": 0, "trials": 0}
    )
    gen_stats = arm_stats.get(
        "generalist_matched_budget",
        {"pass_rate": 0.0, "total_tokens": 0, "wins": 0, "trials": 0},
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
    diff_ci_lower, diff_ci_upper = newcombe_wilson_diff_ci(
        int(spec_stats["wins"]),
        int(spec_stats["trials"]),
        int(gen_stats["wins"]),
        int(gen_stats["trials"]),
        z=z,
    )
    baseline_delta = round(specialist_pass_rate - generalist_pass_rate, 6)
    regression_count = 1 if baseline_delta < (prev_delta - noise_floor) else 0
    monotonic_ok = regression_count == 0
    resolved_honesty_tier = honesty_tier if honesty_tier is not None else honesty_tag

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
        "honesty_tier": resolved_honesty_tier,
        "generalist_arm": "generalist_matched_budget",
        "specialist_arm": "specialist",
        "generalist_pass_rate": round(generalist_pass_rate, 6),
        "specialist_pass_rate": round(specialist_pass_rate, 6),
        "diff_ci_lower": round(diff_ci_lower, 6),
        "diff_ci_upper": round(diff_ci_upper, 6),
        "specialist_beats_generalist": bool(
            diff_ci_lower > 0.0 and specialist_pass_rate > generalist_pass_rate
        ),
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
    family_order: list[str] = []
    family_rank_counts: dict[str, int] = {}
    indexed_tasks: list[tuple[int, int, dict[str, Any]]] = []
    for task in tasks:
        fam = task["family"]
        if fam not in family_rank_counts:
            family_order.append(fam)
            family_rank_counts[fam] = 0
        fam_idx = family_order.index(fam)
        rank_in_fam = family_rank_counts[fam]
        family_rank_counts[fam] += 1
        indexed_tasks.append((rank_in_fam, fam_idx, task))

    ordered_tasks = [t for _, _, t in sorted(indexed_tasks, key=lambda x: (x[0], x[1]))]
    trials: list[TrialRecord] = []
    for arm in ALL_ARMS:
        target_wins = int(round(win_ratios[arm] * n_tasks))
        winning_ids = {t["task_id"] for t in ordered_tasks[:target_wins]}
        for task in tasks:
            trials.append(
                TrialRecord(
                    task_id=task["task_id"],
                    arm=arm,
                    family=task["family"],
                    passed=task["task_id"] in winning_ids,
                    input_tokens=600,
                    output_tokens=400,
                    total_tokens=1000,
                    cost_usd=0.002,
                )
            )
    return trials


def _is_synthetic_payload(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if obj.get("synthetic") is True:
        return True
    for key in ("honesty_tier", "honesty_tag", "source"):
        val = obj.get(key)
        if isinstance(val, str):
            low = val.strip().lower()
            if any(marker in low for marker in _SYNTHETIC_MARKERS):
                return True
    return False


def _assert_not_synthetic(obj: Any, label: str) -> None:
    if _is_synthetic_payload(obj):
        raise ValueError(f"synthetic payload rejected for {label}")


def _load_json_file(path: str | Path, label: str) -> Any:
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError(f"{label} file not found: {file_path}")
    try:
        raw = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Failed to read {label} file {file_path}: {exc}") from exc
    if not raw.strip():
        raise ValueError(f"{label} file is empty: {file_path}")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in {label} file {file_path}: {exc}") from exc


def _parse_trial_dicts(raw_items: Any) -> list[TrialRecord]:
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("trials payload must be a non-empty list")
    records: list[TrialRecord] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValueError(f"trial entry at index {idx} must be a dict")
        _assert_not_synthetic(item, f"trials[{idx}]")
        missing = [k for k in _REQUIRED_TRIAL_KEYS if k not in item]
        if missing:
            raise ValueError(
                f"trial entry at index {idx} missing required keys: {missing}"
            )
        records.append(
            TrialRecord(
                task_id=item["task_id"],
                arm=item["arm"],
                family=item["family"],
                passed=item["passed"],
                input_tokens=item["input_tokens"],
                output_tokens=item["output_tokens"],
                total_tokens=item.get("total_tokens"),
                cost_usd=item.get("cost_usd", 0.0),
            )
        )
    return records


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
        "--trials",
        default=None,
        help="Path to trials JSON file (required for --mode evaluate)",
    )
    parser.add_argument(
        "--votes",
        default=None,
        help="Path to external verifier votes JSON file (required for --mode evaluate)",
    )
    parser.add_argument(
        "--external-receipt",
        default=None,
        help="Optional path to external run receipt JSON file for --mode evaluate",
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


def _ensure_package(pkg_name: str, pkg_dir: Path) -> ModuleType:
    existing = sys.modules.get(pkg_name)
    if existing is not None:
        return existing
    init_py = pkg_dir / "__init__.py"
    if init_py.is_file():
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            init_py,
            submodule_search_locations=[str(pkg_dir)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load package {pkg_name} from {init_py}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(pkg_name, None)
            raise
        return module
    pkg = ModuleType(pkg_name)
    pkg.__path__ = [str(pkg_dir)]
    pkg.__package__ = pkg_name
    sys.modules[pkg_name] = pkg
    return pkg


def _load_arena_module(mod_name: str) -> ModuleType:
    full_name = f"fractalpus.arena.{mod_name}"
    existing = sys.modules.get(full_name)
    if existing is not None:
        return existing

    repo_root = Path(__file__).resolve().parent.parent
    pkg_dir = repo_root / "fractalpus"
    arena_dir = pkg_dir / "arena"
    target = arena_dir / f"{mod_name}.py"
    if not target.is_file():
        raise ModuleNotFoundError(f"No module named {full_name!r}", name=full_name)

    root_pkg = _ensure_package("fractalpus", pkg_dir)
    pkg_path = getattr(root_pkg, "__path__", None)
    if isinstance(pkg_path, list) and str(pkg_dir) not in pkg_path:
        pkg_path.append(str(pkg_dir))
    if "fractalpus.arena" not in sys.modules:
        arena_pkg = ModuleType("fractalpus.arena")
        arena_pkg.__path__ = [str(arena_dir)]
        arena_pkg.__package__ = "fractalpus.arena"
        sys.modules["fractalpus.arena"] = arena_pkg
        setattr(root_pkg, "arena", arena_pkg)

    spec = importlib.util.spec_from_file_location(full_name, target)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load module {full_name} from {target}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(full_name, None)
        raise
    setattr(sys.modules["fractalpus.arena"], mod_name, module)
    return module


def main(argv: Sequence[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    if effective_argv and effective_argv[0] in ("singularity", "friction-to-pr"):
        if effective_argv[0] == "singularity":
            try:
                from fractalpus.arena import singularity_arena
            except ModuleNotFoundError as exc:
                if exc.name not in {
                    "fractalpus",
                    "fractalpus.arena",
                    "fractalpus.arena.singularity_arena",
                }:
                    raise
                singularity_arena = _load_arena_module("singularity_arena")

            return int(singularity_arena.main(effective_argv[1:]))
        try:
            from fractalpus.arena import friction_to_pr
        except ModuleNotFoundError as exc:
            if exc.name not in {
                "fractalpus",
                "fractalpus.arena",
                "fractalpus.arena.friction_to_pr",
            }:
                raise
            friction_to_pr = _load_arena_module("friction_to_pr")

        return int(friction_to_pr.main(effective_argv[1:]))
    if effective_argv and effective_argv[0] in ("sleep-consolidation", "shift-compactor"):
        if effective_argv[0] == "sleep-consolidation":
            from fractalpus.consolidation import sleep_engine

            return int(sleep_engine.main(effective_argv[1:]))
        from fractalpus.consolidation import shift_compactor

        return int(shift_compactor.main(effective_argv[1:]))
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
                honesty_tag="offline_contract_only",
                honesty_tier="offline_contract_only",
                verifier_votes_external=False,
            )
            _write_output(receipt, args.out)
            return 0 if receipt["non_ceiling_ok"] and receipt["monotonic_ok"] else 1

        if args.verify_pack or args.mode == "verify":
            pack = load_holdout_pack(args.pack)
            summary = verify_pack_integrity(pack)
            _write_output(summary, args.out)
            return 0

        # mode == "evaluate": strictly fail-closed on missing/synthetic inputs
        if not args.trials:
            raise ValueError("--mode evaluate requires --trials <path>")
        if not args.votes:
            raise ValueError("--mode evaluate requires --votes <path>")

        pack = load_holdout_pack(args.pack)
        raw_trials = _load_json_file(args.trials, "trials")
        trials_meta: dict[str, Any] = {}
        if isinstance(raw_trials, dict):
            _assert_not_synthetic(raw_trials, "trials")
            trials_meta = raw_trials
            trial_items = raw_trials.get("trials")
        else:
            trial_items = raw_trials
        trials = _parse_trial_dicts(trial_items)

        raw_votes = _load_json_file(args.votes, "votes")
        if isinstance(raw_votes, dict):
            _assert_not_synthetic(raw_votes, "votes")
            if "external" in raw_votes and raw_votes["external"] is not True:
                raise ValueError(
                    "votes payload must declare external: true for --mode evaluate"
                )
            vote_items = (
                raw_votes.get("votes")
                if "votes" in raw_votes
                else raw_votes.get("verifier_votes")
            )
        else:
            vote_items = raw_votes

        if not isinstance(vote_items, list) or not vote_items:
            raise ValueError("votes payload must be a non-empty list")
        for idx, vote_item in enumerate(vote_items):
            if not isinstance(vote_item, dict):
                raise ValueError(f"vote entry at index {idx} must be a dict")
            _assert_not_synthetic(vote_item, f"votes[{idx}]")

        external_receipt: dict[str, Any] | None = trials_meta.get(
            "external_run_receipt"
        )
        if args.external_receipt:
            loaded_receipt = _load_json_file(
                args.external_receipt, "external_receipt"
            )
            if not isinstance(loaded_receipt, dict):
                raise ValueError("external_receipt payload must be a JSON object")
            _assert_not_synthetic(loaded_receipt, "external_receipt")
            external_receipt = loaded_receipt

        honesty_tag = str(trials_meta.get("honesty_tag", "live_verified"))
        receipt = evaluate_specialization_arena(
            suite_id=str(
                trials_meta.get("suite_id", f"{pack['pack_id']}-evaluate")
            ),
            pack=pack,
            trials=trials,
            verifier_votes=vote_items,
            honesty_tag=honesty_tag,
            external_run_receipt=external_receipt,
            prev_delta=float(trials_meta.get("prev_delta", 0.0)),
            noise_floor=float(trials_meta.get("noise_floor", 0.0)),
            oracle_isolated=bool(trials_meta.get("oracle_isolated", False)),
            verifier_votes_external=True,
        )
        _write_output(receipt, args.out)
        ok = (
            bool(receipt["non_ceiling_ok"])
            and bool(receipt["monotonic_ok"])
            and float(receipt["diff_ci_lower"]) > 0.0
            and float(receipt["specialist_pass_rate"])
            > float(receipt["generalist_pass_rate"])
        )
        return 0 if ok else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
