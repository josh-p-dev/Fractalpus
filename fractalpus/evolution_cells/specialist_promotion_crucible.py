"""Thompson-bandit specialist promotion, demotion, and graduation crucible.

Pure Python 3.10+ stdlib implementation with zero third-party dependencies.
Evaluates candidate and incumbent specialist roles using seeded Beta-distribution
Thompson sampling posteriors over verified outcome receipts (``ci_first_pass``,
``verifier_pass``, ``scar_delta``). Persists ``promotion_receipt.v1`` atomically
via ``fractalpus.fs_atomic``.

Imposes zero static ceilings on the number of active specialist roles.
"""

from __future__ import annotations

import json
import pathlib
import random
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.evolution_cells.persona_drift_guard import (
    PersonaDriftReport,
    PersonaScorecard,
    evaluate_persona_drift,
)
from fractalpus.fs_atomic import atomic_write_json

SCHEMA_VERSION = "promotion_receipt.v1"
DEFAULT_RECEIPT_FILENAME = "promotion_receipt.v1.json"

STATE_SHADOW = "SHADOW"
STATE_ACTIVE = "ACTIVE"
STATE_QUARANTINED = "QUARANTINED"
VALID_STATES: frozenset[str] = frozenset({STATE_SHADOW, STATE_ACTIVE, STATE_QUARANTINED})

ACTION_PROMOTE = "PROMOTE"
ACTION_QUARANTINE = "QUARANTINE"
ACTION_HOLD = "HOLD"
ACTION_RETAIN = "RETAIN"

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _utc_iso(dt: datetime | None = None) -> str:
    target = dt.astimezone(timezone.utc) if dt is not None else datetime.now(timezone.utc)
    return target.isoformat().replace("+00:00", "Z")


def _slugify_role(role_id: str) -> str:
    slug = _SLUG_RE.sub("-", str(role_id or "").strip().lower()).strip("-_")
    return slug or "specialist"


@dataclass(frozen=True)
class OutcomeReceipt:
    """Single verified outcome receipt feeding a specialist's Beta posterior."""

    ci_first_pass: bool
    verifier_pass: bool
    scar_delta: float = 0.0
    receipt_id: str = ""
    recorded_utc: str = ""

    def reward(self) -> float:
        """Map outcome signals to a continuous reward in ``[0.0, 1.0]``."""
        score = 0.0
        if self.ci_first_pass:
            score += 0.5
        if self.verifier_pass:
            score += 0.5
        delta = float(self.scar_delta)
        if delta > 0.0:
            score -= delta * 0.25
        elif delta < 0.0:
            score += (-delta) * 0.1
        return max(0.0, min(1.0, score))


@dataclass(frozen=True)
class BetaPosterior:
    """Beta(alpha, beta) posterior summary over outcome receipts."""

    alpha: float
    beta: float
    observations: int

    @property
    def mean(self) -> float:
        total = self.alpha + self.beta
        return self.alpha / total if total > 0.0 else 0.5

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": round(self.alpha, 6),
            "beta": round(self.beta, 6),
            "observations": self.observations,
            "mean": round(self.mean, 6),
        }


@dataclass(frozen=True)
class PromotionDecision:
    """Atomic receipt for a specialist promotion, retention, hold, or quarantine."""

    schema_version: str
    role_id: str
    previous_state: str
    state: str
    action: str
    challenger_posterior: dict[str, Any]
    incumbent_posterior: dict[str, Any] | None
    win_probability: float | None
    decision_utc: str
    seed: int
    num_draws: int
    reason: str
    receipt_path: str | None = None
    persona_drift_report: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)


def _coerce_outcome(item: OutcomeReceipt | Mapping[str, Any]) -> OutcomeReceipt:
    if isinstance(item, OutcomeReceipt):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"Expected OutcomeReceipt or mapping, got {type(item).__name__}")
    return OutcomeReceipt(
        ci_first_pass=bool(item.get("ci_first_pass", False)),
        verifier_pass=bool(item.get("verifier_pass", False)),
        scar_delta=float(item.get("scar_delta", 0.0)),
        receipt_id=str(item.get("receipt_id", "")),
        recorded_utc=str(item.get("recorded_utc", "")),
    )


def compute_beta_posterior(
    outcomes: Sequence[OutcomeReceipt | Mapping[str, Any]],
    *,
    prior_alpha: float = 1.0,
    prior_beta: float = 1.0,
) -> BetaPosterior:
    """Compute a Beta posterior over verified outcome receipts."""
    if prior_alpha <= 0.0 or prior_beta <= 0.0:
        raise ValueError("Beta prior parameters prior_alpha and prior_beta must be > 0")
    successes = 0.0
    failures = 0.0
    count = 0
    for raw in outcomes:
        receipt = _coerce_outcome(raw)
        reward = receipt.reward()
        successes += reward
        failures += 1.0 - reward
        count += 1
    return BetaPosterior(
        alpha=float(prior_alpha) + successes,
        beta=float(prior_beta) + failures,
        observations=count,
    )


