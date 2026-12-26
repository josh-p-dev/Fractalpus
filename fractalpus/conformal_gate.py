"""Online per-risk-tier ACI / CRC conformal calibration gate.

Pure Python 3.10+ stdlib implementation with zero external dependencies.
Provides finite-sample empirical conformal thresholds per risk tier with
Adaptive Conformal Inference (ACI) online updates and fail-closed gating.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any

RISK_TIERS: tuple[str, ...] = (
    "docs_lint",
    "unit_fix",
    "cul_ui",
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
    return max(low, min(high, value))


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

        if jev_status in FAIL_CLOSED_JEV_STATUSES:
            return ConformalDecision(
                risk_tier=risk_tier,
                nonconformity_score=score_val,
                threshold=threshold,
                alpha=state.alpha,
                n_samples=n_samples,
                should_escalate=True,
                escalation_reason=f"jev_status_{jev_status}",
                jev_status=jev_status,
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
        for tier, tdata in tiers_data.items():
            state = gate._get_tier(tier)
            scores = tdata.get("scores", [])
            state.scores = deque((float(s) for s in scores), maxlen=gate.window_size)
            state.alpha = _clip(float(tdata["alpha"]), gate.alpha_min, gate.alpha_max)
            state.total_seen = int(tdata.get("total_seen", len(state.scores)))
            state.error_count = int(tdata.get("error_count", 0))
            state.update_count = int(tdata.get("update_count", 0))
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
                tier = "cul_ui"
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
