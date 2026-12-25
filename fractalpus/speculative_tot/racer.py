"""Speculative Multi-Branch Tree-of-Thoughts (ToT) Coding Race with Early E-Value Pruning.

Implements anytime-valid sequential dominance testing using Online Newton Step (ONS)
Betting-Martingale E-Processes (Ville's inequality) to prune strictly dominated
candidate branches early without p-hacking or Type-I error inflation.

References:
- Ramdas & Wang (2024), *Hypothesis Testing with E-values* (arXiv:2410.23614)
- Waudby-Smith & Ramdas (2024), *Estimating means of bounded random variables by betting*
- Yamada et al. (2025), *The AI Scientist-v2* (arXiv:2504.08066)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
import json
import math
import os
from pathlib import Path
import subprocess
import time
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.jev_adapter import ask_pack

_ONS_STEP_COEFF: float = 2.0 / (2.0 - math.log(3.0))


def merge_e_values(
    e_values: Sequence[float],
    weights: Sequence[float] | None = None,
) -> float:
    """Combine multiple e-values via weighted arithmetic mean (valid under arbitrary dependence).

    If each E_k is a valid e-value (E[E_k] <= 1 under H_0), then for any non-negative
    weights summing to 1, sum_k w_k E_k is a valid e-value regardless of correlation.
    """
    if not e_values:
        return 1.0
    if weights is None:
        w = [1.0 / len(e_values)] * len(e_values)
    else:
        if len(weights) != len(e_values):
            raise ValueError("weights and e_values must have the same length")
        total = float(sum(weights))
        if total <= 0.0:
            raise ValueError("weights must sum to a positive value")
        if any(weight < 0.0 for weight in weights):
            raise ValueError("weights must be non-negative")
        w = [float(weight) / total for weight in weights]
    return float(sum(weight * float(ev) for weight, ev in zip(w, e_values)))


class BettingMartingaleEProcess:
    """Anytime-valid ONS Betting-Martingale E-Process for bounded observations.

    For paired differences d_t = X_{A,t} - X_{B,t} in [-1, 1] (or single-stream
    observations X_t in [0, 1]), tests H_0: E[d_t] <= mu0 vs H_1: E[d_t] > mu0
    using predictable Online Newton Step (ONS) betting fractions lambda_t:

        E_t = prod_{i=1}^t (1 + lambda_i * (d_i - mu0))

    Because lambda_i is F_{i-1}-measurable and bounded so 1 + lambda_i * (d_i - mu0) >= 0,
    (E_t) is a nonnegative supermartingale under H_0 with E_0 = 1. By Ville's inequality,
    P(exists t >= 1: E_t >= 1/alpha) <= alpha at arbitrary stopping times.
    """

    def __init__(
        self,
        mu0: float = 0.0,
        alpha: float = 0.05,
        *,
        min_steps: int = 2,
        max_bet: float = 0.9,
        two_sided: bool = False,
    ) -> None:
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
        if min_steps < 1:
            raise ValueError(f"min_steps must be >= 1, got {min_steps!r}")
        if not (0.0 < max_bet < 1.0):
            raise ValueError(f"max_bet must be in (0, 1), got {max_bet!r}")

        self.mu0: float = float(mu0)
        self.alpha: float = float(alpha)
        self.min_steps: int = int(min_steps)
        self.two_sided: bool = bool(two_sided)

        # Ensure 1 + lambda * (d - mu0) > 0 for all d in [-1, 1].
        max_neg_dev = max(1.0, abs(-1.0 - self.mu0))
        safe_upper = min(float(max_bet), 0.9 / max_neg_dev)
        self._lambda_max: float = safe_upper
        self._lambda_min: float = -safe_upper if self.two_sided else 0.0

        self._lambda: float = 0.0
        self._ons_a: float = 1.0
        self._log_e: float = 0.0
        self._steps: int = 0
        self._history: list[float] = []

    @property
    def threshold(self) -> float:
        return 1.0 / self.alpha

    @property
    def log_e_value(self) -> float:
        return self._log_e

    @property
    def e_value(self) -> float:
        if self._log_e > 700.0:
            return math.exp(700.0)
        return math.exp(self._log_e)

    @property
    def steps(self) -> int:
        return self._steps

    @property
    def lambda_current(self) -> float:
        return self._lambda

    @property
    def history(self) -> list[float]:
        return list(self._history)

    @property
    def is_rejected(self) -> bool:
        return self._steps >= self.min_steps and self.e_value >= self.threshold

    def update(self, obs: float) -> float:
        """Ingest one bounded observation d_t in [-1, 1] and return updated E_t."""
        clamped = max(-1.0, min(1.0, float(obs)))
        centered = clamped - self.mu0

        factor = 1.0 + self._lambda * centered
        if factor <= 1e-12:
            factor = 1e-12
        self._log_e += math.log(factor)
        self._steps += 1

        # Online Newton Step update for lambda_{t+1} (predictable for next step).
        grad = centered / factor
        z = -grad
        self._ons_a += z * z
        next_lambda = self._lambda + (_ONS_STEP_COEFF * grad / self._ons_a)
        self._lambda = max(self._lambda_min, min(self._lambda_max, next_lambda))

        ev = self.e_value
        self._history.append(ev)
        return ev


class MultiMetricEProcess:
    """Combines multiple named BettingMartingaleEProcess instances via arithmetic-mean e-merging."""

    def __init__(
        self,
        metric_weights: Mapping[str, float] | None = None,
        *,
        mu0: float = 0.0,
        alpha: float = 0.05,
        min_steps: int = 2,
    ) -> None:
        self.mu0 = float(mu0)
        self.alpha = float(alpha)
        self.min_steps = int(min_steps)
        self._weights: dict[str, float] = (
            {str(k): float(v) for k, v in metric_weights.items()}
            if metric_weights
            else {}
        )
        self._processes: dict[str, BettingMartingaleEProcess] = {
            name: BettingMartingaleEProcess(
                mu0=self.mu0,
                alpha=self.alpha,
                min_steps=self.min_steps,
            )
            for name in self._weights
        }
        self._steps: int = 0

    def _ensure_metric(self, name: str) -> BettingMartingaleEProcess:
        if name not in self._processes:
            self._processes[name] = BettingMartingaleEProcess(
                mu0=self.mu0,
                alpha=self.alpha,
                min_steps=self.min_steps,
            )
            self._weights.setdefault(name, 1.0)
        return self._processes[name]

    def update(self, observations: Mapping[str, float]) -> float:
        """Update per-metric e-processes and return the merged e-value."""
        if not observations:
            return self.e_value
        for name, value in observations.items():
            self._ensure_metric(str(name)).update(float(value))
        self._steps += 1
        return self.e_value

    @property
    def e_value(self) -> float:
        if not self._processes:
            return 1.0
        names = list(self._processes.keys())
        evs = [self._processes[n].e_value for n in names]
        ws = [self._weights.get(n, 1.0) for n in names]
        return merge_e_values(evs, ws)

    @property
    def steps(self) -> int:
        return self._steps

    @property
    def threshold(self) -> float:
        return 1.0 / self.alpha

    @property
    def is_rejected(self) -> bool:
        return self._steps >= self.min_steps and self.e_value >= self.threshold

    @property
    def metric_e_values(self) -> dict[str, float]:
        return {name: proc.e_value for name, proc in self._processes.items()}


@dataclass
class VerificationProbe:
    """Single incremental verification probe for a candidate branch."""

    name: str
    kind: str = "callable"  # "callable" | "command"
    fn: Callable[[BranchCandidate, int], float | dict[str, float]] | None = None
    command: list[str] | str | None = None
    timeout_s: float = 30.0
    weight: float = 1.0
    metric: str = "score"


@dataclass
class BranchCandidate:
    """Architectural candidate branch competing in a speculative ToT coding race."""

    branch_id: str
    label: str
    worktree_path: Path | None = None
    git_branch: str | None = None
    probes: list[VerificationProbe] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class PrunedBranchInfo:
    """Record of a branch pruned early by an anytime-valid e-process."""

    branch_id: str
    label: str
    pruned_at_step: int
    e_value: float
    dominated_by: str
    probes_executed: int
    probes_saved: int


@dataclass
class BranchTrajectory:
    """Observed verification trajectory for a single candidate branch."""

    branch_id: str
    label: str
    scores: list[float] = field(default_factory=list)
    metric_scores: dict[str, list[float]] = field(default_factory=dict)
    probes_executed: int = 0
    probes_total: int = 0
    pruned: bool = False
    mean_score: float = 0.0
    jev_score: float | None = None


@dataclass
class RaceResult:
    """Structured outcome of a SpeculativeToTRacer run."""

    winner_id: str | None
    winner_label: str | None
    pruned_branches: list[PrunedBranchInfo]
    surviving_branches: list[str]
    compute_saved_fraction: float
    total_probes_planned: int
    total_probes_executed: int
    trajectories: dict[str, BranchTrajectory]
    alpha: float
    min_steps: int
    scoring_mode: str
    jev_model: str = HOSTED_JEV_MODEL_ID
    jev_pricing_basis: str = HOSTED_JEV_PRICING_BASIS
    jev_estimated_cost_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _run_command_probe(
    candidate: BranchCandidate,
    probe: VerificationProbe,
) -> dict[str, float]:
    """Execute a real subprocess verification probe in the candidate's worktree."""
    if probe.command is None:
        raise ValueError(f"Command probe {probe.name!r} has no command configured")
    cwd = str(candidate.worktree_path) if candidate.worktree_path is not None else None
    use_shell = isinstance(probe.command, str)
    start = time.monotonic()
    try:
        proc = subprocess.run(
            probe.command,
            cwd=cwd,
            shell=use_shell,
            capture_output=True,
            text=True,
            timeout=probe.timeout_s,
            check=False,
        )
        elapsed_s = time.monotonic() - start
    except subprocess.TimeoutExpired:
        return {probe.metric: 0.0}

    # If stdout is a JSON object with explicit score or metrics, honor it.
    stdout = (proc.stdout or "").strip()
    if stdout.startswith("{") and stdout.endswith("}"):
        try:
            payload = json.loads(stdout)
            if isinstance(payload, dict):
                if isinstance(payload.get("metrics"), dict):
                    return {
                        str(k): _clamp01(float(v))
                        for k, v in payload["metrics"].items()
                    }
                if "score" in payload:
                    return {probe.metric: _clamp01(float(payload["score"]))}
        except (ValueError, TypeError):
            pass

    score = 1.0 if proc.returncode == 0 else 0.0
    # Subtle latency tie-break only when requested via metric name "latency"
    if probe.metric == "latency":
        score = _clamp01(1.0 / (1.0 + elapsed_s))
    return {probe.metric: score}