def thompson_win_probability(
    challenger: BetaPosterior,
    incumbent: BetaPosterior,
    *,
    num_draws: int = 2000,
    seed: int = 0,
) -> float:
    """Estimate ``P(challenger > incumbent)`` via seeded Beta Thompson sampling."""
    if num_draws < 1:
        raise ValueError("num_draws must be >= 1")
    rng = random.Random(seed)
    wins = 0
    for _ in range(num_draws):
        c_draw = rng.betavariate(challenger.alpha, challenger.beta)
        i_draw = rng.betavariate(incumbent.alpha, incumbent.beta)
        if c_draw > i_draw:
            wins += 1
    return wins / float(num_draws)


def persist_promotion_receipt(
    decision: PromotionDecision | Mapping[str, Any],
    path: pathlib.Path | str,
) -> pathlib.Path:
    """Atomically write a ``promotion_receipt.v1`` JSON payload via ``fs_atomic``."""
    payload = decision.to_dict() if isinstance(decision, PromotionDecision) else dict(decision)
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported promotion receipt schema_version: {payload.get('schema_version')!r}"
        )
    target = pathlib.Path(path)
    atomic_write_json(target, payload)
    return target


def load_promotion_receipt(path: pathlib.Path | str) -> dict[str, Any]:
    """Read and validate a persisted ``promotion_receipt.v1`` JSON file."""
    target = pathlib.Path(path)
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Invalid {SCHEMA_VERSION} receipt at {target}")
    return data


def evaluate_promotion_candidate(
    role_id: str,
    challenger_outcomes: Sequence[OutcomeReceipt | Mapping[str, Any]],
    *,
    incumbent_outcomes: Sequence[OutcomeReceipt | Mapping[str, Any]] | None = None,
    current_state: str = STATE_SHADOW,
    min_observations: int = 5,
    promote_win_prob_threshold: float = 0.85,
    quarantine_mean_threshold: float = 0.40,
    quarantine_loss_prob_threshold: float = 0.85,
    num_draws: int = 2000,
    seed: int = 42,
    prior_alpha: float = 1.0,
    prior_beta: float = 1.0,
    receipt_path: pathlib.Path | str | None = None,
    now_utc: datetime | None = None,
    baseline_scorecards: Sequence[PersonaScorecard | Mapping[str, Any]] | None = None,
    candidate_scorecards: Sequence[PersonaScorecard | Mapping[str, Any]] | None = None,
    max_repo_regression: float = 0.0,
    max_cross_repo_variance: float = 0.05,
    required_invariants: Iterable[str] | None = None,
) -> PromotionDecision:
    """Evaluate a specialist role via Thompson-bandit posteriors and transition state.

    - ``SHADOW`` / ``QUARANTINED`` -> ``ACTIVE`` when posterior dominance meets
      ``promote_win_prob_threshold`` (with at least ``min_observations`` receipts).
    - ``ACTIVE`` -> ``QUARANTINED`` when posterior mean drops at or below
      ``quarantine_mean_threshold`` or challenger is strongly dominated by incumbent.
    - Persists ``promotion_receipt.v1`` atomically when ``receipt_path`` is provided.
    """
    normalized_state = str(current_state or STATE_SHADOW).strip().upper()
    if normalized_state not in VALID_STATES:
        raise ValueError(f"Invalid current_state: {current_state!r}; expected one of {sorted(VALID_STATES)}")
    if min_observations < 1:
        raise ValueError("min_observations must be >= 1")

    safe_role = _slugify_role(role_id)
    challenger_post = compute_beta_posterior(
        challenger_outcomes,
        prior_alpha=prior_alpha,
        prior_beta=prior_beta,
    )
    incumbent_post: BetaPosterior | None = None
    win_prob: float | None = None
    if incumbent_outcomes is not None:
        incumbent_post = compute_beta_posterior(
            incumbent_outcomes,
            prior_alpha=prior_alpha,
            prior_beta=prior_beta,
        )
        win_prob = thompson_win_probability(
            challenger_post,
            incumbent_post,
            num_draws=num_draws,
            seed=seed,
        )

    next_state = normalized_state
    action = ACTION_HOLD if normalized_state != STATE_ACTIVE else ACTION_RETAIN
    reason = "insufficient_observations"

    if challenger_post.observations >= min_observations:
        if normalized_state == STATE_ACTIVE:
            if challenger_post.mean <= quarantine_mean_threshold:
                next_state = STATE_QUARANTINED
                action = ACTION_QUARANTINE
                reason = "posterior_mean_regressed"
            elif win_prob is not None and win_prob <= (1.0 - quarantine_loss_prob_threshold):
                next_state = STATE_QUARANTINED
                action = ACTION_QUARANTINE
                reason = "dominated_by_incumbent"
            else:
                next_state = STATE_ACTIVE
                action = ACTION_RETAIN
                reason = "healthy_active_posterior"
        else:
            if incumbent_post is not None and win_prob is not None:
                if win_prob >= promote_win_prob_threshold:
                    next_state = STATE_ACTIVE
                    action = ACTION_PROMOTE
                    reason = "thompson_posterior_dominance"
                elif challenger_post.mean <= quarantine_mean_threshold:
                    next_state = STATE_QUARANTINED
                    action = ACTION_QUARANTINE
                    reason = "candidate_mean_below_quarantine_floor"
                else:
                    next_state = normalized_state
                    action = ACTION_HOLD
                    reason = "insufficient_posterior_uplift"
            else:
                if challenger_post.mean >= promote_win_prob_threshold:
                    next_state = STATE_ACTIVE
                    action = ACTION_PROMOTE
                    reason = "standalone_posterior_above_threshold"
                elif challenger_post.mean <= quarantine_mean_threshold:
                    next_state = STATE_QUARANTINED
                    action = ACTION_QUARANTINE
                    reason = "candidate_mean_below_quarantine_floor"
                else:
                    next_state = normalized_state
                    action = ACTION_HOLD
                    reason = "insufficient_posterior_uplift"

    drift_report_dict: dict[str, Any] | None = None
    if baseline_scorecards is not None or candidate_scorecards is not None:
        drift_report: PersonaDriftReport = evaluate_persona_drift(
            baseline_scorecards or (),
            candidate_scorecards or (),
            role_id=safe_role,
            max_repo_regression=max_repo_regression,
            max_cross_repo_variance=max_cross_repo_variance,
            required_invariants=required_invariants,
            now_utc=now_utc,
        )
        drift_report_dict = drift_report.to_dict()
        if not drift_report.approved:
            if action == ACTION_PROMOTE:
                next_state = normalized_state
                action = ACTION_HOLD
                reason = "persona_drift_blocked"
            elif action == ACTION_RETAIN:
                next_state = STATE_QUARANTINED
                action = ACTION_QUARANTINE
                reason = "persona_drift_blocked"

    decision_path_str: str | None = None
    decision = PromotionDecision(
        schema_version=SCHEMA_VERSION,
        role_id=safe_role,
        previous_state=normalized_state,
        state=next_state,
        action=action,
        challenger_posterior=challenger_post.to_dict(),
        incumbent_posterior=incumbent_post.to_dict() if incumbent_post is not None else None,
        win_probability=round(win_prob, 6) if win_prob is not None else None,
        decision_utc=_utc_iso(now_utc),
        seed=int(seed),
        num_draws=int(num_draws),
        reason=reason,
        receipt_path=None,
        persona_drift_report=drift_report_dict,
    )
    if receipt_path is not None:
        target = pathlib.Path(receipt_path)
        decision_path_str = str(target)
        decision = PromotionDecision(
            **{**decision.to_dict(), "receipt_path": decision_path_str}
        )
        persist_promotion_receipt(decision, target)
    return decision


