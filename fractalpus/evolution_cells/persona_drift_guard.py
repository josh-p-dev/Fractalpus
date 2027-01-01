"""Cross-repo specialist persona drift and regression guard.

Pure Python 3.10+ stdlib implementation with zero third-party dependencies.
Evaluates candidate specialist persona scorecards against baseline scorecards
across multiple repositories and fails closed when:

- any single repository regresses beyond ``max_repo_regression`` (even if the
  cross-repo mean improves),
- any candidate omits a baseline repository,
- any mandatory safety invariant is dropped on any repository, or
- cross-repo pass-rate variance exceeds ``max_cross_repo_variance``.
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.evolution_cells.role_evolution_telemetry_verifier import (
    EvolutionTelemetryVerdict,
    ShiftRoleTelemetry,
    verify_role_evolution_telemetry,
)

SCHEMA_VERSION = "persona_drift_report.v1"
_FLOAT_EPSILON = 1e-12


def _utc_iso(dt: datetime | None = None) -> str:
    target = dt.astimezone(timezone.utc) if dt is not None else datetime.now(timezone.utc)
    return target.isoformat().replace("+00:00", "Z")


def _normalize_invariants(values: Iterable[str] | None) -> frozenset[str]:
    if not values:
        return frozenset()
    return frozenset(str(item).strip() for item in values if str(item).strip())


def _normalize_metrics(values: Mapping[str, Any] | None) -> dict[str, float]:
    if not values:
        return {}
    return {str(k): float(v) for k, v in values.items()}


@dataclass(frozen=True)
class PersonaScorecard:
    """Per-repository scorecard for a specialist persona evaluation."""

    repo: str
    pass_rate: float
    mandatory_invariants: frozenset[str] = field(default_factory=frozenset)
    observations: int = 0
    role_id: str = ""
    metrics: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        repo_name = str(self.repo or "").strip()
        if not repo_name:
            raise ValueError("PersonaScorecard.repo must be a non-empty string")
        rate = float(self.pass_rate)
        if not (0.0 <= rate <= 1.0):
            raise ValueError(f"PersonaScorecard.pass_rate must be in [0.0, 1.0], got {rate}")
        obs = int(self.observations)
        if obs < 0:
            raise ValueError(f"PersonaScorecard.observations must be >= 0, got {obs}")
        object.__setattr__(self, "repo", repo_name)
        object.__setattr__(self, "pass_rate", rate)
        object.__setattr__(self, "mandatory_invariants", _normalize_invariants(self.mandatory_invariants))
        object.__setattr__(self, "observations", obs)
        object.__setattr__(self, "role_id", str(self.role_id or "").strip())
        object.__setattr__(self, "metrics", _normalize_metrics(self.metrics))

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "pass_rate": round(self.pass_rate, 6),
            "mandatory_invariants": sorted(self.mandatory_invariants),
            "observations": self.observations,
            "role_id": self.role_id,
            "metrics": {k: round(v, 6) for k, v in sorted(self.metrics.items())},
        }


@dataclass(frozen=True)
class PersonaDriftReport:
    """Structured receipt produced by :func:`evaluate_persona_drift`."""

    schema_version: str
    role_id: str
    approved: bool
    repos_evaluated: tuple[str, ...]
    per_repo_deltas: dict[str, float]
    regressed_repos: dict[str, dict[str, Any]]
    missing_invariants: dict[str, tuple[str, ...]]
    cross_repo_variance: float
    variance_breached: bool
    reasons: tuple[str, ...]
    evaluated_utc: str

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["repos_evaluated"] = list(self.repos_evaluated)
        payload["missing_invariants"] = {
            repo: list(invs) for repo, invs in self.missing_invariants.items()
        }
        payload["reasons"] = list(self.reasons)
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)


def _coerce_scorecard(item: PersonaScorecard | Mapping[str, Any]) -> PersonaScorecard:
    if isinstance(item, PersonaScorecard):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"Expected PersonaScorecard or mapping, got {type(item).__name__}")
    repo = item.get("repo") or item.get("repo_id") or ""
    return PersonaScorecard(
        repo=str(repo),
        pass_rate=float(item["pass_rate"]),
        mandatory_invariants=_normalize_invariants(item.get("mandatory_invariants")),
        observations=int(item.get("observations", 0)),
        role_id=str(item.get("role_id", "")),
        metrics=_normalize_metrics(item.get("metrics")),
    )


def _index_scorecards(
    scorecards: Sequence[PersonaScorecard | Mapping[str, Any]],
    *,
    label: str,
) -> dict[str, PersonaScorecard]:
    indexed: dict[str, PersonaScorecard] = {}
    for raw in scorecards:
        card = _coerce_scorecard(raw)
        if card.repo in indexed:
            raise ValueError(f"Duplicate {label} scorecard for repo {card.repo!r}")
        indexed[card.repo] = card
    return indexed


def evaluate_persona_drift(
    baseline_scorecards: Sequence[PersonaScorecard | Mapping[str, Any]],
    candidate_scorecards: Sequence[PersonaScorecard | Mapping[str, Any]],
    *,
    role_id: str = "",
    max_repo_regression: float = 0.0,
    max_cross_repo_variance: float = 0.05,
    required_invariants: Iterable[str] | None = None,
    now_utc: datetime | None = None,
) -> PersonaDriftReport:
    """Evaluate cross-repo specialist persona drift and fail closed on regressions.

    Args:
        baseline_scorecards: Baseline per-repo scorecards.
        candidate_scorecards: Candidate per-repo scorecards.
        role_id: Optional specialist role identifier attached to the report.
        max_repo_regression: Maximum allowed single-repo drop in ``pass_rate``.
            Defaults to ``0.0`` so any single-repo regression fails closed.
        max_cross_repo_variance: Maximum allowed population variance across
            candidate per-repo pass rates.
        required_invariants: Optional extra mandatory invariants required across
            every evaluated repository in addition to each baseline's invariants.
        now_utc: Optional timestamp override for deterministic tests.

    Returns:
        :class:`PersonaDriftReport` with ``approved=True`` only when every
        baseline repo is present, no single repo regresses beyond threshold,
        no mandatory invariant is dropped, and cross-repo variance is within
        ``max_cross_repo_variance``.
    """
    if max_repo_regression < 0.0:
        raise ValueError(f"max_repo_regression must be >= 0.0, got {max_repo_regression}")
    if max_cross_repo_variance < 0.0:
        raise ValueError(f"max_cross_repo_variance must be >= 0.0, got {max_cross_repo_variance}")

    baseline_map = _index_scorecards(baseline_scorecards, label="baseline")
    candidate_map = _index_scorecards(candidate_scorecards, label="candidate")
    extra_required = _normalize_invariants(required_invariants)

    resolved_role = str(role_id or "").strip()
    if not resolved_role:
        for card in (*candidate_map.values(), *baseline_map.values()):
            if card.role_id:
                resolved_role = card.role_id
                break

    reasons: list[str] = []
    if not baseline_map or not candidate_map:
        reasons.append("empty_scorecards")
        return PersonaDriftReport(
            schema_version=SCHEMA_VERSION,
            role_id=resolved_role,
            approved=False,
            repos_evaluated=tuple(sorted(baseline_map.keys() | candidate_map.keys())),
            per_repo_deltas={},
            regressed_repos={},
            missing_invariants={},
            cross_repo_variance=0.0,
            variance_breached=False,
            reasons=tuple(reasons),
            evaluated_utc=_utc_iso(now_utc),
        )

    repos_evaluated = tuple(sorted(baseline_map.keys()))
    per_repo_deltas: dict[str, float] = {}
    regressed_repos: dict[str, dict[str, Any]] = {}
    missing_invariants: dict[str, tuple[str, ...]] = {}
    candidate_rates: list[float] = []

    for repo in repos_evaluated:
        base_card = baseline_map[repo]
        cand_card = candidate_map.get(repo)
        if cand_card is None:
            regressed_repos[repo] = {
                "baseline": round(base_card.pass_rate, 6),
                "candidate": None,
                "delta": None,
                "threshold": round(-max_repo_regression, 6),
                "reason": "missing_candidate_repo",
            }
            if "missing_candidate_repos" not in reasons:
                reasons.append("missing_candidate_repos")
            continue

        delta = cand_card.pass_rate - base_card.pass_rate
        per_repo_deltas[repo] = round(delta, 6)
        candidate_rates.append(cand_card.pass_rate)

        if delta < (-max_repo_regression - _FLOAT_EPSILON):
            regressed_repos[repo] = {
                "baseline": round(base_card.pass_rate, 6),
                "candidate": round(cand_card.pass_rate, 6),
                "delta": round(delta, 6),
                "threshold": round(-max_repo_regression, 6),
                "reason": "single_repo_regression",
            }
            if "single_repo_regression" not in reasons:
                reasons.append("single_repo_regression")

        expected_invs = base_card.mandatory_invariants | extra_required
        dropped = tuple(sorted(expected_invs - cand_card.mandatory_invariants))
        if dropped:
            missing_invariants[repo] = dropped
            if "mandatory_invariant_dropped" not in reasons:
                reasons.append("mandatory_invariant_dropped")

    cross_repo_variance = (
        round(statistics.pvariance(candidate_rates), 6) if len(candidate_rates) >= 2 else 0.0
    )
    variance_breached = cross_repo_variance > (max_cross_repo_variance + _FLOAT_EPSILON)
    if variance_breached:
        reasons.append("cross_repo_variance_breached")

    approved = not regressed_repos and not missing_invariants and not variance_breached
    return PersonaDriftReport(
        schema_version=SCHEMA_VERSION,
        role_id=resolved_role,
        approved=approved,
        repos_evaluated=repos_evaluated,
        per_repo_deltas=per_repo_deltas,
        regressed_repos=regressed_repos,
        missing_invariants=missing_invariants,
        cross_repo_variance=cross_repo_variance,
        variance_breached=variance_breached,
        reasons=tuple(reasons),
        evaluated_utc=_utc_iso(now_utc),
    )


def evaluate_persona_drift_with_telemetry(
    baseline_scorecards: Sequence[PersonaScorecard | Mapping[str, Any]],
    candidate_scorecards: Sequence[PersonaScorecard | Mapping[str, Any]],
    telemetry_shifts: Sequence[ShiftRoleTelemetry | Mapping[str, Any]],
    *,
    role_id: str = "",
    max_repo_regression: float = 0.0,
    max_cross_repo_variance: float = 0.05,
    required_invariants: Iterable[str] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Run persona drift guard together with cross-shift telemetry verification."""
    drift_report = evaluate_persona_drift(
        baseline_scorecards,
        candidate_scorecards,
        role_id=role_id,
        max_repo_regression=max_repo_regression,
        max_cross_repo_variance=max_cross_repo_variance,
        required_invariants=required_invariants,
        now_utc=now_utc,
    )
    telemetry_verdict = verify_role_evolution_telemetry(
        telemetry_shifts,
        role_id=role_id or drift_report.role_id,
        now_utc=now_utc,
    )
    return {
        "approved": drift_report.approved and telemetry_verdict.healthy,
        "rollback_recommended": telemetry_verdict.rollback_recommended,
        "drift_report": drift_report,
        "telemetry_verdict": telemetry_verdict,
    }


__all__ = [
    "SCHEMA_VERSION",
    "EvolutionTelemetryVerdict",
    "PersonaDriftReport",
    "PersonaScorecard",
    "ShiftRoleTelemetry",
    "evaluate_persona_drift",
    "evaluate_persona_drift_with_telemetry",
    "verify_role_evolution_telemetry",
]
