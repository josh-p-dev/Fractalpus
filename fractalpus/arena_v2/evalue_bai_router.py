"""Anytime-Valid E-Value Best-Arm Identification (BAI) Router (Arena v2).

Pure Python 3.10+ standard library statistical routing engine providing:

1. ``PairwiseGRAPAEProcess``: grid-partitioned composite betting supermartingale
   for ``H0_{i,j}: mu_i <= mu_j`` on bounded rewards ``r in [0, 1]`` with
   strictly ``F_{t-1}``-predictable GRAPA betting fractions.
2. ``PageHinkleyShiftMonitor``: per-arm downward-drift detector triggering
   non-stationary epoch reopen with immutable audit preservation.
3. ``EValueBAIRouter``: anytime-valid best-arm identification router with
   cost-weighted Neyman / D-tracking allocation, dynamic arm registration
   (open ``kind: str``), atomic JSON checkpointing, and fail-open capability
   ledger emission.
4. ``run_bai_benchmark`` and ``verify_f8_invariants``: deterministic pure-stdlib
   benchmark and invariant verifier comparing BAI against uniform round-robin
   allocation under the exact same anytime-valid stopping criterion.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import tempfile
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_DELTA = 0.05
DEFAULT_NUM_GRID_BINS = 40
ORGAN_ID = "fractalpus.arena_v2.evalue_bai_router"

__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_DELTA",
    "DEFAULT_NUM_GRID_BINS",
    "ORGAN_ID",
    "ArmSpec",
    "ArmStats",
    "PairwiseEProcessState",
    "EpochSnapshot",
    "ShiftReopenReceiptV1",
    "SelectionDecision",
    "ObservationReceipt",
    "BenchmarkResult",
    "PairwiseGRAPAEProcess",
    "PageHinkleyShiftMonitor",
    "EValueBAIRouter",
    "run_bai_benchmark",
    "verify_f8_invariants",
]

_LOG_EXP_CAP = 700.0
_PRIOR_V = 0.08
_PRIOR_N = 1.0
_LAM_MAX_CAP = 4.0
_BET_SAFETY_FACTOR = 0.75
_RECENT_EWMA_ALPHA = 0.25
_MIN_ALLOC_VAR = 0.04


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _validate_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _validate_reward(value: Any) -> float:
    r = _validate_finite_float("reward", value)
    if not (0.0 <= r <= 1.0):
        raise ValueError(f"reward must be in [0, 1], got {value!r}")
    return r


def _validate_delta(delta: Any) -> float:
    d = _validate_finite_float("delta", delta)
    if not (0.0 < d < 1.0):
        raise ValueError(f"delta must be in (0, 1), got {delta!r}")
    return d


def _validate_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _validate_non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _emit_organ_activation(
    *,
    ops_dir: str | Path | None,
    detail: dict[str, Any],
    effective: bool = True,
) -> None:
    """Fail-open emitter calling ``record_organ_activation`` when ops_dir is active."""
    eff_ops = ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    if not eff_ops:
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase="arena_v2.evalue_bai_router",
            invoked=True,
            effective=effective,
            provenance="live_execution",
            ops_dir=eff_ops,
            detail=detail,
        )
    except Exception:
        return


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArmSpec:
    """Open declarative specification for a candidate arm."""

    arm_id: str
    kind: str = "generic"
    unit_cost: float = 1.0
    expected_latency_ms: float = 100.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.arm_id, str) or not self.arm_id.strip():
            raise ValueError("arm_id must be a non-empty string")
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise ValueError("kind must be a non-empty string")
        cost = _validate_finite_float("unit_cost", self.unit_cost)
        if cost <= 0.0:
            raise ValueError(f"unit_cost must be > 0, got {self.unit_cost!r}")
        lat = _validate_finite_float("expected_latency_ms", self.expected_latency_ms)
        if lat < 0.0:
            raise ValueError(
                f"expected_latency_ms must be >= 0, got {self.expected_latency_ms!r}"
            )
        object.__setattr__(self, "unit_cost", cost)
        object.__setattr__(self, "expected_latency_ms", lat)
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "kind": self.kind,
            "unit_cost": self.unit_cost,
            "expected_latency_ms": self.expected_latency_ms,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ArmSpec:
        return cls(
            arm_id=str(data["arm_id"]),
            kind=str(data.get("kind", "generic")),
            unit_cost=float(data.get("unit_cost", 1.0)),
            expected_latency_ms=float(data.get("expected_latency_ms", 100.0)),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class ArmStats:
    """Mutable per-arm sufficient statistics for the active epoch."""

    arm_id: str
    pulls: int = 0
    reward_sum: float = 0.0
    reward_sq_sum: float = 0.0
    total_cost: float = 0.0
    total_latency_ms: float = 0.0
    empirical_mean: float = 0.0
    empirical_variance: float = 0.0
    active: bool = True
    eliminated_by: str | None = None
    eliminated_at_step: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "pulls": self.pulls,
            "reward_sum": self.reward_sum,
            "reward_sq_sum": self.reward_sq_sum,
            "total_cost": self.total_cost,
            "total_latency_ms": self.total_latency_ms,
            "empirical_mean": self.empirical_mean,
            "empirical_variance": self.empirical_variance,
            "active": self.active,
            "eliminated_by": self.eliminated_by,
            "eliminated_at_step": self.eliminated_at_step,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ArmStats:
        return cls(
            arm_id=str(data["arm_id"]),
            pulls=int(data.get("pulls", 0)),
            reward_sum=float(data.get("reward_sum", 0.0)),
            reward_sq_sum=float(data.get("reward_sq_sum", 0.0)),
            total_cost=float(data.get("total_cost", 0.0)),
            total_latency_ms=float(data.get("total_latency_ms", 0.0)),
            empirical_mean=float(data.get("empirical_mean", 0.0)),
            empirical_variance=float(data.get("empirical_variance", 0.0)),
            active=bool(data.get("active", True)),
            eliminated_by=(
                str(data["eliminated_by"])
                if data.get("eliminated_by") is not None
                else None
            ),
            eliminated_at_step=(
                int(data["eliminated_at_step"])
                if data.get("eliminated_at_step") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class PairwiseEProcessState:
    """Snapshot of one ordered pairwise e-process ``(winner_arm_id, loser_arm_id)``."""

    winner_arm_id: str
    loser_arm_id: str
    log_evalue: float
    threshold_log_evalue: float
    pulls_winner: int
    pulls_loser: int
    eliminated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "winner_arm_id": self.winner_arm_id,
            "loser_arm_id": self.loser_arm_id,
            "log_evalue": self.log_evalue,
            "threshold_log_evalue": self.threshold_log_evalue,
            "pulls_winner": self.pulls_winner,
            "pulls_loser": self.pulls_loser,
            "eliminated": self.eliminated,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PairwiseEProcessState:
        return cls(
            winner_arm_id=str(data["winner_arm_id"]),
            loser_arm_id=str(data["loser_arm_id"]),
            log_evalue=float(data["log_evalue"]),
            threshold_log_evalue=float(data["threshold_log_evalue"]),
            pulls_winner=int(data["pulls_winner"]),
            pulls_loser=int(data["pulls_loser"]),
            eliminated=bool(data["eliminated"]),
        )


@dataclass(frozen=True)
class EpochSnapshot:
    """Immutable audit snapshot preserved across non-stationary epoch reopens."""

    epoch_id: int
    started_at_step: int
    ended_at_step: int
    total_pulls: int
    total_cost: float
    winner_arm_id: str | None
    active_arms: list[str]
    eliminated_arms: list[str]
    arm_means: dict[str, float]
    pairwise_log_evalues: dict[str, float]
    digest_sha256: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "started_at_step": self.started_at_step,
            "ended_at_step": self.ended_at_step,
            "total_pulls": self.total_pulls,
            "total_cost": self.total_cost,
            "winner_arm_id": self.winner_arm_id,
            "active_arms": list(self.active_arms),
            "eliminated_arms": list(self.eliminated_arms),
            "arm_means": dict(self.arm_means),
            "pairwise_log_evalues": dict(self.pairwise_log_evalues),
            "digest_sha256": self.digest_sha256,
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EpochSnapshot:
        return cls(
            epoch_id=int(data["epoch_id"]),
            started_at_step=int(data["started_at_step"]),
            ended_at_step=int(data["ended_at_step"]),
            total_pulls=int(data["total_pulls"]),
            total_cost=float(data["total_cost"]),
            winner_arm_id=(
                str(data["winner_arm_id"])
                if data.get("winner_arm_id") is not None
                else None
            ),
            active_arms=[str(a) for a in data.get("active_arms", ())],
            eliminated_arms=[str(a) for a in data.get("eliminated_arms", ())],
            arm_means={str(k): float(v) for k, v in (data.get("arm_means") or {}).items()},
            pairwise_log_evalues={
                str(k): float(v)
                for k, v in (data.get("pairwise_log_evalues") or {}).items()
            },
            digest_sha256=str(data.get("digest_sha256", "")),
            timestamp_utc=str(data.get("timestamp_utc", "")),
        )


@dataclass(frozen=True)
class ShiftReopenReceiptV1:
    """Receipt emitted when Page-Hinkley detects degradation and reopens an epoch."""

    schema_version: str = "ShiftReopenReceiptV1"
    receipt_id: str = ""
    epoch_from: int = 0
    epoch_to: int = 1
    trigger_arm_id: str = ""
    baseline_mean: float = 0.0
    recent_mean: float = 0.0
    ph_statistic: float = 0.0
    ph_threshold: float = 0.0
    preserved_audit_digest: str = ""
    reopened_arms: list[str] = field(default_factory=list)
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "epoch_from": self.epoch_from,
            "epoch_to": self.epoch_to,
            "trigger_arm_id": self.trigger_arm_id,
            "baseline_mean": self.baseline_mean,
            "recent_mean": self.recent_mean,
            "ph_statistic": self.ph_statistic,
            "ph_threshold": self.ph_threshold,
            "preserved_audit_digest": self.preserved_audit_digest,
            "reopened_arms": list(self.reopened_arms),
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShiftReopenReceiptV1:
        return cls(
            schema_version=str(data.get("schema_version", "ShiftReopenReceiptV1")),
            receipt_id=str(data.get("receipt_id", "")),
            epoch_from=int(data.get("epoch_from", 0)),
            epoch_to=int(data.get("epoch_to", 1)),
            trigger_arm_id=str(data.get("trigger_arm_id", "")),
            baseline_mean=float(data.get("baseline_mean", 0.0)),
            recent_mean=float(data.get("recent_mean", 0.0)),
            ph_statistic=float(data.get("ph_statistic", 0.0)),
            ph_threshold=float(data.get("ph_threshold", 0.0)),
            preserved_audit_digest=str(data.get("preserved_audit_digest", "")),
            reopened_arms=[str(a) for a in data.get("reopened_arms", ())],
            timestamp_utc=str(data.get("timestamp_utc", "")),
        )


@dataclass(frozen=True)
class SelectionDecision:
    """Routing decision returned by ``EValueBAIRouter.select()``."""

    arm_id: str
    contender_pair: tuple[str, str] | None
    is_identified: bool
    winner_arm_id: str | None
    active_arms: list[str]
    eliminated_arms: list[str]
    min_leader_log_evalue: float
    threshold_log_evalue: float
    epoch_id: int
    total_pulls: int
    total_cost: float
    reason: str
    receipt_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "contender_pair": (
                list(self.contender_pair) if self.contender_pair is not None else None
            ),
            "is_identified": self.is_identified,
            "winner_arm_id": self.winner_arm_id,
            "active_arms": list(self.active_arms),
            "eliminated_arms": list(self.eliminated_arms),
            "min_leader_log_evalue": self.min_leader_log_evalue,
            "threshold_log_evalue": self.threshold_log_evalue,
            "epoch_id": self.epoch_id,
            "total_pulls": self.total_pulls,
            "total_cost": self.total_cost,
            "reason": self.reason,
            "receipt_id": self.receipt_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelectionDecision:
        cp_raw = data.get("contender_pair")
        cp: tuple[str, str] | None = None
        if cp_raw is not None and len(cp_raw) == 2:
            cp = (str(cp_raw[0]), str(cp_raw[1]))
        return cls(
            arm_id=str(data["arm_id"]),
            contender_pair=cp,
            is_identified=bool(data["is_identified"]),
            winner_arm_id=(
                str(data["winner_arm_id"])
                if data.get("winner_arm_id") is not None
                else None
            ),
            active_arms=[str(a) for a in data.get("active_arms", ())],
            eliminated_arms=[str(a) for a in data.get("eliminated_arms", ())],
            min_leader_log_evalue=float(data["min_leader_log_evalue"]),
            threshold_log_evalue=float(data["threshold_log_evalue"]),
            epoch_id=int(data["epoch_id"]),
            total_pulls=int(data["total_pulls"]),
            total_cost=float(data["total_cost"]),
            reason=str(data.get("reason", "")),
            receipt_id=str(data.get("receipt_id", "")),
        )


@dataclass(frozen=True)
class ObservationReceipt:
    """Receipt returned by ``EValueBAIRouter.observe()``."""

    arm_id: str
    reward: float
    cost: float
    latency_ms: float
    step: int
    epoch_id: int
    bet_fractions_used: dict[str, float]
    newly_eliminated: list[str]
    is_identified: bool
    winner_arm_id: str | None
    shift_reopen_receipt: ShiftReopenReceiptV1 | None
    active_arms: list[str]
    threshold_log_evalue: float
    receipt_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "reward": self.reward,
            "cost": self.cost,
            "latency_ms": self.latency_ms,
            "step": self.step,
            "epoch_id": self.epoch_id,
            "bet_fractions_used": dict(self.bet_fractions_used),
            "newly_eliminated": list(self.newly_eliminated),
            "is_identified": self.is_identified,
            "winner_arm_id": self.winner_arm_id,
            "shift_reopen_receipt": (
                self.shift_reopen_receipt.to_dict()
                if self.shift_reopen_receipt is not None
                else None
            ),
            "active_arms": list(self.active_arms),
            "threshold_log_evalue": self.threshold_log_evalue,
            "receipt_id": self.receipt_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ObservationReceipt:
        sr_raw = data.get("shift_reopen_receipt")
        sr = (
            ShiftReopenReceiptV1.from_dict(sr_raw)
            if isinstance(sr_raw, Mapping)
            else None
        )
        return cls(
            arm_id=str(data["arm_id"]),
            reward=float(data["reward"]),
            cost=float(data["cost"]),
            latency_ms=float(data["latency_ms"]),
            step=int(data["step"]),
            epoch_id=int(data["epoch_id"]),
            bet_fractions_used={
                str(k): float(v)
                for k, v in (data.get("bet_fractions_used") or {}).items()
            },
            newly_eliminated=[str(a) for a in data.get("newly_eliminated", ())],
            is_identified=bool(data["is_identified"]),
            winner_arm_id=(
                str(data["winner_arm_id"])
                if data.get("winner_arm_id") is not None
                else None
            ),
            shift_reopen_receipt=sr,
            active_arms=[str(a) for a in data.get("active_arms", ())],
            threshold_log_evalue=float(data["threshold_log_evalue"]),
            receipt_id=str(data.get("receipt_id", "")),
        )


@dataclass(frozen=True)
class BenchmarkResult:
    """Deterministic benchmark summary comparing BAI vs uniform allocation."""

    schema_version: str
    seed: int
    num_runs: int
    delta: float
    empirical_misidentification_rate: float
    misidentification_bound_ok: bool
    mean_bai_samples: float
    mean_uniform_samples: float
    sample_savings_ratio: float
    mean_bai_cost: float
    mean_uniform_cost: float
    cost_savings_ratio: float
    shift_detected: bool
    shift_recovered_new_best: bool
    shift_receipt_count: int
    digest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seed": self.seed,
            "num_runs": self.num_runs,
            "delta": self.delta,
            "empirical_misidentification_rate": self.empirical_misidentification_rate,
            "misidentification_bound_ok": self.misidentification_bound_ok,
            "mean_bai_samples": self.mean_bai_samples,
            "mean_uniform_samples": self.mean_uniform_samples,
            "sample_savings_ratio": self.sample_savings_ratio,
            "mean_bai_cost": self.mean_bai_cost,
            "mean_uniform_cost": self.mean_uniform_cost,
            "cost_savings_ratio": self.cost_savings_ratio,
            "shift_detected": self.shift_detected,
            "shift_recovered_new_best": self.shift_recovered_new_best,
            "shift_receipt_count": self.shift_receipt_count,
            "digest_sha256": self.digest_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BenchmarkResult:
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            seed=int(data["seed"]),
            num_runs=int(data["num_runs"]),
            delta=float(data["delta"]),
            empirical_misidentification_rate=float(
                data["empirical_misidentification_rate"]
            ),
            misidentification_bound_ok=bool(data["misidentification_bound_ok"]),
            mean_bai_samples=float(data["mean_bai_samples"]),
            mean_uniform_samples=float(data["mean_uniform_samples"]),
            sample_savings_ratio=float(data["sample_savings_ratio"]),
            mean_bai_cost=float(data["mean_bai_cost"]),
            mean_uniform_cost=float(data["mean_uniform_cost"]),
            cost_savings_ratio=float(data["cost_savings_ratio"]),
            shift_detected=bool(data["shift_detected"]),
            shift_recovered_new_best=bool(data["shift_recovered_new_best"]),
            shift_receipt_count=int(data["shift_receipt_count"]),
            digest_sha256=str(data.get("digest_sha256", "")),
        )


# ---------------------------------------------------------------------------
# Core Statistical & Routing Engine
# ---------------------------------------------------------------------------


class PairwiseGRAPAEProcess:
    """Grid-partitioned composite GRAPA betting supermartingale for ``H0: mu_i <= mu_j``.

    Partitions ``[0, 1]`` into ``B`` bins ``I_k = [m_k, m_{k+1}]`` with
    ``m_k = k / B``. For any true boundary ``m* in [0, 1]`` satisfying
    ``mu_i <= m* <= mu_j``, ``m*`` lies inside some bin ``I_{k*}``, so:
      - Winner side ``i``: ``x_s = r_s - m_{k*+1}`` has ``E[x_s] <= 0``.
      - Loser side ``j``: ``y_s = m_{k*} - r_s`` has ``E[y_s] <= 0``.

    With strictly ``F_{t-1}``-predictable GRAPA betting fractions
    ``lambda_t^(k) >= 0``, the composite statistic
    ``min_k (log E_i[k] + log E_j[k])`` is bounded above by a log
    supermartingale under ``H0``.
    """

    def __init__(
        self,
        winner_arm_id: str,
        loser_arm_id: str,
        *,
        num_grid_bins: int = DEFAULT_NUM_GRID_BINS,
    ) -> None:
        if not isinstance(winner_arm_id, str) or not winner_arm_id.strip():
            raise ValueError("winner_arm_id must be a non-empty string")
        if not isinstance(loser_arm_id, str) or not loser_arm_id.strip():
            raise ValueError("loser_arm_id must be a non-empty string")
        if winner_arm_id == loser_arm_id:
            raise ValueError("winner_arm_id and loser_arm_id must be distinct")
        bins = _validate_positive_int("num_grid_bins", num_grid_bins)

        self.winner_arm_id = winner_arm_id
        self.loser_arm_id = loser_arm_id
        self.num_grid_bins = bins

        self._m_lo = [k / bins for k in range(bins)]
        self._m_hi = [(k + 1) / bins for k in range(bins)]
        self._lam_max_i = [
            min(_BET_SAFETY_FACTOR / max(m_hi, 1e-6), _LAM_MAX_CAP)
            for m_hi in self._m_hi
        ]
        self._lam_max_j = [
            min(_BET_SAFETY_FACTOR / max(1.0 - m_lo, 1e-6), _LAM_MAX_CAP)
            for m_lo in self._m_lo
        ]

        self._n_i = 0
        self._sum_r_i = 0.0
        self._sum_r2_i = 0.0
        self._n_j = 0
        self._sum_r_j = 0.0
        self._sum_r2_j = 0.0

        self._log_e_i = [0.0] * bins
        self._log_e_j = [0.0] * bins

    def _normalize_side(self, side: str) -> str:
        if side == "i" or side == self.winner_arm_id:
            return "i"
        if side == "j" or side == self.loser_arm_id:
            return "j"
        raise ValueError(
            f"side must be 'i', 'j', {self.winner_arm_id!r}, or {self.loser_arm_id!r}, got {side!r}"
        )

    def predict_bin_bets(self, side: str) -> list[float]:
        """Return strictly ``F_{t-1}``-predictable GRAPA betting fractions for each bin."""
        norm = self._normalize_side(side)
        bins = self.num_grid_bins
        if norm == "i":
            n = self._n_i
            if n == 0:
                return [0.0] * bins
            sum_r = self._sum_r_i
            sum_r2 = self._sum_r2_i
            bets: list[float] = []
            denom_n = float(n) + _PRIOR_N
            prior_num = _PRIOR_V * _PRIOR_N
            for k in range(bins):
                m_hi = self._m_hi[k]
                sum_x = sum_r - n * m_hi
                sum_x2 = sum_r2 - 2.0 * m_hi * sum_r + n * m_hi * m_hi
                if sum_x2 < 0.0:
                    sum_x2 = 0.0
                mu_hat = sum_x / n
                if mu_hat <= 0.0:
                    bets.append(0.0)
                else:
                    v_hat = (sum_x2 + prior_num) / denom_n
                    lam = mu_hat / (v_hat + 1e-12)
                    lam_max = self._lam_max_i[k]
                    bets.append(lam_max if lam > lam_max else lam)
            return bets

        n = self._n_j
        if n == 0:
            return [0.0] * bins
        sum_r = self._sum_r_j
        sum_r2 = self._sum_r2_j
        bets = []
        denom_n = float(n) + _PRIOR_N
        prior_num = _PRIOR_V * _PRIOR_N
        for k in range(bins):
            m_lo = self._m_lo[k]
            sum_y = n * m_lo - sum_r
            sum_y2 = n * m_lo * m_lo - 2.0 * m_lo * sum_r + sum_r2
            if sum_y2 < 0.0:
                sum_y2 = 0.0
            mu_hat = sum_y / n
            if mu_hat <= 0.0:
                bets.append(0.0)
            else:
                v_hat = (sum_y2 + prior_num) / denom_n
                lam = mu_hat / (v_hat + 1e-12)
                lam_max = self._lam_max_j[k]
                bets.append(lam_max if lam > lam_max else lam)
        return bets

    def predict_bet_fraction(self, side: str) -> float:
        """Return the mean predictable betting fraction across all grid bins."""
        bets = self.predict_bin_bets(side)
        if not bets:
            return 0.0
        return sum(bets) / len(bets)

    def update(self, side: str, reward: float) -> float:
        """Update the pairwise e-process using a reward ``r in [0, 1]``."""
        norm = self._normalize_side(side)
        r = _validate_reward(reward)

        # Strictly F_{t-1}-predictable bets BEFORE incorporating r.
        bets = self.predict_bin_bets(norm)
        log = math.log
        if norm == "i":
            m_hi_list = self._m_hi
            log_e_i = self._log_e_i
            for k in range(self.num_grid_bins):
                lam = bets[k]
                if lam > 0.0:
                    factor = 1.0 + lam * (r - m_hi_list[k])
                    if factor < 1e-12:
                        factor = 1e-12
                    log_e_i[k] += log(factor)
            self._n_i += 1
            self._sum_r_i += r
            self._sum_r2_i += r * r
        else:
            m_lo_list = self._m_lo
            log_e_j = self._log_e_j
            for k in range(self.num_grid_bins):
                lam = bets[k]
                if lam > 0.0:
                    factor = 1.0 + lam * (m_lo_list[k] - r)
                    if factor < 1e-12:
                        factor = 1e-12
                    log_e_j[k] += log(factor)
            self._n_j += 1
            self._sum_r_j += r
            self._sum_r2_j += r * r

        return self.log_evalue()

    def log_evalue(self) -> float:
        """Return the composite log e-value ``min_k (log E_i[k] + log E_j[k])``."""
        log_e_i = self._log_e_i
        log_e_j = self._log_e_j
        return min(log_e_i[k] + log_e_j[k] for k in range(self.num_grid_bins))

    def evalue(self) -> float:
        """Return ``exp(log_evalue())`` capped for floating-point safety."""
        return math.exp(min(self.log_evalue(), _LOG_EXP_CAP))

    def state(
        self,
        *,
        threshold_log_evalue: float = 0.0,
        eliminated: bool = False,
    ) -> PairwiseEProcessState:
        return PairwiseEProcessState(
            winner_arm_id=self.winner_arm_id,
            loser_arm_id=self.loser_arm_id,
            log_evalue=self.log_evalue(),
            threshold_log_evalue=threshold_log_evalue,
            pulls_winner=self._n_i,
            pulls_loser=self._n_j,
            eliminated=eliminated,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "winner_arm_id": self.winner_arm_id,
            "loser_arm_id": self.loser_arm_id,
            "num_grid_bins": self.num_grid_bins,
            "n_i": self._n_i,
            "sum_r_i": self._sum_r_i,
            "sum_r2_i": self._sum_r2_i,
            "n_j": self._n_j,
            "sum_r_j": self._sum_r_j,
            "sum_r2_j": self._sum_r2_j,
            "log_e_i": list(self._log_e_i),
            "log_e_j": list(self._log_e_j),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PairwiseGRAPAEProcess:
        proc = cls(
            winner_arm_id=str(data["winner_arm_id"]),
            loser_arm_id=str(data["loser_arm_id"]),
            num_grid_bins=int(data.get("num_grid_bins", DEFAULT_NUM_GRID_BINS)),
        )
        proc._n_i = int(data.get("n_i", 0))
        proc._sum_r_i = float(data.get("sum_r_i", 0.0))
        proc._sum_r2_i = float(data.get("sum_r2_i", 0.0))
        proc._n_j = int(data.get("n_j", 0))
        proc._sum_r_j = float(data.get("sum_r_j", 0.0))
        proc._sum_r2_j = float(data.get("sum_r2_j", 0.0))
        log_e_i = [float(x) for x in data.get("log_e_i", [0.0] * proc.num_grid_bins)]
        log_e_j = [float(x) for x in data.get("log_e_j", [0.0] * proc.num_grid_bins)]
        if len(log_e_i) != proc.num_grid_bins or len(log_e_j) != proc.num_grid_bins:
            raise ValueError("log_e_i and log_e_j lengths must match num_grid_bins")
        proc._log_e_i = log_e_i
        proc._log_e_j = log_e_j
        return proc


class PageHinkleyShiftMonitor:
    """Per-arm downward-drift Page-Hinkley monitor for non-stationary shifts."""

    def __init__(
        self,
        arm_id: str,
        *,
        slack: float = 0.08,
        threshold: float = 2.4,
        min_samples: int = 8,
        ewma_alpha: float = 0.05,
    ) -> None:
        if not isinstance(arm_id, str) or not arm_id.strip():
            raise ValueError("arm_id must be a non-empty string")
        slack_f = _validate_finite_float("slack", slack)
        if slack_f < 0.0:
            raise ValueError(f"slack must be >= 0, got {slack!r}")
        thresh_f = _validate_finite_float("threshold", threshold)
        if thresh_f <= 0.0:
            raise ValueError(f"threshold must be > 0, got {threshold!r}")
        min_s = _validate_positive_int("min_samples", min_samples)
        alpha_f = _validate_finite_float("ewma_alpha", ewma_alpha)
        if not (0.0 < alpha_f < 1.0):
            raise ValueError(f"ewma_alpha must be in (0, 1), got {ewma_alpha!r}")

        self.arm_id = arm_id
        self.slack = slack_f
        self.threshold = thresh_f
        self.min_samples = min_s
        self.ewma_alpha = alpha_f

        self._n = 0
        self._baseline_mean = 0.0
        self._recent_mean = 0.0
        self._ph_stat = 0.0
        self._triggered = False

    def reset(self) -> None:
        self._n = 0
        self._baseline_mean = 0.0
        self._recent_mean = 0.0
        self._ph_stat = 0.0
        self._triggered = False

    def update(self, reward: float) -> tuple[bool, float, float, float]:
        """Update with one reward ``r in [0, 1]``.

        Returns ``(triggered, ph_stat, baseline_mean, recent_mean)``.
        """
        r = _validate_reward(reward)
        if self._n == 0:
            self._n = 1
            self._baseline_mean = r
            self._recent_mean = r
            self._ph_stat = 0.0
            self._triggered = False
            return (False, self._ph_stat, self._baseline_mean, self._recent_mean)

        baseline_prev = self._baseline_mean
        self._recent_mean = (
            (1.0 - _RECENT_EWMA_ALPHA) * self._recent_mean + _RECENT_EWMA_ALPHA * r
        )
        self._n += 1

        if self._n <= self.min_samples:
            self._baseline_mean = baseline_prev + (r - baseline_prev) / self._n
            self._triggered = False
            return (False, self._ph_stat, self._baseline_mean, self._recent_mean)

        # Use baseline_prev strictly BEFORE updating the baseline EWMA.
        self._ph_stat = max(0.0, self._ph_stat + (baseline_prev - r - self.slack))
        self._triggered = self._ph_stat >= self.threshold
        if not self._triggered:
            self._baseline_mean = (
                (1.0 - self.ewma_alpha) * baseline_prev + self.ewma_alpha * r
            )
        return (self._triggered, self._ph_stat, self._baseline_mean, self._recent_mean)

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "slack": self.slack,
            "threshold": self.threshold,
            "min_samples": self.min_samples,
            "ewma_alpha": self.ewma_alpha,
            "n": self._n,
            "baseline_mean": self._baseline_mean,
            "recent_mean": self._recent_mean,
            "ph_stat": self._ph_stat,
            "triggered": self._triggered,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PageHinkleyShiftMonitor:
        mon = cls(
            arm_id=str(data["arm_id"]),
            slack=float(data.get("slack", 0.08)),
            threshold=float(data.get("threshold", 2.4)),
            min_samples=int(data.get("min_samples", 8)),
            ewma_alpha=float(data.get("ewma_alpha", 0.05)),
        )
        mon._n = int(data.get("n", 0))
        mon._baseline_mean = float(data.get("baseline_mean", 0.0))
        mon._recent_mean = float(data.get("recent_mean", 0.0))
        mon._ph_stat = float(data.get("ph_stat", 0.0))
        mon._triggered = bool(data.get("triggered", False))
        return mon


class EValueBAIRouter:
    """Anytime-valid Best-Arm Identification router with shift-triggered epoch reopen."""

    def __init__(
        self,
        arms: Sequence[ArmSpec | Mapping[str, Any]] = (),
        *,
        delta: float = DEFAULT_DELTA,
        num_grid_bins: int = DEFAULT_NUM_GRID_BINS,
        min_init_pulls: int = 2,
        ph_slack: float = 0.08,
        ph_threshold: float = 2.4,
        ph_min_samples: int = 8,
        ph_ewma_alpha: float = 0.05,
        enable_shift_monitor: bool = True,
        ops_dir: str | Path | None = None,
    ) -> None:
        self.delta = _validate_delta(delta)
        self.num_grid_bins = _validate_positive_int("num_grid_bins", num_grid_bins)
        self.min_init_pulls = _validate_non_negative_int(
            "min_init_pulls", min_init_pulls
        )
        self.ph_slack = _validate_finite_float("ph_slack", ph_slack)
        if self.ph_slack < 0.0:
            raise ValueError(f"ph_slack must be >= 0, got {ph_slack!r}")
        self.ph_threshold = _validate_finite_float("ph_threshold", ph_threshold)
        if self.ph_threshold <= 0.0:
            raise ValueError(f"ph_threshold must be > 0, got {ph_threshold!r}")
        self.ph_min_samples = _validate_positive_int("ph_min_samples", ph_min_samples)
        self.ph_ewma_alpha = _validate_finite_float("ph_ewma_alpha", ph_ewma_alpha)
        if not (0.0 < self.ph_ewma_alpha < 1.0):
            raise ValueError(f"ph_ewma_alpha must be in (0, 1), got {ph_ewma_alpha!r}")
        self.enable_shift_monitor = bool(enable_shift_monitor)
        self.ops_dir: str | None = str(ops_dir) if ops_dir is not None else None

        self._arms: dict[str, ArmSpec] = {}
        self._stats: dict[str, ArmStats] = {}
        self._pairs: dict[tuple[str, str], PairwiseGRAPAEProcess] = {}
        self._monitors: dict[str, PageHinkleyShiftMonitor] = {}

        self.epoch_id: int = 0
        self._epoch_started_at_step: int = 0
        self._step: int = 0
        self._epoch_pulls: int = 0
        self._epoch_cost: float = 0.0
        self._total_pulls: int = 0
        self._total_cost: float = 0.0

        self.audit_history: list[EpochSnapshot] = []
        self.shift_receipts: list[ShiftReopenReceiptV1] = []

        for arm in arms:
            self.register_arm(arm)

    def register_arm(self, arm: ArmSpec | Mapping[str, Any]) -> ArmSpec:
        """Register a new arm dynamically and instantiate pairwise e-processes."""
        spec = arm if isinstance(arm, ArmSpec) else ArmSpec.from_dict(arm)
        if spec.arm_id in self._arms:
            raise ValueError(f"arm already registered: {spec.arm_id!r}")

        existing_ids = list(self._arms.keys())
        self._arms[spec.arm_id] = spec
        self._stats[spec.arm_id] = ArmStats(arm_id=spec.arm_id)
        self._monitors[spec.arm_id] = PageHinkleyShiftMonitor(
            arm_id=spec.arm_id,
            slack=self.ph_slack,
            threshold=self.ph_threshold,
            min_samples=self.ph_min_samples,
            ewma_alpha=self.ph_ewma_alpha,
        )
        for other_id in existing_ids:
            self._pairs[(spec.arm_id, other_id)] = PairwiseGRAPAEProcess(
                winner_arm_id=spec.arm_id,
                loser_arm_id=other_id,
                num_grid_bins=self.num_grid_bins,
            )
            self._pairs[(other_id, spec.arm_id)] = PairwiseGRAPAEProcess(
                winner_arm_id=other_id,
                loser_arm_id=spec.arm_id,
                num_grid_bins=self.num_grid_bins,
            )
        return spec

    def threshold_log_evalue(self) -> float:
        """Bonferroni union-bound log threshold ``log(max(1, K-1) / delta)``."""
        k_minus_1 = max(1, len(self._arms) - 1)
        return math.log(k_minus_1 / self.delta)

    def _active_arm_ids(self) -> list[str]:
        return sorted(aid for aid, st in self._stats.items() if st.active)

    def _eliminated_arm_ids(self) -> list[str]:
        return sorted(aid for aid, st in self._stats.items() if not st.active)

    def _min_leader_log_evalue(self, leader_id: str, active: Sequence[str]) -> float:
        others = [aid for aid in active if aid != leader_id]
        if not others:
            return self.threshold_log_evalue()
        return min(self._pairs[(leader_id, j)].log_evalue() for j in others)

    def predict_bets_for_arm(self, arm_id: str) -> dict[str, float]:
        """Return strictly ``F_{t-1}``-predictable mean bet fractions for every pair involving ``arm_id``."""
        if arm_id not in self._arms:
            raise KeyError(f"unknown arm_id: {arm_id!r}")
        out: dict[str, float] = {}
        for (w_id, l_id), proc in sorted(self._pairs.items()):
            if w_id == arm_id:
                out[f"{w_id}>{l_id}:i"] = proc.predict_bet_fraction("i")
            elif l_id == arm_id:
                out[f"{w_id}>{l_id}:j"] = proc.predict_bet_fraction("j")
        return out

    def select(self) -> SelectionDecision:
        """Select the next arm to pull using cost-weighted Neyman / D-tracking."""
        active = self._active_arm_ids()
        eliminated = self._eliminated_arm_ids()
        thresh = self.threshold_log_evalue()

        if not active:
            raise ValueError("no active arms available for selection")

        if len(active) == 1:
            winner_id = active[0]
            payload = {
                "epoch_id": self.epoch_id,
                "step": self._step,
                "arm_id": winner_id,
                "reason": "identified",
            }
            return SelectionDecision(
                arm_id=winner_id,
                contender_pair=None,
                is_identified=True,
                winner_arm_id=winner_id,
                active_arms=active,
                eliminated_arms=eliminated,
                min_leader_log_evalue=thresh,
                threshold_log_evalue=thresh,
                epoch_id=self.epoch_id,
                total_pulls=self._total_pulls,
                total_cost=self._total_cost,
                reason="identified",
                receipt_id=_sha256_canonical(payload),
            )

        # Deterministic warm-start for under-sampled active arms.
        under_init = [aid for aid in active if self._stats[aid].pulls < self.min_init_pulls]
        if under_init:
            chosen = min(under_init, key=lambda aid: (self._stats[aid].pulls, aid))
            leader_id = min(
                active,
                key=lambda aid: (-self._stats[aid].empirical_mean, aid),
            )
            min_le = self._min_leader_log_evalue(leader_id, active)
            payload = {
                "epoch_id": self.epoch_id,
                "step": self._step,
                "arm_id": chosen,
                "reason": "warm_start",
            }
            return SelectionDecision(
                arm_id=chosen,
                contender_pair=None,
                is_identified=False,
                winner_arm_id=None,
                active_arms=active,
                eliminated_arms=eliminated,
                min_leader_log_evalue=min_le,
                threshold_log_evalue=thresh,
                epoch_id=self.epoch_id,
                total_pulls=self._total_pulls,
                total_cost=self._total_cost,
                reason="warm_start",
                receipt_id=_sha256_canonical(payload),
            )

        # Leader i* and hardest challenger j*.
        leader_id = min(
            active,
            key=lambda aid: (-self._stats[aid].empirical_mean, aid),
        )
        challengers = [aid for aid in active if aid != leader_id]
        challenger_id = min(
            challengers,
            key=lambda j: (self._pairs[(leader_id, j)].log_evalue(), j),
        )
        min_le = self._pairs[(leader_id, challenger_id)].log_evalue()

        # Cost-weighted Neyman / D-tracking between (i*, j*).
        def _alloc_ratio(aid: str) -> float:
            st = self._stats[aid]
            spec = self._arms[aid]
            sigma = math.sqrt(max(st.empirical_variance, _MIN_ALLOC_VAR))
            weight = sigma / math.sqrt(spec.unit_cost)
            return st.pulls / max(weight, 1e-12)

        chosen = leader_id if _alloc_ratio(leader_id) <= _alloc_ratio(challenger_id) else challenger_id
        payload = {
            "epoch_id": self.epoch_id,
            "step": self._step,
            "arm_id": chosen,
            "pair": [leader_id, challenger_id],
            "reason": "cost_weighted_neyman_tracking",
        }
        return SelectionDecision(
            arm_id=chosen,
            contender_pair=(leader_id, challenger_id),
            is_identified=False,
            winner_arm_id=None,
            active_arms=active,
            eliminated_arms=eliminated,
            min_leader_log_evalue=min_le,
            threshold_log_evalue=thresh,
            epoch_id=self.epoch_id,
            total_pulls=self._total_pulls,
            total_cost=self._total_cost,
            reason="cost_weighted_neyman_tracking",
            receipt_id=_sha256_canonical(payload),
        )

    def _build_epoch_snapshot(self, *, winner_arm_id: str | None) -> EpochSnapshot:
        active = self._active_arm_ids()
        eliminated = self._eliminated_arm_ids()
        arm_means = {aid: st.empirical_mean for aid, st in sorted(self._stats.items())}
        pairwise_log_evalues = {
            f"{w}>{loser}": proc.log_evalue()
            for (w, loser), proc in sorted(self._pairs.items())
        }
        ts = _utc_now_iso()
        body = {
            "epoch_id": self.epoch_id,
            "started_at_step": self._epoch_started_at_step,
            "ended_at_step": self._step,
            "total_pulls": self._epoch_pulls,
            "total_cost": self._epoch_cost,
            "winner_arm_id": winner_arm_id,
            "active_arms": active,
            "eliminated_arms": eliminated,
            "arm_means": arm_means,
            "pairwise_log_evalues": pairwise_log_evalues,
            "timestamp_utc": ts,
        }
        digest = _sha256_canonical(body)
        return EpochSnapshot(
            epoch_id=self.epoch_id,
            started_at_step=self._epoch_started_at_step,
            ended_at_step=self._step,
            total_pulls=self._epoch_pulls,
            total_cost=self._epoch_cost,
            winner_arm_id=winner_arm_id,
            active_arms=active,
            eliminated_arms=eliminated,
            arm_means=arm_means,
            pairwise_log_evalues=pairwise_log_evalues,
            digest_sha256=digest,
            timestamp_utc=ts,
        )

    def _reopen_epoch(
        self,
        *,
        trigger_arm_id: str,
        baseline_mean: float,
        recent_mean: float,
        ph_stat: float,
        prior_winner: str | None,
    ) -> ShiftReopenReceiptV1:
        snapshot = self._build_epoch_snapshot(winner_arm_id=prior_winner)
        self.audit_history.append(snapshot)

        epoch_from = self.epoch_id
        epoch_to = epoch_from + 1
        self.epoch_id = epoch_to
        self._epoch_started_at_step = self._step
        self._epoch_pulls = 0
        self._epoch_cost = 0.0

        reopened = sorted(self._arms.keys())
        for aid in reopened:
            self._stats[aid] = ArmStats(arm_id=aid)
            self._monitors[aid].reset()
        for (w_id, l_id) in list(self._pairs.keys()):
            self._pairs[(w_id, l_id)] = PairwiseGRAPAEProcess(
                winner_arm_id=w_id,
                loser_arm_id=l_id,
                num_grid_bins=self.num_grid_bins,
            )

        ts = _utc_now_iso()
        body = {
            "schema_version": "ShiftReopenReceiptV1",
            "epoch_from": epoch_from,
            "epoch_to": epoch_to,
            "trigger_arm_id": trigger_arm_id,
            "baseline_mean": baseline_mean,
            "recent_mean": recent_mean,
            "ph_statistic": ph_stat,
            "ph_threshold": self.ph_threshold,
            "preserved_audit_digest": snapshot.digest_sha256,
            "reopened_arms": reopened,
            "timestamp_utc": ts,
        }
        receipt = ShiftReopenReceiptV1(
            schema_version="ShiftReopenReceiptV1",
            receipt_id=_sha256_canonical(body),
            epoch_from=epoch_from,
            epoch_to=epoch_to,
            trigger_arm_id=trigger_arm_id,
            baseline_mean=baseline_mean,
            recent_mean=recent_mean,
            ph_statistic=ph_stat,
            ph_threshold=self.ph_threshold,
            preserved_audit_digest=snapshot.digest_sha256,
            reopened_arms=reopened,
            timestamp_utc=ts,
        )
        self.shift_receipts.append(receipt)
        return receipt

    def observe(
        self,
        arm_id: str,
        reward: float,
        *,
        cost: float | None = None,
        latency_ms: float | None = None,
    ) -> ObservationReceipt:
        """Ingest one observed reward for ``arm_id`` and update e-processes & shift monitor."""
        if arm_id not in self._arms:
            raise KeyError(f"unknown arm_id: {arm_id!r}")
        r = _validate_reward(reward)
        spec = self._arms[arm_id]
        eff_cost = (
            spec.unit_cost
            if cost is None
            else _validate_finite_float("cost", cost)
        )
        if eff_cost < 0.0:
            raise ValueError(f"cost must be >= 0, got {cost!r}")
        eff_lat = (
            spec.expected_latency_ms
            if latency_ms is None
            else _validate_finite_float("latency_ms", latency_ms)
        )
        if eff_lat < 0.0:
            raise ValueError(f"latency_ms must be >= 0, got {latency_ms!r}")

        # Record strictly F_{t-1}-predictable bets BEFORE mutating any state.
        bets_used = self.predict_bets_for_arm(arm_id)

        self._step += 1
        self._epoch_pulls += 1
        self._epoch_cost += eff_cost
        self._total_pulls += 1
        self._total_cost += eff_cost

        st = self._stats[arm_id]
        st.pulls += 1
        st.reward_sum += r
        st.reward_sq_sum += r * r
        st.total_cost += eff_cost
        st.total_latency_ms += eff_lat
        st.empirical_mean = st.reward_sum / st.pulls
        if st.pulls > 1:
            raw_var = (st.reward_sq_sum / st.pulls) - (st.empirical_mean * st.empirical_mean)
            st.empirical_variance = max(0.0, raw_var)
        else:
            st.empirical_variance = 0.0

        # Update all pairwise e-processes involving arm_id.
        for (w_id, l_id), proc in self._pairs.items():
            if w_id == arm_id:
                proc.update("i", r)
            elif l_id == arm_id:
                proc.update("j", r)

        # Anytime-valid elimination.
        thresh = self.threshold_log_evalue()
        newly_eliminated: list[str] = []
        active_before_elim = self._active_arm_ids()
        for loser_id in active_before_elim:
            loser_st = self._stats[loser_id]
            if not loser_st.active:
                continue
            for winner_id in active_before_elim:
                if winner_id == loser_id or not self._stats[winner_id].active:
                    continue
                if self._pairs[(winner_id, loser_id)].log_evalue() >= thresh:
                    loser_st.active = False
                    loser_st.eliminated_by = winner_id
                    loser_st.eliminated_at_step = self._step
                    newly_eliminated.append(loser_id)
                    break

        active_after_elim = self._active_arm_ids()
        is_identified = len(active_after_elim) == 1
        winner_arm_id = active_after_elim[0] if is_identified else None

        # Non-stationary shift detection.
        shift_receipt: ShiftReopenReceiptV1 | None = None
        if self.enable_shift_monitor:
            triggered, ph_stat, base_mean, rec_mean = self._monitors[arm_id].update(r)
            if triggered:
                shift_receipt = self._reopen_epoch(
                    trigger_arm_id=arm_id,
                    baseline_mean=base_mean,
                    recent_mean=rec_mean,
                    ph_stat=ph_stat,
                    prior_winner=winner_arm_id,
                )
                active_after_elim = self._active_arm_ids()
                is_identified = False
                winner_arm_id = None

        if newly_eliminated or is_identified or shift_receipt is not None:
            _emit_organ_activation(
                ops_dir=self.ops_dir,
                effective=True,
                detail={
                    "epoch_id": self.epoch_id,
                    "step": self._step,
                    "arm_id": arm_id,
                    "newly_eliminated": newly_eliminated,
                    "is_identified": is_identified,
                    "winner_arm_id": winner_arm_id,
                    "shift_reopened": shift_receipt is not None,
                },
            )

        receipt_payload = {
            "arm_id": arm_id,
            "reward": r,
            "step": self._step,
            "epoch_id": self.epoch_id,
            "newly_eliminated": newly_eliminated,
            "is_identified": is_identified,
            "winner_arm_id": winner_arm_id,
            "shift_receipt_id": shift_receipt.receipt_id if shift_receipt else None,
        }
        return ObservationReceipt(
            arm_id=arm_id,
            reward=r,
            cost=eff_cost,
            latency_ms=eff_lat,
            step=self._step,
            epoch_id=self.epoch_id,
            bet_fractions_used=bets_used,
            newly_eliminated=newly_eliminated,
            is_identified=is_identified,
            winner_arm_id=winner_arm_id,
            shift_reopen_receipt=shift_receipt,
            active_arms=active_after_elim,
            threshold_log_evalue=thresh,
            receipt_id=_sha256_canonical(receipt_payload),
        )

    def status(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of current router state."""
        active = self._active_arm_ids()
        eliminated = self._eliminated_arm_ids()
        thresh = self.threshold_log_evalue()
        winner = active[0] if len(active) == 1 else None
        return {
            "schema_version": SCHEMA_VERSION,
            "epoch_id": self.epoch_id,
            "step": self._step,
            "total_pulls": self._total_pulls,
            "total_cost": self._total_cost,
            "delta": self.delta,
            "threshold_log_evalue": thresh,
            "is_identified": len(active) == 1,
            "winner_arm_id": winner,
            "active_arms": active,
            "eliminated_arms": eliminated,
            "arm_stats": {aid: st.to_dict() for aid, st in sorted(self._stats.items())},
            "audit_history_count": len(self.audit_history),
            "shift_receipt_count": len(self.shift_receipts),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "delta": self.delta,
            "num_grid_bins": self.num_grid_bins,
            "min_init_pulls": self.min_init_pulls,
            "ph_slack": self.ph_slack,
            "ph_threshold": self.ph_threshold,
            "ph_min_samples": self.ph_min_samples,
            "ph_ewma_alpha": self.ph_ewma_alpha,
            "enable_shift_monitor": self.enable_shift_monitor,
            "ops_dir": self.ops_dir,
            "epoch_id": self.epoch_id,
            "epoch_started_at_step": self._epoch_started_at_step,
            "step": self._step,
            "epoch_pulls": self._epoch_pulls,
            "epoch_cost": self._epoch_cost,
            "total_pulls": self._total_pulls,
            "total_cost": self._total_cost,
            "arms": [spec.to_dict() for spec in self._arms.values()],
            "stats": {aid: st.to_dict() for aid, st in self._stats.items()},
            "pairs": [
                proc.to_dict() for proc in self._pairs.values()
            ],
            "monitors": {aid: mon.to_dict() for aid, mon in self._monitors.items()},
            "audit_history": [snap.to_dict() for snap in self.audit_history],
            "shift_receipts": [rec.to_dict() for rec in self.shift_receipts],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EValueBAIRouter:
        router = cls(
            arms=(),
            delta=float(data.get("delta", DEFAULT_DELTA)),
            num_grid_bins=int(data.get("num_grid_bins", DEFAULT_NUM_GRID_BINS)),
            min_init_pulls=int(data.get("min_init_pulls", 2)),
            ph_slack=float(data.get("ph_slack", 0.08)),
            ph_threshold=float(data.get("ph_threshold", 2.4)),
            ph_min_samples=int(data.get("ph_min_samples", 8)),
            ph_ewma_alpha=float(data.get("ph_ewma_alpha", 0.05)),
            enable_shift_monitor=bool(data.get("enable_shift_monitor", True)),
            ops_dir=data.get("ops_dir"),
        )
        router.epoch_id = int(data.get("epoch_id", 0))
        router._epoch_started_at_step = int(data.get("epoch_started_at_step", 0))
        router._step = int(data.get("step", 0))
        router._epoch_pulls = int(data.get("epoch_pulls", 0))
        router._epoch_cost = float(data.get("epoch_cost", 0.0))
        router._total_pulls = int(data.get("total_pulls", 0))
        router._total_cost = float(data.get("total_cost", 0.0))

        for raw_arm in data.get("arms", ()):
            spec = ArmSpec.from_dict(raw_arm)
            router._arms[spec.arm_id] = spec
        for aid, raw_st in (data.get("stats") or {}).items():
            router._stats[str(aid)] = ArmStats.from_dict(raw_st)
        for raw_pair in data.get("pairs", ()):
            proc = PairwiseGRAPAEProcess.from_dict(raw_pair)
            router._pairs[(proc.winner_arm_id, proc.loser_arm_id)] = proc
        for aid, raw_mon in (data.get("monitors") or {}).items():
            router._monitors[str(aid)] = PageHinkleyShiftMonitor.from_dict(raw_mon)
        router.audit_history = [
            EpochSnapshot.from_dict(s) for s in data.get("audit_history", ())
        ]
        router.shift_receipts = [
            ShiftReopenReceiptV1.from_dict(r) for r in data.get("shift_receipts", ())
        ]
        return router

    def save_state(self, path: str | Path) -> Path:
        """Atomically persist router state as JSON via temp file + ``os.replace``."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), sort_keys=True, indent=2)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".evalue_bai_", suffix=".tmp", dir=str(target.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target

    @classmethod
    def load_state(cls, path: str | Path) -> EValueBAIRouter:
        """Restore router state from a JSON checkpoint created by ``save_state``."""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)


# ---------------------------------------------------------------------------
# Benchmark & Invariant Verification
# ---------------------------------------------------------------------------


def _sample_bernoulli(rng: random.Random, p: float) -> float:
    return 1.0 if rng.random() < p else 0.0


def run_bai_benchmark(
    *,
    seed: int = 42,
    num_runs: int = 150,
    delta: float = DEFAULT_DELTA,
    max_steps: int = 5000,
) -> BenchmarkResult:
    """Run deterministic multi-arm BAI vs uniform round-robin benchmark."""
    _validate_positive_int("num_runs", num_runs)
    _validate_delta(delta)
    _validate_positive_int("max_steps", max_steps)

    arm_configs = [
        ArmSpec(arm_id="arm_best", kind="benchmark", unit_cost=1.0),
        ArmSpec(arm_id="arm_runner_up", kind="benchmark", unit_cost=1.5),
        ArmSpec(arm_id="arm_mid", kind="benchmark", unit_cost=2.5),
        ArmSpec(arm_id="arm_weak", kind="benchmark", unit_cost=2.0),
        ArmSpec(arm_id="arm_poor", kind="benchmark", unit_cost=3.0),
    ]
    arm_means = {
        "arm_best": 0.82,
        "arm_runner_up": 0.62,
        "arm_mid": 0.48,
        "arm_weak": 0.32,
        "arm_poor": 0.18,
    }
    arm_costs = {spec.arm_id: spec.unit_cost for spec in arm_configs}
    arm_ids = [spec.arm_id for spec in arm_configs]
    true_best = "arm_best"

    rng = random.Random(seed)
    bai_samples_list: list[int] = []
    uni_samples_list: list[int] = []
    bai_cost_list: list[float] = []
    uni_cost_list: list[float] = []
    misidentifications = 0

    for _ in range(num_runs):
        # 1. EValueBAIRouter (stationary run, shift monitor off for fair comparison).
        bai = EValueBAIRouter(
            arm_configs,
            delta=delta,
            num_grid_bins=DEFAULT_NUM_GRID_BINS,
            min_init_pulls=2,
            enable_shift_monitor=False,
        )
        winner: str | None = None
        for _step in range(max_steps):
            dec = bai.select()
            if dec.is_identified:
                winner = dec.winner_arm_id
                break
            r = _sample_bernoulli(rng, arm_means[dec.arm_id])
            obs = bai.observe(dec.arm_id, r)
            if obs.is_identified:
                winner = obs.winner_arm_id
                break
        if winner != true_best:
            misidentifications += 1
        bai_samples_list.append(bai._total_pulls)
        bai_cost_list.append(bai._total_cost)

        # 2. Uniform round-robin with exact same PairwiseGRAPAEProcess criterion.
        uni_pairs: dict[tuple[str, str], PairwiseGRAPAEProcess] = {}
        for a in arm_ids:
            for b in arm_ids:
                if a != b:
                    uni_pairs[(a, b)] = PairwiseGRAPAEProcess(
                        winner_arm_id=a,
                        loser_arm_id=b,
                        num_grid_bins=DEFAULT_NUM_GRID_BINS,
                    )
        uni_thresh = math.log(max(1, len(arm_ids) - 1) / delta)
        uni_pulls = 0
        uni_cost = 0.0
        for step_idx in range(max_steps):
            aid = arm_ids[step_idx % len(arm_ids)]
            r = _sample_bernoulli(rng, arm_means[aid])
            uni_pulls += 1
            uni_cost += arm_costs[aid]
            for (w_id, l_id), proc in uni_pairs.items():
                if w_id == aid:
                    proc.update("i", r)
                elif l_id == aid:
                    proc.update("j", r)
            if uni_pulls >= len(arm_ids):
                if any(
                    all(
                        uni_pairs[(w, loser)].log_evalue() >= uni_thresh
                        for loser in arm_ids
                        if loser != w
                    )
                    for w in arm_ids
                ):
                    break
        uni_samples_list.append(uni_pulls)
        uni_cost_list.append(uni_cost)

    # 3. Non-stationary regime-shift check (0.85 -> 0.25 with competitor at 0.75).
    shift_rng = random.Random(seed + 100003)
    shift_arms = [
        ArmSpec(arm_id="arm_alpha", kind="shift_probe", unit_cost=1.0),
        ArmSpec(arm_id="arm_beta", kind="shift_probe", unit_cost=1.0),
    ]
    shift_router = EValueBAIRouter(
        shift_arms,
        delta=delta,
        enable_shift_monitor=True,
    )
    shifted = False
    for step_idx in range(2500):
        dec = shift_router.select()
        if not shifted and step_idx < 30:
            aid = "arm_alpha"
            p = 0.85
        else:
            if not shifted:
                shifted = True
            aid = dec.arm_id
            p = 0.25 if aid == "arm_alpha" else 0.75
        obs = shift_router.observe(aid, _sample_bernoulli(shift_rng, p))
        if shifted and obs.is_identified and obs.shift_reopen_receipt is None and shift_router.shift_receipts:
            break

    shift_detected = len(shift_router.shift_receipts) > 0
    post_status = shift_router.status()
    shift_recovered_new_best = shift_detected and (
        post_status["winner_arm_id"] == "arm_beta"
        or (
            post_status["arm_stats"]["arm_beta"]["empirical_mean"]
            > post_status["arm_stats"]["arm_alpha"]["empirical_mean"]
        )
    )

    mean_bai_samples = sum(bai_samples_list) / num_runs
    mean_uni_samples = sum(uni_samples_list) / num_runs
    mean_bai_cost = sum(bai_cost_list) / num_runs
    mean_uni_cost = sum(uni_cost_list) / num_runs
    misid_rate = misidentifications / num_runs
    sample_savings_ratio = mean_uni_samples / max(mean_bai_samples, 1e-12)
    cost_savings_ratio = mean_uni_cost / max(mean_bai_cost, 1e-12)

    body = {
        "schema_version": SCHEMA_VERSION,
        "seed": seed,
        "num_runs": num_runs,
        "delta": delta,
        "empirical_misidentification_rate": misid_rate,
        "misidentification_bound_ok": misid_rate <= delta,
        "mean_bai_samples": mean_bai_samples,
        "mean_uniform_samples": mean_uni_samples,
        "sample_savings_ratio": sample_savings_ratio,
        "mean_bai_cost": mean_bai_cost,
        "mean_uniform_cost": mean_uni_cost,
        "cost_savings_ratio": cost_savings_ratio,
        "shift_detected": shift_detected,
        "shift_recovered_new_best": shift_recovered_new_best,
        "shift_receipt_count": len(shift_router.shift_receipts),
    }
    return BenchmarkResult(
        **body,
        digest_sha256=_sha256_canonical(body),
    )


def verify_f8_invariants(
    *,
    seed: int = 42,
    num_runs: int = 150,
    delta: float = DEFAULT_DELTA,
) -> dict[str, Any]:
    """Verify F8 predictability, error bound, sample efficiency, and shift recovery."""
    # Predictability check: bet fractions must be strictly 0.0 before first observation
    # and independent of the forthcoming reward r_t.
    proc_a = PairwiseGRAPAEProcess("w", "l")
    proc_b = PairwiseGRAPAEProcess("w", "l")
    init_bet_i = proc_a.predict_bet_fraction("i")
    init_bet_j = proc_a.predict_bet_fraction("j")
    proc_a.update("i", 1.0)
    proc_b.update("i", 1.0)
    bet_before_0 = proc_a.predict_bin_bets("i")
    bet_before_1 = proc_b.predict_bin_bets("i")
    proc_a.update("i", 0.0)
    proc_b.update("i", 1.0)
    predictability_ok = (
        init_bet_i == 0.0
        and init_bet_j == 0.0
        and bet_before_0 == bet_before_1
        and all(b >= 0.0 for b in bet_before_0)
    )

    bench = run_bai_benchmark(seed=seed, num_runs=num_runs, delta=delta)
    sample_efficiency_ok = (
        bench.sample_savings_ratio >= 2.0 and bench.cost_savings_ratio >= 2.0
    )
    shift_recovery_ok = bench.shift_detected and bench.shift_recovered_new_best
    checks = {
        "predictability_ok": predictability_ok,
        "misidentification_bound_ok": bench.misidentification_bound_ok,
        "sample_efficiency_ok": sample_efficiency_ok,
        "shift_recovery_ok": shift_recovery_ok,
    }
    all_ok = all(checks.values())
    payload = {
        "ok": all_ok,
        "checks": checks,
        "benchmark": bench.to_dict(),
    }
    payload["digest_sha256"] = _sha256_canonical(payload)
    return payload
