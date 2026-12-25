#!/usr/bin/env python3
"""Pillar 3 Specialization Eval Arena (#1458).

Stdlib-only 5-Arm x 3-Family specialization evaluation harness with:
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
import fnmatch
import hashlib
import importlib.util
import json
import math
import re
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping, Sequence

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
# Overlay Shadow A/B Evaluation & Closed-Loop Cycle
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class OverlayShadowEvalResult:
    """Immutable result of shadow A/B evaluation for an emergent specialist overlay."""

    overlay_id: str
    proposal_id: str
    decision: str
    reasons: tuple[str, ...]
    char_budget_ok: bool
    eprocess_statistic: float
    negative_controls_passed: int
    negative_controls_total: int
    holdout_receipt_sha256: str
    auto_retired: bool
    arena_receipt: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "overlay_id": self.overlay_id,
            "proposal_id": self.proposal_id,
            "decision": self.decision,
            "reasons": list(self.reasons),
            "char_budget_ok": self.char_budget_ok,
            "eprocess_statistic": self.eprocess_statistic,
            "negative_controls_passed": self.negative_controls_passed,
            "negative_controls_total": self.negative_controls_total,
            "holdout_receipt_sha256": self.holdout_receipt_sha256,
            "auto_retired": self.auto_retired,
            "arena_receipt": dict(self.arena_receipt),
        }


def compute_paired_eprocess(
    specialist_wins: int,
    specialist_trials: int,
    generalist_wins: int,
    generalist_trials: int,
) -> float:
    """Compute a one-sided Beta-Binomial vs pooled-Bernoulli Bayes-factor e-process."""
    for name, value in (
        ("specialist_wins", specialist_wins),
        ("specialist_trials", specialist_trials),
        ("generalist_wins", generalist_wins),
        ("generalist_trials", generalist_trials),
    ):
        if not _is_strict_int(value) or value < 0:
            raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    if specialist_wins > specialist_trials:
        raise ValueError(
            f"specialist_wins ({specialist_wins}) cannot exceed specialist_trials ({specialist_trials})"
        )
    if generalist_wins > generalist_trials:
        raise ValueError(
            f"generalist_wins ({generalist_wins}) cannot exceed generalist_trials ({generalist_trials})"
        )

    if specialist_trials == 0 or generalist_trials == 0:
        return 1.0

    p_spec = specialist_wins / specialist_trials
    p_gen = generalist_wins / generalist_trials
    if p_spec <= p_gen:
        return 1.0

    w_s, n_s = specialist_wins, specialist_trials
    w_g, n_g = generalist_wins, generalist_trials
    log_l1 = (
        math.lgamma(w_s + 1) + math.lgamma(n_s - w_s + 1) - math.lgamma(n_s + 2)
    ) + (
        math.lgamma(w_g + 1) + math.lgamma(n_g - w_g + 1) - math.lgamma(n_g + 2)
    )
    w_tot = w_s + w_g
    n_tot = n_s + n_g
    p0 = w_tot / n_tot
    log_l0 = (w_tot * math.log(p0) if w_tot > 0 else 0.0) + (
        (n_tot - w_tot) * math.log(1.0 - p0) if w_tot < n_tot else 0.0
    )
    log_e = min(log_l1 - log_l0, 700.0)
    return round(max(1.0, math.exp(log_e)), 6)


def _extract_proposal_field(proposal_or_dict: Any, field: str, default: Any) -> Any:
    if isinstance(proposal_or_dict, dict):
        return proposal_or_dict.get(field, default)
    return getattr(proposal_or_dict, field, default)


def run_overlay_shadow_ab_eval(
    proposal_or_dict: Any,
    pack: dict[str, Any],
    trials: Sequence[TrialRecord],
    verifier_votes: Sequence[VerifierVote | dict[str, str]] | None,
    *,
    prev_delta: float = 0.0,
    noise_floor: float = 0.0,
    honesty_tag: str = "unit_verified",
    external_run_receipt: dict[str, Any] | None = None,
    min_eprocess: float = 40.0,
    eprocess_statistic: float | None = None,
    negative_controls_passed: int | None = None,
    budget_tolerance: float = DEFAULT_BUDGET_PARITY_TOLERANCE,
    verifier_votes_external: bool = False,
) -> OverlayShadowEvalResult:
    """Evaluate a candidate emergent overlay in shadow A/B mode with fail-closed gates."""
    overlay_id = str(_extract_proposal_field(proposal_or_dict, "overlay_id", ""))
    proposal_id = str(_extract_proposal_field(proposal_or_dict, "proposal_id", ""))
    instructions = _extract_proposal_field(proposal_or_dict, "instructions", "")
    max_chars = _extract_proposal_field(proposal_or_dict, "max_chars", 800)
    state = str(_extract_proposal_field(proposal_or_dict, "state", "SHADOW_EVAL"))
    raw_parent_sha = _extract_proposal_field(proposal_or_dict, "parent_overlay_sha256", "")
    parent_overlay_sha256 = "" if raw_parent_sha is None else str(raw_parent_sha)

    char_budget_ok = (
        _is_strict_int(max_chars)
        and 100 <= max_chars <= 1200
        and isinstance(instructions, str)
        and len(instructions) <= max_chars
    )

    if isinstance(min_eprocess, bool) or not isinstance(min_eprocess, (int, float)) or not math.isfinite(min_eprocess):
        raise ValueError(f"min_eprocess must be a finite number, got {min_eprocess!r}")

    arena_receipt = evaluate_specialization_arena(
        suite_id=f"overlay-shadow-{overlay_id}",
        pack=pack,
        trials=trials,
        verifier_votes=verifier_votes,
        honesty_tag=honesty_tag,
        external_run_receipt=external_run_receipt,
        prev_delta=prev_delta,
        noise_floor=noise_floor,
        budget_tolerance=budget_tolerance,
        allow_budget_skew=True,
        verifier_votes_external=verifier_votes_external,
    )

    arms = arena_receipt["arms"]
    spec_arm = arms["specialist"]
    gen_arm = arms["generalist_matched_budget"]
    spec_pass_rate = float(arena_receipt["specialist_pass_rate"])
    negative_controls_total = 4

    if negative_controls_passed is not None:
        if not _is_strict_int(negative_controls_passed) or not (
            0 <= negative_controls_passed <= negative_controls_total
        ):
            raise ValueError(
                f"negative_controls_passed must be an int in 0..{negative_controls_total}, "
                f"got {negative_controls_passed!r}"
            )
        nc_passed = negative_controls_passed
    else:
        nc_checks = (
            spec_pass_rate > float(arms["wrong_role_control"]["pass_rate"]),
            spec_pass_rate > float(arms["prompt_ablation_control"]["pass_rate"]),
            spec_pass_rate > float(arms["stale_specialization_control"]["pass_rate"]),
            bool(arena_receipt["witness_stripped"])
            and float(arena_receipt["budget_parity_ratio"]) <= float(budget_tolerance),
        )
        nc_passed = sum(1 for passed in nc_checks if passed)

    if eprocess_statistic is not None:
        if (
            isinstance(eprocess_statistic, bool)
            or not isinstance(eprocess_statistic, (int, float))
            or not math.isfinite(eprocess_statistic)
        ):
            raise ValueError(
                f"eprocess_statistic must be a finite number, got {eprocess_statistic!r}"
            )
        eproc = float(eprocess_statistic)
    else:
        eproc = compute_paired_eprocess(
            int(spec_arm["wins"]),
            int(spec_arm["trials"]),
            int(gen_arm["wins"]),
            int(gen_arm["trials"]),
        )

    hard_fail_reasons: list[str] = []
    if not char_budget_ok:
        hard_fail_reasons.append("char_budget_exceeded")
    if not bool(arena_receipt["monotonic_ok"]) or int(arena_receipt["regression_count"]) > 0:
        hard_fail_reasons.append("monotonic_regression")
    if not bool(arena_receipt["non_ceiling_ok"]):
        hard_fail_reasons.append("non_ceiling_failed")
    if nc_passed < negative_controls_total:
        hard_fail_reasons.append(
            f"negative_controls_failed:{nc_passed}/{negative_controls_total}"
        )

    if hard_fail_reasons:
        if state == "ACTIVE" and bool(parent_overlay_sha256):
            decision = "REVERT"
        else:
            decision = "RETIRE"
        auto_retired = True
        reasons = tuple(hard_fail_reasons)
    elif bool(arena_receipt["specialist_beats_generalist"]) and eproc >= float(min_eprocess):
        decision = "PROMOTE"
        auto_retired = False
        reasons = ("all_gates_passed",)
    else:
        hold_reasons: list[str] = []
        if eproc < float(min_eprocess):
            hold_reasons.append("eprocess_below_gate")
        if not bool(arena_receipt["specialist_beats_generalist"]):
            hold_reasons.append("specialist_does_not_beat_generalist")
        decision = "HOLD"
        auto_retired = False
        reasons = tuple(hold_reasons)

    return OverlayShadowEvalResult(
        overlay_id=overlay_id,
        proposal_id=proposal_id,
        decision=decision,
        reasons=reasons,
        char_budget_ok=char_budget_ok,
        eprocess_statistic=eproc,
        negative_controls_passed=nc_passed,
        negative_controls_total=negative_controls_total,
        holdout_receipt_sha256=str(arena_receipt["provenance_sha256"]),
        auto_retired=auto_retired,
        arena_receipt=arena_receipt,
    )


def _load_role_overlay_module() -> ModuleType:
    """Load sibling role_overlay.py without sys.path mutations or bare scripts imports."""
    scripts_dir = Path(__file__).resolve().parent
    loader_path = scripts_dir / "_sibling_loader.py"
    if loader_path.is_file():
        loader_mod = sys.modules.get("_sibling_loader")
        if loader_mod is None:
            loader_spec = importlib.util.spec_from_file_location(
                "_sibling_loader", loader_path
            )
            if loader_spec is not None and loader_spec.loader is not None:
                loader_mod = importlib.util.module_from_spec(loader_spec)
                sys.modules["_sibling_loader"] = loader_mod
                try:
                    loader_spec.loader.exec_module(loader_mod)
                except BaseException:
                    sys.modules.pop("_sibling_loader", None)
                    raise
        if loader_mod is not None and hasattr(loader_mod, "load_sibling_module"):
            return loader_mod.load_sibling_module("role_overlay", base_dir=scripts_dir)

    cached = sys.modules.get("role_overlay")
    if cached is not None:
        return cached
    target = scripts_dir / "role_overlay.py"
    if not target.is_file():
        raise ImportError(f"Could not locate sibling role_overlay module at {target}")
    spec = importlib.util.spec_from_file_location("role_overlay", target)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load sibling role_overlay module from {target}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["role_overlay"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("role_overlay", None)
        raise
    return module


def run_closed_loop_overlay_cycle(
    outcomes_or_path: str | Path | Sequence[Any],
    registry_path: str | Path,
    pack: dict[str, Any],
    trials_by_overlay: dict[str, Sequence[TrialRecord]],
    verifier_votes: Sequence[VerifierVote | dict[str, str]] | None,
    *,
    negative_ledger_path: str | Path | None = None,
    overlays_jsonl_path: str | Path | None = None,
    min_cluster_size: int = 3,
    prev_delta: float = 0.0,
    noise_floor: float = 0.0,
    honesty_tag: str = "unit_verified",
    external_run_receipt: dict[str, Any] | None = None,
    min_eprocess: float = 40.0,
    verifier_votes_external: bool = False,
) -> dict[str, Any]:
    """Run cluster mining, shadow A/B evaluation, lifecycle decisions, and JSONL sync."""
    role_overlay = _load_role_overlay_module()
    controller = role_overlay.OverlayLifecycleController(
        registry_path,
        negative_ledger_path=negative_ledger_path,
        overlays_jsonl_path=overlays_jsonl_path,
    )
    proposed = controller.propose_from_clusters(
        outcomes_or_path,
        min_cluster_size=min_cluster_size,
        auto_enter_shadow=True,
    )

    promoted_ids: list[str] = []
    held_ids: list[str] = []
    retired_ids: list[str] = []
    reverted_ids: list[str] = []
    results: list[dict[str, Any]] = []

    for entry in proposed:
        overlay_id = str(_extract_proposal_field(entry, "overlay_id", ""))
        families = _extract_proposal_field(entry, "applicability_task_families", ()) or ()
        selected_trials: Sequence[TrialRecord] | None = None
        if overlay_id in trials_by_overlay:
            selected_trials = trials_by_overlay[overlay_id]
        elif families and str(families[0]) in trials_by_overlay:
            selected_trials = trials_by_overlay[str(families[0])]
        elif "__default__" in trials_by_overlay:
            selected_trials = trials_by_overlay["__default__"]

        if selected_trials is None:
            continue

        shadow_res = run_overlay_shadow_ab_eval(
            entry,
            pack=pack,
            trials=selected_trials,
            verifier_votes=verifier_votes,
            prev_delta=prev_delta,
            noise_floor=noise_floor,
            honesty_tag=honesty_tag,
            external_run_receipt=external_run_receipt,
            min_eprocess=min_eprocess,
            verifier_votes_external=verifier_votes_external,
        )
        shadow_payload = shadow_res.to_dict()
        shadow_payload.setdefault("receipt_sha256", shadow_res.holdout_receipt_sha256)
        decision_res = controller.evaluate_and_decide(
            overlay_id,
            shadow_payload,
            min_eprocess=min_eprocess,
            eprocess_statistic=shadow_res.eprocess_statistic,
            negative_controls_passed=shadow_res.negative_controls_passed,
            negative_controls_total=shadow_res.negative_controls_total,
            reason="; ".join(shadow_res.reasons),
        )

        effective_decision = str(
            _extract_proposal_field(decision_res, "decision", shadow_res.decision)
        )
        if effective_decision == "PROMOTE":
            promoted_ids.append(overlay_id)
        elif effective_decision == "HOLD":
            held_ids.append(overlay_id)
        elif effective_decision == "REVERT":
            reverted_ids.append(overlay_id)
        else:
            retired_ids.append(overlay_id)

        if hasattr(decision_res, "to_dict"):
            serialized_lifecycle = decision_res.to_dict()
        elif dataclasses.is_dataclass(decision_res) and not isinstance(decision_res, type):
            serialized_lifecycle = dataclasses.asdict(decision_res)
        else:
            serialized_lifecycle = decision_res

        results.append(
            {
                "overlay_id": overlay_id,
                "proposal_id": shadow_res.proposal_id,
                "decision": effective_decision,
                "reasons": list(shadow_res.reasons),
                "eprocess_statistic": shadow_res.eprocess_statistic,
                "negative_controls_passed": shadow_res.negative_controls_passed,
                "negative_controls_total": shadow_res.negative_controls_total,
                "holdout_receipt_sha256": shadow_res.holdout_receipt_sha256,
                "auto_retired": shadow_res.auto_retired,
                "shadow_eval": shadow_res.to_dict(),
                "lifecycle_result": serialized_lifecycle,
            }
        )

    if overlays_jsonl_path is not None:
        controller.registry.sync_overlays_jsonl(overlays_jsonl_path)

    active_overlays = [dict(item) for item in controller.registry.list_active()]
    receipt_body: dict[str, Any] = {
        "ok": True,
        "pack_id": str(pack["pack_id"]),
        "clusters_proposed": len(proposed),
        "evaluated_count": len(results),
        "promoted_ids": promoted_ids,
        "held_ids": held_ids,
        "retired_ids": retired_ids,
        "reverted_ids": reverted_ids,
        "active_overlays": active_overlays,
        "results": results,
        "overlays_jsonl_path": (
            str(overlays_jsonl_path) if overlays_jsonl_path is not None else None
        ),
        "negative_ledger_path": (
            str(negative_ledger_path) if negative_ledger_path is not None else None
        ),
    }
    receipt_body["cycle_receipt_sha256"] = canonical_sha256(receipt_body)
    return receipt_body


# ---------------------------------------------------------------------------
# Squad vs Solo vs Matched-Budget Generalist Arena
# ---------------------------------------------------------------------------


def _extract_mapping_or_attr(obj: Any, field: str, default: Any = None) -> Any:
    """Safely extract a field from a Mapping or arbitrary object (duck-typed)."""
    if isinstance(obj, Mapping):
        return obj.get(field, default)
    return getattr(obj, field, default)


def _validate_finite_number(value: Any, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _member_is_read_only(member: Any) -> bool:
    """Return True only when a member explicitly declares read-only permissions."""
    read_only_flag = _extract_mapping_or_attr(member, "read_only", None)
    write_capable_flag = _extract_mapping_or_attr(member, "write_capable", None)
    can_write_flag = _extract_mapping_or_attr(member, "can_write", None)
    mode_val = _extract_mapping_or_attr(member, "mode", None)
    return (
        read_only_flag is True
        or write_capable_flag is False
        or can_write_flag is False
        or (
            mode_val is not None
            and str(mode_val).strip().lower() in ("read_only", "readonly", "ro")
        )
    )


def _normalize_glob_for_overlap(glob_str: str) -> str:
    """Normalize a glob pattern for segment-aware overlap checking."""
    return str(glob_str or "").strip().replace("\\", "/").lstrip("./").lower()


def _globs_overlap(glob_a: str, glob_b: str) -> bool:
    """Return True if two normalized glob patterns overlap."""
    a = _normalize_glob_for_overlap(glob_a)
    b = _normalize_glob_for_overlap(glob_b)
    if not a or not b:
        return False
    if a == b:
        return True
    a_dir = a.rstrip("/")
    b_dir = b.rstrip("/")
    if a_dir == "**" or b_dir == "**":
        return True
    if a_dir.endswith("/**"):
        prefix = a_dir[:-3].rstrip("/")
        if not prefix or b_dir == prefix or b_dir.startswith(prefix + "/"):
            return True
    if b_dir.endswith("/**"):
        prefix = b_dir[:-3].rstrip("/")
        if not prefix or a_dir == prefix or a_dir.startswith(prefix + "/"):
            return True
    if a.endswith("/") and b.startswith(a):
        return True
    if b.endswith("/") and a.startswith(b):
        return True
    if any(ch in a for ch in "*?[") and fnmatch.fnmatchcase(b, a):
        return True
    if any(ch in b for ch in "*?[") and fnmatch.fnmatchcase(a, b):
        return True
    return False


def _member_identifier(member: Any, idx: int) -> str:
    """Extract a stable human-readable identifier for a squad member."""
    for key in ("member_id", "slot_suffix", "role"):
        val = _extract_mapping_or_attr(member, key, None)
        if val is not None and str(val).strip():
            return str(val).strip()
    return f"member[{idx}]"


def _check_disjoint_member_globs(members: Sequence[Any]) -> tuple[bool, list[str]]:
    """Verify no two distinct write-capable members have overlapping owned_globs."""
    seen: list[tuple[int, str, str]] = []
    conflicts: list[str] = []
    for idx, member in enumerate(members):
        if _member_is_read_only(member):
            continue
        owner = _member_identifier(member, idx)
        raw_globs = _extract_mapping_or_attr(member, "owned_globs", None)
        if raw_globs is None:
            raw_globs = _extract_mapping_or_attr(member, "globs", ())
        if raw_globs is None:
            globs_iter: Sequence[Any] = ()
        elif isinstance(raw_globs, (str, bytes)):
            globs_iter = (
                raw_globs.decode("utf-8")
                if isinstance(raw_globs, bytes)
                else raw_globs,
            )
        elif isinstance(raw_globs, Sequence):
            globs_iter = raw_globs
        else:
            raise ValueError(
                f"member at index {idx} owned_globs must be a sequence, got {raw_globs!r}"
            )
        member_globs: set[str] = set()
        for raw_glob in globs_iter:
            if not isinstance(raw_glob, str):
                continue
            norm = _normalize_glob_for_overlap(raw_glob)
            if norm:
                member_globs.add(norm)
        for norm in sorted(member_globs):
            for prev_idx, prev_owner, prev_g in seen:
                if prev_idx == idx:
                    continue
                if _globs_overlap(norm, prev_g):
                    conflicts.append(
                        f"Overlapping owned_globs between {prev_owner!r} ({prev_g!r}) and {owner!r} ({norm!r})"
                    )
            seen.append((idx, owner, norm))
    return len(conflicts) == 0, sorted(set(conflicts))


_OVERLAY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_STUB_INSTRUCTION_RE = re.compile(
    r"^(?:todo|tbd|placeholder|stub|mock|fake|fixme|lorem ipsum|n/a|none|test)(?:\s*[:\-].*)?$"
)
_GENERAL_ROLES = frozenset({"", "general", "generalist", "unknown", "none"})


def _parse_iso_utc(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _load_jsonl_readonly(
    path: Path, label: str, issues: list[str]
) -> list[dict[str, Any]]:
    if not path.is_file():
        issues.append(f"Missing store file: {label} ({path})")
        return []
    rows: list[dict[str, Any]] = []
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        issues.append(f"Failed to read {label} ({path}): {exc}")
        return []
    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            issues.append(f"Malformed JSONL in {label} line {line_no}: {exc.msg}")
            continue
        if not isinstance(obj, dict):
            issues.append(
                f"Expected JSON object in {label} line {line_no}, got {type(obj).__name__}"
            )
            continue
        rows.append(obj)
    return rows


def _is_valid_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.fullmatch(value.strip()))


def _is_non_boilerplate_instructions(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if len(text) < 20:
        return False
    if _STUB_INSTRUCTION_RE.fullmatch(text.lower()):
        return False
    return True


def evaluate_live_store_health(store_dir: Path) -> dict[str, Any]:
    """Read-only health audit of a live specialization JSONL store directory."""
    store_path = Path(store_dir)
    issues: list[str] = []

    overlays = _load_jsonl_readonly(
        store_path / "overlays.jsonl", "overlays.jsonl", issues
    )
    squads = _load_jsonl_readonly(store_path / "squads.jsonl", "squads.jsonl", issues)
    receipts = _load_jsonl_readonly(
        store_path / "selection_receipts.jsonl", "selection_receipts.jsonl", issues
    )
    outcomes = _load_jsonl_readonly(
        store_path / "role_outcomes.jsonl", "role_outcomes.jsonl", issues
    )

    latest_artifact_ts: dt.datetime | None = None

    # 1. Overlays hygiene
    overlays_active = 0
    overlays_hygiene_valid = 0
    overlays_hygiene_errors: list[str] = []
    for idx, row in enumerate(overlays):
        overlay_id_raw = row.get("overlay_id")
        overlay_label = (
            str(overlay_id_raw).strip()
            if isinstance(overlay_id_raw, str) and overlay_id_raw.strip()
            else f"overlay[{idx}]"
        )
        state = str(row.get("state") or "").strip().upper()
        if state == "ACTIVE":
            overlays_active += 1

        ts = _parse_iso_utc(row.get("updated_utc") or row.get("created_utc"))
        if ts is not None and (latest_artifact_ts is None or ts > latest_artifact_ts):
            latest_artifact_ts = ts

        row_errors: list[str] = []
        if not isinstance(overlay_id_raw, str) or not _OVERLAY_ID_RE.fullmatch(
            overlay_id_raw.strip()
        ):
            row_errors.append(f"{overlay_label}: invalid overlay_id {overlay_id_raw!r}")

        base_role = row.get("base_role_affinity")
        if not isinstance(base_role, str) or not base_role.strip():
            row_errors.append(f"{overlay_label}: missing/empty base_role_affinity")

        if not _is_valid_sha256_hex(row.get("instructions_sha256")):
            row_errors.append(f"{overlay_label}: invalid instructions_sha256")

        if not _is_valid_sha256_hex(row.get("boundary_firewall_receipt_sha256")):
            row_errors.append(
                f"{overlay_label}: invalid boundary_firewall_receipt_sha256"
            )

        bounds = row.get("non_applicability_bounds")
        if (
            not isinstance(bounds, list)
            or not bounds
            or not all(isinstance(b, str) and b.strip() for b in bounds)
        ):
            row_errors.append(
                f"{overlay_label}: non_applicability_bounds must be a non-empty list of non-empty strings"
            )

        if not _is_non_boilerplate_instructions(row.get("instructions")):
            row_errors.append(
                f"{overlay_label}: instructions must be non-empty, non-boilerplate, and >= 20 chars"
            )

        if row_errors:
            overlays_hygiene_errors.extend(row_errors)
        else:
            overlays_hygiene_valid += 1

    # 2. Squads disjointness
    squads_active = 0
    squads_disjoint_valid = 0
    squads_overlap_errors: list[str] = []
    for idx, row in enumerate(squads):
        squad_id = str(row.get("squad_id") or "").strip() or f"squad[{idx}]"
        state = str(row.get("state") or "").strip().upper()
        if state == "ACTIVE":
            squads_active += 1

        ts = _parse_iso_utc(row.get("updated_utc") or row.get("created_utc"))
        if ts is not None and (latest_artifact_ts is None or ts > latest_artifact_ts):
            latest_artifact_ts = ts

        members = row.get("members")
        if not isinstance(members, Sequence) or isinstance(members, (str, bytes)):
            squads_overlap_errors.append(
                f"{squad_id}: members must be a sequence"
            )
            continue
        ok, conflicts = _check_disjoint_member_globs(members)
        if ok:
            squads_disjoint_valid += 1
        else:
            for conflict in conflicts:
                squads_overlap_errors.append(f"{squad_id}: {conflict}")

    # 3. Selection receipts honesty
    receipts_hosted_jev = 0
    receipts_with_jev_call_id = 0
    receipts_local_fallback = 0
    jev_local_honesty_violations = 0
    for idx, row in enumerate(receipts):
        backend = str(row.get("scorer_backend") or row.get("backend") or "").strip().lower()
        jev_call_id = row.get("jev_call_id")
        if isinstance(jev_call_id, str) and jev_call_id.strip():
            receipts_with_jev_call_id += 1
        if backend == "jev_local":
            jev_local_honesty_violations += 1
            issues.append(
                f"Honesty violation in selection_receipts.jsonl[{idx}]: forbidden backend 'jev_local'"
            )
        elif backend == "local_fallback":
            receipts_local_fallback += 1
        elif "jev" in backend:
            receipts_hosted_jev += 1

    # 4. Role outcomes ratio & freshness
    non_general_count = 0
    latest_outcome_ts: dt.datetime | None = None
    for row in outcomes:
        role_raw = (
            row.get("role_id")
            if row.get("role_id") is not None
            else (
                row.get("role")
                if row.get("role") is not None
                else row.get("selected_role")
            )
        )
        role = str(role_raw or "").strip().lower()
        if role not in _GENERAL_ROLES:
            non_general_count += 1
        ts = _parse_iso_utc(
            row.get("recorded_utc")
            or row.get("timestamp_utc")
            or row.get("updated_utc")
            or row.get("created_utc")
        )
        if ts is not None and (latest_outcome_ts is None or ts > latest_outcome_ts):
            latest_outcome_ts = ts

    outcomes_total = len(outcomes)
    outcomes_non_general_ratio = (
        round(non_general_count / outcomes_total, 6) if outcomes_total > 0 else 0.0
    )

    if latest_artifact_ts is not None and latest_outcome_ts is not None:
        freshness_ok = latest_artifact_ts <= latest_outcome_ts
        if not freshness_ok:
            issues.append(
                f"Freshness check failed: latest overlay/squad update ({latest_artifact_ts.isoformat()}) "
                f"is newer than latest outcome ({latest_outcome_ts.isoformat()})"
            )
    else:
        freshness_ok = True

    if overlays_hygiene_errors:
        issues.append(
            f"{len(overlays_hygiene_errors)} overlay hygiene error(s) detected"
        )
    if squads_overlap_errors:
        issues.append(
            f"{len(squads_overlap_errors)} squad glob overlap error(s) detected"
        )
    if outcomes_total >= 10 and overlays_active == 0:
        issues.append(
            f"Store has {outcomes_total} outcomes but 0 active overlays (stale/inactive store)"
        )

    passed = (
        not issues
        and not overlays_hygiene_errors
        and not squads_overlap_errors
        and jev_local_honesty_violations == 0
        and freshness_ok
    )

    return {
        "store_dir": str(store_dir),
        "overlays_total": len(overlays),
        "overlays_active": overlays_active,
        "overlays_hygiene_valid": overlays_hygiene_valid,
        "overlays_hygiene_errors": overlays_hygiene_errors,
        "squads_total": len(squads),
        "squads_active": squads_active,
        "squads_disjoint_valid": squads_disjoint_valid,
        "squads_overlap_errors": squads_overlap_errors,
        "receipts_total": len(receipts),
        "receipts_hosted_jev": receipts_hosted_jev,
        "receipts_with_jev_call_id": receipts_with_jev_call_id,
        "receipts_local_fallback": receipts_local_fallback,
        "jev_local_honesty_violations": jev_local_honesty_violations,
        "outcomes_total": outcomes_total,
        "outcomes_non_general_ratio": outcomes_non_general_ratio,
        "freshness_ok": freshness_ok,
        "passed": passed,
        "issues": issues,
    }


def _coerce_trial_record(item: Any, idx: int) -> TrialRecord:
    if isinstance(item, TrialRecord):
        return item
    if isinstance(item, Mapping):
        missing = [k for k in _REQUIRED_TRIAL_KEYS if k not in item]
        if missing:
            raise ValueError(
                f"trial entry at index {idx} missing required keys: {missing}"
            )
        return TrialRecord(
            task_id=item["task_id"],
            arm=item["arm"],
            family=item["family"],
            passed=item["passed"],
            input_tokens=item["input_tokens"],
            output_tokens=item["output_tokens"],
            total_tokens=item.get("total_tokens"),
            cost_usd=item.get("cost_usd", 0.0),
        )
    raise ValueError(
        f"trial entry at index {idx} must be a TrialRecord or Mapping, got {type(item).__name__}"
    )


def evaluate_squad_vs_solo_arena(
    squad_blueprint: Any,
    pack: Mapping[str, Any],
    trials: Sequence[TrialRecord | Mapping[str, Any]],
    verifier_votes: Sequence[VerifierVote | Mapping[str, Any]],
    *,
    prev_delta: float = 0.0,
    noise_floor: float = 0.0,
    min_eprocess: float = 40.0,
    min_synergy_lift: float = 0.05,
    max_budget_ratio: float = 1.25,
    honesty_tag: str = "unit_verified",
    external_run_receipt: Mapping[str, Any] | None = None,
    verifier_votes_external: bool = False,
) -> dict[str, Any]:
    """Evaluate a specialist squad against solo specialist and matched-budget generalist arms."""
    if squad_blueprint is None:
        raise ValueError("squad_blueprint must be a mapping or blueprint object")
    if not isinstance(pack, Mapping):
        raise ValueError("Holdout pack must be a JSON object")

    prev_delta_f = _validate_finite_number(prev_delta, "prev_delta")
    noise_floor_f = _validate_finite_number(noise_floor, "noise_floor")
    min_eprocess_f = _validate_finite_number(min_eprocess, "min_eprocess")
    min_synergy_lift_f = _validate_finite_number(min_synergy_lift, "min_synergy_lift")
    max_budget_ratio_f = _validate_finite_number(max_budget_ratio, "max_budget_ratio")
    if max_budget_ratio_f < 0.0:
        raise ValueError(
            f"max_budget_ratio must be >= 0.0, got {max_budget_ratio!r}"
        )

    # Duck-typed blueprint extraction (zero import from specialization_selector).
    squad_id = str(_extract_mapping_or_attr(squad_blueprint, "squad_id", "") or "")
    raw_version = _extract_mapping_or_attr(squad_blueprint, "version", "")
    version: Any = (
        raw_version
        if isinstance(raw_version, (str, int, float, bool)) or raw_version is None
        else str(raw_version)
    )
    _domain_signature = str(
        _extract_mapping_or_attr(squad_blueprint, "domain_signature", "") or ""
    )
    _blueprint_sha256 = str(
        _extract_mapping_or_attr(squad_blueprint, "blueprint_sha256", "") or ""
    )
    raw_members = _extract_mapping_or_attr(squad_blueprint, "members", ())
    if raw_members is None:
        members: list[Any] = []
    elif isinstance(raw_members, Sequence) and not isinstance(raw_members, (str, bytes)):
        members = list(raw_members)
    else:
        raise ValueError("squad_blueprint.members must be a sequence")
    del _domain_signature, _blueprint_sha256

    disjoint_globs_ok, overlapping_globs = _check_disjoint_member_globs(members)

    # Pack integrity, verifier quorum (fail-closed), and honesty provenance.
    pack_dict = dict(pack)
    integrity = verify_pack_integrity(pack_dict)

    normalized_votes: list[VerifierVote | dict[str, str]] | None
    if verifier_votes is None or isinstance(verifier_votes, (str, bytes)):
        normalized_votes = verifier_votes  # type: ignore[assignment]
    else:
        normalized_votes = [
            dict(v) if isinstance(v, Mapping) and not isinstance(v, dict) else v  # type: ignore[misc]
            for v in verifier_votes
        ]
    quorum = verify_verifier_quorum(normalized_votes, external=verifier_votes_external)
    quorum_ok = bool(quorum["ok"])

    if external_run_receipt is not None and not isinstance(external_run_receipt, Mapping):
        raise ValueError("external_run_receipt must be a mapping or None")
    ext_receipt_dict = (
        dict(external_run_receipt) if external_run_receipt is not None else None
    )
    _verify_honesty_provenance(honesty_tag, ext_receipt_dict)

    # Trial parsing, validation, and arm normalization.
    if not trials or isinstance(trials, (str, bytes)):
        raise ValueError("trials must be a non-empty sequence")

    valid_tasks: dict[str, str] = {
        t["task_id"]: t["family"] for t in pack_dict["tasks"]
    }
    parsed_trials = [_coerce_trial_record(item, idx) for idx, item in enumerate(trials)]

    raw_arms = {r.arm for r in parsed_trials}
    has_explicit_squad_arm = bool(
        raw_arms & {"squad", "specialist_squad", "cracked_squad"}
    )

    arm_buckets: dict[str, list[TrialRecord]] = {}
    seen_arm_tasks: set[tuple[str, str]] = set()
    for trial in parsed_trials:
        if trial.task_id not in valid_tasks:
            raise ValueError(f"Unknown task_id in trial: {trial.task_id!r}")
        if trial.family != valid_tasks[trial.task_id]:
            raise ValueError(
                f"Trial family mismatch for task {trial.task_id!r}: "
                f"expected {valid_tasks[trial.task_id]!r}, got {trial.family!r}"
            )
        if (
            not _is_strict_int(trial.input_tokens)
            or trial.input_tokens < 0
            or not _is_strict_int(trial.output_tokens)
            or trial.output_tokens < 0
            or (
                trial.total_tokens is not None
                and (not _is_strict_int(trial.total_tokens) or trial.total_tokens < 0)
            )
            or isinstance(trial.cost_usd, bool)
            or not math.isfinite(trial.cost_usd)
            or trial.cost_usd < 0.0
        ):
            raise ValueError(f"Invalid token or cost value in trial {trial!r}")

        if trial.arm in ("squad", "specialist_squad", "cracked_squad"):
            resolved_arm = "squad"
        elif trial.arm == "specialist" and not has_explicit_squad_arm:
            resolved_arm = "squad"
        elif trial.arm in ("solo_specialist", "solo"):
            resolved_arm = "solo_specialist"
        elif trial.arm in ("generalist_matched_budget", "generalist"):
            resolved_arm = "generalist_matched_budget"
        else:
            continue

        arm_task_key = (resolved_arm, trial.task_id)
        if arm_task_key in seen_arm_tasks:
            raise ValueError(
                f"Duplicate trial record for (arm={resolved_arm!r}, task_id={trial.task_id!r})"
            )
        seen_arm_tasks.add(arm_task_key)
        arm_buckets.setdefault(resolved_arm, []).append(trial)

    required_arms = ("squad", "solo_specialist", "generalist_matched_budget")
    missing_arms = [arm for arm in required_arms if arm not in arm_buckets]
    if missing_arms:
        raise ValueError(f"Missing required squad-vs-solo arms: {missing_arms}")

    squad_records = arm_buckets["squad"]
    solo_records = arm_buckets["solo_specialist"]
    gen_records = arm_buckets["generalist_matched_budget"]

    def _sum_tokens(records: Sequence[TrialRecord]) -> int:
        return sum(
            r.total_tokens
            if r.total_tokens is not None
            else r.input_tokens + r.output_tokens
            for r in records
        )

    squad_tokens = _sum_tokens(squad_records)
    solo_tokens = _sum_tokens(solo_records)
    generalist_tokens = _sum_tokens(gen_records)

    def _compute_ratio(num: int, den: int) -> float:
        if den > 0:
            return round(num / den, 6)
        if num == 0:
            return 1.0
        return round(max(max_budget_ratio_f + 1.0, float(num)), 6)

    budget_ratio_vs_solo = _compute_ratio(squad_tokens, solo_tokens)
    budget_ratio_vs_generalist = _compute_ratio(squad_tokens, generalist_tokens)
    solo_parity_ok = (
        (solo_tokens > 0 and (squad_tokens / solo_tokens) <= max_budget_ratio_f)
        or (solo_tokens == 0 and squad_tokens == 0)
    )
    gen_parity_ok = (
        (
            generalist_tokens > 0
            and (squad_tokens / generalist_tokens) <= max_budget_ratio_f
        )
        or (generalist_tokens == 0 and squad_tokens == 0)
    )
    budget_parity_ok = bool(solo_parity_ok and gen_parity_ok)

    squad_n = len(squad_records)
    squad_wins = sum(1 for r in squad_records if r.passed)
    solo_n = len(solo_records)
    solo_wins = sum(1 for r in solo_records if r.passed)
    gen_n = len(gen_records)
    gen_wins = sum(1 for r in gen_records if r.passed)

    raw_squad_pr = squad_wins / squad_n
    raw_solo_pr = solo_wins / solo_n
    raw_gen_pr = gen_wins / gen_n
    squad_pass_rate = round(raw_squad_pr, 6)
    solo_pass_rate = round(raw_solo_pr, 6)
    generalist_pass_rate = round(raw_gen_pr, 6)
    delta_vs_solo = round(raw_squad_pr - raw_solo_pr, 6)
    delta_vs_generalist = round(raw_squad_pr - raw_gen_pr, 6)

    # Wilson 95% intervals for each arm (computed via shared helper).
    _squad_wilson = wilson_score_interval(squad_wins, squad_n)
    _solo_wilson = wilson_score_interval(solo_wins, solo_n)
    _gen_wilson = wilson_score_interval(gen_wins, gen_n)
    del _squad_wilson, _solo_wilson, _gen_wilson

    solo_ci_lo, solo_ci_hi = newcombe_wilson_diff_ci(
        squad_wins, squad_n, solo_wins, solo_n
    )
    gen_ci_lo, gen_ci_hi = newcombe_wilson_diff_ci(
        squad_wins, squad_n, gen_wins, gen_n
    )
    squad_vs_solo_diff_ci = {
        "delta_vs_solo": delta_vs_solo,
        "ci_low": round(solo_ci_lo, 6),
        "ci_high": round(solo_ci_hi, 6),
    }
    squad_vs_generalist_diff_ci = {
        "delta_vs_generalist": delta_vs_generalist,
        "ci_low": round(gen_ci_lo, 6),
        "ci_high": round(gen_ci_hi, 6),
    }

    eprocess_vs_solo = compute_paired_eprocess(
        squad_wins, squad_n, solo_wins, solo_n
    )
    eprocess_vs_generalist = compute_paired_eprocess(
        squad_wins, squad_n, gen_wins, gen_n
    )

    baseline_arm_stats = {
        "solo_specialist": {
            "trials": solo_n,
            "wins": solo_wins,
            "pass_rate": solo_pass_rate,
        },
        "generalist_matched_budget": {
            "trials": gen_n,
            "wins": gen_wins,
            "pass_rate": generalist_pass_rate,
        },
    }
    baselines_non_ceiling_ok, _, _ = check_non_ceiling(
        f"squad-vs-solo-{squad_id or integrity['pack_id']}",
        baseline_arm_stats,
        pass_rate_threshold=0.98,
        wilson_lb_threshold=0.98,
        min_discrimination=0.0,
    )
    ceiling_violated = (
        not baselines_non_ceiling_ok
        or raw_solo_pr >= 0.98
        or raw_gen_pr >= 0.98
    )

    # Fail-closed decision logic: RETIRE > PROMOTE > HOLD.
    retire_reasons: list[str] = []
    if raw_squad_pr < raw_solo_pr:
        retire_reasons.append("squad_regressed_vs_solo")
    if raw_squad_pr < raw_gen_pr:
        retire_reasons.append("squad_regressed_vs_generalist")
    if not disjoint_globs_ok:
        retire_reasons.append(
            f"overlapping_write_globs:{','.join(overlapping_globs)}"
        )
    if ceiling_violated:
        retire_reasons.append("baseline_ceiling_violated")

    prev_delta_gate_required = (prev_delta_f > 0.0) or (noise_floor_f > 0.0)
    prev_delta_gate_ok = (
        delta_vs_solo > (prev_delta_f + noise_floor_f)
        if prev_delta_gate_required
        else True
    )

    promote_unmet: list[str] = []
    if not budget_parity_ok:
        promote_unmet.append("budget_parity_failed")
    if not disjoint_globs_ok:
        promote_unmet.append("disjoint_globs_failed")
    if not quorum_ok:
        promote_unmet.append("verifier_quorum_failed")
    if delta_vs_solo < min_synergy_lift_f:
        promote_unmet.append("synergy_lift_vs_solo_below_gate")
    if delta_vs_generalist < min_synergy_lift_f:
        promote_unmet.append("synergy_lift_vs_generalist_below_gate")
    if squad_vs_solo_diff_ci["ci_low"] <= 0.0:
        promote_unmet.append("diff_ci_vs_solo_not_positive")
    if eprocess_vs_solo < min_eprocess_f:
        promote_unmet.append("eprocess_vs_solo_below_gate")
    if eprocess_vs_generalist < min_eprocess_f:
        promote_unmet.append("eprocess_vs_generalist_below_gate")
    if not prev_delta_gate_ok:
        promote_unmet.append("delta_vs_solo_below_prev_delta_plus_noise")

    if retire_reasons:
        decision = "RETIRE"
        auto_retired = True
        reasons = retire_reasons
    elif not promote_unmet:
        decision = "PROMOTE"
        auto_retired = False
        reasons = ["all_synergy_gates_passed"]
    else:
        decision = "HOLD"
        auto_retired = False
        reasons = promote_unmet

    receipt_body: dict[str, Any] = {
        "squad_id": squad_id,
        "version": version,
        "pack_id": str(integrity["pack_id"]),
        "decision": decision,
        "reasons": reasons,
        "honesty_tag": honesty_tag,
        "member_count": len(members),
        "disjoint_globs_ok": disjoint_globs_ok,
        "budget_parity_ok": budget_parity_ok,
        "budget_ratio_vs_solo": budget_ratio_vs_solo,
        "budget_ratio_vs_generalist": budget_ratio_vs_generalist,
        "squad_pass_rate": squad_pass_rate,
        "solo_pass_rate": solo_pass_rate,
        "generalist_pass_rate": generalist_pass_rate,
        "delta_vs_solo": delta_vs_solo,
        "delta_vs_generalist": delta_vs_generalist,
        "squad_vs_solo_diff_ci": squad_vs_solo_diff_ci,
        "squad_vs_generalist_diff_ci": squad_vs_generalist_diff_ci,
        "eprocess_vs_solo": eprocess_vs_solo,
        "eprocess_vs_generalist": eprocess_vs_generalist,
        "quorum_ok": quorum_ok,
        "auto_retired": auto_retired,
    }
    receipt_body["receipt_sha256"] = canonical_sha256(receipt_body)
    return receipt_body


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
        default=str(
            Path(__file__).resolve().parent.parent
            / "benchmarks"
            / "specialization_holdout_pack.json"
        ),
        help="Path to holdout pack JSON file",
    )
    parser.add_argument(
        "--mode",
        choices=("verify", "self-test", "evaluate", "overlay-cycle"),
        default="verify",
        help="Execution mode (default: verify)",
    )
    parser.add_argument(
        "--trials",
        default=None,
        help="Path to trials JSON file (required for --mode evaluate / overlay-cycle)",
    )
    parser.add_argument(
        "--votes",
        default=None,
        help="Path to external verifier votes JSON file (required for --mode evaluate / overlay-cycle)",
    )
    parser.add_argument(
        "--external-receipt",
        default=None,
        help="Optional path to external run receipt JSON file for --mode evaluate / overlay-cycle",
    )
    parser.add_argument(
        "--outcomes",
        default=None,
        help="Path to outcomes JSON/JSONL file (required for --mode overlay-cycle)",
    )
    parser.add_argument(
        "--registry",
        default=None,
        help="Path to overlay registry JSON file (required for --mode overlay-cycle)",
    )
    parser.add_argument(
        "--negative-ledger",
        default=None,
        help="Optional path to overlay negative ledger JSONL file for --mode overlay-cycle",
    )
    parser.add_argument(
        "--overlays-jsonl",
        default=None,
        help="Optional path to synced overlays JSONL file for --mode overlay-cycle",
    )
    parser.add_argument(
        "--min-cluster-size",
        type=int,
        default=3,
        help="Minimum cluster size for proposing overlays (default: 3)",
    )
    parser.add_argument(
        "--min-eprocess",
        type=float,
        default=40.0,
        help="Minimum paired e-process gate for promoting overlays (default: 40.0)",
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
    parser.add_argument(
        "--audit-live-store",
        default=None,
        help="Read-only health audit of a live specialization JSONL store directory",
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


def _load_votes_and_external_receipt(
    args: argparse.Namespace, trials_meta: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    raw_votes = _load_json_file(args.votes, "votes")
    if isinstance(raw_votes, dict):
        _assert_not_synthetic(raw_votes, "votes")
        if "external" in raw_votes and raw_votes["external"] is not True:
            raise ValueError(
                f"votes payload must declare external: true for --mode {args.mode}"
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

    return vote_items, external_receipt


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
        if args.audit_live_store:
            report = evaluate_live_store_health(Path(args.audit_live_store))
            _write_output(report, args.out)
            return 0 if report["passed"] else 1

        if args.self_test or args.mode == "self-test":
            pack_path = Path(args.pack)
            pack = (
                load_holdout_pack(pack_path)
                if pack_path.exists()
                else _build_synthetic_self_test_pack()
            )
            trials = build_self_test_trials(pack)
            votes = [
                VerifierVote(model="alpha-verifier", verdict="pass"),
                VerifierVote(model="beta-verifier", verdict="pass"),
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
            squad_tasks = pack["tasks"]
            n_squad_tasks = len(squad_tasks)
            squad_wins_target = max(1, n_squad_tasks - 1) if n_squad_tasks > 1 else 1
            baseline_wins_target = (
                max(0, int(round(n_squad_tasks / 12))) if n_squad_tasks >= 12 else 0
            )
            squad_blueprint = {
                "squad_id": "self-test-squad-v1",
                "version": 1,
                "domain_signature": "bugfix_security_refactor",
                "members": [
                    {
                        "member_id": "spec-debugger",
                        "role": "debugger",
                        "owned_globs": ["src/debugger/**"],
                        "read_only": False,
                    },
                    {
                        "member_id": "spec-security",
                        "role": "security_auditor",
                        "owned_globs": ["src/security/**"],
                        "read_only": False,
                    },
                    {
                        "member_id": "verifier-ro",
                        "role": "verifier",
                        "owned_globs": ["src/debugger/**"],
                        "read_only": True,
                    },
                ],
                "blueprint_sha256": canonical_sha256(
                    {"squad_id": "self-test-squad-v1", "version": 1}
                ),
            }
            squad_trials: list[TrialRecord] = []
            for idx, task in enumerate(squad_tasks):
                squad_trials.append(
                    TrialRecord(
                        task_id=task["task_id"],
                        arm="squad",
                        family=task["family"],
                        passed=idx < squad_wins_target,
                        input_tokens=600,
                        output_tokens=400,
                        total_tokens=1000,
                        cost_usd=0.002,
                    )
                )
                squad_trials.append(
                    TrialRecord(
                        task_id=task["task_id"],
                        arm="solo_specialist",
                        family=task["family"],
                        passed=idx < baseline_wins_target,
                        input_tokens=600,
                        output_tokens=400,
                        total_tokens=1000,
                        cost_usd=0.002,
                    )
                )
                squad_trials.append(
                    TrialRecord(
                        task_id=task["task_id"],
                        arm="generalist_matched_budget",
                        family=task["family"],
                        passed=idx < baseline_wins_target,
                        input_tokens=600,
                        output_tokens=400,
                        total_tokens=1000,
                        cost_usd=0.002,
                    )
                )
            squad_self_test = evaluate_squad_vs_solo_arena(
                squad_blueprint=squad_blueprint,
                pack=pack,
                trials=squad_trials,
                verifier_votes=votes,
                honesty_tag="offline_contract_only",
                verifier_votes_external=False,
            )
            receipt["squad_vs_solo_self_test"] = squad_self_test

            # Glob overlap self-test
            glob_cases: dict[str, bool] = {}
            ok_prefix, c_prefix = _check_disjoint_member_globs(
                [
                    {"member_id": "m-wide", "owned_globs": ["src/**"]},
                    {"member_id": "m-file", "owned_globs": ["src/main.rs"]},
                ]
            )
            glob_cases["rejects_src_glob_vs_file"] = (
                not ok_prefix
                and bool(c_prefix)
                and "m-wide" in c_prefix[0]
                and "m-file" in c_prefix[0]
            )
            ok_wild, c_wild = _check_disjoint_member_globs(
                [
                    {"slot_suffix": "slot-a", "owned_globs": ["fractalpus/*"]},
                    {
                        "slot_suffix": "slot-b",
                        "owned_globs": ["fractalpus/specialization/models.py"],
                    },
                ]
            )
            glob_cases["rejects_star_vs_nested_file"] = (
                not ok_wild
                and bool(c_wild)
                and "slot-a" in c_wild[0]
                and "slot-b" in c_wild[0]
            )
            ok_exact, c_exact = _check_disjoint_member_globs(
                [
                    {"role": "builder", "owned_globs": ["src/app.py"]},
                    {"role": "reviewer", "owned_globs": ["./src/app.py"]},
                ]
            )
            glob_cases["rejects_exact_match"] = not ok_exact and bool(c_exact)
            ok_siblings, c_siblings = _check_disjoint_member_globs(
                [
                    {"member_id": "sib-a", "owned_globs": ["src/a/**"]},
                    {"member_id": "sib-b", "owned_globs": ["src/b/**"]},
                ]
            )
            glob_cases["allows_disjoint_siblings"] = ok_siblings and not c_siblings
            ok_seg, c_seg = _check_disjoint_member_globs(
                [
                    {"member_id": "seg-foo", "owned_globs": ["src/foo"]},
                    {"member_id": "seg-foobar", "owned_globs": ["src/foobar"]},
                ]
            )
            glob_cases["allows_segment_boundary_siblings"] = ok_seg and not c_seg
            ok_ro, c_ro = _check_disjoint_member_globs(
                [
                    {"member_id": "writer", "owned_globs": ["src/**"]},
                    {
                        "member_id": "reader",
                        "owned_globs": ["src/main.rs"],
                        "read_only": True,
                    },
                ]
            )
            glob_cases["exempts_read_only_member"] = ok_ro and not c_ro
            glob_overlap_self_test = {
                "passed": all(glob_cases.values()),
                "cases": glob_cases,
            }
            receipt["glob_overlap_self_test"] = glob_overlap_self_test

            # Live store health self-test
            with tempfile.TemporaryDirectory() as tmp_clean, tempfile.TemporaryDirectory() as tmp_bad:
                clean_dir = Path(tmp_clean)
                valid_sha = "a" * 64
                (clean_dir / "overlays.jsonl").write_text(
                    json.dumps(
                        {
                            "overlay_id": "ov_debugger_v1",
                            "base_role_affinity": "debugger",
                            "state": "ACTIVE",
                            "instructions": "Focus on reproducing root cause with minimal deterministic regression tests.",
                            "instructions_sha256": valid_sha,
                            "boundary_firewall_receipt_sha256": "b" * 64,
                            "non_applicability_bounds": ["ui_only_styling"],
                            "updated_utc": "2026-12-25T10:00:00Z",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (clean_dir / "squads.jsonl").write_text(
                    json.dumps(
                        {
                            "squad_id": "squad_clean_v1",
                            "state": "ACTIVE",
                            "members": [
                                {"member_id": "m1", "owned_globs": ["src/a/**"]},
                                {"member_id": "m2", "owned_globs": ["src/b/**"]},
                                {
                                    "member_id": "m3",
                                    "owned_globs": ["src/a/**"],
                                    "read_only": True,
                                },
                            ],
                            "updated_utc": "2026-12-25T10:05:00Z",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (clean_dir / "selection_receipts.jsonl").write_text(
                    json.dumps(
                        {
                            "scorer_backend": "hosted_jev",
                            "jev_call_id": "jev-call-12345678",
                            "created_utc": "2026-12-25T10:10:00Z",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (clean_dir / "role_outcomes.jsonl").write_text(
                    json.dumps(
                        {
                            "role_id": "debugger",
                            "recorded_utc": "2026-12-25T10:20:00Z",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                clean_report = evaluate_live_store_health(clean_dir)

                bad_dir = Path(tmp_bad)
                (bad_dir / "overlays.jsonl").write_text(
                    json.dumps(
                        {
                            "overlay_id": "INVALID ID!",
                            "base_role_affinity": "",
                            "state": "ACTIVE",
                            "instructions": "todo",
                            "instructions_sha256": "not-a-sha",
                            "boundary_firewall_receipt_sha256": "",
                            "non_applicability_bounds": [],
                            "updated_utc": "2026-12-25T12:00:00Z",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (bad_dir / "squads.jsonl").write_text(
                    json.dumps(
                        {
                            "squad_id": "squad_bad_v1",
                            "state": "ACTIVE",
                            "members": [
                                {"member_id": "m1", "owned_globs": ["src/**"]},
                                {"member_id": "m2", "owned_globs": ["src/main.rs"]},
                            ],
                            "updated_utc": "2026-12-25T12:00:00Z",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (bad_dir / "selection_receipts.jsonl").write_text(
                    json.dumps(
                        {
                            "scorer_backend": "jev_local",
                            "created_utc": "2026-12-25T12:00:00Z",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (bad_dir / "role_outcomes.jsonl").write_text(
                    json.dumps(
                        {
                            "role_id": "general",
                            "recorded_utc": "2026-12-25T11:00:00Z",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                bad_report = evaluate_live_store_health(bad_dir)

            live_store_cases = {
                "clean_store_passes": bool(clean_report["passed"])
                and clean_report["jev_local_honesty_violations"] == 0
                and clean_report["outcomes_non_general_ratio"] == 1.0
                and clean_report["freshness_ok"] is True,
                "bad_store_fails": not bool(bad_report["passed"]),
                "bad_store_flags_jev_local": bad_report["jev_local_honesty_violations"]
                == 1,
                "bad_store_flags_overlap": len(bad_report["squads_overlap_errors"])
                >= 1,
                "bad_store_flags_overlay_hygiene": len(
                    bad_report["overlays_hygiene_errors"]
                )
                >= 5,
                "bad_store_flags_staleness": bad_report["freshness_ok"] is False,
            }
            live_store_health_self_test = {
                "passed": all(live_store_cases.values()),
                "cases": live_store_cases,
            }
            receipt["live_store_health_self_test"] = live_store_health_self_test

            _write_output(receipt, args.out)
            return (
                0
                if (
                    receipt["non_ceiling_ok"]
                    and receipt["monotonic_ok"]
                    and squad_self_test["decision"] == "PROMOTE"
                    and glob_overlap_self_test["passed"]
                    and live_store_health_self_test["passed"]
                )
                else 1
            )

        if args.verify_pack or args.mode == "verify":
            pack = load_holdout_pack(args.pack)
            summary = verify_pack_integrity(pack)
            _write_output(summary, args.out)
            return 0

        if args.mode == "overlay-cycle":
            if not args.outcomes:
                raise ValueError("--mode overlay-cycle requires --outcomes <path>")
            if not args.registry:
                raise ValueError("--mode overlay-cycle requires --registry <path>")
            if not args.trials:
                raise ValueError("--mode overlay-cycle requires --trials <path>")
            if not args.votes:
                raise ValueError("--mode overlay-cycle requires --votes <path>")

            pack = load_holdout_pack(args.pack)
            raw_trials = _load_json_file(args.trials, "trials")
            trials_meta: dict[str, Any] = {}
            trials_by_overlay: dict[str, Sequence[TrialRecord]] = {}
            if isinstance(raw_trials, dict):
                _assert_not_synthetic(raw_trials, "trials")
                trials_meta = raw_trials
                if isinstance(raw_trials.get("trials_by_overlay"), dict):
                    mapping = raw_trials["trials_by_overlay"]
                    if not mapping:
                        raise ValueError("trials_by_overlay must be non-empty")
                    for key, items in mapping.items():
                        trials_by_overlay[str(key)] = _parse_trial_dicts(items)
                elif "trials" in raw_trials:
                    trials_by_overlay["__default__"] = _parse_trial_dicts(
                        raw_trials["trials"]
                    )
                else:
                    for key, items in raw_trials.items():
                        if isinstance(items, list):
                            trials_by_overlay[str(key)] = _parse_trial_dicts(items)
                    if not trials_by_overlay:
                        raise ValueError(
                            "trials mapping must contain at least one list of trial records"
                        )
            else:
                trials_by_overlay["__default__"] = _parse_trial_dicts(raw_trials)

            vote_items, external_receipt = _load_votes_and_external_receipt(
                args, trials_meta
            )
            honesty_tag = str(trials_meta.get("honesty_tag", "live_verified"))
            receipt = run_closed_loop_overlay_cycle(
                args.outcomes,
                args.registry,
                pack,
                trials_by_overlay,
                vote_items,
                negative_ledger_path=args.negative_ledger,
                overlays_jsonl_path=args.overlays_jsonl,
                min_cluster_size=int(args.min_cluster_size),
                prev_delta=float(trials_meta.get("prev_delta", 0.0)),
                noise_floor=float(trials_meta.get("noise_floor", 0.0)),
                honesty_tag=honesty_tag,
                external_run_receipt=external_receipt,
                min_eprocess=float(args.min_eprocess),
                verifier_votes_external=True,
            )
            _write_output(receipt, args.out)
            return 0 if receipt["ok"] else 1

        # mode == "evaluate": strictly fail-closed on missing/synthetic inputs
        if not args.trials:
            raise ValueError("--mode evaluate requires --trials <path>")
        if not args.votes:
            raise ValueError("--mode evaluate requires --votes <path>")

        pack = load_holdout_pack(args.pack)
        raw_trials = _load_json_file(args.trials, "trials")
        trials_meta = {}
        if isinstance(raw_trials, dict):
            _assert_not_synthetic(raw_trials, "trials")
            trials_meta = raw_trials
            trial_items = raw_trials.get("trials")
        else:
            trial_items = raw_trials
        trials = _parse_trial_dicts(trial_items)

        vote_items, external_receipt = _load_votes_and_external_receipt(
            args, trials_meta
        )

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
