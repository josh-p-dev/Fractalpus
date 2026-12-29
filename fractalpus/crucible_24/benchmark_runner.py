"""Honest 24-Cluster FOOM Crucible Benchmark Runner.

Provides matched-budget, SHA-256 receipted evaluations of a treatment arm
against a matched Best-of-N baseline across 24 deterministic holdout clusters.

Honesty contract:
  - ``run_dry_run()`` uses synthetic Bernoulli draws and ALWAYS emits
    ``execution_mode="dry_run"``, ``receipt_kind="synthetic_dry_run"``,
    ``is_dry_run=True``, ``live_verified=False``, and
    ``verdict="INSUFFICIENT_EVIDENCE"``.
  - ``run_live()`` executes caller-supplied arm callables, verifies matched
    token/call budgets on every cluster, computes per-cluster and report-level
    SHA-256 digests, and delegates verdict assignment to
    ``evaluate_crucible_verdict``.

Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.crucible_24.wilson_stats import (
    DEFAULT_ALPHA,
    DEFAULT_Z_95,
    WilsonInterval,
    compute_sequential_e_values,
    evaluate_crucible_verdict,
    wilson_interval,
)

CRUCIBLE_24_SCHEMA_VERSION = "crucible_24.foom_harness.v1"


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_hex(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class HoldoutCluster:
    """Single deterministic holdout evaluation cluster with matched budgets."""

    cluster_id: str
    name: str
    domain: str
    prompt: str
    max_tokens: int
    max_calls: int
    best_of_n: int
    difficulty: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "name": self.name,
            "domain": self.domain,
            "prompt": self.prompt,
            "max_tokens": self.max_tokens,
            "max_calls": self.max_calls,
            "best_of_n": self.best_of_n,
            "difficulty": self.difficulty,
        }


DEFAULT_24_CLUSTERS: tuple[HoldoutCluster, ...] = (
    HoldoutCluster(
        cluster_id="c01",
        name="ast_disjoint_shatter",
        domain="orchestration",
        prompt="Partition a multi-file Python refactor into AST-disjoint write sets.",
        max_tokens=4000,
        max_calls=8,
        best_of_n=4,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c02",
        name="hook_fail_closed_gate",
        domain="safety",
        prompt="Implement a fail-closed PreInvocation guard for invalid model slugs.",
        max_tokens=4000,
        max_calls=8,
        best_of_n=4,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c03",
        name="atomic_json_ledger",
        domain="persistence",
        prompt="Write an atomic temp-file + fsync + replace JSON ledger updater.",
        max_tokens=3600,
        max_calls=6,
        best_of_n=3,
        difficulty="easy",
    ),
    HoldoutCluster(
        cluster_id="c04",
        name="worktree_lease_expiry",
        domain="concurrency",
        prompt="Expire stale git worktree leases without clobbering active PIDs.",
        max_tokens=4800,
        max_calls=8,
        best_of_n=4,
        difficulty="hard",
    ),
    HoldoutCluster(
        cluster_id="c05",
        name="smartscript_dag_topo",
        domain="smartscripts",
        prompt="Topologically sort SmartScript v2 DAG nodes and reject cycles.",
        max_tokens=4000,
        max_calls=6,
        best_of_n=3,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c06",
        name="redaction_secret_scrub",
        domain="security",
        prompt="Scrub API tokens and local user paths from receipt payloads.",
        max_tokens=3600,
        max_calls=6,
        best_of_n=3,
        difficulty="easy",
    ),
    HoldoutCluster(
        cluster_id="c07",
        name="shift_handoff_lossless",
        domain="continuity",
        prompt="Serialize and restore active shift state across compaction boundaries.",
        max_tokens=4800,
        max_calls=8,
        best_of_n=4,
        difficulty="hard",
    ),
    HoldoutCluster(
        cluster_id="c08",
        name="cli_flag_contract",
        domain="cli",
        prompt="Add strict argparse validation with deterministic JSON error output.",
        max_tokens=3600,
        max_calls=6,
        best_of_n=3,
        difficulty="easy",
    ),
    HoldoutCluster(
        cluster_id="c09",
        name="e_value_drift_monitor",
        domain="statistics",
        prompt="Detect sequential regression via anytime-valid paired e-values.",
        max_tokens=4800,
        max_calls=8,
        best_of_n=4,
        difficulty="hard",
    ),
    HoldoutCluster(
        cluster_id="c10",
        name="subagent_receipt_verify",
        domain="verification",
        prompt="Validate DONE.json schema, SHA-256 digests, and disjoint paths.",
        max_tokens=4000,
        max_calls=8,
        best_of_n=4,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c11",
        name="mcp_schema_registry",
        domain="mcp",
        prompt="Auto-discover cell command specs without hardcoded central registries.",
        max_tokens=4000,
        max_calls=6,
        best_of_n=3,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c12",
        name="rate_limit_backoff",
        domain="resilience",
        prompt="Respect Retry-After headers with bounded jittered exponential backoff.",
        max_tokens=4000,
        max_calls=6,
        best_of_n=3,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c13",
        name="blood_effect_checker",
        domain="compiler",
        prompt="Verify unhandled effect diagnostics across nested Blood handlers.",
        max_tokens=5200,
        max_calls=10,
        best_of_n=5,
        difficulty="hard",
    ),
    HoldoutCluster(
        cluster_id="c14",
        name="diff_scope_enforcer",
        domain="safety",
        prompt="Reject PR diffs touching files outside assigned owned_globs.",
        max_tokens=3600,
        max_calls=6,
        best_of_n=3,
        difficulty="easy",
    ),
    HoldoutCluster(
        cluster_id="c15",
        name="wheel_clean_import",
        domain="packaging",
        prompt="Ensure package imports cleanly under PYTHONPATH='' outside repo root.",
        max_tokens=4000,
        max_calls=8,
        best_of_n=4,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c16",
        name="release_train_disjoint",
        domain="ci_cd",
        prompt="Select maximal disjoint green PR batch for stream-merge train.",
        max_tokens=4800,
        max_calls=8,
        best_of_n=4,
        difficulty="hard",
    ),
    HoldoutCluster(
        cluster_id="c17",
        name="cone_memory_recall",
        domain="memory",
        prompt="Rank repo-scoped scars by exact path prefix and recency decay.",
        max_tokens=4000,
        max_calls=6,
        best_of_n=3,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c18",
        name="smartscript_replay_diff",
        domain="smartscripts",
        prompt="Shadow-verify compiled SmartScript output against recorded baseline.",
        max_tokens=4800,
        max_calls=8,
        best_of_n=4,
        difficulty="hard",
    ),
    HoldoutCluster(
        cluster_id="c19",
        name="cross_platform_path_norm",
        domain="portability",
        prompt="Normalize Windows and POSIX paths deterministically for cache keys.",
        max_tokens=3600,
        max_calls=6,
        best_of_n=3,
        difficulty="easy",
    ),
    HoldoutCluster(
        cluster_id="c20",
        name="anti_theater_test_audit",
        domain="verification",
        prompt="Flag mock-tautology tests that never assert observable behavior.",
        max_tokens=4400,
        max_calls=8,
        best_of_n=4,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c21",
        name="board_subissue_sync",
        domain="ops",
        prompt="Reconcile parent epic status from native sub-issue state transitions.",
        max_tokens=4000,
        max_calls=6,
        best_of_n=3,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c22",
        name="budget_parity_accounting",
        domain="evaluation",
        prompt="Verify matched token and call budgets across paired evaluation arms.",
        max_tokens=4000,
        max_calls=6,
        best_of_n=3,
        difficulty="medium",
    ),
    HoldoutCluster(
        cluster_id="c23",
        name="dead_code_exorcism",
        domain="maintenance",
        prompt="Archive superseded compatibility shims with zero caller regressions.",
        max_tokens=4800,
        max_calls=8,
        best_of_n=4,
        difficulty="hard",
    ),
    HoldoutCluster(
        cluster_id="c24",
        name="sealed_receipt_tamper",
        domain="security",
        prompt="Detect single-byte tampering in SHA-256 sealed evaluation reports.",
        max_tokens=3600,
        max_calls=6,
        best_of_n=3,
        difficulty="easy",
    ),
)


@dataclass(frozen=True)
class ArmExecutionOutcome:
    """Normalized execution result for a single arm on one cluster."""

    passed: bool
    tokens_used: int
    calls_used: int
    latency_ms: float
    output_digest: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "tokens_used": self.tokens_used,
            "calls_used": self.calls_used,
            "latency_ms": self.latency_ms,
            "output_digest": self.output_digest,
            "error": self.error,
        }


@dataclass(frozen=True)
class ClusterEvaluationReceipt:
    """Paired SHA-256 receipt for treatment vs baseline on one cluster."""

    cluster_id: str
    domain: str
    treatment: ArmExecutionOutcome
    baseline: ArmExecutionOutcome
    budget_parity_ok: bool
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "domain": self.domain,
            "treatment": self.treatment.to_dict(),
            "baseline": self.baseline.to_dict(),
            "budget_parity_ok": self.budget_parity_ok,
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class Crucible24Report:
    """Sealed report produced by ``Crucible24Runner``."""

    schema_version: str
    execution_mode: str
    receipt_kind: str
    is_dry_run: bool
    live_verified: bool
    verdict: str
    verdict_reason: str
    simulated_signal: str | None
    e_value_win: float
    e_value_loss: float
    e_value_threshold: float
    alpha: float
    wilson_treatment: WilsonInterval
    wilson_baseline: WilsonInterval
    clusters_evaluated: int
    budget_parity_ok: bool
    prune_overhead: bool
    report_sha256: str
    cluster_results: tuple[ClusterEvaluationReceipt, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "execution_mode": self.execution_mode,
            "receipt_kind": self.receipt_kind,
            "is_dry_run": self.is_dry_run,
            "live_verified": self.live_verified,
            "verdict": self.verdict,
            "verdict_reason": self.verdict_reason,
            "simulated_signal": self.simulated_signal,
            "e_value_win": self.e_value_win,
            "e_value_loss": self.e_value_loss,
            "e_value_threshold": self.e_value_threshold,
            "alpha": self.alpha,
            "wilson_treatment": self.wilson_treatment.to_dict(),
            "wilson_baseline": self.wilson_baseline.to_dict(),
            "clusters_evaluated": self.clusters_evaluated,
            "budget_parity_ok": self.budget_parity_ok,
            "prune_overhead": self.prune_overhead,
            "report_sha256": self.report_sha256,
            "cluster_results": [item.to_dict() for item in self.cluster_results],
        }

    def save_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return target


def _normalize_outcome(raw: ArmExecutionOutcome | Mapping[str, Any]) -> ArmExecutionOutcome:
    if isinstance(raw, ArmExecutionOutcome):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"Expected ArmExecutionOutcome or Mapping, got {type(raw).__name__}"
        )
    return ArmExecutionOutcome(
        passed=bool(raw["passed"]),
        tokens_used=int(raw["tokens_used"]),
        calls_used=int(raw["calls_used"]),
        latency_ms=float(raw["latency_ms"]),
        output_digest=str(raw.get("output_digest", "")),
        error=None if raw.get("error") is None else str(raw["error"]),
    )


def _check_budget_parity(
    cluster: HoldoutCluster,
    treatment: ArmExecutionOutcome,
    baseline: ArmExecutionOutcome,
) -> bool:
    return (
        0 <= treatment.tokens_used <= cluster.max_tokens
        and 0 <= baseline.tokens_used <= cluster.max_tokens
        and 0 <= treatment.calls_used <= cluster.max_calls
        and 0 <= baseline.calls_used <= cluster.max_calls
    )


def _build_cluster_receipt(
    cluster: HoldoutCluster,
    treatment: ArmExecutionOutcome,
    baseline: ArmExecutionOutcome,
    *,
    execution_mode: str,
) -> ClusterEvaluationReceipt:
    budget_parity_ok = _check_budget_parity(cluster, treatment, baseline)
    receipt_body = {
        "execution_mode": execution_mode,
        "cluster_id": cluster.cluster_id,
        "domain": cluster.domain,
        "max_tokens": cluster.max_tokens,
        "max_calls": cluster.max_calls,
        "treatment": treatment.to_dict(),
        "baseline": baseline.to_dict(),
        "budget_parity_ok": budget_parity_ok,
    }
    return ClusterEvaluationReceipt(
        cluster_id=cluster.cluster_id,
        domain=cluster.domain,
        treatment=treatment,
        baseline=baseline,
        budget_parity_ok=budget_parity_ok,
        receipt_sha256=_sha256_hex(receipt_body),
    )


class Crucible24Runner:
    """Runner for honest 24-cluster FOOM Crucible evaluations."""

    def __init__(
        self,
        clusters: Sequence[HoldoutCluster] = DEFAULT_24_CLUSTERS,
        *,
        alpha: float = DEFAULT_ALPHA,
        p_alt: float = 0.75,
        z: float = DEFAULT_Z_95,
    ) -> None:
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {alpha}")
        if not (0.5 < p_alt < 1.0):
            raise ValueError(f"p_alt must be in (0.5, 1), got {p_alt}")
        if z <= 0.0:
            raise ValueError(f"z must be > 0, got {z}")
        self.clusters: tuple[HoldoutCluster, ...] = tuple(clusters)
        self.alpha = float(alpha)
        self.p_alt = float(p_alt)
        self.z = float(z)

    def _assemble_report(
        self,
        cluster_results: tuple[ClusterEvaluationReceipt, ...],
        *,
        execution_mode: str,
        receipt_kind: str,
    ) -> Crucible24Report:
        treatment_outcomes = [item.treatment.passed for item in cluster_results]
        baseline_outcomes = [item.baseline.passed for item in cluster_results]
        total = len(cluster_results)
        w_treatment = wilson_interval(sum(treatment_outcomes), total, z=self.z)
        w_baseline = wilson_interval(sum(baseline_outcomes), total, z=self.z)
        e_values = compute_sequential_e_values(
            treatment_outcomes,
            baseline_outcomes,
            alpha=self.alpha,
            p_alt=self.p_alt,
        )
        budget_parity_ok = all(item.budget_parity_ok for item in cluster_results)
        verdict = evaluate_crucible_verdict(
            execution_mode=execution_mode,
            budget_parity_ok=budget_parity_ok,
            wilson_treatment=w_treatment,
            wilson_baseline=w_baseline,
            e_values=e_values,
        )
        report_body = {
            "schema_version": CRUCIBLE_24_SCHEMA_VERSION,
            "execution_mode": execution_mode,
            "receipt_kind": receipt_kind,
            "is_dry_run": verdict.is_dry_run,
            "live_verified": verdict.live_verified,
            "verdict": verdict.verdict,
            "verdict_reason": verdict.reason,
            "simulated_signal": verdict.simulated_signal,
            "e_value_win": e_values.e_value_win,
            "e_value_loss": e_values.e_value_loss,
            "e_value_threshold": e_values.threshold,
            "alpha": self.alpha,
            "wilson_treatment": w_treatment.to_dict(),
            "wilson_baseline": w_baseline.to_dict(),
            "clusters_evaluated": total,
            "budget_parity_ok": budget_parity_ok,
            "prune_overhead": verdict.prune_overhead,
            "cluster_results": [item.to_dict() for item in cluster_results],
        }
        return Crucible24Report(
            schema_version=CRUCIBLE_24_SCHEMA_VERSION,
            execution_mode=execution_mode,
            receipt_kind=receipt_kind,
            is_dry_run=verdict.is_dry_run,
            live_verified=verdict.live_verified,
            verdict=verdict.verdict,
            verdict_reason=verdict.reason,
            simulated_signal=verdict.simulated_signal,
            e_value_win=e_values.e_value_win,
            e_value_loss=e_values.e_value_loss,
            e_value_threshold=e_values.threshold,
            alpha=self.alpha,
            wilson_treatment=w_treatment,
            wilson_baseline=w_baseline,
            clusters_evaluated=total,
            budget_parity_ok=budget_parity_ok,
            prune_overhead=verdict.prune_overhead,
            report_sha256=_sha256_hex(report_body),
            cluster_results=cluster_results,
        )

    def run_dry_run(
        self,
        *,
        seed: int = 42,
        treatment_win_prob: float = 0.75,
        baseline_win_prob: float = 0.50,
    ) -> Crucible24Report:
        """Run a deterministic synthetic simulation that never claims live verification."""
        if not (0.0 <= treatment_win_prob <= 1.0):
            raise ValueError(
                f"treatment_win_prob must be in [0, 1], got {treatment_win_prob}"
            )
        if not (0.0 <= baseline_win_prob <= 1.0):
            raise ValueError(
                f"baseline_win_prob must be in [0, 1], got {baseline_win_prob}"
            )
        rng = random.Random(seed)
        results: list[ClusterEvaluationReceipt] = []
        for cluster in self.clusters:
            t_passed = rng.random() < treatment_win_prob
            b_passed = rng.random() < baseline_win_prob
            t_tokens = rng.randint(cluster.max_tokens // 2, cluster.max_tokens)
            b_tokens = rng.randint(cluster.max_tokens // 2, cluster.max_tokens)
            t_calls = rng.randint(1, cluster.max_calls)
            b_calls = rng.randint(1, cluster.max_calls)
            treatment = ArmExecutionOutcome(
                passed=t_passed,
                tokens_used=t_tokens,
                calls_used=t_calls,
                latency_ms=round(rng.uniform(25.0, 250.0), 2),
                output_digest=hashlib.sha256(
                    f"dry_run:treatment:{seed}:{cluster.cluster_id}:{t_passed}".encode()
                ).hexdigest(),
            )
            baseline = ArmExecutionOutcome(
                passed=b_passed,
                tokens_used=b_tokens,
                calls_used=b_calls,
                latency_ms=round(rng.uniform(25.0, 250.0), 2),
                output_digest=hashlib.sha256(
                    f"dry_run:baseline:{seed}:{cluster.cluster_id}:{b_passed}".encode()
                ).hexdigest(),
            )
            results.append(
                _build_cluster_receipt(
                    cluster,
                    treatment,
                    baseline,
                    execution_mode="dry_run",
                )
            )
        return self._assemble_report(
            tuple(results),
            execution_mode="dry_run",
            receipt_kind="synthetic_dry_run",
        )

    def run_live(
        self,
        treatment_fn: Callable[[HoldoutCluster], ArmExecutionOutcome | Mapping[str, Any]],
        baseline_fn: Callable[[HoldoutCluster], ArmExecutionOutcome | Mapping[str, Any]],
    ) -> Crucible24Report:
        """Execute real pluggable arm callables with matched-budget enforcement."""
        results: list[ClusterEvaluationReceipt] = []
        for cluster in self.clusters:
            treatment = _normalize_outcome(treatment_fn(cluster))
            baseline = _normalize_outcome(baseline_fn(cluster))
            results.append(
                _build_cluster_receipt(
                    cluster,
                    treatment,
                    baseline,
                    execution_mode="live",
                )
            )
        return self._assemble_report(
            tuple(results),
            execution_mode="live",
            receipt_kind="live_holdout",
        )
