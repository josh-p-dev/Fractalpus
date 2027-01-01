"""Correlated Conformal Quorum Fusion (Pure Python 3.10+ Stdlib).

Provides clone-invariant, decorrelated log-odds aggregation of verifier
probabilities paired with Mondrian split-conformal 3-outcome gating
(``act`` / ``hold`` / ``escalate``) and deterministic SHA-256 receipts.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.epistemic_calibration.abstention_policy import (
    AbstentionPolicyReceiptV1,
    CalibratedAbstentionPolicy,
    CalibrationSummary,
    summarize_calibration,
)
from fractalpus.epistemic_calibration.verifier_brier_engine import (
    OnlineVerifierBrierTracker,
    VerifierBrierDriftSnapshot,
)


def _validate_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a non-empty string, got {type(value).__name__}")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{name} must be a non-empty string")
    return stripped


def _to_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite float, got {value!r}")
    try:
        fval = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite float, got {value!r}") from exc
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite float, got {value!r}")
    return fval


def _validate_probability(value: Any, name: str = "probability") -> float:
    fval = _to_finite_float(value, name)
    if fval < 0.0 or fval > 1.0:
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}")
    return fval


def _validate_alpha(value: Any, name: str = "alpha") -> float:
    fval = _to_finite_float(value, name)
    if not (0.0 < fval < 1.0):
        raise ValueError(f"{name} must be a finite float in (0, 1), got {value!r}")
    return fval


def _validate_outcome(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
        raise ValueError(f"outcome must be 0 or 1 (not bool), got {value!r}")
    return value


def _validate_verifier_ids(verifier_ids: Sequence[str]) -> list[str]:
    if not verifier_ids:
        raise ValueError("verifier_ids must be non-empty")
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw_id in verifier_ids:
        vid = _validate_non_empty_str(raw_id, "verifier_id")
        if vid in seen:
            raise ValueError(f"duplicate verifier_id: {vid!r}")
        seen.add(vid)
        cleaned.append(vid)
    return cleaned


def _clip(value: float, low: float, high: float) -> float:
    if value < low:
        return low
    if value > high:
        return high
    return value


def _logit(prob: float, eps: float) -> float:
    p = _clip(prob, eps, 1.0 - eps)
    return math.log(p / (1.0 - p))


def _sigmoid(log_odds: float) -> float:
    if log_odds >= 0.0:
        z = math.exp(-log_odds)
        return 1.0 / (1.0 + z)
    z = math.exp(log_odds)
    return z / (1.0 + z)


def _solve_linear_gauss_jordan(matrix: list[list[float]], rhs: list[float]) -> list[float] | None:
    """Solve ``matrix @ x = rhs`` using Gauss-Jordan with partial pivoting."""
    n = len(rhs)
    aug = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]

    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot_row][col]) < 1e-14:
            return None
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]

        pivot = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= pivot

        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                aug[r][j] -= factor * aug[col][j]

    return [aug[i][n] for i in range(n)]


def _project_onto_simplex(v: list[float]) -> list[float]:
    """Euclidean projection onto the probability simplex ``{w >= 0, sum(w) = 1}``."""
    n = len(v)
    if n == 1:
        return [1.0]
    u = sorted(v, reverse=True)
    cssv = 0.0
    rho = 0
    for i in range(n):
        cssv += u[i]
        t = (cssv - 1.0) / (i + 1)
        if u[i] - t > 0.0:
            rho = i
    theta = (sum(u[: rho + 1]) - 1.0) / (rho + 1)
    proj = [max(0.0, x - theta) for x in v]
    total = sum(proj)
    if total <= 0.0:
        return [1.0 / n] * n
    return [x / total for x in proj]


def _matvec(matrix: list[list[float]], vec: list[float]) -> list[float]:
    return [sum(row[j] * vec[j] for j in range(len(vec))) for row in matrix]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _solve_simplex_qp(
    matrix: list[list[float]],
    *,
    max_iter: int = 5000,
    tol: float = 1e-11,
) -> list[float]:
    """Minimize ``w^T A w`` subject to ``w >= 0, sum(w) = 1`` via projected gradient."""
    n = len(matrix)
    if n == 1:
        return [1.0]

    # Lipschitz upper bound for grad(0.5 * w^T A w) = A w via Gershgorin bound.
    lipschitz = max(sum(abs(x) for x in row) for row in matrix)
    step = 1.0 / max(lipschitz, 1e-12)

    w = [1.0 / n] * n
    aw = _matvec(matrix, w)
    y = w[:]
    t = 1.0

    for _ in range(max_iter):
        grad = _matvec(matrix, y)
        candidate = _project_onto_simplex([y[i] - step * grad[i] for i in range(n)])
        diff = [candidate[i] - w[i] for i in range(n)]
        max_change = max(abs(d) for d in diff)

        # Restart Nesterov momentum if objective increases (adaptive restart).
        cand_aw = _matvec(matrix, candidate)
        if _dot(candidate, cand_aw) > _dot(w, aw) + 1e-15:
            grad_w = aw
            candidate = _project_onto_simplex([w[i] - step * grad_w[i] for i in range(n)])
            diff = [candidate[i] - w[i] for i in range(n)]
            max_change = max(abs(d) for d in diff)
            cand_aw = _matvec(matrix, candidate)
            y = candidate[:]
            t = 1.0
        else:
            t_next = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * t * t))
            beta = (t - 1.0) / t_next
            y = [candidate[i] + beta * (candidate[i] - w[i]) for i in range(n)]
            t = t_next

        w = candidate
        aw = cand_aw
        if max_change < tol:
            break

    w = [0.0 if x < 0.0 else x for x in w]
    total = sum(w)
    if total <= 0.0:
        return [1.0 / n] * n
    return [x / total for x in w]


def _canonical_receipt_id(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class VerifierObservation:
    """Single verifier probability observation for a target event."""

    verifier_id: str
    probability: float
    stratum: str = "default"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        vid = _validate_non_empty_str(self.verifier_id, "verifier_id")
        prob = _validate_probability(self.probability, "probability")
        stratum = _validate_non_empty_str(self.stratum, "stratum")
        if not isinstance(self.metadata, dict):
            raise ValueError(f"metadata must be a dict, got {type(self.metadata).__name__}")
        object.__setattr__(self, "verifier_id", vid)
        object.__setattr__(self, "probability", prob)
        object.__setattr__(self, "stratum", stratum)


@dataclass(frozen=True)
class CalibrationSample:
    """Historical observation mapping verifier IDs to probabilities with binary outcome."""

    verifier_probs: dict[str, float]
    outcome: int
    stratum: str = "default"

    def __post_init__(self) -> None:
        if not isinstance(self.verifier_probs, dict) or not self.verifier_probs:
            raise ValueError("verifier_probs must be a non-empty dict")
        cleaned: dict[str, float] = {}
        for raw_vid, raw_prob in self.verifier_probs.items():
            vid = _validate_non_empty_str(raw_vid, "verifier_id")
            prob = _validate_probability(raw_prob, f"verifier_probs[{vid!r}]")
            if vid in cleaned:
                raise ValueError(f"duplicate verifier_id after stripping: {vid!r}")
            cleaned[vid] = prob
        outcome = _validate_outcome(self.outcome)
        stratum = _validate_non_empty_str(self.stratum, "stratum")
        object.__setattr__(self, "verifier_probs", cleaned)
        object.__setattr__(self, "outcome", outcome)
        object.__setattr__(self, "stratum", stratum)


@dataclass(frozen=True)
class QuorumFusionReceiptV1:
    """Deterministic audit receipt emitted by :class:`CorrelatedConformalQuorumFusion`."""

    receipt_id: str
    stratum: str
    verifier_ids: tuple[str, ...]
    raw_weights: dict[str, float]
    effective_sample_size: float
    fused_log_odds: float
    fused_probability: float
    alpha: float
    conformal_quantile: float
    conformal_set: tuple[int, ...]
    decision: str
    correlation_matrix: dict[str, dict[str, float]]
    max_off_diagonal_corr: float
    clone_clusters: tuple[tuple[str, ...], ...]
    calibration_n: int
    stratum_calibration_n: int
    schema_version: str = "QuorumFusionReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "stratum": self.stratum,
            "verifier_ids": list(self.verifier_ids),
            "raw_weights": dict(self.raw_weights),
            "effective_sample_size": self.effective_sample_size,
            "fused_log_odds": self.fused_log_odds,
            "fused_probability": self.fused_probability,
            "alpha": self.alpha,
            "conformal_quantile": self.conformal_quantile,
            "conformal_set": list(self.conformal_set),
            "decision": self.decision,
            "correlation_matrix": {
                row_id: dict(row_vals) for row_id, row_vals in self.correlation_matrix.items()
            },
            "max_off_diagonal_corr": self.max_off_diagonal_corr,
            "clone_clusters": [list(cluster) for cluster in self.clone_clusters],
            "calibration_n": self.calibration_n,
            "stratum_calibration_n": self.stratum_calibration_n,
        }


class CorrelatedConformalQuorumFusion:
    """Decorrelated log-odds quorum fusion with Mondrian split-conformal gating."""

    def __init__(
        self,
        *,
        alpha: float = 0.1,
        min_stratum_samples: int = 5,
        ridge: float = 1e-4,
        clone_corr_threshold: float = 0.85,
        shrinkage: float = 0.0,
        logit_eps: float = 1e-6,
        brier_tracker: OnlineVerifierBrierTracker | None = None,
    ) -> None:
        self.alpha = _validate_alpha(alpha, "alpha")

        if isinstance(min_stratum_samples, bool) or not isinstance(min_stratum_samples, int):
            raise ValueError(
                f"min_stratum_samples must be an int >= 1, got {min_stratum_samples!r}"
            )
        if min_stratum_samples < 1:
            raise ValueError(
                f"min_stratum_samples must be >= 1, got {min_stratum_samples!r}"
            )
        self.min_stratum_samples = min_stratum_samples

        ridge_f = _to_finite_float(ridge, "ridge")
        if ridge_f <= 0.0:
            raise ValueError(f"ridge must be > 0, got {ridge!r}")
        self.ridge = ridge_f

        clone_f = _to_finite_float(clone_corr_threshold, "clone_corr_threshold")
        if clone_f < -1.0 or clone_f > 1.0:
            raise ValueError(
                f"clone_corr_threshold must be in [-1, 1], got {clone_corr_threshold!r}"
            )
        self.clone_corr_threshold = clone_f

        shrink_f = _to_finite_float(shrinkage, "shrinkage")
        if not (0.0 <= shrink_f < 1.0):
            raise ValueError(f"shrinkage must be in [0, 1), got {shrinkage!r}")
        self.shrinkage = shrink_f

        eps_f = _to_finite_float(logit_eps, "logit_eps")
        if not (0.0 < eps_f < 0.5):
            raise ValueError(f"logit_eps must be in (0, 0.5), got {logit_eps!r}")
        self.logit_eps = eps_f
        self.brier_tracker = brier_tracker

        self._calibration_samples: list[CalibrationSample] = []

    def fit_calibration(self, samples: Sequence[CalibrationSample]) -> None:
        validated: list[CalibrationSample] = []
        for sample in samples:
            if not isinstance(sample, CalibrationSample):
                raise ValueError(
                    f"expected CalibrationSample, got {type(sample).__name__}"
                )
            validated.append(sample)
        self._calibration_samples = validated

    def add_calibration_sample(self, sample: CalibrationSample) -> None:
        if not isinstance(sample, CalibrationSample):
            raise ValueError(f"expected CalibrationSample, got {type(sample).__name__}")
        self._calibration_samples.append(sample)

    def compute_correlation_matrix(
        self, verifier_ids: Sequence[str]
    ) -> dict[str, dict[str, float]]:
        """Empirical pairwise Pearson correlation of residuals ``p - y``."""
        ids = _validate_verifier_ids(verifier_ids)
        matrix: dict[str, dict[str, float]] = {vid: {v2: 0.0 for v2 in ids} for vid in ids}
        for vid in ids:
            matrix[vid][vid] = 1.0

        k = len(ids)
        for i in range(k):
            vi = ids[i]
            for j in range(i + 1, k):
                vj = ids[j]
                res_i: list[float] = []
                res_j: list[float] = []
                outcomes: list[int] = []
                for sample in self._calibration_samples:
                    if vi in sample.verifier_probs and vj in sample.verifier_probs:
                        y = sample.outcome
                        yf = float(y)
                        res_i.append(sample.verifier_probs[vi] - yf)
                        res_j.append(sample.verifier_probs[vj] - yf)
                        outcomes.append(y)

                n = len(res_i)
                if n < 2:
                    corr = 0.0
                else:
                    identical_raw = all(
                        abs(ri - rj) <= 1e-12 for ri, rj in zip(res_i, res_j)
                    )
                    idx0 = [idx for idx, y in enumerate(outcomes) if y == 0]
                    idx1 = [idx for idx, y in enumerate(outcomes) if y == 1]
                    if idx0 and idx1:
                        # Remove shared outcome-conditional bias so independent verifiers
                        # are not spuriously correlated by the common -y sign shift.
                        mean_i0 = sum(res_i[idx] for idx in idx0) / len(idx0)
                        mean_j0 = sum(res_j[idx] for idx in idx0) / len(idx0)
                        mean_i1 = sum(res_i[idx] for idx in idx1) / len(idx1)
                        mean_j1 = sum(res_j[idx] for idx in idx1) / len(idx1)
                        centered_i = [
                            res_i[idx] - (mean_i0 if outcomes[idx] == 0 else mean_i1)
                            for idx in range(n)
                        ]
                        centered_j = [
                            res_j[idx] - (mean_j0 if outcomes[idx] == 0 else mean_j1)
                            for idx in range(n)
                        ]
                    else:
                        mean_i = sum(res_i) / n
                        mean_j = sum(res_j) / n
                        centered_i = [ri - mean_i for ri in res_i]
                        centered_j = [rj - mean_j for rj in res_j]

                    cov = 0.0
                    var_i = 0.0
                    var_j = 0.0
                    for di, dj in zip(centered_i, centered_j):
                        cov += di * dj
                        var_i += di * di
                        var_j += dj * dj

                    if var_i <= 1e-24 or var_j <= 1e-24:
                        corr = 1.0 if identical_raw else 0.0
                    else:
                        corr = cov / math.sqrt(var_i * var_j)

                corr = _clip(corr, -1.0, 1.0)
                if self.shrinkage > 0.0:
                    corr *= 1.0 - self.shrinkage
                corr = _clip(corr, -1.0, 1.0)

                matrix[vi][vj] = corr
                matrix[vj][vi] = corr

        return matrix

    def compute_decorrelated_weights(
        self,
        verifier_ids: Sequence[str],
        correlation_matrix: Mapping[str, Mapping[str, float]] | None = None,
    ) -> tuple[dict[str, float], float]:
        """Solve ``argmin_{w >= 0, sum(w) = 1} w^T (Sigma + ridge * I) w``."""
        ids = _validate_verifier_ids(verifier_ids)
        k = len(ids)
        if k == 1:
            return ({ids[0]: 1.0}, 1.0)

        corr = (
            self.compute_correlation_matrix(ids)
            if correlation_matrix is None
            else correlation_matrix
        )

        sigma: list[list[float]] = []
        for i, vi in enumerate(ids):
            row: list[float] = []
            for j, vj in enumerate(ids):
                if i == j:
                    row.append(1.0)
                else:
                    raw = _to_finite_float(
                        corr[vi][vj], f"correlation_matrix[{vi!r}][{vj!r}]"
                    )
                    raw_sym_peer = _to_finite_float(
                        corr[vj][vi], f"correlation_matrix[{vj!r}][{vi!r}]"
                    )
                    raw_sym = 0.5 * (raw + raw_sym_peer)
                    row.append(_clip(raw_sym, -1.0, 1.0))
            sigma.append(row)

        reg = [
            [sigma[i][j] + (self.ridge if i == j else 0.0) for j in range(k)]
            for i in range(k)
        ]

        ones = [1.0] * k
        gls_sol = _solve_linear_gauss_jordan(reg, ones)
        if gls_sol is not None and all(math.isfinite(x) and x >= -1e-12 for x in gls_sol):
            w_raw = [0.0 if x < 0.0 else x for x in gls_sol]
            total = sum(w_raw)
            if total > 0.0:
                weights_vec = [x / total for x in w_raw]
            else:
                weights_vec = _solve_simplex_qp(reg)
        else:
            weights_vec = _solve_simplex_qp(reg)

        quad = _dot(weights_vec, _matvec(sigma, weights_vec))
        if quad <= 0.0:
            n_eff = float(k)
        else:
            n_eff = _clip(1.0 / quad, 1.0, float(k))

        weights = {ids[i]: weights_vec[i] for i in range(k)}
        return weights, n_eff

    def _fuse_sample(
        self, sample: CalibrationSample, weights: Mapping[str, float]
    ) -> float:
        shared = [vid for vid in weights if vid in sample.verifier_probs]
        if shared:
            total_w = sum(weights[vid] for vid in shared)
            if total_w > 0.0:
                log_odds = sum(
                    (weights[vid] / total_w)
                    * _logit(sample.verifier_probs[vid], self.logit_eps)
                    for vid in shared
                )
                return _sigmoid(log_odds)
            inv_n = 1.0 / len(shared)
            log_odds = sum(
                inv_n * _logit(sample.verifier_probs[vid], self.logit_eps) for vid in shared
            )
            return _sigmoid(log_odds)

        inv_n = 1.0 / len(sample.verifier_probs)
        log_odds = sum(
            inv_n * _logit(prob, self.logit_eps) for prob in sample.verifier_probs.values()
        )
        return _sigmoid(log_odds)

    def _find_clone_clusters(
        self, verifier_ids: Sequence[str], correlation_matrix: Mapping[str, Mapping[str, float]]
    ) -> tuple[tuple[str, ...], ...]:
        unvisited = set(verifier_ids)
        clusters: list[tuple[str, ...]] = []
        for start in sorted(verifier_ids):
            if start not in unvisited:
                continue
            stack = [start]
            component: list[str] = []
            unvisited.remove(start)
            while stack:
                node = stack.pop()
                component.append(node)
                for neighbor in list(unvisited):
                    if correlation_matrix[node][neighbor] >= self.clone_corr_threshold:
                        unvisited.remove(neighbor)
                        stack.append(neighbor)
            clusters.append(tuple(sorted(component)))
        clusters.sort()
        return tuple(clusters)

    def fuse(
        self,
        observations: Sequence[VerifierObservation],
        *,
        stratum: str | None = None,
        alpha: float | None = None,
        brier_weights: Mapping[str, float] | None = None,
    ) -> QuorumFusionReceiptV1:
        """Fuse verifier observations into a conformal-gated receipt."""
        if not observations:
            raise ValueError("observations must be non-empty")

        obs_list: list[VerifierObservation] = []
        seen_ids: set[str] = set()
        for obs in observations:
            if not isinstance(obs, VerifierObservation):
                raise ValueError(
                    f"expected VerifierObservation, got {type(obs).__name__}"
                )
            if obs.verifier_id in seen_ids:
                raise ValueError(f"duplicate verifier_id in observations: {obs.verifier_id!r}")
            seen_ids.add(obs.verifier_id)
            obs_list.append(obs)

        target_stratum = (
            obs_list[0].stratum
            if stratum is None
            else _validate_non_empty_str(stratum, "stratum")
        )
        target_alpha = self.alpha if alpha is None else _validate_alpha(alpha, "alpha")

        verifier_ids = tuple(obs.verifier_id for obs in obs_list)
        corr_matrix = self.compute_correlation_matrix(verifier_ids)
        raw_weights, n_eff = self.compute_decorrelated_weights(verifier_ids, corr_matrix)

        if brier_weights is None and self.brier_tracker is not None:
            brier_weights = self.brier_tracker.get_weights(verifier_ids)

        brier_zero_consensus = False
        if brier_weights is not None:
            if not isinstance(brier_weights, Mapping):
                raise ValueError(
                    f"brier_weights must be a Mapping or None, got {type(brier_weights).__name__}"
                )
            modulated: dict[str, float] = {}
            for vid in verifier_ids:
                w = _to_finite_float(
                    brier_weights.get(vid, 1.0), f"brier_weights[{vid!r}]"
                )
                if w < 0.0:
                    raise ValueError(
                        f"brier_weights[{vid!r}] must be >= 0, got {w!r}"
                    )
                modulated[vid] = raw_weights[vid] * w
            total_mod = sum(modulated.values())
            if total_mod > 0.0 and math.isfinite(total_mod):
                raw_weights = {vid: modulated[vid] / total_mod for vid in verifier_ids}
            else:
                brier_zero_consensus = True

        fused_log_odds = sum(
            raw_weights[obs.verifier_id] * _logit(obs.probability, self.logit_eps)
            for obs in obs_list
        )
        fused_probability = _sigmoid(fused_log_odds)

        calibration_n = len(self._calibration_samples)
        stratum_samples = [s for s in self._calibration_samples if s.stratum == target_stratum]
        stratum_calibration_n = len(stratum_samples)

        active_pool = (
            stratum_samples
            if stratum_calibration_n >= self.min_stratum_samples
            else self._calibration_samples
        )

        if not active_pool:
            conformal_quantile = 1.0
        else:
            scores = sorted(
                abs(float(sample.outcome) - self._fuse_sample(sample, raw_weights))
                for sample in active_pool
            )
            n = len(scores)
            rank = math.ceil((n + 1) * (1.0 - target_alpha))
            conformal_quantile = 1.0 if rank > n else scores[max(0, rank - 1)]

        conformal_set = tuple(
            y for y in (0, 1) if abs(float(y) - fused_probability) <= conformal_quantile
        )
        if brier_zero_consensus:
            # Fail closed: zero total effective weight cannot justify act/hold.
            conformal_set = (0, 1)
            decision = "escalate"
        elif conformal_set == (1,):
            decision = "act"
        elif conformal_set == (0,):
            decision = "hold"
        else:
            decision = "escalate"

        if len(verifier_ids) <= 1:
            max_off_diag = 0.0
        else:
            max_off_diag = max(
                corr_matrix[vi][vj]
                for i, vi in enumerate(verifier_ids)
                for j, vj in enumerate(verifier_ids)
                if i != j
            )

        clone_clusters = self._find_clone_clusters(verifier_ids, corr_matrix)

        payload: dict[str, Any] = {
            "schema_version": "QuorumFusionReceiptV1",
            "stratum": target_stratum,
            "verifier_ids": list(verifier_ids),
            "raw_weights": dict(raw_weights),
            "effective_sample_size": n_eff,
            "fused_log_odds": fused_log_odds,
            "fused_probability": fused_probability,
            "alpha": target_alpha,
            "conformal_quantile": conformal_quantile,
            "conformal_set": list(conformal_set),
            "decision": decision,
            "correlation_matrix": {
                row_id: dict(row_vals) for row_id, row_vals in corr_matrix.items()
            },
            "max_off_diagonal_corr": max_off_diag,
            "clone_clusters": [list(cluster) for cluster in clone_clusters],
            "calibration_n": calibration_n,
            "stratum_calibration_n": stratum_calibration_n,
        }
        receipt_id = _canonical_receipt_id(payload)

        return QuorumFusionReceiptV1(
            schema_version="QuorumFusionReceiptV1",
            receipt_id=receipt_id,
            stratum=target_stratum,
            verifier_ids=verifier_ids,
            raw_weights=raw_weights,
            effective_sample_size=n_eff,
            fused_log_odds=fused_log_odds,
            fused_probability=fused_probability,
            alpha=target_alpha,
            conformal_quantile=conformal_quantile,
            conformal_set=conformal_set,
            decision=decision,
            correlation_matrix=corr_matrix,
            max_off_diagonal_corr=max_off_diag,
            clone_clusters=clone_clusters,
            calibration_n=calibration_n,
            stratum_calibration_n=stratum_calibration_n,
        )

    def fuse_with_abstention(
        self,
        observations: Sequence[VerifierObservation],
        *,
        abstention_policy: CalibratedAbstentionPolicy | None = None,
        stratum: str | None = None,
        alpha: float | None = None,
        brier_weights: Mapping[str, float] | None = None,
        drift_detected: bool = False,
    ) -> tuple[QuorumFusionReceiptV1, AbstentionPolicyReceiptV1]:
        """Fuse verifier observations and evaluate a calibrated abstention policy receipt."""
        if not isinstance(drift_detected, bool):
            raise ValueError(f"drift_detected must be a bool, got {type(drift_detected).__name__}")
        policy = (
            abstention_policy
            if abstention_policy is not None
            else CalibratedAbstentionPolicy()
        )
        if not isinstance(policy, CalibratedAbstentionPolicy):
            raise ValueError(
                f"abstention_policy must be CalibratedAbstentionPolicy or None, "
                f"got {type(policy).__name__}"
            )
        receipt = self.fuse(
            observations,
            stratum=stratum,
            alpha=alpha,
            brier_weights=brier_weights,
        )
        stratum_samples = [s for s in self._calibration_samples if s.stratum == receipt.stratum]
        active_pool = (
            stratum_samples
            if len(stratum_samples) >= self.min_stratum_samples
            else self._calibration_samples
        )
        if active_pool:
            probs = [self._fuse_sample(sample, receipt.raw_weights) for sample in active_pool]
            outcomes = [sample.outcome for sample in active_pool]
            summary = summarize_calibration(
                probs,
                outcomes,
                num_bins=policy.config.num_ece_bins,
                drift_detected=drift_detected,
            )
        else:
            summary = CalibrationSummary(
                brier_score=1.0,
                ece=1.0,
                sample_count=0,
                num_bins=policy.config.num_ece_bins,
                drift_detected=drift_detected,
            )
        abstention_receipt = policy.evaluate(
            receipt.fused_probability,
            receipt.conformal_set,
            calibration_summary=summary,
            drift_detected=drift_detected,
        )
        return receipt, abstention_receipt


def run_canonical_clone_invariance_check() -> dict[str, Any]:
    """Run deterministic falsification check: 10 correlated clones + 1 independent."""
    rng = random.Random(20261010)
    clone_ids = [f"clone_{i:02d}" for i in range(10)]
    independent_id = "independent_adv"

    samples: list[CalibrationSample] = []
    for _ in range(300):
        outcome = 1 if rng.random() < 0.5 else 0
        clone_fail = rng.random() < 0.12
        clone_center = 0.96 if (1 - outcome if clone_fail else outcome) else 0.04
        ind_fail = rng.random() < 0.12
        ind_center = 0.96 if (1 - outcome if ind_fail else outcome) else 0.04
        probs: dict[str, float] = {}
        for cid in clone_ids:
            jitter = rng.gauss(0.0, 0.015)
            probs[cid] = _clip(clone_center + jitter, 0.005, 0.995)
        probs[independent_id] = _clip(ind_center + rng.gauss(0.0, 0.015), 0.005, 0.995)
        samples.append(CalibrationSample(verifier_probs=probs, outcome=outcome, stratum="default"))

    fusion = CorrelatedConformalQuorumFusion(alpha=0.1, clone_corr_threshold=0.85)
    fusion.fit_calibration(samples)

    observations = [
        VerifierObservation(verifier_id=cid, probability=0.95) for cid in clone_ids
    ]
    observations.append(VerifierObservation(verifier_id=independent_id, probability=0.05))
    receipt = fusion.fuse(observations)

    combined_clone_weight = sum(receipt.raw_weights[cid] for cid in clone_ids)
    independent_weight = receipt.raw_weights[independent_id]
    ratio = (
        combined_clone_weight / independent_weight
        if independent_weight > 0.0
        else float("inf")
    )

    expected_clone_cluster = tuple(sorted(clone_ids))
    clone_cluster_detected = expected_clone_cluster in receipt.clone_clusters

    violations: list[str] = []
    if ratio > 1.15:
        violations.append(
            f"clone_to_independent_ratio {ratio:.4f} exceeded threshold 1.15"
        )
    if receipt.effective_sample_size >= 2.5:
        violations.append(
            f"effective_sample_size {receipt.effective_sample_size:.4f} must be < 2.5"
        )
    if not clone_cluster_detected:
        violations.append(
            f"10-clone cluster not detected in clone_clusters={receipt.clone_clusters!r}"
        )

    return {
        "passed": len(violations) == 0,
        "clone_to_independent_ratio": ratio,
        "combined_clone_weight": combined_clone_weight,
        "independent_weight": independent_weight,
        "effective_sample_size": receipt.effective_sample_size,
        "receipt": receipt.to_dict(),
        "violations": violations,
    }


@dataclass(frozen=True)
class OnlineConformalQuorumDecision:
    """Decision record emitted by :class:`OnlineConformalQuorumFusion`."""

    receipt_id: str
    stratum: str
    verifier_ids: tuple[str, ...]
    brier_weights: dict[str, float]
    fused_weights: dict[str, float]
    fused_probability: float
    target_alpha: float
    adaptive_alpha: float
    conformal_quantile: float
    conformal_set: tuple[int, ...]
    decision: str
    drifted_verifiers: tuple[str, ...]
    empirical_error_rate: float
    step_count: int
    schema_version: str = "OnlineConformalQuorumDecisionV1"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "stratum": self.stratum,
            "verifier_ids": list(self.verifier_ids),
            "brier_weights": dict(self.brier_weights),
            "fused_weights": dict(self.fused_weights),
            "fused_probability": self.fused_probability,
            "target_alpha": self.target_alpha,
            "adaptive_alpha": self.adaptive_alpha,
            "conformal_quantile": self.conformal_quantile,
            "conformal_set": list(self.conformal_set),
            "decision": self.decision,
            "drifted_verifiers": list(self.drifted_verifiers),
            "empirical_error_rate": self.empirical_error_rate,
            "step_count": self.step_count,
        }


class OnlineConformalQuorumFusion:
    """Online conformal prediction-set quorum fusion with Brier weights & adaptive alpha."""

    def __init__(
        self,
        *,
        target_alpha: float = 0.1,
        gamma: float = 0.05,
        min_stratum_samples: int = 5,
        calibration_window: int | None = None,
        ridge: float = 1e-4,
        clone_corr_threshold: float = 0.85,
        brier_tracker: OnlineVerifierBrierTracker | None = None,
    ) -> None:
        self.target_alpha = _validate_alpha(target_alpha, "target_alpha")

        gamma_f = _to_finite_float(gamma, "gamma")
        if gamma_f < 0.0:
            raise ValueError(f"gamma must be a finite float >= 0, got {gamma!r}")
        self.gamma = gamma_f

        if isinstance(min_stratum_samples, bool) or not isinstance(min_stratum_samples, int):
            raise ValueError(
                f"min_stratum_samples must be an int >= 1, got {min_stratum_samples!r}"
            )
        if min_stratum_samples < 1:
            raise ValueError(
                f"min_stratum_samples must be >= 1, got {min_stratum_samples!r}"
            )
        self.min_stratum_samples = min_stratum_samples

        if calibration_window is not None:
            if isinstance(calibration_window, bool) or not isinstance(calibration_window, int):
                raise ValueError(
                    f"calibration_window must be an int >= 1 or None, got {calibration_window!r}"
                )
            if calibration_window < 1:
                raise ValueError(
                    f"calibration_window must be >= 1, got {calibration_window!r}"
                )
        self.calibration_window = calibration_window

        self.brier_tracker = (
            brier_tracker if brier_tracker is not None else OnlineVerifierBrierTracker()
        )
        self.quorum_fusion = CorrelatedConformalQuorumFusion(
            alpha=self.target_alpha,
            min_stratum_samples=self.min_stratum_samples,
            ridge=ridge,
            clone_corr_threshold=clone_corr_threshold,
            brier_tracker=self.brier_tracker,
        )

        self._stratum_alpha: dict[str, float] = {}
        self._stratum_steps: dict[str, int] = {}
        self._stratum_errors: dict[str, float] = {}

    def fuse_and_decide(
        self,
        observations: Sequence[VerifierObservation],
        *,
        stratum: str | None = None,
    ) -> OnlineConformalQuorumDecision:
        """Fuse observations using Brier-calibrated weights and adaptive conformal alpha."""
        if not observations:
            raise ValueError("observations must be non-empty")

        obs_list: list[VerifierObservation] = []
        for obs in observations:
            if not isinstance(obs, VerifierObservation):
                raise ValueError(
                    f"expected VerifierObservation, got {type(obs).__name__}"
                )
            obs_list.append(obs)

        target_stratum = (
            obs_list[0].stratum
            if stratum is None
            else _validate_non_empty_str(stratum, "stratum")
        )
        verifier_ids = tuple(obs.verifier_id for obs in obs_list)
        adaptive_alpha = self._stratum_alpha.get(target_stratum, self.target_alpha)
        brier_weights = self.brier_tracker.get_weights(verifier_ids)

        receipt = self.quorum_fusion.fuse(
            obs_list,
            stratum=target_stratum,
            alpha=adaptive_alpha,
            brier_weights=brier_weights,
        )

        if receipt.conformal_set == (1,):
            decision = "accept"
        elif receipt.conformal_set == (0,):
            decision = "reject"
        else:
            decision = "abstain"

        drifted_verifiers = tuple(
            vid
            for vid in receipt.verifier_ids
            if self.brier_tracker.get_snapshot(vid).drift_detected
        )
        step_count = self._stratum_steps.get(target_stratum, 0)
        error_count = self._stratum_errors.get(target_stratum, 0.0)
        empirical_error_rate = (error_count / step_count) if step_count > 0 else 0.0

        return OnlineConformalQuorumDecision(
            receipt_id=receipt.receipt_id,
            stratum=receipt.stratum,
            verifier_ids=receipt.verifier_ids,
            brier_weights=dict(brier_weights),
            fused_weights=dict(receipt.raw_weights),
            fused_probability=receipt.fused_probability,
            target_alpha=self.target_alpha,
            adaptive_alpha=adaptive_alpha,
            conformal_quantile=receipt.conformal_quantile,
            conformal_set=receipt.conformal_set,
            decision=decision,
            drifted_verifiers=drifted_verifiers,
            empirical_error_rate=empirical_error_rate,
            step_count=step_count,
        )

    def observe_outcome(
        self,
        observations: Sequence[VerifierObservation] | Mapping[str, float],
        outcome: int,
        *,
        stratum: str = "default",
        decision: OnlineConformalQuorumDecision | None = None,
    ) -> dict[str, Any]:
        """Observe ground-truth outcome and update Brier tracker, calibration, and alpha."""
        validated_outcome = _validate_outcome(outcome)
        target_stratum = _validate_non_empty_str(stratum, "stratum")

        probs: dict[str, float] = {}
        obs_list: list[VerifierObservation] = []
        if isinstance(observations, Mapping):
            if not observations:
                raise ValueError("observations must be non-empty")
            for raw_vid, raw_prob in observations.items():
                vid = _validate_non_empty_str(raw_vid, "verifier_id")
                prob = _validate_probability(raw_prob, f"observations[{vid!r}]")
                if vid in probs:
                    raise ValueError(f"duplicate verifier_id: {vid!r}")
                probs[vid] = prob
                obs_list.append(
                    VerifierObservation(
                        verifier_id=vid,
                        probability=prob,
                        stratum=target_stratum,
                    )
                )
        else:
            if not observations:
                raise ValueError("observations must be non-empty")
            for obs in observations:
                if not isinstance(obs, VerifierObservation):
                    raise ValueError(
                        f"expected VerifierObservation, got {type(obs).__name__}"
                    )
                if obs.verifier_id in probs:
                    raise ValueError(
                        f"duplicate verifier_id in observations: {obs.verifier_id!r}"
                    )
                probs[obs.verifier_id] = obs.probability
                obs_list.append(obs)

        if decision is None:
            decision = self.fuse_and_decide(obs_list, stratum=target_stratum)

        err_t = 0.0 if validated_outcome in decision.conformal_set else 1.0

        brier_snapshots: dict[str, VerifierBrierDriftSnapshot] = (
            self.brier_tracker.update_batch(probs, validated_outcome)
        )

        self.quorum_fusion.add_calibration_sample(
            CalibrationSample(
                verifier_probs=probs,
                outcome=validated_outcome,
                stratum=target_stratum,
            )
        )
        if (
            self.calibration_window is not None
            and len(self.quorum_fusion._calibration_samples) > self.calibration_window
        ):
            self.quorum_fusion._calibration_samples = (
                self.quorum_fusion._calibration_samples[-self.calibration_window :]
            )

        alpha_before = self._stratum_alpha.get(target_stratum, self.target_alpha)
        alpha_after = _clip(
            alpha_before + self.gamma * (self.target_alpha - err_t),
            1e-4,
            0.99,
        )
        self._stratum_alpha[target_stratum] = alpha_after

        step_count = self._stratum_steps.get(target_stratum, 0) + 1
        error_count = self._stratum_errors.get(target_stratum, 0.0) + err_t
        self._stratum_steps[target_stratum] = step_count
        self._stratum_errors[target_stratum] = error_count
        empirical_error_rate = error_count / step_count

        return {
            "stratum": target_stratum,
            "outcome": validated_outcome,
            "decision": decision.decision,
            "conformal_set": list(decision.conformal_set),
            "err_t": err_t,
            "adaptive_alpha_before": alpha_before,
            "adaptive_alpha_after": alpha_after,
            "empirical_error_rate": empirical_error_rate,
            "step_count": step_count,
            "brier_snapshots": {
                vid: snap.to_dict() for vid, snap in brier_snapshots.items()
            },
        }

    def get_stratum_state(self, stratum: str = "default") -> dict[str, Any]:
        """Return current adaptive conformal state for ``stratum``."""
        target_stratum = _validate_non_empty_str(stratum, "stratum")
        step_count = self._stratum_steps.get(target_stratum, 0)
        error_count = self._stratum_errors.get(target_stratum, 0.0)
        empirical_error_rate = (error_count / step_count) if step_count > 0 else 0.0
        return {
            "stratum": target_stratum,
            "target_alpha": self.target_alpha,
            "adaptive_alpha": self._stratum_alpha.get(target_stratum, self.target_alpha),
            "step_count": step_count,
            "error_count": error_count,
            "empirical_error_rate": empirical_error_rate,
        }


__all__ = [
    "CalibrationSample",
    "CorrelatedConformalQuorumFusion",
    "OnlineConformalQuorumDecision",
    "OnlineConformalQuorumFusion",
    "QuorumFusionReceiptV1",
    "VerifierObservation",
    "run_canonical_clone_invariance_check",
]
