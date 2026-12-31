"""Online per-risk-tier ACI / CRC conformal calibration gate.

Pure Python 3.10+ stdlib implementation with zero external dependencies.
Provides finite-sample empirical conformal thresholds per risk tier with
Adaptive Conformal Inference (ACI) online updates and fail-closed gating.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any
from urllib.parse import unquote
import base64
import re

VERIFICATION_TIERS: tuple[str, ...] = (
    "tier_1_blood_proof",
    "tier_2_bon_mav_quorum",
    "tier_3_astra_1pass",
)
ELIGIBLE_NATIVE_QUALITY_GATES: frozenset[str] = frozenset(
    {"anti-sandbag", "elegance", "oss-shield", "conformal-holdout", "proof-causal", "all"}
)
_CORE_RISK_TIERS: frozenset[str] = frozenset({"core_bus_hooks_security"})
_HIGH_RISK_TIERS: frozenset[str] = frozenset({"gh_ui", "core_bus_hooks_security"})
_HOLDOUT_LEAK_MARKERS: tuple[str, ...] = (
    ".ops/eval_holdout/",
    "holdout_secret_canary",
    "benchmarks/frontier_holdout_pack.json",
    "contamination_canary",
    "witness_solution",
)

RISK_TIERS: tuple[str, ...] = (
    "docs_lint",
    "unit_fix",
    "gh_ui",
    "core_bus_hooks_security",
)

FAIL_CLOSED_JEV_STATUSES: frozenset[str] = frozenset(
    {"partial", "error", "invalid", "unavailable"}
)

_TRUE_OUTCOME_LABELS = frozenset({"error", "fail", "failed", "failure", "incorrect", "bad", "miss"})
_FALSE_OUTCOME_LABELS = frozenset({"ok", "pass", "passed", "success", "correct", "good", "hit"})
_FAIL_CLOSED_VERIFICATION_STATES = frozenset(
    {
        "disagreed",
        "second_transport_failed",
        "second_response_invalid",
        "missing_choice",
        "timeout_or_budget",
    }
)


def _is_valid_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _clip(value: float, low: float, high: float) -> float:
    if not (_is_valid_number(value) and _is_valid_number(low) and _is_valid_number(high)):
        raise ValueError("_clip inputs must be finite numbers")
    return max(float(low), min(float(high), float(value)))


def _is_non_negative_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def _safe_unlink(
    path: Path | str,
    max_attempts: int = 4,
    base_delay: float = 0.01,
) -> None:
    """Remove a path with bounded retries for Windows lock contention."""
    target = os.fspath(path)
    attempts = max(1, max_attempts)
    for attempt in range(attempts):
        try:
            os.unlink(target)
            return
        except FileNotFoundError:
            return
        except (PermissionError, OSError):
            if attempt + 1 >= attempts:
                raise
            time.sleep(base_delay * (2**attempt))


def _atomic_replace_with_retry(
    src: Path | str,
    dst: Path | str,
    max_attempts: int = 8,
    base_delay: float = 0.01,
) -> None:
    """Atomically replace dst with src, retrying transient Windows lock errors."""
    src_path = os.fspath(src)
    dst_path = os.fspath(dst)
    attempts = max(1, max_attempts)
    for attempt in range(attempts):
        try:
            os.replace(src_path, dst_path)
            return
        except (PermissionError, OSError):
            if attempt + 1 >= attempts:
                raise
            time.sleep(base_delay * (2**attempt))


@dataclass(frozen=True)
class ConformalDecision:
    """Result of evaluating a single nonconformity score against a risk tier gate."""

    risk_tier: str
    nonconformity_score: float
    threshold: float | None
    alpha: float
    n_samples: int
    should_escalate: bool
    escalation_reason: str
    jev_status: str = "ok"


@dataclass(frozen=True)
class VerificationLadderDecision:
    """Adaptive verification-depth verdict selected from calibrated conformal risk."""

    tier: str
    tier_level: int
    risk_tier: str
    nonconformity_score: float
    effective_score: float
    threshold: float | None
    alpha: float
    n_samples: int
    brier_ece: float | None
    scar_proximity: float
    should_escalate: bool
    run_bon_mav: bool
    run_astra_1pass: bool
    reason: str
    jev_status: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier, "tier_level": self.tier_level, "risk_tier": self.risk_tier,
            "nonconformity_score": float(self.nonconformity_score) if _is_valid_number(self.nonconformity_score) else None,
            "effective_score": float(self.effective_score) if _is_valid_number(self.effective_score) else None,
            "threshold": float(self.threshold) if self.threshold is not None else None,
            "alpha": float(self.alpha), "n_samples": int(self.n_samples),
            "brier_ece": float(self.brier_ece) if self.brier_ece is not None and _is_valid_number(self.brier_ece) else None,
            "scar_proximity": float(self.scar_proximity) if _is_valid_number(self.scar_proximity) else None,
            "should_escalate": bool(self.should_escalate), "run_bon_mav": bool(self.run_bon_mav),
            "run_astra_1pass": bool(self.run_astra_1pass), "reason": self.reason, "jev_status": self.jev_status,
        }


@dataclass
class _TierState:
    scores: deque[float]
    alpha: float
    alpha_target: float
    total_seen: int = 0
    error_count: int = 0
    update_count: int = 0


class ConformalGate:
    """Online per-risk-tier ACI / CRC conformal calibration gate."""

    def __init__(
        self,
        *,
        alpha_target: float = 0.10,
        gamma: float = 0.05,
        alpha_min: float = 0.01,
        alpha_max: float = 0.50,
        window_size: int = 200,
        n_min: int = 10,
        per_tier_alpha_target: Mapping[str, float] | None = None,
    ) -> None:
        if not all(_is_valid_number(v) for v in (alpha_target, gamma, alpha_min, alpha_max)):
            raise ValueError("alpha_target, gamma, alpha_min, and alpha_max must be finite numbers")
        alpha_target = float(alpha_target)
        gamma = float(gamma)
        alpha_min = float(alpha_min)
        alpha_max = float(alpha_max)
        if not (0.0 < alpha_min <= alpha_target <= alpha_max < 1.0):
            raise ValueError("must satisfy 0 < alpha_min <= alpha_target <= alpha_max < 1")
        if gamma <= 0.0:
            raise ValueError("gamma must be > 0")
        if isinstance(window_size, bool) or not isinstance(window_size, int) or window_size < 1:
            raise ValueError("window_size must be an integer >= 1")
        if isinstance(n_min, bool) or not isinstance(n_min, int) or n_min < 1:
            raise ValueError("n_min must be an integer >= 1")

        tier_targets: dict[str, float] = {tier: alpha_target for tier in RISK_TIERS}
        if per_tier_alpha_target is not None:
            if not isinstance(per_tier_alpha_target, Mapping):
                raise ValueError("per_tier_alpha_target must be a mapping")
            for tier, target in per_tier_alpha_target.items():
                if tier not in RISK_TIERS:
                    raise ValueError(f"unknown risk_tier in per_tier_alpha_target: {tier!r}")
                if not _is_valid_number(target):
                    raise ValueError(f"per_tier_alpha_target[{tier!r}] must be finite")
                t_val = float(target)
                if not (alpha_min <= t_val <= alpha_max):
                    raise ValueError(
                        f"per_tier_alpha_target[{tier!r}]={t_val} must be in [{alpha_min}, {alpha_max}]"
                    )
                tier_targets[tier] = t_val

        self.alpha_target = alpha_target
        self.gamma = gamma
        self.alpha_min = alpha_min
        self.alpha_max = alpha_max
        self.window_size = window_size
        self.n_min = n_min
        self.per_tier_alpha_target = dict(tier_targets)
        self._tiers: dict[str, _TierState] = {
            tier: _TierState(
                scores=deque(maxlen=window_size),
                alpha=tier_targets[tier],
                alpha_target=tier_targets[tier],
            )
            for tier in RISK_TIERS
        }

    def _get_tier(self, risk_tier: str) -> _TierState:
        if risk_tier not in self._tiers:
            raise ValueError(f"unknown risk_tier: {risk_tier!r}")
        return self._tiers[risk_tier]

    def threshold_for(self, risk_tier: str) -> float | None:
        """Return finite-sample empirical conformal quantile threshold or None if cold start."""
        state = self._get_tier(risk_tier)
        n = len(state.scores)
        if n < self.n_min:
            return None
        if not _is_valid_number(state.alpha) or not (0.0 < state.alpha < 1.0):
            raise ValueError(f"invalid alpha state for tier {risk_tier!r}: {state.alpha!r}")
        if any(not _is_valid_number(s) for s in state.scores):
            raise ValueError(f"non-finite score detected in calibration buffer for tier {risk_tier!r}")
        sorted_scores = sorted(state.scores)
        q_level = math.ceil((n + 1) * (1.0 - state.alpha)) / n
        if q_level >= 1.0:
            return float(sorted_scores[-1])
        if q_level <= 0.0:
            return float(sorted_scores[0])
        idx = max(0, min(n - 1, math.ceil(q_level * n) - 1))
        return float(sorted_scores[idx])

    def evaluate(
        self,
        risk_tier: str,
        nonconformity_score: float,
        *,
        jev_status: str = "ok",
    ) -> ConformalDecision:
        """Evaluate a nonconformity score for a risk tier with fail-closed escalation."""
        state = self._get_tier(risk_tier)
        n_samples = len(state.scores)
        threshold = self.threshold_for(risk_tier)
        score_val = float(nonconformity_score) if _is_valid_number(nonconformity_score) else math.nan

        if not isinstance(jev_status, str) or not jev_status.strip() or jev_status in FAIL_CLOSED_JEV_STATUSES:
            norm_status = jev_status if isinstance(jev_status, str) and jev_status.strip() else "invalid"
            return ConformalDecision(
                risk_tier=risk_tier,
                nonconformity_score=score_val,
                threshold=threshold,
                alpha=state.alpha,
                n_samples=n_samples,
                should_escalate=True,
                escalation_reason=f"jev_status_{norm_status}",
                jev_status=norm_status,
            )
        if n_samples < self.n_min or threshold is None:
            return ConformalDecision(
                risk_tier=risk_tier,
                nonconformity_score=score_val,
                threshold=threshold,
                alpha=state.alpha,
                n_samples=n_samples,
                should_escalate=True,
                escalation_reason="cold_start",
                jev_status=jev_status,
            )
        if not _is_valid_number(nonconformity_score):
            return ConformalDecision(
                risk_tier=risk_tier,
                nonconformity_score=score_val,
                threshold=threshold,
                alpha=state.alpha,
                n_samples=n_samples,
                should_escalate=True,
                escalation_reason="invalid_score",
                jev_status=jev_status,
            )
        if score_val > threshold:
            return ConformalDecision(
                risk_tier=risk_tier,
                nonconformity_score=score_val,
                threshold=threshold,
                alpha=state.alpha,
                n_samples=n_samples,
                should_escalate=True,
                escalation_reason="nonconformity_exceeds_threshold",
                jev_status=jev_status,
            )
        return ConformalDecision(
            risk_tier=risk_tier,
            nonconformity_score=score_val,
            threshold=threshold,
            alpha=state.alpha,
            n_samples=n_samples,
            should_escalate=False,
            escalation_reason="within_conformal_bound",
            jev_status=jev_status,
        )

    def select_verification_tier(
        self,
        risk_tier: str,
        nonconformity_score: float,
        *,
        brier_ece: float | None = None,
        scar_proximity: float = 0.0,
        jev_status: str = "ok",
    ) -> VerificationLadderDecision:
        """Select Tier-1 (Blood+proof), Tier-2 (+BoN-MAV), or Tier-3 (+1-pass Astra)."""
        state = self._get_tier(risk_tier)
        n_samples = len(state.scores)
        threshold = self.threshold_for(risk_tier)
        raw_score = float(nonconformity_score) if _is_valid_number(nonconformity_score) else math.nan
        valid_ece = brier_ece is None or (_is_valid_number(brier_ece) and float(brier_ece) >= 0.0)
        valid_scar = _is_valid_number(scar_proximity) and float(scar_proximity) >= 0.0
        ece_val = float(brier_ece) if (brier_ece is not None and valid_ece) else None
        scar_val = float(scar_proximity) if valid_scar else math.nan

        if (
            jev_status in FAIL_CLOSED_JEV_STATUSES
            or not _is_valid_number(nonconformity_score)
            or not valid_ece
            or not valid_scar
        ):
            reason = (
                f"jev_status_{jev_status}"
                if jev_status in FAIL_CLOSED_JEV_STATUSES
                else "invalid_risk_signal"
            )
            return VerificationLadderDecision(
                tier=VERIFICATION_TIERS[2], tier_level=3, risk_tier=risk_tier,
                nonconformity_score=raw_score, effective_score=math.nan, threshold=threshold,
                alpha=state.alpha, n_samples=n_samples, brier_ece=ece_val, scar_proximity=scar_val,
                should_escalate=True, run_bon_mav=True, run_astra_1pass=True,
                reason=reason, jev_status=jev_status,
            )

        ece_adj = min(0.30, ece_val) if ece_val is not None else 0.0
        scar_adj = min(0.35, scar_val)
        eff_score = raw_score + 0.5 * ece_adj + 0.5 * scar_adj
        if not math.isfinite(eff_score):
            return VerificationLadderDecision(
                tier=VERIFICATION_TIERS[2], tier_level=3, risk_tier=risk_tier,
                nonconformity_score=raw_score, effective_score=math.nan, threshold=threshold,
                alpha=state.alpha, n_samples=n_samples, brier_ece=ece_val, scar_proximity=scar_val,
                should_escalate=True, run_bon_mav=True, run_astra_1pass=True,
                reason="invalid_risk_signal", jev_status=jev_status,
            )
        decision = self.evaluate(risk_tier, eff_score, jev_status=jev_status)

        if scar_val >= 0.5 or (ece_val is not None and ece_val >= 0.15):
            level = 3
            reason = "scar_proximity_high" if scar_val >= 0.5 else "brier_ece_high"
        elif decision.escalation_reason == "cold_start":
            level = 3 if risk_tier in _HIGH_RISK_TIERS else 2
            reason = "cold_start_high_risk" if level == 3 else "cold_start"
        elif decision.should_escalate:
            severe = threshold is not None and eff_score > threshold * 1.5
            level = 3 if (severe or risk_tier in _CORE_RISK_TIERS) else 2
            reason = "nonconformity_severe" if severe else (
                "core_tier_escalated" if risk_tier in _CORE_RISK_TIERS else "nonconformity_exceeds_threshold"
            )
        elif risk_tier in _CORE_RISK_TIERS:
            level = 2
            reason = "core_tier_minimum_bon_mav"
        elif (ece_val is not None and ece_val >= 0.10) or scar_val >= 0.25:
            level = 2
            reason = "calibrated_risk_elevated"
        else:
            level = 1
            reason = "within_conformal_bound"

        return VerificationLadderDecision(
            tier=VERIFICATION_TIERS[level - 1], tier_level=level, risk_tier=risk_tier,
            nonconformity_score=raw_score, effective_score=round(eff_score, 6),
            threshold=decision.threshold, alpha=decision.alpha, n_samples=decision.n_samples,
            brier_ece=ece_val, scar_proximity=scar_val, should_escalate=level >= 2,
            run_bon_mav=level >= 2, run_astra_1pass=level >= 3,
            reason=reason, jev_status=jev_status,
        )

    def update(self, risk_tier: str, nonconformity_score: float, is_error: bool) -> float:
        """Append a finite score and apply an ACI update to the tier's alpha."""
        state = self._get_tier(risk_tier)
        if not _is_valid_number(nonconformity_score):
            raise ValueError(f"nonconformity_score must be a finite number, got {nonconformity_score!r}")
        score_val = float(nonconformity_score)
        err = 1.0 if bool(is_error) else 0.0
        state.scores.append(score_val)
        state.alpha = _clip(
            state.alpha + self.gamma * (state.alpha_target - err),
            self.alpha_min,
            self.alpha_max,
        )
        state.total_seen += 1
        state.update_count += 1
        if is_error:
            state.error_count += 1
        return state.alpha

    def state_dict(self) -> dict[str, Any]:
        """Serialize gate parameters and per-tier state to a JSON-compatible dict."""
        return {
            "alpha_target": self.alpha_target,
            "gamma": self.gamma,
            "alpha_min": self.alpha_min,
            "alpha_max": self.alpha_max,
            "window_size": self.window_size,
            "n_min": self.n_min,
            "per_tier_alpha_target": dict(self.per_tier_alpha_target),
            "tiers": {
                tier: {
                    "scores": list(state.scores),
                    "alpha": state.alpha,
                    "alpha_target": state.alpha_target,
                    "total_seen": state.total_seen,
                    "error_count": state.error_count,
                    "update_count": state.update_count,
                }
                for tier, state in self._tiers.items()
            },
        }

    @classmethod
    def from_state_dict(cls, data: Mapping[str, Any]) -> ConformalGate:
        """Reconstruct a ConformalGate from a serialized state dict."""
        if not isinstance(data, Mapping):
            raise ValueError("conformal gate state must be a mapping")
        required = ("alpha_target", "gamma", "alpha_min", "alpha_max", "window_size", "n_min")
        missing = [k for k in required if k not in data]
        if missing:
            raise ValueError(f"conformal gate state missing required keys: {missing}")
        gate = cls(
            alpha_target=data["alpha_target"],
            gamma=data["gamma"],
            alpha_min=data["alpha_min"],
            alpha_max=data["alpha_max"],
            window_size=data["window_size"],
            n_min=data["n_min"],
            per_tier_alpha_target=data.get("per_tier_alpha_target"),
        )
        tiers_data = data.get("tiers", {})
        if not isinstance(tiers_data, Mapping):
            raise ValueError("conformal gate state 'tiers' must be a mapping")
        for tier, tdata in tiers_data.items():
            if not isinstance(tdata, Mapping):
                raise ValueError(f"tier state for {tier!r} must be a mapping")
            state = gate._get_tier(tier)
            scores = tdata.get("scores", [])
            if not isinstance(scores, Sequence) or isinstance(scores, (str, bytes)):
                raise ValueError(f"scores for tier {tier!r} must be a sequence")
            validated_scores: list[float] = []
            for s in scores:
                if not _is_valid_number(s):
                    raise ValueError(f"non-finite or invalid score for tier {tier!r}: {s!r}")
                validated_scores.append(float(s))
            state.scores = deque(validated_scores, maxlen=gate.window_size)
            if "alpha" not in tdata or not _is_valid_number(tdata["alpha"]):
                raise ValueError(f"invalid alpha for tier {tier!r}: {tdata.get('alpha')!r}")
            state.alpha = _clip(float(tdata["alpha"]), gate.alpha_min, gate.alpha_max)
            total_seen = tdata.get("total_seen", len(state.scores))
            error_count = tdata.get("error_count", 0)
            update_count = tdata.get("update_count", 0)
            if not all(_is_non_negative_int(v) for v in (total_seen, error_count, update_count)):
                raise ValueError(f"counters for tier {tier!r} must be non-negative integers")
            state.total_seen = total_seen
            state.error_count = error_count
            state.update_count = update_count
        return gate

    def save(self, path: Path | str) -> Path:
        """Atomically persist state JSON to path (temp file + fsync + os.replace)."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.state_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".conformal_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            _atomic_replace_with_retry(tmp_name, target)
        except BaseException:
            try:
                _safe_unlink(tmp_name)
            except OSError:
                # Preserve the primary write/replace exception if temp cleanup fails.
                pass
            raise
        return target

    @classmethod
    def load(cls, path: Path | str) -> ConformalGate:
        """Load a ConformalGate from a JSON state file."""
        with Path(path).open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, Mapping):
            raise ValueError("conformal gate state file must contain a JSON object")
        return cls.from_state_dict(data)

    def ingest_jsonl(
        self,
        path: Path | str,
        *,
        default_risk_tier: str = "unit_fix",
        risk_tier_key: str = "risk_tier",
        score_key: str = "nonconformity_score",
        error_key: str = "is_error",
    ) -> dict[str, int]:
        """Ingest outcome/receipt JSONL rows, skipping unlabeled rows and malformed JSON."""
        self._get_tier(default_risk_tier)
        ingested = 0
        skipped = 0
        malformed = 0
        with Path(path).open("r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if not isinstance(row, Mapping):
                    malformed += 1
                    continue

                tier = row.get(risk_tier_key, default_risk_tier)
                if not isinstance(tier, str) or tier not in self._tiers:
                    skipped += 1
                    continue

                score = _infer_nonconformity_score(row, score_key)
                is_error = _infer_is_error(row, error_key)
                if score is None or is_error is None:
                    skipped += 1
                    continue

                self.update(tier, score, is_error)
                ingested += 1
        return {"ingested": ingested, "skipped": skipped, "malformed": malformed}

    def ingest_jev_receipts(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        default_risk_tier: str = "unit_fix",
    ) -> dict[str, Any]:
        """Ingest canonical Jev receipt records into the conformal gate.

        Skips ``rotation_anchor`` rows and records ``(tier, score, status)``
        observations for downstream calibration metrics.
        """
        self._get_tier(default_risk_tier)
        receipts_total = 0
        ingested = 0
        skipped = 0
        observations: list[tuple[str, float, str]] = []

        for row in rows:
            if not isinstance(row, Mapping):
                skipped += 1
                continue
            if row.get("record_type") == "rotation_anchor":
                continue

            receipts_total += 1

            raw_tier = row.get("risk_tier")
            if isinstance(raw_tier, str) and raw_tier in self._tiers:
                tier = raw_tier
            elif row.get("modality") == "vision":
                tier = "gh_ui"
            else:
                tier = default_risk_tier

            is_error = _infer_is_error(row, "is_error")
            if is_error is None:
                status_val = row.get("status")
                verif_val = row.get("verification_state")
                decision_val = row.get("decision")
                if (
                    status_val in FAIL_CLOSED_JEV_STATUSES
                    or bool(row.get("error_code"))
                    or verif_val in _FAIL_CLOSED_VERIFICATION_STATES
                ):
                    is_error = True
                elif status_val == "ok" or (
                    isinstance(decision_val, str)
                    and decision_val.strip().lower() in _FALSE_OUTCOME_LABELS
                ):
                    is_error = False
                elif (
                    isinstance(decision_val, str)
                    and decision_val.strip().lower() in _TRUE_OUTCOME_LABELS
                ):
                    is_error = True

            if is_error is None:
                skipped += 1
                continue

            score = _infer_nonconformity_score(row, "nonconformity_score")
            if score is None:
                score = 1.0 if is_error else 0.0

            self.update(tier, score, is_error)
            row_status = str(row.get("status") or "ok")
            observations.append((tier, score, row_status))
            ingested += 1

        return {
            "receipts_total": receipts_total,
            "ingested": ingested,
            "skipped": skipped,
            "observations": observations,
        }


def _infer_nonconformity_score(row: Mapping[str, Any], score_key: str) -> float | None:
    if score_key in row and _is_valid_number(row[score_key]):
        return float(row[score_key])
    for key in ("confidence", "score"):
        if key in row and _is_valid_number(row[key]):
            return 1.0 - float(row[key])
    return None


def _infer_is_error(row: Mapping[str, Any], error_key: str) -> bool | None:
    if error_key in row and isinstance(row[error_key], bool):
        return row[error_key]
    for key in ("outcome", "label"):
        val = row.get(key)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            norm = val.strip().lower()
            if norm in _TRUE_OUTCOME_LABELS:
                return True
            if norm in _FALSE_OUTCOME_LABELS:
                return False
    return None


_B64_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{4,}")


def _canon_token(s: str) -> str:
    return unquote(s).strip().replace("\\", "/").lower()


def _expand_searchable(raw: str) -> str:
    parts = [_canon_token(raw)]
    norm_b64 = raw.replace("-", "+").replace("_", "/")
    for tok in _B64_TOKEN_RE.findall(norm_b64):
        if len(tok) % 4 == 1:
            continue
        padded = tok + ("=" * ((4 - len(tok) % 4) % 4))
        try:
            decoded = base64.b64decode(padded, validate=False).decode("utf-8", errors="ignore")
        except (ValueError, UnicodeDecodeError):
            continue
        if decoded:
            parts.append(_canon_token(decoded))
    return "\n".join(parts)


def _python_conformal_holdout_fallback(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Pure-Python fallback matching ``fractalpus-native quality-gates conformal-holdout``."""
    raw_res = payload.get("residuals")
    raw_alpha = payload.get("alpha", 0.1)
    raw_pred = payload.get("point_pred", 0.0)
    raw_obs = payload.get("observed_y", 0.0)
    holdout_ids = [_canon_token(str(x)) for x in (payload.get("holdout_ids") or ()) if str(x).strip()]
    raw_train = [str(x) for x in (payload.get("train_ids") or ()) if str(x).strip()]
    leaked: set[str] = set()
    leaked_rows = 0
    for raw_row in raw_train:
        row = _expand_searchable(raw_row)
        hit = False
        for h in holdout_ids:
            if h in row:
                leaked.add(h)
                hit = True
        for marker in _HOLDOUT_LEAK_MARKERS:
            if marker in row:
                leaked.add(marker)
                hit = True
        if hit:
            leaked_rows += 1
    contamination = {
        "clean": leaked_rows == 0,
        "leaked_count": leaked_rows,
        "leaked_ids": sorted(leaked),
        "contamination_rate": (leaked_rows / len(raw_train)) if raw_train else 0.0,
    }
    if (
        not isinstance(raw_res, Sequence)
        or isinstance(raw_res, (str, bytes))
        or any(not _is_valid_number(x) for x in raw_res)
        or not all(_is_valid_number(v) for v in (raw_alpha, raw_pred, raw_obs))
    ):
        return {"ok": False, "error": "invalid_numeric_input", "contamination": contamination}
    residuals = sorted(abs(float(x)) for x in raw_res)
    if not residuals:
        return {"ok": False, "error": "empty_calibration", "contamination": contamination}
    alpha, point_pred, observed_y = float(raw_alpha), float(raw_pred), float(raw_obs)
    if not (0.0 < alpha < 1.0):
        return {"ok": False, "error": "invalid_alpha", "contamination": contamination}
    n = len(residuals)
    idx = max(0, min(n - 1, math.ceil((n + 1) * (1.0 - alpha)) - 1))
    q = residuals[idx]
    lower, upper = point_pred - q, point_pred + q
    if not (math.isfinite(lower) and math.isfinite(upper)):
        return {"ok": False, "error": "numeric_overflow", "contamination": contamination}
    return {
        "ok": True,
        "conformal": {
            "quantile": q, "lower": lower, "upper": upper,
            "covered": lower <= observed_y <= upper, "n_cal": n, "alpha": alpha,
        },
        "contamination": contamination,
    }