def _execute_probe(
    candidate: BranchCandidate,
    probe: VerificationProbe,
    step: int,
) -> dict[str, float]:
    if probe.kind == "command":
        return _run_command_probe(candidate, probe)
    if probe.fn is None:
        raise ValueError(f"Callable probe {probe.name!r} has no fn configured")
    raw = probe.fn(candidate, step)
    if isinstance(raw, Mapping):
        return {str(k): _clamp01(float(v)) for k, v in raw.items()}
    return {probe.metric: _clamp01(float(raw))}


class SpeculativeToTRacer:
    """Speculative Multi-Branch Tree-of-Thoughts Coding Race Engine.

    Executes incremental verification probes across K candidate branches in parallel
    and prunes statistically dominated branches early using pairwise ONS
    Betting-Martingale E-Processes.
    """

    def __init__(
        self,
        *,
        alpha: float = 0.05,
        min_steps: int = 2,
        use_jev: bool = True,
        metric_weights: Mapping[str, float] | None = None,
        max_workers: int | None = None,
        stop_on_single_survivor: bool = False,
    ) -> None:
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
        if min_steps < 1:
            raise ValueError(f"min_steps must be >= 1, got {min_steps!r}")
        self.alpha = float(alpha)
        self.min_steps = int(min_steps)
        self.use_jev = bool(use_jev)
        self.metric_weights = dict(metric_weights) if metric_weights else None
        self.max_workers = max_workers
        self.stop_on_single_survivor = bool(stop_on_single_survivor)

    def _score_survivors_with_jev(
        self,
        survivors: list[BranchCandidate],
        trajectories: dict[str, BranchTrajectory],
    ) -> tuple[str, float | None, dict[str, float]]:
        """Optionally score surviving branches with hosted jev-1.16.0; clean fallback if unconfigured."""
        api_key = os.environ.get("JEV_API_KEY", "").strip()
        if not self.use_jev or not api_key or len(survivors) < 2:
            return "deterministic_fallback", None, {}

        state = {
            "task": "speculative_tot_tiebreak",
            "candidates": [
                {
                    "branch_id": c.branch_id,
                    "label": c.label,
                    "mean_score": trajectories[c.branch_id].mean_score,
                    "probes_executed": trajectories[c.branch_id].probes_executed,
                    "metadata": c.metadata,
                }
                for c in survivors
            ],
        }
        questions = [
            {
                "id": f"quality_{c.branch_id}",
                "type": "noul",
                "instructions": (
                    f"Is candidate branch '{c.branch_id}' ({c.label}) the strongest "
                    "architectural solution among the surviving candidates?"
                ),
            }
            for c in survivors
        ]
        try:
            decision = ask_pack(
                state,
                questions,
                model=HOSTED_JEV_MODEL_ID,
                caller_scope="fractalpus.speculative_tot.racer",
                emit_receipt=True,
            )
            if getattr(decision, "status", None) != "ok":
                return "deterministic_fallback", None, {}
            answers = getattr(decision, "answers", None) or {}
            scores: dict[str, float] = {}
            for c in survivors:
                ans = answers.get(f"quality_{c.branch_id}")
                if isinstance(ans, Mapping) and "probability" in ans:
                    scores[c.branch_id] = _clamp01(float(ans["probability"]))
                elif isinstance(ans, (int, float)):
                    scores[c.branch_id] = _clamp01(float(ans))
            est_cost = estimate_hosted_jev_cost_usd(
                getattr(decision, "input_tokens", None),
                getattr(decision, "output_tokens", None),
            )
            if scores:
                return "hosted_jev", est_cost, scores
        except Exception:
            pass
        return "deterministic_fallback", None, {}

    def race(self, candidates: Sequence[BranchCandidate]) -> RaceResult:
        """Run a speculative multi-branch race with anytime-valid early e-value pruning."""
        cand_list = list(candidates)
        if not cand_list:
            return RaceResult(
                winner_id=None,
                winner_label=None,
                pruned_branches=[],
                surviving_branches=[],
                compute_saved_fraction=0.0,
                total_probes_planned=0,
                total_probes_executed=0,
                trajectories={},
                alpha=self.alpha,
                min_steps=self.min_steps,
                scoring_mode="deterministic_fallback",
            )

        by_id: dict[str, BranchCandidate] = {c.branch_id: c for c in cand_list}
        trajectories: dict[str, BranchTrajectory] = {
            c.branch_id: BranchTrajectory(
                branch_id=c.branch_id,
                label=c.label,
                probes_total=len(c.probes),
            )
            for c in cand_list
        }

        # Pairwise MultiMetricEProcess for every ordered pair (A, B) testing A > B.
        pairwise: dict[tuple[str, str], MultiMetricEProcess] = {}
        for a in cand_list:
            for b in cand_list:
                if a.branch_id != b.branch_id:
                    pairwise[(a.branch_id, b.branch_id)] = MultiMetricEProcess(
                        metric_weights=self.metric_weights,
                        mu0=0.0,
                        alpha=self.alpha,
                        min_steps=self.min_steps,
                    )

        active_ids: list[str] = [c.branch_id for c in cand_list]
        pruned_infos: list[PrunedBranchInfo] = []
        max_stages = max((len(c.probes) for c in cand_list), default=0)
        pool_workers = (
            self.max_workers if self.max_workers is not None else max(1, len(cand_list))
        )

        with ThreadPoolExecutor(max_workers=pool_workers) as executor:
            for step in range(max_stages):
                if self.stop_on_single_survivor and len(active_ids) <= 1:
                    break

                # Submit probes for all active candidates that have a probe at this stage.
                futures = {}
                for cid in active_ids:
                    cand = by_id[cid]
                    if step < len(cand.probes):
                        probe = cand.probes[step]
                        fut = executor.submit(_execute_probe, cand, probe, step)
                        futures[fut] = cid

                if not futures:
                    break

                stage_metrics: dict[str, dict[str, float]] = {}
                for fut in as_completed(futures):
                    cid = futures[fut]
                    metrics = fut.result()
                    stage_metrics[cid] = metrics
                    traj = trajectories[cid]
                    traj.probes_executed += 1
                    scalar = sum(metrics.values()) / max(1, len(metrics))
                    traj.scores.append(scalar)
                    for m_name, m_val in metrics.items():
                        traj.metric_scores.setdefault(m_name, []).append(m_val)

                # Update pairwise e-processes and prune any dominated branches.
                newly_pruned: dict[str, PrunedBranchInfo] = {}
                for a_id in active_ids:
                    if a_id not in stage_metrics:
                        continue
                    for b_id in active_ids:
                        if a_id == b_id or b_id not in stage_metrics or b_id in newly_pruned:
                            continue
                        m_a = stage_metrics[a_id]
                        m_b = stage_metrics[b_id]
                        shared_keys = set(m_a.keys()) & set(m_b.keys())
                        if shared_keys:
                            diffs = {k: m_a[k] - m_b[k] for k in shared_keys}
                        else:
                            sa = sum(m_a.values()) / max(1, len(m_a))
                            sb = sum(m_b.values()) / max(1, len(m_b))
                            diffs = {"score": sa - sb}

                        proc = pairwise[(a_id, b_id)]
                        ev = proc.update(diffs)
                        if proc.is_rejected:
                            traj_b = trajectories[b_id]
                            traj_b.pruned = True
                            probes_saved = max(0, traj_b.probes_total - traj_b.probes_executed)
                            newly_pruned[b_id] = PrunedBranchInfo(
                                branch_id=b_id,
                                label=by_id[b_id].label,
                                pruned_at_step=step + 1,
                                e_value=ev,
                                dominated_by=a_id,
                                probes_executed=traj_b.probes_executed,
                                probes_saved=probes_saved,
                            )

                if newly_pruned:
                    for b_id, info in newly_pruned.items():
                        pruned_infos.append(info)
                    active_ids = [cid for cid in active_ids if cid not in newly_pruned]

        # Finalize mean scores
        for traj in trajectories.values():
            traj.mean_score = (
                sum(traj.scores) / len(traj.scores) if traj.scores else 0.0
            )

        survivor_cands = [by_id[cid] for cid in active_ids]
        scoring_mode, jev_cost, jev_scores = self._score_survivors_with_jev(
            survivor_cands, trajectories
        )
        for cid, j_score in jev_scores.items():
            trajectories[cid].jev_score = j_score

        # Select winner among surviving branches
        winner_id: str | None = None
        if active_ids:
            def _rank_key(cid: str) -> tuple[float, float, str]:
                t = trajectories[cid]
                combined = (
                    0.7 * t.mean_score + 0.3 * t.jev_score
                    if t.jev_score is not None
                    else t.mean_score
                )
                return (combined, t.mean_score, cid)

            winner_id = max(active_ids, key=_rank_key)

        total_planned = sum(t.probes_total for t in trajectories.values())
        total_executed = sum(t.probes_executed for t in trajectories.values())
        saved_fraction = (
            max(0.0, (total_planned - total_executed) / total_planned)
            if total_planned > 0
            else 0.0
        )

        return RaceResult(
            winner_id=winner_id,
            winner_label=by_id[winner_id].label if winner_id else None,
            pruned_branches=pruned_infos,
            surviving_branches=list(active_ids),
            compute_saved_fraction=saved_fraction,
            total_probes_planned=total_planned,
            total_probes_executed=total_executed,
            trajectories=trajectories,
            alpha=self.alpha,
            min_steps=self.min_steps,
            scoring_mode=scoring_mode,
            jev_model=HOSTED_JEV_MODEL_ID,
            jev_pricing_basis=HOSTED_JEV_PRICING_BASIS,
            jev_estimated_cost_usd=jev_cost,
        )