def evaluate_specialist_batch(
    candidates: Sequence[Mapping[str, Any]],
    *,
    receipts_dir: pathlib.Path | str | None = None,
    min_observations: int = 5,
    promote_win_prob_threshold: float = 0.85,
    quarantine_mean_threshold: float = 0.40,
    quarantine_loss_prob_threshold: float = 0.85,
    num_draws: int = 2000,
    seed: int = 42,
    prior_alpha: float = 1.0,
    prior_beta: float = 1.0,
    now_utc: datetime | None = None,
) -> list[PromotionDecision]:
    """Evaluate every candidate in ``candidates`` with zero static role-count ceilings."""
    out_dir = pathlib.Path(receipts_dir) if receipts_dir is not None else None
    results: list[PromotionDecision] = []
    for index, entry in enumerate(candidates):
        role_id = str(entry.get("role_id") or f"specialist-{index}")
        receipt_path = (
            out_dir / f"{_slugify_role(role_id)}.{DEFAULT_RECEIPT_FILENAME}"
            if out_dir is not None
            else None
        )
        decision = evaluate_promotion_candidate(
            role_id=role_id,
            challenger_outcomes=entry.get("challenger_outcomes") or (),
            incumbent_outcomes=entry.get("incumbent_outcomes"),
            current_state=str(entry.get("current_state") or STATE_SHADOW),
            min_observations=min_observations,
            promote_win_prob_threshold=promote_win_prob_threshold,
            quarantine_mean_threshold=quarantine_mean_threshold,
            quarantine_loss_prob_threshold=quarantine_loss_prob_threshold,
            num_draws=num_draws,
            seed=int(entry.get("seed", seed + index)),
            prior_alpha=prior_alpha,
            prior_beta=prior_beta,
            receipt_path=receipt_path,
            now_utc=now_utc,
        )
        results.append(decision)
    return results


__all__ = [
    "ACTION_HOLD",
    "ACTION_PROMOTE",
    "ACTION_QUARANTINE",
    "ACTION_RETAIN",
    "DEFAULT_RECEIPT_FILENAME",
    "SCHEMA_VERSION",
    "STATE_ACTIVE",
    "STATE_QUARANTINED",
    "STATE_SHADOW",
    "VALID_STATES",
    "BetaPosterior",
    "OutcomeReceipt",
    "PromotionDecision",
    "compute_beta_posterior",
    "evaluate_promotion_candidate",
    "evaluate_specialist_batch",
    "load_promotion_receipt",
    "persist_promotion_receipt",
    "thompson_win_probability",
]