def dispatch_native_quality_gate(
    subcommand: str,
    payload: Mapping[str, Any],
    *,
    fallback_fn: Callable[[], dict[str, Any]],
    repo_root: Path | str | None = None,
    ledger_path: Path | str | None = None,
    install_root: Path | str | None = None,
    search_path: bool | None = None,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Dispatch an eligible check via verified ``fractalpus-native quality-gates``."""
    subcmd = str(subcommand).strip().lower()
    if subcmd not in ELIGIBLE_NATIVE_QUALITY_GATES:
        raise ValueError(f"Unsupported quality-gates subcommand: {subcommand!r}")
    t0 = time.perf_counter_ns()
    def _fb(reason: str) -> dict[str, Any]:
        return {
            "result": fallback_fn(), "backend": "python_fallback", "used_native": False,
            "reason": reason, "elapsed_ms": round((time.perf_counter_ns() - t0) / 1_000_000.0, 4),
            "binary_sha256": None,
        }
    if repo_root is None:
        return _fb("no_repo_root")
    try:
        from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher
    except ImportError as exc:
        if exc.name and exc.name.split(".")[0] != "fractalpus":
            raise
        return _fb("dispatcher_unavailable")
    dispatcher = NativeHotPathDispatcher(
        repo_root=repo_root, install_root=install_root,
        ledger_path=ledger_path, search_path=search_path, timeout_s=timeout_s,
    )
    stdin_bytes = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
    res = dispatcher.dispatch(
        "quality-gates", [subcmd], fallback_fn=fallback_fn,
        stdin_bytes=stdin_bytes, timeout_s=timeout_s, parse_json=True,
    )
    return {
        "result": res.value, "backend": "native_blood" if res.used_native else "python_fallback",
        "used_native": bool(res.used_native), "reason": res.reason,
        "elapsed_ms": round(float(res.elapsed_ms), 4), "binary_sha256": res.binary_sha256,
    }


def compute_conformal_interval_checked(
    residuals: Sequence[float], alpha: float, point_pred: float, observed_y: float, *,
    holdout_ids: Sequence[str] = (), train_ids: Sequence[str] = (),
    repo_root: Path | str | None = None, ledger_path: Path | str | None = None,
    install_root: Path | str | None = None, search_path: bool | None = None, timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Run split-conformal + holdout check via native Blood ``quality-gates`` or Python fallback."""
    if isinstance(residuals, (str, bytes)) or not isinstance(residuals, Sequence):
        return {
            "result": {"ok": False, "error": "invalid_numeric_input", "contamination": {"clean": True, "leaked_count": 0, "leaked_ids": [], "contamination_rate": 0.0}},
            "backend": "python_fallback", "used_native": False, "reason": "invalid_numeric_input",
            "elapsed_ms": 0.0, "binary_sha256": None,
        }
    raw_res = list(residuals)
    if any(not _is_valid_number(r) for r in raw_res) or not all(_is_valid_number(v) for v in (alpha, point_pred, observed_y)):
        payload_bad: dict[str, Any] = {
            "residuals": [r for r in raw_res if not isinstance(r, bool) and isinstance(r, (int, float)) and math.isfinite(float(r))],
            "alpha": alpha, "point_pred": point_pred, "observed_y": observed_y,
            "holdout_ids": [str(x) for x in holdout_ids], "train_ids": [str(x) for x in train_ids],
        }
        return {
            "result": {"ok": False, "error": "invalid_numeric_input", "contamination": _python_conformal_holdout_fallback(payload_bad)["contamination"]},
            "backend": "python_fallback", "used_native": False, "reason": "invalid_numeric_input",
            "elapsed_ms": 0.0, "binary_sha256": None,
        }
    payload: dict[str, Any] = {
        "residuals": [float(r) for r in raw_res],
        "alpha": float(alpha), "point_pred": float(point_pred), "observed_y": float(observed_y),
        "holdout_ids": [str(x) for x in holdout_ids], "train_ids": [str(x) for x in train_ids],
    }
    return dispatch_native_quality_gate(
        "conformal-holdout", payload, fallback_fn=lambda: _python_conformal_holdout_fallback(payload),
        repo_root=repo_root, ledger_path=ledger_path, install_root=install_root,
        search_path=search_path, timeout_s=timeout_s,
    )
